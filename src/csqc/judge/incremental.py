"""增量判定：只重判受影响的住院与链路。

常驻服务不能每来一条事件就全量重判。一次住院要过 15 条条款、十一个算子，
批次里几十上百次住院全量重算一遍，页面要等，机器也白烧；更糟的是**全量
重算会把「当时怎么判的」抹掉**——等级评审现场回放一条旧结论时，如果它
已经被后来的重算改写，质控科就答不出「当时依据的是哪一版、哪一条」。

本模块把判定改成增量的，三层收窄：

1. **受影响住院** —— 按事件变更里的住院号定位，一次变更只碰它涉及的住院；
2. **受影响子图** —— 变更的制度节点在**条款依赖图**上的连通闭包：同一条
   制度链（手术链 / 会诊链 / 查房链 / 危急值链 …）上的环节彼此牵连，跨链
   不牵连。查房记录改了，手术链不动；
3. **幂等** —— 同一事件重复投递，住院指纹逐字相同 → 这次变更**什么都没
   变**，不重判、不新增断点、不动既有快照。

「未受影响的断点快照保持原哈希」是这一层的硬纪律：重判只**改写**结论确实
变了的留痕行，结论没变的行一根指头都不碰。

三处口径必须与全量路径一致，否则「没变」就是空话：

* 结论哈希覆盖采信证据 → 算证据的算法只有一份（:mod:`csqc.evidence.resolve`）；
* 断点幂等键 = 住院号 + 条款号 + 证据哈希 → 与出站整改单同一套算法
  （:mod:`csqc.issues.client`），同一条断点开出去的整改单幂等键逐字相同；
* 条款版本按事件时间选 → 增量与全量用同一个版本索引。
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..audit import log_judgement
from ..db import insert_doc_events, session, upsert_breakpoint
from ..evidence.indexer import index_visit_events
from ..evidence.resolve import EvidenceResolver
from ..evidence.snapshot import (
    SnapshotStore,
    make_clause_snapshot,
    make_judgement_snapshot,
)
from ..graph.placement import PlacementEngine, place_events
from ..issues.client import IssueEvidence, make_idempotency_key
from ..issues.state import BreakpointKey, StateStore
from ..models import Breakpoint, EvidenceRef, Verdict, VisitDocEvent
from ..rules.loader import RuleTableIndex
from ..rules.schema import RuleTable
from .engine import JudgeEngine, build_contexts, rule_node_kinds
from .verdicts import is_violation


def _now() -> str:
    """当前时间，统一 ``YYYY-MM-DD HH:MM:SS`` 形态。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def visit_fingerprint(events: Sequence[VisitDocEvent]) -> str:
    """住院事件指纹：事件集合变了，指纹就变。

    指纹覆盖事件的全部字段（文书号、制度节点、事件时间、书写人、模板码、
    补记标记），按文书号排序后取 sha256。同一批事件**无论投递顺序如何**，
    指纹逐字相同——这是「重复投递不重判」的判据。

    Args:
        events: 一次住院的全部事件。

    Returns:
        十六进制指纹。
    """
    rows = sorted(
        (
            event.visit_no,
            event.doc_id,
            event.node_kind,
            str(event.event_time or ""),
            event.staff_code,
            event.template_code,
            "1" if event.amend_flag else "0",
        )
        for event in events
    )
    payload = "|".join("\x1f".join(row) for row in rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def dependency_adjacency(table: RuleTable) -> Dict[str, Set[str]]:
    """条款依赖图的无向邻接表。

    边来自条款表声明的依赖边（「术前讨论必须在手术医嘱之前」这类）。**无向**
    是因为依赖是双向牵连的：术前讨论改了，手术医嘱那一环的结论也要跟着
    重看。

    Args:
        table: 条款表。

    Returns:
        制度节点类型 → 相邻制度节点类型集合。
    """
    adjacency: Dict[str, Set[str]] = {}
    for rule in table.rules:
        for edge in rule.edges:
            adjacency.setdefault(edge.left_node_kind, set()).add(
                edge.right_node_kind
            )
            adjacency.setdefault(edge.right_node_kind, set()).add(
                edge.left_node_kind
            )
    return adjacency


def affected_node_kinds(
    table: RuleTable,
    changed_kinds: Iterable[str],
    adjacency: Optional[Mapping[str, Set[str]]] = None,
) -> Tuple[str, ...]:
    """变更制度节点在条款依赖图上的**连通闭包**（受影响子图）。

    同一条制度链上的环节彼此牵连：术前讨论改了，手术医嘱、知情同意、手术
    记录、术者术后查房这四处都要跟着重看。跨链不牵连——查房记录改了，
    手术链一动不动。

    Args:
        table: 条款表。
        changed_kinds: 变更涉及的制度节点类型。
        adjacency: 预先算好的邻接表；缺省现算。

    Returns:
        受影响的制度节点类型（升序）。
    """
    graph = adjacency if adjacency is not None else dependency_adjacency(table)
    seeds = {str(item).strip() for item in changed_kinds if str(item).strip()}
    if not seeds:
        return ()

    seen: Set[str] = set()
    frontier = list(seeds)
    while frontier:
        current = frontier.pop()
        if current in seen:
            continue
        seen.add(current)
        for neighbour in graph.get(current, ()):  # 无向：两侧都算
            if neighbour not in seen:
                frontier.append(neighbour)
    return tuple(sorted(seen))


def affected_rule_codes(
    table: RuleTable,
    node_kinds: Iterable[str],
) -> Tuple[str, ...]:
    """受影响条款：牵涉到受影响制度节点的条款。

    Args:
        table: 条款表。
        node_kinds: 受影响的制度节点类型。

    Returns:
        条款号（按条款表顺序）。
    """
    kinds = {str(item) for item in node_kinds}
    codes: List[str] = []
    for rule in table.rules:
        if kinds & set(rule_node_kinds(rule)):
            codes.append(rule.rule_code)
    return tuple(codes)


@dataclass(frozen=True)
class ChangeSet:
    """一批事件变更。

    「变更」分三种：新增（这条文书第一次到）、更新（同一份文书补记了内容、
    时间改了）、删除（文书被撤回）。

    Attributes:
        added: 新增的事件。
        updated: 更新的事件（按文书号替换）。
        removed: 删除的文书，元素为 ``(住院号, 文书号, 制度节点类型)``。
    """

    added: Tuple[VisitDocEvent, ...] = ()
    updated: Tuple[VisitDocEvent, ...] = ()
    removed: Tuple[Tuple[str, str, str], ...] = ()

    @property
    def is_empty(self) -> bool:
        """没有任何变更。"""
        return not (self.added or self.updated or self.removed)

    def grouped(self) -> Dict[str, "VisitChanges"]:
        """按住院号分组。"""
        groups: Dict[str, VisitChanges] = {}
        for event in self.added:
            groups.setdefault(event.visit_no, VisitChanges()).added.append(event)
        for event in self.updated:
            groups.setdefault(event.visit_no, VisitChanges()).updated.append(event)
        for visit_no, doc_id, node_kind in self.removed:
            groups.setdefault(visit_no, VisitChanges()).removed.append(
                (doc_id, node_kind)
            )
        return groups


@dataclass
class VisitChanges:
    """一次住院的事件变更。

    Attributes:
        added: 新增的事件。
        updated: 更新的事件。
        removed: 删除的文书，元素为 ``(文书号, 制度节点类型)``。
    """

    added: List[VisitDocEvent] = field(default_factory=list)
    updated: List[VisitDocEvent] = field(default_factory=list)
    removed: List[Tuple[str, str]] = field(default_factory=list)

    def node_kinds(self) -> Tuple[str, ...]:
        """变更涉及的制度节点类型（升序、去重）。"""
        kinds: Set[str] = set()
        for event in list(self.added) + list(self.updated):
            if event.node_kind:
                kinds.add(event.node_kind)
        for _doc_id, node_kind in self.removed:
            if node_kind:
                kinds.add(node_kind)
        return tuple(sorted(kinds))


@dataclass(frozen=True)
class AffectedScope:
    """一次住院的受影响范围。

    Attributes:
        visit_no: 住院号。
        changed_node_kinds: 变更涉及的制度节点类型。
        affected_node_kinds: 受影响子图（连通闭包）。
        affected_rule_codes: 受影响条款号。
        fingerprint: 本次变更后的住院指纹。
        previous_fingerprint: 上次判定时的住院指纹；没判过为空串。
            两次逐字相同 → 这次投递与上次是同一批数据。
        changed: 这次投递是否真的改了数据（没改 → 重复投递，不重判）。
    """

    visit_no: str
    changed_node_kinds: Tuple[str, ...] = ()
    affected_node_kinds: Tuple[str, ...] = ()
    affected_rule_codes: Tuple[str, ...] = ()
    fingerprint: str = ""
    previous_fingerprint: str = ""
    changed: bool = False


@dataclass
class IncrementalResult:
    """一次增量判定的结果。

    Attributes:
        scopes: 各次住院的受影响范围。
        judgements: 重判过的住院 → 判定结论。
        judged_visits: 真正重判了的住院号。
        skipped_visits: 指纹没变（重复投递）而跳过的住院号。
        new_breakpoints: 新增断点。
        changed_breakpoints: 内容变了、被改写的断点。
        unchanged_breakpoints: 内容没变、原样保留的断点。
        snapshots_inserted / updated / unchanged: 判定留痕的三种落法计数。
        out_of_scope_changes: **越界变更**——按依赖图算不该受影响的条款，
            结论却变了。出现即说明受影响范围算窄了，必须报出来而不是藏起来。
        duration_ms: 本次增量判定耗时（毫秒）。
    """

    scopes: List[AffectedScope] = field(default_factory=list)
    judgements: Dict[str, object] = field(default_factory=dict)
    judged_visits: List[str] = field(default_factory=list)
    skipped_visits: List[str] = field(default_factory=list)
    new_breakpoints: List[Breakpoint] = field(default_factory=list)
    changed_breakpoints: List[Breakpoint] = field(default_factory=list)
    unchanged_breakpoints: List[Breakpoint] = field(default_factory=list)
    snapshots_inserted: int = 0
    snapshots_updated: int = 0
    snapshots_unchanged: int = 0
    out_of_scope_changes: List[str] = field(default_factory=list)
    withdrawn_verdicts: List[str] = field(default_factory=list)
    withdrawn_breakpoints: List[str] = field(default_factory=list)
    duration_ms: int = 0

    @property
    def breakpoint_count(self) -> int:
        """本轮碰过的断点总数。"""
        return (
            len(self.new_breakpoints)
            + len(self.changed_breakpoints)
            + len(self.unchanged_breakpoints)
        )


class EventStore:
    """住院事件仓储。

    增量判定要拿到「一次住院的**全部**事件」才能重判——只判新来的那一条，
    算不出「术前讨论晚于手术医嘱」这种需要两侧时间的关系。

    Attributes:
        （无）
    """

    def events_of(self, visit_no: str) -> Tuple[VisitDocEvent, ...]:
        """取一次住院的全部事件。"""
        raise NotImplementedError

    def get(self, visit_no: str, doc_id: str) -> Optional[VisitDocEvent]:
        """取一条文书；没有则返回 ``None``。"""
        raise NotImplementedError

    def put(self, event: VisitDocEvent) -> None:
        """写入或替换一条事件（同文书号即同一条文书）。"""
        raise NotImplementedError

    def drop(self, visit_no: str, doc_id: str) -> None:
        """删除一条文书。"""
        raise NotImplementedError

    def visit_nos(self) -> Tuple[str, ...]:
        """列出已知的住院号。"""
        raise NotImplementedError


class InMemoryEventStore(EventStore):
    """内存事件仓储（测试与单批跑批用）。

    Attributes:
        events: 住院号 → 文书号 → 事件。
    """

    def __init__(self, events: Iterable[VisitDocEvent] = ()) -> None:
        """Args:
        events: 初始事件。
        """
        self.events: Dict[str, Dict[str, VisitDocEvent]] = {}
        for event in events:
            self.put(event)

    def events_of(self, visit_no: str) -> Tuple[VisitDocEvent, ...]:
        """取一次住院的全部事件（按文书号排序）。"""
        bucket = self.events.get(visit_no, {})
        return tuple(bucket[doc_id] for doc_id in sorted(bucket))

    def get(self, visit_no: str, doc_id: str) -> Optional[VisitDocEvent]:
        """取一条文书；没有则返回 ``None``。"""
        return self.events.get(visit_no, {}).get(doc_id)

    def put(self, event: VisitDocEvent) -> None:
        """写入或替换一条事件。"""
        self.events.setdefault(event.visit_no, {})[event.doc_id] = event

    def drop(self, visit_no: str, doc_id: str) -> None:
        """删除一条文书。"""
        bucket = self.events.get(visit_no)
        if bucket is not None:
            bucket.pop(doc_id, None)

    def visit_nos(self) -> Tuple[str, ...]:
        """列出已知的住院号。"""
        return tuple(sorted(self.events))


class SqliteEventStore(EventStore):
    """以本地库 ``doc_events`` 表为底的事件仓储。

    常驻服务重启后不必把事件重新灌一遍内存：库里已有，直接读。

    Attributes:
        db_path: 本地库路径。
    """

    def __init__(self, db_path: Path) -> None:
        """Args:
        db_path: 本地库路径。
        """
        self.db_path = Path(db_path)

    def events_of(self, visit_no: str) -> Tuple[VisitDocEvent, ...]:
        """取一次住院的全部事件。"""
        with session(self.db_path) as connection:
            rows = connection.execute(
                "SELECT visit_no, doc_id, node_kind, event_time, staff_code,"
                " template_code, amend_flag, source_ref FROM doc_events"
                " WHERE visit_no = ? ORDER BY node_kind, event_time",
                (visit_no,),
            ).fetchall()
        return tuple(_event_from_row(row) for row in rows)

    def get(self, visit_no: str, doc_id: str) -> Optional[VisitDocEvent]:
        """取一条文书；没有则返回 ``None``。"""
        with session(self.db_path) as connection:
            row = connection.execute(
                "SELECT visit_no, doc_id, node_kind, event_time, staff_code,"
                " template_code, amend_flag, source_ref FROM doc_events"
                " WHERE visit_no = ? AND doc_id = ?",
                (visit_no, doc_id),
            ).fetchone()
        if row is None:
            return None
        return _event_from_row(row)

    def put(self, event: VisitDocEvent) -> None:
        """写入或替换一条事件（同文书号即同一条文书）。"""
        with session(self.db_path) as connection:
            connection.execute(
                "DELETE FROM doc_events WHERE visit_no = ? AND doc_id = ?",
                (event.visit_no, event.doc_id),
            )
            insert_doc_events(
                connection,
                [
                    {
                        "visit_no": event.visit_no,
                        "doc_id": event.doc_id,
                        "node_kind": event.node_kind,
                        "event_time": event.event_time,
                        "staff_code": event.staff_code,
                        "template_code": event.template_code,
                        "amend_flag": event.amend_flag,
                        "source_ref": event.source_ref,
                    }
                ],
            )

    def drop(self, visit_no: str, doc_id: str) -> None:
        """删除一条文书。"""
        with session(self.db_path) as connection:
            connection.execute(
                "DELETE FROM doc_events WHERE visit_no = ? AND doc_id = ?",
                (visit_no, doc_id),
            )

    def visit_nos(self) -> Tuple[str, ...]:
        """列出已知的住院号。"""
        with session(self.db_path) as connection:
            rows = connection.execute(
                "SELECT DISTINCT visit_no FROM doc_events ORDER BY visit_no"
            ).fetchall()
        return tuple(str(row["visit_no"]) for row in rows)


def issue_evidence(
    verdict: Verdict,
    table: RuleTable,
) -> Tuple[IssueEvidence, ...]:
    """一条结论的证据 → 整改单请求体的证据条目。

    证据集合决定幂等键，因此这里的口径必须与出站整改单一致：证据少了
    一条或换了一份，幂等键就变，对端会当成另一个问题另开一单。

    Args:
        verdict: 判定结论。
        table: 条款表（取制度节点的院内标签作文书类型名）。

    Returns:
        证据条目列表（与 :class:`csqc.issues.client.IssueEvidence` 同结构）。
    """
    refs = list(getattr(verdict, "evidence", ()) or ())
    if not refs and verdict.doc_id:
        refs = [EvidenceRef(doc_id=verdict.doc_id, doc_time=verdict.doc_time)]
    doc_type = verdict.node_kind or ""
    node = table.node(doc_type)
    if node is not None:
        doc_type = node.label
    return tuple(
        IssueEvidence(
            doc_id=ref.doc_id,
            doc_time=(
                ref.doc_time.strftime("%Y-%m-%d %H:%M:%S") if ref.doc_time else ""
            ),
            doc_type=doc_type,
        )
        for ref in refs
    )


def _event_from_row(row: Mapping[str, object]) -> VisitDocEvent:
    """库里的事件行 → :class:`VisitDocEvent`。"""
    raw_time = str(row["event_time"] or "")
    when: datetime
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            when = datetime.strptime(raw_time, fmt)
            break
        except ValueError:
            continue
    else:
        when = datetime.min
    return VisitDocEvent(
        visit_no=str(row["visit_no"]),
        doc_id=str(row["doc_id"]),
        node_kind=str(row["node_kind"]),
        event_time=when,
        staff_code=str(row["staff_code"] or ""),
        template_code=str(row["template_code"] or ""),
        amend_flag=bool(row["amend_flag"]),
        source_ref=str(row["source_ref"] or ""),
    )


class IncrementalJudge:
    """增量判定器。

    Attributes:
        table: 条款表（规则真源）。
        engine: 判定内核；缺省自建。
        events: 事件仓储；缺省用内存仓储。
        connection: 本地库连接；给了它才落库（留痕、断点、审计）。
        index: 条款表版本索引；给了它就按事件发生时间选版本判。
        resolver: 结论与证据的解析器（与判定 worker 共用同一份算法）。
    """

    def __init__(
        self,
        table: RuleTable,
        *,
        engine: Optional[JudgeEngine] = None,
        events: Optional[EventStore] = None,
        connection: Optional[sqlite3.Connection] = None,
        index: Optional[RuleTableIndex] = None,
        raw_contexts: Optional[Mapping[str, Mapping[str, Any]]] = None,
        dept_codes: Optional[Mapping[str, str]] = None,
        clock=time.monotonic,
    ) -> None:
        """Args:
        table: 条款表。
        engine: 判定内核；缺省自建。
        events: 事件仓储；缺省用内存仓储。
        connection: 本地库连接；缺省不落库（只算不存）。
        index: 条款表版本索引；缺省单表模式。
        raw_contexts: 住院号 → 原始院内上下文字段（住院起止日期、科室、
            医师级别等）。查房频次这类按住院日切窗的条款靠它才能判。
        dept_codes: 住院号 → 科室码（条款适用范围按它屏蔽）。
        clock: 计时函数（测试可注入假时钟）。
        """
        self.table = table
        self.index = index
        self.engine = engine or JudgeEngine(table, index=index)
        self.events = events or InMemoryEventStore()
        self.connection = connection
        self.raw_contexts = dict(raw_contexts or {})
        self.dept_codes = dict(dept_codes or {})
        self.clock = clock
        self.placement = PlacementEngine(table=table)
        self.resolver = EvidenceResolver(table, index=index)
        self._adjacency = dependency_adjacency(table)
        self._scope_cache: Dict[frozenset, Tuple[str, ...]] = {}
        self._rule_cache: Dict[frozenset, Tuple[str, ...]] = {}
        self._judged_fingerprints: Dict[str, str] = {}

    # —— 主入口 ——

    def apply(
        self,
        changes: ChangeSet,
        *,
        connection: Optional[sqlite3.Connection] = None,
    ) -> IncrementalResult:
        """应用一批事件变更，只重判受影响的住院。

        Args:
            changes: 事件变更。
            connection: 本地库连接；给了就以它为准落库。

        Returns:
            本轮 :class:`IncrementalResult`。
        """
        started = self.clock()
        result = IncrementalResult()
        if changes.is_empty:
            result.duration_ms = int((self.clock() - started) * 1000)
            return result

        conn = connection if connection is not None else self.connection
        groups = changes.grouped()

        # —— 第一步：这次投递到底改没改数据 ——
        # 按**变更本身**判断，不扫全量事件：新增的文书是新来的还是已经在
        # 库里、更新后的内容与库里的是不是逐字相同、要删的文书在不在库里。
        # 都与库里一致 → 这次投递是重复的，什么都没变，不重判。
        dirty: Dict[str, VisitChanges] = {}
        for visit_no in sorted(groups):
            group = groups[visit_no]
            if self._actually_changed(visit_no, group):
                dirty[visit_no] = group
            else:
                result.skipped_visits.append(visit_no)
                result.scopes.append(
                    AffectedScope(
                        visit_no=visit_no,
                        changed_node_kinds=group.node_kinds(),
                        fingerprint=self._judged_fingerprints.get(visit_no, ""),
                        previous_fingerprint=self._judged_fingerprints.get(
                            visit_no, ""
                        ),
                        changed=False,
                    )
                )

        if dirty:
            self._apply_to_store(dirty)
            self._judge_visits(dirty, conn, result)

        result.duration_ms = int((self.clock() - started) * 1000)
        return result

    # —— 受影响范围 ——

    def _actually_changed(self, visit_no: str, group: VisitChanges) -> bool:
        """这次投递是否真的改了这次住院的数据。"""
        for event in list(group.added) + list(group.updated):
            if self.events.get(visit_no, event.doc_id) != event:
                return True
        for doc_id, _node_kind in group.removed:
            if self.events.get(visit_no, doc_id) is not None:
                return True
        return False

    def _apply_to_store(self, groups: Mapping[str, VisitChanges]) -> None:
        """把变更落到事件仓储。"""
        for visit_no, group in groups.items():
            for event in group.added:
                self.events.put(event)
            for event in group.updated:
                self.events.put(event)
            for doc_id, _node_kind in group.removed:
                self.events.drop(visit_no, doc_id)

    def _affected_kinds(self, changed_kinds: Sequence[str]) -> Tuple[str, ...]:
        """受影响制度节点（结果缓存：同一组变更节点算一次就够）。"""
        key = frozenset(changed_kinds)
        if key not in self._scope_cache:
            self._scope_cache[key] = affected_node_kinds(
                self.table, key, adjacency=self._adjacency
            )
        return self._scope_cache[key]

    def _affected_rules(self, affected: Sequence[str]) -> Tuple[str, ...]:
        """受影响条款（结果缓存：同一组受影响节点算一次就够）。"""
        key = frozenset(affected)
        if key not in self._rule_cache:
            self._rule_cache[key] = affected_rule_codes(self.table, key)
        return self._rule_cache[key]

    # —— 重判 ——

    def _judge_visits(
        self,
        groups: Mapping[str, VisitChanges],
        connection: Optional[sqlite3.Connection],
        result: IncrementalResult,
    ) -> None:
        """重判受影响的住院，并把结论与断点对到库里。

        归位与上下文**一次建齐**（与全量路径同一套代码路径），再逐个住院
        判——这样增量重算的成本与「同样这些住院做一次全量重算」同量级，
        不会因为多调了几十次函数而反倒更慢。
        """
        events: List[VisitDocEvent] = []
        for visit_no in sorted(groups):
            events.extend(self.events.events_of(visit_no))
        if not events:
            return

        placements = place_events(events, self.table, engine=self.placement)
        placements_by_visit: Dict[str, Dict[str, Any]] = {}
        for event in events:
            placements_by_visit.setdefault(event.visit_no, {})[event.doc_id] = (
                placements.get(event.doc_id)
            )
        contexts = build_contexts(
            events,
            placements=placements_by_visit,
            dept_codes=self.dept_codes,
            raw_contexts=self.raw_contexts,
        )
        context_by_visit = {context.visit_no: context for context in contexts}

        store = SnapshotStore(connection) if connection is not None else None
        for visit_no in sorted(groups):
            group = groups[visit_no]
            context = context_by_visit.get(visit_no)
            if context is None:
                continue

            changed_kinds = group.node_kinds()
            affected = self._affected_kinds(changed_kinds)
            scope = AffectedScope(
                visit_no=visit_no,
                changed_node_kinds=changed_kinds,
                affected_node_kinds=affected,
                affected_rule_codes=self._affected_rules(affected),
                fingerprint=visit_fingerprint(self.events.events_of(visit_no)),
                previous_fingerprint=self._judged_fingerprints.get(visit_no, ""),
                changed=True,
            )
            result.scopes.append(scope)

            judgement = self.engine.judge_visit(context)
            result.judgements[visit_no] = judgement
            result.judged_visits.append(visit_no)
            self._judged_fingerprints[visit_no] = scope.fingerprint

            index = None
            if store is not None:
                index = index_visit_events(
                    context.events,
                    self.table,
                    placements=placements_by_visit.get(visit_no, {}),
                )
                store.store_evidence_index(visit_no, index)

            self._reconcile_verdicts(scope, judgement, index, store, result)
            self._reconcile_breakpoints(scope, judgement, connection, result)

    # —— 结论对账 ——

    def _reconcile_verdicts(
        self,
        scope: AffectedScope,
        judgement,
        index,
        store: Optional[SnapshotStore],
        result: IncrementalResult,
    ) -> None:
        """把重判结果与既有留痕对账。

        * **受影响**的结论：落库（新增 / 改写 / 不动）；
        * **不受影响**的结论：留痕里已有的一律**不改写**——它们的哈希必须与
          库里逐字相同。真不一样了，说明受影响范围算窄了，记进「越界变更」
          报出来并改写，不藏；
        * 这次住院**第一次判**时，所有结论都是新的：不受影响的那些也要落上
          （否则库里缺行，回放时答不出「当时怎么判的」）。

        没有留痕存储时（只算不存）本方法什么都不做——快照哈希只有在有行可
        比时才算得出来。
        """
        if store is None:
            return

        affected = set(scope.affected_rule_codes)
        existing: Dict[Tuple[str, str, str, str], str] = {}
        for record in store.judgements(visit_no=scope.visit_no):
            existing[
                (
                    record.rule_code,
                    record.node_kind,
                    record.doc_id,
                    record.table_version,
                )
            ] = record.decision_hash

        decided_at = _now()
        produced: Set[Tuple[str, str, str, str]] = set()
        for verdict in judgement.verdicts:
            rule, version_table = self.resolver.rule_for(verdict)
            evidence = self.resolver.evidence_for(verdict, index, rule)
            clause_snapshot = make_clause_snapshot(
                rule,
                version_table,
                rule_code=verdict.rule_code,
                rule_clause=verdict.rule_clause,
                clause_quote=verdict.basis_clause,
                operator=self.resolver.operator_of(verdict),
                created_at=decided_at,
            )
            record = make_judgement_snapshot(
                scope.visit_no,
                verdict,
                clause_snapshot,
                evidence,
                operator=self.resolver.operator_of(verdict),
                decided_at=decided_at,
            )
            key = (
                verdict.rule_code,
                verdict.node_kind,
                verdict.doc_id,
                verdict.table_version,
            )
            in_scope = self._in_scope(verdict, affected)

            if not in_scope:
                previous = existing.get(key)
                if previous is not None and previous == record.decision_hash:
                    # 没变 → 一个字节都不碰。
                    result.snapshots_unchanged += 1
                    continue
                if previous is not None:
                    result.out_of_scope_changes.append(
                        f"{scope.visit_no} {verdict.rule_code or '（框架结论）'}"
                        f" {verdict.node_kind or '—'}：按依赖图不受影响，"
                        "结论却变了"
                    )

            store.store_clause(clause_snapshot)
            outcome = store.upsert_judgement(record)
            store.store_evidence(scope.visit_no, evidence)
            store.attach_snapshot(
                scope.visit_no, clause_snapshot.snapshot_id, evidence
            )
            produced.add(key)
            if outcome == "inserted":
                result.snapshots_inserted += 1
            elif outcome == "updated":
                result.snapshots_updated += 1
            else:
                result.snapshots_unchanged += 1

        self._report_withdrawn(scope, affected, existing, produced, store, result)

    def _report_withdrawn(
        self,
        scope: AffectedScope,
        affected: Set[str],
        existing: Mapping[Tuple[str, str, str, str], str],
        produced: Set[Tuple[str, str, str, str]],
        store: Optional[SnapshotStore],
        result: IncrementalResult,
    ) -> None:
        """重判后**不再成立**的结论，报出来并留痕。

        文书被撤回、时间被更正之后，原来的那条结论可能已经不成立了。留痕
        行保留（它记的是「当时确实这么判过」），但页面上不能继续当成一条
        现行断点——这里把这类结论列出来，并记一条审计事件，让「这条为什么
        不算数了」有据可查。
        """
        if not existing:
            return
        for key in sorted(existing):
            rule_code, node_kind, doc_id, _version = key
            if rule_code not in affected:
                continue
            if key in produced:
                continue
            label = (
                f"{scope.visit_no} {rule_code} {node_kind or '—'} {doc_id or '—'}"
            )
            result.withdrawn_verdicts.append(label)
            if store is not None:
                log_judgement(
                    store.connection,
                    scope.visit_no,
                    rule_code,
                    operator="增量判定",
                    detail=f"重判后该结论不再成立（依据文书 {doc_id or '（无）'}）",
                    clause_version=self.table.version,
                )

    @staticmethod
    def _in_scope(verdict: Verdict, affected_rules: Set[str]) -> bool:
        """这条结论是否落在受影响范围内。

        * 条款号为空 → 框架算子的结论（归位不确定、补记标记）：跟着住院走，
          住院判了就重记；
        * 条款号在受影响条款集合里 → 受影响；
        * 否则 → 不受影响：结论**不改写**，只做校验。
        """
        if not verdict.rule_code:
            return True
        return verdict.rule_code in affected_rules

    # —— 断点对账 ——

    def _reconcile_breakpoints(
        self,
        scope: AffectedScope,
        judgement,
        connection: Optional[sqlite3.Connection],
        result: IncrementalResult,
    ) -> None:
        """把重判出的断点与既有断点对账。

        幂等键 = 住院号 + 条款号 + 证据哈希，与出站整改单同一套算法：同一
        条断点重复推送不会开出第二张单，同一条断点的幂等键也逐字相同。
        """
        for verdict in judgement.verdicts:
            if not is_violation(verdict.verdict):
                continue
            try:
                item = Breakpoint.from_verdict(scope.visit_no, verdict)
            except ValueError:
                continue

            evidence = issue_evidence(verdict, self.table)
            idempotency_key = make_idempotency_key(
                scope.visit_no, verdict.rule_code, evidence
            )
            row = {
                "visit_no": scope.visit_no,
                "rule_code": verdict.rule_code,
                "rule_clause": verdict.rule_clause,
                "node_kind": verdict.node_kind,
                "doc_id": verdict.doc_id,
                "doc_time": item.doc_time.strftime("%Y-%m-%d %H:%M:%S"),
                "expected_time_field": verdict.expected_time_field,
                "verdict": verdict.verdict,
                "basis_clause": verdict.basis_clause,
                "clause_version": verdict.table_version or self.table.version,
                "idempotency_key": idempotency_key,
            }

            if connection is None:
                result.new_breakpoints.append(item)
                continue

            outcome = upsert_breakpoint(connection, row)
            if outcome == "inserted":
                result.new_breakpoints.append(item)
                # 状态行：已登记的断点状态不被重算覆盖（状态只由人推进）。
                StateStore(connection).register(
                    BreakpointKey(
                        scope.visit_no,
                        verdict.rule_code,
                        verdict.node_kind,
                        verdict.doc_id,
                    ),
                    rule_clause=verdict.rule_clause,
                    verdict=verdict.verdict,
                    basis_clause=verdict.basis_clause,
                    doc_time=row["doc_time"],
                    expected_time_field=verdict.expected_time_field,
                    clause_version=row["clause_version"],
                )
                log_judgement(
                    connection,
                    scope.visit_no,
                    verdict.rule_code,
                    operator="增量判定",
                    detail=(
                        f"{verdict.rule_clause}｜{verdict.node_kind}｜"
                        f"{verdict.verdict}｜依据文书 {verdict.doc_id or '（无）'}"
                    ),
                    clause_version=row["clause_version"],
                )
            elif outcome == "updated":
                result.changed_breakpoints.append(item)
            else:
                result.unchanged_breakpoints.append(item)

__all__ = [
    "AffectedScope",
    "ChangeSet",
    "EventStore",
    "InMemoryEventStore",
    "IncrementalJudge",
    "IncrementalResult",
    "SqliteEventStore",
    "VisitChanges",
    "affected_node_kinds",
    "affected_rule_codes",
    "dependency_adjacency",
    "issue_evidence",
    "visit_fingerprint",
]
