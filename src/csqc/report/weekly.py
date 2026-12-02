"""《核心制度执行链核查表》聚合导出。

《核心制度执行链核查表》是本产品**每周进等级评审与内部自查材料**的那份产物。
质控专员把一周的批次投进常驻服务，服务逐条判定；到周末，质控科要一份能直接
交材料的表——这份表必须同时说清三件事：

1. **哪些断点要整改**：每条带住院号（已脱敏）、条款号、条款定位、证据文书 ID
   与时间口径，点了能回原文行；
2. **用的是哪一版条款**：条款表版本号、依据标题与文号写在表里。评审现场被问
   「你凭什么说它违规」时，答案是表上的一行，不是口头解释；
3. **系统没判的地方在哪**：**「系统没判出来」与「系统判为不违规」必须分得开**。
   拒判（因缺少字段无法判定）、判不了（官方未给量化界）、补记标记、本次不判
   说明，各自单列成数并附清单——把拒判混进合规，就是在材料上谎报覆盖率。

**脱敏**：导出材料一律按院内脱敏规则掩码住院号（见 :mod:`csqc.report.masking`），
患者姓名、身份证等标识不进材料；明细经院内权限体系调阅。

两种输入：

* **常驻服务库**（``--db``）——生产路径。服务跑了一周，断点、整改状态、运行
  摘要都在库里，核查表反映的是**系统当前真实状态**（哪些已开单、哪些已整改
  关闭），材料上直接能看出「报了没闭环」。
* **批次清单**（``--batch``）——离线路径。质控专员手上有导出表，一条命令读表
  判定并直接出核查表，不必先起服务。

两种路径的产物一致：``out/weekly-check-table.xlsx``（核查表，四张表）与
``out/breakpoints.csv``（配套断点清单，列序同断点清单，住院号已脱敏）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from ..db import session
from ..graph.placement import PlacementEngine, place_events
from ..ingest.file_drop import read_batch
from ..issues.state import STATE_LABELS
from ..judge.engine import JudgeEngine, build_contexts
from ..models import BREAKPOINT_COLUMNS, VisitDocEvent
from ..rules.placement_map import default_placement_map
from ..rules.schema import RuleTable
from ..rules.loader import RuleTableIndex
from ..rules.table import load_table
from .breakpoints_csv import write_breakpoint_rows_csv
from .masking import MASK_RULE_TEXT, mask_visit_no

#: 《核心制度执行链核查表》文件名。
WEEKLY_TABLE_FILENAME = "weekly-check-table.xlsx"

#: 核查表配套的断点清单文件名（列序同断点清单，住院号已脱敏）。
BREAKPOINTS_FILENAME = "breakpoints.csv"

#: 核查表主表列头。
CHECK_TABLE_HEADERS: Tuple[str, ...] = (
    "住院号（已脱敏）",
    "抽查科室",
    "条款号",
    "条款定位",
    "制度节点",
    "判定结论",
    "证据文书ID",
    "证据时间",
    "时间口径",
    "依据条款原文",
    "条款表版本",
    "整改状态",
)

#: 待人工判定清单列头。
PENDING_HEADERS: Tuple[str, ...] = (
    "住院号（已脱敏）",
    "条款号",
    "条款定位",
    "缺少字段",
    "说明",
)

#: 补记与判不了清单列头。
MARKING_HEADERS: Tuple[str, ...] = (
    "住院号（已脱敏）",
    "类别",
    "条款号",
    "条款定位",
    "证据文书ID",
    "说明",
)

#: 统计口径表列头。
STATS_HEADERS: Tuple[str, ...] = ("项目", "取值", "口径说明")

#: 断点状态的中文标签（整改状态列）。
STATE_LABELS_LOCAL = STATE_LABELS


# --------------------------------------------------------------------------- 调色板
#
# xlsx 的配色**从设计令牌读**，不在代码里散写色值：读得到令牌就按令牌着色
# （与页面同一套主色与语义色），读不到就退成无填充的朴素表头，报告照样能出。


def _flatten_tokens(node: object, prefix: str = "") -> Dict[str, str]:
    """把 DTCG 结构的令牌 JSON 摊平成 ``{"color.primary": "<令牌值>"}``。"""
    flat: Dict[str, str] = {}
    if not isinstance(node, dict):
        return flat
    for key, value in node.items():
        if not isinstance(value, dict):
            continue
        if "$value" in value:
            flat[f"{prefix}{key}"] = str(value["$value"])
        else:
            flat.update(_flatten_tokens(value, f"{prefix}{key}."))
    return flat


def load_palette() -> Dict[str, str]:
    """读设计令牌里的颜色；读不到返回空字典（调用方按无色处理）。"""
    tokens_path = (
        Path(__file__).resolve().parents[3] / "design-system" / "default" / "tokens.json"
    )
    try:
        data = json.loads(tokens_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        key: value
        for key, value in _flatten_tokens(data).items()
        if value.startswith("#")
    }


#: 报告用色（与页面同一套令牌）。
PALETTE: Dict[str, str] = load_palette()


def _argb(token_value: str) -> str:
    """把令牌里的 ``#RRGGBB`` 转成 xlsx 认的 aRGB 形态（``FFRRGGBB``）。

    Args:
        token_value: 令牌色值。

    Returns:
        aRGB 字符串；输入不是合法色值时返回空串（调用方按不上色处理）。
    """
    text = str(token_value or "").strip().lstrip("#")
    if len(text) == 6:
        return f"FF{text.upper()}"
    if len(text) == 8:
        return text.upper()
    return ""


# --------------------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class WeeklyRow:
    """核查表主表的一行（一条断点）。

    Attributes:
        visit_no: 住院号，**已按院内脱敏规则掩码**。
        dept: 抽查科室；批次清单里登记的科室名，常驻库口径下可能为空。
        rule_code: 条款号，如 ``R1``。
        rule_clause: 条款定位，如「八、术前讨论制度 · 第 3 条」。
        node_kind: 制度节点类型。
        verdict: 判定结论（倒挂 / 缺环 / 超期 / 缺签 / 频次不足）。
        doc_id: 证据文书号。
        doc_time: 证据文书时间。
        expected_time_field: 该结论比对用的时间口径字段名。
        basis_clause: 依据条款原文摘录。
        clause_version: 判定所用的条款表版本。
        state: 断点整改状态（机器值，如 ``detected``）。
        state_label: 断点整改状态的中文标签。
    """

    visit_no: str
    dept: str
    rule_code: str
    rule_clause: str
    node_kind: str
    verdict: str
    doc_id: str
    doc_time: str
    expected_time_field: str
    basis_clause: str
    clause_version: str
    state: str = ""
    state_label: str = ""

    def as_row(self) -> List[str]:
        """转成核查表主表的一行（列序见 :data:`CHECK_TABLE_HEADERS`）。"""
        return [
            self.visit_no,
            self.dept,
            self.rule_code,
            self.rule_clause,
            self.node_kind,
            self.verdict,
            self.doc_id,
            self.doc_time,
            self.expected_time_field,
            self.basis_clause,
            self.clause_version,
            self.state_label,
        ]

    def as_breakpoint_row(self) -> List[str]:
        """转成断点清单的一行（列序见 :data:`BREAKPOINT_COLUMNS`）。"""
        row = [
            self.visit_no,
            self.rule_code,
            self.rule_clause,
            self.node_kind,
            self.doc_id,
            self.doc_time,
            self.expected_time_field,
            self.verdict,
            self.basis_clause,
        ]
        if len(row) != len(BREAKPOINT_COLUMNS):
            raise ValueError(
                "断点清单列数与 BREAKPOINT_COLUMNS 不一致："
                f"{len(row)} != {len(BREAKPOINT_COLUMNS)}"
            )
        return row


@dataclass(frozen=True)
class PendingRow:
    """待人工判定（拒判）的一行。"""

    visit_no: str
    rule_code: str
    rule_clause: str
    missing_fields: str
    reason: str

    def as_row(self) -> List[str]:
        """转成待人工判定清单的一行。"""
        return [
            self.visit_no,
            self.rule_code,
            self.rule_clause,
            self.missing_fields,
            self.reason,
        ]


@dataclass(frozen=True)
class MarkingRow:
    """补记标记 / 判不了的一行。"""

    visit_no: str
    kind: str
    rule_code: str
    rule_clause: str
    doc_id: str
    reason: str

    def as_row(self) -> List[str]:
        """转成补记与判不了清单的一行。"""
        return [
            self.visit_no,
            self.kind,
            self.rule_code,
            self.rule_clause,
            self.doc_id,
            self.reason,
        ]


@dataclass
class WeeklyStats:
    """本批的统计口径。

    ``undecidable`` 与 ``not_judged`` 是 ``Optional``：常驻服务库的运行摘要
    不单列这两项，批次判定口径下才有。取不到时留 ``None``，表里写「未单列」，
    **不填 0 冒充「一条都没有」**。
    """

    visits: int = 0
    breakpoints: int = 0
    compliant: int = 0
    rejected: int = 0
    undecidable: Optional[int] = None
    amended: Optional[int] = None
    not_judged: Optional[int] = None
    reject_reasons: Dict[str, int] = field(default_factory=dict)
    by_rule: Dict[str, int] = field(default_factory=dict)
    by_dept: Dict[str, int] = field(default_factory=dict)
    by_state: Dict[str, int] = field(default_factory=dict)


@dataclass
class WeeklyCheckTable:
    """一份《核心制度执行链核查表》的全部内容。"""

    rows: List[WeeklyRow] = field(default_factory=list)
    pending: List[PendingRow] = field(default_factory=list)
    markings: List[MarkingRow] = field(default_factory=list)
    stats: WeeklyStats = field(default_factory=WeeklyStats)
    meta: Dict[str, str] = field(default_factory=dict)


@dataclass
class WeeklyExport:
    """一次导出的结果。"""

    table_path: Path
    breakpoints_path: Path
    stats: WeeklyStats
    rows: int
    pending: int
    markings: int


# --------------------------------------------------------------------------- 构建


def _stats_from_judgement(judgement, table: RuleTable, dept_map: Dict[str, str]) -> WeeklyStats:
    """从批次判定结果统计口径。"""
    stats = WeeklyStats(visits=len(judgement.visits))
    stats.breakpoints = len(judgement.breakpoints)
    stats.compliant = judgement.compliant
    stats.rejected = len(judgement.rejects)
    stats.undecidable = len(judgement.undecidable)
    stats.amended = len(judgement.amended)
    stats.not_judged = len(judgement.notes)

    for verdict in judgement.rejects:
        key = "、".join(verdict.missing_fields) or "未说明"
        stats.reject_reasons[key] = stats.reject_reasons.get(key, 0) + 1
    for item in judgement.breakpoints:
        stats.by_rule[item.rule_code] = stats.by_rule.get(item.rule_code, 0) + 1
        dept = dept_map.get(item.visit_no, "")
        stats.by_dept[dept or "（未登记科室）"] = (
            stats.by_dept.get(dept or "（未登记科室）", 0) + 1
        )
        label = STATE_LABELS_LOCAL.get("detected", "待确认")
        stats.by_state[label] = stats.by_state.get(label, 0) + 1
    return stats


@dataclass
class BatchJudgementBundle:
    """批次清单的判定结果与随附信息。

    Attributes:
        judgement: 整批判定结果（含批次级共因归并出的整改项）。
        dept_map: 住院号 → 抽查科室。
        files: 本次读入的批次文件名。
        events: 本次读入的文书 / 医嘱事件。留着它，导出材料时能把断点
            的证据文书点回**原文行**（来源指针在事件上），不必再读一遍
            批次清单。
    """

    judgement: object
    dept_map: Dict[str, str] = field(default_factory=dict)
    files: List[str] = field(default_factory=list)
    events: List[VisitDocEvent] = field(default_factory=list)


def build_batch_judgement(
    batch_paths: Sequence[Path],
    *,
    table: Optional[RuleTable] = None,
    index: Optional[RuleTableIndex] = None,
) -> BatchJudgementBundle:
    """读批次清单并按判定内核判定（离线路径）。

    走的是**判定内核的完整口径**（与常驻服务同一套算子），因此结果覆盖
    全部条款，而不只是偏序那一条；断点还会按共因归并成批次级整改项。

    Args:
        batch_paths: 批次清单路径（xlsx / csv）。
        table: 条款表；缺省读随包分发的那份。
        index: 条款表版本索引；给了它就按事件发生时间选版本判。

    Returns:
        :class:`BatchJudgementBundle`。
    """
    rule_table = table or load_table()

    events = []
    dept_map: Dict[str, str] = {}
    files: List[str] = []
    for path in batch_paths:
        result = read_batch(Path(path), rule_table)
        events.extend(result.events)
        dept_map.update(result.visit_depts)
        files.append(Path(path).name)

    placements = place_events(
        events,
        rule_table,
        engine=PlacementEngine(table=rule_table),
        visit_depts=dept_map,
    )
    placements_by_visit: Dict[str, Dict[str, object]] = {}
    for event in events:
        placements_by_visit.setdefault(event.visit_no, {})[event.doc_id] = (
            placements.get(event.doc_id)
        )

    contexts = build_contexts(
        events,
        dept_codes=dept_map,
        placements=placements_by_visit,
    )
    judgement = JudgeEngine(rule_table, index=index).judge_batch(contexts)

    return BatchJudgementBundle(
        judgement=judgement,
        dept_map=dept_map,
        files=files,
        events=events,
    )


def build_from_batch(
    batch_paths: Sequence[Path],
    *,
    table: Optional[RuleTable] = None,
    exported_at: Optional[datetime] = None,
    index: Optional[RuleTableIndex] = None,
    bundle: Optional[BatchJudgementBundle] = None,
) -> WeeklyCheckTable:
    """按批次清单构建核查表（离线路径）。

    走的是**判定内核的完整口径**（与常驻服务同一套算子），因此核查表覆盖
    全部条款，而不只是偏序那一条。

    Args:
        batch_paths: 批次清单路径（xlsx / csv）。
        table: 条款表；缺省读随包分发的那份。
        exported_at: 导出时间；缺省取当前时间。
        index: 条款表版本索引；给了它就按事件发生时间选版本判。
        bundle: 已经判好的批次结果。给了它就不再读一遍批次清单——材料包
            导出时既要核查表又要同一批判定的证据与回放，读两遍会得到
            两份可能不一致的结果。

    Returns:
        :class:`WeeklyCheckTable`。
    """
    rule_table = table or load_table()

    bundle = bundle or build_batch_judgement(
        batch_paths, table=rule_table, index=index
    )
    judgement = bundle.judgement
    dept_map = bundle.dept_map
    files = bundle.files

    rows: List[WeeklyRow] = []
    for visit in judgement.visits:
        dept = dept_map.get(visit.visit_no, "")
        for item in visit.breakpoints:
            rows.append(
                WeeklyRow(
                    visit_no=mask_visit_no(visit.visit_no),
                    dept=dept,
                    rule_code=item.rule_code,
                    rule_clause=item.rule_clause,
                    node_kind=item.node_kind,
                    verdict=item.verdict,
                    doc_id=item.doc_id,
                    doc_time=item.doc_time.strftime("%Y-%m-%d %H:%M:%S"),
                    expected_time_field=item.expected_time_field,
                    basis_clause=item.basis_clause,
                    clause_version=item.clause_version or rule_table.version,
                    state="detected",
                    state_label=STATE_LABELS_LOCAL.get("detected", "待确认"),
                )
            )

    pending = [
        PendingRow(
            visit_no=mask_visit_no(visit.visit_no),
            rule_code=verdict.rule_code,
            rule_clause=verdict.rule_clause,
            missing_fields="、".join(verdict.missing_fields),
            reason=verdict.reason,
        )
        for visit in judgement.visits
        for verdict in visit.rejects
    ]

    markings: List[MarkingRow] = []
    for visit in judgement.visits:
        for verdict in visit.amended:
            markings.append(
                MarkingRow(
                    visit_no=mask_visit_no(visit.visit_no),
                    kind="补记标记",
                    rule_code=verdict.rule_code,
                    rule_clause=verdict.rule_clause,
                    doc_id=verdict.doc_id,
                    reason=verdict.reason,
                )
            )
        # 「当场做了、事后又修订了一版」的补记也进这张清单——补记事件一条
        # 都不漏；但当场那次记录已采信，这一行只留档，不送人工判定队列。
        for marker in visit.amend_markers:
            if marker.needs_human:
                continue
            markings.append(
                MarkingRow(
                    visit_no=mask_visit_no(visit.visit_no),
                    kind="补记修订（留档）",
                    rule_code="",
                    rule_clause=f"制度环节 {marker.node_kind}（第 {marker.record_seq} 版）",
                    doc_id=marker.doc_id,
                    reason=marker.reason,
                )
            )
        for verdict in visit.undecidable:
            markings.append(
                MarkingRow(
                    visit_no=mask_visit_no(visit.visit_no),
                    kind="判不了",
                    rule_code=verdict.rule_code,
                    rule_clause=verdict.rule_clause,
                    doc_id=verdict.doc_id,
                    reason=verdict.reason,
                )
            )

    stats = _stats_from_judgement(judgement, rule_table, dept_map)

    version_counts: Dict[str, int] = {}
    for visit in judgement.visits:
        for item in visit.breakpoints:
            key = item.clause_version or rule_table.version
            version_counts[key] = version_counts.get(key, 0) + 1

    now = exported_at or datetime.now()
    return WeeklyCheckTable(
        rows=rows,
        pending=pending,
        markings=markings,
        stats=stats,
        meta={
            "产物名称": "核心制度执行链核查表",
            "导出时间": now.strftime("%Y-%m-%d %H:%M:%S"),
            "数据来源": "批次清单文件：" + "、".join(files) if files else "批次清单文件：（无）",
            "条款表版本": rule_table.version,
            "条款表版本分布": (
                "；".join(
                    f"{key} {count} 条" for key, count in sorted(version_counts.items())
                )
                or "（无断点）"
            ),
            "归位映射表版本": default_placement_map().version,
            "依据标题": rule_table.basis.get("title", ""),
            "依据文号": rule_table.basis.get("doc_number", ""),
            "依据文件": rule_table.basis.get("source_file", ""),
            "脱敏规则": MASK_RULE_TEXT,
        },
    )


def _version_by_event_time(
    index: Optional[RuleTableIndex], doc_time: str
) -> str:
    """按事件发生时间回查条款表版本。

    与离线路径同一口径：条款表按版本维护时，一条断点用的是**事件发生当时**
    那一版，不是导出当时那一版。

    Args:
        index: 条款表版本索引；``None`` 表示单表模式（没有版本可查）。
        doc_time: 事件时间文本。

    Returns:
        版本号；查不到时返回空串（由调用方回退到当前版本）。
    """
    if index is None:
        return ""
    moment = _parse_event_time(doc_time)
    if moment is None:
        return ""
    version = index.version_for(moment)
    return version.version if version is not None else ""


def _parse_event_time(value: str) -> Optional[datetime]:
    """把事件时间文本解析成时间点。

    Args:
        value: 时间文本（``YYYY-MM-DD HH:MM:SS`` 或 ``YYYY-MM-DD``）。

    Returns:
        解析成功返回时间点；解析不了返回 ``None``。
    """
    text = value.strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def build_from_db(
    db_path: Path,
    *,
    table: Optional[RuleTable] = None,
    exported_at: Optional[datetime] = None,
    index: Optional[RuleTableIndex] = None,
) -> WeeklyCheckTable:
    """按常驻服务库构建核查表（生产路径）。

    断点、整改状态与最近一次运行摘要都从库里读，因此核查表反映的是**系统
    当前真实状态**：哪些已开单、哪些已整改关闭，材料上直接看得出来。

    Args:
        db_path: 本地库路径（``csqc.db``）。
        table: 条款表；缺省读随包分发的那份。
        exported_at: 导出时间；缺省取当前时间。
        index: 条款表版本索引。库里记着每条断点**当时**用的版本号；万一
            有早期记录没写版本号，就按事件发生时间回查索引补上——与离线
            路径「按事件发生时间选版本」同一口径。

    Returns:
        :class:`WeeklyCheckTable`。
    """
    rule_table = table or load_table()

    with session(Path(db_path)) as connection:
        bp_rows = connection.execute(
            """
            SELECT b.*, COALESCE(s.state, 'detected') AS state
              FROM breakpoints b
              LEFT JOIN breakpoint_state s
                ON s.visit_no = b.visit_no AND s.rule_code = b.rule_code
               AND s.node_kind = b.node_kind AND s.doc_id = b.doc_id
             ORDER BY b.visit_no, b.rule_code, b.doc_id
            """
        ).fetchall()
        visit_rows = connection.execute(
            "SELECT visit_no, dept_code FROM visits"
        ).fetchall()
        run_row = connection.execute(
            "SELECT stats FROM runs ORDER BY id DESC LIMIT 1"
        ).fetchone()

    dept_map = {
        str(row["visit_no"]): str(row["dept_code"] or "") for row in visit_rows
    }

    rows: List[WeeklyRow] = []
    stats = WeeklyStats(visits=len(visit_rows))
    for record in bp_rows:
        state = str(record["state"] or "detected")
        rows.append(
            WeeklyRow(
                visit_no=mask_visit_no(str(record["visit_no"])),
                dept=dept_map.get(str(record["visit_no"]), ""),
                rule_code=str(record["rule_code"]),
                rule_clause=str(record["rule_clause"]),
                node_kind=str(record["node_kind"]),
                verdict=str(record["verdict"]),
                doc_id=str(record["doc_id"]),
                doc_time=str(record["doc_time"]),
                expected_time_field=str(record["expected_time_field"]),
                basis_clause=str(record["basis_clause"]),
                clause_version=(
                    str(record["clause_version"] or "")
                    or _version_by_event_time(index, str(record["doc_time"] or ""))
                    or rule_table.version
                ),
                state=state,
                state_label=STATE_LABELS_LOCAL.get(state, state),
            )
        )
        stats.by_rule[str(record["rule_code"])] = (
            stats.by_rule.get(str(record["rule_code"]), 0) + 1
        )
        dept = dept_map.get(str(record["visit_no"]), "") or "（未登记科室）"
        stats.by_dept[dept] = stats.by_dept.get(dept, 0) + 1
        label = STATE_LABELS_LOCAL.get(state, state)
        stats.by_state[label] = stats.by_state.get(label, 0) + 1

    stats.breakpoints = len(rows)

    run_stats = {}
    if run_row is not None:
        try:
            run_stats = json.loads(str(run_row["stats"] or "{}"))
        except ValueError:
            run_stats = {}
    stats.rejected = int(run_stats.get("rejects", 0))
    stats.compliant = int(run_stats.get("compliant", 0))
    stats.amended = int(run_stats.get("amended", 0)) if "amended" in run_stats else None
    stats.undecidable = None
    stats.not_judged = None

    now = exported_at or datetime.now()
    meta = {
        "产物名称": "核心制度执行链核查表",
        "导出时间": now.strftime("%Y-%m-%d %H:%M:%S"),
        "数据来源": f"常驻服务库：{Path(db_path).name}",
        "条款表版本": rule_table.version,
        "归位映射表版本": default_placement_map().version,
        "依据标题": rule_table.basis.get("title", ""),
        "依据文号": rule_table.basis.get("doc_number", ""),
        "依据文件": rule_table.basis.get("source_file", ""),
        "脱敏规则": MASK_RULE_TEXT,
    }
    if index is not None:
        # 版本索引在册时，把各版本生效区间也写进表里：材料上看得见
        # 「这一批断点分别是用哪几版条款判的」。
        meta["条款表版本区间"] = index.window_text()

    return WeeklyCheckTable(
        rows=rows,
        pending=[],
        markings=[],
        stats=stats,
        meta=meta,
    )


# --------------------------------------------------------------------------- 统计口径表


def _format_count(value: Optional[int]) -> str:
    """条数取值的显示形态；取不到写「未单列」，不冒充 0。"""
    if value is None:
        return "未单列"
    return str(value)


def _format_distribution(mapping: Dict[str, int]) -> str:
    """分布统计的显示形态：``R1：2 条；R2：1 条``。"""
    if not mapping:
        return "（无）"
    return "；".join(f"{key}：{value} 条" for key, value in sorted(mapping.items()))


def stats_rows(check_table: WeeklyCheckTable) -> List[Tuple[str, str, str]]:
    """构造「统计口径」表的三元组行。"""
    stats = check_table.stats
    meta = check_table.meta
    rows: List[Tuple[str, str, str]] = [
        ("产物名称", meta.get("产物名称", ""), "本表用途：等级评审与内部自查材料"),
        ("导出时间", meta.get("导出时间", ""), "本表生成时间"),
        ("数据来源", meta.get("数据来源", ""), "断点从哪来：批次清单文件或常驻服务库"),
        ("条款表版本", meta.get("条款表版本", ""), "判定所用条款表版本；旧版本结论可按当时版本回放"),
        (
            "条款表版本分布",
            meta.get("条款表版本分布", ""),
            "断点按判定时所用版本分的条数；一次住院跨版本时不同条款可落不同版本",
        ),
        (
            "归位映射表版本",
            meta.get("归位映射表版本", ""),
            "文书归位所用的映射表版本；归位变了，同一份病历的结论可能跟着变",
        ),
        ("依据标题", meta.get("依据标题", ""), "判定依据的官方文件标题"),
        ("依据文号", meta.get("依据文号", ""), "判定依据的官方文号"),
        ("依据文件", meta.get("依据文件", ""), "条款原文在本机的存档路径"),
        ("抽查住院数", _format_count(stats.visits), "本批涉及的一次住院数"),
        (
            "断点条数（待人工核对）",
            _format_count(stats.breakpoints),
            "系统判为违反条款，需质控员逐条确认后才能开整改单",
        ),
        (
            "合规条数",
            _format_count(stats.compliant),
            "系统判为不违规",
        ),
        (
            "待人工判定（拒判）条数",
            _format_count(stats.rejected),
            "系统没判出来：因缺少字段无法判定；不等于合规，"
            "未核清前不得按合规计入覆盖率",
        ),
        (
            "待人工判定队列条数（拒判 + 补记标记）",
            _format_count(stats.rejected + stats.amended),
            "系统没判出来的全部条目：拒判（因缺少字段无法判定）"
            "与补记标记（官方未规定补记是否违规，只标记不判违规）；"
            "两类分开列示，合计只作队列工作量参考",
        ),
        (
            "判不了条数",
            _format_count(stats.undecidable),
            "官方未给量化界的条款（R16 首诊负责量化界 / R17「及时」记入病历 / "
            "R18 补记是否违规），产品只标记不判违规",
        ),
        (
            "补记标记条数",
            _format_count(stats.amended),
            "该制度环节首次记录即补记：只标记，不判违规",
        ),
        (
            "本次不判说明条数",
            _format_count(stats.not_judged),
            "不在适用范围 / 触发条件不成立 / 命中豁免 / 依赖边缺一侧记录",
        ),
        (
            "待人工判定原因分布",
            _format_distribution(stats.reject_reasons),
            "按缺少的关键字段归并；每个字段名对应一次「因缺少 X 无法判定」",
        ),
        ("断点按条款分布", _format_distribution(stats.by_rule), "每条断点落在哪个条款上"),
        ("断点按科室分布", _format_distribution(stats.by_dept), "抽查科室分组统计"),
        (
            "断点按整改状态分布",
            _format_distribution(stats.by_state),
            "待确认 / 已确认 / 已开单 / 整改中 / 已关闭 / 已驳回；"
            "材料上直接看得出哪些报了还没闭环",
        ),
        ("脱敏规则", meta.get("脱敏规则", ""), "材料口径，不含患者姓名与身份证"),
    ]
    return rows


# --------------------------------------------------------------------------- 写盘


def _style_header(sheet, columns: int) -> None:
    """表头样式：主色底、白字、加粗、冻结首行。"""
    primary = _argb(PALETTE.get("color.primary", ""))
    on_primary = _argb(PALETTE.get("color.on-primary", "")) or "FFFFFFFF"
    fill = PatternFill("solid", fgColor=primary) if primary else None
    for cell in sheet[1][:columns]:
        if fill is not None:
            cell.fill = fill
        cell.font = Font(bold=True, color=on_primary)
        cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.freeze_panes = "A2"


def _write_sheet(sheet, headers: Sequence[str], body: Sequence[Sequence[str]], widths: Sequence[int]) -> None:
    """写一张带表头的普通表。"""
    sheet.append(list(headers))
    for row in body:
        sheet.append([str(value) for value in row])
    _style_header(sheet, len(headers))
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width


def write_weekly_check_table(
    check_table: WeeklyCheckTable, out_dir: Path
) -> WeeklyExport:
    """把核查表写成 xlsx，并配套写一份断点清单。

    Args:
        check_table: 核查表内容。
        out_dir: 输出目录（不存在自动创建）。

    Returns:
        :class:`WeeklyExport`（产物路径与条数）。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    table_path = out_dir / WEEKLY_TABLE_FILENAME
    breakpoints_path = out_dir / BREAKPOINTS_FILENAME

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "核心制度执行链核查表"
    _write_sheet(
        sheet,
        CHECK_TABLE_HEADERS,
        [row.as_row() for row in check_table.rows],
        (16, 12, 8, 24, 18, 10, 16, 20, 12, 52, 14, 10),
    )
    if check_table.rows:
        sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(CHECK_TABLE_HEADERS))}"
            f"{len(check_table.rows) + 1}"
        )

    pending_sheet = workbook.create_sheet("待人工判定")
    _write_sheet(
        pending_sheet,
        PENDING_HEADERS,
        [row.as_row() for row in check_table.pending],
        (16, 8, 24, 24, 60),
    )

    marking_sheet = workbook.create_sheet("补记与判不了")
    _write_sheet(
        marking_sheet,
        MARKING_HEADERS,
        [row.as_row() for row in check_table.markings],
        (16, 12, 8, 24, 16, 52),
    )

    stats_sheet = workbook.create_sheet("统计口径")
    _write_sheet(stats_sheet, STATS_HEADERS, stats_rows(check_table), (26, 40, 60))

    workbook.save(table_path)
    workbook.close()

    write_breakpoint_rows_csv(
        [row.as_breakpoint_row() for row in check_table.rows], breakpoints_path
    )

    return WeeklyExport(
        table_path=table_path,
        breakpoints_path=breakpoints_path,
        stats=check_table.stats,
        rows=len(check_table.rows),
        pending=len(check_table.pending),
        markings=len(check_table.markings),
    )


