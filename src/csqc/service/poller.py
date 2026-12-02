"""只读数据源的增量轮询。

常驻服务不能等人来跑脚本。轮询线程按固定间隔问一次只读视图，问到新数据就
判定并推给页面；问不到就**保持安静**，不制造噪声。

两个关键约定：

* **按增量水位取**：水位由取数适配层自己维护（同一条记录不会被反复取回、
  反复判定、反复推送）。
* **取数失败 ≠ 没有违规**：轮询失败时保留上次成功快照，源状态置为「陈旧」，
  页面顶部显示「数据源 X 自 HH:MM 起不可用，已按最后快照显示」。这条文案
  与 :meth:`csqc.ingest.base.AdapterResult.summary` 一致，两处不各写一份。
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from ..ingest.base import STATUS_OK, STATUS_STALE, AdapterResult
from ..obs import EVENT_SOURCE_POLL
from .worker import (
    SOURCE_FAILED,
    SOURCE_OK,
    SOURCE_STALE,
    JudgeWorker,
)


class SourcePoller:
    """按增量水位轮询一个只读数据源。

    Attributes:
        adapter: 取数适配器（自带水位与快照降级）。
        worker: 判定 worker。
        interval: 轮询间隔（秒）。
    """

    def __init__(
        self,
        *,
        adapter,
        worker: JudgeWorker,
        interval: float = 30.0,
        on_result: Optional[Callable[[AdapterResult], None]] = None,
    ) -> None:
        """Args:
        adapter: 取数适配器。
        worker: 判定 worker。
        interval: 轮询间隔（秒）。
        on_result: 每轮结束后的回调（自检用）。
        """
        self.adapter = adapter
        self.worker = worker
        self.interval = max(1.0, float(interval))
        self.on_result = on_result
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.rounds = 0

    # —— 单轮 ——

    def run_once(self) -> AdapterResult:
        """轮询一次并处理结果。

        Returns:
            :class:`~csqc.ingest.base.AdapterResult`（取数失败已由适配器降级，
            这里不抛异常）。
        """
        with self._lock:
            self.rounds += 1

        started = time.monotonic()
        result = self.adapter.fetch()
        duration_ms = int((time.monotonic() - started) * 1000)
        source = result.source

        if result.status == STATUS_OK:
            self.worker.mark_source(
                source,
                SOURCE_OK,
                f"数据源 {source} 正常，本次取到事件 {len(result.events)} 条",
                last_success_at=result.last_success_at or _stamp(),
                event_count=len(result.events),
            )
            if result.events:
                self.worker.process_events(result.events, source=source)
        elif result.status == STATUS_STALE:
            self.worker.mark_source(
                source,
                SOURCE_STALE,
                result.summary(),
                last_success_at=result.last_success_at,
                stale_since=(
                    result.stale_since.strftime("%H:%M")
                    if result.stale_since is not None
                    else _stamp()
                ),
                event_count=len(result.events),
            )
            # 快照里是上一次成功取到的数据：库里一条都没有时用它补种子，
            # 否则「服务刚起来就断线」会让页面空着，而其实有可用快照。
            if result.events and not self.worker.has_events():
                self.worker.process_events(result.events, source=source)
        else:
            self.worker.mark_source(
                source,
                SOURCE_FAILED,
                result.summary(),
                event_count=len(result.events),
            )

        self._log_poll(result, duration_ms)

        if self.on_result is not None:
            self.on_result(result)
        return result

    def _log_poll(self, result: AdapterResult, duration_ms: int) -> None:
        """记一条轮询日志（源、耗时、取到条数、结果码）。"""
        logger = getattr(self.worker, "logger", None)
        if logger is None:
            return
        try:
            logger.event(
                EVENT_SOURCE_POLL,
                duration_ms=duration_ms,
                result=result.status,
                source=result.source,
                event_count=len(result.events),
                last_success_at=result.last_success_at,
                stale_since=(
                    result.stale_since.strftime("%Y-%m-%d %H:%M:%S")
                    if result.stale_since is not None
                    else ""
                ),
                errors=len(result.errors),
            )
        except Exception:  # noqa: BLE001 - 日志失败不许影响轮询
            pass

    # —— 线程 ——

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as error:  # noqa: BLE001 - 轮询线程不能因一次异常退出
                self.worker.mark_source(
                    getattr(self.adapter, "source_name", "unknown"),
                    SOURCE_FAILED,
                    f"轮询异常：{error}",
                )
            self._stop.wait(self.interval)

    def start(self) -> None:
        """起轮询线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="csqc-poller", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """停轮询线程（幂等）。"""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None

    @property
    def running(self) -> bool:
        """轮询线程是否在跑。"""
        return self._thread is not None and self._thread.is_alive()


#: 轮询 HIS / EMR 只读视图的轮询器（语义上与通用轮询器一致，留别名便于阅读）。
HisPoller = SourcePoller


def _stamp() -> str:
    """当前时间，``YYYY-MM-DD HH:MM:SS``。"""
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


__all__ = ["HisPoller", "SourcePoller"]
