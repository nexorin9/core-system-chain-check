#!/usr/bin/env python3
"""采集真实运行截图到 ``docs/screenshots/``。

**抓的是真跑起来的那一套**：真 uvicorn 常驻服务、真 SQLite、真 HTTP 接口、
真批次清单投递、真 headless Chrome 渲染。没有设计稿，没有占位图，没有
「事后效果图」——页面上是什么，截图里就是什么。

取图方式：headless Chrome + **DevTools 协议**（只用 Python 标准库实现
WebSocket 帧，不装 Playwright / npm 依赖，院内网离线也能跑）。
按元素盒模型裁剪（``Page.captureScreenshot`` 的 ``clip``），所以「断点墙
那张」「制度链那张」是**面板本身**，不是整页缩小。

用法（从项目根目录跑）::

    .venv/bin/python scripts/capture_screenshots.py --out docs/screenshots

产出 8 张：

==========================  ============================================
文件                        内容
==========================  ============================================
``01-main.png``             主屏满数据（1440 宽，真批次已入链）
``02-wall.png``             断点墙（整块面板，真实断点行）
``03-chain.png``            制度链 SVG（术前讨论晚于手术医嘱 → 倒挂箭头）
``04-empty.png``            空态（还没投递批次，页面给出下一步动作）
``05-error.png``            错态（数据源不可用提示条）
``06-width-1440.png``       1440 宽
``07-width-1024.png``       1024 宽
``08-width-768.png``        768 宽（单列布局不塌）
==========================  ============================================

数据说明：主屏满数据与制度链两张用的是 ``tests/stress/synth/`` 里的**合成**
住院数据集（脱敏，住院号统一是 ``<SYNTH_VISIT_xxxx>`` 占位）；断点墙与
三档宽度用的是 ``tests/samples/batch_sample.xlsx``——README「快速开始」
让用户投放到 ``inbox/batch/`` 的那一份真实形态样例批次。合成批次的住院号
占位有 21 个字符，会把「住院号」列撑宽、把右侧「状态」列推进表格的横向
滚动区（画面外），所以讲表格的几张用样例批次。院内联调时把真实批次清单
放进 ``inbox/batch/`` 即可，页面与接口不用改。

凭据说明：脚本**不需要**任何院内凭据。错态那张用的是一个本机最小端点替身
（只为了让对端真的返回 401，走产品的真实降级路径），正式对接仍是院内
MDM 与整改单系统。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SYNTH_DIR = PROJECT_ROOT / "tests" / "stress" / "synth"

#: 浏览器可执行文件的候选位置（按顺序找第一个存在的）。
CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)

#: 视口尺寸（宽, 高）：1440 是主流笔记本，1024 是小屏笔记本，768 是平板。
VIEWPORTS: Tuple[Tuple[int, int], ...] = ((1440, 900), (1024, 900), (768, 900))


# ---------------------------------------------------------------------------
# 最小 WebSocket 客户端（DevTools 协议走 WebSocket，只用标准库）
# ---------------------------------------------------------------------------


class WebSocketError(RuntimeError):
    """WebSocket 层出错。"""


class WebSocket:
    """够用就好的 WebSocket 客户端（文本帧、客户端掩码、ping 自动跳过）。

    只实现 CDP 需要的那部分：握手、发文本帧、收文本帧。刻意不引第三方库
    ——截图脚本要能在**没有 npm、没有外网**的院内网机器上直接跑。
    """

    def __init__(self, url: str, timeout: float = 60.0) -> None:
        """连接一个 ``ws://`` 地址。

        Args:
            url: WebSocket 地址。
            timeout: 收发超时秒数。

        Raises:
            WebSocketError: 握手失败。
        """
        parsed = urllib.parse.urlparse(url)  # type: ignore[attr-defined]
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buffer = b""
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(handshake.encode("ascii"))
        head = self._read_until(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise WebSocketError(f"WebSocket 握手失败：{head[:120]!r}")

    def _read_until(self, sep: bytes) -> bytes:
        """读到分隔符为止，返回含分隔符的整段。"""
        while sep not in self._buffer:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise WebSocketError("WebSocket 连接已被对端关闭")
            self._buffer += chunk
        index = self._buffer.index(sep) + len(sep)
        head, self._buffer = self._buffer[:index], self._buffer[index:]
        return head

    def _read_exactly(self, size: int) -> bytes:
        """读满指定字节数。"""
        while len(self._buffer) < size:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise WebSocketError("WebSocket 连接已被对端关闭")
            self._buffer += chunk
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def send(self, text: str) -> None:
        """发一条文本帧（客户端帧必须掩码）。"""
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < (1 << 16):
            header.append(0x80 | 126)
            header += struct.pack("!H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", length)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def recv(self) -> str:
        """收一条完整文本帧。"""
        chunks: List[bytes] = []
        while True:
            first, second = self._read_exactly(2)
            finished = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exactly(8))[0]
            mask = self._read_exactly(4) if masked else b""
            data = self._read_exactly(length)
            if masked:
                data = bytes(
                    byte ^ mask[index % 4] for index, byte in enumerate(data)
                )
            if opcode == 0x8:
                raise WebSocketError("WebSocket 被对端关闭")
            if opcode in (0x9, 0xA):
                # ping / pong：CDP 用不上，丢掉继续读。
                continue
            chunks.append(data)
            if finished:
                return b"".join(chunks).decode("utf-8", "replace")

    def close(self) -> None:
        """关掉连接（尽力而为）。"""
        try:
            self._sock.close()
        except OSError:  # pragma: no cover - 关闭失败不影响主流程
            pass


# ---------------------------------------------------------------------------
# DevTools 协议会话
# ---------------------------------------------------------------------------


class CdpSession:
    """一条 DevTools 协议连接（够截图用的那一部分）。"""

    def __init__(self, ws_url: str) -> None:
        self._ws = WebSocket(ws_url)
        self._seq = 0
        self._events: List[Dict[str, Any]] = []

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 60.0,
    ) -> Dict[str, Any]:
        """调一个协议方法并等它的返回值。

        Args:
            method: 方法名，如 ``Page.navigate``。
            params: 方法参数。
            timeout: 超时秒数。

        Returns:
            方法的 ``result`` 字典。

        Raises:
            RuntimeError: 协议返回 ``error``。
        """
        self._seq += 1
        message_id = self._seq
        self._ws.send(
            json.dumps({"id": message_id, "method": method, "params": params or {}})
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            message = json.loads(self._ws.recv())
            if message.get("id") != message_id:
                if "method" in message:
                    self._events.append(message)
                continue
            if "error" in message:
                raise RuntimeError(f"{method} 调用失败：{message['error']}")
            return message.get("result", {})
        raise RuntimeError(f"{method} 调用超时（{timeout} 秒）")

    def wait_event(self, method: str, timeout: float = 30.0) -> Dict[str, Any]:
        """等一个协议事件（如 ``Page.loadEventFired``）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for index, event in enumerate(self._events):
                if event.get("method") == method:
                    return self._events.pop(index)
            message = json.loads(self._ws.recv())
            if message.get("method") == method:
                return message
            if "method" in message:
                self._events.append(message)
        raise RuntimeError(f"等事件 {method} 超时（{timeout} 秒）")

    def evaluate(self, expression: str) -> Any:
        """在页面里跑一段 JS，返回其值。"""
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if result.get("exceptionDetails"):
            raise RuntimeError(f"页面脚本报错：{result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    def wait_until(
        self,
        expression: str,
        timeout: float = 30.0,
        interval: float = 0.25,
    ) -> bool:
        """反复跑一段 JS，直到它为真。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.evaluate(expression):
                    return True
            except RuntimeError:
                pass
            time.sleep(interval)
        return False

    def rect_of(self, selector: str) -> Dict[str, float]:
        """取元素的页面坐标盒（CSS 像素，页面坐标原点在文档左上角）。"""
        expression = (
            "(function(){var el=document.querySelector("
            + json.dumps(selector)
            + ");if(!el){return null;}var r=el.getBoundingClientRect();"
            "return {x:r.left+window.scrollX,y:r.top+window.scrollY,"
            "width:r.width,height:r.height};})()"
        )
        rect = self.evaluate(expression)
        if not rect:
            raise RuntimeError(f"页面上找不到元素：{selector}")
        return {
            "x": float(rect["x"]),
            "y": float(rect["y"]),
            "width": float(rect["width"]),
            "height": float(rect["height"]),
        }

    def screenshot(
        self,
        path: Path,
        clip: Optional[Dict[str, float]] = None,
    ) -> None:
        """截一张 PNG（给了 ``clip`` 就按页面坐标裁剪那块区域）。

        **只截视口**（``captureBeyondViewport=False``）：开着它的时候，Chrome
        会先把整页（实测本页文档高 7050px）渲染成一张大图，再按 clip 回切，
        回切的比例对不上——出来的图字被拉长、内容缩在左上角。视口截图是
        1:1 的，屏幕多大图就多大，所见即所得。

        代价是超出视口的部分拍不到；所以拍某个面板之前先把它**调进视口**
        （见 :func:`fit_element`），而不是靠整页缩放凑。
        """
        params: Dict[str, Any] = {
            "format": "png",
            "captureBeyondViewport": False,
        }
        if clip is not None:
            params["clip"] = {
                "x": clip["x"],
                "y": clip["y"],
                "width": clip["width"],
                "height": clip["height"],
                "scale": 1,
            }
        result = self.call("Page.captureScreenshot", params, timeout=120.0)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(result["data"]))

    def close(self) -> None:
        """关掉连接。"""
        self._ws.close()


# ---------------------------------------------------------------------------
# 浏览器与服务
# ---------------------------------------------------------------------------


def find_chrome() -> Path:
    """找一个可用的浏览器可执行文件。

    Returns:
        浏览器路径。

    Raises:
        RuntimeError: 一个都没找到。
    """
    override = os.environ.get("CSQC_CHROME_PATH", "").strip()
    candidates = ([override] if override else []) + list(CHROME_CANDIDATES)
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return Path(candidate)
    raise RuntimeError(
        "找不到 Chrome / Chromium 可执行文件；"
        "装一个，或用环境变量 CSQC_CHROME_PATH 指到浏览器。"
    )


def free_port() -> int:
    """找一个当前空闲的本地端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def http_json(url: str, timeout: float = 5.0) -> Any:
    """GET 一个 JSON 接口。"""
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class Browser:
    """headless Chrome 子进程 + 一条 DevTools 会话。"""

    def __init__(self, chrome_path: Path, user_data_dir: Path) -> None:
        self._chrome_path = chrome_path
        self._user_data_dir = user_data_dir
        self._process: Optional[subprocess.Popen] = None
        self._session: Optional[CdpSession] = None
        self.port = free_port()

    def __enter__(self) -> "Browser":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def start(self) -> None:
        """起浏览器并连上协议。"""
        argv = [
            str(self._chrome_path),
            "--headless=new",
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self._user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            "--hide-scrollbars",
            "--force-color-profile=srgb",
            "--window-size=1440,900",
            "about:blank",
        ]
        self._process = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 30.0
        ws_url = ""
        while time.time() < deadline:
            try:
                targets = http_json(f"http://127.0.0.1:{self.port}/json/list")
                pages = [item for item in targets if item.get("type") == "page"]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except (urllib.error.URLError, OSError, ValueError, KeyError):
                pass
            time.sleep(0.3)
        if not ws_url:
            raise RuntimeError("浏览器起来了但拿不到可调试页面")
        self._session = CdpSession(ws_url)
        self._session.call("Page.enable")
        self._session.call("Runtime.enable")

    @property
    def session(self) -> CdpSession:
        """协议会话。"""
        if self._session is None:
            raise RuntimeError("浏览器还没起")
        return self._session

    def close(self) -> None:
        """关浏览器与连接。"""
        if self._session is not None:
            self._session.close()
            self._session = None
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
                self._process.kill()
            self._process = None


