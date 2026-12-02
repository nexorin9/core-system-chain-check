"""缺环可达性与连锁缺环归因的验收。

这组测试守三件事：

1. **单环缺失** —— 缺一环就判一环独立违规，链上其余环节不牵连；
2. **连锁缺环** —— 缺一环牵连出后面几环时，下游**标记**为连带缺环而不是
   重复判独立违规，并给出缺环路径与最小整改项；
3. **不猜** —— 豁免标志没取到就拒判（不牵连）；事件源不可用、归位不确定的
   环节不算缺环；下游自己成立的独立违规不降级成连带。

「最小整改项」是这套归因的落点：质控员按它开**一张**单，补完重跑后若下游
仍缺，会重新成为根因并单独开单，不会一次甩给科室三张单。
"""

from __future__ import annotations

import csv
from datetime import datetime
from typing import Any, List, Mapping, Optional, Sequence

from csqc.graph.placement import (
    BY_SECTION_TITLE,
    UNCERTAIN,
    PlacementResult,
)
from csqc.judge.context import build_visit_context
from csqc.judge.engine import JudgeEngine
from csqc.judge.missing import (
    CHAIN_RELATIONS,
    build_chain_graph,
)
from csqc.judge.verdicts import (
    VERDICT_COLLATERAL_MISSING,
    VERDICT_MISSING,
    VERDICT_REJECTED,
    VIOLATION_VERDICTS,
)
from csqc.models import VisitDocEvent
from csqc.report.breakpoints_csv import (
    MISSING_CHAIN_COLUMNS,
    write_missing_chain_csv,
)
from csqc.rules.table import load_table

TABLE = load_table()
ENGINE = JudgeEngine(TABLE)


# —— 造数据 ——


def _event(
    doc_id: str,
    node_kind: str,
    when: str,
    *,
    visit: str = "V001",
) -> VisitDocEvent:
    """造一条事件。"""
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code="S001",
        template_code="",
        amend_flag=False,
        source_ref=f"batch:{doc_id}",
    )


def _ctx(
    events: Sequence[VisitDocEvent],
    *,
    context: Optional[Mapping[str, Any]] = None,
    placements: Optional[Mapping[str, PlacementResult]] = None,
    unavailable: Sequence[str] = (),
    visit: str = "V001",
):
    """造一次住院的判定上下文。"""
    return build_visit_context(
        visit,
        list(events),
        dept_code="0703",
        raw_context=dict(context or {}),
        placements=dict(placements or {}),
        unavailable_sources=tuple(unavailable),
    )


def _violations(judgement) -> List:
    """本次住院的全部违规结论。"""
    return [item for item in judgement.verdicts if item.verdict in VIOLATION_VERDICTS]


def _missing_of(judgement, node_kind: str) -> List:
    """取某节点的缺环结论。"""
    return [
        item
        for item in judgement.verdicts
        if item.verdict == VERDICT_MISSING and item.node_kind == node_kind
    ]


def _collateral_of(judgement, node_kind: str) -> List:
    """取某节点的连带缺环标记。"""
    return [
        item
        for item in judgement.verdicts
        if item.verdict == VERDICT_COLLATERAL_MISSING
        and item.node_kind == node_kind
    ]


# —— 1. 单环缺失 ——


def test_single_missing_ring_is_one_independent_violation():
    """单环缺失：判一条独立违规，链上其余环节不牵连。"""
    ctx = _ctx([_event("DOC-1", "consult_record", "2026-11-23 10:00")])
    judgement = ENGINE.judge_visit(ctx)

    missing = _missing_of(judgement, "consult_opinion_treatment")
    assert len(missing) == 1, "会诊意见未记入病程应判一条缺环"
    assert missing[0].rule_code == "R6"

    # 链上其余环节不牵连：会诊链下游没有别的环节缺失。
    assert judgement.collateral == [], "单环缺失不该产生连带缺环"

    evidence = missing[0].chain_evidence
    assert evidence is not None, "缺环结论没有带上归因证据"
    assert evidence.root_node_kind == "consult_opinion_treatment"
    assert evidence.root_label == "会诊意见处置记录"
    assert evidence.missing_path == ("consult_opinion_treatment",)
    assert evidence.collateral_node_kinds == ()
    assert evidence.is_chain is False
    assert "补齐会诊意见处置记录" in evidence.minimal_action

    # 断点上带着同一份归因证据，页面点开断点就能看到。
    breakpoints = [
        item for item in judgement.breakpoints if item.node_kind == "consult_opinion_treatment"
    ]
    assert len(breakpoints) == 1
    assert breakpoints[0].chain_evidence is not None
    assert breakpoints[0].chain_evidence.minimal_action == evidence.minimal_action


