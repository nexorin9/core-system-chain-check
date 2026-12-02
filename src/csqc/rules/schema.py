"""条款表结构校验。

条款表是本产品**唯一的规则真源**：判定内核只按这里的声明工作，代码里不写死
任何阈值、时限与依赖关系；质控科改条款只需改 YAML，不需要改代码。

本模块把 YAML 读成结构化对象并做结构校验。校验失败给的是
「哪一条规则的哪个字段不对」的可读错误，而不是一句 ``invalid yaml``——
条款表是业务人员要自己维护的文件，报错必须能直接看懂并改对。

校验覆盖质控科实际要改的六类声明：

============  ======================================================
条款号        ``R1``…``R18``，唯一、不重复、不可与「判不了」清单撞号
依赖边        两侧制度节点必须已登记；时间字段必须在可比白名单内
计数阈值      查房频次、时限窗口的数值必须为正整数
适用范围      科室：``*`` 表示全院，或给出科室码列表
生效日期      ``effective_from`` / ``effective_to``，ISO 日期且区间不倒挂
版本号        条款表 ``version``，非空且可读
============  ======================================================

「判不了」清单（:class:`UndecidableSpec`）单独存放：官方文件没给量化界的
条款**不写成硬规则**，而是显式登记成「判不了」，写清不可判定的原因与产品
的处理方式。R16–R18 就属于这一类。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

#: 条款表默认位置（随包分发）。
DEFAULT_TABLE_PATH = Path(__file__).resolve().parent / "core_systems.yaml"

#: 可比的时间字段白名单。依赖边两侧只能取这些值，
#: 否则就是拿「文书记录时间」去比「医嘱执行时间」这种口径混用。
TIME_FIELDS: Tuple[str, ...] = (
    "doc_time",
    "order_time",
    "report_time",
    "receive_time",
    "handle_time",
    "event_time",
)

#: 时间口径的**语义族**。
#:
#: 同一个语义族里的两个时间，讲的是**同一类时刻**，可以直接比先后；跨语义族
#: 可比的前提是条款明确说了这两个时刻能比（如「术前讨论完成后，方可开具手术
#: 医嘱」——文书记录时刻对医嘱开立时刻）。混用语义族是最常见的误判来源，
#: 所以条款表要在每条依赖边上显式声明，不靠代码里的默认。
SEMANTIC_GROUPS: Mapping[str, str] = {
    "doc_time": "written",
    "order_time": "ordered",
    "report_time": "reported",
    "receive_time": "received",
    "handle_time": "handled",
    "event_time": "occurred",
}

#: 语义族的院内口语标签，写进拒判说明让人一眼看懂差在哪。
SEMANTIC_GROUP_LABELS: Mapping[str, str] = {
    "written": "文书记录时刻",
    "ordered": "医嘱开立时刻",
    "reported": "报告出具时刻",
    "received": "接收时刻",
    "handled": "处置时刻",
    "occurred": "事件发生时刻",
}

#: 时间口径字段的院内口语标签，写进拒判说明。
TIME_FIELD_LABELS: Mapping[str, str] = {
    "doc_time": "文书记录时间",
    "order_time": "医嘱开立时间",
    "report_time": "报告出具时间",
    "receive_time": "接收时间",
    "handle_time": "处置时间",
    "event_time": "事件发生时间",
}

#: 依赖边两侧时间锚定方式。
#:
#: ``distinct`` —— 两侧必须落在**两个不同事件**上（两份不同文书）；
#: ``same`` —— 两侧允许锚定在同一个事件上（如同一份文书上的两个时刻）。
ANCHOR_DISTINCT = "distinct"
ANCHOR_SAME = "same"
ANCHORS: Tuple[str, ...] = (ANCHOR_DISTINCT, ANCHOR_SAME)

#: 关系名白名单，与 :class:`csqc.models.Relation` 对齐。
RELATIONS: Tuple[str, ...] = ("precedes", "requires", "within", "signed_by")

#: 判定算子白名单与其中文标签。
OPERATOR_LABELS: Dict[str, str] = {
    "inversion": "时序倒挂偏序",
    "missing": "缺环可达性",
    "frequency": "频次计数",
    "deadline": "时限阈值",
    "multisign": "双人签署",
    "conditional": "条件触发链",
}

#: 算子别名。历史代码里偏序算子叫 ``partial_order``，这里做一次归一，
#: 两边都认，条款表写哪个都不会踩坑。
OPERATOR_ALIASES: Dict[str, str] = {"partial_order": "inversion"}

#: 条款号格式：R + 数字。
_RULE_CODE_RE = re.compile(r"^R\d+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 科室适用范围：``*`` 表示全院。
ALL_DEPTS = "*"


class RuleTableError(ValueError):
    """条款表结构不合法。

    Attributes:
        issues: 逐条的可读错误列表，每条指明出错的字段路径。
    """

    def __init__(self, issues: Sequence[str]) -> None:
        self.issues: List[str] = list(issues)
        detail = "\n".join(f"  · {issue}" for issue in self.issues)
        super().__init__(f"条款表结构不合法（{len(self.issues)} 处）：\n{detail}")


@dataclass(frozen=True)
class NodeSpec:
    """一个制度节点的声明。

    Attributes:
        node_kind: 节点类型键，如 ``preop_discussion``。
        label: 文书类型标签，归位表按它把事件映射到节点。
        time_field: 该节点事件时间的**规范语义**；三条取数适配层都映射到
            这同一语义，取数形态不同但可比。
        doc_type_aliases: 现场导出表里可能出现的同义类型名。
    """

    node_kind: str
    label: str
    time_field: str
    doc_type_aliases: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ComparableWhen:
    """一条依赖边的**可比性条件**。

    「两侧时间能不能拿来比」不是代码里猜的，是条款表里声明的。三项：

    Attributes:
        anchor: 两侧时间锚定方式。``distinct`` 要求两侧落在**两个不同事件**
            上（两份不同文书）；``same`` 允许锚定在同一个事件上。
        same_semantic_group: 两侧时间口径是否必须属于**同一语义族**。
            为真时两侧若跨族（如文书记录时刻对医嘱开立时刻），拒判不硬比。
        require_minute_precision: 两侧时间是否都必须**精确到分钟**。只有日期
            的记录参与先后比较会造出假倒挂，宁可拒判让人看。
        note: 院内说明，写清「为什么这么声明」，质控科改条款时看得懂。
    """

    anchor: str = ANCHOR_DISTINCT
    same_semantic_group: bool = False
    require_minute_precision: bool = False
    note: str = ""


@dataclass(frozen=True)
class DependencyEdge:
    """一条依赖边声明。

    Attributes:
        left_node_kind: 起点制度节点。
        relation: 关系名，取值见 :data:`RELATIONS`。
        right_node_kind: 终点制度节点。
        left_time_field: 起点一侧比对用的时间字段。
        right_time_field: 终点一侧比对用的时间字段。
        comparable_when: 两侧时间的可比性条件。
    """

    left_node_kind: str
    relation: str
    right_node_kind: str
    left_time_field: str
    right_time_field: str
    comparable_when: ComparableWhen = field(default_factory=ComparableWhen)

    def as_tuple(self) -> Tuple[str, str, str]:
        """转成边类型三元组 ``(from_kind, relation, to_kind)``。"""
        return (self.left_node_kind, self.relation, self.right_node_kind)

    @property
    def left_semantic_group(self) -> str:
        """起点一侧时间的语义族；未登记时为空串。"""
        return SEMANTIC_GROUPS.get(self.left_time_field, "")

    @property
    def right_semantic_group(self) -> str:
        """终点一侧时间的语义族；未登记时为空串。"""
        return SEMANTIC_GROUPS.get(self.right_time_field, "")


@dataclass(frozen=True)
class ContextField:
    """一个院内上下文字段的声明。

    触发条件字段（急诊豁免标志、会诊紧急度、手术分级、急危重标记等）
    都来自院内系统，而不是文书本身，因此单独登记来源，字段缺失时才能
    说清「因缺少 X 无法判定」。

    Attributes:
        field: 字段名。
        label: 院内口语标签。
        source: 数据来源（视图字段或主数据接口）。
        values: 允许的取值；空元组表示不限定。
    """

    field: str
    label: str
    source: str
    values: Tuple[str, ...] = ()


@dataclass(frozen=True)
class TriggerBranch:
    """一个**条件触发分支**。

    条款说「条件成立才适用」时，条件往往不止一种：会诊分急与普通、床旁交班
    既看四级手术也看急危重患者。每个分支声明三件事——**什么条件成立**、
    **成立之后判哪条子链**、**这一支的阈值是多少**。

    条件有两种来源：

    * **字段触发** —— 院内上下文字段（会诊紧急度、手术分级、急危重标志、
      急诊手术豁免标志）。字段**缺了**不能断定「条件不成立」，那个缺的分支
      正好可能成立，所以整条子链拒判；
    * **事件触发** —— 本次住院**出现了某个制度环节**（发生了抢救、做了会诊）。
      事件驱动，不依赖任何院内主数据字段。

    Attributes:
        branch_id: 分支标识，同一条款内唯一（如 ``consult_urgent``）。
        label: 院内口语标签，直接上屏。
        field: 上下文字段名（字段触发）。与 ``event_node_kind`` 二选一。
        equals: 期望取值；为空表示「字段为真即触发」。
        event_node_kind: 事件触发——本次住院出现该制度节点即触发。
        max_minutes: 这一支的时限阈值（分钟）；为空表示沿用条款级阈值。
        require_node_kinds: 这一支还要求住院里出现这些制度节点；缺了就说明
            这一支**不适用**（不是缺字段拒判——环节压根没发生）。
    """

    branch_id: str
    label: str
    field: str = ""
    equals: Optional[str] = None
    event_node_kind: str = ""
    max_minutes: Optional[int] = None
    require_node_kinds: Tuple[str, ...] = ()

    @property
    def is_event_trigger(self) -> bool:
        """是否由住院事件触发（而非院内上下文字段）。"""
        return bool(self.event_node_kind)

    def describe(self) -> str:
        """一行说明，写进页面与拒判理由。"""
        if self.is_event_trigger:
            return f"{self.label}：本次住院有 {self.event_node_kind} 记录"
        if self.equals is None:
            return f"{self.label}：{self.field} 为真"
        return f"{self.label}：{self.field}={self.equals}"


@dataclass(frozen=True)
class RuleSpec:
    """一条制度条款的声明。"""

    rule_code: str
    title: str
    clause: str
    clause_quote: str
    operator: str
    applicable_depts: str
    effective_from: str
    effective_to: Optional[str]
    edges: Tuple[DependencyEdge, ...] = ()
    params: Mapping[str, Any] = field(default_factory=dict)
    trigger_branches: Tuple[TriggerBranch, ...] = ()

    @property
    def condition_group(self) -> str:
        """条件组标识。

        共用同一个条件字段的多条条款（急会诊 10 分钟 / 普通会诊 24 小时）归为
        一组。条件字段缺失时**整组只登记一条**待人工判定记录，不按条款重复
        登记——同一个缺口不该在待办队列里出现两遍。
        """
        return str(self.params.get("condition_group") or "").strip()

    @property
    def basis_clause(self) -> str:
        """写进断点清单的依据串：条款号 + 原文摘录。"""
        return f"{self.clause}：{self.clause_quote}"

    @property
    def left_node_kind(self) -> str:
        """首条依赖边的起点节点；无依赖边时为空串。

        判定算子按「左晚于右」判倒挂时用这两个属性；无依赖边的规则
        （频次、双签等）不参与偏序判定。
        """
        return self.edges[0].left_node_kind if self.edges else ""

    @property
    def right_node_kind(self) -> str:
        """首条依赖边的终点节点；无依赖边时为空串。"""
        return self.edges[0].right_node_kind if self.edges else ""

    @property
    def left_time_field(self) -> str:
        """首条依赖边起点一侧的时间字段；无依赖边时为空串。"""
        return self.edges[0].left_time_field if self.edges else ""

    @property
    def right_time_field(self) -> str:
        """首条依赖边终点一侧的时间字段；无依赖边时为空串。"""
        return self.edges[0].right_time_field if self.edges else ""

    @property
    def edge_types(self) -> Tuple[Tuple[str, str, str], ...]:
        """全部依赖边的类型三元组，建图时按这个分桶。"""
        return tuple(edge.as_tuple() for edge in self.edges)


@dataclass(frozen=True)
class UndecidableSpec:
    """一条「判不了」的条款声明。

    官方文件没给量化界时，**不写成硬规则**，而是显式登记在这里，写清
    不可判定的原因与产品实际怎么处理。页面把这类条款标灰，避免让人误以为
    系统判过了。

    Attributes:
        rule_code: 条款号。
        title: 条款名。
        clause: 条款定位（章节 · 条次）。
        clause_quote: 原文摘录；全文无对应表述时为空串。
        reason: 为什么不可判定。
        product_behavior: 产品的实际处理方式。
    """

    rule_code: str
    title: str
    clause: str
    clause_quote: str
    reason: str
    product_behavior: str


@dataclass(frozen=True)
class RuleTable:
    """一份条款表。"""

    version: str
    basis: Mapping[str, str]
    nodes: Mapping[str, NodeSpec]
    rules: Tuple[RuleSpec, ...]
    undecidable: Tuple[UndecidableSpec, ...] = ()
    context_fields: Tuple[ContextField, ...] = ()

    def node_by_label(self, label: str) -> Optional[NodeSpec]:
        """按文书类型标签取节点声明；未登记的类型返回 ``None``。"""
        for node in self.nodes.values():
            if node.label == label:
                return node
        return None

    def node(self, node_kind: str) -> Optional[NodeSpec]:
        """按节点类型键取节点声明。"""
        return self.nodes.get(node_kind)

    def node_by_alias(self, alias: str) -> Optional[NodeSpec]:
        """按现场导出表里的同义类型名取节点声明。"""
        for node in self.nodes.values():
            if alias in node.doc_type_aliases:
                return node
        return None

    def context_field(self, name: str) -> Optional[ContextField]:
        """按字段名取上下文字段声明。"""
        for item in self.context_fields:
            if item.field == name:
                return item
        return None

    def rules_by_operator(self, operator: str) -> List[RuleSpec]:
        """按判定算子取规则；别名已归一（``partial_order`` → ``inversion``）。"""
        canonical = OPERATOR_ALIASES.get(operator, operator)
        return [rule for rule in self.rules if rule.operator == canonical]

    def rule(self, rule_code: str) -> Optional[RuleSpec]:
        """按条款号取规则。"""
        for item in self.rules:
            if item.rule_code == rule_code:
                return item
        return None

    def rules_in_condition_group(self, group: str) -> Tuple[str, ...]:
        """取条件组内的条款号列表。

        条件字段缺失时，整组只登记一条待人工判定记录；这条记录里要写清
        「哪几条条款一起卡住了」，否则质控员不知道补一个字段能解开几条。
        """
        if not group:
            return ()
        return tuple(
            rule.rule_code for rule in self.rules if rule.condition_group == group
        )

    def undecidable_rule(self, rule_code: str) -> Optional[UndecidableSpec]:
        """按条款号取「判不了」条目。"""
        for item in self.undecidable:
            if item.rule_code == rule_code:
                return item
        return None


def normalize_operator(operator: str) -> str:
    """把算子名归一到白名单内的规范名。"""
    return OPERATOR_ALIASES.get(operator, operator)


def _parse_date(value: Any, path: str, issues: List[str]) -> Optional[str]:
    """解析一个 ISO 日期字段；不合法时记错误并返回 ``None``。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        issues.append(f"{path}：日期不能为空串")
        return None
    if not _DATE_RE.match(text):
        issues.append(f"{path}：日期必须是 YYYY-MM-DD 形态，实际为 {text!r}")
        return None
    try:
        date.fromisoformat(text)
    except ValueError:
        issues.append(f"{path}：不是合法日期，实际为 {text!r}")
        return None
    return text


