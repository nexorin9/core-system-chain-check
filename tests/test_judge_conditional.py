"""条件触发链算子的验收。

这组测试守五件事（对应 task 17 的五个验收面）：

1. **急会诊 10 分钟触发** —— 急会诊走 10 分钟窗口，不是 24 小时；
2. **普通会诊 24 小时触发** —— 普通会诊走 24 小时窗口，不是 10 分钟；
3. **四级手术触发床旁交班** —— 四级手术 / 急危重患者两条分支都指向同一条
   子链，触发后逐环判定；
4. **急诊豁免不判违规** —— 急诊抢救手术免术前讨论，但**只免「缺术前讨论」**
   这一环；术前讨论与手术医嘱的先后（R1）不受豁免影响，两者都存在时仍判
   时序倒挂；
5. **条件字段缺失整链拒判** —— 条件字段没取到时整条子链拒判，并写明缺哪个
   字段；共用同一条件字段的条款（急 / 普通会诊时限）**整组只登记一条**。

另外守住三条边界纪律：

* **不适用 ≠ 拒判** —— 住院压根没做过会诊，不该因为「会诊紧急度没取到」进
  待人工判定队列；
* **同一子链只判一次** —— 四级手术与急危重患者同时成立时，不产出两遍同样
  的结论；
* **豁免只覆盖它声明的那一环** —— 豁免不是「整条条款都不判」。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, List, Mapping, Optional, Sequence

import pytest

from csqc.judge.context import build_visit_context
from csqc.judge.engine import JudgeEngine
from csqc.judge.reject import REJECT_REASONS
from csqc.judge.verdicts import (
    VERDICT_COMPLIANT,
    VERDICT_MISSING,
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
    when: str,
    *,
    staff: str = "S001",
    amend: bool = False,
    visit: str = "V001",
) -> VisitDocEvent:
    """造一条事件。"""
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code=staff,
        template_code="",
        amend_flag=amend,
        source_ref=f"batch:{doc_id}",
    )


def _ctx(
    events: Sequence[VisitDocEvent],
    *,
    context: Optional[Mapping[str, Any]] = None,
    dept: str = "0703",
    visit: str = "V001",
):
    """造一次住院的判定上下文。"""
    return build_visit_context(
        visit,
        list(events),
        dept_code=dept,
        raw_context=dict(context or {}),
    )


def _verdicts(judgement, rule_code: str) -> List:
    """取某条款的全部结论。"""
    return [item for item in judgement.verdicts if item.rule_code == rule_code]


def _violations(judgement, rule_code: str) -> List:
    """取某条款的违规结论。"""
    return [
        item
        for item in _verdicts(judgement, rule_code)
        if item.verdict in VIOLATION_VERDICTS
    ]


# —— ① 急会诊 10 分钟触发 ——


def test_urgent_consult_uses_ten_minute_window():
    """急会诊：会诊请求发出 30 分钟才到位 → 超期（阈值取分支上的 10 分钟）。"""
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

    # 普通会诊那一条本次不适用（紧急度是 urgent，不是 normal）。
    assert not _verdicts(judgement, "R5"), "急会诊不该按普通会诊 24 小时判"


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
        item.verdict == VERDICT_COMPLIANT for item in _verdicts(judgement, "R4")
    )


# —— ② 普通会诊 24 小时触发 ——


def test_normal_consult_uses_24_hour_window():
    """普通会诊：25 小时才完成 → 超期（阈值取分支上的 1440 分钟）。"""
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

    # 急会诊那一条本次不适用。
    assert not _verdicts(judgement, "R4"), "普通会诊不该按急会诊 10 分钟判"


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
        item.verdict == VERDICT_COMPLIANT for item in _verdicts(judgement, "R5")
    )


def test_consult_threshold_comes_from_the_branch_not_the_rule():
    """两条会诊时限条款的阈值分别写在分支上，不会串。"""
    urgent = TABLE.rule("R4")
    normal = TABLE.rule("R5")

    urgent_minutes = {branch.max_minutes for branch in urgent.trigger_branches}
    normal_minutes = {branch.max_minutes for branch in normal.trigger_branches}

    assert urgent_minutes == {10}
    assert normal_minutes == {1440}


# —— ③ 四级手术触发床旁交班 ——


def test_grade_four_surgery_triggers_bedside_handover():
    """四级手术患者 → 触发床旁交班子链；没记录 → 缺环。"""
    ctx = _ctx(
        [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-15", "surgery_record", "2026-11-23 07:30"),
        ],
        context={"surgery_grade": "4"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R13")
    assert violations, "四级手术没床旁交班没有判成缺环"
    assert violations[0].verdict == VERDICT_MISSING
    assert violations[0].node_kind == "bedside_handover"


def test_critical_patient_flag_triggers_bedside_handover():
    """急危重患者 → 同一条子链，同样判床旁交班缺环。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        context={"critical_patient_flag": "true"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R13")
    assert violations, "急危重患者没床旁交班没有判成缺环"
    assert violations[0].verdict == VERDICT_MISSING


def test_bedside_handover_present_is_compliant():
    """床旁交班记录齐全 → 合规。"""
    ctx = _ctx(
        [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-14", "bedside_handover", "2026-11-23 08:30"),
            _event("DOC-15", "surgery_record", "2026-11-23 07:30"),
        ],
        context={"surgery_grade": "4"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R13")
    assert any(
        item.verdict == VERDICT_COMPLIANT for item in _verdicts(judgement, "R13")
    )


def test_two_branches_on_one_subchain_are_judged_once():
    """四级手术与急危重患者同时成立 → 同一条子链只判一次，不产出两遍结论。"""
    ctx = _ctx(
        [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-15", "surgery_record", "2026-11-23 07:30"),
        ],
        context={"surgery_grade": "4", "critical_patient_flag": "true"},
    )
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _verdicts(judgement, "R13")
    assert len(verdicts) == 1, f"同一子链判出了 {len(verdicts)} 条结论"
    assert verdicts[0].verdict == VERDICT_MISSING
    assert any("同一条子链" in note for note in judgement.notes), (
        "没说明为什么只判了一次"
    )


# —— ④ 急诊豁免不判违规 ——


def test_emergency_exemption_does_not_judge_missing_preop_discussion():
    """急诊抢救手术免术前讨论 → 不判「缺术前讨论」。"""
    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_surgery_flag": "true"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R2"), "急诊豁免被判成了缺术前讨论"
    assert any("命中豁免" in note for note in judgement.notes), (
        "没有说明为什么这条不判"
    )


def test_emergency_exemption_also_covers_time_order():
    """急诊手术：术前讨论与手术医嘱的先后也不判倒挂。

    急诊抢救手术医嘱先开、术前讨论事后补记是抢救流程的常态，把它判成
    时序倒挂就是拿制度凑断点。同一场景的非急诊住院仍判倒挂。
    """
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
            _event("DOC-2", "surgery_record", "2026-11-28 14:00"),
        ],
        context={"emergency_surgery_flag": "true"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R2"), "急诊豁免被判成了缺术前讨论"
    assert not _violations(judgement, "R1"), "急诊手术的先后被判成了时序倒挂"
    assert any("命中豁免" in note for note in judgement.notes), (
        "没有说明为什么这条不判"
    )

    # 同一场景的非急诊住院：照常判时序倒挂。
    normal = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
            _event("DOC-2", "surgery_record", "2026-11-28 14:00"),
        ],
        context={"emergency_surgery_flag": "false"},
    )
    violations = _violations(ENGINE.judge_visit(normal), "R1")
    assert violations, "非急诊住院的时序倒挂没有判出来"
    assert violations[0].verdict == "倒挂"


