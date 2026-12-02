"""判定上下文：一次住院的判定输入。

判定内核只看 :class:`VisitContext`，不直接看取数适配层。这样做的好处是
「一条住院有哪些制度事件、科室是哪个、院内上下文字段有没有缺」这件事有
唯一的落点，三条取数形态（批次 xlsx / HIS 只读视图 / MDM GET）产出的上下文
结构完全一致。

上下文字段与节点名各有两套词汇（条款表口径 / 质控科金标准案例集口径），
本模块负责归一：字段名走白名单别名表，取值走白名单别名表，**不猜**。
未登记的字段名原样透传，判定时按「字段缺失」处理，不会被默默忽略。

签名信息（交接班双签、危急值双人核对）挂在**文书号**上而不是事件上：
一份交接班记录上有几个人签，是这份文书自己的属性，与它归到哪个制度节点
无关。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..graph.placement import PlacementResult
from ..models import VisitDocEvent
from .dedupe import DedupIndex, dedupe_events

#: 院内上下文字段：金标准案例集口径 → 条款表口径。
#:
#: 只登记确知同义的字段。未登记的字段原样透传，判定时按「缺这个字段」
#: 处理，不会被当成「值为否」。
CONTEXT_FIELD_ALIASES: Mapping[str, str] = {
    "emergency_flag": "emergency_surgery_flag",
    "surgery_level": "surgery_grade",
}

#: 上下文字段取值别名：条款表口径 → {现场口径: 条款表口径}。
CONTEXT_VALUE_ALIASES: Mapping[str, Mapping[str, str]] = {
    "consult_urgency": {"ordinary": "normal", "普通": "normal"},
    "staff_level": {"senior": "vice_chief", "副主任": "vice_chief"},
}

#: 归位不确定的制度节点：上下文字段名。
#:
#: 「候选文书无法唯一确定」这件事只有**取数层**知道——现场依据是手术关联键、
#: 申请号这类能把文书与本次事件对上的字段取不到，或对不上。取数层把这个事实
#: 声明进来，判定内核就**不自动采信**该环节的任何一份候选文书：涉及该环节的
#: 条款一律进「待人工判定」，由人挑。
#:
#: 取值：逗号 / 顿号 / 空格分隔的制度节点名，如 ``preop_discussion,ward_round``。
AMBIGUOUS_NODES_FIELD = "ambiguous_node_kinds"

#: 医师级别 → 院内口语标签。
#:
#: 查房频次要区分「级别医师查房」，页面上不能写 ``chief``——质控员看的
#: 是「主任医师每周至少查房 2 次」。
STAFF_LEVEL_LABELS: Mapping[str, str] = {
    "chief": "主任医师",
    "vice_chief": "副主任医师",
    "attending": "主治医师",
    "resident": "住院医师",
}


def staff_level_label(level: str) -> str:
    """取医师级别的院内口语标签；未登记的级别原样返回。"""
    if not level:
        return ""
    return STAFF_LEVEL_LABELS.get(level, level)


@dataclass(frozen=True)
class Signer:
    """一个签名。

    签名挂在**文书号**上而不是事件上：一份交接班记录上有几个人签，是这份文书
    自己的属性，与它归到哪个制度节点无关。

    Attributes:
        staff_code: 签署人工号。
        role: 签署角色，院内口语（如「交班人」「核对人」）。
        doc_id: 签名所在文书号；由 ``signers`` 映射的键回填。
        sign_time: 签字时刻；取数层没给签名时间时为空（此时只能判双签是否
            齐全，不能判「报出前」这类时序要求）。
        source_ref: 签名来源指针（回指原始文件与行号）；取数层没给时为空。
    """

    staff_code: str
    role: str
    doc_id: str = ""
    sign_time: Optional[datetime] = None
    source_ref: str = ""


@dataclass
class VisitContext:
    """一次住院的判定上下文。

    Attributes:
        visit_no: 住院号。
        dept_code: 科室码；条款适用范围按它屏蔽。
        context_values: 条款表口径的院内上下文字段（取值已归一）。
        events: 本次住院的全部制度事件（三条取数形态产出同一结构）。
        placements: 文书号 → 归位结果；归位不确定的文书在这里标黄。
        signers: 文书号 → 签名列表。
        signature_sources: 文书号 → 签名来源状态（``ok`` 已取到 / ``missing``
            没取到）。取数层明确说「这份文书的签名字段取到了」时，双签算子才
            敢把「零签名」判成没签；没声明时按「取不到」处理，拒判不问责科室。
        event_time_fields: 文书号 → 该事件时间的口径字段名；缺省取条款表
            里该制度节点的规范时间语义。
        unavailable_sources: **事件源不可用**的制度节点类型（不是「这次没发生」，
            是「这个环节的数据根本取不到」），例如危急值通知医师事件源未接入。
        ambiguous_nodes: **归位不确定**的制度节点类型（候选文书无法唯一确定，
            取数层声明）。涉及这些节点的条款不自动采信任何一份候选文书，
            一律进「待人工判定」。
        staff_levels: 工号 → 医师级别（来自 MDM）。
        in_date / out_date: 住院起止日期，查房频次按住院日切窗。
        is_working_day: 本次住院是否工作日；给了就不必查日历。
        transfer_flag: 是否跨院转入。
        source_marks: 文书号 → 该文书全部渠道的来源标记（跨来源去重时保留）。
        merge_conflicts: 跨来源去重时发现的口径冲突（同一文书两条渠道不一致）。
        dedup: 去重索引，由事件列表现算。
    """

    visit_no: str
    dept_code: str = ""
    context_values: Dict[str, str] = field(default_factory=dict)
    events: Tuple[VisitDocEvent, ...] = ()
    placements: Dict[str, PlacementResult] = field(default_factory=dict)
    signers: Dict[str, Tuple[Signer, ...]] = field(default_factory=dict)
    signature_sources: Dict[str, str] = field(default_factory=dict)
    event_time_fields: Dict[str, str] = field(default_factory=dict)
    unavailable_sources: Tuple[str, ...] = ()
    ambiguous_nodes: Tuple[str, ...] = ()
    staff_levels: Dict[str, str] = field(default_factory=dict)
    in_date: Optional[date] = None
    out_date: Optional[date] = None
    is_working_day: Optional[bool] = None
    transfer_flag: bool = False
    transfer_record_status: str = ""
    dept_scope: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    source_marks: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    merge_conflicts: Tuple[str, ...] = ()
    dedup: DedupIndex = field(default_factory=DedupIndex, init=False, repr=False)

    def __post_init__(self) -> None:
        """建好后现算去重索引。"""
        self.dedup = dedupe_events(self.events, source_marks=self.source_marks)

    # —— 上下文字段 ——

    def context(self, name: str) -> Optional[str]:
        """取院内上下文字段取值；缺字段返回 ``None``。"""
        return self.context_values.get(name)

    def has_context(self, name: str) -> bool:
        """院内上下文字段是否存在（存在即视为有值，空串不算）。"""
        value = self.context_values.get(name)
        return value is not None and value != ""

    # —— 事件 ——

    def first(self, node_kind: str):
        """取某制度节点的首次记录。"""
        return self.dedup.first(node_kind)

    def has(self, node_kind: str) -> bool:
        """某制度节点在本次住院是否有记录。"""
        return self.dedup.has(node_kind)

    def events_of(self, node_kind: str) -> Tuple[VisitDocEvent, ...]:
        """取某制度节点的全部记录。"""
        return self.dedup.all_by_kind.get(node_kind, ())

    # —— 签名 ——

    def signers_of(self, doc_id: str) -> Tuple[Signer, ...]:
        """取某份文书上的签名列表。"""
        return self.signers.get(doc_id, ())

    def signature_status_of(self, doc_id: str) -> str:
        """取某份文书的签名来源状态。

        Returns:
            ``ok``（签名字段已取到）/ ``missing``（没取到）/ 空串（未声明）。
        """
        return self.signature_sources.get(doc_id, "")

    # —— 人员 ——

    def staff_level_of(self, staff_code: str) -> Optional[str]:
        """取某人的医师级别。"""
        if not staff_code:
            return None
        return self.staff_levels.get(staff_code)


@dataclass(frozen=True)
class NormalizedContext:
    """归一后的院内上下文。

    Attributes:
        context_values: 条款表口径的上下文字段。
        staff_levels: 工号 → 医师级别（取值已归一）。
        is_working_day: 是否工作日；``None`` 表示未提供。
        in_date / out_date: 住院起止日期。
        transfer_flag: 是否跨院转入。
        ambiguous_nodes: 归位不确定的制度节点类型。
    """

    context_values: Dict[str, str] = field(default_factory=dict)
    staff_levels: Dict[str, str] = field(default_factory=dict)
    is_working_day: Optional[bool] = None
    in_date: Optional[date] = None
    out_date: Optional[date] = None
    transfer_flag: bool = False
    transfer_record_status: str = ""
    ambiguous_nodes: Tuple[str, ...] = ()


def _split_node_kinds(value: Any) -> List[str]:
    """把归位不确定的制度节点声明拆成节点名列表。

    现场写法不统一：逗号、顿号、空格、分号都见过；也可能是列表。统一拆开、
    去空白、去重，顺序保持声明顺序。
    """
    if isinstance(value, (list, tuple, set)):
        parts = [str(item) for item in value]
    else:
        text = str(value)
        for sep in ("、", "，", ";", "；", "/", "|"):
            text = text.replace(sep, ",")
        parts = text.split(",")
    result: List[str] = []
    for part in parts:
        item = part.strip()
        if item and item not in result:
            result.append(item)
    return result


def _as_bool_text(value: Any) -> str:
    """布尔值转成条款表口径的 ``true`` / ``false`` 文本。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "y", "是"):
        return "true"
    if text in ("false", "0", "no", "n", "否"):
        return "false"
    return text


