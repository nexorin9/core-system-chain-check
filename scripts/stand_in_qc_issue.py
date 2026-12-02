#!/usr/bin/env python3
"""医务科整改单系统的**本地替身**——只作验证层，不是产品的正式对接。

这个脚本**不参与产品的判定与业务逻辑**，它只是在本机回环地址上把
``POST /api/v1/qc-issues`` 这条出站协议按 ``docs/qc-issue-api.md`` 的字段
规范复刻一遍，好让 ``scripts/verify.sh`` 在**没有院内凭据**的情况下也能把
「质控岗确认 → 外发整改单 → 拿回执号 → 状态推进到已开单」这一段真跑一遍。

**它站在验证层的原因**：整改单系统的凭据（``QC_ISSUE_BASE_URL`` /
``QC_ISSUE_TOKEN``）只有院内网里才有。替身走的是**真 HTTP 栈**（真
``http.server`` + 真 ``httpx`` 客户端），请求体、认证头、状态码语义都与
正式对接一致；把这两个环境变量指向真实系统即可切过去，**产品代码一行都不用改**。

替身自带**对端幂等**：同一个 ``idempotency_key`` 再来一次，返回 ``200`` +
``status=duplicate`` + 原回执号——与现场对端行为一致，这样「重复推送不重复
建单」这条不变量在验收时也能被验到。

用法::

    python scripts/stand_in_qc_issue.py --url-file /tmp/qc-issue-url
    # 然后读 /tmp/qc-issue-url 得到基址，形如 http://127.0.0.1:54321

退出码：``0`` 正常停机；``2`` 参数错误。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

#: 出站接口路径（与 ``docs/qc-issue-api.md`` 一致）。
ISSUE_PATH = "/api/v1/qc-issues"

#: 认证头名（Bearer）。
AUTH_HEADER = "Authorization"


class _IssueHandler(BaseHTTPRequestHandler):
    """整改单接口的请求处理器。"""

    server_version = "QcIssueStandIn/1.0"

    # —— 工具方法 ——
    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        """回一个 JSON 响应。

        Args:
            status: HTTP 状态码。
            payload: 响应体。
        """
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        """把访问日志落到 stderr（stdout 留给「服务已启动」那行）。"""
        sys.stderr.write("[整改单替身] " + (fmt % args) + "\n")

    # —— 路由 ——
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """健康检查。"""
        if self.path.rstrip("/") in ("/health", "/api/health"):
            self._send_json(200, {"status": "ok", "role": "stand_in"})
            return
        self._send_json(404, {"error": "not_found", "message": "没有这个路径"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """开整改单。"""
        if self.path.rstrip("/") != ISSUE_PATH:
            self._send_json(
                404,
                {"error": "not_found", "message": "没有这个路径"},
            )
            return

        authorization = self.headers.get(AUTH_HEADER, "")
        if not authorization.startswith("Bearer ") or not authorization[7:].strip():
            self._send_json(
                401,
                {
                    "error": "unauthorized",
                    "message": "缺少 Bearer 令牌（QC_ISSUE_TOKEN）",
                },
            )
            return

        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                400,
                {"error": "bad_request", "message": "请求体不是合法 JSON"},
            )
            return
        if not isinstance(payload, dict):
            self._send_json(
                400,
                {"error": "bad_request", "message": "请求体必须是 JSON 对象"},
            )
            return

        missing = [
            field
            for field in ("visit_no", "rule_code", "idempotency_key")
            if not str(payload.get(field, "") or "").strip()
        ]
        if missing:
            self._send_json(
                422,
                {
                    "error": "validation_failed",
                    "message": "缺少必填字段：" + "、".join(missing),
                },
            )
            return

        stand_in = self.server.stand_in  # type: ignore[attr-defined]
        key = str(payload["idempotency_key"])
        with stand_in.lock:
            receipt_no = stand_in.receipts.get(key)
            if receipt_no is None:
                stand_in.counter += 1
                receipt_no = f"{stand_in.receipt_prefix}{stand_in.counter:04d}"
                stand_in.receipts[key] = receipt_no
                status = 201
                state = "created"
            else:
                status = 200
                state = "duplicate"
            stand_in.requests.append(
                {
                    "idempotency_key": key,
                    "visit_no": payload.get("visit_no"),
                    "rule_code": payload.get("rule_code"),
                    "receipt_no": receipt_no,
                    "state": state,
                }
            )

        self._send_json(
            status,
            {
                "receipt_no": receipt_no,
                "status": state,
                "idempotency_key": key,
            },
        )


class _StandInState:
    """替身侧的共享状态。"""

    def __init__(self, receipt_prefix: str) -> None:
        """Args:
        receipt_prefix: 回执号前缀。
        """
        self.receipt_prefix = receipt_prefix
        self.receipts: Dict[str, str] = {}
        self.requests: list[Dict[str, Any]] = []
        self.counter = 0
        self.lock = threading.Lock()


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="python scripts/stand_in_qc_issue.py",
        description="医务科整改单系统的本地替身（验证层，只作本机回环）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="监听端口；0 表示随机端口（默认）",
    )
    parser.add_argument(
        "--url-file",
        default=None,
        help="把实际基址写到这个文件（随机端口时靠它回读）",
    )
    parser.add_argument(
        "--receipt-prefix",
        default="QC-VERIFY-",
        help="回执号前缀（默认 QC-VERIFY-）",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """起替身服务并阻塞。

    Args:
        argv: 命令行参数；缺省用 ``sys.argv[1:]``。

    Returns:
        正常停机返回 ``0``。
    """
    args = build_parser().parse_args(argv)
    server = ThreadingHTTPServer((args.host, args.port), _IssueHandler)
    server.stand_in = _StandInState(args.receipt_prefix)  # type: ignore[attr-defined]
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"

    if args.url_file:
        url_file = Path(args.url_file)
        url_file.parent.mkdir(parents=True, exist_ok=True)
        url_file.write_text(base_url, encoding="utf-8")

    print(f"整改单替身已启动：{base_url}{ISSUE_PATH}", flush=True)
    print("这是验证层的本机替身，正式对接请设 QC_ISSUE_BASE_URL / QC_ISSUE_TOKEN", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
