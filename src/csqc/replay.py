"""判定回放：按**当时的条款表版本**与**当时的判定输入**重跑那次判定。

等级评审与院内自查现场最怕一句话：「你凭什么说它违规」。答案不能是「现在
重新算一遍是这样」，必须是**当时那版条款 + 当时那批文书 + 当时那套归位与
院内上下文**，重跑出来还是这个结论。这一层就是那个「重跑」。

回放三件事，都必须可核对：

1. **取当时的输入** —— 判定时留的输入快照（事件 + 归位 + 院内上下文 +
   签名）。没有输入快照时退而用事件流重建，并**明说**这次回放是重建的、
   不完整（上下文与签名当时没留，涉及它们的条款回放为拒判，不假装一致）。
2. **按当时的版本判** —— 条款表按版本索引选版；同一次住院跨版本时，各条款
   仍按**事件发生时间**选版本，与当时那次判定完全一致。
3. **逐条比对** —— 历史留痕与回放结论按 ``(条款号, 制度节点, 文书号)``
   对齐，逐条给「一致 / 不一致 / 仅历史有 / 仅回放有」，并写明差在哪。

回放**不改任何业务状态**：不写断点状态、不开整改单、不推进任何流程。它
只回答「当时那条结论，现在按当时的依据还站得住吗」。

.. code-block:: bash

    python -m csqc.cli replay --visit 123456 --version 2026.12.01 \\
        --db data/csqc.db
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .db import fetch_doc_events, fetch_judgement_input
from .evidence.snapshot import SnapshotStore
from .graph.placement import PlacementResult
from .judge.context import Signer, VisitContext, build_visit_context
from .judge.engine import JudgeEngine
from .models import Verdict, VisitDocEvent
from .rules.loader import RuleTableIndex, load_index
from .rules.schema import RuleTable, load_rule_table

#: 回放比对结论取值。
REPLAY_MATCHED = "一致"
REPLAY_MISMATCHED = "不一致"
REPLAY_ONLY_RECORDED = "仅历史有"
REPLAY_ONLY_REPLAYED = "仅回放有"

#: 输入来源：判定时留的输入快照。
SOURCE_INPUT_SNAPSHOT = "判定输入快照"
#: 输入来源：按事件流重建（当时没留输入快照时的退路）。
SOURCE_EVENT_STREAM = "事件流重建"

#: 结论键：条款号 + 制度节点 + 文书号。
VerdictKey = Tuple[str, str, str]


class ReplayError(RuntimeError):
    """回放跑不起来。

    错误信息是给人看的：要说明**缺什么**、**去哪儿补**，不能只说「失败」。
    """


@dataclass(frozen=True)
class ReplayItem:
    """一条结论的回放比对结果。

    Attributes:
        rule_code: 条款号。
        node_kind: 制度节点。
        doc_id: 作为判定依据的文书号。
        recorded_verdict: 历史留痕里的结论。
        replayed_verdict: 按当时依据重跑出的结论。
        status: :data:`REPLAY_MATCHED` / :data:`REPLAY_MISMATCHED` /
            :data:`REPLAY_ONLY_RECORDED` / :data:`REPLAY_ONLY_REPLAYED`。
        reason: 差在哪（人话，直接上屏）。
    """

    rule_code: str
    node_kind: str
    doc_id: str
    recorded_verdict: str
    replayed_verdict: str
    status: str
    reason: str = ""

    @property
    def key(self) -> VerdictKey:
        """结论键。"""
        return (self.rule_code, self.node_kind, self.doc_id)

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "rule_code": self.rule_code,
            "node_kind": self.node_kind,
            "doc_id": self.doc_id,
            "recorded_verdict": self.recorded_verdict,
            "replayed_verdict": self.replayed_verdict,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass
class ReplayResult:
    """一次回放的完整结果。

    Attributes:
        visit_no: 住院号。
        table_version: 回放所用的条款表版本。
        as_of: 「当时」的时点（历史留痕里最晚的判定时刻）。
        input_source: 输入来源（判定输入快照 / 事件流重建）。
        input_note: 输入来源的补充说明（重建时说明缺了什么）。
        items: 逐条比对结果。
    """

    visit_no: str
    table_version: str
    as_of: str = ""
    input_source: str = ""
    input_note: str = ""
    items: List[ReplayItem] = field(default_factory=list)

    @property
    def matched(self) -> List[ReplayItem]:
        """结论一致的条目。"""
        return [item for item in self.items if item.status == REPLAY_MATCHED]

    @property
    def mismatched(self) -> List[ReplayItem]:
        """结论不一致的条目。"""
        return [item for item in self.items if item.status == REPLAY_MISMATCHED]

    @property
    def only_recorded(self) -> List[ReplayItem]:
        """只有历史留痕有、按当时依据重跑不出来的条目。"""
        return [item for item in self.items if item.status == REPLAY_ONLY_RECORDED]

    @property
    def only_replayed(self) -> List[ReplayItem]:
        """按当时依据重跑有、历史留痕里没有的条目。"""
        return [item for item in self.items if item.status == REPLAY_ONLY_REPLAYED]

    @property
    def consistent(self) -> bool:
        """是否完全一致（逐条都能对上）。"""
        return not self.mismatched and not self.only_recorded and not self.only_replayed

    def summary(self) -> str:
        """一行摘要，给终端与页面用。"""
        return (
            f"住院 {self.visit_no} / 条款表 {self.table_version} 版 / "
            f"按 {self.as_of or '（未记录时刻）'} 的输入回放："
            f"一致 {len(self.matched)} 条 / 不一致 {len(self.mismatched)} 条 / "
            f"仅历史有 {len(self.only_recorded)} 条 / "
            f"仅回放有 {len(self.only_replayed)} 条"
        )

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "visit_no": self.visit_no,
            "table_version": self.table_version,
            "as_of": self.as_of,
            "input_source": self.input_source,
            "input_note": self.input_note,
            "consistent": self.consistent,
            "counts": {
                "matched": len(self.matched),
                "mismatched": len(self.mismatched),
                "only_recorded": len(self.only_recorded),
                "only_replayed": len(self.only_replayed),
            },
            "items": [item.as_dict() for item in self.items],
        }


# ————————————————————————————————————————————————————————————
# 判定输入快照：采集与还原
# ————————————————————————————————————————————————————————————


def _event_to_dict(event: VisitDocEvent) -> Dict[str, Any]:
    """一条事件 → 可 JSON 序列化的字典。"""
    event_time = getattr(event, "event_time", None)
    return {
        "visit_no": event.visit_no,
        "doc_id": event.doc_id,
        "node_kind": event.node_kind,
        "event_time": (
            event_time.strftime("%Y-%m-%d %H:%M:%S")
            if hasattr(event_time, "strftime")
            else str(event_time or "")
        ),
        "staff_code": event.staff_code,
        "template_code": event.template_code,
        "amend_flag": bool(event.amend_flag),
        "source_ref": event.source_ref,
    }


def _event_from_dict(raw: Mapping[str, Any]) -> VisitDocEvent:
    """字典 → 一条事件。"""
    return VisitDocEvent(
        visit_no=str(raw.get("visit_no", "")),
        doc_id=str(raw.get("doc_id", "")),
        node_kind=str(raw.get("node_kind", "")),
        event_time=parse_time(raw.get("event_time", "")),
        staff_code=str(raw.get("staff_code", "")),
        template_code=str(raw.get("template_code", "")),
        amend_flag=bool(raw.get("amend_flag", False)),
        source_ref=str(raw.get("source_ref", "")),
    )


def parse_time(text: Any) -> datetime:
    """把时间文本解析成 :class:`datetime`；解析不了取一个**明确的**占位值。

    解析不了就返回纪元时刻（1970-01-01）而不是当前时间——回放里出现「当前
    时间」会让结论随回放时刻漂移，比解析失败更难查。
    """
    if isinstance(text, datetime):
        return text
    value = str(text or "").strip()
    if not value:
        return datetime(1970, 1, 1)
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
    ):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return datetime(1970, 1, 1)


def capture_input(ctx: VisitContext) -> Dict[str, Any]:
    """采集一次判定的**全部输入**。

    采的不是「事件列表」，而是**判定当时看到的那一套**：归位结果（归到哪个
    制度环节、依据是什么）、院内上下文字段、签名、签名字段来源状态、时间口径
    字段。少了归位结果，回放时重新归位可能归到别的地方；少了上下文，
    急会诊那条就永远判不出来。

    Args:
        ctx: 判定上下文。

    Returns:
        可 JSON 序列化的输入快照。
    """
    return {
        "dept_code": ctx.dept_code,
        "context_values": dict(ctx.context_values),
        "staff_levels": dict(ctx.staff_levels),
        "is_working_day": ctx.is_working_day,
        "in_date": ctx.in_date.isoformat() if ctx.in_date else "",
        "out_date": ctx.out_date.isoformat() if ctx.out_date else "",
        "transfer_flag": bool(ctx.transfer_flag),
        "events": [_event_to_dict(event) for event in ctx.events],
        "placements": {
            doc_id: {
                "node_kind": placement.node_kind,
                "status": placement.status,
                "matched_by": placement.matched_by,
                "basis": placement.basis,
                "candidates": list(placement.candidates),
                "rule_code": placement.rule_code,
                "basis_clause": placement.basis_clause,
                "priority": placement.priority,
                "dropped_candidates": list(placement.dropped_candidates),
                "scope_reason": placement.scope_reason,
            }
            for doc_id, placement in ctx.placements.items()
        },
        "signers": {
            doc_id: [
                {
                    "staff_code": signer.staff_code,
                    "role": signer.role,
                    "doc_id": signer.doc_id,
                    "sign_time": (
                        signer.sign_time.strftime("%Y-%m-%d %H:%M:%S")
                        if signer.sign_time
                        else ""
                    ),
                    "source_ref": signer.source_ref,
                }
                for signer in signers
            ]
            for doc_id, signers in ctx.signers.items()
        },
        "signature_sources": dict(ctx.signature_sources),
        "event_time_fields": dict(ctx.event_time_fields),
        "unavailable_sources": list(ctx.unavailable_sources),
    }


def restore_input(visit_no: str, payload: Mapping[str, Any]) -> VisitContext:
    """按输入快照还原判定上下文。

    Args:
        visit_no: 住院号。
        payload: :func:`capture_input` 采到的输入快照。

    Returns:
        还原出的 :class:`VisitContext`。
    """
    events = [_event_from_dict(raw) for raw in payload.get("events", [])]

    placements: Dict[str, PlacementResult] = {}
    for doc_id, raw in dict(payload.get("placements", {})).items():
        placements[doc_id] = PlacementResult(
            node_kind=str(raw.get("node_kind", "")),
            status=str(raw.get("status", "")),
            matched_by=str(raw.get("matched_by", "")),
            basis=str(raw.get("basis", "")),
            candidates=tuple(raw.get("candidates", ())),
            rule_code=str(raw.get("rule_code", "")),
            basis_clause=str(raw.get("basis_clause", "")),
            priority=int(raw.get("priority", 0) or 0),
            dropped_candidates=tuple(raw.get("dropped_candidates", ())),
            scope_reason=str(raw.get("scope_reason", "")),
        )

    signers: Dict[str, List[Signer]] = {}
    for doc_id, rows in dict(payload.get("signers", {})).items():
        signers[doc_id] = [
            Signer(
                staff_code=str(row.get("staff_code", "")),
                role=str(row.get("role", "")),
                doc_id=str(row.get("doc_id", "") or doc_id),
                sign_time=(
                    parse_time(row["sign_time"]) if row.get("sign_time") else None
                ),
                source_ref=str(row.get("source_ref", "")),
            )
            for row in rows
        ]

    raw_context: Dict[str, Any] = dict(payload.get("context_values", {}))
    staff_levels = dict(payload.get("staff_levels", {}))
    if staff_levels:
        raw_context["staff_levels"] = staff_levels
    if payload.get("in_date"):
        raw_context["in_date"] = payload["in_date"]
    if payload.get("out_date"):
        raw_context["out_date"] = payload["out_date"]
    if payload.get("is_working_day") is not None:
        raw_context["is_working_day"] = payload["is_working_day"]
    if payload.get("transfer_flag"):
        raw_context["transfer_flag"] = payload["transfer_flag"]

    return build_visit_context(
        visit_no,
        events,
        dept_code=str(payload.get("dept_code", "")),
        raw_context=raw_context,
        placements=placements,
        signers=signers,
        signature_sources=dict(payload.get("signature_sources", {})),
        event_time_fields=dict(payload.get("event_time_fields", {})),
        unavailable_sources=tuple(payload.get("unavailable_sources", ())),
    )


# ————————————————————————————————————————————————————————————
# 回放
# ————————————————————————————————————————————————————————————


def _resolve_tables(
    table_version: str,
    *,
    table: Optional[RuleTable],
    index: Optional[RuleTableIndex],
    rules_path: Optional[Path],
) -> Tuple[RuleTable, Optional[RuleTableIndex]]:
    """解析回放要用的条款表与版本索引。

    Args:
        table_version: 要回放的版本号。
        table: 直接给条款表时用它（版本必须对得上）。
        index: 版本索引；给了它，判定按事件发生时间选版本，与当时一致。
        rules_path: 条款表路径；缺省用随包分发的版本索引。

    Returns:
        ``(条款表, 版本索引)``。

    Raises:
        ReplayError: 版本不存在或版本对不上。
    """
    if table is not None:
        if table.version != table_version:
            raise ReplayError(
                f"条款表版本对不上：回放要 {table_version!r} 版，"
                f"给的是 {table.version!r} 版"
            )
        return table, index

    path = Path(rules_path) if rules_path else None
    if index is None:
        index = load_index(path)
    if index is not None:
        for version in index.versions:
            if version.version == table_version:
                return version.table, index
        known = "、".join(item.version for item in index.versions)
        raise ReplayError(
            f"条款表版本索引里没有版本 {table_version!r}（已登记：{known}）"
        )

    # 单表模式：路径直接指向某一版条款表。
    try:
        loaded = load_rule_table(path, table_version)
    except (FileNotFoundError, ValueError) as error:
        raise ReplayError(f"条款表读取失败：{error}") from error
    if loaded.version != table_version:
        raise ReplayError(
            f"条款表版本对不上：回放要 {table_version!r} 版，"
            f"读到的是 {loaded.version!r} 版"
        )
    return loaded, None


def _load_input(
    connection: sqlite3.Connection,
    visit_no: str,
    table_version: str,
    as_of: str,
) -> Tuple[Dict[str, Any], str, str]:
    """取「当时」的判定输入。

    先找判定时留的输入快照；没有就按事件流重建，并**明说**这次回放不完整
    ——上下文与签名当时没留，涉及它们的条款会回放成拒判，不假装一致。

    Args:
        connection: 库连接。
        visit_no: 住院号。
        table_version: 条款表版本。
        as_of: 「当时」的时点。

    Returns:
        ``(输入快照, 来源, 说明)``。
    """
    stored = fetch_judgement_input(connection, visit_no, table_version, as_of)
    if stored is not None and stored["input_json"].strip():
        try:
            payload = json.loads(stored["input_json"])
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, Mapping) and payload:
            return (
                dict(payload),
                SOURCE_INPUT_SNAPSHOT,
                f"按 {stored['decided_at']} 判定时留的输入快照回放",
            )

    # 退路：按事件流重建。
    rows = fetch_doc_events(connection, visit_no)
    events = [
        row for row in rows if not as_of or str(row.get("ingested_at", "")) <= as_of
    ]
    payload = {
        "dept_code": "",
        "context_values": {},
        "staff_levels": {},
        "events": [
            {
                "visit_no": row.get("visit_no", ""),
                "doc_id": row.get("doc_id", ""),
                "node_kind": row.get("node_kind", ""),
                "event_time": row.get("event_time", ""),
                "staff_code": row.get("staff_code", ""),
                "template_code": row.get("template_code", ""),
                "amend_flag": bool(row.get("amend_flag", 0)),
                "source_ref": row.get("source_ref", ""),
            }
            for row in events
        ],
    }
    visit_row = connection.execute(
        "SELECT dept_code FROM visits WHERE visit_no = ?", (visit_no,)
    ).fetchone()
    if visit_row is not None:
        payload["dept_code"] = str(visit_row["dept_code"])

    return (
        payload,
        SOURCE_EVENT_STREAM,
        "当时没留判定输入快照，本次按事件流重建；"
        "归位结果、院内上下文与签名未留存，涉及它们的条款回放为拒判，"
        "不代表当时结论有误",
    )


def _verdict_key(verdict: Verdict) -> VerdictKey:
    """结论 → 比对键。"""
    return (verdict.rule_code, verdict.node_kind, verdict.doc_id)


def _recorded_key(record) -> VerdictKey:
    """历史留痕 → 比对键。"""
    return (record.rule_code, record.node_kind, record.doc_id)


def replay_visit(
    connection: sqlite3.Connection,
    visit_no: str,
    table_version: str,
    *,
    table: Optional[RuleTable] = None,
    index: Optional[RuleTableIndex] = None,
    as_of: str = "",
    rules_path: Optional[Path] = None,
    store: Optional[SnapshotStore] = None,
) -> ReplayResult:
    """回放一次住院在某条款表版本下的判定。

    Args:
        connection: 库连接。
        visit_no: 住院号。
        table_version: 条款表版本号。
        table: 直接指定条款表；缺省按版本索引取。
        index: 条款表版本索引；给了它，判定按事件发生时间选版本（与当时一致）。
        as_of: 「当时」的时点；缺省取历史留痕里最晚的判定时刻。
        rules_path: 条款表路径；缺省用随包分发的版本索引。
        store: 快照存储；缺省按连接自建。

    Returns:
        :class:`ReplayResult`。

    Raises:
        ReplayError: 没有留痕可回放、版本不存在、或输入还原不了。
    """
    store = store or SnapshotStore(connection)

    recorded = store.judgements(visit_no=visit_no, table_version=table_version)
    if not recorded:
        known = store.versions(visit_no)
        hint = "、".join(known) if known else "（该住院没有任何判定留痕）"
        raise ReplayError(
            f"住院 {visit_no} 在条款表 {table_version} 版下没有判定留痕，"
            f"无法回放（该住院留过结论的版本：{hint}）"
        )

    resolved_table, resolved_index = _resolve_tables(
        table_version, table=table, index=index, rules_path=rules_path
    )

    moment = as_of or max((item.decided_at for item in recorded), default="")
    payload, input_source, input_note = _load_input(
        connection, visit_no, table_version, moment
    )
    if not payload.get("events"):
        raise ReplayError(
            f"住院 {visit_no} 在 {moment or '（未记录时刻）'} 之前没有任何文书事件，"
            "无法回放"
        )

    ctx = restore_input(visit_no, payload)
    engine = JudgeEngine(resolved_table, index=resolved_index)
    judgement = engine.judge_visit(ctx)

    replayed: Dict[VerdictKey, Verdict] = {}
    for verdict in judgement.verdicts:
        if resolved_index is not None and verdict.table_version != table_version:
            # 这一条当时判在别的版本上（跨版本住院），不归这一版的账。
            continue
        replayed[_verdict_key(verdict)] = verdict

    result = ReplayResult(
        visit_no=visit_no,
        table_version=table_version,
        as_of=moment,
        input_source=input_source,
        input_note=input_note,
    )

    recorded_map = {_recorded_key(item): item for item in recorded}
    for key in sorted(set(recorded_map) | set(replayed)):
        old = recorded_map.get(key)
        new = replayed.get(key)
        if old is not None and new is not None:
            if old.verdict == new.verdict:
                result.items.append(
                    ReplayItem(
                        rule_code=key[0],
                        node_kind=key[1],
                        doc_id=key[2],
                        recorded_verdict=old.verdict,
                        replayed_verdict=new.verdict,
                        status=REPLAY_MATCHED,
                        reason=f"按 {table_version} 版重跑，结论仍为「{new.verdict}」",
                    )
                )
            else:
                result.items.append(
                    ReplayItem(
                        rule_code=key[0],
                        node_kind=key[1],
                        doc_id=key[2],
                        recorded_verdict=old.verdict,
                        replayed_verdict=new.verdict,
                        status=REPLAY_MISMATCHED,
                        reason=(
                            f"当时判「{old.verdict}」，按 {table_version} 版重跑为"
                            f"「{new.verdict}」；请核对当时的文书与条款原文是否被改动"
                        ),
                    )
                )
        elif old is not None:
            result.items.append(
                ReplayItem(
                    rule_code=key[0],
                    node_kind=key[1],
                    doc_id=key[2],
                    recorded_verdict=old.verdict,
                    replayed_verdict="",
                    status=REPLAY_ONLY_RECORDED,
                    reason=(
                        f"当时判「{old.verdict}」，按 {table_version} 版重跑未产出该结论"
                        f"（{input_note}）"
                    ),
                )
            )
        else:
            result.items.append(
                ReplayItem(
                    rule_code=key[0],
                    node_kind=key[1],
                    doc_id=key[2],
                    recorded_verdict="",
                    replayed_verdict=new.verdict if new is not None else "",
                    status=REPLAY_ONLY_REPLAYED,
                    reason=f"按 {table_version} 版重跑为「{new.verdict}」，历史留痕里没有",
                )
            )

    return result


def replay_from_db(
    db_path: Path,
    visit_no: str,
    table_version: str,
    **kwargs,
) -> ReplayResult:
    """从本地库回放一次判定（自己开连接）。

    Args:
        db_path: 库文件路径。
        visit_no: 住院号。
        table_version: 条款表版本号。
        **kwargs: 透传给 :func:`replay_visit`。

    Returns:
        :class:`ReplayResult`。
    """
    from .db import init_db

    connection = init_db(Path(db_path))
    try:
        return replay_visit(connection, visit_no, table_version, **kwargs)
    finally:
        connection.close()


__all__ = [
    "REPLAY_MATCHED",
    "REPLAY_MISMATCHED",
    "REPLAY_ONLY_RECORDED",
    "REPLAY_ONLY_REPLAYED",
    "SOURCE_EVENT_STREAM",
    "SOURCE_INPUT_SNAPSHOT",
    "ReplayError",
    "ReplayItem",
    "ReplayResult",
    "capture_input",
    "replay_from_db",
    "replay_visit",
    "restore_input",
]