def _require_str(
    raw: Mapping[str, Any],
    key: str,
    path: str,
    issues: List[str],
) -> str:
    """取一个必填的非空字符串字段；缺失或为空时记错误并返回空串。"""
    value = raw.get(key)
    if value is None:
        issues.append(f"{path}.{key}：缺少必填字段")
        return ""
    text = str(value).strip()
    if not text:
        issues.append(f"{path}.{key}：不能为空")
        return ""
    return text


def _require_positive_int(
    raw: Mapping[str, Any],
    key: str,
    path: str,
    issues: List[str],
) -> int:
    """取一个必填的正整数字段（如时限分钟数、查房次数阈值）。"""
    value = raw.get(key)
    if value is None:
        issues.append(f"{path}.{key}：缺少必填字段")
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        issues.append(f"{path}.{key}：必须是整数，实际为 {value!r}")
        return 0
    if value <= 0:
        issues.append(f"{path}.{key}：必须是正整数，实际为 {value}")
        return 0
    return value


def _parse_nodes(raw: Any, issues: List[str]) -> Dict[str, NodeSpec]:
    """解析 ``nodes`` 段。"""
    nodes: Dict[str, NodeSpec] = {}
    if not isinstance(raw, Mapping) or not raw:
        issues.append("nodes：必须是非空的节点声明映射")
        return nodes

    labels: Dict[str, str] = {}
    for node_kind, node_raw in raw.items():
        path = f"nodes.{node_kind}"
        if not isinstance(node_raw, Mapping):
            issues.append(f"{path}：节点声明必须是映射")
            continue
        label = _require_str(node_raw, "label", path, issues)
        time_field = _require_str(node_raw, "time_field", path, issues)
        if time_field and time_field not in TIME_FIELDS:
            issues.append(
                f"{path}.time_field：必须是 {', '.join(TIME_FIELDS)} 之一，"
                f"实际为 {time_field!r}"
            )
        if label:
            if label in labels:
                issues.append(
                    f"{path}.label：标签 {label!r} 与 {labels[label]} 重复，"
                    "归位表按标签取节点，标签必须唯一"
                )
            else:
                labels[label] = path
        aliases = node_raw.get("doc_type_aliases") or []
        if not isinstance(aliases, (list, tuple)):
            issues.append(f"{path}.doc_type_aliases：必须是列表")
            aliases = []
        nodes[str(node_kind)] = NodeSpec(
            node_kind=str(node_kind),
            label=label,
            time_field=time_field,
            doc_type_aliases=tuple(str(item).strip() for item in aliases),
        )
    return nodes


