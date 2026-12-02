"""主屏静态托管服务（界面骨架阶段的验证入口）。

用法::

    python -m csqc.web.serve                 # 127.0.0.1:8765
    python -m csqc.web.serve --port 9000

只做一件事：把 ``src/csqc/web/static/`` 下的页面与静态资源发到浏览器，
外加把设计令牌 ``design-system/default/tokens.css`` 以 ``/tokens.css`` 暴露出去。

**为什么不复制一份 tokens.css 到 static/**：令牌文件是单一事实来源，
复制会产生两份可能漂移的副本；这里直接回源读取，页面永远拿到最新令牌。

常驻服务（SSE 推送、判定 worker、批次监听、整改单写回）在后续任务落地，
届时本模块会被 FastAPI 应用取代，页面路径与静态资源路径保持不变。
"""

from __future__ import annotations

import argparse
import os
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

#: 静态资源目录（页面、样式、脚本）。
STATIC_DIR = Path(__file__).resolve().parent / "static"

#: 设计令牌文件（项目根下），以 ``/tokens.css`` 暴露。
TOKENS_CSS = Path(__file__).resolve().parents[3] / "design-system" / "default" / "tokens.css"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class StaticHandler(SimpleHTTPRequestHandler):
    """静态资源处理器：额外把设计令牌挂在 ``/tokens.css``。"""

    def __init__(self, *args, tokens_path: Path, **kwargs) -> None:
        self._tokens_path = tokens_path
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:  # noqa: N802 - 标准库约定的方法名
        if self.path.split("?", 1)[0] == "/tokens.css":
            self._send_tokens()
            return
        super().do_GET()

    def _send_tokens(self) -> None:
        """回源返回令牌文件；令牌缺失时给出明确错误而不是 404 空页。"""
        try:
            data = self._tokens_path.read_bytes()
        except OSError as error:
            body = f"设计令牌读取失败：{error}".encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/css; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - 标准库接口
        sys.stderr.write("[web] %s\n" % (fmt % args))


def build_server(host: str, port: int) -> ThreadingHTTPServer:
    """构造静态服务；令牌文件缺失直接报错，不静默起一个坏页面。"""
    if not STATIC_DIR.is_dir():
        raise FileNotFoundError(f"静态目录不存在：{STATIC_DIR}")
    if not TOKENS_CSS.is_file():
        raise FileNotFoundError(f"设计令牌不存在：{TOKENS_CSS}")
    handler = partial(StaticHandler, directory=str(STATIC_DIR), tokens_path=TOKENS_CSS)
    return ThreadingHTTPServer((host, port), handler)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="主屏静态托管服务（界面骨架阶段）")
    parser.add_argument(
        "--host",
        default=os.environ.get("CSQC_WEB_HOST", DEFAULT_HOST),
        help="监听地址（默认 127.0.0.1，只给本机访问）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("CSQC_WEB_PORT", DEFAULT_PORT)),
        help="监听端口（默认 8765）",
    )
    args = parser.parse_args(argv)

    try:
        server = build_server(args.host, args.port)
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        return 2

    print(f"主屏静态服务已启动：http://{args.host}:{args.port}/")
    print("状态切换：?state=ready|empty|error（默认 loading 骨架态）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
