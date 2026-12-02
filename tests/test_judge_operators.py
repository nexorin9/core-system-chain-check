"""判定内核的验收。

这组测试守三件事：

1. **R1–R15 每条可判定条款各 1 正例 1 负例**（共 30 例）—— 条款表里声明的
   每一条都要能被算子真正判出来，正例要出违规结论，负例要判合规；
2. **边界与异常不误伤** —— 合法补记不被判倒挂、急诊豁免不判违规、缺字段进
   拒判队列而不是判合规、时间口径不可比时不判；
3. **共因聚类与参考实现逐分量对齐** —— 断点共因图上的连通分量与参考实现
   （``transforms/largest_connected_components.py``）出来的结果一致。

「判合规」在这里是**一条结论**，不是「没有结论」：页面上质控员要看到
「这条查过了、过了」。因此负例断言的是「该条款既没有违规结论、也有合规结论」。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, List, Mapping, Optional, Sequence

import networkx
import pytest

from csqc.graph.placement import (
    BY_SECTION_TITLE,
    PLACED,
    UNCERTAIN,
    PlacementResult,
)
from csqc.judge.cluster import (
    CommonCauseKey,
    build_common_cause_graph,
    cluster_breakpoints,
    largest_connected_components,
)
from csqc.judge.context import Signer, build_visit_context
from csqc.judge.engine import JudgeEngine, build_contexts
from csqc.judge.frequency import WorkCalendar
from csqc.judge.reject import REJECT_REASONS
from csqc.judge.verdicts import (
    VERDICT_AMENDED,
    VERDICT_COMPLIANT,
    VERDICT_REJECTED,
    VIOLATION_VERDICTS,
)
from csqc.models import Breakpoint, VisitDocEvent
from csqc.rules.schema import (
    DEFAULT_TABLE_PATH,
    load_raw_table,
    load_rule_table,
    validate,
)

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
    signers: Optional[Mapping[str, Sequence[Signer]]] = None,
    time_fields: Optional[Mapping[str, str]] = None,
    placements: Optional[Mapping[str, PlacementResult]] = None,
    unavailable: Sequence[str] = (),
    dept: str = "0703",
    visit: str = "V001",
):
    """造一次住院的判定上下文。"""
    return build_visit_context(
        visit,
        list(events),
        dept_code=dept,
        raw_context=dict(context or {}),
        placements=dict(placements or {}),
        signers={key: list(value) for key, value in (signers or {}).items()},
        event_time_fields=dict(time_fields or {}),
        unavailable_sources=tuple(unavailable),
    )


def _rule_verdicts(judgement, rule_code: str) -> List:
    """取某条款的全部结论。"""
    return [item for item in judgement.verdicts if item.rule_code == rule_code]


def _engine_without_calendar() -> JudgeEngine:
    """造一个取不到院内日历的判定引擎。

    产品随附 ``rules/calendar.yaml``，日历日常是有的；「日历取不到」这一支
    （文件缺失、读不出来、格式不合法）要用指向不存在文件的条款表才触发得到。
    """
    raw = load_raw_table(DEFAULT_TABLE_PATH)
    for rule in raw["rules"]:
        if rule["rule_code"] in ("R7", "R8"):
            rule["params"]["calendar_path"] = "rules/__no_such_calendar__.yaml"
    return JudgeEngine(validate(raw))


def _violations(judgement, rule_code: str) -> List:
    """取某条款的违规结论。"""
    return [
        item
        for item in _rule_verdicts(judgement, rule_code)
        if item.verdict in VIOLATION_VERDICTS
    ]


# —— R1–R15：每条一条正例、一条负例 ——

CASES = [
    # R1 术前讨论 → 手术医嘱
    {
        "id": "R1-术前讨论晚于手术医嘱",
        "rule": "R1",
        "expect": "倒挂",
        "events": [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        ],
    },
    {
        "id": "R1-术前讨论早于手术医嘱",
        "rule": "R1",
        "expect": "合规",
        "events": [
            _event("ORD-1", "surgery_order", "2026-11-28 09:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
        ],
    },
    # R2 住院手术须有术前讨论
    {
        "id": "R2-住院手术没有术前讨论",
        "rule": "R2",
        "expect": "缺环",
        "events": [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        "context": {"emergency_flag": False},
    },
    {
        "id": "R2-住院手术有术前讨论",
        "rule": "R2",
        "expect": "合规",
        "events": [
            _event("DOC-2", "surgery_record", "2026-11-28 14:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        ],
        "context": {"emergency_flag": False},
    },
    # R3 知情同意签署在术前讨论之后
    {
        "id": "R3-知情同意早于术前讨论",
        "rule": "R3",
        "expect": "倒挂",
        "events": [
            _event("DOC-1", "preop_discussion", "2026-11-28 10:00"),
            _event("DOC-3", "informed_consent", "2026-11-28 09:00"),
        ],
    },
    {
        "id": "R3-知情同意晚于术前讨论",
        "rule": "R3",
        "expect": "合规",
        "events": [
            _event("DOC-1", "preop_discussion", "2026-11-28 09:00"),
            _event("DOC-3", "informed_consent", "2026-11-28 10:00"),
        ],
    },
    # R4 急会诊 10 分钟
    {
        "id": "R4-急会诊超10分钟",
        "rule": "R4",
        "expect": "超期",
        "events": [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:30"),
        ],
        "context": {"consult_urgency": "urgent"},
    },
    {
        "id": "R4-急会诊10分钟内到位",
        "rule": "R4",
        "expect": "合规",
        "events": [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:05"),
        ],
        "context": {"consult_urgency": "urgent"},
    },
    # R5 普通会诊 24 小时
    {
        "id": "R5-普通会诊超24小时",
        "rule": "R5",
        "expect": "超期",
        "events": [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-24 11:00"),
        ],
        "context": {"consult_urgency": "normal"},
    },
    {
        "id": "R5-普通会诊24小时内完成",
        "rule": "R5",
        "expect": "合规",
        "events": [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-24 09:00"),
        ],
        "context": {"consult_urgency": "normal"},
    },
    # R6 会诊意见处置记入病程
    {
        "id": "R6-会诊意见未记入病程",
        "rule": "R6",
        "expect": "缺环",
        "events": [_event("DOC-4", "consult_record", "2026-11-23 11:00")],
    },
    {
        "id": "R6-会诊意见已记入病程",
        "rule": "R6",
        "expect": "合规",
        "events": [
            _event("DOC-4", "consult_record", "2026-11-23 11:00"),
            _event("DOC-5", "consult_opinion_treatment", "2026-11-23 12:00"),
        ],
    },
    # R7 查房频次（按日切窗）
    {
        "id": "R7-工作日查房少于2次",
        "rule": "R7",
        "expect": "频次不足",
        "events": [_event("DOC-6", "ward_round", "2026-11-23 09:00")],
        "context": {
            "in_date": "2026-11-23",
            "out_date": "2026-11-23",
            "is_working_day": True,
        },
    },
    {
        "id": "R7-工作日查房满2次",
        "rule": "R7",
        "expect": "合规",
        "events": [
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
            _event("DOC-7", "ward_round", "2026-11-23 16:00"),
        ],
        "context": {
            "in_date": "2026-11-23",
            "out_date": "2026-11-23",
            "is_working_day": True,
        },
    },
    # R8 级别医师每周查房次数
    {
        "id": "R8-最高级别医师周查房不足2次",
        "rule": "R8",
        "expect": "频次不足",
        "events": [
            _event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S100"),
        ],
        "context": {
            "in_date": "2026-11-23",
            "out_date": "2026-11-23",
            "is_working_day": False,
            "staff_levels": {"S100": "chief"},
        },
    },
    {
        "id": "R8-最高级别医师周查房满2次",
        "rule": "R8",
        "expect": "合规",
        "events": [
            _event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S100"),
            _event("DOC-7", "ward_round", "2026-11-24 09:00", staff="S100"),
        ],
        "context": {
            "in_date": "2026-11-23",
            "out_date": "2026-11-24",
            "is_working_day": False,
            "staff_levels": {"S100": "chief"},
        },
    },
    # R9 术者术后 24 小时内查房
    {
        "id": "R9-术者术后查房超24小时",
        "rule": "R9",
        "expect": "超期",
        "events": [
            _event("DOC-2", "surgery_record", "2026-11-23 10:00"),
            _event("DOC-8", "surgeon_ward_round", "2026-11-24 11:00"),
        ],
    },
    {
        "id": "R9-术者术后24小时内查房",
        "rule": "R9",
        "expect": "合规",
        "events": [
            _event("DOC-2", "surgery_record", "2026-11-23 10:00"),
            _event("DOC-8", "surgeon_ward_round", "2026-11-24 08:00"),
        ],
    },
    # R10 危急值报出前双人核对签字
    {
        "id": "R10-危急值只签一人",
        "rule": "R10",
        "expect": "缺签",
        "events": [_event("LAB-1", "critical_value_report", "2026-11-23 10:05")],
        "signers": {"LAB-1": [Signer("S001", "核对人")]},
        "context": {"night_or_emergency": False},
    },
    {
        "id": "R10-危急值双人核对签字齐全",
        "rule": "R10",
        "expect": "合规",
        "events": [_event("LAB-1", "critical_value_report", "2026-11-23 10:05")],
        "signers": {
            "LAB-1": [Signer("S001", "核对人"), Signer("S002", "报告人")],
        },
        "context": {"night_or_emergency": False},
    },
    # R11 危急值接收后复读 / 通知医师 / 处置记录
    {
        "id": "R11-危急值缺通知医师记录",
        "rule": "R11",
        "expect": "缺环",
        "events": [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-10", "critical_value_receive", "2026-11-23 10:06"),
            _event("DOC-11", "critical_value_handle", "2026-11-23 10:20"),
        ],
    },
    {
        "id": "R11-危急值三环齐全",
        "rule": "R11",
        "expect": "合规",
        "events": [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-10", "critical_value_check", "2026-11-23 10:06"),
            _event("DOC-12", "critical_value_notify", "2026-11-23 10:08"),
            _event("DOC-11", "critical_value_handle", "2026-11-23 10:20"),
        ],
    },
    # R12 交接班双签
    {
        "id": "R12-交接班只签交班人",
        "rule": "R12",
        "expect": "缺签",
        "events": [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        "signers": {"DOC-13": [Signer("S001", "交班人")]},
    },
    {
        "id": "R12-交接班双签齐全",
        "rule": "R12",
        "expect": "合规",
        "events": [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        "signers": {
            "DOC-13": [Signer("S001", "交班人"), Signer("S002", "接班人")],
        },
    },
    # R13 四级手术 / 急危重患者床旁交班
    {
        "id": "R13-四级手术未床旁交班",
        "rule": "R13",
        "expect": "缺环",
        "events": [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-15", "surgery_record", "2026-11-23 07:30"),
        ],
        "context": {"surgery_level": 4},
    },
    {
        "id": "R13-四级手术已床旁交班",
        "rule": "R13",
        "expect": "合规",
        "events": [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-14", "bedside_handover", "2026-11-23 08:30"),
            _event("DOC-15", "surgery_record", "2026-11-23 07:30"),
        ],
        "context": {"surgery_level": 4},
    },
    # R14 抢救记录 6 小时内且到分钟
    {
        "id": "R14-抢救记录超6小时",
        "rule": "R14",
        "expect": "超期",
        "events": [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-23 17:00"),
        ],
    },
    {
        "id": "R14-抢救记录6小时内且到分钟",
        "rule": "R14",
        "expect": "合规",
        "events": [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-23 14:00"),
        ],
    },
    # R15 死亡病例讨论 1 周内完成
    {
        "id": "R15-死亡病例讨论超1周",
        "rule": "R15",
        "expect": "超期",
        "events": [
            _event("DOC-17", "death_time", "2026-11-01 10:00"),
            _event("DOC-18", "death_case_discussion", "2026-11-09 10:00"),
        ],
    },
    {
        "id": "R15-死亡病例讨论1周内完成",
        "rule": "R15",
        "expect": "合规",
        "events": [
            _event("DOC-17", "death_time", "2026-11-01 10:00"),
            _event("DOC-18", "death_case_discussion", "2026-11-08 10:00"),
        ],
    },
]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_each_rule_has_one_positive_and_one_negative_case(case):
    """R1–R15 每条条款各 1 正例 1 负例，结论都对得上。"""
    ctx = _ctx(
        case["events"],
        context=case.get("context"),
        signers=case.get("signers"),
    )
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _rule_verdicts(judgement, case["rule"])
    assert verdicts, f"{case['rule']}（{case['id']}）没有产出任何结论"

    violations = [item for item in verdicts if item.verdict in VIOLATION_VERDICTS]
    if case["expect"] == "合规":
        assert not violations, (
            f"{case['rule']}（{case['id']}）本该合规，却判出违规："
            f"{[item.verdict for item in violations]}"
        )
        assert any(item.verdict == VERDICT_COMPLIANT for item in verdicts), (
            f"{case['rule']}（{case['id']}）既没判违规也没有合规结论"
        )
    else:
        assert violations, f"{case['rule']}（{case['id']}）本该判 {case['expect']}，却没产出违规结论"
        assert violations[0].verdict == case["expect"], (
            f"{case['rule']}（{case['id']}）结论是 {violations[0].verdict}，"
            f"期望 {case['expect']}"
        )


def test_every_decidable_rule_is_covered_by_the_case_table():
    """条款表里 15 条可判定条款，案例表一条不落。"""
    covered = {case["rule"] for case in CASES}
    assert covered == {rule.rule_code for rule in TABLE.rules}
    for rule_code in covered:
        rule_cases = [case for case in CASES if case["rule"] == rule_code]
        assert len(rule_cases) == 2, f"{rule_code} 的案例不是正负各一条"
        expects = {case["expect"] for case in rule_cases}
        assert VERDICT_COMPLIANT in expects and len(expects) == 2, (
            f"{rule_code} 的正负例没分开"
        )


# —— 边界与异常 ——


def test_amended_record_is_not_judged_as_inversion():
    """合法补记不被判倒挂。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30", amend=True),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R1"), "补记被判成了倒挂"
    verdicts = _rule_verdicts(judgement, "R1")
    assert verdicts and verdicts[0].verdict == VERDICT_AMENDED
    assert judgement.amended, "补记没有进补记标记清单"
    assert not any(item.rule_code == "R1" for item in judgement.breakpoints)


