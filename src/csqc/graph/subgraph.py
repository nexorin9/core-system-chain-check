"""k 跳邻域子图：从一次手术、一次危急值这类中心回溯证据链。

这一段是「为什么这条断点成立」的地理底图——点一个中心节点，把围着它的
证据链整段捞出来，质控员在页面上看得见「术前讨论在哪、手术医嘱在哪、
两者差了多少分钟」。

算法与参考实现（``torch_geometric/utils/_subgraph.py::k_hop_subgraph``）
**逐字段对齐**，同一份边表进去，出来的 ``subset / edge_index / mapping /
edge_mask`` 四个字段逐个相等（见 ``tests/test_graph_subgraph.py`` 的对照
测试）。生产代码不引 torch——torch 只在开发依赖里，跑对照测试时用。

对齐要点（与参考实现一致，改动时别走样）：

* ``flow`` 决定沿边往哪个方向找邻居：``source_to_target`` 从种子往**上游**
  找（即找指向种子的那些边），``target_to_source`` 往**下游**找；
* ``directed=False`` 时返回的子图是**诱导子图**（两端都在邻域内的边全部保留），
  ``directed=True`` 时只保留遍历过程中**实际走过**的边；
* ``mapping`` 是种子节点在（升序）邻域里的下标，``relabel_nodes=True`` 时
  边下标按这个重排。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .builder import VisitGraph

#: 邻域遍历方向：沿边往上游找（找指向种子的边）。
FLOW_SOURCE_TO_TARGET = "source_to_target"
#: 邻域遍历方向：沿边往下游找（找种子指向的边）。
FLOW_TARGET_TO_SOURCE = "target_to_source"


@dataclass(frozen=True)
class EdgeIndex:
    """紧凑的边表。

    Attributes:
        src: 每条边的起点顶点下标（对应 ``edge_index[0]``）。
        dst: 每条边的终点顶点下标（对应 ``edge_index[1]``）。
        num_nodes: 顶点数；``None`` 时按最大下标 + 1 推。
    """

    src: List[int]
    dst: List[int]
    num_nodes: Optional[int] = None

    @property
    def num_edges(self) -> int:
        """边数。"""
        return len(self.src)

    def as_pair(self) -> Tuple[List[int], List[int]]:
        """转成 ``(edge_index[0], edge_index[1])`` 两行。"""
        return (list(self.src), list(self.dst))

    def resolved_num_nodes(self) -> int:
        """实际顶点数。"""
        if self.num_nodes is not None:
            return self.num_nodes
        if not self.src:
            return 0
        return max(max(self.src), max(self.dst)) + 1

    @classmethod
    def from_graph(cls, graph: VisitGraph) -> "EdgeIndex":
        """从依赖图取边表。"""
        src, dst = graph.edge_index()
        return cls(src=list(src), dst=list(dst), num_nodes=graph.num_nodes)


@dataclass(frozen=True)
class KHopResult:
    """k 跳邻域的结果。

    Attributes:
        subset: 邻域内的顶点下标，**升序**。
        edge_index: 邻域内的边，``(起点列表, 终点列表)``；``relabel_nodes``
            为真时按 ``subset`` 重排。
        mapping: 每个种子节点在 ``subset`` 里的下标（与种子列表同序）。
        edge_mask: 长度等于输入边数的布尔掩码，标出哪些边被保留。
    """

    subset: List[int]
    edge_index: Tuple[List[int], List[int]]
    mapping: List[int]
    edge_mask: List[bool]

    @property
    def num_nodes(self) -> int:
        """邻域顶点数。"""
        return len(self.subset)

    @property
    def num_edges(self) -> int:
        """邻域边数。"""
        return len(self.edge_index[0])


def k_hop_subgraph(
    node_idx: Sequence[int],
    num_hops: int,
    edge_index: EdgeIndex,
    *,
    relabel_nodes: bool = False,
    num_nodes: Optional[int] = None,
    flow: str = FLOW_SOURCE_TO_TARGET,
    directed: bool = False,
    edge_mask: Optional[Sequence[bool]] = None,
) -> KHopResult:
    """取种子节点周围的 k 跳邻域。

    Args:
        node_idx: 种子顶点下标。
        num_hops: 跳数。
        edge_index: 边表。
        relabel_nodes: 是否把边下标重排到邻域内的连续下标。
        num_nodes: 顶点数；缺省按边表最大下标 + 1 推。
        flow: 遍历方向，见 :data:`FLOW_SOURCE_TO_TARGET`。
        directed: ``True`` 时只保留遍历实际走过的边；``False`` 时返回诱导子图。
        edge_mask: 输入边掩码；给定时只有被标记的边参与遍历，返回的
            ``edge_mask`` 仍按**输入边表**的下标对齐。

    Returns:
        :class:`KHopResult`。

    Raises:
        ValueError: ``flow`` 取值非法，或 ``num_hops`` 为负。
    """
    if flow not in (FLOW_SOURCE_TO_TARGET, FLOW_TARGET_TO_SOURCE):
        raise ValueError(
            f"未知遍历方向 {flow!r}，只支持 "
            f"{FLOW_SOURCE_TO_TARGET} / {FLOW_TARGET_TO_SOURCE}"
        )
    if num_hops < 0:
        raise ValueError(f"跳数不能为负：{num_hops}")

    src_all = list(edge_index.src)
    dst_all = list(edge_index.dst)
    total_nodes = num_nodes if num_nodes is not None else edge_index.resolved_num_nodes()

    # 输入边掩码：把被剔除的边先摘掉，但保留它们在原边表里的下标，
    # 返回的 edge_mask 仍按原边表对齐。
    if edge_mask is None:
        positions = list(range(len(src_all)))
    else:
        positions = [i for i, keep in enumerate(edge_mask) if keep]
    src = [src_all[i] for i in positions]
    dst = [dst_all[i] for i in positions]
    edge_count = len(src)

    seeds = [int(i) for i in node_idx]
    for seed in seeds:
        if seed < 0 or seed >= max(total_nodes, 1):
            raise ValueError(f"种子顶点下标 {seed} 超出顶点范围（{total_nodes}）")

    # 与参考实现一致：flow 决定 row / col 的含义。
    if flow == FLOW_TARGET_TO_SOURCE:
        row, col = src, dst
    else:
        row, col = dst, src

    node_mask = [False] * total_nodes
    preserved = [False] * edge_count

    subsets: List[List[int]] = [list(seeds)]
    for _ in range(num_hops):
        node_mask = [False] * total_nodes
        for node in subsets[-1]:
            node_mask[node] = True
        hop_mask = [node_mask[r] for r in row]
        preserved = [a or b for a, b in zip(preserved, hop_mask)]
        subsets.append([col[i] for i in range(edge_count) if hop_mask[i]])

    flat = [node for group in subsets for node in group]
    subset = sorted(set(flat))
    position_of = {node: index for index, node in enumerate(subset)}
    mapping = [position_of.get(seed, -1) for seed in seeds]

    node_mask = [False] * total_nodes
    for node in subset:
        node_mask[node] = True

    if directed:
        final_mask = preserved
    else:
        final_mask = [node_mask[r] and node_mask[c] for r, c in zip(row, col)]

    kept_positions = [positions[i] for i in range(edge_count) if final_mask[i]]
    out_src = [src_all[i] for i in kept_positions]
    out_dst = [dst_all[i] for i in kept_positions]

    if relabel_nodes:
        relabel = [-1] * total_nodes
        for index, node in enumerate(subset):
            relabel[node] = index
        out_src = [relabel[node] for node in out_src]
        out_dst = [relabel[node] for node in out_dst]

    full_mask = [False] * len(src_all)
    for i in range(edge_count):
        if final_mask[i]:
            full_mask[positions[i]] = True

    return KHopResult(
        subset=subset,
        edge_index=(out_src, out_dst),
        mapping=mapping,
        edge_mask=full_mask,
    )


def chain_seed_nodes(graph: VisitGraph, chain: str) -> List[int]:
    """取某条制度链下的顶点，作为邻域检索的种子。

    「以一次手术为中心」就是把手术链的顶点当种子；「一次危急值」同理。
    """
    return [node.index for node in graph.nodes_of_chain(chain)]


def k_hop_chain_neighborhood(
    graph: VisitGraph,
    chain: str,
    num_hops: int = 1,
    *,
    flow: str = FLOW_SOURCE_TO_TARGET,
    directed: bool = False,
) -> KHopResult:
    """以一条制度链为中心回溯邻域。

    Args:
        graph: 一次住院的依赖图。
        chain: 制度链名，如 ``手术链``。
        num_hops: 跳数。
        flow: 遍历方向。
        directed: 是否只保留走过的边。

    Returns:
        :class:`KHopResult`。
    """
    seeds = chain_seed_nodes(graph, chain)
    return k_hop_subgraph(
        seeds,
        num_hops,
        EdgeIndex.from_graph(graph),
        num_nodes=graph.num_nodes,
        flow=flow,
        directed=directed,
    )


def induced_subgraph(
    graph: VisitGraph,
    subset: Iterable[int],
) -> Tuple[List[int], List[int]]:
    """取指定顶点集合的诱导子图（两端都在集合内的边全部保留）。

    Args:
        graph: 依赖图。
        subset: 顶点下标集合。

    Returns:
        ``(起点列表, 终点列表)``。
    """
    keep = set(int(i) for i in subset)
    src: List[int] = []
    dst: List[int] = []
    for edge in graph.edges:
        if edge.source in keep and edge.target in keep:
            src.append(edge.source)
            dst.append(edge.target)
    return (src, dst)


def edge_type_index(graph: VisitGraph) -> Dict[Tuple[int, int], str]:
    """边的两端 → 边类型三元组的字符串形式（页面画链图用）。"""
    return {
        (edge.source, edge.target): "/".join(edge.edge_type.as_tuple())
        for edge in graph.edges
    }
