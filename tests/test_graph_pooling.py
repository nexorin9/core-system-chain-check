"""邻域汇聚的验收。

这组测试守两件事：

1. **结论对** —— 汇聚出来的制度执行链结论里，**簇外节点不出现在结论中**，
   且剔除原因写得出来；依赖成立与否、缺了哪些环节，都对得上条款表；
2. **与参考实现逐字段对齐** —— 簇外边过滤与簇间连边，本实现与参考实现
   （``torch_geometric/nn/pool/connect/filter_edges.py::filter_adj`` 与
   ``FilterEdges.forward``）出来的边、属性、批次向量**逐个相等**。

对照测试只在装了开发依赖（torch / torch-geometric）时跑；生产部署不装这两个
包，缺了就跳过而不是假装通过。
"""

from __future__ import annotations

import warnings
from datetime import datetime
from typing import List, Tuple

import pytest

from csqc.graph.builder import build_visit_graph
from csqc.graph.pooling import (
    connect_clusters,
    filter_adjacency,
    pool_chain_conclusion,
)
from csqc.graph.subgraph import EdgeIndex, k_hop_chain_neighborhood
from csqc.models import VisitDocEvent
from csqc.rules.schema import load_rule_table

TABLE = load_rule_table()


def _event(doc_id: str, node_kind: str, when: str) -> VisitDocEvent:
    """造一条事件。"""
    return VisitDocEvent(
        visit_no="V001",
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code="S001",
        template_code="",
        amend_flag=False,
        source_ref=f"batch:{doc_id}",
    )


def _mixed_graph():
    """一次住院，混着手术链 / 查房链 / 危急值链三种环节。"""
    events = [
        _event("DOC-0001", "preop_discussion", "2026-11-28 09:30"),
        _event("ORD-0001", "surgery_order", "2026-11-28 08:00"),
        _event("DOC-0002", "surgery_record", "2026-11-28 14:00"),
        _event("DOC-0003", "ward_round", "2026-11-28 09:00"),
        _event("LAB-0001", "critical_value_report", "2026-11-28 16:00"),
        _event("DOC-0004", "critical_value_receive", "2026-11-28 16:10"),
    ]
    return build_visit_graph(TABLE, events)


# —— 结论层 ——


def test_out_of_scope_nodes_do_not_appear_in_the_conclusion():
    """簇外节点不出现在结论里，且剔除原因写得出来。"""
    graph = _mixed_graph()
    all_nodes = list(range(1, graph.num_nodes))

    conclusion = pool_chain_conclusion(
        graph, all_nodes, "手术链", TABLE, center_doc_id="ORD-0001"
    )

    assert conclusion.chain == "手术链"
    assert conclusion.present_kinds == (
        "preop_discussion",
        "surgery_order",
        "surgery_record",
    )
    for cluster in conclusion.clusters:
        for member in cluster.members:
            assert graph.node(member).chain == "手术链"

    dropped_kinds = {item.node_kind for item in conclusion.dropped}
    assert "ward_round" in dropped_kinds
    assert "critical_value_report" in dropped_kinds
    assert "critical_value_receive" in dropped_kinds
    for item in conclusion.dropped:
        assert "不在" in item.reason and "适用范围" in item.reason


def test_links_report_satisfied_and_unsatisfied_dependencies():
    """成立的依赖与应有但未成立的依赖都要在结论里。"""
    graph = _mixed_graph()
    all_nodes = list(range(1, graph.num_nodes))

    conclusion = pool_chain_conclusion(graph, all_nodes, "手术链", TABLE)

    satisfied = {(link.from_kind, link.relation, link.to_kind) for link in conclusion.satisfied_links}
    assert ("preop_discussion", "precedes", "surgery_order") in satisfied
    assert ("surgery_record", "requires", "preop_discussion") in satisfied

    unsatisfied = {(link.from_kind, link.relation, link.to_kind) for link in conclusion.unsatisfied_links}
    assert ("preop_discussion", "precedes", "informed_consent") in unsatisfied
    assert ("surgery_record", "within", "surgeon_ward_round") in unsatisfied

    # 缺的第一层：直接后继没发生
    assert "informed_consent" in conclusion.missing_kinds
    assert "surgeon_ward_round" in conclusion.missing_kinds
    # 依赖成立的环节不该被算成缺环
    assert "surgery_order" not in conclusion.missing_kinds