# —— 2. 连锁缺环 ——


def test_chain_missing_is_marked_collateral_not_duplicate_violation():
    """连锁缺环：下游标记为连带缺环，不重复判独立违规。"""
    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_flag": False},
    )
    judgement = ENGINE.judge_visit(ctx)

    # 根因：术前讨论缺失，判一条独立违规。
    roots = _missing_of(judgement, "preop_discussion")
    assert len(roots) == 1, "术前讨论缺失应判一条独立违规"
    assert roots[0].rule_code == "R2"

    # 下游：知情同意书、手术医嘱不重复判独立违规。
    assert not _missing_of(judgement, "informed_consent"), "知情同意被重复判成独立违规"
    assert not _missing_of(judgement, "surgery_order"), "手术医嘱被重复判成独立违规"

    collateral_kinds = {item.node_kind for item in judgement.collateral}
    assert collateral_kinds == {"informed_consent", "surgery_order"}, (
        f"连带缺环集合不对：{collateral_kinds}"
    )

    # 连带缺环不进断点清单：按最小项开单，不按环数开单。
    breakpoint_nodes = {item.node_kind for item in judgement.breakpoints}
    assert "informed_consent" not in breakpoint_nodes
    assert "surgery_order" not in breakpoint_nodes
    assert "preop_discussion" in breakpoint_nodes

    evidence = roots[0].chain_evidence
    assert evidence is not None
    assert evidence.root_node_kind == "preop_discussion"
    assert evidence.root_label == "术前讨论记录"
    assert evidence.missing_path[0] == "preop_discussion"
    assert set(evidence.missing_path) == {
        "preop_discussion",
        "informed_consent",
        "surgery_order",
    }
    assert set(evidence.collateral_node_kinds) == {"informed_consent", "surgery_order"}
    assert evidence.is_chain is True
    assert "补齐术前讨论记录" in evidence.minimal_action
    assert "不单独开单" in evidence.minimal_action
    assert "R2" in evidence.rule_codes and "R3" in evidence.rule_codes


def test_collateral_verdict_is_marking_not_violation():
    """连带缺环是标记类结论：不判违规、不进断点清单。"""
    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_flag": False},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert judgement.collateral, "没有产出连带缺环标记"
    for item in judgement.collateral:
        assert item.verdict not in VIOLATION_VERDICTS, "连带缺环被判成了违规"
        assert item.node_kind not in {bp.node_kind for bp in judgement.breakpoints}
        assert "连带缺环" in item.reason
        assert "不单独开单" in item.reason
        # 连带标记仍带着归因证据与依据条款，页面上要能点回原文。
        assert item.chain_evidence is not None
        assert item.basis_clause


