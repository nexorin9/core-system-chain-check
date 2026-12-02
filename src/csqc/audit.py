"""审计事件落库。

本产品的判定与推进**只由人做**：服务可以算出断点，但不能替质控员确认，
更不能替质控员关单。因此每一次判定、确认、驳回、写回、重试都要留下
可回查的痕迹——等级评审现场被追问「这条结论谁定的、依据哪一版条款」时，
答案必须能从库里直接查出来，而不是靠人回忆。

六类事件：

============  ==================================================
事件          什么时候记
============  ==================================================
``judged``    判定内核给出一条结论（合规 / 违规 / 拒判 / 补记标记都记）
``confirmed`` 质控员在页面上确认了一条断点
``rejected``  质控员驳回了一条断点（**必填理由**，没有理由不给记）
``written_back`` 整改单已外发并拿到回执号
``retry``     出站写回失败，进了退避重试
``permission_denied`` 有人越权推进断点状态，被服务端拒绝（状态未改动）
============  ==================================================

事件落 ``audit_log`` 表，一行一条，带操作人与时间戳。审计写入**永不静默
失败**：记不进去就报错，不吞。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

#: 判定：内核给出一条结论。
AUDIT_JUDGED = "judged"
#: 确认：质控员确认了一条断点。
AUDIT_CONFIRMED = "confirmed"
#: 驳回：质控员驳回了一条断点（必填理由）。
AUDIT_REJECTED = "rejected"
#: 写回：整改单已外发并拿到回执号。
AUDIT_WRITTEN_BACK = "written_back"
#: 重试：出站写回失败，进了退避重试。
AUDIT_RETRY = "retry"
#: 越权被拒：有人推进了不属于自己那一段的断点状态，被服务端拒绝。
AUDIT_PERMISSION_DENIED = "permission_denied"

#: 全部审计事件类型。
AUDIT_EVENT_TYPES: tuple = (
    AUDIT_JUDGED,
    AUDIT_CONFIRMED,
    AUDIT_REJECTED,
    AUDIT_WRITTEN_BACK,
    AUDIT_RETRY,
    AUDIT_PERMISSION_DENIED,
)

#: 事件类型的中文标签，页面上直接显示。
AUDIT_EVENT_LABELS: Mapping[str, str] = {
    AUDIT_JUDGED: "判定",
    AUDIT_CONFIRMED: "确认",
    AUDIT_REJECTED: "驳回",
    AUDIT_WRITTEN_BACK: "写回",
    AUDIT_RETRY: "重试",
    AUDIT_PERMISSION_DENIED: "越权被拒",
}


def _now() -> str:
    """当前时间，统一 ``YYYY-MM-DD HH:MM:SS`` 形态。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class AuditEvent:
    """一条审计事件。

    Attributes:
        event_type: 事件类型，取值见 :data:`AUDIT_EVENT_TYPES`。
        visit_no: 住院号。
        rule_code: 条款号。
        operator: 操作人（院内工号或姓名）。
        detail: 事件细节（自由文本或 JSON 串）。
        clause_version: 判定时所用的条款表版本。
        created_at: 事件时间。
    """

    event_type: str
    visit_no: str = ""
    rule_code: str = ""
    operator: str = ""
    detail: str = ""
    clause_version: str = ""
    created_at: str = ""

    def __post_init__(self) -> None:
        """落库前先校验事件类型与必填内容。"""
        if self.event_type not in AUDIT_EVENT_TYPES:
            known = "、".join(AUDIT_EVENT_TYPES)
            raise ValueError(
                f"审计事件类型必须是 {known} 之一，实际为 {self.event_type!r}"
            )
        if self.event_type == AUDIT_REJECTED and not self.detail.strip():
            raise ValueError("驳回必须写理由，没有理由的驳回不给记")


