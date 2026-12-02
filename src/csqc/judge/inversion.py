"""判定算子：时序倒挂（偏序逆序）。

条款「八、术前讨论制度 · 第 3 条：术前讨论完成后，方可开具手术医嘱」给出一条
依赖边 ``术前讨论 → 手术医嘱``。本算子做的是确定性偏序判定：

* 依赖边两侧的事件都存在、且两侧时间口径可比 → 比较先后；
* 左侧晚于右侧 → 断点（倒挂），并写明依据条款与原文摘录；
* 左侧不晚于右侧 → 合规，不产出断点；
* 任一侧缺失 → **未判定**（不是合规），页面与清单里单列；
* 任一侧是补记 → 只标记「补记」，不判违规（官方文件未规定补记违规性）。

**本算子只管先后，不管有没有。** 「住院手术却查不到术前讨论」是**缺环**，
归 :mod:`csqc.judge.missing` 的可达性算子管；本算子只回答「两边的先后对不对」。
因此当本批数据里**根本没有**某条依赖边的一侧文书时，这条条款在本批**不可观测**，
不产出逐条的「未判定」——那不是这一条住院缺环，而是这批数据没带这类文书。
被跳过的条款记在 ``skipped_rules`` 里，不静默吞掉。

本算子不引入任何模型调用，结论可按事件数据逐条回放。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Set, Tuple

from ..models import Breakpoint, Verdict, VisitDocEvent
from ..rules.table import RuleTable
from .conditional import OperatorOutcome

#: 判定结论词汇（与制度节点状态词汇一致）。
VERDICT_INVERSION = "倒挂"


@dataclass
class JudgeResult:
    """一次判定的结果。

    ``breakpoints`` 是要进断点清单的条目；``undecided`` 与 ``amended`` 是
    **必须与合规区分开**的两类：系统没判，不等于系统判为不违规。
    ``skipped_rules`` 是本批数据覆盖不到的条款，同样不静默吞掉。
    """

    breakpoints: List[Breakpoint] = field(default_factory=list)
    visits_judged: int = 0
    compliant: int = 0
    undecided: List[str] = field(default_factory=list)
    amended: List[str] = field(default_factory=list)
    skipped_rules: List[str] = field(default_factory=list)

    @property
    def undecided_count(self) -> int:
        return len(self.undecided)

    @property
    def amended_count(self) -> int:
        return len(self.amended)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped_rules)


def dedupe_by_node(
    events: List[VisitDocEvent],
) -> Dict[Tuple[str, str], VisitDocEvent]:
    """同一次住院、同一个制度节点多次记录时取首次。

    取首次的依据是事件时间；首次本身是补记的，补记标记随首次记录一起保留，
    后续修订版本不参与判定，但仍在原始事件列表里可回看。
    """
    first: Dict[Tuple[str, str], VisitDocEvent] = {}
    for event in sorted(
        events, key=lambda e: (e.event_time, e.source_ref)
    ):
        key = (event.visit_no, event.node_kind)
        first.setdefault(key, event)
    return first


def rule_node_kinds(rule) -> Set[str]:
    """取一条规则的依赖边涉及的制度节点类型。"""
    kinds: Set[str] = set()
    for edge in rule.edges:
        kinds.add(edge.left_node_kind)
        kinds.add(edge.right_node_kind)
    return kinds


def judge_partial_order(
    events: List[VisitDocEvent],
    table: RuleTable,
) -> JudgeResult:
    """按条款表的偏序依赖边判定时序倒挂。

    Args:
        events: 三条取数适配层产出的一致内部结构。
        table: 条款表。

    Returns:
        :class:`JudgeResult`。
    """
    result = JudgeResult()
    if not events:
        return result

    first_by_node = dedupe_by_node(events)
    by_visit: Dict[str, List[VisitDocEvent]] = {}
    for (visit_no, _node_kind), event in first_by_node.items():
        by_visit.setdefault(visit_no, []).append(event)

    #: 本批数据里出现过的制度节点类型。
    present_kinds: Set[str] = {
        event.node_kind for event in first_by_node.values()
    }

    rules = table.rules_by_operator("partial_order")
    for visit_no, visit_events in sorted(by_visit.items()):
        kinds = {event.node_kind: event for event in visit_events}
        for rule in rules:
            required = rule_node_kinds(rule)
            absent = required - present_kinds
            if absent:
                # 本批数据没带这一侧的文书，这条条款在本批不可观测。
                result.skipped_rules.append(
                    f"{rule.rule_code}：本批无 {', '.join(sorted(absent))} 记录，"
                    "该条款在本批不判定"
                )
                continue

            left = kinds.get(rule.left_node_kind)
            right = kinds.get(rule.right_node_kind)
            if left is None or right is None:
                missing_side = (
                    rule.left_node_kind if left is None else rule.right_node_kind
                )
                result.undecided.append(
                    f"{visit_no}：{rule.rule_code} 缺少 {missing_side} 记录，未判定"
                )
                continue

            if left.amend_flag or right.amend_flag:
                result.amended.append(
                    f"{visit_no}：{rule.rule_code} 依赖边存在补记，只标记不判违规"
                )
                continue

            if left.event_time <= right.event_time:
                result.compliant += 1
                continue

            result.visits_judged += 1
            result.breakpoints.append(
                Breakpoint(
                    visit_no=visit_no,
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    node_kind=left.node_kind,
                    doc_id=left.doc_id,
                    doc_time=left.event_time,
                    expected_time_field=rule.left_time_field,
                    verdict=VERDICT_INVERSION,
                    basis_clause=rule.basis_clause,
                )
            )

    return result


# —— 判定内核用的算子实现 ——
#
# 上面的 :func:`judge_partial_order` 是任务 1 竖切留下的批次级入口，命令行
# 「csqc.cli judge」还在用它，它按**整批**口径决定某条款「本批可不可观测」。
# 下面这个 :func:`evaluate_inversion` 是判定内核里的按住院算子，两者对
# 「同时序倒挂」的判定一致，但口径不同：算子按**单次住院**判，并多三件事
# —— 口径可比性检查、补记单独标记、缺字段进拒判队列。


def evaluate_inversion(
    rule,
    ctx,
    table=None,
    settings=None,
) -> OperatorOutcome:
    """时序倒挂（偏序逆序）判定。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。
        table: 条款表（取节点规范时间语义）。
        settings: 判定引擎设置（本算子用不到，保留以统一算子签名）。

    Returns:
        :class:`~csqc.judge.conditional.OperatorOutcome`。
    """
    from .reject import make_amended, make_reject
    from .timefield import check_edge_comparability
    from .verdicts import VERDICT_INVERSION

    outcome = OperatorOutcome()
    if not rule.edges:
        outcome.note(f"{rule.rule_code}：条款未声明依赖边，本次不判")
        return outcome

    edge = rule.edges[0]
    left = ctx.first(edge.left_node_kind)
    right = ctx.first(edge.right_node_kind)

    if left is None or right is None:
        absent = edge.left_node_kind if left is None else edge.right_node_kind
        outcome.note(
            f"{rule.rule_code}：依赖边一侧（{absent}）未发生，"
            "缺环由缺环条款判定，本次不判先后"
        )
        return outcome

    if left.amend_flag or right.amend_flag:
        outcome.add(
            make_amended(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=edge.left_node_kind,
                doc_id=left.doc_id,
                doc_time=left.event_time,
                expected_time_field=edge.left_time_field,
                detail=f"{rule.rule_code}：依赖边一侧为补记",
            )
        )
        return outcome

    if table is not None:
        check = check_edge_comparability(ctx, edge, left, right, table)
        if not check.comparable:
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=edge.left_node_kind,
                    missing_fields=check.missing_fields,
                    detail=check.reason,
                    doc_id=left.doc_id,
                    doc_time=left.event_time,
                    expected_time_field=edge.left_time_field,
                )
            )
            return outcome

    if left.event_time <= right.event_time:
        outcome.add_compliant(
            rule,
            node_kind=edge.left_node_kind,
            doc_id=left.doc_id,
            doc_time=left.event_time,
            expected_time_field=edge.left_time_field,
            note=f"{rule.rule_code}：先后顺序符合条款要求",
        )
        return outcome

    outcome.add(
        Verdict(
            rule_code=rule.rule_code,
            rule_clause=rule.clause,
            node_kind=edge.left_node_kind,
            verdict=VERDICT_INVERSION,
            basis_clause=rule.basis_clause,
            doc_id=left.doc_id,
            doc_time=left.event_time,
            expected_time_field=edge.left_time_field,
            reason=(
                f"{rule.rule_code}：{edge.left_node_kind} 记录时间 "
                f"{left.event_time:%Y-%m-%d %H:%M} 晚于 "
                f"{edge.right_node_kind} 时间 {right.event_time:%Y-%m-%d %H:%M}，"
                "顺序与条款要求相反"
            ),
        )
    )
    return outcome
