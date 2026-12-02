"""制度执行链的图算子层。

三个模块按「归位 → 建图 → 邻域 → 汇聚」的顺序用：

* :mod:`csqc.graph.placement` —— 文书归位（模板码优先、段落标题兜底、
  歧义拒判）；
* :mod:`csqc.graph.builder` —— 建图（住院根节点 + 制度事件顶点 + 边类型
  三元组 + 制度链分桶）；
* :mod:`csqc.graph.subgraph` —— k 跳邻域（回溯一次手术 / 一次危急值的
  证据链）；
* :mod:`csqc.graph.pooling` —— 邻域汇聚成一条制度执行链结论。

本层**不引入模型**，结论全部可按事件数据逐条回放。
"""

from .builder import (
    CHAIN_NAMES,
    CHAIN_OF_NODE,
    CROSS_CHAIN_BUCKET,
    VISIT_ROOT_KIND,
    GraphEdge,
    GraphNode,
    VisitGraph,
    build_visit_graph,
    build_visit_graphs,
    chain_of,
)
from .placement import (
    OUT_OF_SCOPE,
    PLACED,
    UNCERTAIN,
    UNMATCHED,
    PlacementEngine,
    PlacementResult,
    place_events,
)
from .pooling import (
    ChainConclusion,
    ClusterInfo,
    DependencyLink,
    DroppedNode,
    PooledGraph,
    connect_clusters,
    filter_adjacency,
    pool_chain_conclusion,
)
from .subgraph import (
    FLOW_SOURCE_TO_TARGET,
    FLOW_TARGET_TO_SOURCE,
    EdgeIndex,
    KHopResult,
    chain_seed_nodes,
    induced_subgraph,
    k_hop_chain_neighborhood,
    k_hop_subgraph,
)

__all__ = [
    "CHAIN_NAMES",
    "CHAIN_OF_NODE",
    "CROSS_CHAIN_BUCKET",
    "ChainConclusion",
    "ClusterInfo",
    "DependencyLink",
    "DroppedNode",
    "EdgeIndex",
    "FLOW_SOURCE_TO_TARGET",
    "FLOW_TARGET_TO_SOURCE",
    "GraphEdge",
    "GraphNode",
    "KHopResult",
    "OUT_OF_SCOPE",
    "PLACED",
    "PooledGraph",
    "PlacementEngine",
    "PlacementResult",
    "UNCERTAIN",
    "UNMATCHED",
    "VISIT_ROOT_KIND",
    "VisitGraph",
    "build_visit_graph",
    "build_visit_graphs",
    "chain_of",
    "chain_seed_nodes",
    "connect_clusters",
    "filter_adjacency",
    "induced_subgraph",
    "k_hop_chain_neighborhood",
    "k_hop_subgraph",
    "place_events",
    "pool_chain_conclusion",
]
