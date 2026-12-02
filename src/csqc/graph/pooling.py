"""邻域汇聚：把一片邻域收成一条制度执行链结论。

k 跳邻域给出的是「围着中心的一堆顶点」，质控员看不下二十个节点。汇聚做
两件事：

1. **聚成制度环节** —— 同一制度节点类型的多个事件聚成一个超节点，
   超节点之间的边 = 「这两个环节之间有没有必须成立的依赖」；
2. **剔除簇外节点** —— 不属于本链适用范围的节点被剔出结论，并**写明剔除
   原因**，不能悄悄消失。

这两件事的语义与参考实现（``torch_geometric/nn/pool/connect/base.py::Connect``
与 ``connect/filter_edges.py::filter_adj``）一致：**簇内有多少条边，就决定
超节点之间有没有边**；**簇外节点的边一律丢弃**。算法逐字段对齐，见
``tests/test_graph_pooling.py`` 的对照测试。生产代码不引 torch。

汇聚只回答「这一片邻域里，哪些制度环节发生了、哪些没发生、依赖成立没成立」。
更深的缺环归因（一个断点牵连出另外几处）归 :mod:`csqc.judge.missing` 的
可达性算子管，两边不重复。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..rules.schema import RuleTable
from .builder import CHAIN_OF_NODE, VisitGraph
from .subgraph import EdgeIndex


@dataclass(frozen=True)
class ClusterInfo:
    """一个超节点（制度环节）。

    Attributes:
        cluster: 超节点编号。
        node_kind: 制度节点类型。
        label: 院内标签。
        members: 归到这个超节点的顶点下标。
    """

    cluster: int
    node_kind: str
    label: str
    members: Tuple[int, ...]


@dataclass(frozen=True)
class DroppedNode:
    """被剔出结论的簇外节点。

    Attributes:
        node_index: 顶点下标。
        node_kind: 制度节点类型。
        doc_id: 文书号。
        reason: 剔除原因，直接显示在页面上。
    """

    node_index: int
    node_kind: str
    doc_id: str
    reason: str


@dataclass(frozen=True)
class DependencyLink:
    """一条制度环节之间的依赖。

    Attributes:
        from_kind: 起点制度环节。
        relation: 关系名。
        to_kind: 终点制度环节。
        satisfied: 邻域内是否存在实例边（依赖是否成立）。
        instance_count: 实例边条数。
        rule_codes: 声明这条依赖的条款号。
    """

    from_kind: str
    relation: str
    to_kind: str
    satisfied: bool
    instance_count: int
    rule_codes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PooledGraph:
    """汇聚后的簇空间图。

    Attributes:
        edge_index: 簇空间的边，``(起点簇号, 终点簇号)``。
        edge_attr: 与边同序的属性；无属性时为空。
        batch: 每个簇归属的批次向量；无批次时为空。
        clusters: 超节点清单。
        dropped: 被剔除的簇外节点。
    """

    edge_index: Tuple[List[int], List[int]]
    edge_attr: Optional[List[Any]]
    batch: Optional[List[int]]
    clusters: Tuple[ClusterInfo, ...]
    dropped: Tuple[DroppedNode, ...] = ()

    @property
    def num_clusters(self) -> int:
        """超节点数。"""
        return len(self.clusters)


@dataclass(frozen=True)
class ChainConclusion:
    """一条制度执行链的结论。

    Attributes:
        visit_no: 住院号。
        chain: 制度链名。
        center_doc_id: 中心文书号（如那张手术医嘱）。
        present_kinds: 邻域内**已发生**的制度环节。
        missing_kinds: 已发生环节的**直接后继**里没发生的（缺环的第一层）。
        links: 制度环节之间的依赖及成立情况。
        dropped: 被剔除的簇外节点。
        clusters: 超节点清单。
        cluster_edges: 簇空间的边，``(起点簇号, 终点簇号)``；页面画「一条链」
            时按这个画。
    """

    visit_no: str
    chain: str
    center_doc_id: str
    present_kinds: Tuple[str, ...]
    missing_kinds: Tuple[str, ...]
    links: Tuple[DependencyLink, ...]
    dropped: Tuple[DroppedNode, ...]
    clusters: Tuple[ClusterInfo, ...]
    cluster_edges: Tuple[Tuple[int, int], ...] = ()

    @property
    def satisfied_links(self) -> Tuple[DependencyLink, ...]:
        """成立的依赖。"""
        return tuple(link for link in self.links if link.satisfied)

    @property
    def unsatisfied_links(self) -> Tuple[DependencyLink, ...]:
        """应有但未成立的依赖。"""
        return tuple(link for link in self.links if not link.satisfied)

    def summary(self) -> str:
        """给页面摘要条用的一句话。"""
        return (
            f"{self.chain}：已发生环节 {len(self.present_kinds)} 个、"
            f"缺环 {len(self.missing_kinds)} 个、"
            f"剔除簇外节点 {len(self.dropped)} 个"
        )


# —— 参考实现对齐层 ——


def filter_adjacency(
    edge_index: EdgeIndex,
    node_index: Sequence[int],
    cluster_index: Optional[Sequence[int]] = None,
    num_nodes: Optional[int] = None,
    edge_attr: Optional[Sequence[Any]] = None,
) -> Tuple[List[int], List[int], Optional[List[Any]], List[bool]]:
    """簇外边过滤：丢掉端点不在保留集合里的边，并把边重映射到簇空间。

    与参考实现 ``torch_geometric.nn.pool.connect.filter_edges.filter_adj``
    逐字段对齐：同样的输入，出来的边与属性逐个相等。

    Args:
        edge_index: 边表。
        node_index: 保留的顶点下标。
        cluster_index: 每个保留顶点归属的簇号；缺省每个顶点自成一簇。
        num_nodes: 顶点数；缺省按边表推。
        edge_attr: 边属性；给定时按同一掩码过滤。

    Returns:
        ``(簇空间起点, 簇空间终点, 过滤后的属性, 输入边表的保留掩码)``。
    """
    if cluster_index is None:
        cluster_index = list(range(len(node_index)))
    total = num_nodes if num_nodes is not None else edge_index.resolved_num_nodes()

    mapping = [-1] * total
    for node, cluster in zip(node_index, cluster_index):
        mapping[node] = cluster

    src: List[int] = []
    dst: List[int] = []
    kept: List[bool] = []
    attrs: List[Any] = []
    for index in range(edge_index.num_edges):
        source = mapping[edge_index.src[index]]
        target = mapping[edge_index.dst[index]]
        if source >= 0 and target >= 0:
            src.append(source)
            dst.append(target)
            kept.append(True)
            if edge_attr is not None:
                attrs.append(edge_attr[index])
        else:
            kept.append(False)

    return (src, dst, (attrs if edge_attr is not None else None), kept)


def connect_clusters(
    edge_index: EdgeIndex,
    node_index: Sequence[int],
    cluster_index: Sequence[int],
    num_clusters: int,
    *,
    num_nodes: Optional[int] = None,
    edge_attr: Optional[Sequence[Any]] = None,
    batch: Optional[Sequence[int]] = None,
    single_node_clusters: bool = False,
) -> PooledGraph:
    """把顶点聚成簇并连簇间边。

    与参考实现 ``torch_geometric.nn.pool.connect.filter_edges.FilterEdges``
    的 ``forward`` 对齐：边按簇号重映射，批次向量按簇继承成员节点的批次。

    Args:
        edge_index: 边表。
        node_index: 保留的顶点下标。
        cluster_index: 每个保留顶点归属的簇号。
        num_clusters: 簇总数。
        num_nodes: 顶点数。
        edge_attr: 边属性。
        batch: 每个顶点所属的批次向量（按**顶点下标**索引）。
        single_node_clusters: 是否要求「每个簇只含一个节点」。参考实现的
            ``FilterEdges`` 有这道硬校验；本产品的制度环节簇**允许多个成员**
            （一次住院可能有几份术前讨论记录同属一个环节），所以默认放开，
            仅对照测试时打开以与参考实现逐字段对齐。

    Returns:
        :class:`PooledGraph`。

    Raises:
        ValueError: 簇号越界，或开启 ``single_node_clusters`` 时簇数与
            ``cluster_index`` 长度不一致。
    """
    if single_node_clusters:
        if num_clusters != len(cluster_index):
            raise ValueError(
                f"簇数 {num_clusters} 与簇号个数 {len(cluster_index)} 不一致，"
                "每个簇必须恰好给出一个簇号"
            )
    elif num_clusters <= 0:
        raise ValueError(f"簇数必须为正：{num_clusters}")
    for cluster in cluster_index:
        if cluster < 0 or cluster >= num_clusters:
            raise ValueError(f"簇号 {cluster} 超出簇数范围（{num_clusters}）")

    src, dst, attrs, _kept = filter_adjacency(
        edge_index,
        node_index,
        cluster_index,
        num_nodes=num_nodes,
        edge_attr=edge_attr,
    )

    out_batch: Optional[List[int]] = None
    if batch is not None:
        out_batch = list(range(num_clusters))
        for node, cluster in zip(node_index, cluster_index):
            out_batch[cluster] = batch[node]

    return PooledGraph(
        edge_index=(src, dst),
        edge_attr=attrs,
        batch=out_batch,
        clusters=(),
        dropped=(),
    )


# —— 产品层 ——


def pool_chain_conclusion(
    graph: VisitGraph,
    subset: Sequence[int],
    chain: str,
    table: RuleTable,
    *,
    center_doc_id: str = "",
    applicable_kinds: Optional[Sequence[str]] = None,
) -> ChainConclusion:
    """把一片邻域汇聚成一条制度执行链结论。

    Args:
        graph: 一次住院的依赖图。
        subset: 邻域内的顶点下标（通常来自 k 跳邻域）。
        chain: 制度链名。
        table: 条款表（依赖声明的来源）。
        center_doc_id: 中心文书号。
        applicable_kinds: 本链适用的制度环节；缺省用登记在该链下的全部环节。

    Returns:
        :class:`ChainConclusion`。
    """
    if applicable_kinds is None:
        applicable = {
            kind for kind, name in CHAIN_OF_NODE.items() if name == chain
        }
    else:
        applicable = set(applicable_kinds)

    subset_set = set(int(i) for i in subset)
    retained: List[int] = []
    dropped: List[DroppedNode] = []
    for index in sorted(subset_set):
        if index <= 0 or index >= graph.num_nodes:
            continue
        node = graph.node(index)
        if node.node_kind and node.node_kind in applicable:
            retained.append(index)
            continue
        reason = (
            f"{node.node_kind or '未归位文书'} 不在{chain}适用范围内，已剔除"
            if node.node_kind
            else "文书未归位到任何制度环节，已剔除"
        )
        dropped.append(
            DroppedNode(
                node_index=index,
                node_kind=node.node_kind,
                doc_id=node.doc_id,
                reason=reason,
            )
        )

    # —— 聚成制度环节 ——
    cluster_of_kind: Dict[str, int] = {}
    clusters: List[ClusterInfo] = []
    members_of_kind: Dict[str, List[int]] = {}
    for index in retained:
        kind = graph.node(index).node_kind
        members_of_kind.setdefault(kind, []).append(index)
    for kind in sorted(members_of_kind):
        cluster_id = len(clusters)
        cluster_of_kind[kind] = cluster_id
        node_spec = table.node(kind)
        clusters.append(
            ClusterInfo(
                cluster=cluster_id,
                node_kind=kind,
                label=node_spec.label if node_spec is not None else kind,
                members=tuple(members_of_kind[kind]),
            )
        )

    cluster_index = [cluster_of_kind[graph.node(i).node_kind] for i in retained]
    edge_attr = [edge.relation for edge in graph.edges]
    pooled = connect_clusters(
        EdgeIndex.from_graph(graph),
        retained,
        cluster_index,
        len(clusters),
        num_nodes=graph.num_nodes,
        edge_attr=edge_attr,
        # 批次向量按**顶点下标**索引（与参考实现同一套语义）：每个顶点属于
        # 哪条制度链，汇聚后簇继承成员的批次。
        batch=[graph.node(i).chain for i in range(graph.num_nodes)],
    )

    # —— 依赖成立情况 ——
    retained_set = set(retained)
    instance_count: Dict[Tuple[str, str, str], int] = {}
    rules_of: Dict[Tuple[str, str, str], List[str]] = {}
    for edge in graph.edges:
        key = edge.edge_type.as_tuple()
        if edge.source in retained_set and edge.target in retained_set:
            instance_count[key] = instance_count.get(key, 0) + 1
        rules_of.setdefault(key, []).extend(edge.rule_codes)

    present_kinds = tuple(sorted(members_of_kind))
    links: List[DependencyLink] = []
    seen_keys = set(instance_count)
    for rule in table.rules:
        for edge_spec in rule.edges:
            key = edge_spec.as_tuple()
            if key in seen_keys:
                continue
            if edge_spec.left_node_kind not in present_kinds:
                continue
            if edge_spec.right_node_kind not in applicable:
                continue
            links.append(
                DependencyLink(
                    from_kind=edge_spec.left_node_kind,
                    relation=edge_spec.relation,
                    to_kind=edge_spec.right_node_kind,
                    satisfied=False,
                    instance_count=0,
                    rule_codes=(rule.rule_code,),
                )
            )
    for key, count in sorted(instance_count.items()):
        links.append(
            DependencyLink(
                from_kind=key[0],
                relation=key[1],
                to_kind=key[2],
                satisfied=True,
                instance_count=count,
                rule_codes=tuple(sorted(set(rules_of.get(key, [])))),
            )
        )
    links.sort(key=lambda link: (link.from_kind, link.relation, link.to_kind))

    # —— 直接后继缺环 ——
    missing: List[str] = []
    for link in links:
        if link.satisfied:
            continue
        if link.to_kind in present_kinds:
            continue
        if link.to_kind not in missing:
            missing.append(link.to_kind)

    return ChainConclusion(
        visit_no=graph.visit_no,
        chain=chain,
        center_doc_id=center_doc_id,
        present_kinds=present_kinds,
        missing_kinds=tuple(missing),
        links=tuple(links),
        dropped=tuple(dropped),
        clusters=tuple(clusters),
        cluster_edges=tuple(
            zip(pooled.edge_index[0], pooled.edge_index[1])
        ),
    )
