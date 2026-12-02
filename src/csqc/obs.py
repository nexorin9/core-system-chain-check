"""结构化日志与运行度量。

现场判断「数据是不是断了」靠两样东西：页面顶部那条运行摘要条，和日志文件。
这两样在本模块里各有底座：

* :class:`StructuredLogger` —— 一行一条 JSON 的结构化日志；
* :func:`memory_usage_mb` —— 当前进程内存占用（摘要条上那个数字）。

**字段固定**这一点是刻意的：现场查日志靠 ``grep`` 与 ``jq``，六个字段每行
都在，查询时不必写「有没有这个键」的判断。

.. code-block:: text

    {"ts":"2026-12-02 11:48:03","level":"info","event":"judge_batch",
     "visit_no":"","duration_ms":12,"result":"ok","source":"batch_xlsx"}

六个固定字段的含义：

============  ==========================================================
字段          含义
============  ==========================================================
``ts``        发生时间，``YYYY-MM-DD HH:MM:SS``
``level``     ``info`` / ``warn`` / ``error``
``event``     事件名（``judge_batch`` / ``source_poll`` / ``source_status`` …）
``visit_no``  住院号；与住院无关的事件留空串
``duration_ms``耗时（毫秒）；与耗时无关的事件留 ``null``
``result``    结果码（``ok`` / ``stale`` / ``failed`` / ``倒挂`` …）
============  ==========================================================

其余字段按事件自带（``source`` / ``batch_no`` / ``rule_code`` / ``count`` …），
直接跟在后面，键名同样固定下来，便于按事件类型写查询。

**日志写不进去也不能把服务带崩**：磁盘满、目录权限不对时，日志降级为
「只往标准输出写」，服务继续跑，断点照常推——可观测性是给人看的，不该
反过来把业务停掉。
"""

from __future__ import annotations

import json
import os
import resource
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, TextIO

from .config import DEFAULT_LOG_PATH

#: 日志落盘路径的环境变量名。
LOG_PATH_ENV = "CSQC_LOG_PATH"

#: 每行必带的字段（顺序即日志里出现的顺序）。
REQUIRED_FIELDS = (
    "ts",
    "level",
    "event",
    "visit_no",
    "duration_ms",
    "result",
)

#: 日志级别。
LEVEL_INFO = "info"
LEVEL_WARN = "warn"
LEVEL_ERROR = "error"

#: 事件名：服务起来了。
EVENT_SERVICE_START = "service_start"
#: 事件名：一次只读源轮询。
EVENT_SOURCE_POLL = "source_poll"
#: 事件名：数据源健康状态变化。
EVENT_SOURCE_STATUS = "source_status"
#: 事件名：一批判定。
EVENT_JUDGE_BATCH = "judge_batch"
#: 事件名：一次住院的判定。
EVENT_JUDGE_VISIT = "judge_visit"
#: 事件名：发现一条新断点。
EVENT_BREAKPOINT = "breakpoint"
#: 事件名：取数失败（降级到上次快照）。
EVENT_SOURCE_DEGRADED = "source_degraded"
#: 事件名：一次运行摘要快照（各源健康 + 还欠多少）。
#:
#: 这条与 :data:`EVENT_JUDGE_BATCH` 的分工：``judge_batch`` 记的是
#: 「这一批判出了什么」，``run_summary`` 记的是「**此刻**现场是什么样」——
#: 各数据源上次成功时间、待重发单数、拒判条数、本批耗时、内存占用。
#: 运维问「现在数据断没断、还欠多少单」时，查这一条即可，不必翻批次历史。
EVENT_RUN_SUMMARY = "run_summary"


def memory_usage_mb() -> float:
    """当前进程内存占用（MB）。

    取不到就返回 ``0.0``——这个数字只给运维看，取不到时宁可显示 0，
    也不能因为一个度量把摘要条整个拖挂。

    Linux 下读 ``/proc/self/statm`` 的常驻页数（当前 RSS）；macOS 与其它
    平台没有这个文件，退回 ``ru_maxrss``（进程内存峰值），量纲按平台换算。

    Returns:
        内存占用（MB，保留一位小数）。
    """
    try:
        with open("/proc/self/statm", "r", encoding="ascii") as handle:
            fields = handle.read().split()
        if len(fields) >= 2:
            page_size = os.sysconf("SC_PAGE_SIZE")
            return round(int(fields[1]) * page_size / (1024 * 1024), 1)
    except (OSError, ValueError):
        pass

    try:
        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (OSError, ValueError):  # pragma: no cover - 平台不支持时
        return 0.0
    # ru_maxrss 在 Linux 是 KB、在 macOS 是字节。
    divisor = 1024 * 1024 if sys.platform == "darwin" else 1024
    return round(usage / divisor, 1)