def _parse_context_fields(raw: Any, issues: List[str]) -> Tuple[ContextField, ...]:
    """解析 ``context_fields`` 段。"""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        issues.append("context_fields：必须是列表")
        return ()

    fields: List[ContextField] = []
    seen: set = set()
    for index, item in enumerate(raw):
        path = f"context_fields[{index}]"
        if not isinstance(item, Mapping):
            issues.append(f"{path}：字段声明必须是映射")
            continue
        name = _require_str(item, "field", path, issues)
        label = _require_str(item, "label", path, issues)
        source = _require_str(item, "source", path, issues)
        if name:
            if name in seen:
                issues.append(f"{path}.field：字段名 {name!r} 重复")
            seen.add(name)
        values = item.get("values") or []
        if not isinstance(values, (list, tuple)):
            issues.append(f"{path}.values：必须是列表")
            values = []
        fields.append(
            ContextField(
                field=name,
                label=label,
                source=source,
                values=tuple(str(value) for value in values),
            )
        )
    return tuple(fields)


def _parse_edges(
    raw: Any,
    path: str,
    nodes: Mapping[str, NodeSpec],
    issues: List[str],
) -> Tuple[DependencyEdge, ...]:
    """解析一条规则的 ``edges`` 段。"""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        issues.append(f"{path}.edges：必须是列表")
        return ()

    edges: List[DependencyEdge] = []
    for index, item in enumerate(raw):
        edge_path = f"{path}.edges[{index}]"
        if not isinstance(item, Mapping):
            issues.append(f"{edge_path}：依赖边声明必须是映射")
            continue
        left = _require_str(item, "left_node_kind", edge_path, issues)
        relation = _require_str(item, "relation", edge_path, issues)
        right = _require_str(item, "right_node_kind", edge_path, issues)
        left_time = _require_str(item, "left_time_field", edge_path, issues)
        right_time = _require_str(item, "right_time_field", edge_path, issues)
        comparable = _parse_comparable_when(
            item.get("comparable_when"), f"{edge_path}.comparable_when", issues
        )

        for side, node_kind in (("left_node_kind", left), ("right_node_kind", right)):
            if node_kind and node_kind not in nodes:
                issues.append(
                    f"{edge_path}.{side}：指向未登记的制度节点 {node_kind!r}"
                )
        if relation and relation not in RELATIONS:
            issues.append(
                f"{edge_path}.relation：必须是 {', '.join(RELATIONS)} 之一，"
                f"实际为 {relation!r}"
            )
        for side, time_field in (
            ("left_time_field", left_time),
            ("right_time_field", right_time),
        ):
            if time_field and time_field not in TIME_FIELDS:
                issues.append(
                    f"{edge_path}.{side}：必须是 {', '.join(TIME_FIELDS)} 之一，"
                    f"实际为 {time_field!r}"
                )
        if comparable.same_semantic_group and left_time and right_time:
            left_group = SEMANTIC_GROUPS.get(left_time, "")
            right_group = SEMANTIC_GROUPS.get(right_time, "")
            if left_group and right_group and left_group != right_group:
                issues.append(
                    f"{edge_path}.comparable_when.same_semantic_group："
                    f"声明两侧必须同族，但 {left_time}（{left_group}）与 "
                    f"{right_time}（{right_group}）不是同一语义族"
                )
        edges.append(
            DependencyEdge(
                left_node_kind=left,
                relation=relation,
                right_node_kind=right,
                left_time_field=left_time,
                right_time_field=right_time,
                comparable_when=comparable,
            )
        )
    return tuple(edges)


