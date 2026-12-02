"""同节点多次记录的去重、补记标记与跨来源去重。

一次住院里同一个制度环节可能有多条记录：首次记录、补记、修订版。判定时
**只认首次记录**，理由有三条：

1. 首次记录是当时发生的事实；修订版是事后补的，用它判「当时有没有做」
   会把补记当成没做；
2. 条款表里多条规则可能声明同一条依赖（如急会诊 10 分钟与普通会诊 24 小时
   声明的是同一条依赖，只是阈值不同），去重后不重复判；
3. **补记只标记不判违规** —— 官方文件未规定补记的违规性（判不了清单 R18），
   所以补记既不判违规，也不悄悄当成合规，而是单列成「补记标记」。

**「首次」怎么定**

同一制度节点的全部记录按**事件时间**排定先后，再依次编号（**记录序号**），
序号 1 即首次记录；事件时间相同时按来源指针与文书号兜底，保证同一批数据
重复跑出来结果一致，不随字典顺序抖动。取数层若能拿到现场导出的版本号 /
记录序号，可显式传 :func:`dedupe_events` 的 ``record_seqs``，此时按现场
序号定先后（现场序号优先于事件时间——文书系统里的版本号才是权威顺序）。

**修订链可回看**

被修订的版本**不参与判定**，但整条记录链保留在 :class:`RevisionChain` 里，
页面上能展开「这一环有 3 个版本」，质控员要看哪一版都能点回原文行。

**跨来源去重**

同一份文书从批次 xlsx 投递与 HIS 只读视图两条路径进来时，只算一条记录，
按 ``doc_id`` 去重；来源标记全部保留（:func:`merge_sources`），页面上能看出
「这份文书两条渠道都送到了」。

**补记不判违规**

产品**不判「补记违规」**——官方文件没有给补记的违规性判据。补记只进
「补记标记」清单，送待人工判定队列；:func:`check_amend_discipline` 把这条
纪律做成可检查的护栏：任何以补记文书为证据的违规结论都会被记成纪律问题。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..models import Verdict, VisitDocEvent
from .verdicts import AMEND_BASIS as _AMEND_BASIS
from .verdicts import is_violation

#: 来源优先级（数字小者优先）：HIS 只读视图是权威源，批次投递次之。
#:
#: 同一个文书从两条渠道进来时，采信优先级高的那条的字段，另一条只补空字段；
#: 来源标记两条都保留。
SOURCE_PRIORITY: Tuple[str, ...] = (
    "his_db_view",
    "batch_xlsx",
    "batch_csv",
    "mdm_api",
)

#: 补记标记范围：首次即补记——这一环全靠事后补录，当场有没有做判不了。
SCOPE_AMENDED_FIRST = "首次即补记"
#: 补记标记范围：事后修订——当场做了、事后又修订了一版。
SCOPE_REVISED_LATER = "事后修订"

#: 补记只标记不判违规的依据（判不了清单 R18）。
#:
#: 真源在 :mod:`csqc.judge.verdicts`（判定结论词汇），这里转出来给去重层用，
#: 两处说的是同一句话——补记标记的文案与判定结论里的补记文案必须一致。
AMEND_BASIS = _AMEND_BASIS

#: 来源指针前缀 → 来源标识。
#:
#: 来源指针的写法是 ``<来源>:<对象>#行<行号>``；只读视图的指针前缀写的是
#: ``db_view``，适配层的来源标识是 ``his_db_view``，这里对齐一次。
SOURCE_REF_PREFIXES: Mapping[str, str] = {
    "his_db_view": "his_db_view",
    "db_view": "his_db_view",
    "batch_xlsx": "batch_xlsx",
    "batch_csv": "batch_csv",
    "mdm_api": "mdm_api",
}


def source_rank(source: str) -> int:
    """来源优先级序号；未登记的来源排在已登记来源之后。"""
    try:
        return SOURCE_PRIORITY.index(source)
    except ValueError:
        return len(SOURCE_PRIORITY)


def source_of_ref(source_ref: str) -> str:
    """从来源指针里取来源标识。

    Args:
        source_ref: 来源指针，如 ``batch_xlsx:批次.xlsx#行12``。

    Returns:
        来源标识；取不到返回空串。
    """
    if not source_ref:
        return ""
    prefix = source_ref.split(":", 1)[0].split("#", 1)[0]
    return SOURCE_REF_PREFIXES.get(prefix, prefix)


@dataclass(frozen=True)
class RevisionChain:
    """一个制度节点的记录链。

    Attributes:
        node_kind: 制度节点类型。
        adopted: 采信的首次记录（记录序号 1）。
        adopted_seq: 首次记录序号，恒为 1。
        revisions: 被修订版本（不参与判定，可回看），按记录序号升序。
        revision_seqs: 各修订版本的记录序号，与 ``revisions`` 一一对应。
        source_marks: 本节点全部记录的来源标记（文书号 → 来源指针）。
    """

    node_kind: str
    adopted: VisitDocEvent
    adopted_seq: int = 1
    revisions: Tuple[VisitDocEvent, ...] = ()
    revision_seqs: Tuple[int, ...] = ()
    source_marks: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    @property
    def is_amended(self) -> bool:
        """采信的首次记录是否本身带补记标记。"""
        return bool(self.adopted.amend_flag)

    @property
    def amended_revisions(self) -> Tuple[VisitDocEvent, ...]:
        """带补记标记的修订版本（当场做了、事后又补了一版）。"""
        return tuple(item for item in self.revisions if item.amend_flag)

    @property
    def version_count(self) -> int:
        """这一环共有几个版本（含首次）。"""
        return 1 + len(self.revisions)


@dataclass(frozen=True)
class AmendMarker:
    """一条补记标记。

    补记**只标记不判违规**：这一条进「补记标记」清单与待人工判定队列，
    不进断点清单，也不参与任何违规结论。

    Attributes:
        node_kind: 制度节点类型。
        doc_id: 文书号。
        doc_time: 文书时间。
        scope: 标记范围，见 :data:`SCOPE_AMENDED_FIRST` /
            :data:`SCOPE_REVISED_LATER`。
        reason: 说明文字，直接显示在页面上。
        source_ref: 采信那条记录的来源指针。
        source_marks: 该文书全部渠道的来源标记。
        record_seq: 该记录在记录链里的序号。
    """

    node_kind: str
    doc_id: str
    doc_time: datetime
    scope: str
    reason: str
    source_ref: str = ""
    source_marks: Tuple[str, ...] = ()
    record_seq: int = 1

    @property
    def needs_human(self) -> bool:
        """是否需要人工判定。

        「首次即补记」需要人工看（这一环是不是当时做的，系统判不了）；
        「事后修订」只是留档提醒，当场那次记录已经采信了。
        """
        return self.scope == SCOPE_AMENDED_FIRST


@dataclass
class CrossSourceMerge:
    """跨来源去重的结果。

    Attributes:
        events: 去重后的事件（采信的那条）。
        source_marks: 文书号 → 该文书全部渠道的来源标记。
        merged_docs: 被合并掉的事件条数（同一文书在多条渠道各来一次）。
        conflicts: 口径冲突说明（同一文书两条渠道给的时间 / 归位不一致）。
        unkeyed: 因缺文书号无法跨来源去重的事件条数。
    """

    events: List[VisitDocEvent] = field(default_factory=list)
    source_marks: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    merged_docs: int = 0
    conflicts: List[str] = field(default_factory=list)
    unkeyed: int = 0

    @property
    def conflict_count(self) -> int:
        """口径冲突条数。"""
        return len(self.conflicts)

    def summary(self) -> str:
        """给运行摘要条用的一行话。"""
        return (
            f"跨来源去重合并 {self.merged_docs} 条 / "
            f"口径冲突 {self.conflict_count} 条 / 无法去重 {self.unkeyed} 条"
        )


@dataclass
class AmendDisciplineReport:
    """补记纪律自检结果。

    Attributes:
        violations: 纪律问题说明（正常情况下为空）。
        amended_doc_ids: 被标记为补记的文书号。
    """

    violations: Tuple[str, ...] = ()
    amended_doc_ids: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """是否守住「补记不判违规」。"""
        return not self.violations


@dataclass(frozen=True)
class DedupIndex:
    """去重后的事件索引。

    Attributes:
        first_by_kind: 制度节点类型 → 首次记录。
        all_by_kind: 制度节点类型 → 全部记录（按记录序号升序）。
        revised_by_kind: 制度节点类型 → 首次之后的修订版本（不参与判定，可回看）。
        amended_kinds: 出现过补记的制度节点类型。
        amended_first_kinds: **首次记录本身就是补记**的制度节点类型。
            「首次就是补记」与「事后补了一版」是两回事：前者说明这一环
            全靠事后补录，后者说明当场做了、事后又修订。补记标记清单只收前者。
        revision_chains: 制度节点类型 → 记录链（含全部版本与来源标记）。
        source_marks: 文书号 → 该文书全部渠道的来源标记。
    """

    first_by_kind: Mapping[str, VisitDocEvent] = field(default_factory=dict)
    all_by_kind: Mapping[str, Tuple[VisitDocEvent, ...]] = field(default_factory=dict)
    revised_by_kind: Mapping[str, Tuple[VisitDocEvent, ...]] = field(default_factory=dict)
    amended_kinds: Tuple[str, ...] = ()
    amended_first_kinds: Tuple[str, ...] = ()
    revision_chains: Mapping[str, RevisionChain] = field(default_factory=dict)
    source_marks: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    def first(self, node_kind: str) -> VisitDocEvent:
        """取某制度节点的首次记录；没有则返回 ``None``。"""
        return self.first_by_kind.get(node_kind)

    def has(self, node_kind: str) -> bool:
        """某制度节点是否有记录。"""
        return node_kind in self.first_by_kind

    def is_amended(self, node_kind: str) -> bool:
        """某制度节点的首次记录是否带补记标记。"""
        event = self.first_by_kind.get(node_kind)
        return bool(event and event.amend_flag)

    def chain(self, node_kind: str) -> Optional[RevisionChain]:
        """取某制度节点的记录链。"""
        return self.revision_chains.get(node_kind)

    def revisions_of(self, node_kind: str) -> Tuple[VisitDocEvent, ...]:
        """取某制度节点的修订版本（不参与判定，可回看）。"""
        return self.revised_by_kind.get(node_kind, ())

    def record_seq_of(self, doc_id: str) -> int:
        """取某文书在它所属记录链里的记录序号；取不到返回 0。"""
        for chain in self.revision_chains.values():
            if chain.adopted.doc_id == doc_id:
                return chain.adopted_seq
            for event, seq in zip(chain.revisions, chain.revision_seqs):
                if event.doc_id == doc_id:
                    return seq
        return 0

    def amended_doc_ids(self) -> Tuple[str, ...]:
        """全部带补记标记的文书号（含修订版本里的补记）。"""
        found: List[str] = []
        for chain in self.revision_chains.values():
            if chain.adopted.amend_flag:
                found.append(chain.adopted.doc_id)
            for event in chain.revisions:
                if event.amend_flag:
                    found.append(event.doc_id)
        return tuple(found)


def _sort_key(event: VisitDocEvent):
    """去重排序键：时间优先，同一时间按来源与文书号定序。"""
    return (event.event_time, event.source_ref or "", event.doc_id or "")


def dedupe_events(
    events: Iterable[VisitDocEvent],
    *,
    record_seqs: Optional[Mapping[Tuple[str, str], int]] = None,
    source_marks: Optional[Mapping[str, Tuple[str, ...]]] = None,
) -> DedupIndex:
    """按制度节点去重，取首次记录。

    Args:
        events: 一次住院的全部事件。
        record_seqs: 现场记录序号，键为 ``(住院号, 文书号)``；给了就按现场
            序号定先后（版本号优先于事件时间），没给就按事件时间排序后
            依次编号。
        source_marks: 文书号 → 来源标记；跨来源去重时由
            :func:`merge_sources` 填进来。

    Returns:
        :class:`DedupIndex`。
    """
    ordered_input: List[VisitDocEvent] = list(events)
    grouped: Dict[str, list] = {}
    for event in ordered_input:
        grouped.setdefault(event.node_kind, []).append(event)

    first_by_kind: Dict[str, VisitDocEvent] = {}
    all_by_kind: Dict[str, Tuple[VisitDocEvent, ...]] = {}
    revised_by_kind: Dict[str, Tuple[VisitDocEvent, ...]] = {}
    amended_kinds: Tuple[str, ...] = ()
    amended_first_kinds: Tuple[str, ...] = ()
    revision_chains: Dict[str, RevisionChain] = {}

    for node_kind, group in grouped.items():
        ordered = tuple(sorted(group, key=_sort_key))
        if record_seqs:
            # 现场给了记录序号（版本号）就按它定先后；没给的排在后面，
            # 相对顺序仍按事件时间。
            ordered = tuple(
                sorted(
                    ordered,
                    key=lambda event: (
                        record_seqs.get((event.visit_no, event.doc_id)) is None,
                        record_seqs.get((event.visit_no, event.doc_id)) or 0,
                        _sort_key(event),
                    ),
                )
            )
        all_by_kind[node_kind] = ordered
        first_by_kind[node_kind] = ordered[0]
        if len(ordered) > 1:
            revised_by_kind[node_kind] = ordered[1:]
        if any(event.amend_flag for event in ordered):
            amended_kinds = amended_kinds + (node_kind,)
        if ordered[0].amend_flag:
            amended_first_kinds = amended_first_kinds + (node_kind,)

        marks = _marks_of(ordered, source_marks)
        revision_chains[node_kind] = RevisionChain(
            node_kind=node_kind,
            adopted=ordered[0],
            adopted_seq=1,
            revisions=ordered[1:],
            revision_seqs=tuple(range(2, len(ordered) + 1)),
            source_marks=marks,
        )

    merged_marks: Dict[str, Tuple[str, ...]] = {}
    for chain in revision_chains.values():
        merged_marks.update(chain.source_marks)
    if source_marks:
        for doc_id, marks in source_marks.items():
            merged_marks.setdefault(doc_id, tuple(marks))

    return DedupIndex(
        first_by_kind=first_by_kind,
        all_by_kind=all_by_kind,
        revised_by_kind=revised_by_kind,
        amended_kinds=tuple(sorted(amended_kinds)),
        amended_first_kinds=tuple(sorted(amended_first_kinds)),
        revision_chains=revision_chains,
        source_marks=merged_marks,
    )


def _marks_of(
    events: Sequence[VisitDocEvent],
    source_marks: Optional[Mapping[str, Tuple[str, ...]]],
) -> Dict[str, Tuple[str, ...]]:
    """一组记录涉及的文书号 → 来源标记。"""
    marks: Dict[str, Tuple[str, ...]] = {}
    for event in events:
        given = (source_marks or {}).get(event.doc_id)
        if given:
            marks[event.doc_id] = tuple(given)
        elif event.source_ref:
            marks[event.doc_id] = (event.source_ref,)
    return marks


def merge_sources(
    sources: Mapping[str, Sequence[VisitDocEvent]],
) -> CrossSourceMerge:
    """跨来源去重：同一份文书从多条渠道进来只算一条。

    去重键是 ``(住院号, 文书号)``。合并规则：

    * **来源标记全保留** —— 每个渠道的来源指针都留着，页面能看出这份文书
      几条渠道都送到了；
    * **采信优先级高的渠道**（:data:`SOURCE_PRIORITY`）的字段，另一条只补
      空字段；
    * **补记标记取「任一渠道说是补记就是补记」** —— 补记只标记不判违规，
      多标一条只是多一条人工复核项，漏标才会把补记悄悄当成合规；
    * **时间不一致记为口径冲突** —— 冲突不静默吞掉，写进 ``conflicts``，
      采信优先级高的渠道的时间；
    * **归位到不同制度环节不合并** —— 同一文书在两条渠道里归到不同环节，
      属归位冲突，两条都留着并计数上报，绝不挑一条。

    Args:
        sources: 来源标识 → 该来源的事件列表。

    Returns:
        :class:`CrossSourceMerge`。
    """
    merge = CrossSourceMerge()
    primary: Dict[Tuple[str, str], VisitDocEvent] = {}
    kinds: Dict[Tuple[str, str], str] = {}
    marks: Dict[str, List[str]] = {}
    order: List[Tuple[str, str]] = []

    ordered_sources = sorted(sources.items(), key=lambda item: source_rank(item[0]))
    for source, events in ordered_sources:
        for event in events:
            if not event.doc_id:
                # 没有文书号就没法跨来源去重：留着，但计数上报，不静默丢。
                merge.unkeyed += 1
                merge.events.append(event)
                continue

            key = (event.visit_no, event.doc_id)
            if key not in primary:
                primary[key] = event
                kinds[key] = event.node_kind
                order.append(key)
                marks.setdefault(event.doc_id, []).append(event.source_ref)
                merge.events.append(event)
                continue

            existing = primary[key]
            if kinds[key] != event.node_kind:
                merge.conflicts.append(
                    f"{event.visit_no} / {event.doc_id}：两条来源归到不同制度环节"
                    f"（{kinds[key]} / {event.node_kind}），两条都保留，请人工确认"
                )
                merge.events.append(event)
                marks.setdefault(event.doc_id, []).append(event.source_ref)
                continue

            merge.merged_docs += 1
            if event.source_ref:
                marks.setdefault(event.doc_id, []).append(event.source_ref)
            if existing.event_time != event.event_time:
                merge.conflicts.append(
                    f"{event.visit_no} / {event.doc_id}：两条来源的事件时间不一致"
                    f"（{existing.event_time:%Y-%m-%d %H:%M} / "
                    f"{event.event_time:%Y-%m-%d %H:%M}），"
                    "采信来源优先级高的渠道，已记为口径冲突待人工确认"
                )
            merged = _merge_event(existing, event)
            primary[key] = merged
            # 采信的那条换了，事件列表里同步替换，保持引用一致。
            for index, item in enumerate(merge.events):
                if item is existing:
                    merge.events[index] = merged
                    break

    merge.source_marks = {
        doc_id: tuple(dict.fromkeys(items)) for doc_id, items in marks.items()
    }
    return merge


def _merge_event(primary: VisitDocEvent, other: VisitDocEvent) -> VisitDocEvent:
    """合并同一文书的两条来源记录（采信优先的那条，另一条只补空字段）。"""
    from dataclasses import replace

    return replace(
        primary,
        staff_code=primary.staff_code or other.staff_code,
        template_code=primary.template_code or other.template_code,
        # 补记只标记不判违规：任一渠道标了补记就标补记。
        amend_flag=bool(primary.amend_flag or other.amend_flag),
    )


def build_amend_markers(index: DedupIndex) -> Tuple[AmendMarker, ...]:
    """按记录链产出补记标记清单。

    两种范围分开列：

    * **首次即补记**（:data:`SCOPE_AMENDED_FIRST`）—— 这一环全靠事后补录，
      当场有没有做系统判不了，**需要人工判定**；
    * **事后修订**（:data:`SCOPE_REVISED_LATER`）—— 当场做了、事后又修订了
      一版，当场那次记录照常采信，只留档提醒。

    Args:
        index: 去重索引。

    Returns:
        补记标记列表，按制度节点类型与记录序号排序。
    """
    markers: List[AmendMarker] = []
    for node_kind in sorted(index.revision_chains):
        chain = index.revision_chains[node_kind]
        if chain.adopted.amend_flag:
            markers.append(
                AmendMarker(
                    node_kind=node_kind,
                    doc_id=chain.adopted.doc_id,
                    doc_time=chain.adopted.event_time,
                    scope=SCOPE_AMENDED_FIRST,
                    reason=(
                        f"{node_kind} 的首次记录就是补记，{AMEND_BASIS}"
                    ),
                    source_ref=chain.adopted.source_ref,
                    source_marks=chain.source_marks.get(chain.adopted.doc_id, ()),
                    record_seq=chain.adopted_seq,
                )
            )
        for event, seq in zip(chain.revisions, chain.revision_seqs):
            if not event.amend_flag:
                continue
            markers.append(
                AmendMarker(
                    node_kind=node_kind,
                    doc_id=event.doc_id,
                    doc_time=event.event_time,
                    scope=SCOPE_REVISED_LATER,
                    reason=(
                        f"{node_kind} 的第 {seq} 版记录为补记修订，"
                        f"当场那次（{chain.adopted.doc_id}）已采信，"
                        f"{AMEND_BASIS}"
                    ),
                    source_ref=event.source_ref,
                    source_marks=chain.source_marks.get(event.doc_id, ()),
                    record_seq=seq,
                )
            )
    return tuple(markers)


def check_amend_discipline(
    verdicts: Sequence[Verdict],
    index: DedupIndex,
) -> AmendDisciplineReport:
    """自检「补记不判违规」这条纪律。

    判不了清单 R18：官方文件未规定补记的违规性。产品只允许把补记**标记**
    出来送人工判定，**不允许**拿补记文书当证据判违规。

    Args:
        verdicts: 本次判定产出的全部结论。
        index: 去重索引（给出哪些文书带补记标记）。

    Returns:
        :class:`AmendDisciplineReport`。``violations`` 非空即说明有违规
        结论拿补记文书当证据——那是产品缺陷，必须改，不是改数据。
    """
    amended = set(index.amended_doc_ids())
    violations: List[str] = []
    for verdict in verdicts:
        if not is_violation(verdict.verdict):
            continue
        if verdict.doc_id and verdict.doc_id in amended:
            violations.append(
                f"{verdict.rule_code}：结论「{verdict.verdict}」以补记文书 "
                f"{verdict.doc_id} 为证据，违反「补记只标记不判违规」纪律"
            )
    return AmendDisciplineReport(
        violations=tuple(violations),
        amended_doc_ids=tuple(sorted(amended)),
    )
