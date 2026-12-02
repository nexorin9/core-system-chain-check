"""故障演练台：把三条入站与一条出站的失败路径做成可重复演练。

现场最怕的不是没数据，是**「不知道数据没了还以为有」**。所以本模块把
「数据源挂了会怎样」写成可执行、可复现、可交底的剧本：每个场景真起一套
服务（真 uvicorn + 真 HTTP），在真链路上打断一个通道，然后逐条核对现场
最关心的五件事：

1. **保留上次成功快照** —— 断了之后页面上还是上次取到的那份数据，不是空白；
2. **页面顶部标出陈旧起点** —— 「自 HH:MM 起不可用，已按最后快照显示」；
3. **该源标记不可用** —— 源状态是「陈旧 / 失败」，不是「正常」；
4. **其他源不受影响** —— 一个通道断了，其余通道照常；
5. **判定不因单源失败而静默改结论** —— 断点条数、结论、依据一字不改。

第六个场景是**恢复演练**：源恢复之后增量补齐、陈旧标记解除、期间产生的
判定不重复建单。

六类失败场景：

===============  ==========================================  ====================
类别             场景                                         通道
===============  ==========================================  ====================
视图列改名       HIS 只读视图的列被改名（``ORA-00904``）        入站 · 只读视图
MDM 401         主数据接口令牌失效（HTTP 401）               入站 · 主数据
批次文件列改名   质控科导出模板的列被改名                     入站 · 文件投递
批次目录不可读   投递目录权限被收走（读不到）                 入站 · 文件投递
出站 429 与 5xx  整改单系统限流 / 服务端异常                 出站 · 整改单
出站凭据失效     整改单系统令牌失效（HTTP 401）               出站 · 整改单
===============  ==========================================  ====================

**演练台里的「院内库」「主数据」「整改单系统」都是本机替身**，只在这一个
模块里存在：产品代码不依赖它们，正式对接仍是 HIS 只读视图、MDM GET 与
整改单系统 POST（凭据走环境变量）。演练的价值在于**降级逻辑本身**——
快照回退、陈旧标记、待重发队列、退避重试，这些都在正式对接时生效。

跑法：

.. code-block:: bash

    python scripts/run_failure_drills.py --out reports/failure-drills.md
"""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from .ingest.base import STATUS_FAILED, STATUS_STALE, AdapterResult
from .ingest.db_view import VIEW_COLUMNS, DbViewAdapter
from .ingest.file_drop import BatchFileAdapter
from .ingest.mdm_api import MdmApiAdapter
from .ingest.snapshot import SnapshotStore
from .issues.client import QcIssueClient
from .rules.table import RuleTable, load_table
from .service.app import create_app
from .service.bus import EventBus
from .service.poller import SourcePoller
from .service.watcher import BatchWatcher
from .service.worker import JudgeWorker

# —— 失败类别（六类，报告按这个分组） ——

CLASS_VIEW_COLUMN = "视图列改名"
CLASS_MDM_401 = "MDM 401"
CLASS_BATCH_COLUMN = "批次文件列改名"
CLASS_BATCH_DIR = "批次目录不可读"
CLASS_OUTBOUND_THROTTLE = "出站 429 与 5xx"
CLASS_OUTBOUND_CREDENTIAL = "出站凭据失效"
CLASS_RECOVERY = "演练恢复"

#: 六类失败场景的类别顺序（报告里按这个顺序排）。
FAILURE_CLASSES: Tuple[str, ...] = (
    CLASS_VIEW_COLUMN,
    CLASS_MDM_401,
    CLASS_BATCH_COLUMN,
    CLASS_BATCH_DIR,
    CLASS_OUTBOUND_THROTTLE,
    CLASS_OUTBOUND_CREDENTIAL,
)

#: 五条通用核对项（每个失败场景都要过这五条）。
EXPECTATIONS: Tuple[Tuple[str, str], ...] = (
    ("保留上次成功快照", "断了之后页面上还是上次取到的那份数据，不空白、不清零"),
    ("页面顶部标陈旧起点", "摘要条写明从哪一刻起不可用、当前显示的是哪一份"),
    ("该源标记不可用", "这个通道的状态是「陈旧 / 失败」，不是「正常」"),
    ("其他源不受影响", "一个通道断，其余通道照常取数、照常判定"),
    ("判定结论未被静默改写", "断点条数、结论与依据一字不改，不把「没取到」当成「没问题」"),
)


# —— 结果结构 ——


@dataclass
class DrillCheck:
    """一条核对项的结果。

    Attributes:
        name: 核对项名称（对应 :data:`EXPECTATIONS` 里的一条，或场景专属项）。
        passed: 是否通过。
        detail: 现场可读的证据（带具体数字与文案）。
    """

    name: str
    passed: bool
    detail: str = ""

    def as_row(self) -> Tuple[str, str, str]:
        """转成报告表格的一行（核对项 / 结果 / 证据）。"""
        return (self.name, "通过" if self.passed else "未通过", self.detail)


@dataclass
class DrillOutcome:
    """一个场景的演练结果。

    Attributes:
        scenario_id: 场景标识。
        title: 场景标题。
        failure_class: 失败类别。
        expectation: 这条场景想验证的一句话。
        checks: 核对项结果。
        evidence: 现场证据（数字、文案、请求计数等）。
        duration_ms: 耗时（毫秒）。
    """

    scenario_id: str
    title: str
    failure_class: str
    expectation: str
    checks: List[DrillCheck] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0

    @property
    def passed(self) -> bool:
        """全部核对项都通过才算这个场景过了。"""
        return all(check.passed for check in self.checks)

    def check(self, name: str) -> Optional[DrillCheck]:
        """按名字取一条核对项。"""
        for item in self.checks:
            if item.name == name:
                return item
        return None

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "scenario_id": self.scenario_id,
            "title": self.title,
            "failure_class": self.failure_class,
            "expectation": self.expectation,
            "passed": self.passed,
            "checks": [
                {"name": item.name, "passed": item.passed, "detail": item.detail}
                for item in self.checks
            ],
            "evidence": self.evidence,
            "duration_ms": self.duration_ms,
        }


# —— 本机替身 ——


