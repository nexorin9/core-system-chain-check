"""优雅停机：收到 SIGTERM 之后按顺序收尾。

停机顺序是刻意排的，每一步都为「不留半截状态」服务：

1. **停轮询**——不再取新数据，避免停机过程中还在往库里写；
2. **断 SSE**——页面上的长连接会一直挂着，systemd 会等到超时才动手；
   停机事件置位后连接自己收尾，浏览器那边收到一条 ``shutdown`` 帧；
3. **等在途判定**——正在跑的那批判定要跑完并落库，不能半截丢掉；
4. **落盘**——SQLite 做一次 WAL checkpoint，把状态并进主库文件；再写一份
   ``data/runtime-state.json``，记下停机时间、条款表版本、库里还剩多少断点，
   运维第二天早上第一眼就知道服务是什么时候停的、停了以后还剩多少活。

停机事件（:class:`threading.Event`）是这一段的总闸：SSE 生成器每 0.25 秒
看一次它，判定与轮询线程也看它，谁都不用改就能配合停机。
"""

from __future__ import annotations

import contextlib
import json
import signal
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Generator, Optional, Sequence

from ..db import connect, init_db

#: 运行状态文件默认落点（与本地库同目录）。
DEFAULT_STATE_PATH = Path("data/runtime-state.json")

#: 停机时等待在途判定的默认上限（秒）。
DEFAULT_DRAIN_TIMEOUT = 30.0


@dataclass
class ShutdownReport:
    """一次停机收尾的结果。

    Attributes:
        reason: 停机原因（收到什么信号 / 谁叫停的）。
        stopped_pollers: 已停的只读源轮询器数。
        stopped_watcher: 批次监听是否已停。
        in_flight_finished: 在途判定是否全部跑完。
        in_flight_remaining: 停机时仍在跑的判定数（没跑完时大于 0）。
        checkpointed: 是否做过 WAL checkpoint。
        state_path: 运行状态文件落点。
        duration_ms: 收尾耗时（毫秒）。
        steps: 逐步记录（给日志看）。
    """

    reason: str = ""
    stopped_pollers: int = 0
    stopped_watcher: bool = False
    in_flight_finished: bool = True
    in_flight_remaining: int = 0
    checkpointed: bool = False
    state_path: str = ""
    duration_ms: int = 0
    steps: list = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "reason": self.reason,
            "stopped_pollers": self.stopped_pollers,
            "stopped_watcher": self.stopped_watcher,
            "in_flight_finished": self.in_flight_finished,
            "in_flight_remaining": self.in_flight_remaining,
            "checkpointed": self.checkpointed,
            "state_path": self.state_path,
            "duration_ms": self.duration_ms,
            "steps": list(self.steps),
        }

    def render(self) -> str:
        """渲染成一行中文摘要（写进停机日志）。"""
        drain = (
            "在途判定已跑完"
            if self.in_flight_finished
            else f"仍有 {self.in_flight_remaining} 条在途判定未跑完"
        )
        return (
            f"停机收尾完成（{self.reason or '未注明原因'}）："
            f"已停轮询 {self.stopped_pollers} 个｜批次监听已停 "
            f"{'是' if self.stopped_watcher else '否'}｜{drain}｜"
            f"WAL 落盘 {'已做' if self.checkpointed else '未做'}｜"
            f"运行状态 {self.state_path or '（未落盘）'}｜"
            f"耗时 {self.duration_ms} 毫秒"
        )


def checkpoint_database(db_path: Path) -> bool:
    """把 SQLite 的 WAL 并回主库文件。

    Args:
        db_path: 库文件路径。

    Returns:
        成功返回 ``True``；库不存在或 checkpoint 失败返回 ``False``。
    """
    path = Path(db_path)
    if not path.exists():
        return False
    try:
        connection = connect(path)
    except sqlite3.Error:
        return False
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
        return True
    except sqlite3.Error:
        return False
    finally:
        connection.close()


def write_runtime_state(
    state_path: Path,
    payload: Dict[str, Any],
) -> Path:
    """写运行状态文件。

    Args:
        state_path: 落盘路径。
        payload: 状态内容。

    Returns:
        实际写入的路径。
    """
    target = Path(state_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return target


def build_runtime_state(
    *,
    db_path: Path,
    clause_version: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """汇总运行状态（库里还剩多少活）。

    Args:
        db_path: 库文件路径。
        clause_version: 条款表版本。
        extra: 附加字段。

    Returns:
        可 JSON 序列化的状态字典。统计取不到时给 ``-1``（表示「未知」），
        不给 ``0``——「不知道」和「确实是 0 条」在运维眼里不是一回事。
    """
    payload: Dict[str, Any] = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db_path": str(db_path),
        "clause_version": clause_version,
    }
    try:
        # init_db 而不是 connect：库刚建好还没建过表时，统计要能给出 0
        # 而不是「表不存在」。
        connection = init_db(Path(db_path))
    except sqlite3.Error:
        connection = None
    if connection is not None:
        try:
            for label, sql in (
                ("visits", "SELECT COUNT(*) FROM visits"),
                ("doc_events", "SELECT COUNT(*) FROM doc_events"),
                ("breakpoints", "SELECT COUNT(*) FROM breakpoints"),
            ):
                try:
                    payload[label] = int(connection.execute(sql).fetchone()[0])
                except sqlite3.Error:
                    payload[label] = -1
        finally:
            connection.close()
    if extra:
        payload.update(extra)
    return payload


def install_signal_handlers(
    server: Any,
    handler: Callable[[int, Any], None],
    *,
    signals: Sequence[int] = (signal.SIGTERM, signal.SIGINT),
) -> bool:
    """把 SIGTERM / SIGINT 接管到自己的处理函数上。

    uvicorn 自己会装信号处理器（收到信号后置 ``should_exit``），但它**不会**
    替产品做收尾。本函数在 uvicorn 装完之后换上我们自己的处理器，处理器里
    既让 uvicorn 退出，也触发产品的停机流程。

    Args:
        server: :class:`uvicorn.Server` 实例。
        handler: 信号处理函数，签名 ``(signum, frame)``。
        signals: 要接管的信号。

    Returns:
        接管成功返回 ``True``；当前不在主线程（不能装信号处理器）或 uvicorn
        版本不认识这两种接管方式时返回 ``False``——此时仍由 uvicorn 处理
    信号，服务照常优雅退出，只是少了我们自己那一段收尾提示。
    """
    if threading.current_thread() is not threading.main_thread():
        return False

    if hasattr(server, "capture_signals"):
        original = server.capture_signals

        @contextlib.contextmanager
        def capture_signals() -> Generator[None, None, None]:
            with original():
                for sig in signals:
                    signal.signal(sig, handler)
                yield

        server.capture_signals = capture_signals
        return True

    if hasattr(server, "install_signal_handlers"):
        original = server.install_signal_handlers

        def install_signal_handlers() -> None:
            original()
            for sig in signals:
                signal.signal(sig, handler)

        server.install_signal_handlers = install_signal_handlers
        return True

    return False


__all__ = [
    "DEFAULT_DRAIN_TIMEOUT",
    "DEFAULT_STATE_PATH",
    "ShutdownReport",
    "build_runtime_state",
    "checkpoint_database",
    "install_signal_handlers",
    "write_runtime_state",
]
