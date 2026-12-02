"""证据三元组索引：去重、边掩码与原文行号回指。

一条断点必须能回答三个问题：**哪份文书**、**对应哪个制度节点**、**凭什么
说这两者构成一条依赖**。这三样被压成一个三元组：

.. code-block:: text

    TripletLike = (文书, 制度节点, 关系)

索引做四件事：

* **可回指** —— 每条证据带 ``doc_id``、原文行号（拿不到行号时退到段落序号）
  与条款快照 ID，点回原文行不用再猜；
* **可去重** —— 同一制度节点的多次记录只留首次（官方文件未规定补记违规，
  补记只标记不判违规），因此去重后采信的条目数 = 制度节点数；「首次」按
  ``(事件时间, 来源指针, 文书号)`` 取，与判定内核的去重口径一致；
* **可掩码** —— 每条边都带掩码分类：**采信**还是**剔除**、剔除的原因是什么
  （簇外制度 / 被补记版本 / 同环节后续版本 / 未归位）。页面回指时**只展开
  采信文书**，被剔除的边带着原因一起留在记录里，不静默消失；
* **可对照** —— 索引的组织方式（保序去重、节点与边分离、按 id 取回）与
  ``torch_geometric.llm.large_graph_indexer.LargeGraphIndexer`` 的
  ``from_triplets`` / ``get_unique_node_features`` 同构，
  ``tests/test_evidence_indexer.py`` 用真装的 torch-geometric 做逐字段对照。

**边的关系名从哪来**
------------------------

条款表声明的依赖是 ``(起点环节, 关系, 终点环节)``。一份文书落在某个环节上，
就参与该环节**全部**声明过的依赖：作为起点时，关系是它自己触发的那条；
作为终点时，关系是别人依赖它的那条。因此同一份文书可能出现多个三元组
（关系不同）——例如手术医嘱参与「术前讨论 precedes 手术医嘱」，也在别的条款
里作为被依赖方出现。

**掩码的判据与参考实现的差别**
--------------------------

掩码的**结构**与参考实现 ``filter_adj`` 的保留掩码一致：与边表同序的布尔
序列，``True`` 表示这条边被采信。但**判据**是本产品自己的——参考实现按
「端点是否在保留集合内」过滤，本产品按「这份文书是不是该制度环节的首次
记录、是不是在本科室适用范围内、归位是否确定」判断。判据不同，结论不同，
这是有意的：簇外制度与被补记版本是本产品的业务事实，参考实现里没有。

**落盘去重**
--------------------------

索引的每条边都带一个稳定的键 ``(文书, 制度节点, 关系)``，落库时按这个键
幂等写入；同一住院内重复落盘不会多出第二条。落盘后掩码分类一起存下来，
服务重启后重建的索引与重启前逐字相同。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

#: 证据三元组：(文书号, 制度节点类型, 关系名)。
TripletLike = Tuple[str, str, str]

#: 关系名白名单，与 :class:`csqc.models.Relation` 对齐。
RELATION_NAMES: Tuple[str, ...] = ("precedes", "requires", "within", "signed_by")

#: 原文行号在来源指针里的写法，取数适配层统一落成 ``<文件>#行<行号>``。
_LINE_RE = re.compile(r"#行(\d+)")

#: 段落序号在来源指针里的写法：``<文件>#行<行号>#段<段落序号>``。
#:
#: 现场导出表给了「段落序号」列时用段落序号回指（一份文书里有多段时，
#: 行号指到的是导出表的那一行，段落序号指到的是文书里的那一段）。
_PARAGRAPH_RE = re.compile(r"#段(\d+)")


def ordered_set(values: Iterable[str]) -> List[str]:
    """保序去重：保留首次出现的顺序。

    与参考实现的 ``ordered_set`` 同语义。这里的顺序不是随意的——它就是
    「采信文书的先后顺序」，页面展开证据时按这个顺序显示，因此去重必须
    保序而不是用集合。
    """
    return list(dict.fromkeys(values))


def parse_line_no(source_ref: str) -> Optional[int]:
    """从来源指针里取原文行号；取不到返回 ``None``。

    Args:
        source_ref: 来源指针，形如 ``batch_sample.xlsx#行12``。

    Returns:
        行号；指针里没有行号时返回 ``None``（不猜、不填 0）。
    """
    if not source_ref:
        return None
    match = _LINE_RE.search(source_ref)
    if match is None:
        return None
    return int(match.group(1))


def parse_paragraph_no(source_ref: str) -> Optional[int]:
    """从来源指针里取段落序号；取不到返回 ``None``。

    Args:
        source_ref: 来源指针，形如 ``batch_sample.xlsx#行12#段3``。

    Returns:
        段落序号；指针里没有段落序号时返回 ``None``（不猜、不填 0）。
    """
    if not source_ref:
        return None
    match = _PARAGRAPH_RE.search(source_ref)
    if match is None:
        return None
    return int(match.group(1))


class MaskReason(str, Enum):
    """边掩码分类。

    一条边要么**采信**（这条文书是该制度环节首次记录，在适用范围内、归位
    确定），要么**剔除**并写明原因。剔除分四类：

    * :attr:`OUT_OF_SCOPE` —— **簇外制度**：该制度环节在本科室不适用；
    * :attr:`AMENDED_VERSION` —— **被补记版本**：同一环节的后续版本带补记
      标记（当场做了、事后补了一版），当场那次已采信，这一版只留档；
    * :attr:`SUPERSEDED` —— 同环节的后续版本（不带补记标记）；
    * :attr:`UNPLACED` —— 文书归位不确定或归不上，不纳入证据。

    剔除**不是**合规也不是违规：它只说明这条边没参与判定，质控员展开证据
    时不该看到它，但记录里必须留着并写明原因。
    """

    ADOPTED = "采信"
    OUT_OF_SCOPE = "簇外制度"
    AMENDED_VERSION = "被补记版本"
    SUPERSEDED = "同环节后续版本"
    UNPLACED = "未归位"

    @classmethod
    def values(cls) -> List[str]:
        """全部掩码分类取值（页面图例与测试断言用）。"""
        return [item.value for item in cls]

    @classmethod
    def dropped_values(cls) -> List[str]:
        """全部剔除类取值。"""
        return [item.value for item in cls if item is not cls.ADOPTED]


@dataclass(frozen=True)
class LineRef:
    """一条证据的原文回指。

    质控员点一条断点，要能点回**原文的那一行**（或**那一段**），并看到当时
    依据的是哪一版条款的哪一条（条款快照 ID）。三样凑齐才叫「可回指」。

    Attributes:
        doc_id: 文书号。
        source_ref: 来源指针（原始文件 + 行号 / 段落序号）。
        line_no: 原文行号；取不到时为空。
        paragraph_no: 段落序号；取不到时为空。
        snapshot_id: 条款快照 ID；判定留痕时写下的那一版条款原文的哈希。
    """

    doc_id: str
    source_ref: str = ""
    line_no: Optional[int] = None
    paragraph_no: Optional[int] = None
    snapshot_id: str = ""

    @property
    def has_locator(self) -> bool:
        """有没有可回指的定位（行号或段落序号）。"""
        return self.line_no is not None or self.paragraph_no is not None

    @property
    def pointer(self) -> str:
        """人可读的原文指针，页面上直接显示。

        行号优先；没有行号但有段落序号时退到段落；两样都没有就只显示
        文书号——**不猜、不填 0**。
        """
        if self.line_no is not None:
            return f"{self.doc_id} 第 {self.line_no} 行"
        if self.paragraph_no is not None:
            return f"{self.doc_id} 第 {self.paragraph_no} 段"
        return self.doc_id

    def to_row(self) -> Dict[str, Any]:
        """转成落库用的一行。"""
        return {
            "doc_id": self.doc_id,
            "source_ref": self.source_ref,
            "line_no": self.line_no,
            "paragraph_no": self.paragraph_no,
            "snapshot_id": self.snapshot_id,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "LineRef":
        """从落库的一行还原回指。"""
        line_no = row.get("line_no")
        paragraph_no = row.get("paragraph_no")
        return cls(
            doc_id=str(row.get("doc_id", "")),
            source_ref=str(row.get("source_ref", "")),
            line_no=int(line_no) if line_no is not None else None,
            paragraph_no=int(paragraph_no) if paragraph_no is not None else None,
            snapshot_id=str(row.get("snapshot_id", "")),
        )


@dataclass(frozen=True)
class EvidenceTriplet:
    """一条证据三元组。

    Attributes:
        doc_id: 文书号（医嘱号 / 记录号）。
        node_kind: 制度节点类型，如 ``preop_discussion``。
        relation: 关系名，取值见 :data:`RELATION_NAMES`。
        event_time: 事件时间，文本形态 ``YYYY-MM-DD HH:MM:SS``。
        source_ref: 来源指针，可回指到原始文件与行号 / 段落序号。
        line_no: 原文行号；从 ``source_ref`` 解析，取不到时为空。
        paragraph_no: 段落序号；从 ``source_ref`` 解析，取不到时为空。
        snapshot_id: 条款快照 ID；这条证据当时依据的是哪一版条款原文。
        amend_flag: 该文书是否带补记 / 修订标记。
    """

    doc_id: str
    node_kind: str
    relation: str
    event_time: str = ""
    source_ref: str = ""
    line_no: Optional[int] = None
    paragraph_no: Optional[int] = None
    snapshot_id: str = ""
    amend_flag: bool = False

    @classmethod
    def make(
        cls,
        doc_id: str,
        node_kind: str,
        relation: str,
        *,
        event_time: str = "",
        source_ref: str = "",
        snapshot_id: str = "",
        amend_flag: bool = False,
    ) -> "EvidenceTriplet":
        """构造一条三元组，行号与段落序号从来源指针里解析。"""
        return cls(
            doc_id=doc_id,
            node_kind=node_kind,
            relation=relation,
            event_time=event_time,
            source_ref=source_ref,
            line_no=parse_line_no(source_ref),
            paragraph_no=parse_paragraph_no(source_ref),
            snapshot_id=snapshot_id,
            amend_flag=amend_flag,
        )

    def as_tuple(self) -> TripletLike:
        """本产品形态的三元组：(文书, 制度节点, 关系)。"""
        return (self.doc_id, self.node_kind, self.relation)

    def to_reference_triplet(self) -> TripletLike:
        """映射成参考实现的 ``(源, 关系, 目标)`` 形态。

        文书是源、制度节点是目标、关系名居中——与参考实现的
        ``from_triplets`` 输入契约一致，对照测试才有意义。
        """
        return (self.doc_id, self.relation, self.node_kind)

    @property
    def pointer(self) -> str:
        """人可读的原文指针，页面上直接显示。"""
        return self.line_ref().pointer

    def line_ref(self) -> LineRef:
        """本条三元组的原文回指。"""
        return LineRef(
            doc_id=self.doc_id,
            source_ref=self.source_ref,
            line_no=self.line_no,
            paragraph_no=self.paragraph_no,
            snapshot_id=self.snapshot_id,
        )

    def to_row(self) -> Dict[str, Any]:
        """转成落库用的一行。"""
        return {
            "doc_id": self.doc_id,
            "node_kind": self.node_kind,
            "relation": self.relation,
            "event_time": self.event_time,
            "source_ref": self.source_ref,
            "line_no": self.line_no,
            "paragraph_no": self.paragraph_no,
            "snapshot_id": self.snapshot_id,
            "amend_flag": 1 if self.amend_flag else 0,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "EvidenceTriplet":
        """从落库的一行还原三元组。"""
        line_no = row.get("line_no")
        paragraph_no = row.get("paragraph_no")
        return cls(
            doc_id=str(row.get("doc_id", "")),
            node_kind=str(row.get("node_kind", "")),
            relation=str(row.get("relation", "")),
            event_time=str(row.get("event_time", "")),
            source_ref=str(row.get("source_ref", "")),
            line_no=int(line_no) if line_no is not None else None,
            paragraph_no=int(paragraph_no) if paragraph_no is not None else None,
            snapshot_id=str(row.get("snapshot_id", "")),
            amend_flag=bool(row.get("amend_flag", 0)),
        )


@dataclass(frozen=True)
class MaskedEdge:
    """一条边及其掩码分类。

    Attributes:
        triplet: 边本身（文书, 制度节点, 关系）。
        reason: 掩码分类，见 :class:`MaskReason`。
        detail: 人可读的剔除 / 采信原因，直接显示在页面上。
    """

    triplet: EvidenceTriplet
    reason: MaskReason
    detail: str = ""

    @property
    def adopted(self) -> bool:
        """是否被采信。"""
        return self.reason is MaskReason.ADOPTED

    @property
    def key(self) -> TripletLike:
        """边的稳定键 ``(文书, 制度节点, 关系)``。"""
        return self.triplet.as_tuple()

    @property
    def doc_id(self) -> str:
        """边对应的文书号。"""
        return self.triplet.doc_id

    @property
    def node_kind(self) -> str:
        """边对应的制度节点类型。"""
        return self.triplet.node_kind


@dataclass(frozen=True)
class EvidenceIndex:
    """一次住院的证据索引（带边掩码）。

    Attributes:
        indexer: 保序去重后的节点 / 边清单（与参考实现同构的那部分）。
        edges: 全部边及其掩码分类，顺序与 ``indexer.triplets`` 一致。
        line_refs: 文书号 → 原文回指。
    """

    indexer: "EvidenceIndexer"
    edges: Tuple[MaskedEdge, ...] = ()
    line_refs: Mapping[str, LineRef] = field(default_factory=dict)

    # —— 掩码视图 ——

    @property
    def edge_mask(self) -> Tuple[bool, ...]:
        """与边表同序的布尔掩码：``True`` 表示采信。

        结构与参考实现 ``filter_adj`` 的保留掩码一致（与边表同序、逐条对应），
        判据是本产品自己的。
        """
        return tuple(edge.adopted for edge in self.edges)

    @property
    def adopted_edges(self) -> Tuple[MaskedEdge, ...]:
        """采信的边（页面展开证据时只展开这些）。"""
        return tuple(edge for edge in self.edges if edge.adopted)

    @property
    def dropped_edges(self) -> Tuple[MaskedEdge, ...]:
        """被剔除的边（带着剔除原因，不静默消失）。"""
        return tuple(edge for edge in self.edges if not edge.adopted)

    @property
    def adopted_triplets(self) -> Tuple[EvidenceTriplet, ...]:
        """采信的证据三元组。"""
        return tuple(edge.triplet for edge in self.adopted_edges)

    @property
    def adopted_doc_ids(self) -> Tuple[str, ...]:
        """采信的文书号清单（保序去重）。"""
        return ordered_set([edge.doc_id for edge in self.adopted_edges])

    @property
    def pool_node_kinds(self) -> Tuple[str, ...]:
        """证据池覆盖的制度节点类型（保序）。

        证据池 = 归位确定、且在适用范围内的文书。池外的文书不进结论，
        因此它们的制度环节也不计入「覆盖到的制度节点数」。
        """
        return ordered_set([edge.node_kind for edge in self.adopted_edges])

    @property
    def node_count(self) -> int:
        """证据池覆盖到的制度节点数。

        **去重后的采信条数 = 这个数**：同一制度环节的多次记录只留首次，
        采信的文书一份也不多、一份也不少。
        """
        return len(self.pool_node_kinds)

    def adopted_by_node(self) -> Dict[str, EvidenceTriplet]:
        """制度节点 → 该节点采信的那条证据。

        收敛后条目数 = 制度节点数：同一节点的多次记录只留首次。采信边按
        制度环节归拢，一个环节恰好一条。
        """
        adopted: Dict[str, EvidenceTriplet] = {}
        for edge in self.adopted_edges:
            adopted.setdefault(edge.node_kind, edge.triplet)
        return adopted

    def mask_counts(self) -> Dict[str, int]:
        """各掩码分类的条数（页面摘要条用）。"""
        counts = {reason.value: 0 for reason in MaskReason}
        for edge in self.edges:
            counts[edge.reason.value] += 1
        return counts

    def dropped_of(self, reason: MaskReason) -> Tuple[MaskedEdge, ...]:
        """取某一类剔除原因的边。"""
        return tuple(edge for edge in self.edges if edge.reason is reason)

    def line_ref(self, doc_id: str) -> Optional[LineRef]:
        """取某份文书的原文回指；没有则返回 ``None``。"""
        return self.line_refs.get(doc_id)

    def pointer_for(self, node_kind: str) -> str:
        """某制度节点的原文指针；节点不在索引里时返回空串。"""
        item = self.indexer.for_node(node_kind)
        return item.pointer if item is not None else ""

    # —— 落盘 ——

    def to_rows(self) -> List[Dict[str, Any]]:
        """转成落库用的行清单（每行一条边，带掩码分类）。"""
        rows: List[Dict[str, Any]] = []
        for edge in self.edges:
            row = edge.triplet.to_row()
            row["mask_reason"] = edge.reason.value
            row["mask_detail"] = edge.detail
            row["adopted"] = 1 if edge.adopted else 0
            rows.append(row)
        return rows

    @classmethod
    def from_rows(
        cls,
        rows: Sequence[Mapping[str, Any]],
        *,
        line_refs: Optional[Mapping[str, LineRef]] = None,
    ) -> "EvidenceIndex":
        """从落库的行走回索引（服务重启后掩码不丢）。

        Args:
            rows: 落库的边行，按落盘顺序给出。
            line_refs: 原文回指；缺省从行里现算。

        Returns:
            :class:`EvidenceIndex`。
        """
        triplets = [EvidenceTriplet.from_row(row) for row in rows]
        indexer = EvidenceIndexer.from_triplets(triplets)
        edges: List[MaskedEdge] = []
        for triplet in indexer.triplets:
            reason_text = ""
            detail = ""
            for row in rows:
                if (
                    str(row.get("doc_id", "")) == triplet.doc_id
                    and str(row.get("node_kind", "")) == triplet.node_kind
                    and str(row.get("relation", "")) == triplet.relation
                ):
                    reason_text = str(row.get("mask_reason", "") or "")
                    detail = str(row.get("mask_detail", "") or "")
                    break
            reason = MaskReason.ADOPTED
            for candidate in MaskReason:
                if candidate.value == reason_text:
                    reason = candidate
                    break
            edges.append(MaskedEdge(triplet=triplet, reason=reason, detail=detail))

        if line_refs is None:
            line_refs = {triplet.doc_id: triplet.line_ref() for triplet in indexer.triplets}
        return cls(indexer=indexer, edges=tuple(edges), line_refs=dict(line_refs))


class EvidenceIndexer:
    """证据三元组索引（保序去重的那一半）。

    与参考实现一样，节点与边分开存：文书节点、制度节点各一份有序去重
    清单，三元组是第三份。取回按 id 走，不需要线性扫描。

    掩码与原文回指在 :class:`EvidenceIndex` 上；本类只管「有哪些边、哪些
    节点、按什么顺序」。
    """

    def __init__(
        self,
        doc_ids: Sequence[str],
        node_kinds: Sequence[str],
        triplets: Sequence[EvidenceTriplet],
    ) -> None:
        """直接构造（要求传入的清单已唯一）。

        Args:
            doc_ids: 文书号清单，有序且唯一。
            node_kinds: 制度节点清单，有序且唯一。
            triplets: 证据三元组，键（文书, 节点, 关系）唯一。

        Raises:
            ValueError: 文书号或三元组重复——索引里出现两条同样的边，
                回指时说不清该回哪一条。
        """
        doc_list = list(doc_ids)
        node_list = list(node_kinds)
        items = list(triplets)
        keys = [item.as_tuple() for item in items]

        if len(doc_list) != len(set(doc_list)):
            raise ValueError("文书号清单必须唯一")
        if len(keys) != len(set(keys)):
            raise ValueError(
                f"证据三元组必须唯一，重复项：{_first_duplicate(keys)}"
            )

        self._doc_ids: List[str] = doc_list
        self._node_kinds: List[str] = node_list
        self._triplets: List[EvidenceTriplet] = items
        self._doc_index: Dict[str, int] = {d: i for i, d in enumerate(doc_list)}
        self._node_index: Dict[str, int] = {n: i for i, n in enumerate(node_list)}
        self._triplet_index: Dict[TripletLike, int] = {
            key: i for i, key in enumerate(keys)
        }

    # —— 构造 ——

    @classmethod
    def from_triplets(
        cls, triplets: Iterable[EvidenceTriplet]
    ) -> "EvidenceIndexer":
        """从三元组序列建索引。

        与参考实现的 ``from_triplets`` 同语义：节点按首次出现顺序去重，
        边保序去重（重复的边只留第一次），最后统一建表。

        Args:
            triplets: 证据三元组序列。

        Returns:
            :class:`EvidenceIndexer`。
        """
        docs: List[str] = []
        nodes: List[str] = []
        items: List[EvidenceTriplet] = []
        seen: set = set()
        for item in triplets:
            key = item.as_tuple()
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
            docs.append(item.doc_id)
            nodes.append(item.node_kind)
        return cls(ordered_set(docs), ordered_set(nodes), items)

    # —— 取回 ——

    @property
    def triplets(self) -> Tuple[EvidenceTriplet, ...]:
        """全部三元组（保序）。"""
        return tuple(self._triplets)

    @property
    def triplet_count(self) -> int:
        return len(self._triplets)

    @property
    def doc_count(self) -> int:
        return len(self._doc_ids)

    @property
    def node_count(self) -> int:
        return len(self._node_kinds)

    def unique_docs(self) -> List[str]:
        """唯一文书号清单（保序）。"""
        return list(self._doc_ids)

    def unique_node_kinds(self) -> List[str]:
        """唯一制度节点清单（保序）。"""
        return list(self._node_kinds)

    def unique_ids(self) -> List[str]:
        """全部参与节点（文书 + 制度节点）的保序去重清单。

        顺序与参考实现的节点清单一致：逐条三元组先文书后节点，逐字比对时
        用它做断言。
        """
        ids: List[str] = []
        for item in self._triplets:
            ids.append(item.doc_id)
            ids.append(item.node_kind)
        return ordered_set(ids)

    def to_triplets(self) -> Iterator[EvidenceTriplet]:
        """按顺序产出三元组。"""
        return iter(self._triplets)

    def to_reference_triplets(self) -> Iterator[TripletLike]:
        """按顺序产出参考实现形态的 ``(源, 关系, 目标)`` 三元组。"""
        return iter([item.to_reference_triplet() for item in self._triplets])

    def index_of(self, triplet: EvidenceTriplet) -> Optional[int]:
        """取三元组在索引中的序号；不在索引里返回 ``None``。"""
        return self._triplet_index.get(triplet.as_tuple())

    # —— 按制度节点收敛 ——

    def dedupe_by_node(self) -> Dict[str, EvidenceTriplet]:
        """按制度节点收敛：**同一节点的多次记录只留首次**。

        「首次」的口径与判定内核的去重口径一致：按 ``(事件时间, 来源指针,
        文书号)`` 排序取第一条，不按入库顺序取——否则证据抽屉指向的文书
        可能和判定时采信的那份不是同一份。官方文件未规定补记是否违规，
        因此产品只标记不判违规；判定时采信的必须是该节点的首条记录。
        收敛后条目数 = 覆盖到的制度节点数。

        Returns:
            制度节点 → 首条三元组（按制度节点首次出现顺序）。
        """
        groups: Dict[str, List[EvidenceTriplet]] = {}
        for item in self._triplets:
            groups.setdefault(item.node_kind, []).append(item)
        adopted: Dict[str, EvidenceTriplet] = {}
        for node_kind, group in groups.items():
            adopted[node_kind] = min(group, key=self._first_key)
        return adopted

    @staticmethod
    def _first_key(item: EvidenceTriplet):
        """「首次」的排序键：时间优先，同一时间按来源与文书号定序。

        与 :func:`csqc.judge.dedupe.dedupe_events` 的 ``_sort_key`` 同口径。
        """
        return (item.event_time, item.source_ref or "", item.doc_id or "")

    def for_node(self, node_kind: str) -> Optional[EvidenceTriplet]:
        """取某制度节点的首条证据（采信的那一条）。"""
        return self.dedupe_by_node().get(node_kind)

    def docs_for_node(self, node_kind: str) -> List[str]:
        """取某制度节点下的全部文书号（同一节点的多次记录都在）。"""
        return [
            item.doc_id for item in self._triplets if item.node_kind == node_kind
        ]

    def nodes_for_doc(self, doc_id: str) -> List[str]:
        """取某份文书落在哪些制度节点上。"""
        return [
            item.node_kind for item in self._triplets if item.doc_id == doc_id
        ]

    def pointer_for(self, node_kind: str) -> str:
        """某制度节点的原文指针；节点不在索引里时返回空串。"""
        item = self.for_node(node_kind)
        return item.pointer if item is not None else ""


def _first_duplicate(keys: Sequence[TripletLike]) -> TripletLike:
    """找出第一个重复的三元组（报错时点名它，别只说「有重复」）。"""
    seen: set = set()
    for key in keys:
        if key in seen:
            return key
        seen.add(key)
    return keys[0]


# —— 索引构建 ——


def build_evidence_index(
    triplets: Iterable[EvidenceTriplet],
    *,
    applicable_kinds: Optional[Iterable[str]] = None,
    unplaced_docs: Optional[Iterable[str]] = None,
    out_of_scope_docs: Optional[Iterable[str]] = None,
    amended_docs: Optional[Iterable[str]] = None,
    snapshot_ids: Optional[Mapping[str, str]] = None,
) -> EvidenceIndex:
    """建一次住院的证据索引，并给每条边打上掩码。

    **剔除优先于采信**：一份文书若因归位或适用范围被剔除，它就不进证据
    池，也就**不占用**「该制度环节首次记录」这个名额——池内剩下的文书里
    最早的那条才是采信的。这样每个制度环节要么恰好有一条采信边，要么
    一条也没有，不会出现「首个被剔除、次个被判成后续版本」这种别扭结果。

    掩码判据（按顺序判定，先命中先生效）：

    1. 文书归位不确定 / 归不上 → :attr:`MaskReason.UNPLACED`；
    2. 文书所在制度环节在本科室适用范围外 → :attr:`MaskReason.OUT_OF_SCOPE`
       （簇外制度）；
    3. 制度环节不在 ``applicable_kinds`` 内 → :attr:`MaskReason.OUT_OF_SCOPE`；
    4. 这份文书不是该制度环节的首次记录 →
       带补记标记则 :attr:`MaskReason.AMENDED_VERSION`（被补记版本），
       否则 :attr:`MaskReason.SUPERSEDED`；
    5. 其余 → :attr:`MaskReason.ADOPTED`（采信）。

    Args:
        triplets: 证据三元组序列。
        applicable_kinds: 适用的制度节点类型白名单（本次核查的链 / 科室
            适用范围）；缺省不按环节范围剔除。
        unplaced_docs: 归位不确定 / 归不上的文书号。
        out_of_scope_docs: 因科室范围外被剔除的文书号。
        amended_docs: 带补记 / 修订标记的文书号。
        snapshot_ids: 文书号 → 条款快照 ID；填了会盖到三元组上。

    Returns:
        :class:`EvidenceIndex`。
    """
    items = list(triplets)
    if snapshot_ids:
        filled: List[EvidenceTriplet] = []
        for item in items:
            snapshot_id = item.snapshot_id or snapshot_ids.get(item.doc_id, "")
            if snapshot_id == item.snapshot_id:
                filled.append(item)
            else:
                from dataclasses import replace

                filled.append(replace(item, snapshot_id=snapshot_id))
        items = filled

    indexer = EvidenceIndexer.from_triplets(items)

    scope = set(applicable_kinds) if applicable_kinds is not None else None
    unplaced = set(unplaced_docs or ())
    out_of_scope = set(out_of_scope_docs or ())
    amended = set(amended_docs or ())

    # —— 证据池：归位确定、在适用范围内的文书 ——
    pool: List[EvidenceTriplet] = []
    excluded_reason: Dict[str, MaskReason] = {}
    for triplet in indexer.triplets:
        if triplet.doc_id in unplaced:
            excluded_reason[triplet.doc_id] = MaskReason.UNPLACED
            continue
        if triplet.doc_id in out_of_scope:
            excluded_reason[triplet.doc_id] = MaskReason.OUT_OF_SCOPE
            continue
        if scope is not None and triplet.node_kind not in scope:
            excluded_reason[triplet.doc_id] = MaskReason.OUT_OF_SCOPE
            continue
        pool.append(triplet)

    # 池内每个制度环节最早的一条采信。
    pool_groups: Dict[str, List[EvidenceTriplet]] = {}
    for triplet in pool:
        pool_groups.setdefault(triplet.node_kind, []).append(triplet)
    adopted_by_node: Dict[str, EvidenceTriplet] = {
        node_kind: min(group, key=EvidenceIndexer._first_key)
        for node_kind, group in pool_groups.items()
    }

    edges: List[MaskedEdge] = []
    for triplet in indexer.triplets:
        reason = MaskReason.ADOPTED
        detail = ""
        adopted = adopted_by_node.get(triplet.node_kind)
        adopted_doc = adopted.doc_id if adopted is not None else ""
        excluded = excluded_reason.get(triplet.doc_id)

        if excluded is MaskReason.UNPLACED:
            reason = MaskReason.UNPLACED
            detail = (
                f"文书 {triplet.doc_id} 归位不确定，未纳入证据，"
                "需人工指定归到哪个制度环节"
            )
        elif excluded is MaskReason.OUT_OF_SCOPE:
            reason = MaskReason.OUT_OF_SCOPE
            if triplet.doc_id in out_of_scope:
                detail = (
                    f"{triplet.node_kind} 不在本科室适用范围内，已剔除"
                    "（簇外制度）"
                )
            else:
                detail = (
                    f"{triplet.node_kind} 不在本次核查的适用范围内，已剔除"
                    "（簇外制度）"
                )
        elif adopted is not None and triplet.doc_id != adopted_doc:
            if triplet.doc_id in amended or triplet.amend_flag:
                reason = MaskReason.AMENDED_VERSION
                detail = (
                    f"该文书是 {triplet.node_kind} 的补记版本，"
                    f"采信的是首次记录 {adopted_doc}"
                )
            else:
                reason = MaskReason.SUPERSEDED
                detail = (
                    f"{triplet.node_kind} 已采信首次记录 {adopted_doc}，"
                    "本条为同环节后续版本，不参与判定"
                )
        else:
            detail = f"采信：{triplet.node_kind} 的首次记录 {triplet.doc_id}"

        edges.append(
            MaskedEdge(triplet=triplet, reason=reason, detail=detail)
        )

    line_refs: Dict[str, LineRef] = {}
    for triplet in indexer.triplets:
        line_refs.setdefault(triplet.doc_id, triplet.line_ref())

    return EvidenceIndex(
        indexer=indexer,
        edges=tuple(edges),
        line_refs=line_refs,
    )


def index_visit_events(
    events: Sequence[Any],
    table: Any,
    *,
    placements: Optional[Mapping[str, Any]] = None,
    applicable_kinds: Optional[Iterable[str]] = None,
) -> EvidenceIndex:
    """给一次住院的事件建证据索引（业务入口）。

    边从**条款表声明的依赖**来：一份文书落在某个制度环节上，就参与该环节
    全部声明过的依赖（作为起点或作为终点）。归位结果决定三条边是否被剔除：
    归不上 → 未归位；科室范围外 → 簇外制度。

    Args:
        events: 该次住院的制度事件（:class:`csqc.models.VisitDocEvent`）。
        table: 条款表（依赖声明的来源）。
        placements: 文书号 → 归位结果；缺省按事件自带的 ``node_kind`` 归位。
        applicable_kinds: 适用的制度节点类型白名单。

    Returns:
        :class:`EvidenceIndex`。
    """
    relations_of_kind = _relations_by_node_kind(table)

    placements = placements or {}
    unplaced: List[str] = []
    out_of_scope: List[str] = []
    amended: List[str] = []

    triplets: List[EvidenceTriplet] = []
    for event in events:
        placement = placements.get(event.doc_id)
        node_kind = getattr(event, "node_kind", "") or ""
        if placement is not None:
            if placement.is_placed and placement.node_kind:
                node_kind = placement.node_kind
            elif placement.is_rejected:
                unplaced.append(event.doc_id)
            elif placement.is_out_of_scope:
                out_of_scope.append(event.doc_id)

        if getattr(event, "amend_flag", False):
            amended.append(event.doc_id)

        event_time = getattr(event, "event_time", None)
        time_text = (
            event_time.strftime("%Y-%m-%d %H:%M:%S")
            if hasattr(event_time, "strftime")
            else str(event_time or "")
        )
        for relation in relations_of_kind.get(node_kind, ()):  # 关系可能多个
            triplets.append(
                EvidenceTriplet.make(
                    event.doc_id,
                    node_kind,
                    relation,
                    event_time=time_text,
                    source_ref=event.source_ref,
                    amend_flag=bool(getattr(event, "amend_flag", False)),
                )
            )

    return build_evidence_index(
        triplets,
        applicable_kinds=applicable_kinds,
        unplaced_docs=unplaced,
        out_of_scope_docs=out_of_scope,
        amended_docs=amended,
    )


def _relations_by_node_kind(table: Any) -> Dict[str, Tuple[str, ...]]:
    """制度节点类型 → 它参与的全部依赖关系名（保序去重）。

    一个环节可能参与多条依赖：作为起点（自己触发的那条）与作为终点
    （别人依赖它的那条）都算。因此同一份文书可能产生多个三元组。
    """
    found: Dict[str, List[str]] = {}
    for rule in getattr(table, "rules", ()):  # 条款表规则
        for edge in getattr(rule, "edges", ()):  # 规则声明的依赖边
            for kind in (edge.left_node_kind, edge.right_node_kind):
                bucket = found.setdefault(kind, [])
                if edge.relation not in bucket:
                    bucket.append(edge.relation)
    return {kind: tuple(values) for kind, values in found.items()}