def test_conclusion_summary_is_readable():
    """摘要一句话能直接显示在页面上。"""
    graph = _mixed_graph()
    conclusion = pool_chain_conclusion(
        graph, list(range(1, graph.num_nodes)), "手术链", TABLE
    )

    summary = conclusion.summary()
    assert "手术链" in summary
    assert "已发生环节" in summary


def test_pooling_from_a_k_hop_neighborhood():
    """从 k 跳邻域汇聚出来的结论只含本链环节。"""
    graph = _mixed_graph()

    neighborhood = k_hop_chain_neighborhood(graph, "手术链", num_hops=1)
    conclusion = pool_chain_conclusion(
        graph, neighborhood.subset, "手术链", TABLE
    )

    assert set(conclusion.present_kinds) <= {
        "preop_discussion",
        "surgery_order",
        "surgery_record",
    }
    assert conclusion.dropped == ()


# —— 参考实现对照（开发依赖，缺失即跳过）——

torch = pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
connect_mod = pytest.importorskip(
    "torch_geometric.nn.pool.connect.filter_edges",
    reason="对照测试需要开发依赖 torch-geometric",
)
select_mod = pytest.importorskip(
    "torch_geometric.nn.pool.select", reason="对照测试需要开发依赖 torch-geometric"
)

#: 对照用的固定输入（确定性）。批次向量按**顶点下标**索引，长度覆盖全图，
#: 与参考实现 ``batch[node_index]`` 的取法一致。
CASES: List[Tuple[str, List[int], List[int], List[int], List[int], List[int]]] = [
    # 名称, 起点, 终点, 保留顶点, 簇号, 批次
    ("单节点", [0, 1, 2], [1, 2, 3], [1, 2], [0, 0], [0, 1, 2, 3]),
    ("全保留", [0, 1, 2, 3], [1, 2, 3, 0], [0, 1, 2, 3], [0, 1, 2, 3], [0, 1, 2, 3]),
    ("部分剔除", [0, 1, 2, 3], [1, 2, 3, 4], [1, 3], [0, 1], [0, 1, 2, 3]),
    ("多簇", [0, 1, 2, 3], [1, 2, 3, 4], [0, 1, 2, 3], [0, 0, 1, 1], [0, 1, 2, 3]),
]

#: ``FilterEdges`` 的对照输入：参考实现硬性要求「每个簇只含一个节点」，
#: 所以这里另列一组一节点一簇的用例（多簇合并的语义由 ``filter_adj`` 那一组覆盖）。
FILTER_EDGES_CASES: List[
    Tuple[str, List[int], List[int], List[int], List[int], List[int]]
] = [
    ("保留两个", [0, 1, 2], [1, 2, 3], [1, 2], [0, 1], [0, 1, 2, 3]),
    ("全部保留", [0, 1, 2, 3], [1, 2, 3, 0], [0, 1, 2, 3], [0, 1, 2, 3], [0, 1, 2, 3]),
    ("部分剔除", [0, 1, 2, 3], [1, 2, 3, 4], [1, 3], [0, 1], [0, 1, 2, 3]),
]


@pytest.mark.parametrize(
    "name,src,dst,node_index,cluster_index,batch",
    CASES,
    ids=[case[0] for case in CASES],
)
def test_filter_adjacency_matches_reference(name, src, dst, node_index, cluster_index, batch):
    """簇外边过滤与参考实现 filter_adj 逐字段相等。"""
    edge_index = torch.tensor([src, dst], dtype=torch.long)
    edge_attr = torch.tensor(list(range(10, 10 + len(src))), dtype=torch.long)
    ref_index, ref_attr = connect_mod.filter_adj(
        edge_index,
        edge_attr,
        torch.tensor(node_index, dtype=torch.long),
        torch.tensor(cluster_index, dtype=torch.long),
        num_nodes=max(max(src), max(dst)) + 1,
    )

    mine_src, mine_dst, mine_attr, kept = filter_adjacency(
        EdgeIndex(src=src, dst=dst),
        node_index,
        cluster_index,
        num_nodes=max(max(src), max(dst)) + 1,
        edge_attr=list(range(10, 10 + len(src))),
    )

    assert mine_src == ref_index[0].tolist(), f"{name}: 簇空间起点不一致"
    assert mine_dst == ref_index[1].tolist(), f"{name}: 簇空间终点不一致"
    assert mine_attr == ref_attr.tolist(), f"{name}: 边属性过滤不一致"
    assert sum(kept) == len(mine_src), f"{name}: 保留掩码与保留边数对不上"