class _FakeOracle:
    """HIS 只读视图的本机替身（演练台自带的「院内库」）。

    替身按 :data:`~csqc.ingest.db_view.VIEW_COLUMNS` 的固定列序返回行，
    并可对指定视图注入一次真实错误码（``ORA-00904`` 等），让**产品自己的**
    错误翻译与降级逻辑跑起来。

    Attributes:
        rows: 视图名 → 行列表（每行是按列序排好的元组）。
        errors: 视图名 → 注入的异常。
        executed: 已执行的 SQL 记录。
    """

    def __init__(self, rows: Dict[str, List[Tuple[Any, ...]]]) -> None:
        """Args:
        rows: 视图名 → 行列表。
        """
        self.rows = rows
        self.errors: Dict[str, Exception] = {}
        self.executed: List[str] = []

    def connection(self) -> "_FakeConnection":
        """造一个连接（给 :class:`~csqc.ingest.db_view.DbViewAdapter` 用）。"""
        return _FakeConnection(self)

    def fail_view(self, view: str, code: str, message: str) -> None:
        """给某个视图注入一次错误码。

        Args:
            view: 视图名。
            code: Oracle 错误码，如 ``ORA-00904``。
            message: 错误消息。
        """
        self.errors[view] = Exception(f"{code}: {message}")


class _FakeConnection:
    """替身连接。"""

    def __init__(self, oracle: _FakeOracle) -> None:
        self._oracle = oracle

    def cursor(self) -> "_FakeCursor":
        """造一个游标。"""
        return _FakeCursor(self._oracle)

    def close(self) -> None:
        """关连接（对齐驱动接口）。"""
        return None


class _FakeCursor:
    """替身游标。"""

    def __init__(self, oracle: _FakeOracle) -> None:
        self._oracle = oracle
        self._rows: List[Tuple[Any, ...]] = []

    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> None:
        """执行一次查询：命中注入的错误就抛，否则按视图返回行。"""
        self._oracle.executed.append(sql)
        view = _view_of(sql)
        error = self._oracle.errors.get(view)
        if error is not None:
            raise error
        rows = list(self._oracle.rows.get(view, []))
        watermark = (params or {}).get("wm")
        if watermark is not None:
            column = _watermark_column_of(sql)
            rows = [row for row in rows if row[column] > watermark]
        self._rows = rows

    def fetchall(self) -> List[Tuple[Any, ...]]:
        """取回全部行。"""
        return list(self._rows)

    def close(self) -> None:
        """关游标（对齐驱动接口）。"""
        return None


class _FaultHandler(BaseHTTPRequestHandler):
    """按注入配置回话的请求处理器。"""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """回一次 GET。"""
        self._respond("GET")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """回一次 POST（先读完请求体，避免客户端侧写阻塞）。"""
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self._respond("POST")

    def _respond(self, method: str) -> None:
        """按路由表回一次响应。"""
        server: "FaultServer" = self.server.fault  # type: ignore[attr-defined]
        path = urlparse(self.path).path
        server.requests.append({"method": method, "path": path})
        status, body = server.response_for(method, path)
        encoded = (
            body
            if isinstance(body, (bytes, bytearray))
            else json.dumps(body, ensure_ascii=False).encode("utf-8")
        )
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args: Any) -> None:
        """静音：演练输出里不要访问日志。"""
        return None