def _parse_comparable_when(
    raw: Any,
    path: str,
    issues: List[str],
) -> ComparableWhen:
    """解析一条依赖边的可比性条件声明。"""
    if raw is None:
        return ComparableWhen()
    if not isinstance(raw, Mapping):
        issues.append(f"{path}：可比性条件声明必须是映射")
        return ComparableWhen()

    anchor = str(raw.get("anchor", ANCHOR_DISTINCT)).strip() or ANCHOR_DISTINCT
    if anchor not in ANCHORS:
        issues.append(
            f"{path}.anchor：必须是 {', '.join(ANCHORS)} 之一，实际为 {anchor!r}"
        )
        anchor = ANCHOR_DISTINCT

    same_group = raw.get("same_semantic_group", False)
    if not isinstance(same_group, bool):
        issues.append(
            f"{path}.same_semantic_group：必须是布尔值，实际为 {same_group!r}"
        )
        same_group = False

    minute = raw.get("require_minute_precision", False)
    if not isinstance(minute, bool):
        issues.append(
            f"{path}.require_minute_precision：必须是布尔值，实际为 {minute!r}"
        )
        minute = False

    note = raw.get("note", "")
    if not isinstance(note, str):
        issues.append(f"{path}.note：必须是字符串，实际为 {note!r}")
        note = ""

    return ComparableWhen(
        anchor=anchor,
        same_semantic_group=same_group,
        require_minute_precision=minute,
        note=note,
    )


def _check_trigger(
    raw: Any,
    path: str,
    context_fields: Mapping[str, ContextField],
    issues: List[str],
    nodes: Optional[Mapping[str, NodeSpec]] = None,
) -> None:
    """校验触发 / 豁免条件声明。

    触发条件可以是**字段触发**（``field``）或**事件触发**
    （``event_node_kind``），两者二选一；豁免条件只接受字段触发。
    """
    if raw is None:
        return
    if not isinstance(raw, Mapping):
        issues.append(f"{path}：触发条件声明必须是映射")
        return
    field = str(raw.get("field", "")).strip()
    event_node_kind = str(raw.get("event_node_kind", "")).strip()
    if not field and not event_node_kind:
        issues.append(f"{path}.field：缺少必填字段")
        return
    if field and event_node_kind:
        issues.append(
            f"{path}：field 与 event_node_kind 必须且只能声明一个"
            "（字段触发用 field，事件触发用 event_node_kind）"
        )
        return
    if field and field not in context_fields:
        known = ", ".join(sorted(context_fields)) or "（无）"
        issues.append(
            f"{path}.field：{field!r} 未在 context_fields 中登记，已登记的有 {known}"
        )
        return
    if event_node_kind and nodes is not None and event_node_kind not in nodes:
        issues.append(
            f"{path}.event_node_kind：指向未登记的制度节点 {event_node_kind!r}"
        )


