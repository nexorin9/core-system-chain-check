#!/usr/bin/env python3
"""四角色协作闭环剧本演示：一条命令把整条链走一遍并出运行摘要。

这条链是本产品**协作模型**的完整样子：

.. code-block:: text

    判定落库 → 质控岗确认 → 医务科开整改单（拿回执号）→ 科室标记整改中
    → 质控岗复核关闭 → 状态回流到页面与审计

脚本会起一个**真 uvicorn 服务**（本机随机端口），把剧本按真 HTTP 接口跑
一遍，顺带把四条边界逐条验掉：未确认不外发、越权推进被拒、已开单不可
撤回、重复开单只出一张单。

整改单系统用的是**本机回环地址上的替身**（真 HTTP 栈 + 真 ``httpx``
客户端），只作**测试数据层**；正式对接是院内医务科整改单系统的
``POST /api/v1/qc-issues``，凭据走环境变量（``QC_ISSUE_BASE_URL`` /
``QC_ISSUE_TOKEN``），把这两个变量指到真实系统即可，本产品代码不改。

用法：

.. code-block:: bash

    python scripts/demo_workflow_e2e.py
    python scripts/demo_workflow_e2e.py --out reports/workflow-e2e.md

产物：``reports/workflow-e2e.md``（协作闭环剧本运行摘要）。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from csqc import db  # noqa: E402
from csqc.ingest.file_drop import read_batch  # noqa: E402
from csqc.issues.client import QcIssueClient  # noqa: E402
from csqc.rules.table import load_table  # noqa: E402
from csqc.service.app import create_app  # noqa: E402
from csqc.service.bus import EventBus  # noqa: E402
from csqc.service.worker import JudgeWorker  # noqa: E402
from csqc.workflow.scenario import (  # noqa: E402
    Target,
    render_workflow_report,
    run_workflow_scenario,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BATCH = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"
DEFAULT_OUT = PROJECT_ROOT / "reports" / "workflow-e2e.md"
DEFAULT_DB = PROJECT_ROOT / "data" / "demo-workflow-e2e.db"


class _Handler(BaseHTTPRequestHandler):
    """整改单系统替身的请求处理器。"""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """回一次 POST。"""
        stub: "_StubServer" = self.server.stub  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = {}
        stub.requests.append(payload if isinstance(payload, dict) else {})

        status, body = stub.response_for()
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args: Any) -> None:
        """静音：演示输出里不要服务器的访问日志。"""
        return None


class _StubServer:
    """医务科整改单系统的本地替身（自带对端幂等）。"""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.receipts: Dict[str, str] = {}
        self._counter = 0
        self._server: Any = None
        self._thread: Any = None

    def start(self) -> "_StubServer":
        """起服务并返回自身。"""
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.stub = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="stub-qc-issue"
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

    @property
    def base_url(self) -> str:
        """服务基址（含端口）。"""
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def response_for(self) -> Tuple[int, Dict[str, Any]]:
        """给出一次请求的 ``(状态码, 返回体)``。"""
        key = str(self.requests[-1].get("idempotency_key", ""))
        if key and key in self.receipts:
            return 200, {
                "receipt_no": self.receipts[key],
                "status": "duplicate",
                "idempotency_key": key,
            }
        self._counter += 1
        receipt_no = f"QC-DEMO-{self._counter:04d}"
        if key:
            self.receipts[key] = receipt_no
        return 201, {
            "receipt_no": receipt_no,
            "status": "created",
            "idempotency_key": key,
        }


def _serve(app) -> Tuple[Any, int]:
    """在随机端口真起一个 uvicorn 服务，返回 ``(server, port)``。"""
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("uvicorn 未能按时启动")
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, port


def _first_breakpoint(db_path: Path) -> Target:
    """取库里第一条断点（剧本针对它）。"""
    connection = db.init_db(db_path)
    try:
        row = connection.execute(
            """
            SELECT visit_no, rule_code, node_kind, doc_id
              FROM breakpoints ORDER BY id LIMIT 1
            """
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise RuntimeError("库里没有断点：先判一批再跑剧本")
    return Target(
        visit_no=str(row["visit_no"]),
        rule_code=str(row["rule_code"]),
        node_kind=str(row["node_kind"]),
        doc_id=str(row["doc_id"]),
    )


def main(argv: Optional[List[str]] = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="四角色协作闭环剧本演示")
    parser.add_argument(
        "--batch",
        type=Path,
        default=DEFAULT_BATCH,
        help="批次清单 xlsx（默认 tests/samples/batch_sample.xlsx）",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB,
        help="演示用本地库路径（默认 data/demo-workflow-e2e.db）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="运行摘要输出路径（默认 reports/workflow-e2e.md）",
    )
    args = parser.parse_args(argv)

    if args.db.exists():
        args.db.unlink()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)

    table = load_table(None)
    batch = read_batch(args.batch, table)
    bus = EventBus()
    worker = JudgeWorker(db_path=args.db, table=table, bus=bus)
    summary = worker.process_events(
        batch.events,
        source="batch_xlsx",
        batch_no="BATCH-E2E",
        visit_depts=getattr(batch, "visit_depts", None),
    )
    target = _first_breakpoint(args.db)
    print(
        f"判定完成：住院 {summary.visits} 例 / 断点 {summary.breakpoints} 条；"
        f"剧本针对 {target.label()}"
    )

    stub = _StubServer().start()
    issue_client = QcIssueClient(
        stub.base_url,
        "demo-token",
        sleep=lambda seconds: None,
    )
    app = create_app(worker=worker, bus=bus, issue_client=issue_client)
    server, port = _serve(app)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15.0) as client:
            result = run_workflow_scenario(
                client,
                target,
                outbound_counter=lambda: len(stub.requests),
            )
    finally:
        server.should_exit = True
        time.sleep(0.3)
        stub.stop()

    report = render_workflow_report(
        result,
        environment=(
            "本机 uvicorn（随机端口）+ 本机回环的整改单系统替身"
            "（真 http.server + 真 httpx）；院内 HIS 库表与整改单系统凭据未开放"
        ),
        clause_version=table.version,
    )
    args.out.write_text(report, encoding="utf-8")

    for step in result.steps:
        mark = "[OK]" if step.passed else "[!!]"
        print(
            f"{mark} 第 {step.index} 步 {step.title}："
            f"HTTP {step.status_code}（期望 {step.expected_status}）"
            f"｜{step.state_before or '—'} → {step.state_after or '—'}"
        )
    for boundary in result.boundaries:
        mark = "[OK]" if boundary.passed else "[!!]"
        print(f"{mark} 边界 {boundary.title}：{boundary.observed}")
    print(f"运行摘要已写入 {args.out}")
    if not result.passed:
        for problem in result.failures:
            print(f"未通过：{problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