def log_event(connection: sqlite3.Connection, event: AuditEvent) -> int:
    """落一条审计事件。

    Args:
        connection: 数据库连接。
        event: 审计事件。

    Returns:
        新写入的行 id。
    """
    cursor = connection.execute(
        """
        INSERT INTO audit_log (
            event_type, visit_no, rule_code, operator,
            detail, clause_version, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event.event_type,
            event.visit_no,
            event.rule_code,
            event.operator,
            event.detail,
            event.clause_version,
            event.created_at or _now(),
        ),
    )
    return int(cursor.lastrowid or 0)


def log_judgement(
    connection: sqlite3.Connection,
    visit_no: str,
    rule_code: str,
    operator: str = "",
    detail: str = "",
    clause_version: str = "",
) -> int:
    """记一条判定事件。"""
    return log_event(
        connection,
        AuditEvent(
            event_type=AUDIT_JUDGED,
            visit_no=visit_no,
            rule_code=rule_code,
            operator=operator,
            detail=detail,
            clause_version=clause_version,
        ),
    )


def log_confirmation(
    connection: sqlite3.Connection,
    visit_no: str,
    rule_code: str,
    operator: str = "",
    detail: str = "",
    clause_version: str = "",
) -> int:
    """记一条确认事件（质控员确认了一条断点）。"""
    return log_event(
        connection,
        AuditEvent(
            event_type=AUDIT_CONFIRMED,
            visit_no=visit_no,
            rule_code=rule_code,
            operator=operator,
            detail=detail,
            clause_version=clause_version,
        ),
    )


def log_rejection(
    connection: sqlite3.Connection,
    visit_no: str,
    rule_code: str,
    reason: str,
    operator: str = "",
    clause_version: str = "",
) -> int:
    """记一条驳回事件。

    Args:
        reason: 驳回理由，**必填**。

    Raises:
        ValueError: 理由为空——没有理由的驳回在评审现场说不清。
    """
    return log_event(
        connection,
        AuditEvent(
            event_type=AUDIT_REJECTED,
            visit_no=visit_no,
            rule_code=rule_code,
            operator=operator,
            detail=reason,
            clause_version=clause_version,
        ),
    )


def log_writeback(
    connection: sqlite3.Connection,
    visit_no: str,
    rule_code: str,
    receipt_no: str,
    operator: str = "",
    detail: str = "",
    clause_version: str = "",
) -> int:
    """记一条写回事件（整改单已外发并拿到回执号）。"""
    payload = {"receipt_no": receipt_no}
    if detail:
        payload["detail"] = detail
    return log_event(
        connection,
        AuditEvent(
            event_type=AUDIT_WRITTEN_BACK,
            visit_no=visit_no,
            rule_code=rule_code,
            operator=operator,
            detail=json.dumps(payload, ensure_ascii=False, sort_keys=True),
            clause_version=clause_version,
        ),
    )


def log_retry(
    connection: sqlite3.Connection,
    visit_no: str,
    rule_code: str,
    attempt: int,
    error: str,
    operator: str = "",
    clause_version: str = "",
) -> int:
    """记一条重试事件（出站写回失败，进了退避重试）。"""
    payload = {"attempt": attempt, "error": error}
    return log_event(
        connection,
        AuditEvent(
            event_type=AUDIT_RETRY,
            visit_no=visit_no,
            rule_code=rule_code,
            operator=operator,
            detail=json.dumps(payload, ensure_ascii=False, sort_keys=True),
            clause_version=clause_version,
        ),
    )


def log_permission_denied(
    connection: sqlite3.Connection,
    visit_no: str,
    rule_code: str,
    operator: str = "",
    detail: str = "",
    clause_version: str = "",
) -> int:
    """记一条越权被拒事件。

    越权推进**没有改变任何业务状态**，但「谁试图越权」本身就是要查的事：
    详情里带当前状态、目标状态、所需角色与操作人实际带的角色。

    Args:
        connection: 数据库连接。
        visit_no: 住院号。
        rule_code: 条款号。
        operator: 操作人（带角色）。
        detail: 明细（JSON 串）。
        clause_version: 判定时所用的条款表版本。

    Returns:
        新写入的行 id。
    """
    return log_event(
        connection,
        AuditEvent(
            event_type=AUDIT_PERMISSION_DENIED,
            visit_no=visit_no,
            rule_code=rule_code,
            operator=operator,
            detail=detail,
            clause_version=clause_version,
        ),
    )


def fetch_audit(
    connection: sqlite3.Connection,
    visit_no: Optional[str] = None,
    rule_code: Optional[str] = None,
    event_type: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """查审计历史。

    Args:
        connection: 数据库连接。
        visit_no: 按住院号过滤。
        rule_code: 按条款号过滤。
        event_type: 按事件类型过滤。
        limit: 最多取多少条（按时间倒序取最近 N 条）。

    Returns:
        审计事件列表（按时间正序，同一时刻按写入顺序）。
    """
    clauses: List[str] = []
    params: List[Any] = []
    if visit_no is not None:
        clauses.append("visit_no = ?")
        params.append(visit_no)
    if rule_code is not None:
        clauses.append("rule_code = ?")
        params.append(rule_code)
    if event_type is not None:
        clauses.append("event_type = ?")
        params.append(event_type)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    order = "ORDER BY id DESC" if limit else "ORDER BY id"
    sql = f"SELECT * FROM audit_log {where} {order}"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    rows = connection.execute(sql, params).fetchall()
    events = [dict(row) for row in rows]
    if limit:
        events.reverse()
    return events


def event_label(event_type: str) -> str:
    """事件类型的中文标签；未登记的类型原样返回。"""
    return AUDIT_EVENT_LABELS.get(event_type, event_type)


#: 判定历史查询的默认条数上限。
HISTORY_DEFAULT_LIMIT = 200

#: 判定历史查询的条数硬顶：一次住院的留痕再多也不会超过这个量级，
#: 超过就说明查错了住院号。
HISTORY_MAX_LIMIT = 1000


def _fetch_judgements(
    connection: sqlite3.Connection,
    visit_no: str,
    limit: int,
) -> List[Dict[str, Any]]:
    """取一次住院的判定留痕（按判定时刻正序，同刻按落库顺序）。"""
    if not visit_no:
        return []
    rows = connection.execute(
        """
        SELECT visit_no, rule_code, node_kind, doc_id, verdict, basis_clause,
               table_version, snapshot_id, decision_hash, operator, decided_at
          FROM judgement_snapshots
         WHERE visit_no = ?
         ORDER BY decided_at, id
         LIMIT ?
        """,
        (visit_no, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def _fetch_breakpoint_states(
    connection: sqlite3.Connection,
    visit_no: str,
    limit: int,
) -> List[Dict[str, Any]]:
    """取一次住院的断点及其当前状态。

    断点表是主表，状态表左连接——刚检出还没登记状态的断点也在（状态按
    ``detected`` 算），不因为状态表还没落行就漏掉一条。
    """
    if not visit_no:
        return []
    rows = connection.execute(
        """
        SELECT b.visit_no, b.rule_code, b.rule_clause, b.node_kind, b.doc_id,
               b.doc_time, b.verdict, b.basis_clause, b.clause_version,
               COALESCE(s.state, 'detected') AS state,
               COALESCE(s.reason, '') AS reason,
               COALESCE(s.receipt_no, '') AS receipt_no,
               COALESCE(s.updated_by, '') AS updated_by,
               COALESCE(s.updated_at, '') AS updated_at
          FROM breakpoints b
          LEFT JOIN breakpoint_state s
            ON s.visit_no = b.visit_no AND s.rule_code = b.rule_code
           AND s.node_kind = b.node_kind AND s.doc_id = b.doc_id
         WHERE b.visit_no = ?
         ORDER BY b.rule_code, b.node_kind, b.doc_id
         LIMIT ?
        """,
        (visit_no, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def _fetch_receipts(
    connection: sqlite3.Connection,
    visit_no: str,
    limit: int,
) -> List[Dict[str, Any]]:
    """取一次住院的整改单回执台账。"""
    if not visit_no:
        return []
    rows = connection.execute(
        """
        SELECT idempotency_key, visit_no, rule_code, receipt_no, created_at
          FROM issue_receipts
         WHERE visit_no = ?
         ORDER BY created_at, idempotency_key
         LIMIT ?
        """,
        (visit_no, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_visit_history(
    connection: sqlite3.Connection,
    visit_no: str = "",
    *,
    rule_code: str = "",
    event_type: str = "",
    limit: int = HISTORY_DEFAULT_LIMIT,
) -> Dict[str, Any]:
    """查一次住院的**完整判定与确认历史**。

    这是「这条住院这次到底怎么判的、谁确认的、依据哪一版条款」的唯一入口，
    页面上的历史抽屉与导出材料都读它。一次查询给齐四样东西：

    * **events** —— ``audit_log`` 里的五类事件（判定 / 确认 / 驳回 / 写回 /
      重试），按时间正序，每条带操作人、时间戳与条款版本；
    * **judgements** —— 判定留痕，**每条结论都留**（合规、违规、拒判、
      补记标记都留），带条款表版本、条款快照 id 与结论哈希；
    * **breakpoints** —— 断点及其当前状态（谁确认的、什么时候、回执号多少）；
    * **receipts** —— 整改单回执台账（开出去的单，幂等键对得上）。

    Args:
        connection: 数据库连接。
        visit_no: 住院号；留空则只给最近的事件时间线（跨住院），
            判定留痕、状态与回执不查——**没有住院号就没有「这一次」**，
            全表扫一遍对谁都没用。
        rule_code: 按条款号过滤（只作用于事件时间线）。
        event_type: 按事件类型过滤（只作用于事件时间线）。
        limit: 最多取多少条。

    Returns:
        ``{"visit_no": …, "clause_versions": […], "counts": {…},
        "events": […], "judgements": […], "breakpoints": […],
        "receipts": [...]}``。
    """
    limit = max(1, min(int(limit), HISTORY_MAX_LIMIT))
    if visit_no:
        events = fetch_audit(
            connection,
            visit_no=visit_no,
            rule_code=rule_code or None,
            event_type=event_type or None,
        )
    else:
        events = fetch_audit(
            connection,
            rule_code=rule_code or None,
            event_type=event_type or None,
            limit=limit,
        )
    for row in events:
        row["event_label"] = event_label(str(row.get("event_type", "")))

    judgements = _fetch_judgements(connection, visit_no, limit)
    breakpoints = _fetch_breakpoint_states(connection, visit_no, limit)
    receipts = _fetch_receipts(connection, visit_no, limit)

    versions: List[str] = []
    for value in [row.get("clause_version", "") for row in events] + [
        row.get("table_version", "") for row in judgements
    ]:
        text = str(value or "").strip()
        if text and text not in versions:
            versions.append(text)

    return {
        "visit_no": visit_no,
        "clause_versions": sorted(versions),
        "counts": {
            "events": len(events),
            "judgements": len(judgements),
            "breakpoints": len(breakpoints),
            "receipts": len(receipts),
        },
        "events": events,
        "judgements": judgements,
        "breakpoints": breakpoints,
        "receipts": receipts,
    }


__all__ = [
    "AUDIT_CONFIRMED",
    "AUDIT_EVENT_LABELS",
    "AUDIT_EVENT_TYPES",
    "AUDIT_JUDGED",
    "AUDIT_PERMISSION_DENIED",
    "AUDIT_REJECTED",
    "AUDIT_RETRY",
    "AUDIT_WRITTEN_BACK",
    "HISTORY_DEFAULT_LIMIT",
    "HISTORY_MAX_LIMIT",
    "AuditEvent",
    "event_label",
    "fetch_audit",
    "fetch_visit_history",
    "log_confirmation",
    "log_event",
    "log_judgement",
    "log_permission_denied",
    "log_rejection",
    "log_retry",
    "log_writeback",
]