def _check_branch_rings(
    branch: Mapping[str, Any],
    path: str,
    edges: Sequence[DependencyEdge],
    params: Mapping[str, Any],
    issues: List[str],
) -> None:
    """校验一个条件分支的子链阈值。

    分支的子链里有 ``within``（时限）环时，这一支必须说得清时限是多少：
    分支自己带 ``max_minutes``，或沿用条款级的 ``max_minutes``。两者都没有
    就等于「这一支的超时标准没写」，判定内核只能报错，不能猜。
    """
    if not any(edge.relation == "within" for edge in edges):
        return
    branch_max = branch.get("max_minutes")
    if branch_max is not None:
        return
    rule_max = params.get("max_minutes")
    if rule_max is not None:
        return
    issues.append(
        f"{path}：子链含时限环，必须声明 max_minutes（分支级或条款级）"
    )


def _parse_trigger_branches(
    params: Mapping[str, Any],
    path: str,
    rule_code: str,
    nodes: Mapping[str, NodeSpec],
    context_fields: Mapping[str, ContextField],
    issues: List[str],
) -> Tuple[TriggerBranch, ...]:
    """解析条款的触发条件分支。

    支持两种写法：

    * ``trigger_when: {field: X, equals: Y}`` —— 单分支；
    * ``trigger_when: {any_of: [ {...}, {...} ]}`` —— 多分支（条件触发链）。

    两种写法读出来都是分支列表，判定内核只认分支列表。
    """
    trigger = params.get("trigger_when")
    if not isinstance(trigger, Mapping):
        return ()

    raw_branches = trigger.get("any_of")
    multi = isinstance(raw_branches, (list, tuple)) and bool(raw_branches)
    entries: List[Any] = list(raw_branches) if multi else [trigger]

    branches: List[TriggerBranch] = []
    seen_ids: set = set()
    for index, item in enumerate(entries):
        branch_path = (
            f"{path}.params.trigger_when.any_of[{index}]"
            if multi
            else f"{path}.params.trigger_when"
        )
        if not isinstance(item, Mapping):
            issues.append(f"{branch_path}：条件分支声明必须是映射")
            continue

        branch_id = str(item.get("branch_id") or "").strip()
        if not branch_id:
            if multi:
                issues.append(f"{branch_path}.branch_id：缺少必填字段")
                continue
            branch_id = f"{rule_code}_default"
        if branch_id in seen_ids:
            issues.append(
                f"{branch_path}.branch_id：分支标识 {branch_id!r} 在本条款内重复"
            )
            continue
        seen_ids.add(branch_id)

        label = str(item.get("label") or "").strip() or branch_id

        field = str(item.get("field") or "").strip()
        event_node_kind = str(item.get("event_node_kind") or "").strip()
        if bool(field) == bool(event_node_kind):
            issues.append(
                f"{branch_path}：field 与 event_node_kind 必须且只能声明一个"
                "（字段触发用 field，事件触发用 event_node_kind）"
            )
            continue
        if field and field not in context_fields:
            known = ", ".join(sorted(context_fields)) or "（无）"
            issues.append(
                f"{branch_path}.field：{field!r} 未在 context_fields 中登记，"
                f"已登记的有 {known}"
            )
            continue
        if event_node_kind and event_node_kind not in nodes:
            issues.append(
                f"{branch_path}.event_node_kind：指向未登记的制度节点 "
                f"{event_node_kind!r}"
            )
            continue

        equals_raw = item.get("equals")
        equals = None if equals_raw is None else str(equals_raw)

        max_minutes = item.get("max_minutes")
        if max_minutes is not None and (
            isinstance(max_minutes, bool)
            or not isinstance(max_minutes, int)
            or max_minutes <= 0
        ):
            issues.append(
                f"{branch_path}.max_minutes：必须是正整数，实际为 {max_minutes!r}"
            )
            max_minutes = None

        require_raw = item.get("require_node_kinds") or ()
        require_kinds: List[str] = []
        if isinstance(require_raw, (list, tuple)):
            for kind in require_raw:
                text = str(kind).strip()
                if not text:
                    continue
                if text not in nodes:
                    issues.append(
                        f"{branch_path}.require_node_kinds：指向未登记的制度节点 "
                        f"{text!r}"
                    )
                    continue
                require_kinds.append(text)
        else:
            issues.append(f"{branch_path}.require_node_kinds：必须是列表")

        branches.append(
            TriggerBranch(
                branch_id=branch_id,
                label=label,
                field=field,
                equals=equals,
                event_node_kind=event_node_kind,
                max_minutes=max_minutes,
                require_node_kinds=tuple(require_kinds),
            )
        )
    return tuple(branches)


def _check_multisign_aliases(
    params: Mapping[str, Any],
    path: str,
    roles: Any,
    issues: List[str],
) -> None:
    """校验双签算子的角色别名表。

    别名表把现场导出表里的角色叫法（「接班」「接班医师」）归一到条款表角色
    键。指向的角色键必须在本条款声明的角色里，否则这条别名永远用不上——
    现场看到的是「接班医师」，条款要的却是 ``receive_staff``，对不上就等于
    没登记。
    """
    aliases = params.get("role_aliases")
    if aliases is None:
        return
    if not isinstance(aliases, Mapping) or not aliases:
        issues.append(f"{path}.params.role_aliases：必须是非空的映射")
        return
    role_set = {str(item) for item in roles} if isinstance(roles, (list, tuple)) else set()
    for alias, role_key in aliases.items():
        if not str(alias).strip():
            issues.append(f"{path}.params.role_aliases：别名不能为空串")
            continue
        if str(role_key) not in role_set:
            known = "、".join(sorted(role_set)) or "（无）"
            issues.append(
                f"{path}.params.role_aliases.{alias}：指向的角色 {role_key!r} "
                f"不在本条款声明的角色里，已登记的有 {known}"
            )


