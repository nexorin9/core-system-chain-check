"""制度执行链图数据：把一次住院摊成一张可渲染的链图。

这是「制度链自绘 SVG」那一屏的**唯一数据源**。链图不是另画的一套图：

* **顶点与依赖边**来自 :mod:`csqc.graph.builder` 建的异构图——依赖边是条款表
  声明的制度时序依赖（``precedes`` / ``requires`` / ``within`` /
  ``signed_by``），手术链、会诊链、查房链、危急值链各管各的，互不串扰；
* **归位**来自 :mod:`csqc.graph.placement` 的归位引擎——模板码优先、段落
  标题兜底、候选不唯一时拒判不猜；
* **倒挂与缺环**来自判定内核**已经落库**的结论（``breakpoints`` 表），
  页面不重新判定、不重算时间口径。

所以这张图上的每一个节点、每一条边，都能顺着文书号与条款号点回原文；
「为什么这里断了」永远是条款表说了算，不是页面画的。

坐标不在这里算：这里只给**语义**（节点状态、依赖边、倒挂标记、缺环占位）
与**分层**（制度链 → 层号 ``lane``），像素由前端按视口算。这样后端不掺和
排版，前端换个视口也不用改接口。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..graph.builder import CHAIN_NAMES, build_visit_graph, chain_of
from ..graph.placement import PlacementEngine, place_events
from ..judge.verdicts import (
    VERDICT_COLLATERAL_MISSING,
    VERDICT_INVERSION,
    VERDICT_MISSING,
)
from ..models import Relation, VisitDocEvent
from ..rules.table import RuleTable

#: 链图节点状态 → 页面上的中文标签。
#:
#: 四态：已发生 / 补记（只标记）/ 未发生（缺环占位）/ 归位不确定。
#: 「补记」与「归位不确定」都不是违规——官方文件未规定补记违规性（判不了清单
#: R18），归位不确定是「候选不唯一，需人工指定」，两者都不该画成红色。
NODE_STATE_LABELS: Dict[str, str] = {
    "happened": "已发生",
    "amended": "补记（只标记）",
    "missing": "未发生",
    "uncertain": "归位不确定",
}

#: 依赖边关系名 → 页面上的中文标签。
RELATION_LABELS: Dict[str, str] = {
    Relation.PRECEDES: "先于",
    Relation.REQUIRES: "依赖",
    Relation.WITHIN: "时限内",
    Relation.SIGNED_BY: "双签",
}

#: 时间轴刻度最多几个。多了挤成一片，质控员看不清哪条边落在哪一刻。
MAX_AXIS_TICKS = 8

#: 缺环占位节点在时间轴上的锚点：取上游文书的时间，取不到就取整条链的
#: 最早时间——「本该在这儿却没发生」的位置就是上游发生的那一刻。
_MISSING_ANCHOR_FALLBACK = ""

#: 归位不确定的文书在纵轴上占的那一行（它们没有制度节点类型可归）。
UNPLACED_ROW_KEY = "（归位不确定）"


def _parse_time(value: str) -> Optional[datetime]:
    """把落库的时间串解析成 ``datetime``；解析不了返回 ``None``。

    落库的时间形态有三种：``YYYY-MM-DD HH:MM:SS``、``YYYY-MM-DD HH:MM``、
    ``YYYY-MM-DD``（只有日期）。前两种带时分，第三种没有——**不补零成
    00:00**，免得把「只有日期」的文书画成午夜发生（那会凭空造出一次时序
    倒挂）。
    """
    text = str(value or "").strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def _format_time(value: Optional[datetime]) -> str:
    """``datetime`` → ``YYYY-MM-DD HH:MM:SS``。"""
    if value is None:
        return ""
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _load_events(connection: sqlite3.Connection, visit_no: str) -> List[VisitDocEvent]:
    """取一次住院的全部文书事件（按事件时间、文书号排序）。"""
    rows = connection.execute(
        """
        SELECT visit_no, doc_id, node_kind, event_time, staff_code,
               template_code, amend_flag, source_ref
          FROM doc_events
         WHERE visit_no = ?
         ORDER BY event_time, doc_id
        """,
        (visit_no,),
    ).fetchall()
    events: List[VisitDocEvent] = []
    for row in rows:
        stamp = _parse_time(str(row["event_time"] or ""))
        events.append(
            VisitDocEvent(
                visit_no=str(row["visit_no"] or ""),
                doc_id=str(row["doc_id"] or ""),
                node_kind=str(row["node_kind"] or ""),
                event_time=stamp or datetime(1900, 1, 1),
                staff_code=str(row["staff_code"] or ""),
                template_code=str(row["template_code"] or ""),
                amend_flag=bool(row["amend_flag"]),
                source_ref=str(row["source_ref"] or ""),
            )
        )
    return events


def _load_breakpoints(
    connection: sqlite3.Connection, visit_no: str
) -> List[Dict[str, Any]]:
    """取一次住院已经落库的判定结论。"""
    rows = connection.execute(
        """
        SELECT rule_code, rule_clause, node_kind, doc_id, doc_time,
               verdict, basis_clause, expected_time_field, clause_version
          FROM breakpoints
         WHERE visit_no = ?
         ORDER BY id
        """,
        (visit_no,),
    ).fetchall()
    return [dict(row) for row in rows]


def _node_label(table: RuleTable, node_kind: str) -> str:
    """制度节点类型 → 页面上的中文名（取条款表登记的标签）。"""
    node = table.node(node_kind)
    return node.label if node is not None else node_kind


def _declared_edges(table: RuleTable) -> List[Tuple[str, str, str, Tuple[str, ...]]]:
    """条款表声明的全部依赖边。

    Returns:
        ``(左节点类型, 关系, 右节点类型, 声明这条边的条款号)`` 列表。
        同一条依赖被多条条款声明时条款号合并在一起（图里不建平行边）。
    """
    declarations: Dict[Tuple[str, str, str], List[str]] = {}
    for rule in table.rules:
        for edge in rule.edges:
            key = (edge.left_node_kind, edge.relation, edge.right_node_kind)
            if rule.rule_code not in declarations.setdefault(key, []):
                declarations[key].append(rule.rule_code)
    return [
        (left, relation, right, tuple(rule_codes))
        for (left, relation, right), rule_codes in declarations.items()
    ]


def _axis(
    stamps: Sequence[datetime],
) -> Dict[str, Any]:
    """时间轴：起止时刻与刻度。

    只有一条时间时（整次住院只有一份文书），时间轴给一个小时的跨度，
    否则节点会全部叠在同一个像素上——那不是「刚好发生在一刻」，那是画不出来。
    """
    if not stamps:
        return {"min": "", "max": "", "ticks": []}
    first, last = min(stamps), max(stamps)
    if first == last:
        first = first - timedelta(hours=1)
        last = last + timedelta(hours=1)
    span = last - first
    step = span / max(1, MAX_AXIS_TICKS - 1)
    ticks = []
    for index in range(MAX_AXIS_TICKS):
        moment = first + step * index
        if moment > last:
            moment = last
        ticks.append(
            {
                "time": _format_time(moment),
                "label": moment.strftime("%m-%d %H:%M"),
            }
        )
    return {
        "min": _format_time(first),
        "max": _format_time(last),
        "ticks": ticks,
    }


def build_chain_payload(
    connection: sqlite3.Connection,
    table: RuleTable,
    visit_no: str,
    *,
    engine: Optional[PlacementEngine] = None,
) -> Dict[str, Any]:
    """把一次住院组装成链图数据。

    Args:
        connection: 本地库连接（只读）。
        table: 条款表（依赖边的真源）。
        visit_no: 住院号。
        engine: 归位引擎；缺省自建。

    Returns:
        链图数据：``{"visit_no", "clause_version", "nodes", "edges",
        "chains", "axis", "counts"}``。``nodes`` 与 ``edges`` 的条数就是
        页面画出来的节点数与依赖边数——验收按这两个数对。
    """
    events = _load_events(connection, visit_no)
    breakpoints = _load_breakpoints(connection, visit_no)

    if engine is None:
        engine = PlacementEngine(table=table)
    placements = place_events(events, table, engine=engine)

    # —— 顶点 ——
    # 实例依赖边由建图模块给（条款表声明的依赖 × 本次住院的实际文书）。
    graph = build_visit_graph(
        table,
        events,
        visit_no=visit_no,
        placements=placements,
        engine=engine,
    )

    nodes: List[Dict[str, Any]] = []
    node_id_of_index: Dict[int, str] = {}
    kind_to_node_ids: Dict[str, List[str]] = {}

    for node in graph.nodes:
        if node.is_root:
            continue
        placement = placements.get(node.doc_id)
        placed = placement is not None and placement.is_placed
        node_kind = node.node_kind if placed else ""
        if placed and node.amend_flag:
            state = "amended"
        elif placed:
            state = "happened"
        else:
            state = "uncertain"
        node_id = f"e:{node.doc_id}"
        node_id_of_index[node.index] = node_id
        if node_kind:
            kind_to_node_ids.setdefault(node_kind, []).append(node_id)
        nodes.append(
            {
                "id": node_id,
                "kind": "event",
                "node_kind": node_kind,
                "label": _node_label(table, node_kind) if node_kind else "归位不确定",
                "chain": chain_of(node_kind),
                "doc_id": node.doc_id,
                "event_time": _format_time(node.event_time),
                "staff_code": node.staff_code,
                "template_code": node.template_code,
                "amend_flag": node.amend_flag,
                "source_ref": node.source_ref,
                "state": state,
                "state_label": NODE_STATE_LABELS.get(state, state),
                "placement_basis": placement.basis if placement is not None else "",
                "candidates": list(placement.candidates) if placement is not None else [],
            }
        )

    # —— 缺环占位节点 ——
    # 判定内核已经判出「缺环」的制度环节，在图上占一个位：虚线框 + 「未发生」。
    # 不画占位，质控员只看到一条断在空处的线，看不出缺的是哪一环。
    present_kinds = set(kind_to_node_ids)
    missing_kinds: Dict[str, Dict[str, Any]] = {}
    for item in breakpoints:
        verdict = str(item.get("verdict") or "")
        if verdict not in (VERDICT_MISSING, VERDICT_COLLATERAL_MISSING):
            continue
        node_kind = str(item.get("node_kind") or "")
        if not node_kind or node_kind in present_kinds:
            continue
        missing_kinds.setdefault(
            node_kind,
            {
                "rule_code": str(item.get("rule_code") or ""),
                "rule_clause": str(item.get("rule_clause") or ""),
                "verdict": verdict,
                "basis_clause": str(item.get("basis_clause") or ""),
            },
        )

    for node_kind, detail in sorted(missing_kinds.items()):
        node_id = f"m:{node_kind}"
        nodes.append(
            {
                "id": node_id,
                "kind": "missing",
                "node_kind": node_kind,
                "label": _node_label(table, node_kind),
                "chain": chain_of(node_kind),
                "doc_id": "",
                "event_time": "",
                "staff_code": "",
                "template_code": "",
                "amend_flag": False,
                "source_ref": "",
                "state": "missing",
                "state_label": NODE_STATE_LABELS["missing"],
                "placement_basis": (
                    f"{detail['rule_code']}：{detail['rule_clause']}"
                    if detail["rule_code"]
                    else ""
                ),
                "candidates": [],
                "verdict": detail["verdict"],
                "rule_code": detail["rule_code"],
                "rule_clause": detail["rule_clause"],
                "basis_clause": detail["basis_clause"],
            }
        )

    # —— 依赖边 ——
    # 倒挂标记来自判定内核落库的结论：条款号对得上、左侧文书对得上，才算这条
    # 边倒挂。页面不自己比时间——口径可比性是判定内核的事。
    inverted_index: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in breakpoints:
        if str(item.get("verdict") or "") != VERDICT_INVERSION:
            continue
        key = (
            str(item.get("rule_code") or ""),
            str(item.get("doc_id") or ""),
        )
        inverted_index[key] = item

    edges: List[Dict[str, Any]] = []
    for index, edge in enumerate(graph.edges):
        source_id = node_id_of_index.get(edge.source)
        target_id = node_id_of_index.get(edge.target)
        if not source_id or not target_id:
            continue
        source_node = graph.node(edge.source)
        inverted = None
        for rule_code in edge.rule_codes:
            found = inverted_index.get((rule_code, source_node.doc_id))
            if found is None and source_node.doc_id:
                found = inverted_index.get((rule_code, ""))
            if found is not None:
                inverted = found
                break
        edges.append(
            {
                "id": f"g:{index}",
                "source": source_id,
                "target": target_id,
                "relation": edge.relation,
                "relation_label": RELATION_LABELS.get(edge.relation, edge.relation),
                "rule_codes": list(edge.rule_codes),
                "rule_code": edge.rule_code,
                "chain": edge.chain,
                "cross_chain": edge.cross_chain,
                "inverted": inverted is not None,
                "verdict": str(inverted.get("verdict") or "") if inverted else "",
                "basis_clause": str(inverted.get("basis_clause") or "") if inverted else "",
            }
        )

    # 缺环占位也要连上：谁本该在它前面、谁本该在它后面，画出来才看得出
    # 「缺的是哪一环、缺在哪一步」。
    declared = _declared_edges(table)
    for node_kind, detail in sorted(missing_kinds.items()):
        missing_id = f"m:{node_kind}"
        for left, relation, right, rule_codes in declared:
            partner_kind = ""
            if right == node_kind:
                partner_kind = left
            elif left == node_kind:
                partner_kind = right
            if not partner_kind:
                continue
            for partner_id in kind_to_node_ids.get(partner_kind, []):
                if partner_kind == left:
                    source_id, target_id = partner_id, missing_id
                else:
                    source_id, target_id = missing_id, partner_id
                edges.append(
                    {
                        "id": f"m:{missing_id}:{partner_id}:{relation}",
                        "source": source_id,
                        "target": target_id,
                        "relation": relation,
                        "relation_label": RELATION_LABELS.get(relation, relation),
                        "rule_codes": list(rule_codes),
                        "rule_code": rule_codes[0] if rule_codes else "",
                        "chain": chain_of(node_kind),
                        "cross_chain": False,
                        "inverted": False,
                        "verdict": detail["verdict"],
                        "basis_clause": detail["basis_clause"],
                        "missing_link": True,
                    }
                )

    # —— 分层：制度链 → 制度节点行 ——
    # 纵轴按「制度链 → 制度节点类型」分层：同一种文书的多份记录落在**同一行**，
    # 沿时间轴一字排开（页面上「术前讨论记录」是一行，不是四行）；链内按条款
    # 表登记的节点顺序排，没登记的排最后。层号在这里算好，前端只管把 lane
    # 映射成像素。
    by_chain: Dict[str, List[Dict[str, Any]]] = {}
    for node in nodes:
        by_chain.setdefault(node["chain"], []).append(node)

    chain_order = list(CHAIN_NAMES) + [
        key for key in by_chain if key not in CHAIN_NAMES
    ]
    kinds_by_chain: Dict[str, List[str]] = {}
    for name in chain_order:
        members = by_chain.get(name) or []
        kinds: List[str] = []
        for member in members:
            key = member["node_kind"] or UNPLACED_ROW_KEY
            if key not in kinds:
                kinds.append(key)
        registered = [kind for kind in table.nodes if kind in kinds]
        others = [kind for kind in kinds if kind not in table.nodes]
        kinds_by_chain[name] = registered + others

    lane_of_kind: Dict[Tuple[str, str], int] = {}
    chains: List[Dict[str, Any]] = []
    lane = 0
    for name in chain_order:
        members = by_chain.get(name)
        if not members:
            continue
        for kind in kinds_by_chain[name]:
            lane_of_kind[(name, kind)] = lane
            lane += 1
        for member in members:
            key = member["node_kind"] or UNPLACED_ROW_KEY
            member["lane"] = lane_of_kind[(name, key)]
        first_lane = lane_of_kind[(name, kinds_by_chain[name][0])]
        chains.append(
            {
                "name": name,
                "node_count": len(members),
                "edge_count": sum(1 for edge in edges if edge["chain"] == name),
                "first_lane": first_lane,
                "lane_count": len(kinds_by_chain[name]),
            }
        )

    # —— 时间轴 ——
    stamps = []
    for node in nodes:
        moment = _parse_time(node.get("event_time") or "")
        if moment is not None:
            stamps.append(moment)
    axis = _axis(stamps)

    # 缺环占位没有自己的时间，锚在上游文书那一刻。
    event_time_of = {
        node["id"]: node["event_time"] for node in nodes if node["event_time"]
    }
    for node in nodes:
        if node["kind"] != "missing":
            continue
        anchor = ""
        for edge in edges:
            if edge["target"] != node["id"]:
                continue
            anchor = event_time_of.get(edge["source"], "")
            if anchor:
                break
        node["anchor_time"] = anchor or _MISSING_ANCHOR_FALLBACK

    counts = {
        "nodes": len(nodes),
        "edges": len(edges),
        "inverted": sum(1 for edge in edges if edge["inverted"]),
        "missing": sum(1 for node in nodes if node["state"] == "missing"),
        "uncertain": sum(1 for node in nodes if node["state"] == "uncertain"),
        "amended": sum(1 for node in nodes if node["state"] == "amended"),
        "happened": sum(1 for node in nodes if node["state"] == "happened"),
        "chains": len(chains),
    }

    return {
        "visit_no": visit_no,
        "clause_version": table.version,
        "nodes": nodes,
        "edges": edges,
        "chains": chains,
        "axis": axis,
        "counts": counts,
    }


__all__ = [
    "MAX_AXIS_TICKS",
    "NODE_STATE_LABELS",
    "RELATION_LABELS",
    "build_chain_payload",
]