class ServiceHarness:
    """起一个真的常驻服务子进程（真 uvicorn、真 SQLite、真 HTTP）。"""

    def __init__(
        self,
        name: str,
        port: int,
        argv: Sequence[str],
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.name = name
        self.port = port
        self.argv = list(argv)
        self.env = dict(env or {})
        self._process: Optional[subprocess.Popen] = None
        self.log_path = Path(tempfile.gettempdir()) / f"csqc-shot-{name}.log"

    @property
    def base_url(self) -> str:
        """服务根地址。"""
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        """起服务。"""
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("CSQC_", "HIS_DB_", "MDM_", "QC_ISSUE_"))
        }
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        env["PYTHONUNBUFFERED"] = "1"
        env.update(self.env)
        self._process = subprocess.Popen(
            self.argv,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=self.log_path.open("wb"),
            stderr=subprocess.STDOUT,
        )

    def wait_ready(self, timeout: float = 90.0) -> None:
        """等服务起来（``/api/health`` 有响应）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._process is not None and self._process.poll() is not None:
                raise RuntimeError(
                    f"服务 {self.name} 提前退出，日志：{self.log_path}"
                )
            try:
                payload = http_json(f"{self.base_url}/api/health", timeout=2.0)
                if payload.get("status"):
                    return
            except (urllib.error.URLError, OSError, ValueError):
                pass
            time.sleep(0.4)
        raise RuntimeError(f"服务 {self.name} 起不来，日志：{self.log_path}")

    def stop(self) -> None:
        """停服务（先礼后兵）。"""
        if self._process is None:
            return
        self._process.terminate()
        try:
            self._process.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
            self._process.kill()
        self._process = None


class MdmStub:
    """本机最小 MDM 端点替身：第一次取数成功之后一律 401。

    只为截「数据源不可用」那一张图。产品走的是**真实** HTTP 客户端与真实
    降级逻辑（取不到 → 沿用最后快照 → 页面标黄「自 HH:MM 起不可用」），
    替身只负责让对端真的返回 401。**它不是产品的对接对象**——正式对接是
    院内 MDM，替身里的 token 也不是任何真实凭据。
    """

    #: 第一次取数成功之后开始 401（科室 + 人员两个接口各算一次）。
    #:
    #: **只让第一个请求成功**：科室接口通了、人员接口 401 —— 这一轮取数
    #: 整体判失败，不会产出主数据事件，也就不会把 worker 的运行摘要从
    #: 「本批住院 6 例 / 断点 2 条」覆盖成主数据那一轮的数字。截图要讲的
    #: 是「数据源不可用时页面长什么样」，摘要条上的批次数字也得对得上。
    SUCCESSFUL_RESPONSES = 1

    def __init__(self) -> None:
        self.requests = 0
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port = free_port()

    @property
    def base_url(self) -> str:
        """替身根地址。"""
        return f"http://127.0.0.1:{self.port}"

    def _make_handler(self) -> type:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            """最小 GET 处理：先给两把正常数据，之后一律 401。"""

            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
                stub.requests += 1
                if stub.requests > stub.SUCCESSFUL_RESPONSES:
                    body = json.dumps(
                        {"error": "token expired"}, ensure_ascii=False
                    ).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/api/v1/dept"):
                    payload = {
                        "items": [
                            {
                                "dept_code": "STUB",
                                "dept_name": "替身科室（截图用）",
                                "scope": [],
                                "effective_from": "2026-01-01",
                            }
                        ],
                        "next_cursor": None,
                    }
                else:
                    payload = {
                        "items": [
                            {
                                "staff_pk": "STUB-0001",
                                "his_code": "STUB-0001",
                                "name": "替身医师（截图用）",
                                "level": "attending",
                                "dept_code": "STUB",
                                "active": True,
                                "effective_from": "2026-01-01",
                            }
                        ],
                        "next_cursor": None,
                    }
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                """别把访问日志刷到终端。"""

        return Handler

    def __enter__(self) -> "MdmStub":
        handler = self._make_handler()
        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# ---------------------------------------------------------------------------
# 截图动作
# ---------------------------------------------------------------------------


def wait_summary(service: ServiceHarness, predicate: Any, timeout: float = 60.0) -> Dict[str, Any]:
    """等运行摘要满足条件（用于等服务把批次判完 / 数据源降级到位）。"""
    deadline = time.time() + timeout
    payload: Dict[str, Any] = {}
    while time.time() < deadline:
        try:
            payload = http_json(f"{service.base_url}/api/summary", timeout=3.0)
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.4)
            continue
        if predicate(payload):
            return payload
        time.sleep(0.5)
    raise RuntimeError(f"等摘要条件超时：{json.dumps(payload, ensure_ascii=False)[:400]}")


def source_status(summary: Dict[str, Any], source: str) -> str:
    """取某个数据源的状态。"""
    for item in summary.get("sources", []):
        if item.get("source") == source:
            return str(item.get("status", ""))
    return ""


def set_viewport(session: CdpSession, width: int, height: int) -> None:
    """设一次视口大小（CSS 像素，缩放比 1）。

    Args:
        session: 协议会话。
        width: 视口宽。
        height: 视口高。
    """
    session.call(
        "Emulation.setDeviceMetricsOverride",
        {
            "width": int(width),
            "height": int(height),
            "deviceScaleFactor": 1,
            "mobile": False,
        },
    )


def wait_stable(
    session: CdpSession,
    selector: str,
    tries: int = 8,
    delay: float = 0.35,
) -> Dict[str, float]:
    """等元素的盒模型连续两次不变，再返回它。

    页面上的运行摘要与数据源条是**异步补齐**的：批次刚判完时摘要还在
    变短，摘要每变一次，下面的面板就整体挪一次。这时候直接量坐标裁图，
    裁到的位置和最终画面差几十像素——拍出来的图上会多一条上方的横幅、
    底下还压着半行表格。量之前先等它稳住。

    Args:
        session: 协议会话。
        selector: 目标元素的 CSS 选择器。
        tries: 最多尝试几次。
        delay: 每次间隔秒数。

    Returns:
        元素在页面坐标下的盒模型。
    """
    last: Optional[Dict[str, float]] = None
    for _ in range(tries):
        rect = session.rect_of(selector)
        if last is not None and rect == last:
            return rect
        last = rect
        time.sleep(delay)
    return last if last is not None else session.rect_of(selector)


def fit_element(
    session: CdpSession,
    selector: str,
    width: int,
    height: int,
    max_height: int = 2600,
) -> Dict[str, float]:
    """把目标元素完整调进视口，返回它的盒模型。

    视口截图是 1:1 的：元素超出视口的部分会被裁掉，所以要拍整块面板，
    得先把视口调大到装得下它，再量一次坐标。这里只调高度（宽度由调用方
    在导航前就定好——宽度变了布局会重排，面板宽度也跟着变）。

    Args:
        session: 协议会话。
        selector: 目标元素的 CSS 选择器。
        width: 当前视口宽。
        height: 当前视口高。
        max_height: 视口高度上限（防止面板无限长把图撑爆）。

    Returns:
        元素在页面坐标下的盒模型。
    """
    for _ in range(5):
        rect = wait_stable(session, selector)
        need_height = rect["y"] + rect["height"] + 8
        if need_height <= height:
            return rect
        new_height = min(max_height, int(need_height) + 1)
        if new_height <= height:
            break
        height = new_height
        set_viewport(session, width, height)
        time.sleep(0.5)
    return wait_stable(session, selector)


def shoot(
    session: CdpSession,
    url: str,
    out_path: Path,
    *,
    width: int,
    height: int,
    clip_selector: Optional[str] = None,
    wait_js: Optional[str] = None,
    wait_timeout: float = 45.0,
    after_load: Optional[str] = None,
    fit_height: bool = True,
) -> Dict[str, float]:
    """打开一个页面、等到数据到位、按元素或视口截一张图。

    Args:
        session: 协议会话。
        url: 页面地址。
        out_path: 输出 PNG 路径。
        width: 视口宽。
        height: 视口高。
        clip_selector: 裁剪用的 CSS 选择器；不给就截视口。
        wait_js: 等待条件（返回真即视为数据到位）。
        wait_timeout: 等待上限秒数。
        after_load: 截图前额外执行的一段 JS（用来调页面控件）。
        fit_height: 拍元素时是否按需调高视口（让它整块进画）。

    Returns:
        实际裁剪框。
    """
    set_viewport(session, width, height)
    session.call("Page.navigate", {"url": url})
    try:
        session.wait_event("Page.loadEventFired", timeout=30.0)
    except RuntimeError:
        # 有些页面加载事件来得晚，导航本身成功就不算失败。
        pass
    if wait_js:
        if not session.wait_until(wait_js, timeout=wait_timeout):
            raise RuntimeError(f"等页面数据超时：{wait_js}")
    # 让运行摘要与数据源条补齐、布局落定，再量坐标。
    time.sleep(0.9)
    if after_load:
        session.evaluate(after_load)
        time.sleep(0.6)
    if clip_selector:
        if fit_height:
            clip = fit_element(session, clip_selector, width, height)
        else:
            clip = session.rect_of(clip_selector)
    else:
        clip = {"x": 0.0, "y": 0.0, "width": float(width), "height": float(height)}
    session.screenshot(out_path, clip=clip)
    return clip


def pick_chain_visit(service: ServiceHarness) -> str:
    """找一个有倒挂的住院号（制度链那张图要画得出倒挂箭头）。"""
    payload = http_json(f"{service.base_url}/api/breaks?limit=200")
    inverted = [
        item for item in payload.get("items", []) if item.get("verdict") == "倒挂"
    ]
    if inverted:
        return str(inverted[0]["visit_no"])
    # 没有倒挂就退而求其次：节点最多的那一例。
    visits = http_json(f"{service.base_url}/api/visits").get("items", [])
    best, best_size = "", -1
    for visit in visits:
        chain = http_json(
            f"{service.base_url}/api/chain/"
            + urllib.parse.quote(str(visit["visit_no"]), safe="")
        )
        size = int(chain.get("counts", {}).get("nodes", 0))
        if size > best_size:
            best, best_size = str(visit["visit_no"]), size
    if not best:
        raise RuntimeError("服务里没有可画的住院")
    return best


def main(argv: Optional[List[str]] = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(
        description="采集真实运行截图（headless Chrome + DevTools 协议）"
    )
    parser.add_argument(
        "--out",
        default=str(PROJECT_ROOT / "docs" / "screenshots"),
        help="截图输出目录（默认 docs/screenshots/）",
    )
    parser.add_argument(
        "--keep-batch",
        action="store_true",
        help="保留临时批次目录与服务日志（排障用）",
    )
    args = parser.parse_args(argv)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    chrome_path = find_chrome()
    work_dir = Path(tempfile.mkdtemp(prefix="csqc-shot-"))
    shot_log: List[str] = []

    def note(text: str) -> None:
        """记一条抓图流水（最后打印出来）。"""
        shot_log.append(text)
        print(text, flush=True)

    # —— 准备两份批次投递文件 ——
    #
    # (a) 合成批次（300 住院 / 16519 条文书事件）：抓「满数据」主屏。
    # (b) 真实形态样例批次：README「快速开始」让用户投放的那一份，抓表格全列
    #     与三档宽度。**换这份是有原因的**：合成批次的住院号占位是
    #     `<SYNTH_VISIT_xxxx>`（21 字符），把「住院号」列撑到 221px，右侧
    #     「状态」列会被推进表格的横向滚动区（在画面外）；样例批次的住院号是
    #     真实形态的 6 位编号，8 列都在画面内。
    synth_batch = SYNTH_DIR / "batch_export.xlsx"
    sample_batch = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"
    for path, hint in (
        (
            synth_batch,
            ".venv/bin/python scripts/gen_dataset.py --visits 300 --seed 42 "
            "--out tests/stress/synth/",
        ),
        (
            sample_batch,
            ".venv/bin/python scripts/make_batch_sample.py "
            "--out tests/samples/batch_sample.xlsx",
        ),
    ):
        if not path.is_file():
            raise RuntimeError(f"缺少批次样例：{path}；先跑 {hint}")

    def stage_batch(folder: str, source: Path, name: str) -> Path:
        """把批次样例复制到临时投递目录（真实形态：多表头、合并单元格、脏行）。

        Args:
            folder: 临时目录下的子目录名。
            source: 批次样例源文件。
            name: 投递后的文件名（批次号取自文件名）。

        Returns:
            投递目录路径。
        """
        target = work_dir / folder
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target / name)
        return target

    synth_dir = stage_batch("synth-batch", synth_batch, "batch-2026-1202.xlsx")
    sample_dir = stage_batch("sample-batch", sample_batch, "batch-2026-1203.xlsx")

    def start_service(name: str, batch_dir: Path, extra_env: Optional[Dict[str, str]] = None) -> ServiceHarness:
        """起一个真的常驻服务子进程（真 uvicorn、真 SQLite、真 HTTP）。

        Args:
            name: 服务名（用于日志文件名）。
            batch_dir: 批次投递目录。
            extra_env: 额外的环境变量。

        Returns:
            已启动并就绪的服务句柄。
        """
        harness = ServiceHarness(
            name,
            free_port(),
            [sys.executable, "-m", "csqc.service", "--port", "0"],
            env={
                "CSQC_BATCH_DIR": str(batch_dir),
                "CSQC_DB_PATH": str(work_dir / "data" / f"{name}.db"),
                "CSQC_SNAPSHOT_DIR": str(work_dir / "data" / f"{name}-snapshots"),
                # 不给 CSQC_LOG_PATH：走产品默认的 logs/csqc.log（相对工作目录），
                # 页面页头显示的就是它在真实部署里的样子。
                **(extra_env or {}),
            },
        )
        # 端口要显式给：--port 0 让 uvicorn 自己挑端口，这里改成先挑再传。
        harness.argv = [
            sys.executable,
            "-m",
            "csqc.service",
            "--port",
            str(harness.port),
        ]
        harness.start()
        harness.wait_ready()
        return harness

    with Browser(chrome_path, work_dir / "chrome-profile") as browser:
        session = browser.session

        # ============ 一、合成批次：主屏满数据 ============
        service = start_service("synth", synth_dir)
        try:
            summary = wait_summary(
                service,
                lambda payload: int(payload.get("breakpoints", 0)) > 0,
            )
            note(
                "批次投递服务已就绪：住院 {visits} 例 / 断点 {breaks} 条".format(
                    visits=summary.get("visits"),
                    breaks=summary.get("breakpoints"),
                )
            )
            main_url = f"{service.base_url}/?live=off"

            clip = shoot(
                session,
                main_url,
                out_dir / "01-main.png",
                width=1440,
                height=900,
                wait_js=(
                    "document.querySelectorAll('#wall-rows tr').length > 3"
                    " && document.querySelectorAll('#batch-select option').length > 1"
                ),
            )
            note(f"01-main.png 抓完（视口 {clip['width']:.0f}×{clip['height']:.0f}）")
        finally:
            service.stop()

        # ============ 二、真实形态样例批次：断点墙全列 + 三档宽度 ============
        sample_service = start_service("sample", sample_dir)
        try:
            summary = wait_summary(
                sample_service,
                lambda payload: int(payload.get("breakpoints", 0)) > 0,
            )
            note(
                "样例批次服务已就绪：住院 {visits} 例 / 断点 {breaks} 条".format(
                    visits=summary.get("visits"),
                    breaks=summary.get("breakpoints"),
                )
            )
            sample_url = f"{sample_service.base_url}/?live=off"

            # 断点墙：整块面板裁下来（8 列全在画面内，含逐条勾选与状态列）。
            shoot(
                session,
                sample_url,
                out_dir / "02-wall.png",
                width=1440,
                height=900,
                clip_selector=".panel--wall",
                wait_js=(
                    "document.querySelectorAll('#wall-rows tr').length > 0"
                    " && document.querySelectorAll('#batch-select option').length > 1"
                ),
            )
            note("02-wall.png 抓完（断点墙整块面板，8 列全在画面内）")

            for index, (width, height) in enumerate(VIEWPORTS, start=6):
                shoot(
                    session,
                    sample_url,
                    out_dir / f"{index:02d}-width-{width}.png",
                    width=width,
                    height=height,
                    wait_js=(
                        "document.querySelectorAll('#wall-rows tr').length > 0"
                        " && document.querySelectorAll('#batch-select option').length > 1"
                    ),
                )
                note(f"{index:02d}-width-{width}.png 抓完（{width} 宽）")
        finally:
            sample_service.stop()

        # ============ 二、制度链：含医嘱的合成住院数据（画得出倒挂箭头）============
        chain_service = ServiceHarness(
            "chain",
            free_port(),
            [
                sys.executable,
                "scripts/demo_chain.py",
                "--port",
                "0",
                "--db",
                str(work_dir / "data" / "demo-chain.db"),
            ],
        )
        chain_service.argv = [
            sys.executable,
            "scripts/demo_chain.py",
            "--port",
            str(chain_service.port),
            "--db",
            str(work_dir / "data" / "demo-chain.db"),
        ]
        try:
            chain_service.start()
            chain_service.wait_ready()
            visit_no = pick_chain_visit(chain_service)
            shoot(
                session,
                f"{chain_service.base_url}/?chain="
                + urllib.parse.quote(visit_no, safe="")
                + "&live=off",
                out_dir / "03-chain.png",
                width=1440,
                height=900,
                clip_selector="#chain",
                wait_js="document.querySelectorAll('#chain-svg .chain-node').length > 0",
            )
            note(f"03-chain.png 抓完（住院 {visit_no} 的制度链）")
        finally:
            chain_service.stop()

        # ============ 三、空态：还没投递批次 ============
        empty_dir = work_dir / "empty-batch"
        empty_dir.mkdir(parents=True, exist_ok=True)
        empty_service = ServiceHarness(
            "empty",
            free_port(),
            [sys.executable, "-m", "csqc.service", "--port", "0"],
            env={
                "CSQC_BATCH_DIR": str(empty_dir),
                "CSQC_DB_PATH": str(work_dir / "data" / "empty.db"),
                "CSQC_SNAPSHOT_DIR": str(work_dir / "data" / "empty-snapshots"),
            },
        )
        empty_service.argv = [
            sys.executable,
            "-m",
            "csqc.service",
            "--port",
            str(empty_service.port),
        ]
        try:
            empty_service.start()
            empty_service.wait_ready()
            shoot(
                session,
                f"{empty_service.base_url}/?live=off",
                out_dir / "04-empty.png",
                width=1440,
                height=900,
                wait_js=(
                    "document.querySelector('.panel--visits')"
                    ".dataset.regionState === 'empty'"
                ),
            )
            note("04-empty.png 抓完（空态：还没投递批次）")
        finally:
            empty_service.stop()

        # ============ 四、错态：数据源不可用提示条 ============
        with MdmStub() as stub:
            degraded_dir = stage_batch(
                "degraded-batch", sample_batch, "batch-2026-1203.xlsx"
            )
            degraded_service = ServiceHarness(
                "degraded",
                free_port(),
                [sys.executable, "-m", "csqc.service", "--port", "0"],
                env={
                    "CSQC_BATCH_DIR": str(degraded_dir),
                    "CSQC_DB_PATH": str(work_dir / "data" / "degraded.db"),
                    "CSQC_SNAPSHOT_DIR": str(work_dir / "data" / "degraded-snapshots"),
                    "MDM_BASE_URL": stub.base_url,
                    "MDM_TOKEN": "screenshot-stub-token",
                    "CSQC_POLL_INTERVAL": "3",
                },
            )
            degraded_service.argv = [
                sys.executable,
                "-m",
                "csqc.service",
                "--port",
                str(degraded_service.port),
                "--poll-interval",
                "3",
            ]
            try:
                degraded_service.start()
                degraded_service.wait_ready()
                # 替身让科室接口通、人员接口 401，这一轮取数整体判失败
                # （没有可用快照，所以是 failed 而不是 stale）——两种都算
                # 「数据源不可用」，页面都走顶部那条橙色提示条。
                summary = wait_summary(
                    degraded_service,
                    lambda payload: source_status(payload, "mdm_api")
                    in ("stale", "failed"),
                    timeout=90.0,
                )
                stale_message = ""
                for item in summary.get("sources", []):
                    if item.get("source") == "mdm_api":
                        stale_message = str(item.get("message", ""))
                note(f"05 错态数据源提示：{stale_message}")
                shoot(
                    session,
                    f"{degraded_service.base_url}/?live=off",
                    out_dir / "05-error.png",
                    width=1600,
                    height=900,
                    wait_js=(
                        "document.querySelector('[data-role=\"summary-source-stale\"]')"
                        ".classList.contains('is-visible')"
                        " && document.querySelectorAll('#batch-select option').length > 1"
                    ),
                )
                note("05-error.png 抓完（数据源不可用提示条）")
            finally:
                degraded_service.stop()

    if not args.keep_batch:
        shutil.rmtree(work_dir, ignore_errors=True)
    else:
        note(f"临时目录保留在：{work_dir}")

    print("\n抓图完成：")
    for line in shot_log:
        print(f"  - {line}")
    return 0


if __name__ == "__main__":
    import urllib.parse  # noqa: E402 - 放最后避免顶部 import 过长

    raise SystemExit(main())
