"""双签与多人签署算子。

双签判定的坑不在「有没有签字」，而在**判的是不是同一件事**：

* **一份文书一份判** —— 交接班一班一次、危急值一次报出一份核对记录。把一次
  住院里所有交接班记录的签字凑在一起数，会把「这一班只有交班人签、下一班
  只有接班人签」当成双签齐全。这是**假阴性**：页面上看不出问题，核查结论却
  是错的。
* **两个不同的人** —— 同一人签两次不算双签。
* **签名来源缺失不判违规** —— 取数没取到签名字段时，判「没签」等于拿数据问题
  去问责科室；只能拒判，并写明缺哪个角色的确认。
* **「报出前」** —— 双签齐了不代表报出前就完成了，签字晚于危急值报告发出
  时间的，仍然是不合格的。

这组测试逐条把这些边界钉死。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

import pytest

from csqc.judge.context import Signer, build_visit_context
from csqc.judge.engine import JudgeEngine
from csqc.judge.multisign import resolve_role_key
from csqc.judge.reject import REJECT_REASONS
from csqc.judge.verdicts import (
    VERDICT_AMENDED,
    VERDICT_COMPLIANT,
    VERDICT_INVERSION,
    VERDICT_MISSING_SIGN,
    VERDICT_REJECTED,
    VIOLATION_VERDICTS,
)
from csqc.models import VisitDocEvent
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


def _signer(
    staff_code: str,
    role: str,
    *,
    when: Optional[str] = None,
) -> Signer:
    """造一条签名。"""
    return Signer(
        staff_code,
        role,
        sign_time=datetime.strptime(when, "%Y-%m-%d %H:%M") if when else None,
    )


def _ctx(
    events: Sequence[VisitDocEvent],
    *,
    context: Optional[Mapping[str, Any]] = None,
    signers: Optional[Mapping[str, Sequence[Signer]]] = None,
    signature_sources: Optional[Mapping[str, str]] = None,
    visit: str = "V001",
):
    """造一次住院的判定上下文。"""
    return build_visit_context(
        visit,
        list(events),
        dept_code="0703",
        raw_context=dict(context or {}),
        signers={key: list(value) for key, value in (signers or {}).items()},
        signature_sources=dict(signature_sources or {}),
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


def _engine_with_sign_time_required() -> JudgeEngine:
    """造一个「签字时间取不到即拒判」的判定引擎。

    R10 默认 ``require_sign_time: false``（签名时间不在最小数据格式内，取到
    才比）；条款表改成 true 时缺时间就该拒判，不该只写一句说明。
    """
    raw = load_raw_table(DEFAULT_TABLE_PATH)
    for rule in raw["rules"]:
        if rule["rule_code"] == "R10":
            rule["params"]["sign_before"]["require_sign_time"] = True
    return JudgeEngine(validate(raw))


# —— 四类基本情形 ——


def test_complete_double_signature_is_compliant():
    """双签齐全 → 合规，结论带两份签字的证据。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={
            "DOC-13": [
                _signer("S001", "交班人", when="2026-11-23 08:05"),
                _signer("S002", "接班人", when="2026-11-23 08:10"),
            ]
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _rule_verdicts(judgement, "R12")
    assert [item.verdict for item in verdicts] == [VERDICT_COMPLIANT]
    assert not _violations(judgement, "R12")
    compliant = verdicts[0]
    assert compliant.doc_id == "DOC-13"
    assert {item.staff_code for item in compliant.evidence} == {"S001", "S002"}
    assert all(item.doc_id == "DOC-13" for item in compliant.evidence)
    assert {item.doc_time for item in compliant.evidence} == {
        datetime(2026, 11, 23, 8, 5),
        datetime(2026, 11, 23, 8, 10),
    }
    assert {item.source_ref for item in compliant.evidence} == {"batch:DOC-13"}, (
        "签字证据要带来源指针，页面才能点回原文行"
    )


def test_missing_receive_staff_signature_is_a_violation():
    """缺接班人签字 → 缺签，结论写明缺哪个角色、已有签字是谁签的。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={
            "DOC-13": [_signer("S001", "交班人", when="2026-11-23 08:05")],
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R12")
    assert len(violations) == 1
    verdict = violations[0]
    assert verdict.verdict == VERDICT_MISSING_SIGN
    assert verdict.doc_id == "DOC-13"
    assert verdict.doc_time == datetime(2026, 11, 23, 8, 0)
    assert "接班人" in verdict.reason, f"没写清缺哪个角色：{verdict.reason}"
    assert "交班人" in verdict.reason, f"没写清已签的是谁：{verdict.reason}"
    assert "S001" in verdict.reason
    assert "2026-11-23 08:05" in verdict.reason, "没带出已有签字的时间"
    # 证据可回指：已有签字的文书号与时间都在。
    assert [item.doc_id for item in verdict.evidence] == ["DOC-13"]
    assert verdict.evidence[0].doc_time == datetime(2026, 11, 23, 8, 5)
    assert verdict.evidence[0].staff_code == "S001"
    # 缺签要进断点清单，页面上的断点墙才看得到。
    breakpoints = [item for item in judgement.breakpoints if item.rule_code == "R12"]
    assert len(breakpoints) == 1
    assert breakpoints[0].doc_id == "DOC-13"
    assert breakpoints[0].verdict == VERDICT_MISSING_SIGN


def test_same_person_signing_twice_is_not_a_double_sign():
    """同一人签两次不算双签 → 缺签，结论点名工号与两个角色。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={
            "DOC-13": [
                _signer("S001", "交班人", when="2026-11-23 08:05"),
                _signer("S001", "接班人", when="2026-11-23 08:10"),
            ]
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R12")
    assert len(violations) == 1
    verdict = violations[0]
    assert verdict.verdict == VERDICT_MISSING_SIGN
    assert "S001" in verdict.reason, f"没点名工号：{verdict.reason}"
    assert "交班人" in verdict.reason and "接班人" in verdict.reason
    assert "同一人签两次不算双签" in verdict.reason
    assert not any(
        item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R12")
    ), "同一人签两次不能同时判成合规"


def test_missing_signature_source_is_rejected_not_violation():
    """签名字段来源缺失 → 拒判，不判违规，并写明缺哪个角色的确认。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12"), "签名来源缺失被判成了违规"
    rejects = _rule_verdicts(judgement, "R12")
    assert len(rejects) == 1
    reject = rejects[0]
    assert reject.verdict == VERDICT_REJECTED
    assert "signature_source" in reject.missing_fields
    assert "signature_source" in REJECT_REASONS
    assert "接班人" in reject.reason, f"没写明缺哪个角色的确认：{reject.reason}"
    assert "交班人" in reject.reason
    assert not any(item.rule_code == "R12" for item in judgement.breakpoints)
    assert judgement.rejects, "拒判没有进待人工判定队列"


# —— 逐份文书判定（假阴性防线）——


def test_each_document_is_judged_on_its_own():
    """两份交接班记录各签一半，不得凑成双签齐全。"""
    ctx = _ctx(
        [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-14", "handover_record", "2026-11-23 20:00"),
        ],
        signers={
            "DOC-13": [_signer("S001", "交班人", when="2026-11-23 08:05")],
            "DOC-14": [_signer("S002", "接班人", when="2026-11-23 20:05")],
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R12")
    assert len(violations) == 2, "两份文书各缺一半，必须各判一条"
    assert {item.doc_id for item in violations} == {"DOC-13", "DOC-14"}
    assert not any(
        item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R12")
    ), "签字凑成双签是假阴性"


def test_one_complete_and_one_incomplete_document():
    """一份双签齐全、一份缺签，两份各判各的。"""
    ctx = _ctx(
        [
            _event("DOC-13", "handover_record", "2026-11-23 08:00"),
            _event("DOC-14", "handover_record", "2026-11-23 20:00"),
        ],
        signers={
            "DOC-13": [
                _signer("S001", "交班人", when="2026-11-23 08:05"),
                _signer("S002", "接班人", when="2026-11-23 08:10"),
            ],
            "DOC-14": [_signer("S001", "交班人", when="2026-11-23 20:05")],
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _rule_verdicts(judgement, "R12")
    compliant = [item for item in verdicts if item.verdict == VERDICT_COMPLIANT]
    violations = [item for item in verdicts if item.verdict in VIOLATION_VERDICTS]
    assert [item.doc_id for item in compliant] == ["DOC-13"]
    assert [item.doc_id for item in violations] == ["DOC-14"]


# —— 角色名归一 ——


def test_role_alias_is_normalized_to_rule_role_key():
    """现场写「接班医师」，按条款表别名归一到接班人。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={
            "DOC-13": [
                _signer("S001", "交班医师", when="2026-11-23 08:05"),
                _signer("S002", "接班医师", when="2026-11-23 08:10"),
            ]
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12")
    assert any(item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R12"))


def test_unregistered_role_is_ignored_and_reported():
    """认不出来的角色不猜：既不算双签，也要在说明里报一句。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={
            "DOC-13": [
                _signer("S001", "交班人", when="2026-11-23 08:05"),
                _signer("S002", "接班人", when="2026-11-23 08:10"),
                _signer("S003", "护士长", when="2026-11-23 08:12"),
            ]
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12"), "多一个角色不该判违规"
    assert any(item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R12"))
    assert any("未在条款中登记" in note for note in judgement.notes), (
        "未登记的签字角色没有上报"
    )


def test_unregistered_role_does_not_count_as_the_missing_one():
    """认不出来的角色不能顶替缺失的角色。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={
            "DOC-13": [_signer("S001", "交班人", when="2026-11-23 08:05")],
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R12")
    assert len(violations) == 1
    assert "接班人" in violations[0].reason


def test_resolve_role_key_only_accepts_whitelisted_names():
    """角色归一走白名单：角色键、条款口语标签、条款别名表三处之外一律不认。"""
    roles = ("handover_staff", "receive_staff")
    labels = {"handover_staff": "交班人", "receive_staff": "接班人"}
    aliases = {"接班医师": "receive_staff"}

    assert resolve_role_key("handover_staff", roles, labels, aliases) == "handover_staff"
    assert resolve_role_key("交班人", roles, labels, aliases) == "handover_staff"
    assert resolve_role_key("接班医师", roles, labels, aliases) == "receive_staff"
    assert resolve_role_key("护士长", roles, labels, aliases) == ""
    assert resolve_role_key("", roles, labels, aliases) == ""


# —— 签名来源状态 ——


def test_declared_signature_source_ok_turns_empty_signatures_into_violation():
    """签名来源已取到却一份签名都没有 → 判缺签，不拿数据问题问责科室。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signature_sources={"DOC-13": "ok"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R12")
    assert len(violations) == 1
    assert violations[0].verdict == VERDICT_MISSING_SIGN
    assert "交班人" in violations[0].reason and "接班人" in violations[0].reason
    assert not [
        item
        for item in _rule_verdicts(judgement, "R12")
        if item.verdict == VERDICT_REJECTED
    ], "签名来源已取到就不该进拒判队列"


def test_declared_signature_source_missing_is_rejected():
    """签名来源明确声明没取到 → 拒判，并写明无法确认哪个角色。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signature_sources={"DOC-13": "missing"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12")
    rejects = _rule_verdicts(judgement, "R12")
    assert len(rejects) == 1
    assert rejects[0].verdict == VERDICT_REJECTED
    assert "signature_source" in rejects[0].missing_fields
    assert "接班人" in rejects[0].reason


def test_signature_without_staff_code_is_rejected():
    """有签名行但没有工号 → 无法确认是不是两个人，拒判。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00")],
        signers={
            "DOC-13": [
                _signer("S001", "交班人", when="2026-11-23 08:05"),
                _signer("", "接班人", when="2026-11-23 08:10"),
            ]
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12"), "没工号的签名被判成了缺签"
    rejects = _rule_verdicts(judgement, "R12")
    assert len(rejects) == 1
    assert rejects[0].verdict == VERDICT_REJECTED
    assert "signature_staff_code" in rejects[0].missing_fields
    assert "signature_staff_code" in REJECT_REASONS


# —— 补记 ——


def test_amended_handover_record_is_only_marked():
    """补记的交接班记录只标记，不判缺签（官方未规定补记是否违规）。"""
    ctx = _ctx(
        [_event("DOC-13", "handover_record", "2026-11-23 08:00", amend=True)],
        signers={
            "DOC-13": [_signer("S001", "交班人", when="2026-11-23 08:05")],
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12"), "补记被判成了缺签"
    marked = [item for item in judgement.amended if item.rule_code == "R12"]
    assert marked, "补记没有进补记标记清单"
    assert marked[0].verdict == VERDICT_AMENDED


# —— 「报出前」时序要求（R10）——


def _critical_ctx(
    *,
    report_time: str = "2026-11-23 10:00",
    check_time: str = "2026-11-23 09:50",
    sign_times: Sequence[Optional[str]] = ("2026-11-23 09:40", "2026-11-23 09:45"),
):
    """造一次含危急值报告与复读核对记录的住院。

    双签签在**报告单**上——报告人与核对人是同一张报告单上的两处签字
    （条款 R10 的载体），另有一张独立的复读核对记录（条款 R11 的环节）。
    """
    roles = ("核对人", "报告人")
    return _ctx(
        [
            _event("LAB-1", "critical_value_report", report_time),
            _event("DOC-9", "critical_value_check", check_time),
        ],
        context={"night_or_emergency": False},
        signers={
            "LAB-1": [
                _signer(f"S00{index + 1}", role, when=when)
                for index, (role, when) in enumerate(zip(roles, sign_times))
            ]
        },
    )


def test_signature_after_report_is_flagged_as_inversion():
    """核对签字晚于危急值报告发出 → 倒挂，双签齐全也不算数。"""
    ctx = _critical_ctx(
        report_time="2026-11-23 10:00",
        check_time="2026-11-23 10:20",
        sign_times=("2026-11-23 10:05", "2026-11-23 10:25"),
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R10")
    assert len(violations) == 1
    verdict = violations[0]
    assert verdict.verdict == VERDICT_INVERSION
    assert "2026-11-23 10:25" in verdict.reason
    assert "2026-11-23 10:00" in verdict.reason
    assert not any(
        item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R10")
    ), "倒挂了不能同时判成合规"


def test_signature_before_report_is_compliant():
    """核对签字早于危急值报告发出 → 合规。"""
    ctx = _critical_ctx()
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R10")
    assert any(item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R10"))


def test_missing_signature_time_skips_the_ordering_check_with_a_note():
    """签名时间取不到 → 「报出前」这一项不判，但要在说明里写明。"""
    ctx = _critical_ctx(sign_times=(None, None))
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R10")
    assert any(item.verdict == VERDICT_COMPLIANT for item in _rule_verdicts(judgement, "R10"))
    assert any("签字时间未取到" in note for note in judgement.notes), (
        "签字时间取不到没有上报"
    )


def test_missing_signature_time_is_rejected_when_rule_requires_it():
    """条款声明「缺签字时间即拒判」时，缺时间进待人工判定队列。"""
    ctx = _critical_ctx(sign_times=(None, None))
    judgement = _engine_with_sign_time_required().judge_visit(ctx)

    rejects = [item for item in judgement.rejects if item.rule_code == "R10"]
    assert rejects, "缺签字时间没有拒判"
    assert "signature_time" in rejects[0].missing_fields
    assert "signature_time" in REJECT_REASONS
    assert not _violations(judgement, "R10")


def test_no_report_record_means_double_sign_rule_is_not_applicable():
    """住院里没有危急值报告单 → 双签条款不适用，不判也不拒判。"""
    ctx = _ctx(
        [_event("DOC-9", "critical_value_check", "2026-11-23 09:50")],
        context={"night_or_emergency": False},
        signers={
            "DOC-9": [
                _signer("S001", "核对人", when="2026-11-23 09:40"),
                _signer("S002", "报告人", when="2026-11-23 09:45"),
            ]
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R10")
    assert not [item for item in judgement.rejects if item.rule_code == "R10"]
    assert not _rule_verdicts(judgement, "R10")
    assert any("条款本次不适用" in note for note in judgement.notes)


def test_night_or_emergency_exemption_skips_the_double_sign_check():
    """夜间或紧急情形命中豁免 → 条款不适用，不判双签。"""
    ctx = _ctx(
        [_event("LAB-1", "critical_value_report", "2026-11-23 09:50")],
        context={"night_or_emergency": True},
        signers={"LAB-1": [_signer("S001", "核对人", when="2026-11-23 09:40")]},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R10"), "命中豁免仍判了缺签"
    assert any("命中豁免" in note for note in judgement.notes)


def test_no_double_sign_document_means_rule_is_not_applicable():
    """本次住院没有交接班记录 → 条款不适用，说明白为什么不判。"""
    ctx = _ctx([_event("DOC-1", "preop_discussion", "2026-11-23 08:00")])
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R12")
    assert not _rule_verdicts(judgement, "R12")
    assert any("条款本次不适用" in note for note in judgement.notes)


# —— 拒判原因词汇表 ——


def test_reject_reason_keys_used_here_are_in_the_vocabulary():
    """本算子用到的拒判原因键都在固定词汇表里，不临时造词。"""
    assert {"signature_source", "signature_staff_code", "signature_time"} <= set(
        REJECT_REASONS
    )


@pytest.mark.parametrize(
    "rule_code,node_kind",
    [("R10", "critical_value_report"), ("R12", "handover_record")],
)
def test_rule_table_declares_multisign_elements(rule_code: str, node_kind: str):
    """双签条款在条款表里声明齐了角色、别名与文书类型。"""
    rule = TABLE.rule(rule_code)
    assert rule is not None
    assert rule.params["source_node_kind"] == node_kind
    assert len(rule.params["roles"]) >= 2
    for role in rule.params["roles"]:
        assert rule.params["role_labels"][role]
        for alias in rule.params.get("role_aliases", {}).values():
            assert alias in rule.params["roles"], "别名必须指向本条款声明的角色"
