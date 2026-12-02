"""等级评审材料包导出。

质控科每周要把《核心制度执行链核查表》连同**依据**一起交上去——等级评审
现场被追问「你凭什么说它违规」时，材料里得能当场回答：

* **断点清单**（逐条：住院号、条款号、证据文书、时间）；
* **条款表版本快照**（当时那版条款的原文，逐字复制，历史版本不覆盖）；
* **每条断点的判定回放**（按当时那版条款重跑，结论还对不对）；
* **审计摘要**（谁确认的、谁推进的、开了几张单）。

这四样打成一个 zip，就是**等级评审材料包**。材料包本身**不含患者信息**：
住院号按院内脱敏规则掩码，姓名与身份证一概不进包。

命名按院内材料习惯：**周次 + 出具科室**：

.. code-block:: text

    等级评审材料包_2026-W48_质控科.zip
      ├── 00_材料清单_2026-W48_质控科.md
      ├── 01_核心制度执行链核查表_2026-W48_质控科.xlsx
      ├── 02_断点清单_2026-W48_质控科.csv
      ├── 03_条款表版本快照_2026.12.01_2026-W48_质控科.yaml
      ├── 04_判定回放_2026-W48_质控科.json
      └── 05_审计摘要_2026-W48_质控科.csv

**两种回放口径**，材料清单里写明用的是哪一种，不把两种混成一种：

* **按当时留痕回放**（常驻库口径）—— 取判定时留下的输入快照与结论留痕，
  按当时那版条款表重跑一遍，逐条比对「一致 / 不一致 / 仅历史有 / 仅回放有」；
* **同版重算核对**（离线批次口径）—— 批次清单路径**不留判定留痕**，此时按
  同版条款表、同一批清单重跑一遍，比对结论是否逐条一致。这条口径证明的是
  「结论可复现」，不是「当时那版条款下结论一致」，两者不混着说。

回放**不推进任何业务状态**：不写断点状态、不开整改单、不改任何留痕。
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from ..audit import event_label, fetch_audit
from ..db import session
from ..evidence.indexer import parse_line_no
from ..evidence.snapshot import SnapshotStore
from ..replay import (
    REPLAY_MATCHED,
    REPLAY_MISMATCHED,
    REPLAY_ONLY_RECORDED,
    REPLAY_ONLY_REPLAYED,
    ReplayError,
    ReplayResult,
    replay_visit,
)
from ..rules.loader import RuleTableIndex, load_index
from ..rules.schema import RuleTable, load_raw_table
from ..rules.table import load_table
from .masking import MASK_RULE_TEXT, mask_visit_no
from .weekly import (
    BatchJudgementBundle,
    WeeklyCheckTable,
    WeeklyStats,
    build_batch_judgement,
    build_from_batch,
    build_from_db,
    write_weekly_check_table,
)

#: 默认出具科室（材料包文件名里的那一段）。
DEFAULT_ISSUER = "质控科"

#: 材料包的文件角色：``(角色, 序号前缀, 文件名主干, 扩展名)``。
#:
#: 序号固定，看材料的人按序号翻就行；主干是产物名，不是内部模块名。
PACK_ROLES: Tuple[Tuple[str, str, str, str], ...] = (
    ("manifest", "00", "材料清单", ".md"),
    ("check_table", "01", "核心制度执行链核查表", ".xlsx"),
    ("breakpoints", "02", "断点清单", ".csv"),
    ("clause_snapshot", "03", "条款表版本快照", ".yaml"),
    ("replay", "04", "判定回放", ".json"),
    ("audit", "05", "审计摘要", ".csv"),
)

#: 审计摘要的固定列序。
AUDIT_SUMMARY_COLUMNS: Tuple[str, ...] = (
    "序号",
    "住院号（已脱敏）",
    "条款号",
    "事件类型",
    "事件说明",
    "操作人",
    "条款表版本",
    "发生时间",
)

#: 回放口径：按当时留痕回放（常驻库路径）。
REPLAY_MODE_RECORDED = "按当时留痕回放"

#: 回放口径：同版重算核对（离线批次路径，无判定留痕）。
REPLAY_MODE_RECHECK = "同版重算核对"

#: 回放状态：重跑后没复现出这条结论（材料包特有）。
REPLAY_STATUS_NOT_REPRODUCED = "未复现"
#: 回放状态：没有留痕可回放（材料包特有）。
REPLAY_STATUS_UNAVAILABLE = "无留痕可回放"

#: 文件名里认得出的周次形态（``2026-W48`` / ``2026W48``）。
_WEEK_IN_NAME = re.compile(r"(20\d{2})-?W(\d{1,2})")


# --------------------------------------------------------------------------- 数据结构


@dataclass
class ReviewPack:
    """一次材料包导出的结果。

    Attributes:
        pack_path: 材料包（zip）路径。
        members: 包内文件名（按写入顺序）。
        week_label: 周次标签，如 ``2026-W48``。
        issuer: 出具科室。
        stats: 本批统计口径（与核查表同一份）。
        breakpoints: 断点条数。
        replay_mode: 回放口径（见 :data:`REPLAY_MODE_RECORDED` /
            :data:`REPLAY_MODE_RECHECK`）。
        replay_counts: 回放状态 → 条数。
        clause_versions: 本包涉及的条款表版本。
        audit_events: 审计事件条数。
    """

    pack_path: Path
    members: List[str] = field(default_factory=list)
    week_label: str = ""
    issuer: str = DEFAULT_ISSUER
    stats: WeeklyStats = field(default_factory=WeeklyStats)
    breakpoints: int = 0
    replay_mode: str = ""
    replay_counts: Dict[str, int] = field(default_factory=dict)
    clause_versions: List[str] = field(default_factory=list)
    audit_events: int = 0


# --------------------------------------------------------------------------- 命名


def week_label_for(moment: datetime) -> str:
    """某个时点所在的周次标签（ISO 周）。

    Args:
        moment: 时点。

    Returns:
        ``2026-W48`` 这样的标签。
    """
    iso = moment.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def resolve_week_label(
    batch_paths: Sequence[Path] = (),
    exported_at: Optional[datetime] = None,
    explicit: str = "",
) -> str:
    """定材料包的周次标签。

    顺序：**显式指定 > 批次文件名里认得出的周次 > 导出时点所在的 ISO 周**。
    批次文件名带周次时按它走——质控科投进来的清单本来就叫
    ``B2026-W48-01``，材料上写周次应当跟批次对得上。

    Args:
        batch_paths: 本批批次清单路径。
        exported_at: 导出时点。
        explicit: 显式指定的周次标签。

    Returns:
        周次标签。
    """
    if explicit.strip():
        return explicit.strip()
    for path in batch_paths:
        matched = _WEEK_IN_NAME.search(Path(path).stem)
        if matched:
            return f"{matched.group(1)}-W{int(matched.group(2)):02d}"
    return week_label_for(exported_at or datetime.now())


def db_week_label(db_path: Path) -> str:
    """从常驻服务库里最近一批运行的批次号里认出周次。

    批次号在院内一般写成 ``B2026-W48-01``；材料包的文件名应当跟批次对得上，
    所以这里优先按批次号定周次，而不是按导出当天。

    Args:
        db_path: 常驻服务库路径。

    Returns:
        周次标签；认不出时返回空串。
    """
    try:
        with session(Path(db_path)) as connection:
            row = connection.execute(
                "SELECT batch_no FROM runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
    except Exception:  # noqa: BLE001 —— 库读不出来不该挡住导出
        return ""
    if row is None:
        return ""
    matched = _WEEK_IN_NAME.search(str(row["batch_no"] or ""))
    if not matched:
        return ""
    return f"{matched.group(1)}-W{int(matched.group(2)):02d}"


def member_name(
    role: str,
    week_label: str,
    issuer: str,
    *,
    version: str = "",
) -> str:
    """包内文件名。

    Args:
        role: 文件角色，取值见 :data:`PACK_ROLES`。
        week_label: 周次标签。
        issuer: 出具科室。
        version: 条款表版本号；只有条款表快照需要带。

    Returns:
        文件名。

    Raises:
        KeyError: 角色没登记。
    """
    for name, prefix, stem, extension in PACK_ROLES:
        if name == role:
            tail = f"{version}_{week_label}_{issuer}" if version else f"{week_label}_{issuer}"
            return f"{prefix}_{stem}_{tail}{extension}"
    known = "、".join(item[0] for item in PACK_ROLES)
    raise KeyError(f"材料包文件角色未登记：{role!r}（已登记：{known}）")


# --------------------------------------------------------------------------- 小工具


def _fmt_time(value: Any) -> str:
    """时间 → ``YYYY-MM-DD HH:MM:SS``；取不到就写空串。"""
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def _count_text(value: Optional[int]) -> str:
    """条数取值的显示形态；取不到写「未单列」，不填 0 冒充「一条都没有」。"""
    return "未单列" if value is None else str(value)


def _rule_relation(table: Optional[RuleTable], rule_code: str) -> str:
    """条款声明的关系名；该条款只声明一条边时给出，否则空串。"""
    if table is None:
        return ""
    rule = table.rule(rule_code)
    if rule is None or len(rule.edges) != 1:
        return ""
    return rule.edges[0].relation


# --------------------------------------------------------------------------- 条款表版本快照


def clause_snapshot_bytes(
    version: str,
    *,
    table: Optional[RuleTable] = None,
    index: Optional[RuleTableIndex] = None,
    rules_path: Optional[Path] = None,
) -> bytes:
    """取某一版条款表的**原文快照**。

    有版本索引时直接复制那一版的源文件（**逐字节相同**）——快照就是当时
    判用的那份文件，不重新序列化，避免重新 dump 时丢字段、改顺序。
    单表模式没有索引时，从原始 YAML 重新序列化。

    Args:
        version: 版本号。
        table: 条款表（单表模式下用于兜底）。
        index: 版本索引。
        rules_path: 条款表路径。

    Returns:
        YAML 文本的字节串。

    Raises:
        FileNotFoundError: 版本文件不在索引里且原始 YAML 也读不到。
    """
    if index is not None:
        for item in index.versions:
            if item.version == version:
                return item.path.read_bytes()

    raw = load_raw_table(rules_path, version)
    if not raw:
        if table is not None and table.version == version:
            raw = {
                "version": table.version,
                "basis": dict(table.basis),
                "rules": [
                    {
                        "rule_code": rule.rule_code,
                        "title": rule.title,
                        "clause": rule.clause,
                        "clause_quote": rule.clause_quote,
                        "operator": rule.operator,
                    }
                    for rule in table.rules
                ],
            }
        else:
            raise FileNotFoundError(f"条款表版本 {version!r} 找不到原文快照")
    return yaml.safe_dump(raw, allow_unicode=True, sort_keys=False).encode("utf-8")


# --------------------------------------------------------------------------- 判定回放


def _evidence_from_verdict(
    verdict,
    table: RuleTable,
) -> List[Dict[str, Any]]:
    """一条结论的证据 → 材料包里的证据条目。"""
    relation = _rule_relation(table, verdict.rule_code)
    items: List[Dict[str, Any]] = []
    for evidence in getattr(verdict, "evidence", ()) or ():
        items.append(
            {
                "文书号": evidence.doc_id,
                "文书时间": _fmt_time(evidence.doc_time),
                "制度环节": verdict.node_kind,
                "关系": relation,
                "书写人工号": evidence.staff_code,
                "医师级别": evidence.staff_level,
                "来源指针": evidence.source_ref,
                "原文行号": parse_line_no(evidence.source_ref),
                "说明": evidence.note,
            }
        )
    return items


def _fallback_evidence(
    row,
    table: Optional[RuleTable],
    event: Optional[Any] = None,
) -> Dict[str, Any]:
    """结论本身指得出文书、但算子没给证据三元组时的兜底证据条目。

    有些结论（如时序倒挂）指得出**唯一一份**证据文书，但算子不带证据
    三元组。这时至少把这条断点的证据文书带上——材料里要能点回原文行，
    不能只有一句结论。

    Args:
        row: 核查表的一行（断点）。
        table: 条款表（补关系名用）。
        event: 该文书的事件（对象或行字典）；取它的来源指针与书写人。

    Returns:
        证据条目。
    """
    source_ref = _event_field(event, "source_ref")
    return {
        "文书号": row.doc_id,
        "文书时间": row.doc_time,
        "制度环节": row.node_kind,
        "关系": _rule_relation(table, row.rule_code),
        "书写人工号": _event_field(event, "staff_code"),
        "医师级别": "",
        "来源指针": source_ref,
        "原文行号": parse_line_no(source_ref),
        "说明": "本条断点的证据文书",
    }


def _event_field(event: Optional[Any], name: str) -> str:
    """取事件上的一个字段（对象或行字典都认）。"""
    if event is None:
        return ""
    if isinstance(event, Mapping):
        return str(event.get(name, "") or "")
    return str(getattr(event, name, "") or "")


def _evidence_from_json(raw: str) -> List[Dict[str, Any]]:
    """判定留痕里的证据 JSON → 材料包里的证据条目。"""
    try:
        loaded = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    items: List[Dict[str, Any]] = []
    for item in loaded if isinstance(loaded, list) else []:
        if not isinstance(item, Mapping):
            continue
        items.append(
            {
                "文书号": str(item.get("doc_id", "")),
                "文书时间": str(item.get("event_time", "")),
                "制度环节": str(item.get("node_kind", "")),
                "关系": str(item.get("relation", "")),
                "书写人工号": "",
                "医师级别": "",
                "来源指针": str(item.get("source_ref", "")),
                "原文行号": item.get("line_no"),
                "说明": "补记" if item.get("amend_flag") else "",
            }
        )
    return items


def _empty_entry(
    row,
    *,
    replay_mode: str,
    status: str,
    reason: str,
    replayed: str = "",
    evidence: Optional[List[Dict[str, Any]]] = None,
    trace: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """材料包里的一个回放条目（断点视角）。"""
    return {
        "住院号（已脱敏）": row.visit_no,
        "抽查科室": row.dept,
        "条款号": row.rule_code,
        "条款定位": row.rule_clause,
        "制度环节": row.node_kind,
        "判定结论": row.verdict,
        "证据文书ID": row.doc_id,
        "证据文书时间": row.doc_time,
        "条款表版本": row.clause_version,
        "依据条款原文": row.basis_clause,
        "回放结论": replayed,
        "回放状态": status,
        "回放说明": reason,
        "回放方式": replay_mode,
        "证据": evidence or [],
        "判定留痕": trace or {},
    }


def _batch_replay_entries(
    check_table: WeeklyCheckTable,
    bundle: BatchJudgementBundle,
    recheck: BatchJudgementBundle,
    table: RuleTable,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """离线批次口径的回放条目（同版重算核对）。

    第一次判定的结论与证据来自 ``bundle``（就是核查表那一次判定），
    第二次判定的结论来自 ``recheck``（同版条款表、同一批清单重跑）。
    逐条比对：结论相同即「一致」。

    Args:
        check_table: 核查表（提供逐条断点的视角）。
        bundle: 第一次判定的结果。
        recheck: 第二次判定的结果。
        table: 条款表。

    Returns:
        ``(条目列表, 回放状态 → 条数)``。
    """
    first_verdicts: Dict[Tuple[str, str, str, str], Any] = {}
    for visit in bundle.judgement.visits:
        for verdict in visit.verdicts:
            key = (
                mask_visit_no(visit.visit_no),
                verdict.rule_code,
                verdict.node_kind,
                verdict.doc_id,
            )
            first_verdicts[key] = verdict

    second_verdicts: Dict[Tuple[str, str, str, str], Any] = {}
    for visit in recheck.judgement.visits:
        for verdict in visit.verdicts:
            key = (
                mask_visit_no(visit.visit_no),
                verdict.rule_code,
                verdict.node_kind,
                verdict.doc_id,
            )
            second_verdicts[key] = verdict

    events: Dict[Tuple[str, str], Any] = {}
    for event in getattr(bundle, "events", ()) or ():
        events[(event.visit_no, event.doc_id)] = event

    entries: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}
    for row in check_table.rows:
        key = (row.visit_no, row.rule_code, row.node_kind, row.doc_id)
        original = first_verdicts.get(key)
        again = second_verdicts.get(key)
        evidence = (
            _evidence_from_verdict(original, table) if original is not None else []
        )
        if not evidence:
            event = events.get((_raw_visit_of(bundle, row.visit_no), row.doc_id))
            evidence = [_fallback_evidence(row, table, event)]
        if again is None:
            status = REPLAY_STATUS_NOT_REPRODUCED
            replayed = ""
            reason = (
                f"按 {row.clause_version} 版条款表与同一批清单重跑，未复现出这条结论；"
                "请核对该批文书是否在核查后被改动"
            )
        elif again.verdict == row.verdict:
            status = REPLAY_MATCHED
            replayed = again.verdict
            reason = f"按 {row.clause_version} 版条款表重跑，结论仍为「{again.verdict}」"
        else:
            status = REPLAY_MISMATCHED
            replayed = again.verdict
            reason = (
                f"当时判「{row.verdict}」，按 {row.clause_version} 版条款表重跑为"
                f"「{again.verdict}」；请核对当时的文书与条款原文是否被改动"
            )
        counts[status] = counts.get(status, 0) + 1
        entries.append(
            _empty_entry(
                row,
                replay_mode=REPLAY_MODE_RECHECK,
                status=status,
                reason=reason,
                replayed=replayed,
                evidence=evidence,
                trace={"留痕状态": "无判定留痕（离线批次导出，不留痕）"},
            )
        )
    return entries, counts


def _raw_visit_of(bundle: BatchJudgementBundle, masked_visit_no: str) -> str:
    """掩码住院号 → 原始住院号。

    掩码可能撞车（两个住院号前 4 位相同、长度相同），此时按证据文书号在
    事件里反查；反查不到就返回空串——宁可没有原文行号，也不指错行。
    """
    for visit in bundle.judgement.visits:
        if mask_visit_no(visit.visit_no) == masked_visit_no:
            return visit.visit_no
    return ""


def _db_replay_entries(
    check_table: WeeklyCheckTable,
    db_path: Path,
    *,
    index: Optional[RuleTableIndex],
    table: Optional[RuleTable] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """常驻库口径的回放条目（按当时留痕回放）。

    Args:
        check_table: 核查表（提供逐条断点的视角）。
        db_path: 常驻服务库路径。
        index: 条款表版本索引。
        table: 条款表（补兜底证据条目的关系名用）。

    Returns:
        ``(条目列表, 回放状态 → 条数)``。
    """
    entries: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}

    with session(Path(db_path)) as connection:
        replay_cache: Dict[Tuple[str, str], Any] = {}
        evidence_cache: Dict[str, List[Dict[str, Any]]] = {}
        for row in check_table.rows:
            # 核查表里的住院号已掩码；回放要按原始住院号查库，这里按掩码值
            # 反查原始号（同一批次内掩码值可能撞车，撞车时逐条按证据文书
            # 再核一次，核不上就标「无留痕可回放」，不猜）。
            visit_no = _resolve_raw_visit_no(connection, row)
            version = row.clause_version
            key = (visit_no, version)
            if key not in replay_cache:
                replay_cache[key] = _replay_one(connection, visit_no, version, index)
            replayed = replay_cache[key]

            trace: Dict[str, Any] = {}
            evidence: List[Dict[str, Any]] = []
            if visit_no:
                trace, evidence = _judgement_trace(
                    connection, visit_no, row.rule_code, row.node_kind, row.doc_id, version
                )
                if not evidence:
                    if visit_no not in evidence_cache:
                        evidence_cache[visit_no] = SnapshotStore(
                            connection
                        ).evidence_rows(visit_no)
                    evidence = _pick_evidence(evidence_cache[visit_no], row)
                if not evidence:
                    event = _db_event_row(connection, visit_no, row.doc_id)
                    evidence = [_fallback_evidence(row, table, event)]

            if isinstance(replayed, ReplayError):
                status = REPLAY_STATUS_UNAVAILABLE
                reason = str(replayed)
                replayed_verdict = ""
            else:
                item = _find_replay_item(replayed, row)
                if item is None:
                    status = REPLAY_STATUS_NOT_REPRODUCED
                    reason = (
                        f"按 {version} 版条款表回放，未产出这条结论"
                        f"（{replayed.input_note}）"
                    )
                    replayed_verdict = ""
                else:
                    status = item.status
                    reason = item.reason
                    replayed_verdict = item.replayed_verdict

            counts[status] = counts.get(status, 0) + 1
            entries.append(
                _empty_entry(
                    row,
                    replay_mode=REPLAY_MODE_RECORDED,
                    status=status,
                    reason=reason,
                    replayed=replayed_verdict,
                    evidence=evidence,
                    trace=trace,
                )
            )
    return entries, counts


def _pick_evidence(
    rows: Sequence[Mapping[str, Any]],
    row,
) -> List[Dict[str, Any]]:
    """从落库的证据行里挑出这条断点用得上的那几条。

    先按**制度环节**取（同环节的证据就是这条断点的证据）；取不到再按
    **证据文书号**取；都取不到就一条都不给——宁可空着，也不把别的环节的
    证据塞进来误导人。
    """
    same_kind = [item for item in rows if str(item.get("node_kind", "")) == row.node_kind]
    if not same_kind:
        same_kind = [item for item in rows if str(item.get("doc_id", "")) == row.doc_id]
    return [_evidence_row(item) for item in same_kind]


def _evidence_row(item: Mapping[str, Any]) -> Dict[str, Any]:
    """落库的证据行 → 材料包里的证据条目。"""
    line_no = item.get("line_no")
    return {
        "文书号": str(item.get("doc_id", "")),
        "文书时间": str(item.get("event_time", "")),
        "制度环节": str(item.get("node_kind", "")),
        "关系": str(item.get("relation", "")),
        "书写人工号": "",
        "医师级别": "",
        "来源指针": str(item.get("source_ref", "")),
        "原文行号": int(line_no) if line_no is not None else None,
        "说明": str(item.get("mask_detail", "") or ""),
    }


def _db_event_row(
    connection: sqlite3.Connection,
    visit_no: str,
    doc_id: str,
) -> Optional[Mapping[str, Any]]:
    """取一条文书事件的来源指针（回指原文行用）。"""
    row = connection.execute(
        "SELECT doc_id, event_time, staff_code, source_ref FROM doc_events "
        "WHERE visit_no = ? AND doc_id = ? LIMIT 1",
        (visit_no, doc_id),
    ).fetchone()
    return dict(row) if row is not None else None


def _resolve_raw_visit_no(connection: sqlite3.Connection, row) -> str:
    """按掩码住院号反查原始住院号。

    命中不到、或命中多条（掩码撞车）时按证据文书号再核一次；仍核不上就
    返回空串——回放按空串处理成「无留痕可回放」，**不猜**。
    """
    candidates = connection.execute(
        "SELECT visit_no FROM visits WHERE visit_no LIKE ?",
        (row.visit_no.replace("*", "%"),),
    ).fetchall()
    if len(candidates) == 1:
        return str(candidates[0]["visit_no"])
    for candidate in candidates:
        matched = connection.execute(
            """
            SELECT 1 FROM breakpoints
             WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
            """,
            (
                str(candidate["visit_no"]),
                row.rule_code,
                row.node_kind,
                row.doc_id,
            ),
        ).fetchone()
        if matched is not None:
            return str(candidate["visit_no"])
    return ""


def _replay_one(
    connection: sqlite3.Connection,
    visit_no: str,
    version: str,
    index: Optional[RuleTableIndex],
) -> Any:
    """回放一次住院；跑不起来时返回 :class:`ReplayError`（不当成空结果）。"""
    try:
        return replay_visit(connection, visit_no, version, index=index)
    except ReplayError as error:
        return error


def _find_replay_item(result: ReplayResult, row) -> Optional[Any]:
    """在回放结果里找这条断点对应的条目。"""
    for item in result.items:
        if (
            item.rule_code == row.rule_code
            and item.node_kind == row.node_kind
            and item.doc_id == row.doc_id
        ):
            return item
    return None


def _judgement_trace(
    connection: sqlite3.Connection,
    visit_no: str,
    rule_code: str,
    node_kind: str,
    doc_id: str,
    version: str,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """取这条结论的判定留痕与证据。"""
    row = connection.execute(
        """
        SELECT snapshot_id, decision_hash, operator, decided_at, evidence_json
          FROM judgement_snapshots
         WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
           AND table_version = ?
         ORDER BY decided_at DESC, id DESC
         LIMIT 1
        """,
        (visit_no, rule_code, node_kind, doc_id, version),
    ).fetchone()
    if row is None:
        return {}, []
    trace = {
        "快照号": str(row["snapshot_id"] or ""),
        "结论哈希": str(row["decision_hash"] or ""),
        "操作人": str(row["operator"] or ""),
        "判定时刻": str(row["decided_at"] or ""),
    }
    return trace, _evidence_from_json(str(row["evidence_json"] or "[]"))


# --------------------------------------------------------------------------- 审计摘要


def _audit_rows(connection: sqlite3.Connection) -> List[List[str]]:
    """审计事件 → 审计摘要的行（住院号已脱敏）。"""
    rows: List[List[str]] = [list(AUDIT_SUMMARY_COLUMNS)]
    for index, event in enumerate(fetch_audit(connection), start=1):
        rows.append(
            [
                str(index),
                mask_visit_no(str(event.get("visit_no", ""))),
                str(event.get("rule_code", "")),
                event_label(str(event.get("event_type", ""))),
                str(event.get("detail", "")),
                str(event.get("operator", "")),
                str(event.get("clause_version", "")),
                str(event.get("created_at", "")),
            ]
        )
    return rows


def _csv_bytes(rows: Sequence[Sequence[str]]) -> bytes:
    """行 → CSV 字节（UTF-8，与配套断点清单同一编码）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


