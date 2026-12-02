#!/usr/bin/env python3
"""整改单闭环演示脚本（一条命令跑通「确认 → 外发 → 回执 → 待重发 → 重放」）。

这条路径是本产品**唯一的真实业务状态变更点**：质控员确认后，医务科的工单
系统里真多了一张整改单。脚本把整条链走一遍，每一步都打印可核对的结论。

演示用的整改单系统是**本机回环地址上的替身**（真 HTTP 栈 + 真 ``httpx``
客户端），只作**测试数据层**：它前 4 次按 429（限流）回话，用来演示退避与
「待重发」；之后正常开单。正式对接是院内医务科整改单系统的
``POST /api/v1/qc-issues``，凭据走环境变量——把 ``QC_ISSUE_BASE_URL`` /
``QC_ISSUE_TOKEN`` 指到真实系统即可，本产品代码不改。

用法：

.. code-block:: bash

    python scripts/demo_issue_closure.py

产物：``out/issue-receipts.csv``（回执台账，质控科拿它跟医务科对账）。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from csqc.auth import ROLE_QC_OFFICER
from csqc import db  # noqa: E402
from csqc.issues.client import (  # noqa: E402
    IssueEvidence,
    QcIssueClient,
    QcIssueRequest,
)
from csqc.issues.outbox import Outbox  # noqa: E402
from csqc.issues.service import IssueService  # noqa: E402
from csqc.issues.state import (  # noqa: E402
    BreakpointKey,
    NotConfirmedError,
    StateStore,
)
from csqc.models import BreakpointState  # noqa: E402
from csqc.report.breakpoints_csv import write_issue_receipts_csv  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    """整改单接口替身的请求处理器。"""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """回一次 POST。"""
        fake: "_StubServer" = self.server.fake  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = {}
        fake.requests.append(payload if isinstance(payload, dict) else {})

        status, body = fake.response_for()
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
        """静音。"""
        return None


class _StubServer:
    """整改单系统替身：前 N 次 429（限流），之后正常开单，且自带对端幂等。"""

    def __init__(self, throttle: int = 4) -> None:
        """Args:
        throttle: 前多少次请求按 429 回话。
        """
        self.throttle = throttle
        self.requests: List[Dict[str, Any]] = []
        self.receipts: Dict[str, str] = {}
        self._counter = 0
        self._server: Any = None
        self._thread: Any = None

    def start(self) -> "_StubServer":
        """起服务并返回自身。"""
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.fake = self  # type: ignore[attr-defined]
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
        """服务基址。"""
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def response_for(self) -> Tuple[int, Dict[str, Any]]:
        """给出一次请求的 ``(状态码, 返回体)``。"""
        if len(self.requests) <= self.throttle:
            return 429, {"error": "整改单系统限流，请稍后重试"}
        key = str(self.requests[-1].get("idempotency_key", ""))
        if key in self.receipts:
            return 200, {
                "receipt_no": self.receipts[key],
                "status": "duplicate",
                "idempotency_key": key,
            }
        self._counter += 1
        receipt_no = f"QC-DEMO-{self._counter:04d}"
        self.receipts[key] = receipt_no
        return 201, {
            "receipt_no": receipt_no,
            "status": "created",
            "idempotency_key": key,
        }


def main() -> None:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="整改单闭环演示")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("data/demo-csqc.db"),
        help="演示用本地库路径（默认 data/demo-csqc.db）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("out/issue-receipts.csv"),
        help="回执台账输出路径（默认 out/issue-receipts.csv）",
    )
    parser.add_argument(
        "--throttle",
        type=int,
        default=4,
        help="替身前几次按 429 回话（默认 4，用于演示退避与待重发）",
    )
    args = parser.parse_args()

    if args.db.exists():
        args.db.unlink()
    args.db.parent.mkdir(parents=True, exist_ok=True)

    server = _StubServer(throttle=args.throttle).start()
    sleeps: List[float] = []
    client = QcIssueClient(
        server.base_url,
        "demo-token",
        sleep=lambda seconds: sleeps.append(seconds),
    )

    connection = db.init_db(args.db)
    states = StateStore(connection)
    outbox = Outbox(connection)
    service = IssueService(connection, client, states=states, outbox=outbox)

    key = BreakpointKey(
        visit_no="123456",
        rule_code="R1",
        node_kind="preop_discussion",
        doc_id="DOC-0001",
    )
    request = QcIssueRequest(
        visit_no="123456",
        rule_code="R1",
        rule_clause="八、术前讨论制度 · 第 3 条",
        evidence=(
            IssueEvidence("DOC-0001", "2026-11-28 09:30:00", "术前讨论记录"),
            IssueEvidence("ORD-0007", "2026-11-28 08:00:00", "手术医嘱"),
        ),
        suggest_owner_dept="GK",
    )

    print("【1】登记断点（判定内核产出，服务不自动开单）")
    states.register(key, rule_clause=request.rule_clause, verdict="倒挂")
    print(f"     状态：{states.state_of(key)}")

    print("【2】未确认就外发 → 应被拒")
    try:
        service.submit_confirmed(key, request, operator="质控员 A", roles=[ROLE_QC_OFFICER])
        print("     ！未确认竟然外发出去了，这是错的")
    except NotConfirmedError as error:
        print(f"     已拒绝：{error}")

    print("【3】质控员确认")
    states.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    print(f"     状态：{states.state_of(key)}")

    print("【4】外发整改单（替身前几次限流，演示退避）")
    result = service.submit_confirmed(key, request, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    print(f"     结果：{result.summary()}")
    print(f"     退避间隔（秒）：{sleeps}")
    print(f"     待重发条数：{outbox.count_pending()}")
    entry = outbox.find(request.idempotency_key)
    if entry is not None:
        print(f"     队列状态：{entry.page_state()['label']}（{entry.page_state()['hint']}）")
    print(f"     状态仍为：{states.state_of(key)}（还没开单，不能算已开单）")

    print("【5】对端恢复后重放")
    outcomes = service.replay_pending()
    for outcome in outcomes:
        print(f"     重放结果：{'成功' if outcome.ok else '失败'} 回执号 {outcome.receipt_no}")
    print(f"     状态：{states.state_of(key)}")
    print(f"     队列状态：{outbox.find(request.idempotency_key).page_state()['label']}")
    print(f"     待重发条数：{outbox.count_pending()}")

    print("【6】重复推送同一批证据 → 幂等命中，不新建单")
    before = len(server.requests)
    again = service.submit_confirmed(key, request, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    print(f"     结果：{again.summary()}")
    print(f"     本次是否发出外发请求：{'是' if len(server.requests) > before else '否'}")
    print(f"     回执台账条数：{len(service.receipt_ledger('123456'))}")

    print("【7】导出回执台账")
    out_path = write_issue_receipts_csv(service.receipt_ledger(), args.out)
    print(f"     产物：{out_path}")
    for line in out_path.read_text(encoding="utf-8").strip().splitlines():
        print(f"     {line}")

    print("【8】已开单不允许撤回")
    try:
        states.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
        print("     ！竟然撤回了，这是错的")
    except Exception as error:  # noqa: BLE001 - 演示里只打印结论
        print(f"     已拒绝：{error}")

    connection.close()
    server.stop()
    print("演示结束。")


if __name__ == "__main__":
    main()