def test_missing_emergency_flag_still_rejects():
    """急诊豁免标志缺了 → 拒判（不判违规、也不判合规）。"""
    ctx = _ctx([_event("DOC-2", "surgery_record", "2026-11-28 14:00")])
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _verdicts(judgement, "R2")
    assert verdicts and verdicts[0].verdict == VERDICT_REJECTED
    assert "emergency_flag" in verdicts[0].missing_fields
    assert not _violations(judgement, "R2")


# —— ⑤ 条件字段缺失整链拒判 ——


def test_missing_condition_field_rejects_whole_chain():
    """会诊紧急度没取到 → 整条会诊时限链拒判，并写明缺哪个字段。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:30"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = [
        item
        for item in judgement.rejects
        if "consult_urgency" in item.missing_fields
    ]
    assert rejects, "会诊紧急度缺失没有进待人工判定队列"
    assert rejects[0].reason.startswith("因缺少 会诊紧急度 无法判定")
    for item in rejects:
        assert item.rule_code in ("R4", "R5")


def test_condition_group_registers_one_reject_only():
    """急 / 普通会诊共用一个条件字段 → 整组只登记一条待人工判定记录。"""
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:30"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = [
        item
        for item in judgement.rejects
        if "consult_urgency" in item.missing_fields
    ]
    assert len(rejects) == 1, f"同一个缺口登记了 {len(rejects)} 条待人工判定记录"
    assert "R4" in rejects[0].reason and "R5" in rejects[0].reason, (
        "没写清同组哪几条条款一起卡住了"
    )
    assert any("不重复登记" in note for note in judgement.notes)


def test_missing_condition_field_lists_every_missing_branch_field():
    """床旁交班的两条分支字段都缺 → 拒判并把缺的两个字段都列出来。"""
    ctx = _ctx(
        [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-15", "surgery_record", "2026-11-23 07:30"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = [
        item
        for item in judgement.rejects
        if item.rule_code == "R13"
    ]
    assert rejects, "手术分级与急危重标志都缺，没有整链拒判"
    assert set(rejects[0].missing_fields) == {"surgery_level", "critical_patient_flag"}
    assert "因缺少 手术分级、急危重患者标志 无法判定" in rejects[0].reason
    for key in rejects[0].missing_fields:
        assert key in REJECT_REASONS


# —— 边界纪律 ——


def test_no_consult_means_no_urgency_reject():
    """压根没做过会诊 → 不因「会诊紧急度没取到」进待人工判定队列。"""
    ctx = _ctx([_event("DOC-6", "ward_round", "2026-11-23 09:00")])
    judgement = ENGINE.judge_visit(ctx)

    assert not [
        item
        for item in judgement.rejects
        if "consult_urgency" in item.missing_fields
    ], "没会诊的住院被推进了待人工判定队列"


def test_no_handover_record_means_conditional_chain_not_applicable():
    """没有交接班记录 → 床旁交班条款不适用，不拒判。"""
    ctx = _ctx([], context={"surgery_grade": "4"})
    judgement = ENGINE.judge_visit(ctx)

    assert not [
        item for item in judgement.rejects if item.rule_code == "R13"
    ], "没有交接班记录却判了 R13 待人工判定"
    assert any("R13" in note for note in judgement.notes), (
        "没有说明 R13 为什么不适用"
    )


def test_event_trigger_fires_on_visit_events():
    """事件触发：本次住院发生了抢救 → 抢救记录 6 小时时限子链被触发。"""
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
    assert "360 分钟" in violations[0].reason


def test_event_trigger_not_fired_without_the_event():
    """事件触发：本次住院没有抢救 → 抢救时限条款不适用。"""
    ctx = _ctx([_event("DOC-6", "ward_round", "2026-11-23 09:00")])
    judgement = ENGINE.judge_visit(ctx)

    assert not _verdicts(judgement, "R14")
    assert any("R14" in note for note in judgement.notes)


@pytest.mark.parametrize(
    "rule_code,field",
    [
        ("R4", "consult_urgency"),
        ("R5", "consult_urgency"),
        ("R13", "surgery_grade"),
        ("R13", "critical_patient_flag"),
    ],
)
def test_conditional_rules_declare_their_condition_fields(rule_code, field):
    """条件触发链条款都在条款表里声明了条件字段，判定内核不猜。"""
    rule = TABLE.rule(rule_code)
    assert rule is not None
    fields = {branch.field for branch in rule.trigger_branches}
    assert field in fields, f"{rule_code} 没有声明条件字段 {field}"


def test_exemption_field_is_declared_for_the_emergency_exemption():
    """急诊豁免走豁免条件声明（R2 的 exempt_when），不是触发条件。"""
    rule = TABLE.rule("R2")
    assert rule.params["exempt_when"]["field"] == "emergency_surgery_flag"
    # 触发条件是「本次住院实施了手术」这一事件。
    assert [branch.event_node_kind for branch in rule.trigger_branches] == [
        "surgery_record"
    ]


def test_all_conditional_rules_declare_branches():
    """所有走条件触发链的条款都显式声明了分支（不靠默认值）。"""
    conditional = TABLE.rules_by_operator("conditional")
    assert conditional, "条款表里没有条件触发链条款"
    for rule in conditional:
        assert rule.trigger_branches, f"{rule.rule_code} 没有声明触发分支"
        for branch in rule.trigger_branches:
            assert branch.branch_id, f"{rule.rule_code} 有分支没给 branch_id"
            assert branch.label, f"{rule.rule_code} 有分支没给 label"
