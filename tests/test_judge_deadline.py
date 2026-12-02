"""时限阈值算子。

时限类判定最容易出的不是「漏判」，而是**判错**：把不该算的差值算成超期，
把该超期的算成没超。质控员拿着一条「超期 30 分钟」去问科室，科室一看时间
根本不是那么回事，这批核查的可信度就没了。

所以时限算子守六件事：

1. **阈值来自条款表** —— 急会诊 10 分钟、普通会诊 24 小时、术者术后 24 小时、
   抢救后 6 小时、死亡病例讨论 1 周，阈值写在条款表里，代码不写死；
2. **分钟级实算** —— 跨自然日、跨月、跨年都按**实际经过的分钟**算，不用
   「天数差 × 1440」粗算。粗算会把跨月的抢救记录误判成超期，也会把跨月的
   死亡病例讨论漏判成没超；
3. **边界是闭区间** —— 正好等于阈值算达标，比阈值多一秒就算超期；
4. **精度不足不判违规** —— 抢救记录只有日期没有时分，进待人工判定队列，
   不进断点清单；
5. **时刻矛盾不判也不放行** —— 记录时间早于触发时刻，系统判不了，进待人工
   判定队列写明矛盾在哪，不判成合规也不判成超期；
6. **缺环不是超期** —— 该记的记录压根没记，是缺环，不是超时。

这组测试逐条把这些边界钉死。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from csqc.judge.context import build_visit_context
from csqc.judge.deadline import (
    MINUTES_PER_DAY,
    deadline_threshold_minutes,
    evaluate_deadline,
    format_duration,
    minutes_between,
)
from csqc.judge.engine import JudgeEngine
from csqc.judge.reject import REJECT_REASONS
from csqc.judge.verdicts import (
    VERDICT_COMPLIANT,
    VERDICT_OVERDUE,
    VERDICT_REJECTED,
    VIOLATION_VERDICTS,
)
from csqc.models import VisitDocEvent
from csqc.rules.schema import load_rule_table

TABLE = load_rule_table()
ENGINE = JudgeEngine(TABLE)


# —— 造数据 ——


def _event(
    doc_id: str,
    node_kind: str,
    when: Any,
    *,
    staff: str = "S001",
    amend: bool = False,
    visit: str = "V001",
) -> VisitDocEvent:
    """造一条事件。

    ``when`` 传 ``"2026-11-23"`` 表示只到日期（时刻 00:00）；传一段解析不了的
    文本表示这条记录的时间没取到。
    """
    if isinstance(when, str):
        parsed: Any = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(when, fmt)
                break
            except ValueError:
                continue
        when = parsed if parsed is not None else when
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=when,
        staff_code=staff,
        template_code="",
        amend_flag=amend,
        source_ref=f"batch:{doc_id}",
    )


def _ctx(
    events: Sequence[VisitDocEvent],
    *,
    context: Optional[Mapping[str, Any]] = None,
    time_fields: Optional[Mapping[str, str]] = None,
    visit: str = "V001",
):
    """造一次住院的判定上下文。"""
    return build_visit_context(
        visit,
        list(events),
        dept_code="0703",
        raw_context=dict(context or {}),
        event_time_fields=dict(time_fields or {}),
    )


def _rule_verdicts(judgement, rule_code: str):
    """取某条款的全部结论。"""
    return [item for item in judgement.verdicts if item.rule_code == rule_code]


def _violations(judgement, rule_code: str):
    """取某条款的违规结论。"""
    return [
        item
        for item in _rule_verdicts(judgement, rule_code)
        if item.verdict in VIOLATION_VERDICTS
    ]


# —— ① 会诊时限：急 10 分钟 / 普通 24 小时 ——


def test_urgent_consult_over_ten_minutes_is_overdue():
    """急会诊 30 分钟才到位 → 超期（阈值 10 分钟）。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:30"),
        ],
        context={"consult_urgency": "urgent"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R4")
    assert violations, "急会诊超 10 分钟没有判成超期"
    assert violations[0].verdict == VERDICT_OVERDUE
    assert "10 分钟" in violations[0].reason, violations[0].reason
    assert "30 分钟" in violations[0].reason, violations[0].reason


def test_urgent_consult_within_ten_minutes_is_compliant():
    """急会诊 5 分钟内到位 → 合规。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:05"),
        ],
        context={"consult_urgency": "urgent"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R4")
    assert any(
        item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R4")
    )


def test_normal_consult_over_24_hours_is_overdue():
    """普通会诊 25 小时才完成 → 超期（阈值 1440 分钟）。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-24 11:00"),
        ],
        context={"consult_urgency": "normal"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R5")
    assert violations, "普通会诊超 24 小时没有判成超期"
    assert violations[0].verdict == VERDICT_OVERDUE
    assert "1440 分钟" in violations[0].reason, violations[0].reason
    # 急会诊那一条本次不适用（紧急度是 normal）。
    assert not _rule_verdicts(judgement, "R4"), "普通会诊不该按急会诊 10 分钟判"


def test_normal_consult_within_24_hours_is_compliant():
    """普通会诊 23 小时内完成 → 合规。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-24 09:00"),
        ],
        context={"consult_urgency": "normal"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R5")
    assert any(
        item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R5")
    )


def test_consult_overdue_carries_both_documents_as_evidence():
    """超期结论要能同时点回起算文书与落笔文书。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:30"),
        ],
        context={"consult_urgency": "urgent"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R4")
    assert violations
    doc_ids = {item.doc_id for item in violations[0].evidence}
    assert doc_ids == {"REQ-1", "DOC-4"}, f"证据没带上两侧文书：{doc_ids}"


# —— ② 死亡病例讨论 1 周 ——


def test_death_discussion_over_one_week_is_overdue():
    """死亡病例讨论超 7 天 → 超期。"""
    ctx = _ctx(
        [
            _event("DOC-17", "death_time", "2026-11-01 10:00"),
            _event("DOC-18", "death_case_discussion", "2026-11-09 10:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R15")
    assert violations, "死亡病例讨论超 1 周没有判成超期"
    assert violations[0].verdict == VERDICT_OVERDUE
    assert "10080 分钟" in violations[0].reason, violations[0].reason
    # 条款原文带「原则上」，限定词要留在说明里。
    assert "原则上" in violations[0].reason, violations[0].reason


def test_death_discussion_within_one_week_is_compliant():
    """死亡病例讨论 7 天内完成 → 合规。"""
    ctx = _ctx(
        [
            _event("DOC-17", "death_time", "2026-11-01 10:00"),
            _event("DOC-18", "death_case_discussion", "2026-11-08 10:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R15")
    assert any(
        item.verdict == VERDICT_COMPLIANT
        for item in _rule_verdicts(judgement, "R15")
    )


def test_death_discussion_exactly_one_week_is_compliant():
    """正好 7 天整算达标 —— 窗口是闭区间。"""
    ctx = _ctx(
        [
            _event("DOC-17", "death_time", "2026-11-01 10:00"),
            _event("DOC-18", "death_case_discussion", "2026-11-08 10:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R15")
    compliant = [
        item
        for item in _rule_verdicts(judgement, "R15")
        if item.verdict == VERDICT_COMPLIANT
    ]
    assert compliant and "10080 分钟" in compliant[0].reason, compliant[0].reason


def test_death_discussion_one_minute_over_is_overdue():
    """超 7 天 1 分钟也要判超期（按整分钟比，不按「天」比）。"""
    ctx = _ctx(
        [
            _event("DOC-17", "death_time", "2026-11-01 10:00"),
            _event("DOC-18", "death_case_discussion", "2026-11-08 10:01"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert _violations(judgement, "R15"), "超 7 天 1 分钟没有判成超期"


# —— ③ 抢救记录 6 小时且到分钟 ——


def test_rescue_record_within_six_hours_is_compliant():
    """抢救后 4 小时记入病历（时间到分钟）→ 合规。"""
    ctx = _ctx(
        [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-23 14:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R14")
    assert any(
        item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R14")
    )


def test_rescue_record_over_six_hours_is_overdue():
    """抢救后 7 小时才记入病历 → 超期。"""
    ctx = _ctx(
        [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-23 17:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R14")
    assert violations, "抢救记录超 6 小时没有判成超期"
    assert violations[0].verdict == VERDICT_OVERDUE
    assert "360 分钟" in violations[0].reason, violations[0].reason


def test_rescue_record_with_date_only_goes_to_pending_human():
    """抢救记录只有日期没有时分 → 精度不足，进待人工判定队列，不判违规。

    条款原文要求「记录时间应具体到分钟」。只有日期时算出来的差值是假的，
    判成超期等于拿一条精度不够的记录去问责。
    """
    ctx = _ctx(
        [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-23"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R14"), "精度不足却判了违规"
    verdicts = _rule_verdicts(judgement, "R14")
    assert verdicts and verdicts[0].verdict == VERDICT_REJECTED
    assert "精度不足" in verdicts[0].reason, verdicts[0].reason
    assert "因缺少" in verdicts[0].reason and "无法判定" in verdicts[0].reason
    assert not any(item.rule_code == "R14" for item in judgement.breakpoints)
    # 进的是「待人工判定」队列，不是断点清单。
    assert any(item.rule_code == "R14" for item in judgement.pending_human)


# —— ④ 跨自然日 / 跨月 / 跨年的分钟级计算 ——


def test_cross_midnight_is_measured_in_real_minutes():
    """跨零点按实际分钟算：23:50 到次日 00:20 是 30 分钟，不是 1 天。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 23:50"),
            _event("DOC-4", "consult_record", "2026-11-24 00:20"),
        ],
        context={"consult_urgency": "urgent"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R4")
    assert violations, "跨零点的急会诊超期没有判出来"
    assert "30 分钟" in violations[0].reason, violations[0].reason


def test_cross_month_rescue_record_is_not_overdue():
    """跨月的抢救记录按实际分钟算 → 合规。

    粗算成「1 天」会把它误判成超 6 小时——这正是「用日期粗算造成误判」的
    典型场景：抢救 1 月 31 日夜里发生，2 月 1 日凌晨记入病历，其实只隔了
    1 小时。
    """
    ctx = _ctx(
        [
            _event("DOC-15", "rescue_event", "2026-01-31 23:30"),
            _event("DOC-16", "rescue_record", "2026-02-01 00:30"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R14"), "跨月的抢救记录被误判成超期"
    assert any(
        item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R14")
    )


def test_cross_month_death_discussion_uses_real_minutes():
    """跨月的死亡病例讨论按实际分钟算 → 超过 7 天 1 小时即超期。

    粗算成「日期差 7 天」会把它漏判成没超——恰好卡在窗口边界上时最容易翻车。
    """
    ctx = _ctx(
        [
            _event("DOC-17", "death_time", "2026-01-30 12:00"),
            _event("DOC-18", "death_case_discussion", "2026-02-06 13:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R15")
    assert violations, "跨月的死亡病例讨论超期被漏判"
    assert "10140 分钟" in _violations(judgement, "R15")[0].reason, (
        _violations(judgement, "R15")[0].reason
    )


def test_cross_year_death_discussion_uses_real_minutes():
    """跨年的死亡病例讨论同样按实际分钟算。"""
    ctx = _ctx(
        [
            _event("DOC-17", "death_time", "2026-12-30 10:00"),
            _event("DOC-18", "death_case_discussion", "2027-01-06 11:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert _violations(judgement, "R15"), "跨年的死亡病例讨论超期被漏判"


# —— ⑤ 窗口边界 ——


def test_exactly_at_threshold_is_compliant():
    """正好等于阈值（10 分钟）算达标。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:10:00"),
        ],
        context={"consult_urgency": "urgent"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R4"), "正好等于阈值被判成了超期"


def test_one_second_over_threshold_is_overdue():
    """比阈值多一秒也要判超期 —— 不按整分钟截断。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:10:01"),
        ],
        context={"consult_urgency": "urgent"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R4")
    assert violations, "超 1 秒没有被判成超期"
    assert "秒" in violations[0].reason, violations[0].reason


# —— ⑥ 时刻矛盾：判不了，也不判合规 ——


def test_time_order_conflict_is_rejected_not_compliant():
    """记录时间早于触发时刻 → 拒判，不判合规也不判超期。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 09:30"),
        ],
        context={"consult_urgency": "urgent"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R4"), "时刻矛盾被判成了违规"
    verdicts = _rule_verdicts(judgement, "R4")
    assert verdicts, "时刻矛盾没有产出任何结论"
    assert verdicts[0].verdict == VERDICT_REJECTED
    assert "矛盾" in verdicts[0].reason, verdicts[0].reason
    assert "因缺少" in verdicts[0].reason and "无法判定" in verdicts[0].reason
    assert "record_time_check" in verdicts[0].missing_fields
    assert "record_time_check" in REJECT_REASONS
    assert not any(item.rule_code == "R4" for item in judgement.breakpoints)


def test_time_order_conflict_is_not_counted_as_compliant():
    """时刻矛盾不占「合规」计数 —— 它是系统没判出来。"""
    ctx = _ctx(
        [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-23 08:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R14")
    assert not [
        item
        for item in _rule_verdicts(judgement, "R14")
        if item.verdict == VERDICT_COMPLIANT
    ], "时刻矛盾被判成了合规"


# —— ⑦ 条款没声明阈值 → 不判 ——


def test_rule_without_threshold_is_not_judged():
    """条款没声明时限阈值 → 不判，不拿 0 分钟当窗口。"""
    rule = next(rule for rule in TABLE.rules if rule.rule_code == "R9")
    stripped = replace(rule, params={k: v for k, v in rule.params.items() if k != "max_minutes"})

    ctx = _ctx(
        [
            _event("DOC-2", "surgery_record", "2026-11-23 10:00"),
            _event("DOC-8", "surgeon_ward_round", "2026-11-24 11:00"),
        ]
    )

    outcome = evaluate_deadline(stripped, ctx, TABLE, None)

    assert not outcome.verdicts, "没有阈值却判出了结论"
    assert outcome.notes, "没有阈值却不留说明"
    assert "未声明时限阈值" in outcome.notes[0], outcome.notes[0]


def test_threshold_helper_rejects_non_positive_values():
    """阈值助手只认正整数分钟数。"""
    rule = next(rule for rule in TABLE.rules if rule.rule_code == "R9")
    assert deadline_threshold_minutes(rule) == 1440
    assert deadline_threshold_minutes(replace(rule, params={})) is None
    assert (
        deadline_threshold_minutes(replace(rule, params={"max_minutes": 0})) is None
    )
    assert (
        deadline_threshold_minutes(replace(rule, params={"max_minutes": -5})) is None
    )


# —— ⑧ 缺环不是超期 ——


def test_missing_rescue_record_is_missing_not_overdue():
    """发生了抢救却没抢救记录 → 缺环，不是超期。"""
    ctx = _ctx([_event("DOC-15", "rescue_event", "2026-11-23 10:00")])
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R14")
    assert violations, "没抢救记录没有判出缺环"
    assert violations[0].verdict == "缺环", violations[0].verdict


def test_missing_death_discussion_is_missing_not_overdue():
    """死亡了却没病例讨论记录 → 缺环，不是超期。"""
    ctx = _ctx([_event("DOC-17", "death_time", "2026-11-01 10:00")])
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R15")
    assert violations, "没病例讨论记录没有判出缺环"
    assert violations[0].verdict == "缺环", violations[0].verdict


def test_rule_not_applicable_when_trigger_never_happened():
    """本次住院没发生抢救 → 条款不适用，不判。"""
    ctx = _ctx([_event("DOC-6", "ward_round", "2026-11-23 09:00")])
    judgement = ENGINE.judge_visit(ctx)

    assert not _rule_verdicts(judgement, "R14"), "没抢救却判了 R14"
    assert any("R14" in note for note in judgement.notes), "不适用不留说明"


# —— ⑨ 补记只标记不判违规 ——


def test_amended_record_is_marked_not_overdue():
    """记录是补记 → 标记「补记」，不判超期。"""
    ctx = _ctx(
        [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-24 17:00", amend=True),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R14"), "补记被判成了超期"
    assert any(item.rule_code == "R14" for item in judgement.amended)


# —— ⑩ 工具函数 ——


def test_minutes_between_counts_real_minutes():
    """分钟差按实际经过的分钟算，跨日跨月跨年都对。"""
    def _dt(text: str) -> datetime:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")

    assert minutes_between(_dt("2026-11-23 10:00:00"), _dt("2026-11-23 10:30:00")) == 30
    # 跨零点：30 分钟，不是 1 天。
    assert minutes_between(_dt("2026-11-23 23:50:00"), _dt("2026-11-24 00:20:00")) == 30
    # 跨月：60 分钟，不是 1 天。
    assert minutes_between(_dt("2026-01-31 23:30:00"), _dt("2026-02-01 00:30:00")) == 60
    # 跨年：7 天 1 小时。
    assert minutes_between(_dt("2026-12-30 10:00:00"), _dt("2027-01-06 11:00:00")) == (
        7 * MINUTES_PER_DAY + 60
    )
    # 时刻倒挂为负。
    assert minutes_between(_dt("2026-11-23 10:00:00"), _dt("2026-11-23 09:00:00")) == -60


def test_format_duration_is_readable():
    """时长写成院内口语，不是裸分钟数。"""
    assert format_duration(30) == "30 分钟"
    assert format_duration(90) == "1 小时 30 分钟"
    assert format_duration(MINUTES_PER_DAY) == "1 天"
    assert format_duration(MINUTES_PER_DAY + 60) == "1 天 1 小时"
    assert format_duration(0) == "0 分钟"


def test_overdue_reason_mentions_both_minutes_and_days():
    """超期说明既给分钟数也给天/小时，质控员不用自己换算。"""
    ctx = _ctx(
        [
            _event("DOC-17", "death_time", "2026-11-01 10:00"),
            _event("DOC-18", "death_case_discussion", "2026-11-09 11:00"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R15")
    assert violations
    reason = violations[0].reason
    assert "11580 分钟" in reason, reason
    assert "8 天 1 小时" in reason, reason