@pytest.mark.parametrize(
    "name,src,dst,node_index,cluster_index,batch",
    FILTER_EDGES_CASES,
    ids=[case[0] for case in FILTER_EDGES_CASES],
)
def test_connect_clusters_matches_reference(name, src, dst, node_index, cluster_index, batch):
    """簇间连边与批次向量与参考实现 FilterEdges 逐字段相等。"""
    num_nodes = max(max(src), max(dst)) + 1
    num_clusters = len(set(cluster_index))
    edge_index = torch.tensor([src, dst], dtype=torch.long)
    edge_attr = torch.tensor(list(range(10, 10 + len(src))), dtype=torch.long)
    select_output = select_mod.SelectOutput(
        node_index=torch.tensor(node_index, dtype=torch.long),
        num_nodes=num_nodes,
        cluster_index=torch.tensor(cluster_index, dtype=torch.long),
        num_clusters=num_clusters,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        ref = connect_mod.FilterEdges()(
            select_output,
            edge_index,
            edge_attr,
            torch.tensor(batch, dtype=torch.long),
        )

    mine = connect_clusters(
        EdgeIndex(src=src, dst=dst),
        node_index,
        cluster_index,
        num_clusters,
        num_nodes=num_nodes,
        edge_attr=list(range(10, 10 + len(src))),
        batch=batch,
        single_node_clusters=True,
    )

    assert mine.edge_index[0] == ref.edge_index[0].tolist(), f"{name}: 簇间边起点不一致"
    assert mine.edge_index[1] == ref.edge_index[1].tolist(), f"{name}: 簇间边终点不一致"
    assert mine.edge_attr == ref.edge_attr.tolist(), f"{name}: 簇间边属性不一致"
    assert mine.batch == ref.batch.tolist(), f"{name}: 批次向量不一致"


def test_connect_clusters_rejects_inconsistent_cluster_count():
    """簇数与簇号个数不一致必须报错（与参考实现同一道校验）。"""
    with pytest.raises(ValueError, match="簇数"):
        connect_clusters(
            EdgeIndex(src=[0], dst=[1]),
            node_index=[0],
            cluster_index=[0],
            num_clusters=2,
            single_node_clusters=True,
        )


def test_connect_clusters_allows_multi_node_clusters():
    """制度环节簇允许有多个成员（一次住院可能有几份同环节的文书）。

    参考实现的 ``FilterEdges`` 禁掉了这种用法，本产品的汇聚需要它，
    因此默认放开，只在簇号越界时报错。
    """
    pooled = connect_clusters(
        EdgeIndex(src=[0, 1, 2], dst=[1, 2, 3]),
        node_index=[0, 1, 2],
        cluster_index=[0, 0, 1],
        num_clusters=2,
        num_nodes=4,
        batch=[9, 9, 9, 9],
    )

    # 簇 0 = 顶点 0、1；簇 1 = 顶点 2。边 (0→1) 落在簇内自环，
    # 边 (1→2) 跨簇，边 (2→3) 的终点不在保留集里被丢掉。
    assert pooled.edge_index == ([0, 0], [0, 1])
    assert pooled.batch == [9, 9]

    with pytest.raises(ValueError, match="超出簇数范围"):
        connect_clusters(
            EdgeIndex(src=[0], dst=[1]),
            node_index=[0],
            cluster_index=[5],
            num_clusters=2,
        )


def test_filter_adjacency_without_cluster_index_keeps_one_cluster_per_node():
    """不给簇号时每个保留顶点自成一簇。"""
    mine_src, mine_dst, _attr, _kept = filter_adjacency(
        EdgeIndex(src=[0, 1, 2], dst=[1, 2, 3]),
        node_index=[1, 2],
    )

    # 保留 1、2 两个顶点：边 (0→1) 的起点不在保留集，边 (2→3) 的终点不在，
    # 只有边 (1→2) 两端都在保留集里。
    assert mine_src == [0]
    assert mine_dst == [1]
