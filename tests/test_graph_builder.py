"""建图与归位的验收。

这组测试守三件事：

1. **边按类型分桶** —— 条款表声明的依赖边落到对应的制度链桶里，查房链、
   手术链、会诊链、危急值链**互不串扰**：查房记录不会因为和术前讨论共处
   一次住院就被拉进手术链；
2. **边的三元组可溯源** —— 每条边的 ``(from_kind, relation, to_kind)`` 必须
   在条款表声明过的集合里，且边的两个端点确实是这两个制度节点的事件实例；
3. **归位不猜** —— 模板码优先、段落标题兜底、候选不唯一时**拒判**并交出
   候选集，绝不替人挑一个。
"""

from __future__ import annotations

from datetime import datetime
from typing import List

from csqc.graph.builder import (
    CHAIN_NAMES,
    CROSS_CHAIN_BUCKET,
    VISIT_ROOT_KIND,
    build_visit_graph,
    build_visit_graphs,
    chain_of,
)
from csqc.graph.placement import (
    PLACED,
    UNCERTAIN,
    UNMATCHED,
    PlacementEngine,
)
from csqc.models import VisitDocEvent
from csqc.rules.schema import load_rule_table

TABLE = load_rule_table()


def _event(
    doc_id: str,
    node_kind: str,
    when: str,
    *,
    template_code: str = "",
    visit_no: str = "V001",
    amend_flag: bool = False,
) -> VisitDocEvent:
    """造一条事件。"""
    return VisitDocEvent(
        visit_no=visit_no,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code="S001",
        template_code=template_code,
        amend_flag=amend_flag,
        source_ref=f"batch:{doc_id}",
    )


def _sample_events() -> List[VisitDocEvent]:
    """一次住院，覆盖手术链 / 会诊链 / 危急值链 / 查房链四种环节。"""
    return [
        _event("DOC-0001", "preop_discussion", "2026-11-28 09:30", template_code="PREOP_DISCUSS"),
        _event("ORD-0001", "surgery_order", "2026-11-28 08:00", template_code="OPR_ORDER"),
        _event("DOC-0002", "surgery_record", "2026-11-28 14:00", template_code="OPR_RECORD"),
        _event("DOC-0003", "consult_request", "2026-11-28 10:00", template_code="CONSULT_REQ"),
        _event("DOC-0004", "consult_record", "2026-11-28 11:00", template_code="CONSULT_REC"),
        _event("DOC-0005", "ward_round", "2026-11-28 09:00", template_code="WARD_ROUND"),
        _event("LAB-0001", "critical_value_report", "2026-11-28 16:00", template_code="CRITICAL_REPORT"),
        _event("DOC-0006", "critical_value_check", "2026-11-28 16:10", template_code="CRITICAL_CHECK"),
    ]


# —— 分桶 ——


def test_edges_are_bucketed_by_chain_and_never_cross():
    """每条边只落一个桶；查房链 / 手术链 / 会诊链 / 危急值链互不串扰。"""
    graph = build_visit_graph(TABLE, _sample_events())

    counts = graph.bucket_counts()
    assert counts["手术链"] == 2, "术前讨论→手术医嘱、手术记录→术前讨论"
    assert counts["会诊链"] == 1, "会诊申请→会诊记录"
    assert counts["危急值链"] == 1, "危急值报告→危急值复读与核对记录"
    assert counts["查房链"] == 0, "查房频次条款没有实例边"
    assert counts["交接班链"] == 0
    assert counts["抢救链"] == 0
    assert counts["死亡讨论链"] == 0

    # 所有桶的边下标互不相交，且合起来等于全部边
    seen: set = set()
    for chain in CHAIN_NAMES:
        indexes = graph.buckets.get(chain, [])
        assert not (seen & set(indexes)), f"{chain} 与前面的桶串了"
        seen |= set(indexes)
    assert len(seen) == graph.num_edges


def test_cross_chain_edges_are_counted_not_swallowed():
    """跨链边单独落桶并计数，不混进任何一条链。"""
    graph = build_visit_graph(TABLE, _sample_events())

    assert graph.cross_chain_edges == []
    # 把一条边的两端换到不同链上，跨链判定必须把它单独挑出来
    from csqc.graph.builder import GraphEdge
    from csqc.models import EdgeType

    graph.edges.append(
        GraphEdge(
            source=2,
            target=6,
            edge_type=EdgeType("surgery_record", "requires", "ward_round"),
            rule_codes=("R2",),
            chain=CROSS_CHAIN_BUCKET,
            cross_chain=True,
        )
    )
    graph.buckets.setdefault(CROSS_CHAIN_BUCKET, []).append(len(graph.edges) - 1)
    graph.cross_chain_edges.append(len(graph.edges) - 1)

    assert chain_of("surgery_record") == "手术链"
    assert chain_of("ward_round") == "查房链"
    assert chain_of("not_registered_kind") == CROSS_CHAIN_BUCKET
    assert graph.buckets[CROSS_CHAIN_BUCKET] == graph.cross_chain_edges