def test_emergency_exemption_does_not_produce_violation():
    """急诊豁免不判违规。"""
    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_flag": True},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R2"), "急诊豁免被判成了缺环"
    assert any("命中豁免" in note for note in judgement.notes), (
        "没有说明为什么这条不判"
    )


def test_missing_exemption_flag_goes_to_reject_queue_not_compliant():
    """缺字段进拒判队列而不是判合规。"""
    ctx = _ctx([_event("DOC-2", "surgery_record", "2026-11-28 14:00")])
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _rule_verdicts(judgement, "R2")
    assert verdicts, "R2 没有产出结论"
    assert verdicts[0].verdict == VERDICT_REJECTED, (
        f"缺豁免标志却判成了 {verdicts[0].verdict}"
    )
    assert "因缺少 急诊手术豁免标志 无法判定" in verdicts[0].reason
    assert "emergency_flag" in verdicts[0].missing_fields
    assert not _violations(judgement, "R2")
    assert not any(item.rule_code == "R2" for item in judgement.breakpoints)


def test_incomparable_time_fields_are_not_judged():
    """时间口径不可比时不判。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        ],
        time_fields={"DOC-1": "discussion_time"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R1"), "口径不可比却判了倒挂"
    verdicts = _rule_verdicts(judgement, "R1")
    assert verdicts and verdicts[0].verdict == VERDICT_REJECTED
    assert "时间口径不可比" in verdicts[0].reason


def test_same_person_signing_twice_is_not_a_double_sign():
    """同一人签两次不算双签。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={"DOC-13": [Signer("S001", "交班人"), Signer("S001", "接班人")]},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R12")
    assert violations and violations[0].verdict == "缺签"
    assert "同一人签两次" in violations[0].reason