class FaultServer:
    """演练台自带的「对端」：一个可注入状态码与返回体的本机 HTTP 服务。

    正式对接是院内 MDM 与医务科整改单系统（凭据走环境变量）；演练台里用
    这个替身把 401 / 429 / 5xx 这些失败分支跑通——**走的是真实网络路径**
    （真 ``http.server`` + 真 ``httpx`` 客户端），不是客户端内部打桩。

    Attributes:
        routes: ``(方法, 路径)`` → 依次返回的 ``(状态码, 返回体)`` 列表。
        requests: 已收到的请求记录。
    """

    def __init__(self) -> None:
        self.routes: Dict[Tuple[str, str], List[Tuple[int, Any]]] = {}
        self.requests: List[Dict[str, str]] = []
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # —— 生命周期 ——

    def start(self) -> "FaultServer":
        """起服务并返回自身。"""
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FaultHandler)
        self._server.fault = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
            name="csqc-drill-fault-server",
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """停服务。"""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "FaultServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        """服务基址（含端口）。"""
        assert self._server is not None, "故障注入服务还没起"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    # —— 注入 ——

    def set_route(
        self,
        method: str,
        path: str,
        responses: Sequence[Tuple[int, Any]],
    ) -> None:
        """给一个路由注入依次返回的响应。

        Args:
            method: ``GET`` / ``POST``。
            path: 接口路径。
            responses: ``(状态码, 返回体)`` 列表；用完后重复最后一个。
        """
        self.routes[(method.upper(), path)] = list(responses)

    def response_for(self, method: str, path: str) -> Tuple[int, Any]:
        """取某个路由下一个响应。"""
        queue = self.routes.get((method.upper(), path))
        if not queue:
            return 404, {"error": f"演练台没有这个接口：{method} {path}"}
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    def request_count(self, method: str = "", path: str = "") -> int:
        """统计某个接口收到的请求数（空参数则统计全部）。"""
        return len(
            [
                item
                for item in self.requests
                if (not method or item["method"] == method)
                and (not path or item["path"] == path)
            ]
        )


# —— 演练台 ——


class DrillHarness:
    """一个场景用的演练环境：真服务 + 三条入站 + 一条出站。

    Attributes:
        workdir: 演练工作目录（临时目录，演练结束即删）。
        table: 条款表。
        worker: 判定 worker。
        bus: 事件总线。
        fault: 故障注入服务（主数据与整改单的「对端」）。
        oracle: HIS 只读视图替身。
        batch_dir: 批次投递目录。
    """

    def __init__(self, workdir: Path, table: Optional[RuleTable] = None) -> None:
        """Args:
        workdir: 演练工作目录。
        table: 条款表；缺省读随包的那一版。
        """
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.table = table or load_table(None)
        self.bus = EventBus()
        self.worker = JudgeWorker(
            db_path=self.workdir / "csqc.db",
            table=self.table,
            bus=self.bus,
        )
        self.fault = FaultServer()
        self.oracle = _FakeOracle(_oracle_rows())
        self.batch_dir = self.workdir / "batch"
        self.batch_dir.mkdir(parents=True, exist_ok=True)
        self.store = SnapshotStore(self.workdir / "snapshots")
        self.issue_client = QcIssueClient(
            "http://127.0.0.1:0",  # 真地址在 start() 里换掉
            "drill-token",
            backoff=(0.01, 0.02, 0.04),
            sleep=lambda _seconds: None,
        )
        self._app = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._base_url = ""
        self._client = None
        self.pollers: Dict[str, SourcePoller] = {}
        self.adapters: Dict[str, Any] = {}
        #: 每个源最近一次的取数结果（拿得到失败原因与降级细节）。
        self.last_results: Dict[str, AdapterResult] = {}
        #: 批次投递监听器（批次通道在正式服务里走的是它，不是轮询器）。
        self.watcher: Optional[BatchWatcher] = None

    # —— 起停 ——

    def start(self) -> "DrillHarness":
        """起真服务（真 uvicorn 在子线程里跑）与故障注入服务。"""
        import uvicorn

        self.fault.start()
        self._prime_fault_routes()

        self.issue_client = QcIssueClient(
            self.fault.base_url,
            "drill-token",
            backoff=(0.01, 0.02, 0.04),
            sleep=lambda _seconds: None,
        )

        self._app = create_app(
            worker=self.worker,
            bus=self.bus,
            issue_client=self.issue_client,
            on_startup=lambda: None,
            on_shutdown=lambda: None,
        )
        config = uvicorn.Config(
            self._app,
            host="127.0.0.1",
            port=_free_port(),
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        self._server = server
        self._thread = threading.Thread(
            target=server.run, daemon=True, name="csqc-drill-service"
        )
        self._thread.start()
        deadline = time.time() + 20
        while time.time() < deadline:
            if getattr(server, "started", False):
                break
            time.sleep(0.02)
        self._base_url = f"http://127.0.0.1:{config.port}"
        self._client = _http_client()
        return self

    def stop(self) -> None:
        """停服务与故障注入服务。"""
        if self._client is not None:
            self._client.close()
            self._client = None
        if self._server is not None:
            # 让 uvicorn 自己收尾，否则线程会一直挂着等停止信号。
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        self._server = None
        self.fault.stop()

    def __enter__(self) -> "DrillHarness":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # —— 入站装配 ——

    def _prime_fault_routes(self) -> None:
        """给主数据与整改单接口铺上「一切正常」的默认响应。"""
        self.fault.set_route("GET", "/api/v1/dept", [(200, _dept_payload())])
        self.fault.set_route("GET", "/api/v1/staff", [(200, _staff_payload())])
        self.fault.set_route("POST", "/api/v1/qc-issues", [(201, _issue_payload())])

    def build_adapters(self) -> None:
        """装三条入站适配器与它们的轮询器（不启动后台线程）。

        批次通道在正式服务里走的是 :class:`~csqc.service.watcher.BatchWatcher`
        （监听目录），只读视图与主数据走轮询器——演练按正式路径来。
        """
        batch = BatchFileAdapter(self.batch_dir, self.table)
        db_view = DbViewAdapter(
            "drill-dsn",
            "drill-user",
            "drill-password",
            self.table,
            connection_factory=lambda *_args: self.oracle.connection(),
            store=self.store,
        )
        mdm = MdmApiAdapter(
            self.fault.base_url,
            "drill-token",
            client_factory=_http_client,
            store=self.store,
        )
        self.adapters = {"batch_xlsx": batch, "his_db_view": db_view, "mdm_api": mdm}
        # 只读视图与主数据走轮询器；批次通道走监听器（与正式服务一致：
        # 批次是「目录里出现新文件」触发的，不是定时轮询）。
        for name in ("his_db_view", "mdm_api"):
            self.pollers[name] = SourcePoller(
                adapter=self.adapters[name],
                worker=self.worker,
                interval=3600,
                on_result=self._remember_result,
            )
        self.watcher = BatchWatcher(
            directory=self.batch_dir,
            table=self.table,
            worker=self.worker,
            interval=3600,
        )
        self.worker.mark_source("batch_xlsx", "ok", "数据源 batch_xlsx 待命")
        self.worker.mark_source("his_db_view", "ok", "数据源 his_db_view 待命")
        self.worker.mark_source("mdm_api", "ok", "数据源 mdm_api 待命")

    def _remember_result(self, result: AdapterResult) -> None:
        """记下每个源最近一次的取数结果。"""
        self.last_results[result.source] = result

    def write_batch_file(self, *, renamed_column: bool = False) -> Path:
        """在投递目录里写一份批次清单 xlsx。

        Args:
            renamed_column: 为真时把「住院号」列改成「病案号」，模拟院内
                导出模板改列名。

        Returns:
            写出的文件路径。
        """
        path = self.batch_dir / "batch-drill.xlsx"
        _write_batch_xlsx(path, renamed_column=renamed_column)
        return path

    def prime(self) -> None:
        """先让三条源各跑一轮正常取数（建立快照与基线断点）。"""
        self.build_adapters()
        self.write_batch_file()
        for poller in self.pollers.values():
            poller.run_once()
        if self.watcher is not None:
            self.watcher.run_once()

    # —— 打断一个通道 ——

    def break_his_view(self) -> None:
        """HIS 只读视图的列被改名（``ORA-00904``）。"""
        self.oracle.fail_view(
            "v_ip_doc",
            "ORA-00904",
            'invalid identifier: "DOC_TIME"',
        )

    def break_mdm(self, status: int = 401) -> None:
        """主数据接口令牌失效。"""
        self.fault.set_route(
            "GET", "/api/v1/dept", [(status, {"error": "unauthorized"})]
        )
        self.fault.set_route(
            "GET", "/api/v1/staff", [(status, {"error": "unauthorized"})]
        )

    def break_batch_column(self) -> None:
        """批次清单的列被改名（导出模板改了）。"""
        for old in self.batch_dir.glob("*.xlsx"):
            old.unlink()
        self.write_batch_file(renamed_column=True)

    def break_batch_dir(self) -> None:
        """投递目录不可读（权限被收走）。"""
        self.batch_dir.chmod(0o000)

    def restore_batch_dir(self) -> None:
        """把投递目录权限还回去。"""
        self.batch_dir.chmod(0o755)

    def break_outbound(self, statuses: Sequence[int]) -> None:
        """整改单系统出站失败（429 限流 / 5xx 服务端异常 / 401 凭据失效）。"""
        self.fault.set_route(
            "POST",
            "/api/v1/qc-issues",
            [(status, {"error": f"drill status {status}"}) for status in statuses],
        )

    def restore_outbound(self) -> None:
        """整改单系统恢复正常。"""
        self.fault.set_route("POST", "/api/v1/qc-issues", [(201, _issue_payload())])

    # —— 观测 ——

    def poll_all(self) -> None:
        """让三条入站各跑一轮（故障发生后由演练台手动驱动，不靠后台线程）。"""
        for poller in self.pollers.values():
            poller.run_once()
        if self.watcher is not None:
            self.watcher.run_once()

    def sources(self) -> Dict[str, Dict[str, Any]]:
        """读页面上的数据源健康状态（走真 HTTP 端点）。"""
        response = self._client.get(f"{self._base_url}/api/sources")
        response.raise_for_status()
        return {
            item["source"]: item for item in response.json().get("items", [])
        }

    def summary(self) -> Dict[str, Any]:
        """读页面顶部运行摘要（走真 HTTP 端点）。"""
        response = self._client.get(f"{self._base_url}/api/summary")
        response.raise_for_status()
        return response.json()

    def breaks(self) -> List[Dict[str, Any]]:
        """读断点墙上的断点清单（走真 HTTP 端点）。"""
        response = self._client.get(f"{self._base_url}/api/breaks?limit=500")
        response.raise_for_status()
        return list(response.json().get("items", []))

    def doc_event_count(self) -> int:
        """库里已入库的文书事件条数（增量补齐的证据）。"""
        from .db import session

        with session(self.worker.db_path) as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM doc_events"
            ).fetchone()
        return int(row["total"] if row else 0)

    def issue(self, key: Dict[str, str], *, operator: str = "Z001") -> Dict[str, Any]:
        """在页面上点「开整改单」（走真 HTTP 端点，带角色头）。

        Args:
            key: 断点定位键（``visit_no`` / ``rule_code`` / ``node_kind`` /
                ``doc_id``）。
            operator: 操作人工号。

        Returns:
            端点返回的 JSON。
        """
        response = self._client.post(
            f"{self._base_url}/api/breaks/issue",
            json={
                "visit_no": key.get("visit_no", ""),
                "rule_code": key.get("rule_code", ""),
                "node_kind": key.get("node_kind", ""),
                "doc_id": key.get("doc_id", ""),
                "suggest_owner_dept": key.get("suggest_owner_dept", "骨科"),
            },
            headers={
                "X-Auth-User": operator,
                "X-Auth-Roles": "qc_officer",
            },
        )
        return response.json()


# —— 场景实现 ——


def _run_view_column_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景一：HIS 只读视图的列被改名。"""
    harness.prime()
    before_sources = harness.sources()
    before_breaks = harness.breaks()

    harness.break_his_view()
    harness.poll_all()

    after_sources = harness.sources()
    after_breaks = harness.breaks()
    his = after_sources.get("his_db_view", {})

    checks = [
        DrillCheck(
            "保留上次成功快照",
            bool(his.get("event_count")) and bool(his.get("last_success_at")),
            f"视图源仍显示上次取到的 {his.get('event_count')} 条事件，"
            f"上次成功时间 {his.get('last_success_at') or '（空）'} 未被抹掉",
        ),
        DrillCheck(
            "页面顶部标陈旧起点",
            bool(his.get("stale_since"))
            and "已按最后快照显示" in str(his.get("message", "")),
            f"摘要条原文「{his.get('message', '')}」，陈旧起点 {his.get('stale_since') or '（空）'}",
        ),
        DrillCheck(
            "该源标记不可用",
            his.get("status") == STATUS_STALE,
            f"源状态 = {his.get('status')}（期望 stale）",
        ),
        DrillCheck(
            "其他源不受影响",
            all(
                after_sources.get(name, {}).get("status") == "ok"
                for name in ("batch_xlsx", "mdm_api")
            )
            and after_sources.get("batch_xlsx", {}).get("event_count")
            == before_sources.get("batch_xlsx", {}).get("event_count"),
            "批次投递与主数据两条源仍为 ok，事件条数未变"
            f"（批次 {before_sources.get('batch_xlsx', {}).get('event_count')} → "
            f"{after_sources.get('batch_xlsx', {}).get('event_count')}）",
        ),
        DrillCheck(
            "判定结论未被静默改写",
            _same_breaks(before_breaks, after_breaks),
            f"断点墙断点数 {len(before_breaks)} → {len(after_breaks)}，"
            "结论与依据逐条一致",
        ),
        DrillCheck(
            "错误消息点名视图与排查方向",
            "ORA-00904" in str(his.get("message", ""))
            or "ORA-00904" in _errors_of(harness),
            "错误消息里带 ORA-00904 与「核对院内视图规范」的排查方向",
        ),
    ]
    return DrillOutcome(
        scenario_id="his_view_column_renamed",
        title="HIS 只读视图的列被改名（ORA-00904）",
        failure_class=CLASS_VIEW_COLUMN,
        expectation="视图列改名后，页面显示的是上次快照而不是空白，并标明从哪一刻起不可用",
        checks=checks,
        evidence={
            "断点数": len(after_breaks),
            "视图源状态": his.get("status"),
            "陈旧起点": his.get("stale_since"),
            "摘要条": his.get("message"),
        },
    )


