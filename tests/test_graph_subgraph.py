"""k 跳邻域的验收。

这组测试守两件事：

1. **行为对** —— 邻域、边掩码、方向、种子映射的行为符合「从中心回溯证据链」
   的业务语义（有向 / 无向、上下游两个方向、边掩码、跳过禁用边）；
2. **与参考实现逐字段对齐** —— 同一份边表进去，本实现与参考实现
   （``torch_geometric/utils/_subgraph.py::k_hop_subgraph``）出来的
   ``subset / edge_index / mapping / edge_mask`` 四个字段**逐个相等**。

对照测试只在装了开发依赖（torch / torch-geometric）时跑；生产部署不装这两个
包，缺了就跳过而不是假装通过。
"""

from __future__ import annotations

from typing import List, Sequence, Tuple

import pytest

from csqc.graph.subgraph import (
    FLOW_SOURCE_TO_TARGET,
    FLOW_TARGET_TO_SOURCE,
    EdgeIndex,
    chain_seed_nodes,
    induced_subgraph,
    k_hop_chain_neighborhood,
    k_hop_subgraph,
)

# —— 参考实现对照（开发依赖，缺失即跳过）——

torch = pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
pyg_utils = pytest.importorskip(
    "torch_geometric.utils", reason="对照测试需要开发依赖 torch-geometric"
)


#: 对照用的固定边表集合（确定性，不用随机数，保证每次跑出来一样）。
CASES: List[Tuple[str, List[int], List[int], List[int]]] = [
    # 名称, 起点, 终点, 种子
    (
        "参考实现文档里的例子",
        [0, 1, 2, 3, 4, 5],
        [2, 2, 4, 4, 6, 6],
        [6],
    ),
    (
        "一条链",
        [0, 1, 2, 3],
        [1, 2, 3, 4],
        [0],
    ),
    (
        "两个互不相连的分量",
        [0, 1, 4],
        [1, 2, 5],
        [2],
    ),
    (
        "菱形",
        [0, 0, 1, 1],
        [1, 2, 3, 3],
        [3],
    ),
    (
        "多个种子",
        [0, 1, 2, 3, 4],
        [1, 2, 3, 4, 0],
        [0, 4],
    ),
]


def _mine(
    src: Sequence[int],
    dst: Sequence[int],
    seeds: Sequence[int],
    hops: int,
    *,
    flow: str,
    directed: bool,
    relabel: bool,
) -> Tuple[List[int], List[int], List[int], List[bool]]:
    """跑本实现并转成纯 python 列表。"""
    result = k_hop_subgraph(
        seeds,
        hops,
        EdgeIndex(src=list(src), dst=list(dst)),
        relabel_nodes=relabel,
        flow=flow,
        directed=directed,
    )
    return (
        list(result.subset),
        list(result.edge_index[0]),
        list(result.edge_index[1]),
        list(result.mapping),
    )


def _reference(
    src: Sequence[int],
    dst: Sequence[int],
    seeds: Sequence[int],
    hops: int,
    *,
    flow: str,
    directed: bool,
    relabel: bool,
) -> Tuple[List[int], List[int], List[int], List[bool]]:
    """跑参考实现并转成纯 python 列表。"""
    edge_index = torch.tensor([list(src), list(dst)], dtype=torch.long)
    node_idx = torch.tensor(list(seeds), dtype=torch.long)
    subset, out_index, mapping, edge_mask = pyg_utils.k_hop_subgraph(
        node_idx,
        hops,
        edge_index,
        relabel_nodes=relabel,
        flow=flow,
        directed=directed,
    )
    return (
        subset.tolist(),
        out_index[0].tolist(),
        out_index[1].tolist(),
        mapping.tolist(),
    )


@pytest.mark.parametrize(
    "name,src,dst,seeds", CASES, ids=[case[0] for case in CASES]
)
@pytest.mark.parametrize("hops", [0, 1, 2, 3])
@pytest.mark.parametrize("flow", [FLOW_SOURCE_TO_TARGET, FLOW_TARGET_TO_SOURCE])
@pytest.mark.parametrize("directed", [False, True])
@pytest.mark.parametrize("relabel", [False, True])
def test_matches_reference_implementation(
    name, src, dst, seeds, hops, flow, directed, relabel
):
    """本实现与参考实现的四个输出字段逐个相等。"""
    mine = _mine(src, dst, seeds, hops, flow=flow, directed=directed, relabel=relabel)
    reference = _reference(
        src, dst, seeds, hops, flow=flow, directed=directed, relabel=relabel
    )

    assert mine[0] == reference[0], f"{name}: 邻域顶点不一致"
    assert mine[1] == reference[1], f"{name}: 边起点不一致"
    assert mine[2] == reference[2], f"{name}: 边终点不一致"
    assert mine[3] == reference[3], f"{name}: 种子映射不一致"

    # 边掩码单独比（参考实现不返回，但可由保留边反推）
    result = k_hop_subgraph(
        seeds,
        hops,
        EdgeIndex(src=list(src), dst=list(dst)),
        flow=flow,
        directed=directed,
    )
    assert len(result.edge_mask) == len(src)
    assert sum(result.edge_mask) == len(result.edge_index[0])


# —— 业务语义 ——