# --------------------------------------------------------------------------- 材料清单


def _manifest_text(
    *,
    week_label: str,
    issuer: str,
    exported_at: datetime,
    check_table: WeeklyCheckTable,
    members: Sequence[Tuple[str, str]],
    replay_mode: str,
    replay_counts: Mapping[str, int],
    replay_note: str,
    audit_events: int,
    audit_note: str,
    clause_versions: Sequence[str],
) -> str:
    """材料清单正文（Markdown）。"""
    stats = check_table.stats
    meta = check_table.meta
    lines: List[str] = []
    lines.append(f"# 等级评审材料包 · {week_label} · {issuer}")
    lines.append("")
    lines.append("| 项 | 内容 |")
    lines.append("|---|---|")
    lines.append(f"| 出具科室 | {issuer} |")
    lines.append(f"| 周次 | {week_label} |")
    lines.append(f"| 导出时间 | {exported_at.strftime('%Y-%m-%d %H:%M:%S')} |")
    lines.append(f"| 条款表版本 | {'、'.join(clause_versions) or '（无）'} |")
    lines.append(f"| 依据标题 | {meta.get('依据标题', '')} |")
    lines.append(f"| 依据文号 | {meta.get('依据文号', '')} |")
    lines.append(f"| 依据文件 | {meta.get('依据文件', '')} |")
    lines.append(f"| 数据来源 | {meta.get('数据来源', '')} |")
    lines.append(f"| 脱敏规则 | {MASK_RULE_TEXT.split('：', 1)[-1]} |")
    lines.append("")

    lines.append("## 包内文件")
    lines.append("")
    lines.append("| 文件 | 内容 |")
    lines.append("|---|---|")
    for name, description in members:
        lines.append(f"| {name} | {description} |")
    lines.append("")

    lines.append("## 统计口径")
    lines.append("")
    lines.append("| 项 | 条数 |")
    lines.append("|---|---|")
    lines.append(f"| 抽查住院数 | {stats.visits} |")
    lines.append(f"| 断点条数（待人工核对） | {stats.breakpoints} |")
    lines.append(f"| 合规条数 | {stats.compliant} |")
    lines.append(f"| 待人工判定（拒判）条数 | {stats.rejected} |")
    lines.append(f"| 判不了条数 | {_count_text(stats.undecidable)} |")
    lines.append(f"| 补记标记条数 | {_count_text(stats.amended)} |")
    for status in (
        REPLAY_MATCHED,
        REPLAY_MISMATCHED,
        REPLAY_ONLY_RECORDED,
        REPLAY_ONLY_REPLAYED,
        REPLAY_STATUS_NOT_REPRODUCED,
        REPLAY_STATUS_UNAVAILABLE,
    ):
        if status in replay_counts:
            lines.append(f"| 回放{status} | {replay_counts[status]} |")
    lines.append(f"| 审计事件条数 | {audit_events} |")
    lines.append("")
    lines.append(
        "「系统没判出来」（待人工判定 / 判不了 / 补记标记）与「系统判为不违规」"
        "在本表里分列两行，不混算。"
    )
    lines.append("")

    lines.append("## 回放口径")
    lines.append("")
    lines.append(f"- 回放方式：{replay_mode}")
    lines.append(f"- {replay_note}")
    lines.append(
        "- 回放只做核对，不推进任何业务状态：不改断点状态、不开整改单、"
        "不改任何留痕。"
    )
    lines.append("")

    lines.append("## 审计口径")
    lines.append("")
    lines.append(f"- {audit_note}")
    lines.append("")

    lines.append("## 使用说明")
    lines.append("")
    lines.append(
        "1. 本包可直接作为等级评审与院内自查的支撑材料提交；"
        "断点是否成立以质控员逐条确认为准。"
    )
    lines.append(
        "2. 断点的原文行号与来源指针在「判定回放」与「断点清单」里，"
        "可回院内系统按文书号调阅明细。"
    )
    lines.append(
        "3. 条款表版本快照逐字复制当时那一版；条款改版后本包结论不被新版本污染。"
    )
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- 主流程


