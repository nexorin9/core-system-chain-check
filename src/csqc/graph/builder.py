"""依赖图构建：一次住院 = 一张带边类型的异构图。

图的形状由条款表决定，不由代码决定：

* **顶点** —— 一次住院下的制度事件（文书 / 医嘱 / 危急值），外加一个住院根节点；
* **边** —— 条款表声明的制度时序依赖，边上带**类型三元组**
  ``(from_kind, relation, to_kind)``，见 :class:`csqc.models.EdgeType`；
* **分桶** —— 查房链 / 手术链 / 会诊链 / 危急值链各管各的，**互不串扰**。

「互不串扰」是硬要求：一条查房记录不能因为跟术前讨论共处一次住院就被拉进
手术链的证据邻域。分桶即隔离带——每条边只落一个桶，跨链边（条款表将来若
声明出跨链依赖）单独计数并标出来，不混进任何一条链。

边的两个端点是**事件实例**而不是节点类型：条款说「术前讨论必须在手术医嘱
之前」，住院里有几份术前讨论、几张手术医嘱，就有几组实例级依赖边。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..models import EdgeType, VisitDocEvent
from ..rules.schema import RuleTable
from .placement import PlacementEngine, PlacementResult

#: 住院根节点的节点类型键。
VISIT_ROOT_KIND = "visit"

#: 制度节点类型 → 制度链名。
#:
#: 分桶用。链名取院内口语，页面上直接显示「手术链」「危急值链」这类名字，
#: 质控科看得懂；英文键只在代码里走。
CHAIN_OF_NODE: Dict[str, str] = {
    # —— 手术链 ——
    "preop_discussion": "手术链",
    "surgery_order": "手术链",
    "informed_consent": "手术链",
    "surgery_record": "手术链",
    "surgeon_ward_round": "手术链",
    # —— 会诊链 ——
    "consult_request": "会诊链",
    "consult_record": "会诊链",
    "consult_opinion_treatment": "会诊链",
    # —— 查房链 ——
    "ward_round": "查房链",
    # —— 危急值链 ——
    "critical_value_report": "危急值链",
    "critical_value_check": "危急值链",
    "critical_value_receive": "危急值链",
    "critical_value_notify": "危急值链",
    "critical_value_handle": "危急值链",
    # —— 交接班链 ——
    "handover_record": "交接班链",
    "bedside_handover": "交接班链",
    # —— 抢救链 ——
    "rescue_event": "抢救链",
    "rescue_record": "抢救链",
    # —— 死亡讨论链 ——
    "death_time": "死亡讨论链",
    "death_case_discussion": "死亡讨论链",
}

#: 全部制度链名（页面分组与统计用，顺序固定）。
CHAIN_NAMES: Tuple[str, ...] = (
    "手术链",
    "会诊链",
    "查房链",
    "危急值链",
    "交接班链",
    "抢救链",
    "死亡讨论链",
)

#: 跨链边单独落的桶名。跨链边不混进任何一条链，但**必须计数上报**，
#: 不能静默吞掉。
CROSS_CHAIN_BUCKET = "跨链"


def chain_of(node_kind: str) -> str:
    """取制度节点类型所属的制度链。

    未登记的节点类型落 :data:`CROSS_CHAIN_BUCKET`，不静默丢。
    """
    return CHAIN_OF_NODE.get(node_kind, CROSS_CHAIN_BUCKET)


@dataclass(frozen=True)
class GraphNode:
    """图里的一个顶点。

    Attributes:
        index: 顶点下标。根节点固定为 0。
        node_kind: 制度节点类型；根节点为 ``visit``。
        doc_id: 文书号；根节点为空串。
        event_time: 事件时间；根节点为空。
        staff_code: 书写人 / 开立人工号。
        template_code: 文书模板码。
        amend_flag: 是否补记。
        source_ref: 来源指针，可回指原始文件与行号。
        chain: 所属制度链。
        is_root: 是否为住院根节点。
        placement: 归位结果（未归位时带拒判原因）。
    """

    index: int
    node_kind: str
    doc_id: str
    event_time: Optional[datetime]
    staff_code: str
    template_code: str
    amend_flag: bool
    source_ref: str
    chain: str
    is_root: bool = False
    placement: Optional[PlacementResult] = None


@dataclass(frozen=True)
class GraphEdge:
    """图里的一条依赖边。

    Attributes:
        source: 起点顶点下标。
        target: 终点顶点下标。
        edge_type: 边类型三元组 ``(from_kind, relation, to_kind)``。
        rule_codes: 声明这条依赖的条款号。同一条依赖可能被多条条款声明
            （例如急会诊与普通会诊声明的是同一条依赖，只是阈值不同），
            条款号都记在这条边上，图里不重复建平行边。
        chain: 所属制度链。
        cross_chain: 是否为跨链边（两端制度链不同）。
    """

    source: int
    target: int
    edge_type: EdgeType
    rule_codes: Tuple[str, ...]
    chain: str
    cross_chain: bool = False

    @property
    def relation(self) -> str:
        """关系名。"""
        return self.edge_type.relation

    @property
    def rule_code(self) -> str:
        """首个声明该依赖的条款号（展示用）。"""
        return self.rule_codes[0] if self.rule_codes else ""


@dataclass
class VisitGraph:
    """一次住院的制度执行链图。

    Attributes:
        visit_no: 住院号。
        nodes: 全部顶点，根节点在下标 0。
        edges: 全部依赖边。
        buckets: 制度链名 → 该链的边下标列表。
        root_children: 根节点挂着的顶点下标（住院下的全部制度事件）。
        unplaced: 归不上位或归位不确定的顶点下标。
        cross_chain_edges: 跨链边下标。
    """

    visit_no: str
    nodes: List[GraphNode] = field(default_factory=list)
    edges: List[GraphEdge] = field(default_factory=list)
    buckets: Dict[str, List[int]] = field(default_factory=dict)
    root_children: List[int] = field(default_factory=list)
    unplaced: List[int] = field(default_factory=list)
    cross_chain_edges: List[int] = field(default_factory=list)

    # —— 便捷视图 ——

    @property
    def root(self) -> GraphNode:
        """住院根节点。"""
        return self.nodes[0]

    @property
    def num_nodes(self) -> int:
        """顶点数（含根节点）。"""
        return len(self.nodes)

    @property
    def num_edges(self) -> int:
        """边数。"""
        return len(self.edges)

    def node(self, index: int) -> GraphNode:
        """按下标取顶点。"""
        return self.nodes[index]

    def nodes_of_chain(self, chain: str) -> List[GraphNode]:
        """取某条制度链下的全部顶点。"""
        return [node for node in self.nodes if node.chain == chain]

    def edges_of_chain(self, chain: str) -> List[GraphEdge]:
        """取某条制度链下的全部边。"""
        return [self.edges[index] for index in self.buckets.get(chain, [])]

    def edge_index(self) -> Tuple[List[int], List[int]]:
        """把边转成 ``(行下标, 列下标)`` 两个列表。

        这是给 k 跳邻域用的紧凑表示，行是起点、列是终点。
        """
        return (
            [edge.source for edge in self.edges],
            [edge.target for edge in self.edges],
        )

    def bucket_counts(self) -> Dict[str, int]:
        """各制度链的边数统计（页面分组显示用）。"""
        return {
            chain: len(self.buckets.get(chain, []))
            for chain in CHAIN_NAMES
        }


def build_visit_graph(
    table: RuleTable,
    events: Sequence[VisitDocEvent],
    *,
    visit_no: Optional[str] = None,
    placements: Optional[Dict[str, PlacementResult]] = None,
    engine: Optional[PlacementEngine] = None,
) -> VisitGraph:
    """把一次住院的事件建成依赖图。

    Args:
        table: 条款表（边的来源）。
        events: 该次住院的制度事件。
        visit_no: 住院号；缺省取事件里出现的第一个。
        placements: ``doc_id → 归位结果``；缺省现算。
        engine: 归位引擎（复用时省重复建索引）。

    Returns:
        :class:`VisitGraph`。
    """
    if engine is None:
        engine = PlacementEngine(table=table)
    if placements is None:
        placements = {event.doc_id: engine.place_event(event) for event in events}

    resolved_visit_no = visit_no
    if resolved_visit_no is None:
        for event in events:
            resolved_visit_no = event.visit_no
            break
    resolved_visit_no = resolved_visit_no or ""

    graph = VisitGraph(visit_no=resolved_visit_no)
    graph.nodes.append(
        GraphNode(
            index=0,
            node_kind=VISIT_ROOT_KIND,
            doc_id="",
            event_time=None,
            staff_code="",
            template_code="",
            amend_flag=False,
            source_ref=f"visit:{resolved_visit_no}",
            chain="住院根",
            is_root=True,
        )
    )

    # —— 顶点 ——
    node_index_of_kind: Dict[str, List[int]] = {}
    for event in events:
        placement = placements.get(event.doc_id)
        node_kind = ""
        if placement is not None and placement.is_placed:
            node_kind = placement.node_kind
        elif event.node_kind and table.node(event.node_kind) is not None:
            node_kind = event.node_kind

        index = len(graph.nodes)
        graph.nodes.append(
            GraphNode(
                index=index,
                node_kind=node_kind,
                doc_id=event.doc_id,
                event_time=event.event_time,
                staff_code=event.staff_code,
                template_code=event.template_code,
                amend_flag=event.amend_flag,
                source_ref=event.source_ref,
                chain=chain_of(node_kind),
                placement=placement,
            )
        )
        graph.root_children.append(index)
        if not node_kind:
            graph.unplaced.append(index)
        else:
            node_index_of_kind.setdefault(node_kind, []).append(index)

    # —— 边 ——
    # 依赖声明先按「三元组 + 两侧时间字段」去重：同一条依赖被多条条款声明
    # （急会诊 10 分钟与普通会诊 24 小时声明的是同一条依赖，只是阈值不同），
    # 图里只建一条实例边，条款号都记在这条边上，不建平行边。
    declarations: Dict[Tuple[str, str, str, str, str], List[str]] = {}
    for rule in table.rules:
        for edge_spec in rule.edges:
            key = (
                edge_spec.left_node_kind,
                edge_spec.relation,
                edge_spec.right_node_kind,
                edge_spec.left_time_field,
                edge_spec.right_time_field,
            )
            declarations.setdefault(key, []).append(rule.rule_code)

    for key, rule_codes in declarations.items():
        left_kind, relation, right_kind = key[0], key[1], key[2]
        left_indexes = node_index_of_kind.get(left_kind, [])
        right_indexes = node_index_of_kind.get(right_kind, [])
        if not left_indexes or not right_indexes:
            # 依赖边的一侧在本批没出现：不是缺环判定（那是可达性算子的活），
            # 这里只是**没有实例边**可建。不静默吞——缺环由 task 21 判。
            continue
        edge_type = EdgeType(
            from_kind=left_kind,
            relation=relation,
            to_kind=right_kind,
        )
        left_chain = chain_of(left_kind)
        right_chain = chain_of(right_kind)
        cross = left_chain != right_chain
        bucket = CROSS_CHAIN_BUCKET if cross else left_chain
        for left in left_indexes:
            for right in right_indexes:
                edge_index = len(graph.edges)
                graph.edges.append(
                    GraphEdge(
                        source=left,
                        target=right,
                        edge_type=edge_type,
                        rule_codes=tuple(rule_codes),
                        chain=bucket,
                        cross_chain=cross,
                    )
                )
                graph.buckets.setdefault(bucket, []).append(edge_index)
                if cross:
                    graph.cross_chain_edges.append(edge_index)

    return graph


def build_visit_graphs(
    table: RuleTable,
    events: Iterable[VisitDocEvent],
    *,
    engine: Optional[PlacementEngine] = None,
) -> Dict[str, VisitGraph]:
    """把一批事件按住院号分组建图。

    Returns:
        字典：住院号 → :class:`VisitGraph`。
    """
    if engine is None:
        engine = PlacementEngine(table=table)
    grouped: Dict[str, List[VisitDocEvent]] = {}
    for event in events:
        grouped.setdefault(event.visit_no, []).append(event)
    return {
        visit_no: build_visit_graph(
            table, visit_events, visit_no=visit_no, engine=engine
        )
        for visit_no, visit_events in sorted(grouped.items())
    }
