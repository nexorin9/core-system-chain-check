"""时间口径可比性。

「术前讨论记录时间晚于手术医嘱开立时间」这条断点，最容易因**时间口径混用**
被误判：拿文书补录时间去比医嘱执行时间、拿接收时间去比报出时间，比出来的
「倒挂」是口径造成的假象。

所以口径可比性是判定的前置条件，不是判完再解释。四项检查：

1. **单侧口径** —— 依赖边声明的比对字段，必须与该制度节点在条款表里登记的
   规范时间语义一致，也必须与来源事件实际声明的口径一致。条款要求用
   ``doc_time`` 比对、来源却说是 ``discussion_time``，就是不可比，**拒判**，
   不硬比；
2. **两侧合看** —— 两侧时间必须落在**两个不同事件**上（同一份文书上的两个
   时刻不是两个事件的先后）；
3. **语义族** —— 条款声明两侧必须同族时（如「文书记录时刻 对 文书记录
   时刻」），跨族就是口径混用，拒判；
4. **时间精度** —— 只有日期没有时分的时间，不能拿来比同一天内的先后，
   条款要求到分钟的（如抢救记录）更不能。

第 4 项的约定写在下面：只有日期（无时分）的时间以当日 ``00:00:00`` 表示。
这是取数层与文书侧的共同约定，条款表里 ``require_minute_precision`` 的规则
据此判断精度。

**每一条不判都留下说明**：拒判说明写明「因缺少 X 无法判定」或「时间口径
不可比」，页面上直接显示，质控员知道该补哪个字段。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Optional, Tuple

from ..models import VisitDocEvent
from ..rules.schema import (
    ANCHOR_DISTINCT,
    SEMANTIC_GROUP_LABELS,
    SEMANTIC_GROUPS,
    TIME_FIELD_LABELS,
    TIME_FIELDS,
    DependencyEdge,
    RuleTable,
)
from .context import VisitContext


@dataclass(frozen=True)
class TimeFieldCheck:
    """时间口径可比性检查结果。

    Attributes:
        comparable: 两侧时间是否可比。
        reason: 人能读的理由；不可比时写明差在哪。
        missing_fields: 不可比是因为缺哪个字段；口径不一致时为空元组
            （口径不一致不是缺字段，是**来源声明与条款不一致**）。
    """

    comparable: bool
    reason: str = ""
    missing_fields: Tuple[str, ...] = ()


@dataclass(frozen=True)
class EdgeComparability:
    """一条依赖边**两侧合看**的可比性结论。

    单侧口径都过了还不够：两条时间放在一起比，还要看它们锚定在哪个事件、
    是不是同一类时刻、精度够不够。

    Attributes:
        comparable: 两侧时间能否放在一起比。
        reason: 人能读的理由；不可比时写明差在哪。
        missing_fields: 因缺字段而不可比时列出缺哪个字段。
        side: 不可比出在哪一侧：``left`` / ``right`` / ``pair``（两侧合看）。
    """

    comparable: bool
    reason: str = ""
    missing_fields: Tuple[str, ...] = ()
    side: str = "pair"


def semantic_group_of(time_field: str) -> str:
    """取时间口径所属的语义族；未登记时返回空串。

    语义族讲的是「这是哪一类时刻」：文书记录时刻 / 医嘱开立时刻 /
    报告出具时刻 / 接收时刻 / 处置时刻 / 事件发生时刻。
    """
    return SEMANTIC_GROUPS.get(time_field, "")


def group_label(group: str) -> str:
    """取语义族的院内口语标签；未登记时原样返回。"""
    return SEMANTIC_GROUP_LABELS.get(group, group)


def time_field_label(time_field: str) -> str:
    """取时间口径字段的院内口语标签；未登记时原样返回。"""
    return TIME_FIELD_LABELS.get(time_field, time_field)


def node_label(table: RuleTable, node_kind: str) -> str:
    """取制度节点的院内口语标签；条款表未登记时回落到节点键。"""
    node = table.node(node_kind) if table is not None else None
    return node.label if node is not None else node_kind


def resolve_event_time(event: Optional[VisitDocEvent]) -> Optional[datetime]:
    """取事件的可解析时间。

    Args:
        event: 事件；``None`` 返回 ``None``。

    Returns:
        事件时间；不可解析时返回 ``None``。
    """
    if event is None:
        return None
    value = getattr(event, "event_time", None)
    return value if isinstance(value, datetime) else None


def has_minute_precision(value: Optional[datetime]) -> bool:
    """该时间是否精确到分钟。

    只有日期（无时分）的时间以当日 ``00:00:00`` 表示，这种时间**不**精确到
    分钟 —— 真实发生在午夜的记录无法与「只写了日期」区分，宁可拒判让人看，
    也不拿它算分钟级时限或比同一天内的先后。
    """
    if value is None:
        return False
    return value.time() != time(0, 0, 0)


def effective_time_field(
    ctx: VisitContext,
    event: VisitDocEvent,
    node_kind: str,
    table: RuleTable,
) -> str:
    """取事件实际使用的时间口径。

    优先用来源事件自己声明的口径（取数层从现场列名解析出来的），没声明时
    回落到条款表里该制度节点的规范时间语义。

    Args:
        ctx: 判定上下文。
        event: 事件。
        node_kind: 制度节点类型。
        table: 条款表。

    Returns:
        时间口径字段名；节点未登记时返回空串。
    """
    declared = ctx.event_time_fields.get(event.doc_id)
    if declared:
        return declared
    node = table.node(node_kind)
    return node.time_field if node is not None else ""


def check_comparability(
    ctx: VisitContext,
    event: VisitDocEvent,
    node_kind: str,
    expected_field: str,
    table: RuleTable,
) -> TimeFieldCheck:
    """检查某一侧的时间口径能否参与比对。

    Args:
        ctx: 判定上下文。
        event: 该侧事件。
        node_kind: 该侧制度节点类型。
        expected_field: 依赖边声明的期望时间口径。
        table: 条款表。

    Returns:
        :class:`TimeFieldCheck`。
    """
    if expected_field and expected_field not in TIME_FIELDS:
        return TimeFieldCheck(
            comparable=False,
            reason=(
                f"时间口径不可比：条款声明的比对口径 {expected_field} "
                "不在可比口径白名单内"
            ),
        )

    resolved = resolve_event_time(event)
    if resolved is None:
        label = node_label(table, node_kind)
        return TimeFieldCheck(
            comparable=False,
            reason=f"缺少 {label} 的事件时间",
            missing_fields=(f"{label}.{expected_field or 'event_time'}",),
        )

    actual = effective_time_field(ctx, event, node_kind, table)
    if expected_field and actual and actual != expected_field:
        return TimeFieldCheck(
            comparable=False,
            reason=(
                f"时间口径不可比：条款要求用 {expected_field} 比对，"
                f"来源事件声明的是 {actual}，两者不是同一口径，不硬比"
            ),
        )

    return TimeFieldCheck(comparable=True, reason="时间口径可比")


def check_edge_comparability(
    ctx: VisitContext,
    edge: DependencyEdge,
    left_event: VisitDocEvent,
    right_event: VisitDocEvent,
    table: RuleTable,
) -> EdgeComparability:
    """检查一条依赖边**两侧的时间**能不能放在一起比。

    单侧口径都过了还不够：两条时间放在一起比，还要看它们锚定在哪个事件、
    是不是同一类时刻、精度够不够。任何一项不满足都**拒判**，不硬比 ——
    口径造成的假倒挂比漏判更难解释。

    Args:
        ctx: 判定上下文。
        edge: 依赖边声明（含 ``comparable_when`` 可比性条件）。
        left_event: 起点侧事件。
        right_event: 终点侧事件。
        table: 条款表。

    Returns:
        :class:`EdgeComparability`。
    """
    left_check = check_comparability(
        ctx, left_event, edge.left_node_kind, edge.left_time_field, table
    )
    if not left_check.comparable:
        return EdgeComparability(
            comparable=False,
            reason=left_check.reason,
            missing_fields=left_check.missing_fields,
            side="left",
        )

    right_check = check_comparability(
        ctx, right_event, edge.right_node_kind, edge.right_time_field, table
    )
    if not right_check.comparable:
        return EdgeComparability(
            comparable=False,
            reason=right_check.reason,
            missing_fields=right_check.missing_fields,
            side="right",
        )

    spec = edge.comparable_when

    # ① 锚定：两侧必须是两个不同事件，不是同一份文书上的两个时刻。
    if (
        spec.anchor == ANCHOR_DISTINCT
        and left_event.doc_id
        and left_event.doc_id == right_event.doc_id
    ):
        return EdgeComparability(
            comparable=False,
            reason=(
                f"时间口径不可比：依赖边两侧锚定在同一份文书（{left_event.doc_id}）上，"
                "两个时间不是两个事件的先后，不硬比"
            ),
            side="pair",
        )

    # ② 语义族：条款声明两侧必须同族时，跨族就是口径混用。
    left_group = semantic_group_of(edge.left_time_field)
    right_group = semantic_group_of(edge.right_time_field)
    if spec.same_semantic_group and left_group and right_group:
        if left_group != right_group:
            return EdgeComparability(
                comparable=False,
                reason=(
                    f"时间口径不可比：条款要求两侧都是同一类时刻"
                    f"（{group_label(left_group)}），实际是 "
                    f"{group_label(left_group)} 对 {group_label(right_group)}，不硬比"
                ),
                side="pair",
            )

    # ③ 精度：条款要求到分钟时，只写了日期的记录不参与比较。
    if spec.require_minute_precision:
        for side, event, field_name, node_kind in (
            ("left", left_event, edge.left_time_field, edge.left_node_kind),
            ("right", right_event, edge.right_time_field, edge.right_node_kind),
        ):
            if not has_minute_precision(resolve_event_time(event)):
                label = node_label(table, node_kind)
                return EdgeComparability(
                    comparable=False,
                    reason=(
                        f"时间精度不足：{label} 的{time_field_label(field_name)}"
                        "只有日期没有时分，条款要求精确到分钟，无法比较先后"
                    ),
                    missing_fields=(f"{label}.{field_name}",),
                    side=side,
                )

    return EdgeComparability(comparable=True, reason="时间口径可比")
