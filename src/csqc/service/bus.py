"""服务内事件总线：SSE 推送的单一入口。

常驻服务里「发生了什么」必须只有一个出口，否则页面会从各个模块各拉一遍，
轻则页面各处数据对不上，重则漏推。事件总线把这个出口收敛成一处：

* :meth:`EventBus.publish` —— 发布一条事件（断点、状态、摘要、源健康）；
* :meth:`EventBus.subscribe` —— 订阅，拿到一个有界队列；
* :meth:`EventBus.recent` —— 取最近若干条，供**晚订阅**的客户端补齐；
* :meth:`EventBus.events_after` —— 按**游标**补拉断线期间漏掉的那几条。

**慢客户端不拖住服务**：订阅队列有界，满了就丢最旧的一条。浏览器标签页挂
在后台时收不到推送是正常的，重新打开页面时用 :meth:`EventBus.recent`
补齐即可——这是取舍，不是缺陷。

**断线重连靠游标**：每条事件带一个自增序号 :attr:`ServiceEvent.seq`，SSE
帧里写成标准的 ``id:`` 字段。浏览器断线重连时把最后收到的 ``id`` 带回
来，服务端据此把**断线期间那几条**补给它——不用重拉整张清单，也不用
担心页面停在旧数据上。补不全时（游标太老，历史已滚掉）由
:meth:`EventBus.oldest_seq` 判定，页面据此整屏重取。
"""

from __future__ import annotations

import json
import queue
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List

#: 事件类型：判定出了新断点。
EVENT_BREAKPOINTS = "breakpoints"
#: 事件类型：断点状态变更（人工确认 / 开单 / 关闭）。
EVENT_STATE = "state"
#: 事件类型：运行摘要刷新。
EVENT_SUMMARY = "summary"
#: 事件类型：数据源健康变更（正常 / 陈旧 / 失败 / 未配置）。
EVENT_SOURCE = "source"

#: 订阅队列容量：慢客户端最多积压这么多条。
QUEUE_SIZE = 64

#: 事件历史保留条数：晚订阅的客户端按这个量补齐。
HISTORY_SIZE = 50


@dataclass(frozen=True)
class ServiceEvent:
    """一条服务事件。

    Attributes:
        kind: 事件类型，取本模块的 ``EVENT_*`` 常量之一。
        payload: 事件载荷（JSON 可序列化）。
        created_at: 产生时间，``YYYY-MM-DD HH:MM:SS``。
        seq: 自增序号（发布时分配）。断线重连时页面把它当游标带回，
            服务端据此补拉断线期间漏掉的事件。
    """

    kind: str
    payload: Dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    seq: int = 0

    def to_sse(self) -> str:
        """转成 SSE 帧（``id:`` + ``event:`` + ``data:`` + 空行）。

        ``id:`` 用标准 SSE 字段：浏览器 ``EventSource`` 断线重连时会自动
        把最后收到的 id 放进 ``Last-Event-ID`` 请求头带回来。
        """
        body = json.dumps(self.payload, ensure_ascii=False, default=str)
        head = f"id: {self.seq}\n" if self.seq else ""
        return f"{head}event: {self.kind}\ndata: {body}\n\n"


def sse_frame(kind: str, payload: Dict[str, Any], seq: int = 0) -> str:
    """构造一帧 SSE（不带事件名的场合用）。

    Args:
        kind: 事件名。
        payload: 载荷。
        seq: 事件序号；大于 0 时写成标准的 ``id:`` 字段，页面据此记游标。

    Returns:
        SSE 帧文本。
    """
    return ServiceEvent(kind=kind, payload=payload, seq=seq).to_sse()


class EventBus:
    """进程内事件总线（线程安全）。

    Attributes:
        subscriber_count: 当前订阅者数量。
    """

    def __init__(
        self,
        *,
        history: int = HISTORY_SIZE,
        queue_size: int = QUEUE_SIZE,
    ) -> None:
        """Args:
        history: 事件历史保留条数；``0`` 表示不保留。
        queue_size: 单个订阅队列的容量。
        """
        self._lock = threading.Lock()
        self._subscribers: List["queue.Queue[ServiceEvent]"] = []
        self._history: List[ServiceEvent] = []
        self._history_limit = max(0, int(history))
        self._queue_size = max(1, int(queue_size))
        self._seq = 0

    # —— 订阅 ——

    def subscribe(self) -> "queue.Queue[ServiceEvent]":
        """订阅事件流。

        Returns:
            有界队列；调用方负责在断开时调用 :meth:`unsubscribe`。
        """
        channel: "queue.Queue[ServiceEvent]" = queue.Queue(maxsize=self._queue_size)
        with self._lock:
            self._subscribers.append(channel)
        return channel

    def unsubscribe(self, channel: "queue.Queue[ServiceEvent]") -> None:
        """退订；退订一个不存在的队列不报错。"""
        with self._lock:
            if channel in self._subscribers:
                self._subscribers.remove(channel)

    @property
    def subscriber_count(self) -> int:
        """当前订阅者数量（自检用）。"""
        with self._lock:
            return len(self._subscribers)

    # —— 发布 ——

    def publish(self, kind: str, payload: Dict[str, Any]) -> ServiceEvent:
        """发布一条事件。

        Args:
            kind: 事件类型。
            payload: 载荷。

        Returns:
            落定的 :class:`ServiceEvent`。
        """
        with self._lock:
            self._seq += 1
            event = ServiceEvent(
                kind=kind,
                payload=dict(payload),
                created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                seq=self._seq,
            )
            if self._history_limit:
                self._history.append(event)
                if len(self._history) > self._history_limit:
                    del self._history[: len(self._history) - self._history_limit]
            subscribers = list(self._subscribers)

        for channel in subscribers:
            try:
                channel.put_nowait(event)
            except queue.Full:
                # 慢客户端：丢最旧的一条再放新的，发布方绝不阻塞。
                try:
                    channel.get_nowait()
                    channel.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass
        return event

    def recent(self, limit: int = 20) -> List[ServiceEvent]:
        """取最近若干条事件（按时间升序）。

        Args:
            limit: 最多取几条；``0`` 或负数表示全取。

        Returns:
            事件列表。
        """
        with self._lock:
            events = list(self._history)
        if limit and limit > 0:
            events = events[-limit:]
        return events

    # —— 游标（断线重连补拉）——

    def events_after(self, cursor: int, limit: int = 0) -> List[ServiceEvent]:
        """取**游标之后**的历史事件（按序号升序）。

        断线重连时页面把最后收到的序号带回来，服务端据此把这几条补给它，
        页面不必整屏重取。

        Args:
            cursor: 客户端最后收到的序号；``0`` 表示从最早开始。
            limit: 最多补几条；``0`` 表示全补。

        Returns:
            事件列表（序号都大于 ``cursor``）。
        """
        with self._lock:
            events = [event for event in self._history if event.seq > cursor]
        if limit and limit > 0:
            events = events[-limit:]
        return events

    def oldest_seq(self) -> int:
        """历史里还留着的最早序号。

        客户端带来的游标比它还老，说明中间那几条已经滚出历史，补不回来
        ——这时要老实告诉页面「整屏重取」，而不是悄悄少给几条。
        """
        with self._lock:
            if not self._history:
                return 0
            return self._history[0].seq

    def latest_seq(self) -> int:
        """已发布到的最新序号（自检用）。"""
        with self._lock:
            return self._seq


__all__ = [
    "EVENT_BREAKPOINTS",
    "EVENT_SOURCE",
    "EVENT_STATE",
    "EVENT_SUMMARY",
    "EventBus",
    "ServiceEvent",
    "sse_frame",
]
