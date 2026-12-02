"""批次投递目录监听。

质控科的工作方式是把一周一批的抽查清单**导出成 xlsx 丢进目录**，然后继续
干别的。服务要能自己发现这个文件，而不是等人来点「开始核查」。

监听规则很简单：目录里出现**没处理过**（或处理后又被改过）的 xlsx / csv，
就把它读进内部结构、触发本批判定。

**只处理变化过的文件**：靠 ``(mtime, size)`` 指纹判断。改过的文件会被重新
读一次（质控科补了一行数据是常事），没动过的绝不重复判定。

**读不到目录 ≠ 没有新清单**：投递目录权限被收走时，扫描会给出可读的原因
（见 :meth:`BatchWatcher.scan`），该源在摘要条上标成不可用；不会一边读不到
一边报「本轮无新清单」——那是「不知道数据没了还以为有」的典型样子。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..ingest.file_drop import DELIVERY_SUFFIXES, SOURCE, read_batch
from ..rules.table import RuleTable
from .worker import SOURCE_FAILED, SOURCE_OK, JudgeWorker, RunSummary


@dataclass
class BatchScan:
    """一次投递目录扫描的结果。

    Attributes:
        pending: 还没处理过（或已改动）的清单文件。
        error: 扫描失败的原因；空串表示扫描正常。
    """

    pending: List[Path] = field(default_factory=list)
    error: str = ""


class BatchWatcher:
    """监听批次投递目录。

    Attributes:
        directory: 投递目录。
        table: 条款表。
        worker: 判定 worker。
        interval: 扫描间隔（秒）。
    """

    def __init__(
        self,
        *,
        directory: Path,
        table: RuleTable,
        worker: JudgeWorker,
        interval: float = 5.0,
    ) -> None:
        """Args:
        directory: 投递目录。
        table: 条款表。
        worker: 判定 worker。
        interval: 扫描间隔（秒）。
        """
        self.directory = Path(directory)
        self.table = table
        self.worker = worker
        self.interval = max(0.5, float(interval))
        self._seen: Dict[str, Tuple[float, int]] = {}
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    # —— 扫描 ——

    def _signature(self, path: Path) -> Optional[Tuple[float, int]]:
        """文件指纹；读不到就返回 ``None``。"""
        try:
            stat = path.stat()
        except OSError:
            return None
        return (stat.st_mtime, stat.st_size)

    def pending_files(self) -> List[Path]:
        """还没处理过（或已改动）的清单文件。

        目录不存在或不可读时返回空列表——**不抛异常**：投递目录是现场配置，
        它没配好时服务仍应能起来，并在摘要条上说明原因。要区分「没有新清单」
        与「目录读不到」，用 :meth:`scan`。
        """
        return self.scan().pending

    def scan(self) -> BatchScan:
        """扫一次投递目录，把「读不到目录」与「没有新清单」分开。

        这两件事必须分开：**目录读不到却报「本轮无新清单」，等于告诉现场
        「一切正常」**，而实际上质控科投进来的清单一份也没读——这正是
        「不知道数据没了还以为有」。所以目录读不到时这里给出一条可读的
        原因，由 :meth:`run_once` 把该源标成不可用。

        Returns:
            :class:`BatchScan`。
        """
        try:
            entries = sorted(self.directory.iterdir())
        except FileNotFoundError:
            # 目录还没建：现场配置问题，但不是「读不到」，不当失败处理
            # （服务刚起来时目录可能还没建，喊狼没有意义）。
            return BatchScan()
        except PermissionError:
            return BatchScan(
                error=f"投递目录不可读：{self.directory}，请检查目录权限"
                "（质控科投递目录一般只允许信息科账号写入）"
            )
        except OSError as error:
            return BatchScan(error=f"投递目录读取失败：{self.directory}（{error}）")

        pending: List[Path] = []
        for path in entries:
            if not path.is_file() or path.suffix.lower() not in DELIVERY_SUFFIXES:
                continue
            signature = self._signature(path)
            if signature is None:
                continue
            if self._seen.get(str(path)) != signature:
                pending.append(path)
        return BatchScan(pending=pending)

    # —— 单轮 ——

    def run_once(self) -> Optional[RunSummary]:
        """扫描一次并处理变化过的清单。

        Returns:
            本轮 :class:`~csqc.service.worker.RunSummary`；没有新文件时返回
            ``None``。
        """
        scan = self.scan()
        if scan.error:
            # 目录读不到：源标成不可用，摘要条上写清原因——
            # 不能让它继续显示「待命 / 正常」。
            self.worker.mark_source(
                SOURCE,
                SOURCE_FAILED,
                "批次清单读取失败：" + scan.error,
            )
            return None

        pending = scan.pending
        if not pending:
            return None

        events = []
        batch_no = ""
        files: List[str] = []
        errors: List[str] = []
        dept_map: Dict[str, str] = {}
        for path in pending:
            try:
                result = read_batch(path, self.table)
            except (FileNotFoundError, ValueError, OSError) as error:
                errors.append(f"{path.name}：{error}")
                continue
            events.extend(result.events)
            dept_map.update(result.visit_depts)
            files.append(path.name)
            if not batch_no:
                batch_no = path.stem
            signature = self._signature(path)
            if signature is not None:
                self._seen[str(path)] = signature

        if errors:
            self.worker.mark_source(
                SOURCE,
                SOURCE_FAILED,
                "批次清单读取失败：" + "；".join(errors),
            )
        if not events:
            if not errors:
                self.worker.mark_source(
                    SOURCE,
                    SOURCE_OK,
                    f"数据源 {SOURCE} 正常，本轮无新清单（目录内共 {len(pending)} 个待处理）",
                )
            return None

        # 先登记源状态、再判定：这样批次末尾记的那条运行摘要快照里，
        # 「本源的上次成功时间」就是本批的时间，而不是上一批的。
        # （与只读源轮询器的顺序保持一致：那边也是先登记后判定。）
        self.worker.mark_source(
            SOURCE,
            SOURCE_OK,
            f"数据源 {SOURCE} 正常，本批读入 {len(files)} 个清单文件、事件 {len(events)} 条",
            last_success_at=_stamp(),
            event_count=len(events),
        )
        summary = self.worker.process_events(
            events, source=SOURCE, batch_no=batch_no, visit_depts=dept_map
        )
        return summary

    # —— 线程 ——

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as error:  # noqa: BLE001 - 监听线程不能因一次异常退出
                self.worker.mark_source(
                    SOURCE, SOURCE_FAILED, f"批次监听异常：{error}"
                )
            self._stop.wait(self.interval)

    def start(self) -> None:
        """起监听线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="csqc-watcher", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """停监听线程（幂等）。"""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None

    @property
    def running(self) -> bool:
        """监听线程是否在跑。"""
        return self._thread is not None and self._thread.is_alive()


def _stamp() -> str:
    """当前时间，``YYYY-MM-DD HH:MM:SS``。"""
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


__all__ = ["BatchScan", "BatchWatcher"]
