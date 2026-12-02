"""科室适用范围屏蔽。

条款表里每条规则都声明了适用范围：``*`` 表示全院，或给出科室码列表。不在
适用范围内的住院，本次**不判这条条款**。

还有一层**院内主数据给的科室适用范围**：主数据 ``/api/v1/dept`` 会给出每个
科室适用哪些制度环节（日间手术中心不开展住院病区的术前讨论核查、门诊部不设
住院病区交接班专册…）。主数据没给（取不到、或该科室没登记）时按全院处理，
**不猜**；主数据给了而本条涉及的制度环节不在清单里时，本条对本科室**不适用**。

「不适用」与「适用但合规」是两回事，页面必须分开显示，所以本模块返回的
:class:`ScopeResult` 带一条可直接上屏的理由，而不是静默跳过。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple

from ..rules.schema import RuleSpec
from .context import VisitContext

#: 全院适用。
ALL_DEPTS = "*"


@dataclass(frozen=True)
class ScopeResult:
    """适用范围判定结果。

    Attributes:
        applicable: 本次住院是否在条款适用范围内。
        reason: 人能读的理由；不适用时写明「不在适用范围」。
    """

    applicable: bool
    reason: str


def _dept_list(rule: RuleSpec) -> List[str]:
    """解析条款声明的科室码列表。"""
    raw = (rule.applicable_depts or "").strip()
    if not raw or raw == ALL_DEPTS:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def check_scope(rule: RuleSpec, ctx: VisitContext) -> ScopeResult:
    """判定一次住院是否落在条款的适用范围内。

    Args:
        rule: 条款声明。
        ctx: 本次住院的判定上下文。

    Returns:
        :class:`ScopeResult`。
    """
    depts = _dept_list(rule)
    if not depts:
        return ScopeResult(
            applicable=True,
            reason=f"{rule.rule_code}：适用范围为全院，本次住院适用",
        )

    dept_code = (ctx.dept_code or "").strip()
    if dept_code and dept_code in depts:
        return ScopeResult(
            applicable=True,
            reason=f"{rule.rule_code}：科室 {dept_code} 在适用范围内",
        )

    if not dept_code:
        return ScopeResult(
            applicable=False,
            reason=(
                f"{rule.rule_code}：适用范围限定为 {'、'.join(depts)}，"
                "本次数据没有科室信息，无法判定是否适用，本次不判"
            ),
        )

    return ScopeResult(
        applicable=False,
        reason=(
            f"{rule.rule_code}：科室 {dept_code} 不在适用范围 "
            f"（{'、'.join(depts)}）内，本次不判"
        ),
    )


def rule_node_kinds(rule: RuleSpec) -> Tuple[str, ...]:
    """取一条条款涉及到的制度节点类型。

    依赖边两侧的节点，加上按次 / 按人判的条款的主节点（``count_node_kind``
    / ``source_node_kind``）。去重且保序。

    Args:
        rule: 条款声明。

    Returns:
        制度节点类型元组。
    """
    kinds: List[str] = []
    for edge in rule.edges:
        for kind in (edge.left_node_kind, edge.right_node_kind):
            if kind and kind not in kinds:
                kinds.append(kind)
    for key in ("count_node_kind", "source_node_kind"):
        kind = str(rule.params.get(key, "") or "").strip()
        if kind and kind not in kinds:
            kinds.append(kind)
    return tuple(kinds)


def check_dept_scope(rule: RuleSpec, ctx: VisitContext) -> ScopeResult:
    """按院内主数据的科室适用制度清单判适用范围。

    主数据 ``/api/v1/dept`` 没给该科室的清单时**按全院处理**（不猜）；
    给了而本条涉及的制度环节不在清单里时，本条对本科室不适用——
    日间手术中心不开展住院病区的术前讨论核查、门诊部不设住院病区交接班
    专册，都靠这一层挡住。

    Args:
        rule: 条款声明。
        ctx: 本次住院的判定上下文。

    Returns:
        :class:`ScopeResult`。
    """
    dept_code = (ctx.dept_code or "").strip()
    if not dept_code:
        return ScopeResult(
            applicable=True,
            reason=f"{rule.rule_code}：没有科室信息，按全院处理",
        )

    scope = ctx.dept_scope.get(dept_code)
    if scope is None:
        return ScopeResult(
            applicable=True,
            reason=(
                f"{rule.rule_code}：主数据未登记科室 {dept_code} 的制度适用范围，"
                "按全院处理"
            ),
        )

    covered = rule_node_kinds(rule)
    if covered and not any(kind in scope for kind in covered):
        allowed = "、".join(scope) if scope else "（无）"
        return ScopeResult(
            applicable=False,
            reason=(
                f"{rule.rule_code}：主数据登记科室 {dept_code} 的制度适用范围里"
                f"没有本条涉及的环节（该科室适用：{allowed}），本次不判"
            ),
        )

    return ScopeResult(
        applicable=True,
        reason=f"{rule.rule_code}：科室 {dept_code} 的制度适用范围覆盖本条涉及的环节",
    )