def test_critical_value_chain_marks_downstream_as_collateral():
    """危急值链：复读记录缺失，把下游的处置记录带成连带缺环。"""
    ctx = _ctx(
        [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-12", "critical_value_notify", "2026-11-23 10:10"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    roots = _missing_of(judgement, "critical_value_check")
    assert len(roots) == 1, "危急值复读缺失应判一条独立违规"
    assert roots[0].rule_code == "R11"

    collateral_kinds = {item.node_kind for item in judgement.collateral}
    assert collateral_kinds == {"critical_value_handle"}

    evidence = roots[0].chain_evidence
    assert evidence is not None
    assert evidence.missing_path == (
        "critical_value_check",
        "critical_value_handle",
    )
    assert "补齐危急值复读与核对记录" in evidence.minimal_action


def test_report_without_clinical_side_record_is_rejected_not_missing():
    """只有检验科出的报告单、接收侧一条记录都没有：判不了，不判缺环。

    分不清是科室没做还是这次报告压根不是本病区的——判缺环就是把没接进来
    算成没做。"""
    ctx = _ctx([_event("LAB-1", "critical_value_report", "2026-11-23 10:00")])
    judgement = ENGINE.judge_visit(ctx)

    rejects = [
        item
        for item in judgement.verdicts
        if item.verdict == VERDICT_REJECTED and item.rule_code == "R11"
    ]
    assert rejects, "接收侧一条记录都没有时应拒判"
    assert "clinical_side_record" in rejects[0].missing_fields
    assert not _missing_of(judgement, "critical_value_check"), "却判了缺环"


def test_no_critical_report_at_all_is_not_applicable_not_undecidable():
    """本次住院压根没有危急值报告：条款本次不适用，不进待人工判定队列。

    「接收侧一条记录都没有 → 判不了」只适用于**发起环节发生了**的情形。
    发起环节压根没发生（本次住院没有危急值报告），那是环节未发生、
    条款不适用，不是「判不了」——判不了是让人去核对，核对一个没发生的
    环节只会白白占住质控员的待办。
    """
    ctx = _ctx([_event("DOC-2", "surgery_record", "2026-11-28 14:00")])
    judgement = ENGINE.judge_visit(ctx)

    rejects = [
        item
        for item in judgement.verdicts
        if item.verdict == VERDICT_REJECTED and item.rule_code == "R11"
    ]
    assert not rejects, "没有危急值报告时 R11 不该拒判"
    assert not _missing_of(judgement, "critical_value_check"), "却判了缺环"
    notes = [note for note in judgement.notes if note.startswith("R11：")]
    assert notes, "应当写明本次不适用"
    assert "不适用" in notes[0] or "未发生" in notes[0]


# —— 3. 豁免信息缺失 → 拒判 ——


def test_missing_exemption_flag_rejects_instead_of_violation():
    """豁免标志没取到：拒判并写明缺哪个标志，不牵连出连带缺环。"""
    ctx = _ctx([_event("DOC-2", "surgery_record", "2026-11-28 14:00")])
    judgement = ENGINE.judge_visit(ctx)

    rejects = [item for item in judgement.verdicts if item.verdict == VERDICT_REJECTED]
    r2 = [item for item in rejects if item.rule_code == "R2"]
    assert r2, "R2 没有产出拒判结论"
    assert "因缺少 急诊手术豁免标志 无法判定" in r2[0].reason
    assert "emergency_flag" in r2[0].missing_fields

    assert not _missing_of(judgement, "preop_discussion"), "豁免缺失却判了缺环"
    assert not _collateral_of(judgement, "informed_consent"), (
        "豁免缺失却牵连出了连带缺环"
    )
    assert not _collateral_of(judgement, "surgery_order")


def test_exemption_hit_produces_no_missing_and_no_collateral():
    """命中急诊豁免：整条链不判，不产生连带缺环。"""
    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_flag": True},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _missing_of(judgement, "preop_discussion")
    assert not _collateral_of(judgement, "informed_consent")
    assert not _collateral_of(judgement, "surgery_order")


# —— 4. 不猜：取不到 / 归位不确定 / 下游独立成立 ——


def test_unavailable_source_is_not_treated_as_missing_chain():
    """事件源不可用的环节不算缺环，也不进连带缺环。"""
    ctx = _ctx(
        [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-10", "critical_value_receive", "2026-11-23 10:06"),
        ],
        unavailable=("critical_value_notify",),
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _collateral_of(judgement, "critical_value_notify"), (
        "事件源不可用的环节被标成了连带缺环"
    )
    rejects = [
        item
        for item in judgement.verdicts
        if item.verdict == VERDICT_REJECTED
        and item.node_kind == "critical_value_notify"
    ]
    assert rejects, "事件源不可用应拒判而不是判缺环"


def test_ambiguous_placement_is_not_treated_as_missing():
    """归位不确定的文书不能说它这一环缺。"""
    placement = PlacementResult(
        node_kind="",
        status=UNCERTAIN,
        matched_by=BY_SECTION_TITLE,
        basis="归位不确定，需人工指定，不自动归位",
        candidates=("preop_discussion", "ward_round"),
    )
    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_flag": False},
        placements={"DOC-9": placement},
    )
    judgement = ENGINE.judge_visit(ctx)

    # 归位不确定的是另一份文书（DOC-9），术前讨论这一环确实没有记录，
    # 因此仍判缺环；但归位不确定的候选节点不算缺失。
    assert not _collateral_of(judgement, "ward_round"), (
        "归位不确定的节点被标成了连带缺环"
    )


def test_downstream_independent_violation_stays_independent():
    """下游自己成立（触发方在场）时，仍判独立违规，不降级成连带。"""
    ctx = _ctx(
        [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-10", "critical_value_check", "2026-11-23 10:06"),
            _event("DOC-11", "critical_value_handle", "2026-11-23 10:20"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    notify = _missing_of(judgement, "critical_value_notify")
    assert len(notify) == 1, "复读记录在场时，通知记录缺失应判独立违规"
    assert notify[0].rule_code == "R11"
    assert not _collateral_of(judgement, "critical_value_notify"), (
        "独立违规被降级成了连带缺环"
    )


def test_present_downstream_is_not_marked_collateral():
    """下游已发生的环节不算缺环，不牵连。"""
    ctx = _ctx(
        [
            _event("DOC-2", "surgery_record", "2026-11-28 14:00"),
            _event("DOC-3", "informed_consent", "2026-11-28 15:00"),
        ],
        context={"emergency_flag": False},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _collateral_of(judgement, "informed_consent"), (
        "已发生的环节被标成了连带缺环"
    )
    roots = _missing_of(judgement, "preop_discussion")
    assert roots, "术前讨论缺失仍应判缺环"
    assert roots[0].chain_evidence is not None
    assert "informed_consent" not in roots[0].chain_evidence.missing_path


# —— 5. 依赖图本身 ——


def test_chain_graph_covers_declared_relations_only():
    """制度执行链只连条款表声明的依赖关系，双签不参与成链。"""
    graph = build_chain_graph(TABLE)

    edges = {
        (link.left_node_kind, link.relation, link.right_node_kind)
        for link in graph.links
    }
    assert ("surgery_record", "requires", "preop_discussion") in edges
    assert ("preop_discussion", "precedes", "informed_consent") in edges
    assert ("preop_discussion", "precedes", "surgery_order") in edges
    assert ("critical_value_report", "requires", "critical_value_check") in edges
    assert ("critical_value_check", "requires", "critical_value_notify") in edges
    assert ("consult_record", "requires", "consult_opinion_treatment") in edges
    assert ("handover_record", "requires", "bedside_handover") in edges

    assert all(link.relation in CHAIN_RELATIONS for link in graph.links)
    assert not any(link.relation == "signed_by" for link in graph.links)

    # 同一环被多条条款声明时合并成一环，条款号全部记上。
    consult = [
        link
        for link in graph.links
        if (link.left_node_kind, link.right_node_kind)
        == ("consult_request", "consult_record")
    ]
    assert len(consult) == 1, "急 / 普通会诊时限共用一环，不该建两环"
    assert set(consult[0].rule_codes) == {"R4", "R5"}


def test_chain_graph_downstream_lookup():
    """按节点取下游链环。"""
    graph = build_chain_graph(TABLE)

    downstream = {
        link.right_node_kind for link in graph.downstream("preop_discussion")
    }
    assert downstream == {"informed_consent", "surgery_order"}
    assert graph.downstream("ward_round") == ()


def test_broken_chain_does_not_stop_at_present_node():
    """下游已发生但再下游缺失时，继续往下游找缺环。"""
    ctx = _ctx(
        [
            _event("LAB-1", "critical_value_report", "2026-11-23 10:00"),
            _event("DOC-10", "critical_value_check", "2026-11-23 10:06"),
            _event("DOC-11", "critical_value_handle", "2026-11-23 10:20"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    notify = _missing_of(judgement, "critical_value_notify")
    assert notify, "通知医师记录缺失应判缺环"
    evidence = notify[0].chain_evidence
    assert evidence is not None
    assert evidence.missing_path == ("critical_value_notify",)


# —— 6. 缺环归因台账 ——


def test_missing_chain_ledger_writes_path_and_minimal_action(tmp_path):
    """缺环归因台账落盘：缺环路径 + 最小整改项。"""
    ctx = _ctx(
        [_event("DOC-2", "surgery_record", "2026-11-28 14:00")],
        context={"emergency_flag": False},
    )
    judgement = ENGINE.judge_visit(ctx)

    out_path = write_missing_chain_csv(judgement.breakpoints, tmp_path / "missing-chains.csv")
    assert out_path.exists()

    with out_path.open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))

    assert rows[0] == MISSING_CHAIN_COLUMNS
    assert len(rows) == 3, "两条缺环断点各带一份归因证据"

    rows_by_rule = {
        dict(zip(MISSING_CHAIN_COLUMNS, row))["rule_code"]: row
        for row in rows[1:]
    }
    row = dict(zip(MISSING_CHAIN_COLUMNS, rows_by_rule["R2"]))
    assert row["visit_no"] == "V001"
    assert row["root_node_kind"] == "preop_discussion"
    assert row["root_label"] == "术前讨论记录"
    assert "preop_discussion" in row["missing_path"]
    assert "informed_consent" in row["missing_path"]
    assert "surgery_order" in row["missing_path"]
    assert "informed_consent" in row["collateral_node_kinds"]
    assert "补齐术前讨论记录" in row["minimal_action"]
    assert "R2" in row["rule_codes"]

    # 单环缺失的那条也在台账里，连带列为空。
    single = dict(zip(MISSING_CHAIN_COLUMNS, rows_by_rule["R9"]))
    assert single["collateral_node_kinds"] == ""
    assert single["missing_path"] == "surgeon_ward_round"