def _check_sign_before(
    params: Mapping[str, Any],
    path: str,
    nodes: Mapping[str, NodeSpec],
    issues: List[str],
) -> None:
    """校验「签字必须在某件事之前完成」这类时序要求的声明。"""
    spec = params.get("sign_before")
    if spec is None:
        return
    if not isinstance(spec, Mapping):
        issues.append(f"{path}.params.sign_before：必须是映射")
        return
    node_kind = str(spec.get("node_kind") or "").strip()
    if not node_kind:
        issues.append(f"{path}.params.sign_before.node_kind：缺少必填字段")
    elif node_kind not in nodes:
        issues.append(
            f"{path}.params.sign_before.node_kind：指向未登记的制度节点 {node_kind!r}"
        )
    time_field = str(spec.get("time_field") or "").strip()
    if not time_field:
        issues.append(f"{path}.params.sign_before.time_field：缺少必填字段")
    elif time_field not in TIME_FIELDS:
        issues.append(
            f"{path}.params.sign_before.time_field：必须是 {', '.join(TIME_FIELDS)} "
            f"之一，实际为 {time_field!r}"
        )
    require_sign_time = spec.get("require_sign_time", False)
    if not isinstance(require_sign_time, bool):
        issues.append(
            f"{path}.params.sign_before.require_sign_time：必须是布尔值，"
            f"实际为 {require_sign_time!r}"
        )


def _check_operator_params(
    operator: str,
    params: Mapping[str, Any],
    path: str,
    edges: Sequence[DependencyEdge],
    nodes: Mapping[str, NodeSpec],
    context_fields: Mapping[str, ContextField],
    issues: List[str],
) -> None:
    """按算子校验参数与依赖边是否配齐。"""
    # 触发条件字段（无论哪种算子）都必须已登记，否则字段缺失时说不出缺什么。
    trigger = params.get("trigger_when")
    if isinstance(trigger, Mapping) and "field" in trigger:
        _check_trigger(
            trigger, f"{path}.params.trigger_when", context_fields, issues, nodes
        )

    if operator in ("inversion", "missing"):
        if not edges:
            issues.append(f"{path}.edges：算子 {operator} 至少要声明 1 条依赖边")
        if operator == "missing":
            _check_trigger(
                params.get("exempt_when"),
                f"{path}.params.exempt_when",
                context_fields,
                issues,
            )

    elif operator == "frequency":
        # 频次有两类阈值：按日切窗（工作日 / 非工作日）与按级别医师周次数。
        # 至少要声明其中一类，且每一类的取值都必须是正整数。
        declared = []
        for key in ("thresholds", "staff_level_thresholds"):
            block = params.get(key)
            if block is None:
                continue
            if not isinstance(block, Mapping) or not block:
                issues.append(f"{path}.params.{key}：阈值映射不能为空")
                continue
            declared.append(key)
            for sub_key, value in block.items():
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    issues.append(
                        f"{path}.params.{key}.{sub_key}：必须是正整数，实际为 {value!r}"
                    )
        if not declared:
            issues.append(
                f"{path}.params.thresholds：频次算子必须声明 thresholds（按日切窗）"
                "或 params.staff_level_thresholds（按级别医师周次数）之一"
            )
        count_kind = str(params.get("count_node_kind", "")).strip()
        if not count_kind:
            issues.append(f"{path}.params.count_node_kind：缺少必填字段")
        elif count_kind not in nodes:
            issues.append(
                f"{path}.params.count_node_kind：指向未登记的制度节点 {count_kind!r}"
            )
        window = str(params.get("window", "")).strip()
        if not window:
            issues.append(f"{path}.params.window：缺少必填字段")

    elif operator == "deadline":
        if not edges:
            issues.append(f"{path}.edges：算子 deadline 至少要声明 1 条依赖边")
        _require_positive_int(params, "max_minutes", f"{path}.params", issues)

    elif operator == "multisign":
        roles = params.get("roles")
        if not isinstance(roles, (list, tuple)) or len(roles) < 2:
            issues.append(f"{path}.params.roles：双签算子必须声明至少 2 个签署角色")
        source_kind = str(params.get("source_node_kind", "")).strip()
        if not source_kind:
            issues.append(f"{path}.params.source_node_kind：缺少必填字段")
        elif source_kind not in nodes:
            issues.append(
                f"{path}.params.source_node_kind：指向未登记的制度节点 {source_kind!r}"
            )
        _check_multisign_aliases(params, path, roles, issues)
        _check_sign_before(params, path, nodes, issues)

    elif operator == "conditional":
        trigger = params.get("trigger_when")
        if not edges:
            issues.append(f"{path}.edges：算子 conditional 至少要声明 1 条依赖边")
        _check_trigger(params.get("exempt_when"), f"{path}.params.exempt_when", context_fields, issues)
        if not isinstance(trigger, Mapping):
            issues.append(f"{path}.params.trigger_when：必须声明触发条件")
        else:
            branches = trigger.get("any_of")
            if not isinstance(branches, (list, tuple)) or not branches:
                # 单分支写法也允许，但条件触发链要用 any_of 把分支显式列出来。
                if "field" in trigger or "event_node_kind" in trigger:
                    branches = [trigger]
                    branch_path_prefix = f"{path}.params.trigger_when"
                else:
                    issues.append(
                        f"{path}.params.trigger_when.any_of：必须声明非空的分支列表"
                    )
                    branches = []
            else:
                branch_path_prefix = f"{path}.params.trigger_when.any_of"
            for index, branch in enumerate(branches):
                branch_path = (
                    f"{branch_path_prefix}[{index}]"
                    if branch_path_prefix.endswith("any_of")
                    else branch_path_prefix
                )
                _check_trigger(branch, branch_path, context_fields, issues, nodes)
                if isinstance(branch, Mapping):
                    _check_branch_rings(
                        branch,
                        f"{branch_path}",
                        edges,
                        params,
                        issues,
                    )

    # 条件组：共用同一个条件字段的多条条款归为一组，缺字段时整组只登记一条。
    group = params.get("condition_group")
    if group is not None:
        if not isinstance(group, str) or not group.strip():
            issues.append(f"{path}.params.condition_group：必须是非空字符串")


