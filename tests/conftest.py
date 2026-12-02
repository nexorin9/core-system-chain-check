"""pytest 共享夹具。

本文件里的 :class:`FakeMdmServer` 是**测试替身**：一个跑在本机回环地址上的
小 HTTP 服务，只在测试数据层使用。正式对接是院内主数据 MDM 的两个 GET
接口（``/api/v1/dept`` 与 ``/api/v1/staff``），凭据走环境变量。

替身用真实的 HTTP 栈（``http.server`` + 真实的 ``httpx`` 客户端），而不是
在客户端内部打桩——这样 401、分页游标、超时这类失败路径走的是与现场一致
的网络路径，测出来的错误消息才是可信的。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import pytest


class _Handler(BaseHTTPRequestHandler):
    """按替身配置回话的请求处理器。"""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """回一次 GET。"""
        fake: "FakeMdmServer" = self.server.fake  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        cursor = (query.get("cursor") or [""])[0]

        fake.requests.append(
            {
                "path": parsed.path,
                "cursor": cursor,
                "limit": (query.get("limit") or [""])[0],
                "authorization": self.headers.get("Authorization", ""),
                "accept": self.headers.get("Accept", ""),
            }
        )

        if fake.delay:
            time.sleep(fake.delay)

        status, payload = fake.response_for(parsed.path, cursor)
        body = (
            payload
            if isinstance(payload, (bytes, bytearray))
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端超时断开是预期路径（超时用例），不必当成错误。
            pass

    def log_message(self, *args: Any) -> None:
        """静音：测试输出里不要服务器的访问日志。"""
        return None


class FakeMdmServer:
    """主数据接口的本地替身。

    Attributes:
        pages_by_path: 接口路径 → 依次返回的页（每页一个 JSON 对象）。
        status_by_path: 接口路径 → 强制返回的 HTTP 状态码。
        raw_by_path: 接口路径 → 强制返回的原始字节（测非 JSON 返回体）。
        delay: 每次响应前的延迟（秒），用来触发客户端超时。
        requests: 已收到的请求记录。
    """

    def __init__(
        self,
        pages_by_path: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        status_by_path: Optional[Dict[str, int]] = None,
        raw_by_path: Optional[Dict[str, bytes]] = None,
        delay: float = 0.0,
    ) -> None:
        """Args:
        pages_by_path: 接口路径 → 页列表。
        status_by_path: 接口路径 → 强制状态码。
        raw_by_path: 接口路径 → 强制原始字节。
        delay: 响应延迟（秒）。
        """
        self.pages_by_path = pages_by_path or {}
        self.status_by_path = status_by_path or {}
        self.raw_by_path = raw_by_path or {}
        self.delay = delay
        self.requests: List[Dict[str, Any]] = []
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # —— 生命周期 ——

    def start(self) -> "FakeMdmServer":
        """起服务并返回自身。"""
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.fake = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
            name="fake-mdm-server",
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

    def __enter__(self) -> "FakeMdmServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        """服务基址（含端口）。"""
        assert self._server is not None, "替身服务还没起"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    # —— 回话 ——

    def response_for(self, path: str, cursor: str) -> tuple:
        """给出某个路径在某个游标下的 ``(状态码, 返回体)``。"""
        if path in self.raw_by_path:
            return 200, self.raw_by_path[path]
        if path in self.status_by_path:
            return self.status_by_path[path], {"error": "替身强制返回的状态码"}
        pages = self.pages_by_path.get(path)
        if not pages:
            return 404, {"error": f"替身没有这个接口：{path}"}

        index = 0
        if cursor:
            for position, page in enumerate(pages):
                if str(page.get("next_cursor") or "") == cursor:
                    index = position + 1
                    break
        page = pages[min(index, len(pages) - 1)]
        return 200, page

    def requests_for(self, path: str) -> List[Dict[str, Any]]:
        """某个路径收到的请求记录。"""
        return [item for item in self.requests if item["path"] == path]


@pytest.fixture()
def mdm_server():
    """主数据接口替身（用完自动停）。"""
    servers: List[FakeMdmServer] = []

    def factory(**kwargs: Any) -> FakeMdmServer:
        server = FakeMdmServer(**kwargs).start()
        servers.append(server)
        return server

    yield factory

    for server in servers:
        server.stop()


class _IssueHandler(BaseHTTPRequestHandler):
    """按替身配置回话的整改单请求处理器。"""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """回一次 POST。"""
        fake: "FakeQcIssueServer" = self.server.fake  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = None

        record = {
            "path": urlparse(self.path).path,
            "authorization": self.headers.get("Authorization", ""),
            "content_type": self.headers.get("Content-Type", ""),
            "payload": payload if isinstance(payload, dict) else None,
            "raw": raw.decode("utf-8", errors="replace"),
        }
        fake.requests.append(record)

        if fake.delay:
            time.sleep(fake.delay)

        status, body = fake.response_for(record)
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
            # 客户端超时断开是预期路径（超时用例），不必当成错误。
            pass

    def log_message(self, *args: Any) -> None:
        """静音：测试输出里不要服务器的访问日志。"""
        return None


class FakeQcIssueServer:
    """医务科整改单接口的本地替身。

    替身自带**对端幂等**：同一个 ``idempotency_key`` 再来一次，返回 ``200``
    + ``status=duplicate`` + 原回执号，与现场对端行为一致。

    Attributes:
        statuses: 依次强制返回的状态码；用完后一律按正常开单处理。
        receipt_prefix: 回执号前缀。
        omit_receipt: 是否在成功响应里故意去掉 ``receipt_no``（测协议违规）。
        raw_body: 强制返回的原始字节（测非 JSON 返回体）。
        bodies: 指定状态码 → 自定义返回体（测「409 但带回执号」这类组合）。
        delay: 每次响应前的延迟（秒），用来触发客户端超时。
        requests: 已收到的请求记录。
        receipts: 替身侧已开出的单（幂等键 → 回执号）。
    """

    def __init__(
        self,
        *,
        statuses: Optional[List[int]] = None,
        receipt_prefix: str = "QC-TEST-",
        omit_receipt: bool = False,
        raw_body: Optional[bytes] = None,
        bodies: Optional[Dict[int, Any]] = None,
        delay: float = 0.0,
    ) -> None:
        """Args:
        statuses: 依次强制返回的状态码。
        receipt_prefix: 回执号前缀。
        omit_receipt: 成功响应里去掉 ``receipt_no``。
        raw_body: 强制原始字节。
        bodies: 状态码 → 自定义返回体。
        delay: 响应延迟（秒）。
        """
        self.statuses = list(statuses or [])
        self.receipt_prefix = receipt_prefix
        self.omit_receipt = omit_receipt
        self.raw_body = raw_body
        self.bodies: Dict[int, Any] = dict(bodies or {})
        self.delay = delay
        self.requests: List[Dict[str, Any]] = []
        self.receipts: Dict[str, str] = {}
        self._counter = 0
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # —— 生命周期 ——

    def start(self) -> "FakeQcIssueServer":
        """起服务并返回自身。"""
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _IssueHandler)
        self._server.fake = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
            name="fake-qc-issue-server",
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

    def __enter__(self) -> "FakeQcIssueServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        """服务基址（含端口）。"""
        assert self._server is not None, "替身服务还没起"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    # —— 回话 ——

    def response_for(self, record: Dict[str, Any]) -> tuple:
        """给出一次请求的 ``(状态码, 返回体)``。"""
        if self.raw_body is not None:
            return 200, self.raw_body

        status = self.statuses.pop(0) if self.statuses else 201
        if status >= 400:
            if status in self.bodies:
                return status, self.bodies[status]
            return status, {"error": f"替身强制返回的状态码 {status}"}

        payload = record.get("payload") or {}
        key = str(payload.get("idempotency_key") or "")
        if key and key in self.receipts:
            return 200, {
                "receipt_no": self.receipts[key],
                "status": "duplicate",
                "idempotency_key": key,
            }

        self._counter += 1
        receipt_no = f"{self.receipt_prefix}{self._counter:04d}"
        if key:
            self.receipts[key] = receipt_no
        body = {
            "receipt_no": receipt_no,
            "status": "created",
            "idempotency_key": key,
        }
        if self.omit_receipt:
            body.pop("receipt_no")
        return status, body

    def requests_for(self, path: str = "/api/v1/qc-issues") -> List[Dict[str, Any]]:
        """某个路径收到的请求记录。"""
        return [item for item in self.requests if item["path"] == path]


@pytest.fixture()
def qc_issue_server():
    """整改单接口替身（用完自动停）。"""
    servers: List[FakeQcIssueServer] = []

    def factory(**kwargs: Any) -> FakeQcIssueServer:
        server = FakeQcIssueServer(**kwargs).start()
        servers.append(server)
        return server

    yield factory

    for server in servers:
        server.stop()


@pytest.fixture()
def staff_page():
    """一页人员主数据（默认内容）。"""

    def factory(
        cursor: str = "",
        *,
        staff_pk: str = "MDM-000123",
        his_code: str = "S001",
        name: str = "示例医师",
        level: str = "attending",
        dept_code: str = "GK",
    ) -> Dict[str, Any]:
        return {
            "items": [
                {
                    "staff_pk": staff_pk,
                    "his_code": his_code,
                    "name": name,
                    "level": level,
                    "dept_code": dept_code,
                    "active": True,
                    "effective_from": "2026-01-01",
                }
            ],
            "next_cursor": cursor,
        }

    return factory


@pytest.fixture()
def dept_page():
    """一页科室主数据（默认内容）。"""

    def factory(
        cursor: str = "",
        *,
        dept_code: str = "GK",
        dept_name: str = "骨科",
        scope: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "items": [
                {
                    "dept_code": dept_code,
                    "dept_name": dept_name,
                    "scope": scope
                    if scope is not None
                    else [
                        "preop_discussion",
                        "surgery_order",
                        "informed_consent",
                        "surgery_record",
                        "ward_round",
                    ],
                    "effective_from": "2026-01-01",
                }
            ],
            "next_cursor": cursor,
        }

    return factory
