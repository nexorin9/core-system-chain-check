"""缺环可达性算子与连锁缺环归因。

条款说「住院手术必须实施术前讨论」，判的是**可达性**：手术发生了，术前讨论
这条链上的下一环有没有发生。

三条纪律：

* **触发方必须在场** —— 左侧（触发方）没发生，说明这次住院压根没有这个环节，
  条款不适用，**不判**。否则「没做手术」会被判成「缺术前讨论」，是硬伤；
* **事件源不可用 ≠ 缺环** —— 右侧事件源没接入院内系统（取数问题），判成缺环
  等于把数据缺口算到科室头上。这种情况**拒判**，并写明「因缺少 X 无法判定」；
* **补记只标记不判违规** —— 官方文件未规定补记的违规性（判不了清单 R18）。

## 连锁缺环归因

「住院手术必须有术前讨论，术前讨论之后又要有知情同意」——缺掉术前讨论，
知情同意这一环也就跟着断了。**手工核查看到的是三条互不相干的断点**，质控员
会开出三张整改单，科室补完一张又冒出下一张。本模块把这件事一次说清：

* **根因** —— 链条上**第一个**缺失的环节，判**独立违规**，进断点清单；
* **连带缺环** —— 由根因带出的下游缺失环节，只**标记**，不单独开单；
* **最小整改项** —— 根因本身就是最小整改项：先补根因，补完重跑，下游若仍缺
  会重新成为根因并单独开单。

归因的依据是**依赖图上的可达性**：条款表里的依赖边（``requires`` /
``precedes`` / ``within``）按临床时间顺序连成制度执行链，根因的下游缺失环节
就是连带缺环。

三条不猜的纪律：

* **取不到 ≠ 缺失** —— 事件源不可用（危急值通知医师事件源未接入）或归位
  不确定的环节，**不算**缺环，也不进连带缺环；
* **独立违规优先** —— 下游环节若自己已被判成独立违规（它的触发方在场），
  它就不是连带缺环，仍按独立违规处置；
* **豁免缺失不归因** —— 豁免标志没取到时根因被降级成拒判，整条链不归因
  （可能压根没缺）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Set, Tuple

from ..models import ChainEvidence, Verdict
from ..rules.schema import RuleSpec, RuleTable
from .conditional import OperatorOutcome
from .context import VisitContext
from .reject import SOURCE_REJECT_BY_NODE_KIND, make_amended, make_reject
from .verdicts import VERDICT_COLLATERAL_MISSING, VERDICT_MISSING


def evaluate_missing(
    rule: RuleSpec,
    ctx: VisitContext,
    table=None,
    settings=None,
) -> OperatorOutcome:
    """缺环可达性判定。

    两条前置纪律（在逐环判之前先看）：

    1. **事件源不可用 → 整条链拒判**。链上有一环的事件源没接入院内系统，
       那这条链就判不了：后面几环「没记录」到底是没做还是没接进来，分不清。
       只拒判那一环、其余照判，会把数据缺口算到科室头上。
    2. **接收侧一条记录都没有 → 拒判**（条款声明 ``require_side_record``
       时）。危急值这类环节，只有一张检验科出的报告单时，分不清是科室没做
       还是这次报告压根不是本病区的——判缺环就是把没接进来算成没做。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。
        table: 条款表（本算子用不到，保留以统一算子签名）。

    Returns:
        :class:`OperatorOutcome`。
    """
    outcome = OperatorOutcome()

    chain_edges = [edge for edge in rule.edges if edge.relation == "requires"]
    if not chain_edges:
        return outcome

    unavailable = _unavailable_link(ctx, chain_edges)
    if unavailable is not None:
        edge, source_key = unavailable
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=edge.right_node_kind,
                missing_fields=(source_key,),
                detail=(
                    "该环节的事件源未接入院内系统，不是科室漏做；"
                    "同一条链上的其他环节一并判不了，请先确认事件源是否接入"
                ),
            )
        )
        return outcome

    if rule.params.get("require_side_record"):
        # 「接收侧一条记录都没有 → 判不了」只适用于**发起环节发生了**的情形：
        # 有报告单、却没有复读 / 通知 / 处置记录，分不清是科室没做还是这份
        # 报告压根不是本病区的。发起环节压根没发生（如本次住院没有危急值
        # 报告）时，条款本次**不适用**，不是「判不了」——按环节未发生处理，
        # 不进待人工判定队列。
        trigger_happened = any(
            ctx.has(edge.left_node_kind) for edge in chain_edges
        )
        side_record_missing = not any(
            ctx.has(edge.right_node_kind) for edge in chain_edges
        )
        if trigger_happened and side_record_missing:
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=chain_edges[0].right_node_kind,
                    missing_fields=("clinical_side_record",),
                    detail=(
                        "本次住院只有发起环节的记录，接收侧（"
                        + "、".join(sorted({edge.right_node_kind for edge in chain_edges}))
                        + "）一条记录都没有：分不清是科室没做还是这份记录不是本病区的，"
                        "请人工核对，不判缺环"
                    ),
                )
            )
            return outcome

    for edge in chain_edges:

        left = ctx.first(edge.left_node_kind)
        right = ctx.first(edge.right_node_kind)

        if left is None:
            outcome.note(
                f"{rule.rule_code}：本次住院没有 {edge.left_node_kind} 记录，"
                "该制度环节未发生，条款本次不适用"
            )
            continue

        if right is not None:
            outcome.add_compliant(
                rule,
                node_kind=edge.right_node_kind,
                doc_id=left.doc_id,
                doc_time=left.event_time,
                expected_time_field=edge.right_time_field,
                note=f"{rule.rule_code}：{edge.right_node_kind} 已发生，环节完整",
            )
            continue

        source_key = SOURCE_REJECT_BY_NODE_KIND.get(edge.right_node_kind)
        if source_key is not None and edge.right_node_kind in ctx.unavailable_sources:
            # 事件源不可用的情况已在前面按整条链处理过了；走到这里说明这一环
            # 的事件源是好的，缺记录就是缺记录。
            outcome.note(
                f"{rule.rule_code}：{edge.right_node_kind} 的事件源已接入，"
                "本次确实没有记录"
            )
            continue

        if left.amend_flag or (right is not None and right.amend_flag):
            outcome.add(
                make_amended(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=edge.right_node_kind,
                    doc_id=left.doc_id,
                    doc_time=left.event_time,
                    expected_time_field=edge.right_time_field,
                    detail=f"{rule.rule_code}：依赖环节一侧为补记",
                )
            )
            continue

        outcome.add(
            Verdict(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                node_kind=edge.right_node_kind,
                verdict=VERDICT_MISSING,
                basis_clause=rule.basis_clause,
                doc_id=left.doc_id,
                doc_time=left.event_time,
                expected_time_field=edge.right_time_field,
                reason=(
                    f"{rule.rule_code}：{edge.left_node_kind} 已发生，"
                    f"但 {edge.right_node_kind} 没有记录（缺环）"
                ),
            )
        )

    return outcome


def missing_node_kind(rule: RuleSpec) -> Optional[str]:
    """取条款要求存在的节点类型（无依赖边时返回 ``None``）。"""
    for edge in rule.edges:
        if edge.relation == "requires":
            return edge.right_node_kind
    return None


def _unavailable_link(ctx: VisitContext, edges):
    """找出事件源不可用的那一环。

    Returns:
        ``(依赖边, 拒判原因键)``；链上每一环的事件源都取得到时返回 ``None``。
    """
    for edge in edges:
        source_key = SOURCE_REJECT_BY_NODE_KIND.get(edge.right_node_kind)
        if source_key is not None and edge.right_node_kind in ctx.unavailable_sources:
            return edge, source_key
    return None


# —— 制度执行链的依赖图 ——

#: 参与制度执行链的依赖关系。
#:
#: 三种关系都表示「左边发生过，右边就该发生过」，只是判法不同：``requires``
#: 查有没有、``within`` 查有没有且有没有超时、``precedes`` 查先后。它们在
#: **临床时间顺序**上是一致的，因此连成同一条制度执行链（手术链、会诊链、
#: 危急值链……），链与链之间不串。
CHAIN_RELATIONS: Tuple[str, ...] = ("requires", "precedes", "within")


@dataclass(frozen=True)
class ChainLink:
    """制度执行链上的一环。

    Attributes:
        left_node_kind: 起点制度节点。
        right_node_kind: 终点制度节点。
        relation: 依赖关系名，取 :data:`CHAIN_RELATIONS` 之一。
        rule_codes: 声明这一环的条款号（同一环可能由多条条款声明，如急 / 普通
            会诊时限共用「会诊申请 → 会诊记录」这一环）。
        rule_clause: 条款定位。
        basis_clause: 依据串（条款号 + 原文摘录）。
        left_time_field / right_time_field: 两侧比对用的时间口径。
    """

    left_node_kind: str
    right_node_kind: str
    relation: str
    rule_codes: Tuple[str, ...] = ()
    rule_clause: str = ""
    basis_clause: str = ""
    left_time_field: str = ""
    right_time_field: str = ""

    @property
    def is_obliging(self) -> bool:
        """左边发生过，右边是否**必须**发生过。"""
        return self.relation in ("requires", "within")


@dataclass
class ChainGraph:
    """制度执行链的依赖图（按临床时间顺序连边）。

    Attributes:
        links: 全部链环。
        outgoing: 起点制度节点 → 从它往下游走的链环。
    """

    links: Tuple[ChainLink, ...] = ()
    outgoing: Dict[str, Tuple[ChainLink, ...]] = field(default_factory=dict)

    def downstream(self, node_kind: str) -> Tuple[ChainLink, ...]:
        """取某节点下游的链环。"""
        return self.outgoing.get(node_kind, ())


def build_chain_graph(table: RuleTable) -> ChainGraph:
    """从条款表建制度执行链的依赖图。

    条款表是唯一真源：质控科增删条款、调整依赖边，这里的链跟着变，不需要
    改代码。同一环被多条条款声明时（如急 / 普通会诊时限）合并成一环，条款号
    全部记上。

    Args:
        table: 条款表。

    Returns:
        :class:`ChainGraph`。
    """
    order: List[Tuple[str, str, str]] = []
    links: Dict[Tuple[str, str, str], ChainLink] = {}

    for rule in table.rules:
        for edge in rule.edges:
            if edge.relation not in CHAIN_RELATIONS:
                continue
            key = (edge.left_node_kind, edge.relation, edge.right_node_kind)
            existing = links.get(key)
            if existing is None:
                links[key] = ChainLink(
                    left_node_kind=edge.left_node_kind,
                    right_node_kind=edge.right_node_kind,
                    relation=edge.relation,
                    rule_codes=(rule.rule_code,),
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    left_time_field=edge.left_time_field,
                    right_time_field=edge.right_time_field,
                )
                order.append(key)
            elif rule.rule_code not in existing.rule_codes:
                links[key] = replace(
                    existing,
                    rule_codes=existing.rule_codes + (rule.rule_code,),
                )

    outgoing: Dict[str, List[ChainLink]] = {}
    for key in order:
        link = links[key]
        outgoing.setdefault(link.left_node_kind, []).append(link)

    return ChainGraph(
        links=tuple(links[key] for key in order),
        outgoing={key: tuple(items) for key, items in outgoing.items()},
    )


def _node_label(table: Optional[RuleTable], node_kind: str) -> str:
    """取制度节点的院内标签；条款表没登记时原样返回节点名。"""
    if table is None:
        return node_kind
    node = table.node(node_kind)
    return node.label if node is not None else node_kind


def _uncertain_nodes(ctx: VisitContext) -> Set[str]:
    """归位不确定的节点集合。

    归位不确定的文书可能正是这一环，只是系统没敢认。**不能**因为「没归上」
    就说这一环缺——那会把归位的错算到科室头上。
    """
    uncertain: Set[str] = set()
    for placement in ctx.placements.values():
        if placement.is_rejected:
            uncertain.update(placement.candidates)
            if placement.node_kind:
                uncertain.add(placement.node_kind)
    return uncertain


def _is_missing(ctx: VisitContext, node_kind: str, uncertain: Set[str]) -> bool:
    """该制度节点在本次住院是否缺失。

    三种「看起来没有」要分清：真没发生（缺环）、事件源不可用（取数问题）、
    归位不确定（不敢认）。只有第一种算缺环。
    """
    if node_kind in ctx.unavailable_sources:
        return False
    if node_kind in uncertain:
        return False
    return ctx.first(node_kind) is None


def _trace_chain(
    ctx: VisitContext,
    graph: ChainGraph,
    root: Verdict,
    root_nodes: Set[str],
    uncertain: Set[str],
    claimed: Set[str],
) -> Tuple[List[str], List[ChainLink]]:
    """从根因沿制度执行链往下游走，收集连带缺失的环节。

    Args:
        ctx: 判定上下文。
        graph: 制度执行链依赖图。
        root: 根因结论（缺环）。
        root_nodes: 本次住院已被判成独立违规的节点集合。
        uncertain: 归位不确定的节点集合。
        claimed: 已被别的根因认领的连带节点（避免一个节点被标两遍）。

    Returns:
        ``(连带缺失的节点顺序, 对应的链环)``。
    """
    collateral: List[ChainLink] = []
    order: List[str] = []
    visited: Set[str] = {root.node_kind}
    queue: List[str] = [root.node_kind]

    while queue:
        current = queue.pop(0)
        for link in graph.downstream(current):
            target = link.right_node_kind
            if target in visited:
                continue
            visited.add(target)

            if not _is_missing(ctx, target, uncertain):
                # 这一环已经发生：链没断在这里，继续往下游走。
                queue.append(target)
                continue

            if target in root_nodes:
                # 下游这一环自己已被判成独立违规（它的触发方在场），
                # 归它自己那条根因管：这里不再连带标记，也不再往下走，
                # 否则同一个问题会被开两张单。
                continue

            if target in claimed:
                # 已被另一条根因认领（同一环被两条链走到）。
                continue

            claimed.add(target)
            collateral.append(link)
            order.append(target)
            queue.append(target)

    return order, collateral


def attribute_missing_chains(
    ctx: VisitContext,
    table: Optional[RuleTable],
    verdicts: Sequence[Verdict],
) -> Tuple[List[Verdict], List[Verdict]]:
    """给缺环结论补上连锁归因，并把下游缺失标成连带缺环。

    只处理**独立违规**的缺环结论：被降级成拒判的（豁免标志没取到）不归因——
    那种情况下可能压根没缺。

    Args:
        ctx: 判定上下文。
        table: 条款表（取依赖边与节点标签）。
        verdicts: 本次住院的全部结论。

    Returns:
        ``(补上归因证据后的结论列表, 连带缺环标记列表)``。
    """
    roots = [item for item in verdicts if item.verdict == VERDICT_MISSING]
    if not roots or table is None:
        return list(verdicts), []

    graph = build_chain_graph(table)
    uncertain = _uncertain_nodes(ctx)
    root_nodes = {item.node_kind for item in roots if item.node_kind}
    claimed: Set[str] = set()

    collateral: List[Verdict] = []
    evidence_by_id: Dict[int, ChainEvidence] = {}

    for root in sorted(
        roots,
        key=lambda item: (item.rule_code, item.node_kind, item.doc_id, item.doc_time or ""),
    ):
        order, links = _trace_chain(ctx, graph, root, root_nodes, uncertain, claimed)
        root_label = _node_label(table, root.node_kind)
        labels = [_node_label(table, kind) for kind in order]

        if labels:
            minimal_action = (
                f"最小整改项：补齐{root_label}；"
                f"{'、'.join(labels)} 由本条连带带出，不单独开单"
            )
        else:
            minimal_action = f"最小整改项：补齐{root_label}"

        rule_codes: List[str] = [root.rule_code]
        for link in links:
            for code in link.rule_codes:
                if code not in rule_codes:
                    rule_codes.append(code)

        evidence = ChainEvidence(
            root_node_kind=root.node_kind,
            root_label=root_label,
            missing_path=(root.node_kind,) + tuple(order),
            collateral_node_kinds=tuple(order),
            minimal_action=minimal_action,
            rule_codes=tuple(rule_codes),
        )
        evidence_by_id[id(root)] = evidence

        for link, kind in zip(links, order):
            collateral.append(
                Verdict(
                    rule_code=link.rule_codes[0] if link.rule_codes else root.rule_code,
                    rule_clause=link.rule_clause,
                    node_kind=kind,
                    verdict=VERDICT_COLLATERAL_MISSING,
                    basis_clause=link.basis_clause,
                    doc_id=root.doc_id,
                    doc_time=root.doc_time,
                    expected_time_field=link.right_time_field,
                    reason=(
                        f"连带缺环：{root_label} 缺失（{root.rule_code}），"
                        f"{_node_label(table, kind)} 随之缺失，"
                        "按根因一并处置，不单独开单"
                    ),
                    chain_evidence=evidence,
                )
            )

    updated = [
        replace(item, chain_evidence=evidence_by_id[id(item)])
        if id(item) in evidence_by_id
        else item
        for item in verdicts
    ]
    return updated, collateral