def _parse_rules(
    raw: Any,
    nodes: Mapping[str, NodeSpec],
    context_fields: Mapping[str, ContextField],
    issues: List[str],
) -> Tuple[RuleSpec, ...]:
    """解析 ``rules`` 段。"""
    if not isinstance(raw, (list, tuple)) or not raw:
        issues.append("rules：必须是非空的规则列表")
        return ()

    rules: List[RuleSpec] = []
    seen_codes: Dict[str, str] = {}
    for index, item in enumerate(raw):
        path = f"rules[{index}]"
        if not isinstance(item, Mapping):
            issues.append(f"{path}：规则声明必须是映射")
            continue

        rule_code = _require_str(item, "rule_code", path, issues)
        if rule_code and not _RULE_CODE_RE.match(rule_code):
            issues.append(f"{path}.rule_code：必须是 R + 数字形态，实际为 {rule_code!r}")
        if rule_code:
            if rule_code in seen_codes:
                issues.append(
                    f"{path}.rule_code：条款号 {rule_code!r} 与 {seen_codes[rule_code]} 重复"
                )
            else:
                seen_codes[rule_code] = path

        title = _require_str(item, "title", path, issues)
        clause = _require_str(item, "clause", path, issues)
        clause_quote = _require_str(item, "clause_quote", path, issues)

        operator_raw = _require_str(item, "operator", path, issues)
        operator = normalize_operator(operator_raw)
        if operator_raw and operator not in OPERATOR_LABELS:
            issues.append(
                f"{path}.operator：必须是 {', '.join(sorted(OPERATOR_LABELS))} 之一，"
                f"实际为 {operator_raw!r}"
            )
            operator = operator_raw

        applicable = item.get("applicable_depts", ALL_DEPTS)
        if isinstance(applicable, (list, tuple)):
            applicable_depts = ",".join(str(code).strip() for code in applicable)
            if not applicable_depts:
                issues.append(f"{path}.applicable_depts：科室列表不能为空")
        else:
            applicable_depts = str(applicable).strip()
            if not applicable_depts:
                issues.append(f"{path}.applicable_depts：不能为空")

        effective_from = _parse_date(
            item.get("effective_from"), f"{path}.effective_from", issues
        ) or ""
        effective_to = _parse_date(item.get("effective_to"), f"{path}.effective_to", issues)
        if effective_from and effective_to and effective_to <= effective_from:
            issues.append(
                f"{path}.effective_to：必须晚于 effective_from（{effective_from}），"
                f"实际为 {effective_to}"
            )

        edges = _parse_edges(item.get("edges"), path, nodes, issues)

        params = item.get("params") or {}
        if not isinstance(params, Mapping):
            issues.append(f"{path}.params：必须是映射")
            params = {}

        if operator in OPERATOR_LABELS:
            _check_operator_params(
                operator, params, path, edges, nodes, context_fields, issues
            )

        trigger_branches = _parse_trigger_branches(
            params, path, rule_code, nodes, context_fields, issues
        )

        rules.append(
            RuleSpec(
                rule_code=rule_code,
                title=title,
                clause=clause,
                clause_quote=clause_quote,
                operator=operator,
                applicable_depts=applicable_depts,
                effective_from=effective_from,
                effective_to=effective_to,
                edges=edges,
                params=dict(params),
                trigger_branches=trigger_branches,
            )
        )
    return tuple(rules)


def _parse_undecidable(
    raw: Any,
    issues: List[str],
    rule_codes: Mapping[str, str],
) -> Tuple[UndecidableSpec, ...]:
    """解析 ``undecidable`` 段（「判不了」清单）。"""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        issues.append("undecidable：必须是列表")
        return ()

    items: List[UndecidableSpec] = []
    for index, raw_item in enumerate(raw):
        path = f"undecidable[{index}]"
        if not isinstance(raw_item, Mapping):
            issues.append(f"{path}：条目声明必须是映射")
            continue
        rule_code = _require_str(raw_item, "rule_code", path, issues)
        if rule_code and not _RULE_CODE_RE.match(rule_code):
            issues.append(f"{path}.rule_code：必须是 R + 数字形态，实际为 {rule_code!r}")
        if rule_code and rule_code in rule_codes:
            issues.append(
                f"{path}.rule_code：条款号 {rule_code!r} 与 {rule_codes[rule_code]} 重复，"
                "同一条款不能既可判定又不可判定"
            )
        title = _require_str(raw_item, "title", path, issues)
        clause = _require_str(raw_item, "clause", path, issues)
        clause_quote = raw_item.get("clause_quote") or ""
        reason = _require_str(raw_item, "reason", path, issues)
        product_behavior = _require_str(raw_item, "product_behavior", path, issues)
        items.append(
            UndecidableSpec(
                rule_code=rule_code,
                title=title,
                clause=clause,
                clause_quote=str(clause_quote).strip(),
                reason=reason,
                product_behavior=product_behavior,
            )
        )
    return tuple(items)


def validate(raw: Any) -> RuleTable:
    """校验条款表的原始结构并返回结构化对象。

    Args:
        raw: YAML 读出来的原始数据。

    Returns:
        :class:`RuleTable`。

    Raises:
        RuleTableError: 结构不合法，``issues`` 里逐条说明出错字段。
    """
    issues: List[str] = []

    if not isinstance(raw, Mapping):
        raise RuleTableError(["根节点：必须是映射"])

    version = _require_str(raw, "version", "根节点", issues)

    basis_raw = raw.get("basis")
    basis: Dict[str, str] = {}
    if not isinstance(basis_raw, Mapping) or not basis_raw:
        issues.append("basis：必须是非空的依据声明映射")
    else:
        for key in ("title", "doc_number", "source_file"):
            value = _require_str(basis_raw, key, "basis", issues)
            if value:
                basis[key] = value
        # 其余依据字段（发文机关、语料 id 等）原样保留，页面上要显示。
        for key, value in basis_raw.items():
            if str(key) not in basis:
                basis[str(key)] = str(value)

    nodes = _parse_nodes(raw.get("nodes"), issues)
    context_fields = _parse_context_fields(raw.get("context_fields"), issues)
    context_map = {item.field: item for item in context_fields}
    rules = _parse_rules(raw.get("rules"), nodes, context_map, issues)
    rule_codes = {rule.rule_code: f"rules[{index}]" for index, rule in enumerate(rules)}
    undecidable = _parse_undecidable(raw.get("undecidable"), issues, rule_codes)

    if not rules:
        issues.append("rules：至少要有一条可判定规则")

    if issues:
        raise RuleTableError(issues)

    return RuleTable(
        version=version,
        basis=basis,
        nodes=nodes,
        rules=rules,
        undecidable=undecidable,
        context_fields=context_fields,
    )