def export_weekly_check_table(
    *,
    batch_paths: Sequence[Path] = (),
    db_path: Optional[Path] = None,
    out_dir: Path = Path("out"),
    table: Optional[RuleTable] = None,
    exported_at: Optional[datetime] = None,
    index: Optional[RuleTableIndex] = None,
) -> WeeklyExport:
    """导出《核心制度执行链核查表》。

    Args:
        batch_paths: 批次清单路径；与 ``db_path`` 二选一。
        db_path: 常驻服务库路径；与 ``batch_paths`` 二选一。
        out_dir: 输出目录。
        table: 条款表；缺省读随包分发的那份。
        exported_at: 导出时间；缺省取当前时间。
        index: 条款表版本索引；给了它就按事件发生时间选版本判。

    Returns:
        :class:`WeeklyExport`。

    Raises:
        ValueError: 两个输入都没给，或两个都给了。
    """
    if bool(batch_paths) == bool(db_path):
        raise ValueError(
            "核查表导出需要且只需要一个输入（二选一）：批次清单（batch_paths）"
            "或常驻服务库（db_path）"
        )

    if db_path is not None:
        check_table = build_from_db(
            Path(db_path), table=table, exported_at=exported_at, index=index
        )
    else:
        check_table = build_from_batch(
            [Path(path) for path in batch_paths],
            table=table,
            exported_at=exported_at,
            index=index,
        )
    return write_weekly_check_table(check_table, out_dir)


__all__ = [
    "BREAKPOINTS_FILENAME",
    "CHECK_TABLE_HEADERS",
    "MARKING_HEADERS",
    "PENDING_HEADERS",
    "STATS_HEADERS",
    "WeeklyCheckTable",
    "WeeklyExport",
    "WeeklyRow",
    "WeeklyStats",
    "WEEKLY_TABLE_FILENAME",
    "build_from_batch",
    "build_from_db",
    "export_weekly_check_table",
    "load_palette",
    "write_weekly_check_table",
]