class StructuredLogger:
    """一行一条 JSON 的结构化日志。

    Attributes:
        path: 日志落盘路径；``None`` 表示只往标准输出写。
        echo: 是否同时把日志行写到标准输出（开发时开，院内部署一般关）。
        degraded: 日志文件写不进去时置位（降级为只写标准输出）。
        write_errors: 累计的写失败次数（摘要条上会点名）。
    """

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        echo: bool = False,
        stream: Optional[TextIO] = None,
        clock: Optional[Callable[[], str]] = None,
    ) -> None:
        """Args:
        path: 日志落盘路径；``None`` 表示不落盘。
        echo: 是否同时写标准输出。
        stream: 标准输出流（缺省 ``sys.stdout``）。
        clock: 时间戳来源（返回 ``YYYY-MM-DD HH:MM:SS``）；测试可注入假时钟。
        """
        self.path = Path(path) if path is not None else None
        self.echo = bool(echo)
        self.stream = stream if stream is not None else sys.stdout
        self.clock = clock
        self.degraded = False
        self.write_errors = 0
        self._lock = threading.Lock()
        self._handle: Optional[TextIO] = None

    # —— 构造 ——

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        echo: bool = False,
        stream: Optional[TextIO] = None,
        clock: Optional[Callable[[], str]] = None,
    ) -> "StructuredLogger":
        """按环境变量装配日志器。

        路径取 ``$CSQC_LOG_PATH``，缺省 ``logs/csqc.log``。路径写错**不**
        在这里报错——日志器降级即可，服务要能起来。

        Args:
            env: 环境变量映射；缺省用 :data:`os.environ`。
            echo: 是否同时写标准输出。
            stream: 标准输出流。
            clock: 时间戳来源。

        Returns:
            :class:`StructuredLogger`。
        """
        source: Mapping[str, str] = env if env is not None else os.environ
        raw = str(source.get(LOG_PATH_ENV, "") or "").strip()
        return cls(
            Path(raw) if raw else Path(DEFAULT_LOG_PATH),
            echo=echo,
            stream=stream,
            clock=clock,
        )

    # —— 写日志 ——

    def event(
        self,
        name: str,
        *,
        level: str = LEVEL_INFO,
        visit_no: str = "",
        duration_ms: Optional[float] = None,
        result: str = "ok",
        **extra: Any,
    ) -> Dict[str, Any]:
        """记一条结构化日志并返回这条记录。

        六个固定字段永远在记录里（没有值就留空串或 ``null``）；事件自带的
        附加字段跟在后面，**不能覆盖**固定字段——那样查询脚本会在某天
        突然查不到东西。

        Args:
            name: 事件名。
            level: 日志级别。
            visit_no: 住院号；与住院无关留空。
            duration_ms: 耗时（毫秒）；与耗时无关留 ``None``。
            result: 结果码。
            **extra: 事件自带的附加字段。

        Returns:
            写出去的这条记录（字典）。
        """
        record: Dict[str, Any] = {
            "ts": self._now(),
            "level": level,
            "event": name,
            "visit_no": visit_no or "",
            "duration_ms": duration_ms,
            "result": result,
        }
        for key, value in extra.items():
            if key in record:
                continue
            record[key] = value

        line = json.dumps(record, ensure_ascii=False, default=str)
        self._write(line)
        return record

    def close(self) -> None:
        """关掉日志文件句柄（停机收尾时调）。"""
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None

    def status(self) -> Dict[str, Any]:
        """日志器自身的状态（给页面摘要条看）。

        日志写不进去时服务**照常跑**（降级为只写标准输出），但这件事必须
        让人知道——否则现场看到的页面「一切正常」，日志却一个字都没落，
        出事时连日志都没得翻。所以摘要条上会点名「日志写入异常」。

        Returns:
            ``{"path": 日志路径, "degraded": 是否已降级, "write_errors": 累计失败次数}``。
        """
        with self._lock:
            return {
                "path": str(self.path) if self.path is not None else "",
                "degraded": self.degraded,
                "write_errors": self.write_errors,
            }

    # —— 内部 ——

    def _now(self) -> str:
        """当前时间戳。"""
        if self.clock is not None:
            return self.clock()
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _write(self, line: str) -> None:
        """写一行日志；写不进去就降级，不抛异常。"""
        with self._lock:
            if self.echo and self.stream is not None:
                try:
                    self.stream.write(line + "\n")
                    self.stream.flush()
                except (OSError, ValueError):
                    pass

            if self.path is None:
                return

            handle = self._handle
            if handle is None:
                handle = self._open()
                if handle is None:
                    return
                self._handle = handle
            try:
                handle.write(line + "\n")
                handle.flush()
            except (OSError, ValueError):
                self.write_errors += 1
                self.degraded = True
                try:
                    handle.close()
                except OSError:
                    pass
                self._handle = None

    def _open(self) -> Optional[TextIO]:
        """打开日志文件；打不开就降级为只写标准输出。"""
        assert self.path is not None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            return self.path.open("a", encoding="utf-8")
        except OSError:
            self.write_errors += 1
            self.degraded = True
            return None


__all__ = [
    "DEFAULT_LOG_PATH",
    "EVENT_BREAKPOINT",
    "EVENT_JUDGE_BATCH",
    "EVENT_JUDGE_VISIT",
    "EVENT_RUN_SUMMARY",
    "EVENT_SERVICE_START",
    "EVENT_SOURCE_DEGRADED",
    "EVENT_SOURCE_POLL",
    "EVENT_SOURCE_STATUS",
    "LEVEL_ERROR",
    "LEVEL_INFO",
    "LEVEL_WARN",
    "LOG_PATH_ENV",
    "REQUIRED_FIELDS",
    "StructuredLogger",
    "memory_usage_mb",
]