@dataclass(frozen=True)
class TableIndexEntry:
    """版本索引里登记的一个条款表版本。

    Attributes:
        version: 版本号（如 ``2026.12.01``）。
        file: 版本文件相对索引文件的名字。
        effective_from: 生效日（含）。
        effective_to: 失效日（含）；``None`` 表示仍在生效。
        note: 这一版改了什么，写给质控科看。
    """

    version: str
    file: str
    effective_from: str
    effective_to: Optional[str]
    note: str = ""

    def covers(self, day: date) -> bool:
        """某个日期是否落在这个版本的有效区间内。"""
        start = date.fromisoformat(self.effective_from)
        end = date.fromisoformat(self.effective_to) if self.effective_to else None
        if day < start:
            return False
        return end is None or day <= end


def is_table_index(raw: Any) -> bool:
    """判断一份 YAML 是不是**版本索引**（有 ``versions`` 段）。"""
    return isinstance(raw, Mapping) and "versions" in raw


def read_table_index(
    path: Optional[Path] = None,
) -> Tuple[str, Tuple[TableIndexEntry, ...]]:
    """读条款表版本索引。

    Args:
        path: 索引 YAML 路径，缺省用随包的分发文件。

    Returns:
        ``(当前版本号, 版本登记列表)``。

    Raises:
        FileNotFoundError: 索引文件不存在。
        RuleTableError: 索引结构不合法（逐条指出出错字段）。
    """
    index_path = Path(path) if path else DEFAULT_TABLE_PATH
    if not index_path.exists():
        raise FileNotFoundError(f"条款表版本索引不存在：{index_path}")
    raw = yaml.safe_load(index_path.read_text(encoding="utf-8")) or {}
    if not is_table_index(raw):
        raise RuleTableError(
            [f"{index_path.name}：不是条款表版本索引（缺 versions 段）"]
        )

    issues: List[str] = []
    current = _require_str(raw, "current_version", "版本索引", issues)

    entries: List[TableIndexEntry] = []
    seen: Dict[str, int] = {}
    items = raw.get("versions")
    if not isinstance(items, (list, tuple)) or not items:
        issues.append("versions：必须是非空的版本列表")
    else:
        for index, item in enumerate(items):
            path_text = f"versions[{index}]"
            if not isinstance(item, Mapping):
                issues.append(f"{path_text}：版本登记必须是映射")
                continue
            version = _require_str(item, "version", path_text, issues)
            file_name = _require_str(item, "file", path_text, issues)
            effective_from = (
                _parse_date(
                    item.get("effective_from"),
                    f"{path_text}.effective_from",
                    issues,
                )
                or ""
            )
            effective_to = _parse_date(
                item.get("effective_to"), f"{path_text}.effective_to", issues
            )
            if effective_from and effective_to and effective_to < effective_from:
                issues.append(
                    f"{path_text}.effective_to：必须不早于 effective_from"
                    f"（{effective_from}），实际为 {effective_to}"
                )
            if version:
                if version in seen:
                    issues.append(
                        f"{path_text}.version：版本号 {version!r} 与 "
                        f"versions[{seen[version]}] 重复"
                    )
                else:
                    seen[version] = index
            entries.append(
                TableIndexEntry(
                    version=version,
                    file=file_name,
                    effective_from=effective_from,
                    effective_to=effective_to,
                    note=str(item.get("note", "") or ""),
                )
            )

    if issues:
        raise RuleTableError(issues)

    if not any(entry.version == current for entry in entries):
        raise RuleTableError(
            [
                f"current_version：{current!r} 不在 versions 列表里"
                f"（已登记：{'、'.join(entry.version for entry in entries)}）"
            ]
        )

    return current, tuple(entries)


def load_raw_table(
    path: Optional[Path] = None,
    version: Optional[str] = None,
) -> Dict[str, Any]:
    """读条款表的**原始** YAML。

    文件是版本索引时按版本解析（缺省取 ``current_version`` 指向的那版）；
    文件本身就是条款表时原样返回。

    Args:
        path: 条款表或版本索引的 YAML 路径。
        version: 要取哪个版本；缺省取当前版本。

    Returns:
        条款表的原始映射。

    Raises:
        FileNotFoundError: 文件或版本文件不存在。
        RuleTableError: 索引结构不合法，或版本没登记。
    """
    table_path = Path(path) if path else DEFAULT_TABLE_PATH
    if not table_path.exists():
        raise FileNotFoundError(f"条款表不存在：{table_path}")
    raw = yaml.safe_load(table_path.read_text(encoding="utf-8")) or {}
    if not is_table_index(raw):
        return raw

    current, entries = read_table_index(table_path)
    target = version or current
    entry = next((item for item in entries if item.version == target), None)
    if entry is None:
        raise RuleTableError(
            [
                f"条款表版本索引里没有版本 {target!r}"
                f"（已登记：{'、'.join(item.version for item in entries)}）"
            ]
        )
    version_path = table_path.parent / entry.file
    if not version_path.exists():
        raise FileNotFoundError(f"条款表版本文件不存在：{version_path}")
    version_raw = yaml.safe_load(version_path.read_text(encoding="utf-8")) or {}
    if not isinstance(version_raw, Mapping):
        raise RuleTableError([f"{entry.file}：条款表文件必须是映射"])
    return dict(version_raw)


def load_rule_table(
    path: Optional[Path] = None,
    version: Optional[str] = None,
) -> RuleTable:
    """读取并校验条款表。

    Args:
        path: 条款表 YAML 路径（可以是版本索引，也可以直接是某一版条款表）。
        version: 要读哪个版本；缺省读 ``current_version`` 指向的那版。

    Returns:
        :class:`RuleTable`。

    Raises:
        FileNotFoundError: 文件不存在。
        RuleTableError: 结构不合法（逐条指出出错字段）。
    """
    return validate(load_raw_table(path, version))