def build_review_pack(
    *,
    batch_paths: Sequence[Path] = (),
    db_path: Optional[Path] = None,
    out_dir: Path = Path("out"),
    table: Optional[RuleTable] = None,
    index: Optional[RuleTableIndex] = None,
    rules_path: Optional[Path] = None,
    week_label: str = "",
    issuer: str = DEFAULT_ISSUER,
    exported_at: Optional[datetime] = None,
) -> ReviewPack:
    """导出等级评审材料包。

    Args:
        batch_paths: 批次清单路径；与 ``db_path`` 二选一。
        db_path: 常驻服务库路径；与 ``batch_paths`` 二选一。
        out_dir: 输出目录。
        table: 条款表；缺省读随包分发的那份。
        index: 条款表版本索引；缺省按 ``rules_path`` 读。
        rules_path: 条款表路径。
        week_label: 周次标签；缺省按批次文件名或导出时点推。
        issuer: 出具科室。
        exported_at: 导出时间；缺省取当前时间。

    Returns:
        :class:`ReviewPack`。

    Raises:
        ValueError: 两个输入都没给，或两个都给了。
        FileNotFoundError: 条款表版本快照取不到。
    """
    if bool(batch_paths) == bool(db_path):
        raise ValueError(
            "材料包导出需要且只需要一个输入（二选一）：批次清单（batch_paths）"
            "或常驻服务库（db_path）"
        )

    rule_table = table or load_table(rules_path)
    if index is None:
        index = load_index(rules_path)

    moment = exported_at or datetime.now()
    if db_path is not None and not week_label.strip():
        week_label = db_week_label(Path(db_path))
    label = resolve_week_label(batch_paths, moment, week_label)
    office = issuer.strip() or DEFAULT_ISSUER

    bundle: Optional[BatchJudgementBundle] = None
    if db_path is not None:
        check_table = build_from_db(
            Path(db_path), table=rule_table, exported_at=moment
        )
    else:
        bundle = build_batch_judgement(
            [Path(path) for path in batch_paths], table=rule_table, index=index
        )
        check_table = build_from_batch(
            [Path(path) for path in batch_paths],
            table=rule_table,
            exported_at=moment,
            index=index,
            bundle=bundle,
        )

    # —— 核查表与配套断点清单 ——
    with tempfile.TemporaryDirectory(prefix="csqc-pack-") as tmp:
        staging = Path(tmp)
        weekly = write_weekly_check_table(check_table, staging)
        check_table_bytes = weekly.table_path.read_bytes()
        breakpoints_bytes = weekly.breakpoints_path.read_bytes()

        # —— 判定回放 ——
        if db_path is not None:
            entries, replay_counts = _db_replay_entries(
                check_table, Path(db_path), index=index, table=rule_table
            )
            replay_mode = REPLAY_MODE_RECORDED
            replay_note = (
                "按当时留痕回放：取判定时留下的输入快照与结论留痕，"
                "按当时那版条款表重跑，逐条比对「一致 / 不一致 / 仅历史有 / 仅回放有」。"
            )
        else:
            recheck = build_batch_judgement(
                [Path(path) for path in batch_paths], table=rule_table, index=index
            )
            entries, replay_counts = _batch_replay_entries(
                check_table, bundle, recheck, rule_table
            )
            replay_mode = REPLAY_MODE_RECHECK
            replay_note = (
                "本批为离线批次导出，判定过程不留痕，因此按同版条款表、"
                "同一批清单重跑一遍做一致性核对；它证明结论可复现，"
                "不等同于「按当时留痕回放」。"
            )

        # —— 审计摘要 ——
        if db_path is not None:
            with session(Path(db_path)) as connection:
                audit_rows = _audit_rows(connection)
            audit_note = (
                f"取自常驻服务库的审计日志，共 {len(audit_rows) - 1} 条；"
                "住院号同样按院内脱敏规则掩码。"
            )
        else:
            audit_rows = [list(AUDIT_SUMMARY_COLUMNS)]
            audit_note = (
                "本批为离线批次导出，审计留痕只在常驻服务库中记录，"
                "因此本表只有表头；常驻库口径导出的材料包带完整审计摘要。"
            )
        audit_events = len(audit_rows) - 1

    # —— 条款表版本快照 ——
    versions = _used_versions(check_table, rule_table)
    snapshots: List[Tuple[str, bytes]] = []
    for version in versions:
        data = clause_snapshot_bytes(
            version, table=rule_table, index=index, rules_path=rules_path
        )
        snapshots.append(
            (member_name("clause_snapshot", label, office, version=version), data)
        )

    # —— 判定回放 JSON ——
    replay_payload = {
        "产物名称": "判定回放记录",
        "导出时间": moment.strftime("%Y-%m-%d %H:%M:%S"),
        "周次": label,
        "出具科室": office,
        "回放方式": replay_mode,
        "回放口径": replay_note,
        "条款表版本": "、".join(versions),
        "统计": {
            "断点条数": len(entries),
            **{status: replay_counts.get(status, 0) for status in replay_counts},
        },
        "条目": entries,
    }
    replay_bytes = json.dumps(
        replay_payload, ensure_ascii=False, indent=2, sort_keys=False
    ).encode("utf-8")

    audit_bytes = _csv_bytes(audit_rows)

    # —— 打包 ——
    descriptions = {
        "manifest": "本清单：材料包里有什么、统计口径与回放口径。",
        "check_table": "《核心制度执行链核查表》：断点逐条带条款号与依据原文，"
        "含待人工判定与补记标记清单、统计口径表。",
        "breakpoints": "断点清单（CSV）：与核查表配套，逐条带证据文书与时间。",
        "clause_snapshot": "条款表版本快照：逐字复制当时那一版条款原文。",
        "replay": "判定回放：每条断点按当时那版条款重跑的回放结论与证据。",
        "audit": "审计摘要：判定 / 确认 / 驳回 / 写回 / 重试五类事件。",
    }
    member_descriptions: List[Tuple[str, str]] = []
    files: List[Tuple[str, bytes]] = []
    manifest_name = member_name("manifest", label, office)
    member_descriptions.append((manifest_name, descriptions["manifest"]))
    files.append(
        (
            member_name("check_table", label, office),
            check_table_bytes,
        )
    )
    member_descriptions.append(
        (member_name("check_table", label, office), descriptions["check_table"])
    )
    files.append((member_name("breakpoints", label, office), breakpoints_bytes))
    member_descriptions.append(
        (member_name("breakpoints", label, office), descriptions["breakpoints"])
    )
    for name, data in snapshots:
        files.append((name, data))
        member_descriptions.append((name, descriptions["clause_snapshot"]))
    files.append((member_name("replay", label, office), replay_bytes))
    member_descriptions.append(
        (member_name("replay", label, office), descriptions["replay"])
    )
    files.append((member_name("audit", label, office), audit_bytes))
    member_descriptions.append(
        (member_name("audit", label, office), descriptions["audit"])
    )

    manifest_text = _manifest_text(
        week_label=label,
        issuer=office,
        exported_at=moment,
        check_table=check_table,
        members=member_descriptions,
        replay_mode=replay_mode,
        replay_counts=replay_counts,
        replay_note=replay_note,
        audit_events=audit_events,
        audit_note=audit_note,
        clause_versions=versions,
    )
    files.insert(0, (manifest_name, manifest_text.encode("utf-8")))

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pack_path = out_dir / f"等级评审材料包_{label}_{office}.zip"
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files:
            archive.writestr(name, data)

    return ReviewPack(
        pack_path=pack_path,
        members=[name for name, _ in files],
        week_label=label,
        issuer=office,
        stats=check_table.stats,
        breakpoints=len(entries),
        replay_mode=replay_mode,
        replay_counts=replay_counts,
        clause_versions=versions,
        audit_events=audit_events,
    )