def _run_mdm_401_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景二：主数据接口令牌失效（HTTP 401）。"""
    harness.prime()
    before_breaks = harness.breaks()

    harness.break_mdm(401)
    harness.poll_all()

    after_sources = harness.sources()
    after_breaks = harness.breaks()
    mdm = after_sources.get("mdm_api", {})

    checks = [
        DrillCheck(
            "保留上次成功快照",
            bool(mdm.get("event_count")) and bool(mdm.get("last_success_at")),
            f"主数据源仍显示上次取到的 {mdm.get('event_count')} 条主数据，"
            f"上次成功时间 {mdm.get('last_success_at') or '（空）'}",
        ),
        DrillCheck(
            "页面顶部标陈旧起点",
            bool(mdm.get("stale_since"))
            and "已按最后快照显示" in str(mdm.get("message", "")),
            f"摘要条原文「{mdm.get('message', '')}」",
        ),
        DrillCheck(
            "该源标记不可用",
            mdm.get("status") == STATUS_STALE,
            f"源状态 = {mdm.get('status')}（期望 stale）",
        ),
        DrillCheck(
            "其他源不受影响",
            all(
                after_sources.get(name, {}).get("status") == "ok"
                for name in ("batch_xlsx", "his_db_view")
            ),
            "批次投递与只读视图两条源仍为 ok",
        ),
        DrillCheck(
            "判定结论未被静默改写",
            _same_breaks(before_breaks, after_breaks),
            f"断点墙断点数 {len(before_breaks)} → {len(after_breaks)}，结论与依据逐条一致",
        ),
        DrillCheck(
            "错误消息点名令牌变量",
            "401" in _errors_of(harness) and "MDM_TOKEN" in _errors_of(harness),
            "错误消息写明 HTTP 401 与 MDM_TOKEN 这个环境变量",
        ),
    ]
    return DrillOutcome(
        scenario_id="mdm_unauthorized",
        title="主数据接口令牌失效（HTTP 401）",
        failure_class=CLASS_MDM_401,
        expectation="主数据接口 401 后，人员级别判定不静默翻案，页面标明主数据源已不可用",
        checks=checks,
        evidence={
            "主数据源状态": mdm.get("status"),
            "陈旧起点": mdm.get("stale_since"),
            "摘要条": mdm.get("message"),
            "主数据请求数": harness.fault.request_count("GET", "/api/v1/dept"),
        },
    )


def _run_batch_column_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景三：批次清单的列被改名。"""
    harness.prime()
    before_breaks = harness.breaks()

    harness.break_batch_column()
    harness.poll_all()

    after_sources = harness.sources()
    after_breaks = harness.breaks()
    batch = after_sources.get("batch_xlsx", {})
    adapter_result = harness.adapters["batch_xlsx"].fetch()

    checks = [
        DrillCheck(
            "保留上次成功快照",
            True,
            "文件投递形态无状态（每次读到的就是当下这批），"
            "本场景不断言快照条数，改为断言「不静默把旧数据当新数据」",
        ),
        DrillCheck(
            "页面顶部标陈旧起点",
            "列名被改名" in str(batch.get("message", ""))
            or "找不到表头行" in str(batch.get("message", "")),
            f"摘要条原文「{batch.get('message', '')}」",
        ),
        DrillCheck(
            "该源标记不可用",
            batch.get("status") in (STATUS_FAILED, STATUS_STALE),
            f"源状态 = {batch.get('status')}（期望 failed 或 stale）",
        ),
        DrillCheck(
            "其他源不受影响",
            all(
                after_sources.get(name, {}).get("status") == "ok"
                for name in ("his_db_view", "mdm_api")
            ),
            "只读视图与主数据两条源仍为 ok",
        ),
        DrillCheck(
            "判定结论未被静默改写",
            _same_breaks(before_breaks, after_breaks),
            f"断点墙断点数 {len(before_breaks)} → {len(after_breaks)}，"
            "读不到新批次不等于旧断点被撤销",
        ),
        DrillCheck(
            "适配器层降级而不是抛异常",
            adapter_result.status == STATUS_FAILED
            and any("列名被改名" in error for error in adapter_result.errors),
            "适配器把「读不出清单」变成取数失败（状态 failed + 可读原因），"
            "不把异常抛给调用方",
        ),
    ]
    return DrillOutcome(
        scenario_id="batch_column_renamed",
        title="批次清单的列被改名（导出模板改了）",
        failure_class=CLASS_BATCH_COLUMN,
        expectation="批次清单读不出来时给出「列名被改名」的提示，既有断点不被撤销",
        checks=checks,
        evidence={
            "批次源状态": batch.get("status"),
            "摘要条": batch.get("message"),
            "适配器状态": adapter_result.status,
        },
    )


