"""常驻服务的运行时：后台线程 + 停机收尾。

:class:`ServiceRuntime` 是「服务跑起来之后」的那个对象：它管着判定 worker、
事件总线、批次监听、只读源轮询，以及**停机时的收尾顺序**。

停机不是一个动作，是一串有先后的动作（详见
:mod:`csqc.service.shutdown`）：停轮询 → 断 SSE → 等在途判定 → 落盘。
把它们收在一个地方，才不会出现「轮询还在跑就把库关了」这类半截状态。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import List, Optional

from .bus import EventBus
from .poller import SourcePoller
from .shutdown import (
    DEFAULT_DRAIN_TIMEOUT,
    DEFAULT_STATE_PATH,
    ShutdownReport,
    build_runtime_state,
    checkpoint_database,
    write_runtime_state,
)
from .watcher import BatchWatcher
from .worker import JudgeWorker


class ServiceRuntime:
    """常驻服务的运行时（worker + 后台线程 + HTTP 应用）。

    Attributes:
        worker: 判定 worker。
        bus: 事件总线。
        watcher: 批次监听器。
        pollers: 只读源轮询器。
        app: FastAPI 应用。
        shutdown_event: 停机总闸；置位后 SSE 连接自己收尾。
    """

    def __init__(
        self,
        *,
        worker: JudgeWorker,
        bus: EventBus,
        watcher: BatchWatcher,
        pollers: List[SourcePoller],
        app=None,
        state_path: Optional[Path] = None,
    ) -> None:
        """Args:
        worker: 判定 worker。
        bus: 事件总线。
        watcher: 批次监听器。
        pollers: 只读源轮询器。
        app: FastAPI 应用。
        state_path: 运行状态文件落点；缺省 ``data/runtime-state.json``。
        """
        self.worker = worker
        self.bus = bus
        self.watcher = watcher
        self.pollers = pollers
        self.app = app
        self.state_path = Path(state_path or DEFAULT_STATE_PATH)
        self.shutdown_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutdown_reason = ""
        self._shutdown_report: Optional[ShutdownReport] = None

    # —— 起停 ——

    def start(self) -> None:
        """起后台线程（轮询与监听）。"""
        self.watcher.start()
        for poller in self.pollers:
            poller.start()

    def stop(self, timeout: float = 5.0) -> None:
        """停后台线程：先停轮询，再停监听，等在途判定结束。

        这是「只停线程」的轻量口径；完整收尾（含落盘）走 :meth:`shutdown`。
        """
        for poller in self.pollers:
            poller.stop(timeout=timeout)
        self.watcher.stop(timeout=timeout)

    # —— 停机 ——

    def request_shutdown(self, *, reason: str = "") -> None:
        """停机请求：置停机事件、停轮询与监听。

        这一步**不等**在途判定——收到 SIGTERM 时要先让「不再接新活」这件事
        立刻生效，剩下的收尾由 :meth:`shutdown` 接着做。

        Args:
            reason: 停机原因（写进运行状态文件）。
        """
        if reason:
            self._shutdown_reason = reason
        self.shutdown_event.set()
        self.stop()

    def shutdown(
        self,
        *,
        reason: str = "",
        timeout: float = DEFAULT_DRAIN_TIMEOUT,
    ) -> ShutdownReport:
        """完整停机流程（幂等）。

        顺序：置停机事件 → 停轮询与监听 → 等在途判定跑完 → WAL checkpoint
        + 写运行状态文件。重复调用只跑一次，第二次直接返回上一次的结果。

        Args:
            reason: 停机原因（写进运行状态文件）。留空时用
                :meth:`request_shutdown` 记下的那一条。
            timeout: 等在途判定跑完的上限（秒）。

        Returns:
            :class:`~csqc.service.shutdown.ShutdownReport`。
        """
        with self._shutdown_lock:
            if self._shutdown_report is not None:
                return self._shutdown_report

            started = time.monotonic()
            report = ShutdownReport(reason=reason or self._shutdown_reason)

            # ① 总闸置位：SSE 连接自己收尾，页面收到 shutdown 帧。
            self.shutdown_event.set()
            report.steps.append("停机事件已置位（SSE 连接开始收尾）")

            # ② 停轮询与监听：不再取新数据。
            for poller in self.pollers:
                poller.stop(timeout=timeout)
                report.stopped_pollers += 1
            report.steps.append(f"已停只读源轮询 {report.stopped_pollers} 个")
            self.watcher.stop(timeout=timeout)
            report.stopped_watcher = True
            report.steps.append("批次投递监听已停")

            # ③ 等在途判定跑完并落库：不把半批判定丢掉。
            finished = self.worker.wait_idle(timeout=timeout)
            report.in_flight_finished = finished
            report.in_flight_remaining = self.worker.in_flight()
            report.steps.append(
                "在途判定已全部跑完"
                if finished
                else f"仍有 {report.in_flight_remaining} 条在途判定未跑完（超时 {timeout} 秒）"
            )

            # ④ 落盘：WAL 并回主库 + 运行状态文件。
            report.checkpointed = checkpoint_database(self.worker.db_path)
            payload = build_runtime_state(
                db_path=self.worker.db_path,
                clause_version=self.worker.table.version,
                extra={
                    "stopped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "stop_reason": report.reason,
                    "in_flight_finished": finished,
                    "in_flight_remaining": report.in_flight_remaining,
                },
            )
            try:
                written = write_runtime_state(self.state_path, payload)
                report.state_path = str(written)
                report.steps.append(f"运行状态已落盘：{written}")
            except OSError as error:
                report.steps.append(f"运行状态落盘失败：{error}")

            report.duration_ms = int((time.monotonic() - started) * 1000)
            self._shutdown_report = report
            return report


__all__ = ["ServiceRuntime"]