def test_missing_signature_source_is_rejected_not_violation():
    """签名字段来源缺失 → 拒判，不判缺签。"""
    ctx = _ctx([_event("DOC-13", "handover_record", "2026-11-23 08:00")])
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12")
    verdicts = _rule_verdicts(judgement, "R12")
    assert verdicts and verdicts[0].verdict == VERDICT_REJECTED
    assert "signature_source" in verdicts[0].missing_fields


def test_unavailable_event_source_is_rejected_not_missing_ring():
    """事件源不可用 ≠ 缺环。"""
    ctx = _ctx(
        [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-10", "critical_value_receive", "2026-11-23 10:06"),
            _event("DOC-11", "critical_value_handle", "2026-11-23 10:20"),
        ],
        unavailable=("critical_value_notify",),
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = [
        item
        for item in _rule_verdicts(judgement, "R11")
        if item.verdict == VERDICT_REJECTED
    ]
    assert rejects, "事件源不可用没有进拒判队列"
    assert "critical_notify_source" in rejects[0].missing_fields
    assert not _violations(judgement, "R11"), "事件源不可用被判成了缺环"


def test_uncertain_placement_goes_to_reject_queue():
    """归位不确定 → 拒判，不猜。"""
    placement = PlacementResult(
        node_kind="",
        status=UNCERTAIN,
        matched_by=BY_SECTION_TITLE,
        basis="段落标题「术前讨论及查房记录」同时命中 术前讨论记录、查房记录，归位不确定，需人工指定，不自动归位",
        candidates=("preop_discussion", "ward_round"),
    )
    ctx = _ctx(
        [_event("DOC-1", "preop_discussion", "2026-11-28 09:30")],
        placements={"DOC-1": placement},
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = [
        item for item in judgement.rejects if "placement_ambiguous" in item.missing_fields
    ]
    assert rejects, "归位不确定没有进拒判队列"
    assert "因缺少 归位不确定 无法判定" in rejects[0].reason
    assert "需人工指定" in rejects[0].reason


def test_placed_placement_is_not_rejected():
    """归位唯一时不产生拒判。"""
    placement = PlacementResult(
        node_kind="preop_discussion",
        status=PLACED,
        matched_by=BY_SECTION_TITLE,
        basis="段落标题「术前讨论记录」",
        candidates=("preop_discussion",),
    )
    ctx = _ctx(
        [_event("DOC-1", "preop_discussion", "2026-11-28 09:30")],
        placements={"DOC-1": placement},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not [
        item for item in judgement.rejects if "placement_ambiguous" in item.missing_fields
    ]


def test_ambiguous_node_is_not_auto_adopted_by_its_rule():
    """候选文书无法唯一确定时，**不自动采信**任何一份，相关条款一律拒判。

    现场场景：同一住院里两份文书都像术前讨论记录（一份是本次手术的，
    一份是三个月前另一台手术的），两份都没有手术关联字段。拿最早那份去
    判「术前讨论晚于手术医嘱」是**猜**——系统只能把这一环交人工挑。
    """
    ctx = _ctx(
        [
            _event("DOC-1", "preop_discussion", "2026-11-28 09:20"),
            _event("DOC-2", "preop_discussion", "2026-11-28 10:05"),
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
        ],
        context={"ambiguous_node_kinds": "preop_discussion"},
    )
    judgement = ENGINE.judge_visit(ctx)

    # 既不判倒挂，也不判合规，更不判缺环——这一环定不下来。
    assert not _violations(judgement, "R1"), "归位不确定的环节被判成了违规"
    rejects = [
        item
        for item in judgement.rejects
        if item.rule_code == "R1" and "placement_ambiguous" in item.missing_fields
    ]
    assert rejects, "归位不确定的环节应当进待人工判定队列"
    assert "需人工指定" in rejects[0].reason
    assert "不自动采信" in rejects[0].reason


def test_ambiguous_node_does_not_affect_other_rules():
    """归位不确定只影响涉及该环节的条款，别的一条不动。"""
    ctx = _ctx(
        [
            _event("DOC-1", "preop_discussion", "2026-11-28 09:20"),
            _event("DOC-2", "preop_discussion", "2026-11-28 10:05"),
            _event("HANDOVER-1", "handover_record", "2026-11-28 07:50"),
        ],
        context={"ambiguous_node_kinds": "preop_discussion"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert _violations(judgement, "R1") == []
    # 涉及其它环节的条款（术前讨论 → 知情同意）同样受牵连，一样进拒判队列；
    # 与术前讨论无关的条款（R12 交接班双签）不该被波及。
    assert [
        item
        for item in judgement.rejects
        if item.rule_code == "R3" and "placement_ambiguous" in item.missing_fields
    ], "牵涉该环节的 R3 应当一并拒判"
    others = [
        item
        for item in judgement.rejects
        if item.rule_code == "R12" and "placement_ambiguous" in item.missing_fields
    ]
    assert not others, "归位不确定波及了无关条款"


# —— 拒判队列的七类判不了分支 ——


def test_reject_queue_covers_all_seven_kinds():
    """七类判不了分支都能进拒判队列，且都写明缺什么。"""
    seen = set()

    # ① 急诊豁免标志
    ctx = _ctx([_event("DOC-2", "surgery_record", "2026-11-28 14:00")])
    seen |= {key for item in ENGINE.judge_visit(ctx).rejects for key in item.missing_fields}

    # ② 会诊紧急度
    ctx = _ctx(
        [
            _event("REQ-1", "consult_request", "2026-11-23 10:00"),
            _event("DOC-4", "consult_record", "2026-11-23 10:30"),
        ]
    )
    seen |= {key for item in ENGINE.judge_visit(ctx).rejects for key in item.missing_fields}

    # ③ 院内日历或医师级别
    # 产品随附了院内工作日历（rules/calendar.yaml），「日历取不到」这一支要用
    # 指向不存在文件的条款表才触发得到；医师级别缺失则走同一支。
    no_calendar_engine = _engine_without_calendar()
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    seen |= {
        key
        for item in no_calendar_engine.judge_visit(ctx).rejects
        for key in item.missing_fields
    }

    # ④ 危急值通知医师事件源
    ctx = _ctx(
        [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-10", "critical_value_receive", "2026-11-23 10:06"),
            _event("DOC-11", "critical_value_handle", "2026-11-23 10:20"),
        ],
        unavailable=("critical_value_notify",),
    )
    seen |= {key for item in ENGINE.judge_visit(ctx).rejects for key in item.missing_fields}

    # ⑤ 手术分级
    ctx = _ctx([_event("DOC-13", "handover_record", "2026-11-23 08:00")])
    seen |= {key for item in ENGINE.judge_visit(ctx).rejects for key in item.missing_fields}

    # ⑥ 归位不确定
    placement = PlacementResult(
        node_kind="",
        status=UNCERTAIN,
        matched_by=BY_SECTION_TITLE,
        basis="归位不确定",
        candidates=("preop_discussion", "ward_round"),
    )
    ctx = _ctx(
        [_event("DOC-1", "preop_discussion", "2026-11-28 09:30")],
        placements={"DOC-1": placement},
    )
    seen |= {key for item in ENGINE.judge_visit(ctx).rejects for key in item.missing_fields}

    # ⑦ 字段缺失（缺入院日期）
    ctx = _ctx([_event("DOC-6", "ward_round", "2026-11-23 09:00")])
    seen |= {key for item in ENGINE.judge_visit(ctx).rejects for key in item.missing_fields}

    expected = {
        "emergency_flag",
        "consult_urgency",
        "calendar",
        "staff_level",
        "critical_notify_source",
        "surgery_level",
        "placement_ambiguous",
        "missing_field",
    }
    assert expected <= seen, f"这几类还没进过拒判队列：{sorted(expected - seen)}"
    for key in seen:
        assert key in REJECT_REASONS, f"拒判原因 {key} 不在词汇表里"


def test_reject_reason_text_names_the_missing_field():
    """每条拒判都写明「因缺少 X 无法判定」。"""
    ctx = _ctx([_event("DOC-2", "surgery_record", "2026-11-28 14:00")])
    judgement = ENGINE.judge_visit(ctx)

    assert judgement.rejects
    for item in judgement.rejects:
        assert "因缺少" in item.reason and "无法判定" in item.reason, (
            f"拒判说明没写清缺什么：{item.reason}"
        )


def test_calendar_missing_is_rejected():
    """院内日历缺失 → 查房频次拒判，不拿默认日历硬算。"""
    raw = load_raw_table(DEFAULT_TABLE_PATH)
    for rule in raw["rules"]:
        if rule["rule_code"] == "R7":
            rule["params"]["calendar_path"] = "rules/__no_such_calendar__.yaml"
    table = validate(raw)
    engine = JudgeEngine(table)

    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = engine.judge_visit(ctx)

    rejects = [
        item
        for item in _rule_verdicts(judgement, "R7")
        if item.verdict == VERDICT_REJECTED
    ]
    assert rejects, "日历缺失没有进拒判队列"
    assert "calendar" in rejects[0].missing_fields
    assert not _violations(judgement, "R7")


def test_calendar_is_used_when_provided():
    """日历给定时按日历切工作日与非工作日。"""
    calendar = WorkCalendar(
        workdays=frozenset({0, 1, 2, 3, 4}),
        holidays=frozenset(),
        makeup_workdays=frozenset(),
    )
    engine = JudgeEngine(TABLE, calendar=calendar)

    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = engine.judge_visit(ctx)

    # 2026-11-23 是周一（工作日），阈值 2 次，1 次 → 频次不足
    violations = _violations(judgement, "R7")
    assert violations and violations[0].verdict == "频次不足"


# —— 框架层行为 ——


def test_undecidable_rules_are_marked_not_judged():
    """R16–R18 进「判不了」清单，不产生断点。"""
    ctx = _ctx([_event("DOC-1", "preop_discussion", "2026-11-28 09:30")])
    judgement = ENGINE.judge_visit(ctx)

    codes = {item.rule_code for item in judgement.undecidable}
    assert codes == {"R16", "R17", "R18"}
    assert not any(
        item.rule_code in {"R16", "R17", "R18"}
        for item in judgement.breakpoints
    )


def test_out_of_scope_department_is_not_judged():
    """科室不在适用范围时不判，并写明为什么不判。"""
    raw = load_raw_table(DEFAULT_TABLE_PATH)
    for rule in raw["rules"]:
        if rule["rule_code"] == "R2":
            rule["applicable_depts"] = "0801"
    table = validate(raw)
    engine = JudgeEngine(table)

    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_flag": False},
        dept="0703",
    )
    judgement = engine.judge_visit(ctx)

    assert not _violations(judgement, "R2")
    assert any("不在适用范围" in note for note in judgement.notes)


def test_same_node_takes_first_record_only():
    """同节点多次记录取首次，被修订版本不参与判定。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 09:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
            _event("DOC-1B", "preop_discussion", "2026-11-28 10:00", amend=True),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _rule_verdicts(judgement, "R1")
    assert verdicts and verdicts[0].verdict == VERDICT_COMPLIANT, (
        "首次记录合规时不该判成别的"
    )
    assert not _violations(judgement, "R1")
    assert ctx.dedup.revised_by_kind["preop_discussion"], "修订链没有保留"


def test_batch_judgement_aggregates_visits():
    """批量判定把各次住院的结果汇总起来。"""
    events = [
        _event("ORD-1", "surgery_order", "2026-11-28 08:00", visit="V001"),
        _event("DOC-1", "preop_discussion", "2026-11-28 09:30", visit="V001"),
        _event("ORD-2", "surgery_order", "2026-11-28 09:00", visit="V002"),
        _event("DOC-2", "preop_discussion", "2026-11-28 08:00", visit="V002"),
    ]
    contexts = build_contexts(events, dept_codes={"V001": "0703", "V002": "0705"})
    batch = ENGINE.judge_batch(contexts)

    assert len(batch.visits) == 2
    codes = {item.rule_code for item in batch.breakpoints}
    assert codes == {"R1"}
    assert batch.breakpoints[0].visit_no == "V001"


def test_breakpoint_carries_evidence_and_clause():
    """断点带文书号、时间与条款依据，能点回原文。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)
    breakpoints = judgement.breakpoints

    assert len(breakpoints) == 1
    item = breakpoints[0]
    assert item.rule_code == "R1"
    assert item.node_kind == "preop_discussion"
    assert item.doc_id == "DOC-1"
    assert item.doc_time == datetime(2026, 11, 28, 9, 30)
    assert item.expected_time_field == "doc_time"
    assert "术前讨论完成后，方可开具手术医嘱" in item.basis_clause
    assert "国卫医发" not in item.basis_clause, "依据串里不该写文号，条款号已够定位"


# —— 共因聚类与参考实现对照 ——


def _breakpoint(rule_code: str, doc_id: str, when: str, visit: str = "V001") -> Breakpoint:
    """造一条断点。"""
    return Breakpoint(
        visit_no=visit,
        rule_code=rule_code,
        rule_clause="八、术前讨论制度 · 第 3 条",
        node_kind="preop_discussion",
        doc_id=doc_id,
        doc_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        expected_time_field="doc_time",
        verdict="缺环",
        basis_clause="依据",
    )


def test_common_cause_graph_groups_same_cause_breakpoints():
    """共享共因键的断点归成一个整改项。"""
    breakpoints = [
        _breakpoint("R2", "DOC-1", "2026-11-23 10:00", visit="V001"),
        _breakpoint("R2", "DOC-2", "2026-11-23 11:00", visit="V002"),
        _breakpoint("R2", "DOC-3", "2026-11-23 12:00", visit="V003"),
        _breakpoint("R5", "DOC-4", "2026-11-23 13:00", visit="V004"),
    ]
    staff_by_doc = {
        "DOC-1": "S100",
        "DOC-2": "S100",
        "DOC-3": "S100",
        "DOC-4": "S200",
    }
    dept_by_visit = {f"V00{index}": "0703" for index in range(1, 5)}

    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
        num_components=2,
    )

    assert len(items) == 2
    assert items[0].size == 3, "三条同书写人的同缺环断点应归成一项"
    assert items[0].members == (0, 1, 2)
    assert items[1].size == 1
    # 共因键四段：制度类型 / 责任科室 / 书写人或责任班组 / 时段窗口。
    # 制度类型取断点的**制度环节**，不取条款号——两条不同条款缺的若是同一
    # 个环节，那还是同一个整改项（条款号只是编号，不表示制度环节）。
    assert (
        items[0].key.label()
        == "preop_discussion / 0703 / S100 / 2026-11-23 白班"
    )


def test_largest_components_match_reference_implementation():
    """连通分量与参考实现逐分量对齐。

    参考实现用 ``scipy.sparse.csgraph.connected_components`` 取弱连通分量，
    再取规模最大的 k 个；本实现用 networkx，算法一致、库不同。生产依赖里
    不装 scipy，所以对照测试只在装了开发依赖时跑。
    """
    torch = pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
    pyg_transforms = pytest.importorskip(
        "torch_geometric.transforms",
        reason="对照测试需要开发依赖 torch-geometric",
    )
    pyg_data = pytest.importorskip(
        "torch_geometric.data", reason="对照测试需要开发依赖 torch-geometric"
    )
    scipy_sparse = pytest.importorskip(
        "scipy.sparse", reason="对照测试需要 scipy（参考实现内部使用）"
    )
    scipy_csgraph = pytest.importorskip(
        "scipy.sparse.csgraph", reason="对照测试需要 scipy（参考实现内部使用）"
    )
    import numpy as np

    # 三个分量，规模 4 / 2 / 1。
    keys = [
        CommonCauseKey(("R2", "0703", "S100")),
        CommonCauseKey(("R2", "0703", "S100")),
        CommonCauseKey(("R2", "0703", "S100")),
        CommonCauseKey(("R2", "0703", "S100")),
        CommonCauseKey(("R5", "0703", "S200")),
        CommonCauseKey(("R5", "0703", "S200")),
        CommonCauseKey(("R9", "0705", "S300")),
    ]
    graph = build_common_cause_graph(keys)

    # —— 与参考实现对齐：保留的分量与边逐个相等 ——
    edges = sorted(graph.edges())
    edge_index = torch.tensor(
        [[left for left, _ in edges], [right for _, right in edges]],
        dtype=torch.long,
    )
    data = pyg_transforms.LargestConnectedComponents(num_components=1)(
        pyg_data.Data(edge_index=edge_index, num_nodes=len(keys))
    )

    mine = largest_connected_components(graph, 1)
    assert len(mine) == 1
    assert data.num_nodes == len(mine[0]), "保留的顶点数与参考实现不一致"

    index = {node: position for position, node in enumerate(mine[0])}
    my_edges = sorted(
        (index[left], index[right])
        for left, right in graph.edges()
        if left in index and right in index
    )
    ref_edges = sorted(
        {tuple(sorted(pair)) for pair in data.edge_index.t().tolist()}
    )
    assert ref_edges == my_edges, "保留分量的边与参考实现不一致"

    # —— 与参考实现同源的 scipy 划分逐分量对齐 ——
    rows = [left for left, _ in edges]
    cols = [right for _, right in edges]
    adjacency = scipy_sparse.coo_matrix(
        (np.ones(len(rows)), (rows, cols)), shape=(len(keys), len(keys))
    )
    _, labels = scipy_csgraph.connected_components(adjacency, directed=False)
    reference_parts = {
        frozenset(np.where(labels == label)[0].tolist())
        for label in range(labels.max() + 1)
    }
    my_parts = {
        frozenset(members) for members in networkx.connected_components(graph)
    }
    assert reference_parts == my_parts, "连通分量划分与参考实现不一致"


def test_clustering_skeleton_returns_representative_breakpoint():
    """整改项给出簇内代表断点（最早发生且条款号最严的一条）。"""
    breakpoints = [
        _breakpoint("R2", "DOC-2", "2026-11-23 11:00", visit="V002"),
        _breakpoint("R2", "DOC-1", "2026-11-23 10:00", visit="V001"),
    ]
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc={"DOC-1": "S100", "DOC-2": "S100"},
        dept_by_visit={"V001": "0703", "V002": "0703"},
        num_components=1,
    )

    assert len(items) == 1
    assert items[0].size == 2
    assert items[0].representative == 1, "代表断点应是簇内最早发生的那条"
