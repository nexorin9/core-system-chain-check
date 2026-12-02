"""批次级断点共因聚类：把 N 条同源断点归并成 1 条整改项。

一批 60 份病历里挑出 12 条「缺会诊意见处置记录」，把它们做成 12 张整改单推给
医务科，医务科收到的就是 12 张内容几乎一样的单子，要逐张销项；质控科这边也要
逐条勾选确认。**这 12 条其实是一个整改项**：同一个书写人、同一个科室、同一个
班次、同一条制度。

本模块的做法是**断点共因图**：

* 顶点 = 一条断点；
* 边 = 两条断点共享同一个**共因键**；
* 取连通分量 → 每个分量归并成一条整改项。

## 共因键的四个段

共因键是「这几条断点为什么是同一个问题」的答案，四段缺一不可：

============  =====================================================
段            含义
============  =====================================================
制度类型      缺的制度环节类型（缺环断点 = 缺失的环节，如
              ``consult_opinion_treatment``；其它断点 = 制度节点名）
责任科室      这条断点该由谁整改（住院所在科室）
书写人或      书写人（工号）；取不到时退到责任班组
责任班组
时段窗口      断点发生的时段（默认按院内班次切窗）
============  =====================================================

**键缺一段就不归并**。这是本模块最要紧的一条纪律：共因键不完整的断点保持
逐条（一条断点 = 一条整改项），并在说明里写清缺哪一段。理由很实际——键不全
时「同因」只是巧合，比如两个不同科室都缺同一环节，那不是同一个整改项，硬
并成一条会让整改单的责任科室变得说不清。

时段窗口按**院内班次**切：白班 08:00–20:00、夜班 20:00–次日 08:00。凌晨
（00:00–08:00）的那一段属于**前一日 20:00 起**的夜班，不按日历日另起一窗——
否则夜班跨零点的记录会被切成两个窗口，同一个夜班的问题就并不到一起。

## 代表断点

一个整改项对外只推一条单，单上要写清「先补哪一条」。代表断点取
**簇内最早发生、且条款最严**的那条：

* 「最早发生」——先发生的是根因，补了它，下游才可能自己好起来；
* 「条款最严」——同一时刻的断点按结论严重度取（缺环 > 时序倒挂 > 超期 >
  缺签 > 频次不足）。条款号只作稳定排序用：条款表里的 R1–R15 是**编号**，
  编号大小不等于严格程度，拿编号排序等于按字母排。

簇内断点全集与可回指的文书号列表一并给出，质控员点任意一条都能回到原文行。

## 与参考实现的关系

连通分量的算法与参考实现（``transforms/largest_connected_components.py`` 的
``sp.csgraph.connected_components`` + 取规模最大的 k 个）**一致**，库从 scipy
换成 networkx（生产依赖里不装 scipy）。对照测试用参考实现逐分量核对：整图
的连通分量划分必须与参考实现逐分量相等。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import networkx as nx

from ..models import Breakpoint
from .verdicts import (
    VERDICT_FREQUENCY,
    VERDICT_INVERSION,
    VERDICT_MISSING,
    VERDICT_MISSING_SIGN,
    VERDICT_OVERDUE,
)

#: 共因键的段名（顺序与 :attr:`CommonCauseKey.parts` 一致）。
KEY_PART_LABELS: Tuple[str, ...] = (
    "制度类型",
    "责任科室",
    "书写人或责任班组",
    "时段窗口",
)

#: 结论严重度（越大越严）：代表断点取「最早发生且条款最严」时用。
#:
#: 排序依据是**这一环做没做**，不是条款编号大小：
#:
#: * 缺环 —— 制度环节整个没做，最该先补；
#: * 时序倒挂 —— 做了但顺序错了；
#: * 超期 —— 做了但超时；
#: * 缺签 —— 双人签署缺一边；
#: * 频次不足 —— 次数没达到阈值。
VERDICT_SEVERITY: Mapping[str, int] = {
    VERDICT_MISSING: 5,
    VERDICT_INVERSION: 4,
    VERDICT_OVERDUE: 3,
    VERDICT_MISSING_SIGN: 2,
    VERDICT_FREQUENCY: 1,
}

#: 时段窗口切法：按院内班次切。
WINDOW_SHIFT = "shift"
#: 时段窗口切法：按日历日切。
WINDOW_DAY = "day"
#: 时段窗口切法：不切窗（此时时段窗口恒缺，共因键不完整，逐条不归并）。
WINDOW_NONE = "none"

#: 白班起始时刻（08:00）。
SHIFT_DAY_START_HOUR = 8
#: 夜班起始时刻（20:00）。
SHIFT_NIGHT_START_HOUR = 20


@dataclass(frozen=True)
class CommonCauseKey:
    """共因键。

    Attributes:
        parts: 键的各段，顺序见 :data:`KEY_PART_LABELS`。
        missing: 缺失的段名。空元组表示键完整；非空表示**不归并**，
            保持逐条。
    """

    parts: Tuple[str, ...]
    missing: Tuple[str, ...] = ()

    def as_tuple(self) -> Tuple[str, ...]:
        """转成可哈希元组。"""
        return self.parts

    @property
    def is_complete(self) -> bool:
        """键是否完整（完整才允许归并）。"""
        return not self.missing

    def label(self) -> str:
        """人能读的键描述，页面上显示整改项归并依据。"""
        return " / ".join(part if part else "（空）" for part in self.parts)

    def missing_label(self) -> str:
        """缺失段的说明（键完整时返回空串）。"""
        if not self.missing:
            return ""
        return "、".join(self.missing)


def shift_window(moment: datetime) -> str:
    """按院内班次切时段窗口。

    白班 08:00–20:00、夜班 20:00–次日 08:00。凌晨（00:00–08:00）的那一段
    归**前一日 20:00 起**的夜班——夜班跨零点的记录不该被切成两个窗口。

    Args:
        moment: 断点发生时刻。

    Returns:
        窗口标签，如 ``2026-11-23 白班`` / ``2026-11-23 夜班``。
    """
    if moment.hour >= SHIFT_NIGHT_START_HOUR:
        return f"{moment:%Y-%m-%d} 夜班"
    if moment.hour >= SHIFT_DAY_START_HOUR:
        return f"{moment:%Y-%m-%d} 白班"
    previous = moment.date() - timedelta(days=1)
    return f"{previous:%Y-%m-%d} 夜班"


def day_window(moment: datetime) -> str:
    """按日历日切时段窗口。"""
    return f"{moment:%Y-%m-%d}"


def time_window(moment: Optional[datetime], policy: str = WINDOW_SHIFT) -> str:
    """按时段窗口切法取窗口标签。

    Args:
        moment: 断点发生时刻；为空表示取不到。
        policy: 切法，见 :data:`WINDOW_SHIFT` / :data:`WINDOW_DAY` /
            :data:`WINDOW_NONE`。

    Returns:
        窗口标签；取不到时刻或按 ``WINDOW_NONE`` 时返回空串。
    """
    if moment is None:
        return ""
    if policy == WINDOW_SHIFT:
        return shift_window(moment)
    if policy == WINDOW_DAY:
        return day_window(moment)
    return ""


def common_cause_key(
    breakpoint: Breakpoint,
    *,
    dept_code: str = "",
    staff_code: str = "",
    team_code: str = "",
    window: str = WINDOW_SHIFT,
) -> CommonCauseKey:
    """取一条断点的共因键（四段）。

    Args:
        breakpoint: 断点。
        dept_code: 责任科室（住院所在科室）。
        staff_code: 书写人工号；取不到时退到责任班组。
        team_code: 责任班组。
        window: 时段窗口切法。

    Returns:
        :class:`CommonCauseKey`；缺段的键 :attr:`~CommonCauseKey.is_complete`
        为 ``False``，保持逐条不归并。
    """
    kind = (breakpoint.node_kind or breakpoint.rule_code or "").strip()
    dept = (dept_code or "").strip()
    owner = (staff_code or team_code or "").strip()
    slot = time_window(breakpoint.doc_time, window)

    parts = (kind, dept, owner, slot)
    missing: List[str] = []
    if not kind:
        missing.append(KEY_PART_LABELS[0])
    if not dept:
        missing.append(KEY_PART_LABELS[1])
    if not owner:
        missing.append(KEY_PART_LABELS[2])
    if not slot:
        missing.append(KEY_PART_LABELS[3])

    return CommonCauseKey(parts=parts, missing=tuple(missing))


def build_common_cause_graph(keys: Sequence[CommonCauseKey]) -> nx.Graph:
    """按共因键建断点共因图。

    顶点下标与断点下标一一对应；共享同一个**完整**共因键的断点两两连边。
    键不完整的断点**不连边**——它们各自成孤点，不会被并进别人的整改项。

    Args:
        keys: 每条断点的共因键。

    Returns:
        :class:`networkx.Graph`（无向图，弱连通）。
    """
    graph = nx.Graph()
    for index in range(len(keys)):
        graph.add_node(index)
    buckets: Dict[Tuple[str, ...], List[int]] = {}
    for index, key in enumerate(keys):
        if not key.is_complete:
            continue
        buckets.setdefault(key.as_tuple(), []).append(index)
    for members in buckets.values():
        for left in range(len(members)):
            for right in range(left + 1, len(members)):
                graph.add_edge(members[left], members[right])
    return graph


def largest_connected_components(
    graph: nx.Graph,
    num_components: Optional[int] = None,
) -> List[List[int]]:
    """取规模最大的 k 个弱连通分量。

    规模相同的分量按「最小顶点下标」升序排，保证同一批数据重复跑出来的
    归并结果一致，不随字典顺序抖动。

    Args:
        graph: 无向图。
        num_components: 取前几个分量；``None`` 表示全取。

    Returns:
        分量列表，每个分量是排好序的顶点下标列表。
    """
    if num_components is not None and num_components <= 0:
        return []
    components = [sorted(members) for members in nx.connected_components(graph)]
    components.sort(key=lambda members: (-len(members), members[0] if members else 0))
    if num_components is None:
        return components
    return components[:num_components]


def _severity(breakpoint: Breakpoint) -> int:
    """断点的严重度；不在词表里按 0 计。"""
    return VERDICT_SEVERITY.get(breakpoint.verdict, 0)


def _representative_index(
    breakpoints: Sequence[Breakpoint], members: Sequence[int]
) -> int:
    """取簇内代表断点：最早发生、且条款最严的那条。

    排序键最后落到文书号上，不用下标——同一批数据换个顺序重跑，代表断点
    必须还是同一条，否则整改项标识会跟着抖动。

    Args:
        breakpoints: 整批断点。
        members: 簇内断点下标。

    Returns:
        代表断点下标。
    """
    return min(
        members,
        key=lambda index: (
            breakpoints[index].doc_time or datetime.min,
            -_severity(breakpoints[index]),
            breakpoints[index].rule_code,
            breakpoints[index].doc_id,
            index,
        ),
    )


@dataclass
class RectificationItem:
    """归并后的一条整改项。

    一条整改项 = 一个共因簇。对外推**一张**单，单上带代表断点；簇内其余断点
    留在簇里，供质控员逐条核对，不重复开单。

    Attributes:
        key: 共因键。
        members: 簇内断点下标（升序）。
        representative: 代表断点下标——簇内**最早发生**且条款最严的一条。
        doc_ids: 簇内断点可回指的文书号（升序去重）。
        breakpoints: 簇内断点全集。
        visit_nos: 簇内断点涉及的住院号（升序去重）。
        representative_breakpoint: 代表断点本身。
    """

    key: CommonCauseKey
    members: Tuple[int, ...]
    representative: int
    doc_ids: Tuple[str, ...] = ()
    breakpoints: Tuple[Breakpoint, ...] = ()
    visit_nos: Tuple[str, ...] = ()
    representative_breakpoint: Optional[Breakpoint] = None
    kind_label: str = ""

    @property
    def size(self) -> int:
        """簇内断点条数。"""
        return len(self.members)

    @property
    def is_grouped(self) -> bool:
        """是否真的归并了（一条断点自成一簇不算归并）。"""
        return self.size > 1

    @property
    def ungrouped_reason(self) -> str:
        """不归并的原因；键完整时返回空串。"""
        if self.key.is_complete:
            return ""
        return (
            f"共因键不完整（缺 {self.key.missing_label()}），"
            "保持逐条不归并"
        )

    def label(self) -> str:
        """人能读的归并依据。"""
        return self.key.label()

    @property
    def item_id(self) -> str:
        """整改项标识（幂等位）。

        同一条整改项重复归并得到同一个标识——质控员重跑一遍批次，
        推给医务科的还是同一张单。键完整时只按键本身算，与簇内断点的
        先后无关；键不完整时（逐条）把代表断点的文书号一并算进去，
        保证不同断点不会撞成同一个标识。
        """
        raw = "|".join(self.key.parts)
        if not self.key.is_complete:
            representative = self.representative_breakpoint
            raw = raw + "|" + (representative.doc_id if representative else "")
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return f"RC-{digest[:16]}"

    def part(self, index: int) -> str:
        """取共因键的第 ``index`` 段（越界返回空串）。"""
        if 0 <= index < len(self.key.parts):
            return self.key.parts[index]
        return ""


def cluster_breakpoints(
    breakpoints: Sequence[Breakpoint],
    *,
    staff_by_doc: Optional[Mapping[str, str]] = None,
    dept_by_visit: Optional[Mapping[str, str]] = None,
    team_by_visit: Optional[Mapping[str, str]] = None,
    staff_by_visit_doc: Optional[Mapping[Tuple[str, str], str]] = None,
    num_components: Optional[int] = None,
    window: str = WINDOW_SHIFT,
    node_labels: Optional[Mapping[str, str]] = None,
) -> List[RectificationItem]:
    """把批次里的断点按共因归并成整改项。

    Args:
        breakpoints: 批次断点。
        staff_by_doc: 文书号 → 书写人工号。
        dept_by_visit: 住院号 → 责任科室。
        team_by_visit: 住院号 → 责任班组（书写人取不到时的兜底）。
        staff_by_visit_doc: （住院号, 文书号）→ 书写人工号；跨住院同号文书时
            用它，避免串号。
        num_components: 取规模最大的几个分量；``None`` 表示全取。
        window: 时段窗口切法。
        node_labels: 制度节点名 → 院内标签（如 ``consult_opinion_treatment``
            → 「会诊意见处置记录」）。页面上给质控员看的是标签，不是代码。

    Returns:
        :class:`RectificationItem` 列表，按簇规模降序、同规模按代表断点下标升序。
    """
    if not breakpoints:
        return []

    staff_by_doc = staff_by_doc or {}
    dept_by_visit = dept_by_visit or {}
    team_by_visit = team_by_visit or {}
    node_labels = node_labels or {}

    keys = [
        common_cause_key(
            item,
            dept_code=dept_by_visit.get(item.visit_no, ""),
            staff_code=_owner_of(item, staff_by_doc, staff_by_visit_doc),
            team_code=team_by_visit.get(item.visit_no, ""),
            window=window,
        )
        for item in breakpoints
    ]
    graph = build_common_cause_graph(keys)
    components = largest_connected_components(graph, num_components)

    items: List[RectificationItem] = []
    for members in components:
        if not members:
            continue
        member_breakpoints = tuple(breakpoints[index] for index in members)
        representative = _representative_index(breakpoints, members)
        items.append(
            RectificationItem(
                key=keys[members[0]],
                members=tuple(members),
                representative=representative,
                doc_ids=tuple(
                    sorted({item.doc_id for item in member_breakpoints if item.doc_id})
                ),
                breakpoints=member_breakpoints,
                visit_nos=tuple(
                    sorted({item.visit_no for item in member_breakpoints if item.visit_no})
                ),
                representative_breakpoint=breakpoints[representative],
                kind_label=node_labels.get(keys[members[0]].parts[0], "")
                if keys[members[0]].parts
                else "",
            )
        )

    items.sort(
        key=lambda item: (
            -item.size,
            item.representative,
        )
    )
    return items


def _owner_of(
    breakpoint: Breakpoint,
    staff_by_doc: Mapping[str, str],
    staff_by_visit_doc: Optional[Mapping[Tuple[str, str], str]],
) -> str:
    """取断点证据文书的书写人。

    跨住院同号文书时优先用「（住院号, 文书号）」这一对，避免串号。
    """
    if staff_by_visit_doc:
        scoped = staff_by_visit_doc.get((breakpoint.visit_no, breakpoint.doc_id))
        if scoped:
            return scoped
    return staff_by_doc.get(breakpoint.doc_id, "")


@dataclass
class ClusterStats:
    """归并结果的统计口径。

    Attributes:
        breakpoints: 断点总条数。
        items: 整改项条数。
        grouped_items: 真正归并（簇内 >1 条）的整改项条数。
        grouped_breakpoints: 被归并的断点条数。
        single_items: 保持逐条的断点条数。
        ungrouped_reasons: 键不全的说明（按出现次数排序）。
    """

    breakpoints: int = 0
    items: int = 0
    grouped_items: int = 0
    grouped_breakpoints: int = 0
    single_items: int = 0
    ungrouped_reasons: List[str] = field(default_factory=list)

    def as_rows(self) -> List[Tuple[str, str]]:
        """转成统计口径表的一行行（项目, 取值）。"""
        return [
            ("断点总条数", str(self.breakpoints)),
            ("整改项条数", str(self.items)),
            ("已归并整改项", f"{self.grouped_items} 项"),
            ("归并覆盖断点", f"{self.grouped_breakpoints} 条"),
            ("保持逐条的断点", f"{self.single_items} 条"),
        ]


def cluster_stats(items: Sequence[RectificationItem]) -> ClusterStats:
    """统计归并口径。"""
    stats = ClusterStats(items=len(items))
    for item in items:
        stats.breakpoints += item.size
        if item.is_grouped:
            stats.grouped_items += 1
            stats.grouped_breakpoints += item.size
        else:
            stats.single_items += 1
        reason = item.ungrouped_reason
        if reason and reason not in stats.ungrouped_reasons:
            stats.ungrouped_reasons.append(reason)
    return stats