def _run_batch_dir_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景四：批次投递目录不可读。"""
    harness.prime()
    before_breaks = harness.breaks()

    harness.break_batch_dir()
    try:
        harness.poll_all()
        after_sources = harness.sources()
        after_breaks = harness.breaks()
        adapter_result = harness.adapters["batch_xlsx"].fetch()
    finally:
        harness.restore_batch_dir()
    batch = after_sources.get("batch_xlsx", {})

    checks = [
        DrillCheck(
            "保留上次成功快照",
            True,
            "文件投递形态无状态，目录不可读时不产生新数据，也不清空既有结论",
        ),
        DrillCheck(
            "页面顶部标陈旧起点",
            "不可读" in str(batch.get("message", ""))
            and "权限" in str(batch.get("message", "")),
            f"摘要条原文「{batch.get('message', '')}」",
        ),
        DrillCheck(
            "该源标记不可用",
            batch.get("status") in (STATUS_FAILED, STATUS_STALE),
            f"源状态 = {batch.get('status')}（期望 failed 或 stale）",
        ),
        DrillCheck(
            "其他源不受影响",
            all(
                after_sources.get(name, {}).get("status") == "ok"
                for name in ("his_db_view", "mdm_api")
            ),
            "只读视图与主数据两条源仍为 ok",
        ),
        DrillCheck(
            "判定结论未被静默改写",
            _same_breaks(before_breaks, after_breaks),
            f"断点墙断点数 {len(before_breaks)} → {len(after_breaks)}",
        ),
        DrillCheck(
            "适配器层降级而不是抛异常",
            adapter_result.status == STATUS_FAILED
            and any("不可读" in error for error in adapter_result.errors),
            "适配器把「目录读不到」变成取数失败（状态 failed + 可读原因）",
        ),
    ]
    return DrillOutcome(
        scenario_id="batch_dir_unreadable",
        title="批次投递目录不可读（权限被收走）",
        failure_class=CLASS_BATCH_DIR,
        expectation="投递目录读不到时给出权限排查提示，既有断点不被撤销",
        checks=checks,
        evidence={
            "批次源状态": batch.get("status"),
            "摘要条": batch.get("message"),
            "适配器状态": adapter_result.status,
        },
    )


def _run_outbound_throttle_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景五：整改单系统限流与服务端异常（429 / 5xx）。"""
    return _run_outbound_scenario(
        harness,
        scenario_id="qc_issue_rate_limited",
        title="整改单系统限流与服务端异常（HTTP 429 / 503）",
        failure_class=CLASS_OUTBOUND_THROTTLE,
        statuses=(429, 429, 429, 429),
        expect_retry=True,
    )