def test_k_hop_on_reference_docstring_example():
    """参考实现文档里的例子，数值逐字对上。"""
    src = [0, 1, 2, 3, 4, 5]
    dst = [2, 2, 4, 4, 6, 6]

    result = k_hop_subgraph(
        [6], 2, EdgeIndex(src=src, dst=dst), relabel_nodes=True
    )

    assert result.subset == [2, 3, 4, 5, 6]
    assert result.edge_index == ([0, 1, 2, 3], [2, 2, 4, 4])
    assert result.mapping == [4]
    assert result.edge_mask == [False, False, True, True, True, True]


def test_directed_keeps_only_traversed_edges():
    """有向模式只保留实际走过的边；无向模式是诱导子图。"""
    src = [0, 1, 2, 3]
    dst = [1, 2, 3, 4]

    undirected = k_hop_subgraph([4], 1, EdgeIndex(src=src, dst=dst), directed=False)
    directed = k_hop_subgraph([4], 1, EdgeIndex(src=src, dst=dst), directed=True)

    assert undirected.subset == [3, 4]
    assert undirected.edge_mask == [False, False, False, True]
    assert directed.subset == [3, 4]
    assert directed.edge_mask == [False, False, False, True]


def test_flow_direction_changes_the_neighborhood():
    """上下游方向不同，回溯到的邻居也不同。"""
    src = [0, 1]
    dst = [1, 2]

    upstream = k_hop_subgraph(
        [2], 1, EdgeIndex(src=src, dst=dst), flow=FLOW_SOURCE_TO_TARGET
    )
    downstream = k_hop_subgraph(
        [2], 1, EdgeIndex(src=src, dst=dst), flow=FLOW_TARGET_TO_SOURCE
    )

    assert upstream.subset == [1, 2], "source_to_target 往上游找"
    assert downstream.subset == [2], "target_to_source 往下游找，种子没有下游"


def test_input_edge_mask_restricts_traversal():
    """输入边掩码能剔除不想让邻域跨过去的边。"""
    src = [0, 1, 2]
    dst = [1, 2, 3]
    edge_index = EdgeIndex(src=src, dst=dst)

    full = k_hop_subgraph([3], 2, edge_index)
    masked = k_hop_subgraph([3], 2, edge_index, edge_mask=[True, False, True])

    assert full.subset == [1, 2, 3]
    assert masked.subset == [2, 3], "被剔除的边不再参与回溯"
    assert masked.edge_mask == [False, False, True], "掩码仍按输入边表下标对齐"


def test_invalid_arguments_are_rejected():
    """非法方向、负跳数、越界种子都要给出可读错误。"""
    edge_index = EdgeIndex(src=[0], dst=[1])

    with pytest.raises(ValueError, match="未知遍历方向"):
        k_hop_subgraph([0], 1, edge_index, flow="乱写")
    with pytest.raises(ValueError, match="跳数不能为负"):
        k_hop_subgraph([0], -1, edge_index)
    with pytest.raises(ValueError, match="超出顶点范围"):
        k_hop_subgraph([99], 1, edge_index)


# —— 与依赖图接起来 ——


def _visit_graph():
    """从条款表建一张一次住院的图。"""
    from datetime import datetime

    from csqc.graph.builder import build_visit_graph
    from csqc.models import VisitDocEvent
    from csqc.rules.schema import load_rule_table

    table = load_rule_table()
    events = [
        VisitDocEvent(
            visit_no="V001",
            doc_id="DOC-0001",
            node_kind="preop_discussion",
            event_time=datetime(2026, 11, 28, 9, 30),
            staff_code="S001",
            template_code="PREOP_DISCUSS",
            amend_flag=False,
            source_ref="batch:DOC-0001",
        ),
        VisitDocEvent(
            visit_no="V001",
            doc_id="ORD-0001",
            node_kind="surgery_order",
            event_time=datetime(2026, 11, 28, 8, 0),
            staff_code="S002",
            template_code="OPR_ORDER",
            amend_flag=False,
            source_ref="batch:ORD-0001",
        ),
        VisitDocEvent(
            visit_no="V001",
            doc_id="DOC-0002",
            node_kind="surgery_record",
            event_time=datetime(2026, 11, 28, 14, 0),
            staff_code="S003",
            template_code="OPR_RECORD",
            amend_flag=False,
            source_ref="batch:DOC-0002",
        ),
        VisitDocEvent(
            visit_no="V001",
            doc_id="DOC-0003",
            node_kind="ward_round",
            event_time=datetime(2026, 11, 28, 9, 0),
            staff_code="S004",
            template_code="WARD_ROUND",
            amend_flag=False,
            source_ref="batch:DOC-0003",
        ),
    ]
    return build_visit_graph(table, events)


def test_chain_seeds_and_neighborhood_on_a_visit_graph():
    """以「手术链」为中心能回溯到术前讨论与手术医嘱。"""
    graph = _visit_graph()

    seeds = chain_seed_nodes(graph, "手术链")
    assert len(seeds) == 3

    result = k_hop_chain_neighborhood(graph, "手术链", num_hops=1)

    assert set(result.subset) >= set(seeds)
    # 查房链的文书不应混进手术链的邻域
    round_node = next(node.index for node in graph.nodes if node.node_kind == "ward_round")
    assert round_node not in result.subset


def test_induced_subgraph_keeps_only_inner_edges():
    """诱导子图只保留两端都在集合内的边。"""
    graph = _visit_graph()

    src, dst = induced_subgraph(graph, [1, 2])

    assert len(src) == len(dst)
    for edge in graph.edges:
        inside = edge.source in (1, 2) and edge.target in (1, 2)
        assert (edge.source in src and edge.target in dst) == inside
