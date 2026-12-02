"""证据三元组索引的验收。

这组测试守四件事：

1. **去重后条数 = 制度节点数** —— 同一制度节点的多次记录只留首次（官方文件
   未规定补记违规，补记只标记不判违规），采信的证据条数与制度节点数一致，
   落盘后重复写入不会多出第二条；
2. **边掩码分类正确** —— 每条边都分得清是采信还是剔除，剔除的四类原因
   （簇外制度 / 被补记版本 / 同环节后续版本 / 未归位）各归各的，页面回指
   时只展开采信文书；
3. **可回指** —— 每条证据带文书号、原文行号（或段落序号）与条款快照 ID，
   点得回原文行；取不到行号时不猜、不填 0；
4. **与参考实现逐字段对照** —— 索引的节点清单与三元组清单，与
   ``torch_geometric.llm.large_graph_indexer.LargeGraphIndexer`` 的
   ``from_triplets`` / ``get_unique_node_features`` / ``to_triplets`` 逐字
   相等（真装 torch-geometric，不是替身）。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from csqc.db import DB_FILENAME, init_db
from csqc.evidence.indexer import (
    EvidenceIndex,
    EvidenceIndexer,
    EvidenceTriplet,
    LineRef,
    MaskReason,
    build_evidence_index,
    index_visit_events,
    ordered_set,
    parse_line_no,
    parse_paragraph_no,
)
from csqc.evidence.snapshot import SnapshotStore
from csqc.models import VisitDocEvent
from csqc.rules.schema import load_rule_table


def _triplet(
    doc_id: str,
    node_kind: str,
    relation: str,
    *,
    event_time: str = "",
    source_ref: str = "",
    snapshot_id: str = "",
    amend_flag: bool = False,
) -> EvidenceTriplet:
    """造一条证据三元组。"""
    return EvidenceTriplet.make(
        doc_id,
        node_kind,
        relation,
        event_time=event_time,
        source_ref=source_ref,
        snapshot_id=snapshot_id,
        amend_flag=amend_flag,
    )


def _dt(text: str) -> datetime:
    """把 ``YYYY-MM-DD HH:MM:SS`` 文本转成 datetime。"""
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


def test_ordered_set_keeps_first_occurrence_order():
    """保序去重：顺序即「采信文书的先后」，不能用集合。"""
    assert ordered_set(["b", "a", "b", "c", "a"]) == ["b", "a", "c"]


def test_dedupe_by_node_count_equals_node_count():
    """同一制度节点的多次记录只留首次；去重后条目数 = 制度节点数。"""
    triplets = [
        _triplet("DOC-1", "preop_discussion", "precedes"),
        _triplet("DOC-2", "preop_discussion", "precedes"),
        _triplet("ORD-1", "surgery_order", "precedes"),
    ]
    index = EvidenceIndexer.from_triplets(triplets)

    adopted = index.dedupe_by_node()
    assert len(adopted) == 2, "两条制度节点，收敛后应剩两条采信证据"
    assert len(adopted) == index.node_count
    assert adopted["preop_discussion"].doc_id == "DOC-1", "同节点取首次"
    assert index.docs_for_node("preop_discussion") == ["DOC-1", "DOC-2"]
    assert index.for_node("surgery_order").doc_id == "ORD-1"


def test_from_triplets_dedupes_duplicate_edges_keeping_first():
    """重复的边只留第一次，不静默产生第二条。"""
    triplets = [
        _triplet("D1", "N1", "precedes"),
        _triplet("D1", "N1", "precedes"),
        _triplet("D2", "N1", "precedes"),
    ]
    index = EvidenceIndexer.from_triplets(triplets)
    assert index.triplet_count == 2
    assert index.unique_docs() == ["D1", "D2"]
    assert index.unique_node_kinds() == ["N1"]


def test_duplicate_triplet_in_constructor_is_rejected():
    """直接构造时重复三元组要报错，并点名重复的是哪一条。"""
    with pytest.raises(ValueError) as excinfo:
        EvidenceIndexer(
            ["D1"],
            ["N1"],
            [
                _triplet("D1", "N1", "precedes"),
                _triplet("D1", "N1", "precedes"),
            ],
        )
    assert "必须唯一" in str(excinfo.value)
    assert "D1" in str(excinfo.value)


def test_duplicate_doc_id_is_rejected():
    """文书号清单必须唯一，否则回指说不清回哪一份。"""
    with pytest.raises(ValueError, match="文书号清单必须唯一"):
        EvidenceIndexer(["D1", "D1"], ["N1"], [])


def test_evidence_points_back_to_source_line():
    """每条证据带文书号与原文行号。"""
    item = _triplet(
        "DOC-1",
        "preop_discussion",
        "precedes",
        source_ref="batch_sample.xlsx#行12",
    )
    assert item.line_no == 12
    assert item.pointer == "DOC-1 第 12 行"
    assert item.source_ref == "batch_sample.xlsx#行12"


def test_missing_line_number_is_not_guessed():
    """取不到行号就空着，不填 0、不猜。"""
    item = _triplet("DOC-1", "x", "precedes", source_ref="batch_sample.xlsx")
    assert item.line_no is None
    assert item.pointer == "DOC-1"
    assert parse_line_no("") is None
    assert parse_line_no("batch_sample.xlsx#行0") == 0


def test_first_record_is_chosen_by_event_time_not_insertion_order():
    """「首次」按事件时间取，不按入库顺序。

    否则证据抽屉指向的文书可能和判定时采信的那份不是同一份。
    """
    triplets = [
        _triplet(
            "DOC-LATE",
            "preop_discussion",
            "precedes",
            event_time="2026-11-28 09:30:00",
            source_ref="b.xlsx#行9",
        ),
        _triplet(
            "DOC-EARLY",
            "preop_discussion",
            "precedes",
            event_time="2026-11-28 08:00:00",
            source_ref="b.xlsx#行3",
        ),
    ]
    index = EvidenceIndexer.from_triplets(triplets)
    assert index.dedupe_by_node()["preop_discussion"].doc_id == "DOC-EARLY"
    assert index.for_node("preop_discussion").doc_id == "DOC-EARLY"


def test_adopted_evidence_agrees_with_judge_kernel_dedupe():
    """证据层采信的那条，必须与判定内核判的是同一条文书。"""
    from datetime import datetime

    from csqc.judge.context import build_visit_context
    from csqc.models import VisitDocEvent

    events = [
        VisitDocEvent(
            "V001",
            "DOC-LATE",
            "preop_discussion",
            datetime(2026, 11, 28, 9, 30),
            "S001",
            "",
            False,
            "b.xlsx#行9",
        ),
        VisitDocEvent(
            "V001",
            "DOC-EARLY",
            "preop_discussion",
            datetime(2026, 11, 28, 8, 0),
            "S002",
            "",
            False,
            "b.xlsx#行3",
        ),
    ]
    ctx = build_visit_context("V001", events, dept_code="0703")

    index = EvidenceIndexer.from_triplets(
        [
            _triplet(
                event.doc_id,
                event.node_kind,
                "precedes",
                event_time=event.event_time.strftime("%Y-%m-%d %H:%M:%S"),
                source_ref=event.source_ref,
            )
            for event in events
        ]
    )
    assert index.for_node("preop_discussion").doc_id == ctx.dedup.first(
        "preop_discussion"
    ).doc_id


def test_nodes_for_doc_lists_every_node():
    """一份文书可能落在多个制度节点上，反查要全。"""
    index = EvidenceIndexer.from_triplets(
        [
            _triplet("D1", "N1", "precedes"),
            _triplet("D1", "N2", "requires"),
        ]
    )
    assert index.nodes_for_doc("D1") == ["N1", "N2"]
    assert index.nodes_for_doc("D-missing") == []


def test_pointer_for_missing_node_is_empty_string():
    """节点不在索引里时指针为空串，不返回 None 混进字符串拼接。"""
    index = EvidenceIndexer.from_triplets([_triplet("D1", "N1", "precedes")])
    assert index.pointer_for("N1") == "D1"
    assert index.pointer_for("N-missing") == ""


def test_matches_reference_implementation():
    """与参考实现的索引语义逐字段对照。

    参考实现（``torch_geometric.llm.large_graph_indexer``）把三元组视作
    ``(源节点, 关系, 目标节点)``，本产品把文书当源、制度节点当目标；组织
    方式（节点清单保序去重、边保序去重、按 id 取回）必须与它一致。
    """
    pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
    indexer_mod = pytest.importorskip(
        "torch_geometric.llm.large_graph_indexer",
        reason="对照测试需要开发依赖 torch-geometric",
    )

    triplets = [
        _triplet("DOC-1", "preop_discussion", "precedes", source_ref="b.xlsx#行3"),
        _triplet("DOC-2", "preop_discussion", "precedes", source_ref="b.xlsx#行4"),
        _triplet("ORD-1", "surgery_order", "precedes", source_ref="b.xlsx#行5"),
        _triplet("ORD-1", "surgery_order", "requires", source_ref="b.xlsx#行5"),
    ]
    index = EvidenceIndexer.from_triplets(triplets)
    reference = indexer_mod.LargeGraphIndexer.from_triplets(
        [item.to_reference_triplet() for item in triplets]
    )

    # 节点清单（文书 + 制度节点混排）逐字相等
    assert index.unique_ids() == reference.get_unique_node_features()
    # 三元组清单逐字相等
    assert list(index.to_reference_triplets()) == list(reference.to_triplets())
    # 制度节点一侧单独取回也对齐
    node_kinds = set(index.unique_node_kinds())
    assert [
        item for item in reference.get_unique_node_features() if item in node_kinds
    ] == index.unique_node_kinds()


def test_reference_dedup_semantics_match():
    """参考实现对重复边的处理（保序去重、只留第一次）与本实现一致。"""
    pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
    indexer_mod = pytest.importorskip(
        "torch_geometric.llm.large_graph_indexer",
        reason="对照测试需要开发依赖 torch-geometric",
    )

    triplets = [
        _triplet("D1", "N1", "precedes"),
        _triplet("D1", "N1", "precedes"),
        _triplet("D2", "N1", "precedes"),
    ]
    index = EvidenceIndexer.from_triplets(triplets)
    reference = indexer_mod.LargeGraphIndexer.from_triplets(
        [item.to_reference_triplet() for item in triplets]
    )

    assert index.triplet_count == len(list(reference.to_triplets()))
    assert index.unique_ids() == reference.get_unique_node_features()


# —— 边掩码 ——


def _masked_index() -> EvidenceIndex:
    """造一份带四类剔除原因的证据索引。

    一次住院里的六个文书：

    * ``DOC-1`` —— 术前讨论首次记录，采信；
    * ``DOC-2`` —— 术前讨论的后续版本（带补记标记），被补记版本；
    * ``DOC-3`` —— 术前讨论的再后续版本（不带补记），同环节后续版本；
    * ``ORD-1`` —— 手术医嘱，但本科室不适用这一环，簇外制度；
    * ``DOC-4`` —— 归位不确定的文书，未归位；
    * ``ORD-2`` —— 手术医嘱首次记录，采信。
    """
    triplets = [
        _triplet(
            "DOC-1",
            "preop_discussion",
            "precedes",
            event_time="2026-11-28 08:00:00",
            source_ref="batch.xlsx#行3",
        ),
        _triplet(
            "DOC-2",
            "preop_discussion",
            "precedes",
            event_time="2026-11-28 09:00:00",
            source_ref="batch.xlsx#行4",
            amend_flag=True,
        ),
        _triplet(
            "DOC-3",
            "preop_discussion",
            "precedes",
            event_time="2026-11-28 10:00:00",
            source_ref="batch.xlsx#行5",
        ),
        _triplet(
            "ORD-1",
            "surgery_order",
            "precedes",
            event_time="2026-11-28 07:00:00",
            source_ref="batch.xlsx#行6",
        ),
        _triplet(
            "DOC-4",
            "ward_round",
            "precedes",
            event_time="2026-11-28 11:00:00",
            source_ref="batch.xlsx#行7",
        ),
        _triplet(
            "ORD-2",
            "surgery_order",
            "precedes",
            event_time="2026-11-28 07:30:00",
            source_ref="batch.xlsx#行8",
        ),
    ]
    return build_evidence_index(
        triplets,
        applicable_kinds={"preop_discussion", "surgery_order"},
        unplaced_docs={"DOC-4"},
        out_of_scope_docs={"ORD-1"},
        amended_docs={"DOC-2"},
    )


def test_mask_classifies_every_drop_reason():
    """四类剔除原因各归各的，采信的归采信。"""
    index = _masked_index()
    by_doc = {edge.doc_id: edge for edge in index.edges}

    assert by_doc["DOC-1"].reason is MaskReason.ADOPTED
    assert by_doc["ORD-2"].reason is MaskReason.ADOPTED
    assert by_doc["DOC-2"].reason is MaskReason.AMENDED_VERSION
    assert by_doc["DOC-3"].reason is MaskReason.SUPERSEDED
    assert by_doc["ORD-1"].reason is MaskReason.OUT_OF_SCOPE
    assert by_doc["DOC-4"].reason is MaskReason.UNPLACED


def test_mask_counts_add_up_to_total_edges():
    """各分类条数加起来 = 边总数，不多不少。"""
    index = _masked_index()
    counts = index.mask_counts()
    assert sum(counts.values()) == len(index.edges)
    assert counts[MaskReason.ADOPTED.value] == 2
    assert counts[MaskReason.OUT_OF_SCOPE.value] == 1
    assert counts[MaskReason.AMENDED_VERSION.value] == 1
    assert counts[MaskReason.SUPERSEDED.value] == 1
    assert counts[MaskReason.UNPLACED.value] == 1


def test_only_adopted_edges_are_expanded():
    """页面回指时只展开采信文书；剔除的边不混进去。"""
    index = _masked_index()
    adopted_docs = index.adopted_doc_ids
    assert adopted_docs == ["DOC-1", "ORD-2"]
    assert all(edge.adopted for edge in index.adopted_edges)
    assert not any(edge.adopted for edge in index.dropped_edges)


def test_dropped_edges_keep_a_readable_reason():
    """每条剔除的边都写明为什么剔除，不静默消失。"""
    index = _masked_index()
    details = {edge.doc_id: edge.detail for edge in index.dropped_edges}
    assert "簇外" in details["ORD-1"]
    assert "补记版本" in details["DOC-2"]
    assert "DOC-1" in details["DOC-2"], "剔除原因要点名采信的是哪一份"
    assert "DOC-1" in details["DOC-3"]
    assert "归位" in details["DOC-4"]
    assert all(detail for detail in details.values())


def test_edge_mask_is_aligned_with_edge_list():
    """边掩码是与边表同序的布尔序列（与参考实现 filter_adj 的保留掩码同构）。"""
    index = _masked_index()
    mask = index.edge_mask
    assert len(mask) == len(index.edges)
    assert mask == tuple(edge.adopted for edge in index.edges)
    assert mask.count(True) == len(index.adopted_edges)


def test_out_of_scope_wins_over_adoption():
    """科室范围外的文书即使是该环节首次记录，也不进结论。"""
    index = build_evidence_index(
        [
            _triplet(
                "ORD-1",
                "surgery_order",
                "precedes",
                event_time="2026-11-28 07:00:00",
            )
        ],
        out_of_scope_docs={"ORD-1"},
    )
    assert index.edges[0].reason is MaskReason.OUT_OF_SCOPE
    assert index.adopted_edges == ()


# —— 去重条数 ——


def test_adopted_count_equals_node_count():
    """去重后采信的条目数 = 制度节点数（剔除的文书不占名额）。"""
    index = _masked_index()
    adopted = index.adopted_by_node()
    assert len(adopted) == index.node_count
    assert index.node_count == 2, "簇外与未归位的环节不计入覆盖到的制度节点"
    assert set(adopted) == {"preop_discussion", "surgery_order"}
    assert adopted["preop_discussion"].doc_id == "DOC-1"
    assert adopted["surgery_order"].doc_id == "ORD-2"
    assert len(index.adopted_doc_ids) == index.node_count


def test_adopted_count_equals_node_count_when_nothing_is_excluded():
    """没有剔除项时，采信条数 = 索引里的制度节点数。"""
    index = build_evidence_index(
        [
            _triplet("DOC-1", "preop_discussion", "precedes"),
            _triplet("DOC-2", "preop_discussion", "precedes"),
            _triplet("ORD-1", "surgery_order", "precedes"),
        ]
    )
    assert index.node_count == index.indexer.node_count
    assert len(index.adopted_by_node()) == index.indexer.node_count


def test_adopted_takes_earliest_record_not_insertion_order():
    """采信的是时间最早的那份，与判定内核的去重口径一致。"""
    index = build_evidence_index(
        [
            _triplet(
                "DOC-LATE",
                "preop_discussion",
                "precedes",
                event_time="2026-11-28 09:30:00",
                source_ref="b.xlsx#行9",
            ),
            _triplet(
                "DOC-EARLY",
                "preop_discussion",
                "precedes",
                event_time="2026-11-28 08:00:00",
                source_ref="b.xlsx#行3",
            ),
        ]
    )
    assert index.adopted_by_node()["preop_discussion"].doc_id == "DOC-EARLY"
    reasons = {edge.doc_id: edge.reason for edge in index.edges}
    assert reasons["DOC-EARLY"] is MaskReason.ADOPTED
    assert reasons["DOC-LATE"] is MaskReason.SUPERSEDED


# —— 原文行号回指 ——


def test_line_ref_carries_doc_line_and_snapshot():
    """回指带三样：文书号、原文行号、条款快照 ID。"""
    index = build_evidence_index(
        [
            _triplet(
                "DOC-1",
                "preop_discussion",
                "precedes",
                event_time="2026-11-28 08:00:00",
                source_ref="batch.xlsx#行17",
                snapshot_id="snap-abc123",
            )
        ]
    )
    ref = index.line_ref("DOC-1")
    assert ref is not None
    assert ref.doc_id == "DOC-1"
    assert ref.line_no == 17
    assert ref.snapshot_id == "snap-abc123"
    assert ref.pointer == "DOC-1 第 17 行"
    assert ref.has_locator is True


def test_paragraph_no_is_the_fallback_locator():
    """拿不到行号但有段落序号时，回指退到段落，不填 0、不猜。"""
    index = build_evidence_index(
        [
            _triplet(
                "DOC-1",
                "preop_discussion",
                "precedes",
                source_ref="batch.xlsx#行17#段3",
            )
        ]
    )
    ref = index.line_ref("DOC-1")
    assert ref.line_no == 17
    assert ref.paragraph_no == 3
    assert ref.pointer == "DOC-1 第 17 行"

    only_paragraph = LineRef(doc_id="DOC-9", paragraph_no=3)
    assert only_paragraph.pointer == "DOC-9 第 3 段"
    assert only_paragraph.has_locator is True


def test_missing_locator_is_not_guessed():
    """行号与段落序号都取不到时，只显示文书号。"""
    index = build_evidence_index(
        [_triplet("DOC-1", "preop_discussion", "precedes", source_ref="db_view:v_ip_doc#D1")]
    )
    ref = index.line_ref("DOC-1")
    assert ref.line_no is None
    assert ref.paragraph_no is None
    assert ref.has_locator is False
    assert ref.pointer == "DOC-1"
    assert parse_line_no("") is None
    assert parse_paragraph_no("") is None
    assert parse_paragraph_no("batch.xlsx#行3") is None


def test_pointer_for_node_points_at_adopted_record():
    """按制度节点取指针，指的是采信的那一份。"""
    index = _masked_index()
    assert index.pointer_for("preop_discussion") == "DOC-1 第 3 行"
    assert index.pointer_for("不存在的环节") == ""


# —— 落盘去重 ——


@pytest.fixture
def store(tmp_path) -> SnapshotStore:
    connection = init_db(tmp_path / DB_FILENAME)
    yield SnapshotStore(connection)
    connection.close()


def test_store_evidence_index_dedupes_on_disk(store):
    """同一住院重复落盘不产生第二条；落盘条数 = 边数。"""
    index = _masked_index()
    first = store.store_evidence_index("V001", index)
    second = store.store_evidence_index("V001", index)

    assert first == len(index.edges)
    assert second == 0, "重复落盘不应新增行"

    rows = store.evidence_rows("V001")
    assert len(rows) == len(index.edges)
    assert len({(row["doc_id"], row["node_kind"], row["relation"]) for row in rows}) == len(
        rows
    ), "边的稳定键必须唯一"


def test_stored_evidence_keeps_mask_and_locator(store):
    """掩码分类与回指信息落盘后原样取回（重启后不丢）。"""
    index = _masked_index()
    store.store_evidence_index("V001", index)

    rebuilt = store.evidence_index("V001")
    assert rebuilt.mask_counts() == index.mask_counts()
    assert rebuilt.edge_mask == index.edge_mask
    assert rebuilt.adopted_doc_ids == index.adopted_doc_ids

    dropped = {edge.doc_id: edge.reason for edge in rebuilt.dropped_edges}
    assert dropped["ORD-1"] is MaskReason.OUT_OF_SCOPE
    assert dropped["DOC-2"] is MaskReason.AMENDED_VERSION

    ref = rebuilt.line_ref("DOC-1")
    assert ref.line_no == 3
    assert ref.pointer == "DOC-1 第 3 行"


# —— 业务入口 ——


def test_index_visit_events_reads_scope_and_placement():
    """按事件建索引时，科室范围外与归位不确定的文书分别归到各自的原因。"""
    table = load_rule_table()
    events = [
        VisitDocEvent(
            visit_no="V001",
            doc_id="DOC-1",
            node_kind="preop_discussion",
            event_time=_dt("2026-11-28 08:00:00"),
            staff_code="S001",
            template_code="",
            amend_flag=False,
            source_ref="batch.xlsx#行3",
        ),
        VisitDocEvent(
            visit_no="V001",
            doc_id="DOC-2",
            node_kind="preop_discussion",
            event_time=_dt("2026-11-28 09:00:00"),
            staff_code="S001",
            template_code="",
            amend_flag=True,
            source_ref="batch.xlsx#行4",
        ),
    ]
    index = index_visit_events(events, table)

    by_doc = {edge.doc_id: edge for edge in index.edges}
    assert by_doc["DOC-1"].reason is MaskReason.ADOPTED
    assert by_doc["DOC-2"].reason is MaskReason.AMENDED_VERSION
    assert index.adopted_by_node()["preop_discussion"].doc_id == "DOC-1"
    assert index.line_ref("DOC-1").line_no == 3


# —— 与参考实现语义对照 ——


def test_masked_index_still_matches_reference_edge_and_node_lists():
    """加掩码不改变索引的组织方式：边清单与节点清单仍与参考实现逐字相等。"""
    pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
    indexer_mod = pytest.importorskip(
        "torch_geometric.llm.large_graph_indexer",
        reason="对照测试需要开发依赖 torch-geometric",
    )

    index = _masked_index()
    triplets = list(index.indexer.to_triplets())
    reference = indexer_mod.LargeGraphIndexer.from_triplets(
        [item.to_reference_triplet() for item in triplets]
    )

    assert index.indexer.unique_ids() == reference.get_unique_node_features()
    assert list(index.indexer.to_reference_triplets()) == list(
        reference.to_triplets()
    )
    assert index.indexer.triplet_count == len(list(reference.to_triplets()))


def test_reference_dedup_keeps_first_edge_and_our_mask_agrees():
    """参考实现对重复边只留第一条；本实现的采信边与它指向同一条。"""
    pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
    indexer_mod = pytest.importorskip(
        "torch_geometric.llm.large_graph_indexer",
        reason="对照测试需要开发依赖 torch-geometric",
    )

    triplets = [
        _triplet("D1", "N1", "precedes", event_time="2026-11-28 08:00:00"),
        _triplet("D1", "N1", "precedes", event_time="2026-11-28 08:00:00"),
        _triplet("D2", "N1", "precedes", event_time="2026-11-28 09:00:00"),
    ]
    index = build_evidence_index(triplets)
    reference = indexer_mod.LargeGraphIndexer.from_triplets(
        [item.to_reference_triplet() for item in triplets]
    )

    reference_edges = list(reference.to_triplets())
    assert index.indexer.triplet_count == len(reference_edges)
    adopted = index.adopted_edges
    assert len(adopted) == 1
    assert adopted[0].triplet.to_reference_triplet() == reference_edges[0]