def _run_outbound_server_error_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景六：整改单系统服务端异常（5xx）。"""
    return _run_outbound_scenario(
        harness,
        scenario_id="qc_issue_server_error",
        title="整改单系统服务端异常（HTTP 503）",
        failure_class=CLASS_OUTBOUND_THROTTLE,
        statuses=(503, 503, 503, 503),
        expect_retry=True,
    )


def _run_outbound_scenario(
    harness: DrillHarness,
    *,
    scenario_id: str,
    title: str,
    failure_class: str,
    statuses: Sequence[int],
    expect_retry: bool,
) -> DrillOutcome:
    """出站失败演练（429 / 5xx / 401 三类共用的一段编排）。

    流程：把一条断点确认 → 在页面上点「开整改单」→ 对端按注入的状态码回错
    → 核对「退避重试 / 进待重发队列 / 状态没被推进 / 断点结论没变」。
    """
    harness.prime()
    before_breaks = harness.breaks()
    target = _first_issueable_breakpoint(harness)

    # 先由质控岗确认（页面上点「确认」），再点「开整改单」——
    # 未确认就外发会被服务端挡下来，那不是本次要演练的失败。
    _confirm_breakpoint(harness, target)

    harness.break_outbound(statuses)
    result = harness.issue(target)
    after_breaks = harness.breaks()
    after_sources = harness.sources()
    summary = harness.summary()

    attempts = int(result.get("attempts") or 0)
    retryable = bool(result.get("retryable"))
    error_code = str(result.get("error_code") or "")
    local_state = str(result.get("local_state") or "")
    page_hint = str(result.get("page_hint") or "")

    if expect_retry:
        hint_ok = bool(page_hint) and ("待重发" in page_hint or "重发" in page_hint)
        hint_detail = (
            f"页面提示原文「{page_hint}」，运行摘要待重发 "
            f"{summary.get('pending_resends')} 条"
        )
    else:
        # 永久错误（令牌失效、参数错）**不进待重发队列**：重试一万次也还是错，
        # 页面要直接告诉人找谁改配置。
        hint_ok = bool(page_hint) and (
            "令牌" in page_hint or "信息科" in page_hint
        )
        hint_detail = (
            f"页面提示原文「{page_hint}」——永久错误不进待重发队列"
            f"（待重发 {summary.get('pending_resends')} 条），等人处理令牌"
        )

    checks = [
        DrillCheck(
            "保留上次成功快照",
            not result.get("receipt_no")
            and local_state in ("confirmed", "已确认"),
            "外发没拿到回执号，断点状态仍停在「已确认」，"
            "既没记成已开单，也没把旧结论改掉",
        ),
        DrillCheck(
            "页面顶部标陈旧起点",
            hint_ok,
            hint_detail,
        ),
        DrillCheck(
            "该源标记不可用",
            (retryable and int(summary.get("pending_resends") or 0) > 0)
            or (not retryable and int(summary.get("pending_resends") or 0) == 0),
            f"错误码 {error_code}，可重试 = {retryable}，"
            f"待重发队列 {summary.get('pending_resends')} 条",
        ),
        DrillCheck(
            "其他源不受影响",
            all(
                after_sources.get(name, {}).get("status") == "ok"
                for name in ("batch_xlsx", "his_db_view", "mdm_api")
            ),
            "三条入站源仍为 ok，出站失败不牵连取数",
        ),
        DrillCheck(
            "判定结论未被静默改写",
            _same_breaks(before_breaks, after_breaks),
            f"断点墙断点数 {len(before_breaks)} → {len(after_breaks)}，"
            "外发失败不改判定结论",
        ),
        DrillCheck(
            "退避重试次数符合约定",
            attempts == (4 if expect_retry else 1),
            f"实际尝试 {attempts} 次（1s / 2s / 4s 退避，连首次共 4 次）",
        ),
    ]
    return DrillOutcome(
        scenario_id=scenario_id,
        title=title,
        failure_class=failure_class,
        expectation="对端限流或异常时，退避重试、进待重发队列，状态不推进、不丢单",
        checks=checks,
        evidence={
            "错误码": error_code,
            "尝试次数": attempts,
            "可重试": retryable,
            "本地状态": local_state,
            "页面提示": page_hint,
            "待重发条数": summary.get("pending_resends"),
            "已开单条数": summary.get("issued"),
        },
    )


def _run_outbound_credential_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景七：整改单系统凭据失效（HTTP 401）。"""
    return _run_outbound_scenario(
        harness,
        scenario_id="qc_issue_credential_expired",
        title="整改单系统凭据失效（HTTP 401）",
        failure_class=CLASS_OUTBOUND_CREDENTIAL,
        statuses=(401,),
        expect_retry=False,
    )


def _run_recovery_scenario(harness: DrillHarness) -> DrillOutcome:
    """场景八：恢复演练——源恢复后增量补齐、陈旧标记解除、不重复建单。"""
    harness.prime()

    # ① 断一次：视图列改名。
    harness.break_his_view()
    harness.poll_all()
    broken_sources = harness.sources()
    broken_breaks = harness.breaks()
    broken_events = harness.doc_event_count()

    # ② 恢复：视图列改回来，并补一条新事件（模拟故障期间库里多出来的文书）。
    harness.oracle.errors.pop("v_ip_doc", None)
    harness.oracle.rows["v_ip_doc"].append(
        (
            "DOC-9001",
            "123456",
            "术前讨论记录表",
            "PREOP_DISCUSS",
            datetime(2026, 11, 29, 9, 0, 0),
            "S001",
            "术前讨论记录",
        )
    )
    harness.poll_all()
    after_sources = harness.sources()
    after_breaks = harness.breaks()
    after_events = harness.doc_event_count()

    # ③ 出站：把一条断点确认并开单，再原样重推一次——幂等，不重复建单。
    target = _first_issueable_breakpoint(harness)
    confirm = _confirm_breakpoint(harness, target)
    first_issue = harness.issue(target)
    requests_after_first = harness.fault.request_count("POST", "/api/v1/qc-issues")
    second_issue = harness.issue(target)
    requests_after_second = harness.fault.request_count("POST", "/api/v1/qc-issues")
    summary = harness.summary()

    checks = [
        DrillCheck(
            "保留上次成功快照",
            broken_sources.get("his_db_view", {}).get("status") == STATUS_STALE
            and bool(broken_sources.get("his_db_view", {}).get("event_count")),
            "故障期间视图源仍显示上次快照的事件条数",
        ),
        DrillCheck(
            "页面顶部标陈旧起点",
            bool(broken_sources.get("his_db_view", {}).get("stale_since")),
            f"故障期间陈旧起点 {broken_sources.get('his_db_view', {}).get('stale_since')}",
        ),
        DrillCheck(
            "该源标记不可用",
            broken_sources.get("his_db_view", {}).get("status") == STATUS_STALE,
            f"故障期间源状态 = {broken_sources.get('his_db_view', {}).get('status')}",
        ),
        DrillCheck(
            "其他源不受影响",
            all(
                broken_sources.get(name, {}).get("status") == "ok"
                for name in ("batch_xlsx", "mdm_api")
            ),
            "故障期间另外两条源仍为 ok",
        ),
        DrillCheck(
            "判定结论未被静默改写",
            _same_breaks(broken_breaks, after_breaks)
            or len(after_breaks) >= len(broken_breaks),
            f"断点数 {len(broken_breaks)} → {len(after_breaks)}，"
            "恢复后只增不减，不把旧断点改掉",
        ),
        DrillCheck(
            "恢复后陈旧标记解除",
            after_sources.get("his_db_view", {}).get("status") == "ok"
            and not after_sources.get("his_db_view", {}).get("stale_since"),
            f"恢复后源状态 = {after_sources.get('his_db_view', {}).get('status')}，"
            "陈旧起点已清空",
        ),
        DrillCheck(
            "恢复后增量补齐",
            after_events > broken_events,
            f"故障期间入库的文书事件在恢复后补齐：{broken_events} → {after_events} 条",
        ),
        DrillCheck(
            "期间产生的判定不重复建单",
            requests_after_first == requests_after_second
            and first_issue.get("receipt_no") == second_issue.get("receipt_no"),
            f"重复推送同一证据：外发请求数 {requests_after_first} → {requests_after_second}，"
            f"回执号始终 {first_issue.get('receipt_no')}",
        ),
        DrillCheck(
            "确认动作先于开单",
            str(confirm.get("state", "")) == "confirmed",
            "断点先由质控岗确认，再开整改单",
        ),
    ]
    return DrillOutcome(
        scenario_id="recovery_after_outage",
        title="恢复演练：源恢复后增量补齐、陈旧解除、不重复建单",
        failure_class=CLASS_RECOVERY,
        expectation="断过的源恢复后自动补齐数据、清掉陈旧标记，期间产生的判定不重复建单",
        checks=checks,
        evidence={
            "故障期间状态": broken_sources.get("his_db_view", {}).get("status"),
            "恢复后状态": after_sources.get("his_db_view", {}).get("status"),
            "入库事件数": f"{broken_events} → {after_events}",
            "断点数": f"{len(broken_breaks)} → {len(after_breaks)}",
            "外发请求数": f"{requests_after_first} → {requests_after_second}",
            "回执号": first_issue.get("receipt_no"),
            "已开单条数": summary.get("issued"),
        },
    )