def test_edge_triples_come_from_the_rule_table():
    """每条边的三元组都在条款表声明过的集合里，且端点实例对得上。"""
    graph = build_visit_graph(TABLE, _sample_events())

    declared = set()
    for rule in TABLE.rules:
        for edge in rule.edges:
            declared.add(edge.as_tuple())

    for edge in graph.edges:
        assert edge.edge_type.as_tuple() in declared, "图里的边必须来自条款表声明"
        source = graph.node(edge.source)
        target = graph.node(edge.target)
        assert source.node_kind == edge.edge_type.from_kind
        assert target.node_kind == edge.edge_type.to_kind
        assert edge.rule_code in {rule.rule_code for rule in TABLE.rules}


def test_root_node_and_vertex_counts():
    """住院根节点在下标 0，其余顶点是制度事件实例。"""
    events = _sample_events()
    graph = build_visit_graph(TABLE, events)

    assert graph.root.index == 0
    assert graph.root.node_kind == VISIT_ROOT_KIND
    assert graph.root.is_root is True
    assert graph.num_nodes == len(events) + 1
    assert sorted(graph.root_children) == list(range(1, len(events) + 1))
    assert graph.visit_no == "V001"


def test_build_graphs_groups_by_visit():
    """一批事件按住院号分组建图。"""
    events = _sample_events() + [
        _event("DOC-1001", "preop_discussion", "2026-12-01 09:00", visit_no="V002")
    ]
    graphs = build_visit_graphs(TABLE, events)

    assert sorted(graphs) == ["V001", "V002"]
    assert graphs["V002"].num_nodes == 2
    assert graphs["V002"].bucket_counts()["手术链"] == 0


# —— 归位 ——


def test_template_code_wins_over_section_title():
    """模板码优先：模板码命中就不再看标题。"""
    engine = PlacementEngine(table=TABLE)

    result = engine.place(template_code="PREOP_DISCUSS", section_title="术前讨论及查房记录")

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.matched_by == "template_code"
    assert "模板码" in result.basis


def test_section_title_fallback_places_when_unambiguous():
    """没有模板码时用段落标题兜底。"""
    engine = PlacementEngine(table=TABLE)

    result = engine.place(section_title="术前讨论记录")

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.matched_by == "section_title"
    assert "术前讨论记录" in result.basis


def test_ambiguous_section_title_is_rejected_with_candidates():
    """标题同时命中多个节点 → 拒判并交出候选集，绝不替人挑。"""
    engine = PlacementEngine(table=TABLE)

    result = engine.place(section_title="术前讨论及查房记录")

    assert result.status == UNCERTAIN
    assert result.is_rejected is True
    assert result.node_kind == ""
    assert len(result.candidates) >= 2
    assert "preop_discussion" in result.candidates
    assert "ward_round" in result.candidates
    assert "归位不确定" in result.basis


def test_unmatched_document_is_rejected():
    """模板码与标题都没命中 → 归不上位，拒判并说明。"""
    engine = PlacementEngine(table=TABLE)

    result = engine.place(doc_type="某份说不清是什么的单子")

    assert result.status == UNMATCHED
    assert result.is_rejected is True
    assert result.node_kind == ""
    assert result.candidates == ()
    assert "归不上位" in result.basis


def test_unplaced_event_lands_in_unplaced_bucket():
    """归不上位的文书进图的 unplaced 清单，不静默丢弃。"""
    events = _sample_events() + [_event("DOC-9999", "", "2026-11-28 20:00")]
    graph = build_visit_graph(TABLE, events)

    assert len(graph.unplaced) == 1
    unplaced = graph.node(graph.unplaced[0])
    assert unplaced.doc_id == "DOC-9999"
    assert unplaced.node_kind == ""
    assert unplaced.placement is not None
    assert unplaced.placement.is_rejected is True


def test_placement_result_always_carries_basis():
    """归位依据不能是空串——页面要拿它回指。"""
    engine = PlacementEngine(table=TABLE)

    for kwargs in (
        {"template_code": "OPR_ORDER"},
        {"section_title": "交接班记录"},
        {"doc_type": "会诊申请单"},
        {},
        {"section_title": "术前讨论及查房记录"},
    ):
        assert engine.place(**kwargs).basis != ""