def _used_versions(check_table: WeeklyCheckTable, rule_table: RuleTable) -> List[str]:
    """本包用到的条款表版本（断点上标的版本 + 核查表声明的版本）。"""
    versions: List[str] = []
    for row in check_table.rows:
        version = row.clause_version or rule_table.version
        if version and version not in versions:
            versions.append(version)
    declared = check_table.meta.get("条款表版本", "")
    if declared and declared not in versions:
        versions.append(declared)
    if not versions:
        versions.append(rule_table.version)
    return versions


def export_review_pack(**kwargs) -> ReviewPack:
    """导出等级评审材料包（:func:`build_review_pack` 的别名入口）。"""
    return build_review_pack(**kwargs)


__all__ = [
    "AUDIT_SUMMARY_COLUMNS",
    "DEFAULT_ISSUER",
    "PACK_ROLES",
    "REPLAY_MODE_RECHECK",
    "REPLAY_MODE_RECORDED",
    "REPLAY_MATCHED",
    "REPLAY_MISMATCHED",
    "REPLAY_STATUS_NOT_REPRODUCED",
    "REPLAY_STATUS_UNAVAILABLE",
    "ReviewPack",
    "build_review_pack",
    "clause_snapshot_bytes",
    "export_review_pack",
    "member_name",
    "resolve_week_label",
    "week_label_for",
]