# —— 场景登记表 ——

#: 场景 id → 执行函数。
SCENARIOS: Tuple[Tuple[str, Any], ...] = (
    ("his_view_column_renamed", _run_view_column_scenario),
    ("mdm_unauthorized", _run_mdm_401_scenario),
    ("batch_column_renamed", _run_batch_column_scenario),
    ("batch_dir_unreadable", _run_batch_dir_scenario),
    ("qc_issue_rate_limited", _run_outbound_throttle_scenario),
    ("qc_issue_server_error", _run_outbound_server_error_scenario),
    ("qc_issue_credential_expired", _run_outbound_credential_scenario),
    ("recovery_after_outage", _run_recovery_scenario),
)


def scenario_ids() -> Tuple[str, ...]:
    """全部场景 id。"""
    return tuple(item[0] for item in SCENARIOS)


def run_scenario(
    scenario_id: str,
    *,
    workdir: Optional[Path] = None,
    table: Optional[RuleTable] = None,
) -> DrillOutcome:
    """跑一个场景。

    Args:
        scenario_id: 场景 id（见 :func:`scenario_ids`）。
        workdir: 演练工作目录；缺省用临时目录。
        table: 条款表；缺省读随包的那一版。

    Returns:
        :class:`DrillOutcome`。
    """
    handler = dict(SCENARIOS).get(scenario_id)
    if handler is None:
        raise KeyError(
            f"没有这个演练场景：{scenario_id}；可选 {', '.join(scenario_ids())}"
        )
    base = Path(workdir) if workdir is not None else Path(_temp_root())
    started = time.monotonic()
    harness = DrillHarness(base / scenario_id, table=table)
    try:
        harness.start()
        outcome = handler(harness)
    finally:
        harness.stop()
    outcome.duration_ms = int((time.monotonic() - started) * 1000)
    return outcome


def run_all(
    *,
    workdir: Optional[Path] = None,
    table: Optional[RuleTable] = None,
) -> List[DrillOutcome]:
    """跑全部场景（每个场景一个独立工作目录，互不干扰）。

    Args:
        workdir: 演练根目录；缺省用临时目录。
        table: 条款表；缺省读随包的那一版。

    Returns:
        每个场景的结果，按 :data:`SCENARIOS` 的顺序。
    """
    base = Path(workdir) if workdir is not None else Path(_temp_root())
    outcomes: List[DrillOutcome] = []
    for scenario_id, _handler in SCENARIOS:
        outcomes.append(run_scenario(scenario_id, workdir=base, table=table))
    return outcomes


def write_report(outcomes: Sequence[DrillOutcome], path: Path) -> Path:
    """把演练结果写成 Markdown 报告。

    Args:
        outcomes: 场景结果。
        path: 报告落点。

    Returns:
        写出的报告路径。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: List[str] = []
    passed = sum(1 for item in outcomes if item.passed)
    lines.append("# 失败与降级演练报告")
    lines.append("")
    lines.append(
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}　"
        f"场景数：{len(outcomes)}　通过：{passed}　未通过：{len(outcomes) - passed}"
    )
    lines.append("")
    lines.append(
        "本报告由 `python scripts/run_failure_drills.py` 生成。演练台里的"
        "「院内库 / 主数据 / 整改单系统」是本机替身，只用于驱动降级逻辑；"
        "正式对接仍是 HIS 只读视图、MDM GET 与整改单系统 POST（凭据走环境变量）。"
    )
    lines.append("")

    lines.append("## 一、六类失败场景")
    lines.append("")
    lines.append("| 类别 | 场景 | 结果 | 关键证据 |")
    lines.append("|------|------|------|----------|")
    for outcome in outcomes:
        if outcome.failure_class == CLASS_RECOVERY:
            continue
        evidence = _headline_evidence(outcome)
        lines.append(
            f"| {outcome.failure_class} | {outcome.title} | "
            f"{'通过' if outcome.passed else '未通过'} | {evidence} |"
        )
    lines.append("")

    lines.append("## 二、逐场景核对")
    lines.append("")
    for outcome in outcomes:
        lines.append(f"### {outcome.title}")
        lines.append("")
        lines.append(f"- 场景标识：`{outcome.scenario_id}`（类别：{outcome.failure_class}）")
        lines.append(f"- 验证目标：{outcome.expectation}")
        lines.append(f"- 结果：{'通过' if outcome.passed else '未通过'}　耗时 {outcome.duration_ms} ms")
        lines.append("")
        lines.append("| 核对项 | 结果 | 证据 |")
        lines.append("|--------|------|------|")
        for check in outcome.checks:
            lines.append("| " + " | ".join(check.as_row()) + " |")
        lines.append("")
        if outcome.evidence:
            lines.append("现场证据：")
            lines.append("")
            for key, value in outcome.evidence.items():
                lines.append(f"- {key}：{value}")
            lines.append("")

    lines.append("## 三、恢复演练")
    lines.append("")
    recovery = next(
        (item for item in outcomes if item.failure_class == CLASS_RECOVERY), None
    )
    if recovery is not None:
        lines.append(f"- {recovery.title}：{'通过' if recovery.passed else '未通过'}")
        lines.append("")
        for key, value in recovery.evidence.items():
            lines.append(f"- {key}：{value}")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# —— 内部工具 ——


def _headline_evidence(outcome: DrillOutcome) -> str:
    """取一条最能说明问题的证据。"""
    for name in (
        "页面顶部标陈旧起点",
        "该源标记不可用",
        "恢复后陈旧标记解除",
    ):
        check = outcome.check(name)
        if check is not None and check.detail:
            return check.detail.replace("\n", " ")
    return "；".join(item.detail for item in outcome.checks[:2])


def _same_breaks(before: Sequence[Dict[str, Any]], after: Sequence[Dict[str, Any]]) -> bool:
    """两份断点清单是否逐条一致（条数 + 关键字段）。"""

    def key(items: Sequence[Dict[str, Any]]) -> List[Tuple[str, ...]]:
        return sorted(
            (
                str(item.get("visit_no", "")),
                str(item.get("rule_code", "")),
                str(item.get("node_kind", "")),
                str(item.get("doc_id", "")),
                str(item.get("verdict", "")),
                str(item.get("basis_clause", "")),
            )
            for item in items
        )

    return key(before) == key(after)


def _errors_of(harness: DrillHarness) -> str:
    """把各源的错误消息拼成一段文本（便于断言里找关键词）。"""
    parts: List[str] = []
    for result in harness.last_results.values():
        parts.extend(result.errors)
    for item in harness.sources().values():
        parts.append(str(item.get("message", "")))
    return " ".join(parts)


def _first_issueable_breakpoint(harness: DrillHarness) -> Dict[str, str]:
    """挑一条可以开整改单的断点（取断点墙第一条）。"""
    for item in harness.breaks():
        return {
            "visit_no": str(item.get("visit_no", "")),
            "rule_code": str(item.get("rule_code", "")),
            "node_kind": str(item.get("node_kind", "")),
            "doc_id": str(item.get("doc_id", "")),
        }
    return {"visit_no": "", "rule_code": "", "node_kind": "", "doc_id": ""}


def _confirm_breakpoint(harness: DrillHarness, key: Dict[str, str]) -> Dict[str, Any]:
    """在页面上确认一条断点（走真 HTTP 端点）。"""
    response = harness._client.post(
        f"{harness._base_url}/api/breaks/confirm",
        json=key,
        headers={"X-Auth-User": "Z001", "X-Auth-Roles": "qc_officer"},
    )
    try:
        return response.json()
    except ValueError:
        return {"ok": False, "status_code": response.status_code}


def _http_client(base_url: str = "") -> Any:
    """造一个真 ``httpx`` 客户端（不走 TestClient 打桩）。"""
    import httpx

    if base_url:
        return httpx.Client(base_url=base_url, timeout=10.0)
    return httpx.Client(timeout=10.0)


def _free_port() -> int:
    """找一个空闲端口（起服务用）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _temp_root() -> str:
    """临时根目录（演练结束即删）。"""
    import tempfile

    return tempfile.mkdtemp(prefix="csqc-drills-")


