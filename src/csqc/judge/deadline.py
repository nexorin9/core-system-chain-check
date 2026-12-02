"""时限阈值算子。

条款给的是**窗口**：急会诊 10 分钟、普通会诊 24 小时、术者术后 24 小时内
查房、抢救后 6 小时内记录、死亡病例讨论 1 周内完成。

四类情况要分清，混在一起就会误伤：

* **左侧没发生** —— 本次住院压根没有这个环节，条款不适用，不判；
* **右侧没发生** —— 该记的记录没记，这是**缺环**，不是「超时」；
* **时间精度不足** —— 抢救记录只有日期没有时分，不能按日期粗算判超时，
  判「精度不足」进待人工判定队列；
* **确实超窗** —— 判超期，带上实际超了多少。

时间差按**实际经过的分钟**算：跨自然日、跨月、跨年都算真实分钟，不用
「天数差 × 1440」粗算。23:50 到次日 00:20 是 30 分钟，不是 1 天——粗算会把
一次急会诊超期夸大成 24 小时，也会把一条跨月的抢救记录误判成超期。

窗口边界取**闭区间**：正好等于阈值算达标，比阈值多一秒就算超期。差值比较
用完整 timedelta，不按整分钟截断，免得「超了 59 秒」被当成没超。

两侧时刻互相矛盾时（记录时间早于触发时刻）**不判超期也不判合规**：这种
记录要么是文书时间录错、要么是补录时间串了。判成「合规」等于替科室把账
抹平，判成「超期」等于拿一条数据问题去问责。系统判不了，就进待人工判定
队列，写明两个时刻矛盾在哪里。

阈值本身也有边界：条款没声明时限（``max_minutes`` 缺失或非正数）时**不判**，
而不是拿 0 分钟当窗口——那会把每一次时限条款都判成超期。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional, Tuple

from ..models import EvidenceRef, Verdict
from ..rules.schema import RuleSpec
from .conditional import OperatorOutcome
from .context import VisitContext
from .reject import SOURCE_REJECT_BY_NODE_KIND, make_amended, make_reject
from .timefield import (
    check_edge_comparability,
    has_minute_precision,
    node_label,
    resolve_event_time,
    time_field_label,
)
from .verdicts import VERDICT_OVERDUE

#: 一天的分钟数。窗口换算与耗时口语化都用它，不写裸的 1440。
MINUTES_PER_DAY = 1440


def minutes_between(start: datetime, end: datetime) -> int:
    """两个时刻之间的实际分钟数。

    跨自然日、跨月、跨年都按**实际经过的分钟**算，不用「天数差 × 1440」
    粗算：23:50 到次日 00:20 是 30 分钟，不是 1 天。

    Args:
        start: 起始时刻。
        end: 结束时刻。

    Returns:
        分钟数；``end`` 早于 ``start`` 时为负数。
    """
    delta = end - start
    return int(delta.total_seconds() // 60)


def format_duration(minutes: int) -> str:
    """把分钟数写成院内口语时长。

    页面上质控员看的是「超时 1 天 3 小时」，不是「超时 1620 分钟」。

    Args:
        minutes: 分钟数（负数表示时刻倒挂）。

    Returns:
        形如「1 天 3 小时」「30 分钟」的中文时长。
    """
    total = abs(int(minutes))
    days, rest = divmod(total, MINUTES_PER_DAY)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小时")
    if mins or not parts:
        parts.append(f"{mins} 分钟")
    return " ".join(parts)


def deadline_threshold_minutes(rule: RuleSpec) -> Optional[int]:
    """取条款本次生效的时限阈值（分钟）。

    阈值写在条款级 ``params.max_minutes``；条件分支可以覆盖它（急会诊
    10 分钟 / 普通会诊 24 小时声明的是同一条依赖，靠分支区分）。分支覆盖
    在 :mod:`csqc.judge.conditional` 里以 ``params`` 替换实现，因此这里读
    到的永远是**本次判定实际生效**的阈值。

    Args:
        rule: 条款声明。

    Returns:
        阈值分钟数；条款没声明或声明了非正数时返回 ``None``（此时不判超期）。
    """
    raw = rule.params.get("max_minutes")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw > 0 else None


def _span_text(delta: timedelta) -> str:
    """时长的上屏写法：分钟为主，不足一分钟补秒。"""
    total_seconds = int(abs(delta).total_seconds())
    minutes, seconds = divmod(total_seconds, 60)
    text = f"{minutes} 分钟"
    if seconds:
        text = f"{text} {seconds} 秒"
    return text


def _elapsed_text(delta: timedelta) -> str:
    """耗时的上屏写法：分钟为主，超过一天补上天/小时。"""
    text = _span_text(delta)
    minutes = int(abs(delta).total_seconds()) // 60
    readable = format_duration(minutes)
    if readable != f"{minutes} 分钟":
        text = f"{text}（{readable}）"
    return text


def _evidence_of(*pairs) -> Tuple[EvidenceRef, ...]:
    """把两侧事件做成可回指的证据条目。

    时限结论要能同时点回**触发时刻**那份文书与**落笔**那份文书：只给一份
    的话，质控员看到「超期 30 分钟」却不知道是从哪份文书算起的。
    """
    items = []
    for event, note in pairs:
        if event is None:
            continue
        items.append(
            EvidenceRef(
                doc_id=event.doc_id,
                doc_time=event.event_time,
                staff_code=event.staff_code,
                source_ref=event.source_ref,
                note=note,
            )
        )
    return tuple(items)


def evaluate_deadline(
    rule: RuleSpec,
    ctx: VisitContext,
    table=None,
    settings=None,
) -> OperatorOutcome:
    """时限阈值判定。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。
        table: 条款表（取节点规范时间语义）。

    Returns:
        :class:`OperatorOutcome`。
    """
    outcome = OperatorOutcome()

    max_minutes = deadline_threshold_minutes(rule)
    if max_minutes is None:
        # 条款没声明时限就不判。拿 0 分钟当窗口会把每一次都判成超期。
        outcome.note(f"{rule.rule_code}：条款未声明时限阈值，本次不判")
        return outcome

    require_minute = bool(rule.params.get("require_minute_precision"))
    qualifier = str(rule.params.get("qualifier") or "").strip()

    for edge in rule.edges:
        if edge.relation != "within":
            continue

        left = ctx.first(edge.left_node_kind)
        right = ctx.first(edge.right_node_kind)

        if left is None:
            outcome.note(
                f"{rule.rule_code}：本次住院没有 {edge.left_node_kind} 记录，"
                "时限条款本次不适用"
            )
            continue

        if right is None:
            source_key = SOURCE_REJECT_BY_NODE_KIND.get(edge.right_node_kind)
            if source_key is not None and edge.right_node_kind in ctx.unavailable_sources:
                outcome.add(
                    make_reject(
                        rule_code=rule.rule_code,
                        rule_clause=rule.clause,
                        basis_clause=rule.basis_clause,
                        node_kind=edge.right_node_kind,
                        missing_fields=(source_key,),
                        detail="该环节的事件源未接入院内系统，不是科室漏做",
                        doc_id=left.doc_id,
                        doc_time=left.event_time,
                        expected_time_field=edge.right_time_field,
                    )
                )
                continue
            outcome.add(
                Verdict(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    node_kind=edge.right_node_kind,
                    verdict="缺环",
                    basis_clause=rule.basis_clause,
                    doc_id=left.doc_id,
                    doc_time=left.event_time,
                    expected_time_field=edge.right_time_field,
                    reason=(
                        f"{rule.rule_code}：{edge.left_node_kind} 已发生，"
                        f"但 {edge.right_node_kind} 没有记录（缺环）"
                    ),
                    evidence=_evidence_of(
                        (left, "时限起算的记录"),
                    ),
                )
            )
            continue

        if left.amend_flag or right.amend_flag:
            outcome.add(
                make_amended(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=edge.right_node_kind,
                    doc_id=right.doc_id,
                    doc_time=right.event_time,
                    expected_time_field=edge.right_time_field,
                    detail=f"{rule.rule_code}：依赖环节一侧为补记",
                )
            )
            continue

        edge_check = check_edge_comparability(ctx, edge, left, right, table)
        if not edge_check.comparable:
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=edge.right_node_kind,
                    missing_fields=edge_check.missing_fields,
                    detail=edge_check.reason,
                    doc_id=right.doc_id,
                    doc_time=right.event_time,
                    expected_time_field=edge.right_time_field,
                )
            )
            continue

        # 条款级「到分钟」要求（依赖边已声明时由口径检查先拦下，这里兜底）。
        if require_minute:
            imprecise = _first_imprecise_side(ctx, edge, left, right, table)
            if imprecise is not None:
                label, field_name, side_label = imprecise
                outcome.add(
                    make_reject(
                        rule_code=rule.rule_code,
                        rule_clause=rule.clause,
                        basis_clause=rule.basis_clause,
                        node_kind=edge.right_node_kind,
                        missing_fields=(f"{label}.{field_name}",),
                        detail=(
                            f"条款要求时间到分钟，{side_label}的"
                            f"{time_field_label(field_name)}只有日期没有时分，"
                            "精度不足"
                        ),
                        doc_id=right.doc_id,
                        doc_time=right.event_time,
                        expected_time_field=edge.right_time_field,
                    )
                )
                continue

        start = resolve_event_time(left)
        end = resolve_event_time(right)
        if start is None or end is None:
            # 口径检查已经拦过「时间取不到」；到这里还不成立说明取数层给了
            # 意料之外的值，不硬算。
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=edge.right_node_kind,
                    missing_fields=("missing_field",),
                    detail="记录时间取不到，无法计算时限",
                    doc_id=right.doc_id,
                    expected_time_field=edge.right_time_field,
                )
            )
            continue

        elapsed = minutes_between(start, end)
        delta = end - start

        # 时刻矛盾：记录时间早于触发时刻。判不了，也不判合规。
        if elapsed < 0:
            left_label = node_label(table, edge.left_node_kind)
            right_label = node_label(table, edge.right_node_kind)
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=edge.right_node_kind,
                    missing_fields=("record_time_check",),
                    detail=(
                        f"{right_label} 的记录时间 {end:%Y-%m-%d %H:%M} 早于"
                        f"{left_label} 的 {start:%Y-%m-%d %H:%M}，"
                        f"两个时刻相差 {_span_text(delta)}，矛盾，"
                        "无法按时限判定，请人工核对文书时间"
                    ),
                    doc_id=right.doc_id,
                    doc_time=right.event_time,
                    expected_time_field=edge.right_time_field,
                )
            )
            continue

        limit = timedelta(minutes=max_minutes)
        if delta > limit:
            outcome.add(
                Verdict(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    node_kind=edge.right_node_kind,
                    verdict=VERDICT_OVERDUE,
                    basis_clause=rule.basis_clause,
                    doc_id=right.doc_id,
                    doc_time=right.event_time,
                    expected_time_field=edge.right_time_field,
                    reason=(
                        f"{rule.rule_code}：超出条款规定时限 "
                        f"{max_minutes} 分钟，实际 {_elapsed_text(delta)}"
                        + (f"（条款带「{qualifier}」限定词）" if qualifier else "")
                    ),
                    evidence=_evidence_of(
                        (left, "时限起算的记录"),
                        (right, "落笔的记录"),
                    ),
                )
            )
            continue

        outcome.add_compliant(
            rule,
            node_kind=edge.right_node_kind,
            doc_id=right.doc_id,
            doc_time=right.event_time,
            expected_time_field=edge.right_time_field,
            note=(
                f"{rule.rule_code}：实际耗时 {_elapsed_text(delta)}，"
                f"未超过 {max_minutes} 分钟"
            ),
            evidence=_evidence_of(
                (left, "时限起算的记录"),
                (right, "落笔的记录"),
            ),
        )

    return outcome


def _first_imprecise_side(ctx, edge, left, right, table):
    """找出时间精度不足的一侧。

    Returns:
        ``(节点标签, 时间口径字段, 侧标签)``；两侧都到分钟时返回 ``None``。
    """
    for event, field_name, node_kind in (
        (left, edge.left_time_field, edge.left_node_kind),
        (right, edge.right_time_field, edge.right_node_kind),
    ):
        if not has_minute_precision(resolve_event_time(event)):
            label = node_label(table, node_kind)
            side = "起算侧" if event is left else "落笔侧"
            return label, field_name, side
    return None