def _as_date(value: Any) -> Optional[date]:
    """把日期文本转成 :class:`datetime.date`；不合法返回 ``None``。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def normalize_context(raw: Optional[Mapping[str, Any]]) -> NormalizedContext:
    """把院内上下文字段归一到条款表口径。

    Args:
        raw: 原始上下文字段（字段名与取值都可能带现场口径）。

    Returns:
        :class:`NormalizedContext`。
    """
    if not raw:
        return NormalizedContext()

    values: Dict[str, str] = {}
    staff_levels: Dict[str, str] = {}
    is_working_day: Optional[bool] = None
    in_date: Optional[date] = None
    out_date: Optional[date] = None
    transfer_flag = False
    transfer_record_status = ""
    ambiguous_nodes: Tuple[str, ...] = ()

    for key, value in raw.items():
        if value is None:
            continue
        canonical_key = CONTEXT_FIELD_ALIASES.get(key, key)

        if canonical_key == "staff_levels" and isinstance(value, Mapping):
            for staff_code, level in value.items():
                text = str(level).strip()
                aliases = CONTEXT_VALUE_ALIASES.get("staff_level", {})
                staff_levels[str(staff_code)] = aliases.get(text, text)
            continue

        if canonical_key == "is_working_day":
            is_working_day = str(value).strip().lower() in ("true", "1", "yes", "y", "是")
            continue

        if canonical_key in ("in_date", "out_date"):
            parsed = _as_date(value)
            if canonical_key == "in_date":
                in_date = parsed
            else:
                out_date = parsed
            continue

        if canonical_key == "transfer_flag":
            transfer_flag = str(value).strip().lower() in ("true", "1", "yes", "y", "是")
            continue

        if canonical_key == "transfer_record_status":
            # 转入记录来源状态：ok（取到了）/ missing（没取到）。
            # 「跨院转入」与「转入记录取不到」是两件事：只有前者时，本次住院
            # 之前可能已发生的环节仍按本院记录判；后者才让这些环节判不了。
            transfer_record_status = str(value).strip().lower()
            continue

        if canonical_key == AMBIGUOUS_NODES_FIELD:
            # 归位不确定的制度节点（取数层声明）：候选文书无法唯一确定。
            ambiguous_nodes = tuple(_split_node_kinds(value))
            continue

        if isinstance(value, bool):
            values[canonical_key] = _as_bool_text(value)
            continue

        text = str(value).strip()
        aliases = CONTEXT_VALUE_ALIASES.get(canonical_key, {})
        values[canonical_key] = aliases.get(text, text)

    return NormalizedContext(
        context_values=values,
        staff_levels=staff_levels,
        is_working_day=is_working_day,
        in_date=in_date,
        out_date=out_date,
        transfer_flag=transfer_flag,
        transfer_record_status=transfer_record_status,
        ambiguous_nodes=ambiguous_nodes,
    )


def build_visit_context(
    visit_no: str,
    events: Sequence[VisitDocEvent],
    *,
    dept_code: str = "",
    raw_context: Optional[Mapping[str, Any]] = None,
    placements: Optional[Mapping[str, PlacementResult]] = None,
    signers: Optional[Mapping[str, Sequence[Signer]]] = None,
    signature_sources: Optional[Mapping[str, str]] = None,
    event_time_fields: Optional[Mapping[str, str]] = None,
    unavailable_sources: Sequence[str] = (),
    source_marks: Optional[Mapping[str, Sequence[str]]] = None,
    merge_conflicts: Sequence[str] = (),
    dept_scope: Optional[Mapping[str, Sequence[str]]] = None,
    ambiguous_nodes: Sequence[str] = (),
) -> VisitContext:
    """组装一次住院的判定上下文。

    Args:
        visit_no: 住院号。
        events: 本次住院的制度事件。
        dept_code: 科室码。
        raw_context: 原始院内上下文字段（现场口径即可，内部归一）。
        placements: 归位结果。
        signers: 文书号 → 签名列表。
        signature_sources: 文书号 → 签名来源状态（``ok`` / ``missing``）。
        event_time_fields: 文书号 → 时间口径字段名。
        unavailable_sources: 事件源不可用的制度节点类型。
        source_marks: 文书号 → 来源标记（跨来源去重时保留）。
        merge_conflicts: 跨来源去重发现的口径冲突。
        ambiguous_nodes: 归位不确定的制度节点类型（候选文书无法唯一确定）。
            与原始上下文字段里声明的合并，取并集。

    Returns:
        :class:`VisitContext`。
    """
    normalized = normalize_context(raw_context)
    merged_ambiguous = list(normalized.ambiguous_nodes)
    for node_kind in ambiguous_nodes:
        item = str(node_kind).strip()
        if item and item not in merged_ambiguous:
            merged_ambiguous.append(item)
    return VisitContext(
        visit_no=visit_no,
        dept_code=dept_code,
        context_values=dict(normalized.context_values),
        events=tuple(events),
        placements=dict(placements or {}),
        signers=_normalize_signers(signers),
        signature_sources=dict(signature_sources or {}),
        event_time_fields=dict(event_time_fields or {}),
        unavailable_sources=tuple(unavailable_sources),
        ambiguous_nodes=tuple(merged_ambiguous),
        staff_levels=dict(normalized.staff_levels),
        in_date=normalized.in_date,
        out_date=normalized.out_date,
        is_working_day=normalized.is_working_day,
        transfer_flag=normalized.transfer_flag,
        transfer_record_status=normalized.transfer_record_status,
        dept_scope={
            str(key): tuple(str(item) for item in value)
            for key, value in (dept_scope or {}).items()
        },
        source_marks={
            key: tuple(value) for key, value in (source_marks or {}).items()
        },
        merge_conflicts=tuple(merge_conflicts),
    )


def _normalize_signers(
    raw: Optional[Mapping[str, Sequence[Signer]]],
) -> Dict[str, Tuple[Signer, ...]]:
    """把签名列表归一：签名没带文书号时，用映射的键回填。

    签名挂在文书上，键就是文书号；取数层给的签名行未必重复带一遍文书号，
    这里统一补上，后面回指原文行时不用再猜是哪一份文书。
    """
    result: Dict[str, Tuple[Signer, ...]] = {}
    for doc_id, items in (raw or {}).items():
        entries = []
        for item in items:
            if not item.doc_id:
                item = replace(item, doc_id=doc_id)
            entries.append(item)
        result[doc_id] = tuple(entries)
    return result