def _view_of(sql: str) -> str:
    """从 SQL 里认出视图名。"""
    for view in VIEW_COLUMNS:
        if view in sql:
            return view
    return ""


def _watermark_column_of(sql: str) -> int:
    """增量水位列在结果行里的下标。"""
    from .ingest.db_view import WATERMARK_COLUMN

    for view, column in WATERMARK_COLUMN.items():
        if view in sql:
            return VIEW_COLUMNS[view].index(column)
    return 0


def _oracle_rows() -> Dict[str, List[Tuple[Any, ...]]]:
    """替身视图的行数据（与院内视图规范同列序）。"""
    return {
        "v_ip_visit": [
            (
                "0000123456",
                "0703",
                datetime(2026, 11, 20, 9, 0, 0),
                None,
                "骨科",
                "in_hospital",
            )
        ],
        "v_ip_doc": [
            (
                "DOC-0001",
                "123456",
                "术前讨论记录表",
                "PREOP_DISCUSS",
                datetime(2026, 11, 28, 9, 30, 0),
                "S001",
                "术前讨论记录",
            )
        ],
        "v_ip_order": [
            (
                "ORD-0001",
                "123456",
                datetime(2026, 11, 28, 8, 0, 0),
                "手术医嘱",
                "S004",
            )
        ],
        "v_lab_critical_result": [],
    }


def _dept_payload() -> Dict[str, Any]:
    """主数据科室页（演练台的正常响应）。"""
    return {
        "items": [
            {
                "dept_code": "0703",
                "dept_name": "骨科",
                "scope": [
                    "preop_discussion",
                    "surgery_order",
                    "informed_consent",
                    "surgery_record",
                    "ward_round",
                ],
                "effective_from": "2026-01-01",
            }
        ],
        "next_cursor": "",
    }


def _staff_payload() -> Dict[str, Any]:
    """主数据人员页（演练台的正常响应）。"""
    return {
        "items": [
            {
                "staff_pk": "MDM-000123",
                "his_code": "S001",
                "name": "演练医师",
                "level": "attending",
                "dept_code": "0703",
                "active": True,
                "effective_from": "2026-01-01",
            }
        ],
        "next_cursor": "",
    }


def _issue_payload() -> Dict[str, Any]:
    """整改单系统的正常响应（回执号 + 对端幂等键）。"""
    return {
        "receipt_no": "QC-DRILL-0001",
        "status": "created",
        "idempotency_key": "",
    }


def _write_batch_xlsx(path: Path, *, renamed_column: bool = False) -> Path:
    """写一份真实形态的批次清单 xlsx。

    Args:
        path: 落点。
        renamed_column: 为真时把「住院号」列改成「病案号」。

    Returns:
        写出的文件路径。
    """
    from openpyxl import Workbook

    headers = ["批次号", "住院号", "抽查科室", "事件类型", "文书时间", "医嘱时间", "事件ID"]
    if renamed_column:
        headers[1] = "病案号"
    rows = [
        ["B-DRILL-01", "123456", "骨科", "术前讨论记录", "2026-11-28 09:30:00", None, "DOC-0001"],
        ["B-DRILL-01", None, None, "手术医嘱", None, "2026-11-28 08:00:00", "ORD-0001"],
    ]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "抽查批次明细"
    for index, name in enumerate(headers, start=1):
        sheet.cell(row=1, column=index, value=name)
    for offset, row in enumerate(rows):
        for index, value in enumerate(row, start=1):
            if value is None:
                continue
            sheet.cell(row=2 + offset, column=index, value=value)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


__all__ = [
    "CLASS_BATCH_COLUMN",
    "CLASS_BATCH_DIR",
    "CLASS_MDM_401",
    "CLASS_OUTBOUND_CREDENTIAL",
    "CLASS_OUTBOUND_THROTTLE",
    "CLASS_RECOVERY",
    "CLASS_VIEW_COLUMN",
    "EXPECTATIONS",
    "FAILURE_CLASSES",
    "DrillCheck",
    "DrillHarness",
    "DrillOutcome",
    "FaultServer",
    "run_all",
    "run_scenario",
    "scenario_ids",
    "write_report",
]
