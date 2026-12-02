"""待重发队列（outbox）：出站写回失败的整改单落这里，页面显示「待重发」。

整改单系统临时不可用（限流、服务端错误、院内网抖动）时，本产品**不静默
丢单**：请求体连同幂等键落进 ``outbox`` 表，页面上这条断点显示「待重发」，
等对端恢复后由重放入口再发一次。

三条纪律：

* **幂等**：队列以 ``idempotency_key`` 唯一；同一条断点重复入队只更新尝试
  次数，不产生第二条。重放时带同一个键，对端不会重复建单。
* **不丢单**：入队即落库，进程重启不丢；重放失败继续留在队列里并累加尝试
  次数，不会因为失败一次就消失。
* **页面说人话**：队列状态映射成「待重发 / 已发出 / 重发仍失败」三档，
  附一句排查提示（见 :data:`PAGE_STATUS`）。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from ..audit import log_retry
from .client import BACKOFF_SECONDS, QcIssueClient, QcIssueRequest, ReceiptStore
from .state import BreakpointKey

#: 队列状态：等待重发。
OUTBOX_PENDING = "pending"

#: 队列状态：已重发成功。
OUTBOX_SENT = "sent"

#: 队列状态：重发仍失败（继续留在队列里）。
OUTBOX_FAILED = "failed"

#: 队列落盘时额外记的内部字段前缀（**不属于出站请求体**，重发时会被
#: :meth:`QcIssueRequest.from_payload` 忽略，不会发给对端）。
BREAKPOINT_FIELD = "_breakpoint"
OPERATOR_FIELD = "_operator"

#: 队列状态 → 页面显示（标签 / 语气 / 一句排查提示）。
PAGE_STATUS: Mapping[str, Mapping[str, str]] = {
    OUTBOX_PENDING: {
        "label": "待重发",
        "tone": "warning",
        "hint": "已进待重发队列，等医务科工单系统恢复后自动重发",
    },
    OUTBOX_SENT: {
        "label": "已发出",
        "tone": "success",
        "hint": "整改单已外发并拿到回执号",
    },
    OUTBOX_FAILED: {
        "label": "重发仍失败",
        "tone": "danger",
        "hint": "自动重发仍未成功，请到医务科工单系统手工确认后在此关单",
    },
}


def _now() -> datetime:
    """当前时间。"""
    return datetime.now()


def _stamp(moment: datetime) -> str:
    """时间 → ``YYYY-MM-DD HH:MM:SS`` 形态。"""
    return moment.strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class OutboxEntry:
    """队列里的一条待重发整改单。

    Attributes:
        id: 行 id。
        idempotency_key: 幂等键。
        payload: 出站请求体（落盘后可原样重放）。
        attempts: 已尝试次数。
        last_error: 最近一次失败原因。
        status: 队列状态，取 :data:`OUTBOX_PENDING` 等。
        created_at: 入队时间。
        next_retry_at: 下次可重发时间。
    """

    id: int
    idempotency_key: str
    payload: Dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    last_error: str = ""
    status: str = OUTBOX_PENDING
    created_at: str = ""
    next_retry_at: str = ""

    def request(self) -> QcIssueRequest:
        """还原成可重发的请求。"""
        return QcIssueRequest.from_payload(self.payload)

    def breakpoint_key(self) -> Optional[BreakpointKey]:
        """这条待重发单对应的断点定位键；入队时没记则返回 ``None``。"""
        raw = self.payload.get(BREAKPOINT_FIELD)
        if not isinstance(raw, Mapping):
            return None
        return BreakpointKey(
            visit_no=str(self.payload.get("visit_no", "")),
            rule_code=str(self.payload.get("rule_code", "")),
            node_kind=str(raw.get("node_kind", "")),
            doc_id=str(raw.get("doc_id", "")),
        )

    def operator(self) -> str:
        """入队时的操作人（重发成功后的状态推进要记在谁名下）。"""
        return str(self.payload.get(OPERATOR_FIELD, ""))

    def page_state(self) -> Mapping[str, str]:
        """页面状态映射（标签 / 语气 / 提示）。"""
        return PAGE_STATUS.get(self.status, PAGE_STATUS[OUTBOX_PENDING])


@dataclass
class ReplayOutcome:
    """一次重发的结果。

    Attributes:
        idempotency_key: 幂等键。
        ok: 是否重发成功。
        receipt_no: 拿到的回执号。
        error: 失败原因。
        attempts: 队列里累计的尝试次数。
    """

    idempotency_key: str
    ok: bool = False
    receipt_no: str = ""
    error: str = ""
    attempts: int = 0


class Outbox:
    """待重发队列的持久化与重放。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        backoff: Sequence[float] = BACKOFF_SECONDS,
    ) -> None:
        """Args:
        connection: 数据库连接。
        backoff: 重发失败后的退避序列（秒），决定 ``next_retry_at``。
        """
        self.connection = connection
        self.backoff: List[float] = list(backoff)

    # —— 入队 ——

    def enqueue(
        self,
        request: QcIssueRequest,
        error: str = "",
        *,
        operator: str = "",
        key: Optional[BreakpointKey] = None,
    ) -> OutboxEntry:
        """把一条发不出去的整改单入队。

        同幂等键重复入队只更新尝试次数与错误信息，不产生第二条。

        Args:
            request: 出站请求。
            error: 失败原因（写进 ``last_error``）。
            operator: 操作人（写审计用）。
            key: 断点定位键；给了就一并落盘，重发成功后好把状态推进到「已开单」。

        Returns:
            队列条目。
        """
        idempotency_key = request.idempotency_key
        stored = request.as_payload()
        if key is not None:
            stored[BREAKPOINT_FIELD] = {
                "node_kind": key.node_kind,
                "doc_id": key.doc_id,
            }
        if operator:
            stored[OPERATOR_FIELD] = operator
        payload = json.dumps(stored, ensure_ascii=False, sort_keys=True)
        existing = self.connection.execute(
            "SELECT id, attempts FROM outbox WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        now = _now()

        if existing is None:
            cursor = self.connection.execute(
                """
                INSERT INTO outbox (
                    idempotency_key, payload, attempts, last_error,
                    status, created_at, next_retry_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    payload,
                    str(error),
                    OUTBOX_PENDING,
                    _stamp(now),
                    _stamp(now + timedelta(seconds=self._delay(0))),
                ),
            )
            row_id = int(cursor.lastrowid or 0)
        else:
            row_id = int(existing["id"])
            attempts = int(existing["attempts"]) + 1
            self.connection.execute(
                """
                UPDATE outbox
                   SET payload = ?, attempts = ?, last_error = ?,
                       status = ?, next_retry_at = ?
                 WHERE idempotency_key = ?
                """,
                (
                    payload,
                    attempts,
                    str(error),
                    OUTBOX_PENDING,
                    _stamp(now + timedelta(seconds=self._delay(attempts - 1))),
                    idempotency_key,
                ),
            )

        log_retry(
            self.connection,
            request.visit_no,
            request.rule_code,
            attempt=self.attempts_of(idempotency_key),
            error=error or "整改单外发失败，已入待重发队列",
            operator=operator,
            clause_version=self._clause_version_for(
                request.visit_no,
                request.rule_code,
                key.node_kind if key is not None else "",
                key.doc_id if key is not None else "",
            ),
        )
        entry = self.get(row_id)
        assert entry is not None  # 刚写进去的条目必然读得到
        return entry

    # —— 查询 ——

    def get(self, row_id: int) -> Optional[OutboxEntry]:
        """按行 id 取条目。"""
        row = self.connection.execute(
            "SELECT * FROM outbox WHERE id = ?", (row_id,)
        ).fetchone()
        return self._to_entry(row) if row is not None else None

    def find(self, idempotency_key: str) -> Optional[OutboxEntry]:
        """按幂等键取条目。"""
        row = self.connection.execute(
            "SELECT * FROM outbox WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return self._to_entry(row) if row is not None else None

    def entries(
        self,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[OutboxEntry]:
        """列出队列条目（按入队时间正序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM outbox {where} ORDER BY id"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.connection.execute(sql, params).fetchall()
        return [self._to_entry(row) for row in rows]

    def pending(self, *, due_only: bool = False, limit: Optional[int] = None) -> List[OutboxEntry]:
        """待重发条目。

        Args:
            due_only: 只取「已到重发时间」的条目。
            limit: 最多取几条。
        """
        entries = self.entries(status=OUTBOX_PENDING, limit=limit)
        if not due_only:
            return entries
        now = _stamp(_now())
        return [item for item in entries if not item.next_retry_at or item.next_retry_at <= now]

    def count_pending(self) -> int:
        """待重发条数（页面运行摘要条用）。"""
        row = self.connection.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE status = ?", (OUTBOX_PENDING,)
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    def attempts_of(self, idempotency_key: str) -> int:
        """某条已尝试次数。"""
        row = self.connection.execute(
            "SELECT attempts FROM outbox WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return int(row["attempts"]) if row is not None else 0

    def page_hint(self, idempotency_key: str) -> str:
        """队列里某条单子的页面提示。

        Args:
            idempotency_key: 幂等键。

        Returns:
            页面提示（不在队列里则返回空串）。
        """
        entry = self.find(idempotency_key)
        if entry is None:
            return ""
        return str(entry.page_state().get("hint", ""))

    def _clause_version_for(
        self,
        visit_no: str,
        rule_code: str,
        node_kind: str = "",
        doc_id: str = "",
    ) -> str:
        """查这条断点**当初判定时**所用的条款表版本。

        重试事件也要带条款版本：评审现场问「这张单是按哪一版条款开的」，
        答案得从事件里直接读出来。查不到就留空——不猜版本。
        """
        row = self.connection.execute(
            """
            SELECT clause_version FROM breakpoints
             WHERE visit_no = ? AND rule_code = ?
               AND (? = '' OR node_kind = ?) AND (? = '' OR doc_id = ?)
             ORDER BY id DESC LIMIT 1
            """,
            (visit_no, rule_code, node_kind, node_kind, doc_id, doc_id),
        ).fetchone()
        if row is None:
            return ""
        return str(row["clause_version"] or "")

    # —— 状态流转 ——

    def mark_sent(self, idempotency_key: str, receipt_no: str = "") -> None:
        """标记为已重发成功。"""
        detail = f"整改单重发成功，回执号 {receipt_no}" if receipt_no else "整改单重发成功"
        self.connection.execute(
            """
            UPDATE outbox
               SET status = ?, last_error = '', next_retry_at = ''
             WHERE idempotency_key = ?
            """,
            (OUTBOX_SENT, idempotency_key),
        )
        row = self.connection.execute(
            "SELECT payload FROM outbox WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if row is not None:
            payload = json.loads(row["payload"])
            raw_key = payload.get(BREAKPOINT_FIELD)
            node_kind = doc_id = ""
            if isinstance(raw_key, Mapping):
                node_kind = str(raw_key.get("node_kind", ""))
                doc_id = str(raw_key.get("doc_id", ""))
            log_retry(
                self.connection,
                str(payload.get("visit_no", "")),
                str(payload.get("rule_code", "")),
                attempt=self.attempts_of(idempotency_key),
                error=detail,
                clause_version=self._clause_version_for(
                    str(payload.get("visit_no", "")),
                    str(payload.get("rule_code", "")),
                    node_kind,
                    doc_id,
                ),
            )

    def mark_failed(self, idempotency_key: str, error: str) -> None:
        """标记为「重发仍失败」，并累加尝试次数与下次重发时间。"""
        attempts = self.attempts_of(idempotency_key) + 1
        now = _now()
        self.connection.execute(
            """
            UPDATE outbox
               SET status = ?, attempts = ?, last_error = ?, next_retry_at = ?
             WHERE idempotency_key = ?
            """,
            (
                OUTBOX_FAILED,
                attempts,
                str(error),
                _stamp(now + timedelta(seconds=self._delay(attempts - 1))),
                idempotency_key,
            ),
        )

    # —— 重放 ——

    def replay(
        self,
        client: QcIssueClient,
        *,
        limit: Optional[int] = None,
        receipts: Optional[ReceiptStore] = None,
        on_sent: Optional[Callable[["OutboxEntry", str], None]] = None,
    ) -> List[ReplayOutcome]:
        """重放待重发的整改单。

        成功的记进回执台账并置为「已发出」；失败的留在队列里并累加尝试次数，
        **不会因为失败一次就消失**。

        Args:
            client: 出站客户端。
            limit: 最多重放几条。
            receipts: 回执台账；给了就顺手落回执。
            on_sent: 重发成功的回调（入参为队列条目与回执号）。断点状态推进
                由调用方在这里做——队列本身不碰状态机。

        Returns:
            每条的重发结果。
        """
        outcomes: List[ReplayOutcome] = []
        for entry in self.pending(limit=limit):
            request = entry.request()
            result = client.submit(request)
            if result.ok:
                if receipts is not None:
                    receipts.save(_receipt_from(request, result.receipt_no))
                self.mark_sent(entry.idempotency_key, result.receipt_no)
                if on_sent is not None:
                    on_sent(entry, result.receipt_no)
                outcomes.append(
                    ReplayOutcome(
                        idempotency_key=entry.idempotency_key,
                        ok=True,
                        receipt_no=result.receipt_no,
                        attempts=self.attempts_of(entry.idempotency_key),
                    )
                )
            else:
                self.mark_failed(entry.idempotency_key, result.error)
                outcomes.append(
                    ReplayOutcome(
                        idempotency_key=entry.idempotency_key,
                        ok=False,
                        error=result.error,
                        attempts=self.attempts_of(entry.idempotency_key),
                    )
                )
        return outcomes

    # —— 内部 ——

    def _delay(self, attempt_index: int) -> float:
        """按尝试次数取退避间隔。"""
        if not self.backoff:
            return 0.0
        index = max(0, min(int(attempt_index), len(self.backoff) - 1))
        return float(self.backoff[index])

    @staticmethod
    def _to_entry(row: Mapping[str, Any]) -> OutboxEntry:
        """数据库行 → 队列条目。"""
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        return OutboxEntry(
            id=int(row["id"]),
            idempotency_key=str(row["idempotency_key"]),
            payload=payload if isinstance(payload, dict) else {},
            attempts=int(row["attempts"]),
            last_error=str(row["last_error"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            next_retry_at=str(row["next_retry_at"]),
        )


def _receipt_from(request: QcIssueRequest, receipt_no: str):
    """按请求与回执号造一张回执记录。"""
    from .client import IssueReceipt

    return IssueReceipt(
        idempotency_key=request.idempotency_key,
        visit_no=request.visit_no,
        rule_code=request.rule_code,
        receipt_no=receipt_no,
        payload=json.dumps(request.as_payload(), ensure_ascii=False, sort_keys=True),
        created_at=_stamp(_now()),
    )


__all__ = [
    "OUTBOX_FAILED",
    "OUTBOX_PENDING",
    "OUTBOX_SENT",
    "Outbox",
    "OutboxEntry",
    "PAGE_STATUS",
    "ReplayOutcome",
]
