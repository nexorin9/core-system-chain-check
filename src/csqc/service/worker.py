"""判定 worker：把取数到的事件判成断点，落库并推给页面。

worker 是常驻服务的中枢，一条数据要经过它才算「到了页面」：

.. code-block:: text

    取数适配层 → 归位 → 判定上下文 → 判定内核 → 断点落库 → SSE 推送 → 运行摘要

它守住三条纪律：

1. **不替人推进状态**：worker 只登记断点（状态 ``detected``），确认与开单
   仍由质控员在页面上做（见 :mod:`csqc.issues.state`）；
2. **重复数据不重复推送**：同一条断点重复到达时幂等落库，**只有新增的**
   断点才进 SSE，避免页面被同一批断点刷屏；
3. **判不出来的与合规分开**：待人工判定（拒判）条数单列，不混进合规数。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..audit import fetch_visit_history, log_judgement
from ..db import (
    insert_doc_events,
    record_run,
    session,
    upsert_judgement_input,
    upsert_visit,
)
from ..evidence.indexer import index_visit_events
from ..evidence.resolve import FRAMEWORK_OPERATORS as _FRAMEWORK_OPERATORS
from ..evidence.resolve import EvidenceResolver
from ..evidence.snapshot import SnapshotStore, record_judgement
from ..graph.placement import PlacementEngine, place_events
from ..ingest.base import source_status_message
from ..issues.outbox import Outbox
from ..issues.state import BreakpointKey, StateStore
from ..judge.engine import JudgeEngine, build_contexts
from ..judge.verdicts import (
    VERDICT_AMENDED,
    VERDICT_COLLATERAL_MISSING,
    VERDICT_COMPLIANT,
    VERDICT_FREQUENCY,
    VERDICT_INVERSION,
    VERDICT_MISSING,
    VERDICT_MISSING_SIGN,
    VERDICT_OVERDUE,
    VERDICT_REJECTED,
    VERDICT_UNDECIDABLE,
)
from ..models import Breakpoint
from ..obs import (
    EVENT_BREAKPOINT,
    EVENT_JUDGE_BATCH,
    EVENT_JUDGE_VISIT,
    EVENT_RUN_SUMMARY,
    EVENT_SOURCE_STATUS,
    StructuredLogger,
    memory_usage_mb,
)
from ..replay import capture_input
from ..rules.loader import RuleTableIndex
from ..rules.table import RuleTable
from .bus import EVENT_BREAKPOINTS, EVENT_SOURCE, EVENT_SUMMARY, EventBus

#: 数据源状态：正常。
SOURCE_OK = "ok"
#: 数据源状态：陈旧（按最后一次成功快照显示）。
SOURCE_STALE = "stale"
#: 数据源状态：失败（没有任何可用数据）。
SOURCE_FAILED = "failed"
#: 数据源状态：未配置凭据（该源本轮不参与取数）。
SOURCE_UNCONFIGURED = "unconfigured"

#: 数据源的中文名（页面摘要条与日志里给人看）。
#:
#: 源名 ``batch_xlsx`` / ``his_db_view`` / ``mdm_api`` 是**接口契约**，
#: 改它会牵动三条取数适配层；页面给质控科看的是中文名，两边分开：
#: 源名进代码与接口，中文名进界面。
SOURCE_LABELS: Mapping[str, str] = {
    "batch_xlsx": "批次文件投递",
    "his_db_view": "HIS 只读视图",
    "mdm_api": "主数据 MDM",
    "qc_issue": "医务科整改单系统",
}

#: 断点状态的中文标签（页面直接显示）。
STATE_LABELS: Mapping[str, str] = {
    "detected": "待确认",
    "confirmed": "已确认",
    "issued": "已开单",
    "rectifying": "整改中",
    "closed": "已关闭",
    "rejected": "已驳回",
}

#: 框架算子的结论 → 算子名（与增量判定共用同一份，见
#: :mod:`csqc.evidence.resolve`）。
FRAMEWORK_OPERATORS: Mapping[str, str] = _FRAMEWORK_OPERATORS

#: 断点墙的结论排序优先级：**缺环、倒挂排在最前面**。
#:
#: 质控员一屏要看完几十条断点，最要命的得排在最上面：制度环节压根没发生
#: （缺环）比时序写反了（倒挂）更重，超时与缺签次之。结论名从
#: :mod:`csqc.judge.verdicts` 取，不在这里另抄一份。
VERDICT_PRIORITY: Sequence[str] = (
    VERDICT_MISSING,
    VERDICT_INVERSION,
    VERDICT_OVERDUE,
    VERDICT_MISSING_SIGN,
    VERDICT_FREQUENCY,
    VERDICT_COLLATERAL_MISSING,
    VERDICT_REJECTED,
    VERDICT_AMENDED,
    VERDICT_UNDECIDABLE,
    VERDICT_COMPLIANT,
)

#: 断点墙支持的排序方式。
SORT_PRIORITY = "priority"
SORT_TIME = "time"
SORT_VISIT = "visit"
SORT_MODES: Sequence[str] = (SORT_PRIORITY, SORT_TIME, SORT_VISIT)


def _verdict_priority_sql() -> str:
    """结论 → 优先级序号的 SQL 片段（缺环最前、倒挂次之）。

    结论名取自 :data:`VERDICT_PRIORITY`（结论词汇的唯一真源），不写死
    字面量，避免判定内核改了结论名、页面排序跟着失灵。
    """
    cases = " ".join(
        f"WHEN '{verdict}' THEN {index}"
        for index, verdict in enumerate(VERDICT_PRIORITY, start=1)
    )
    return f"CASE b.verdict {cases} ELSE 99 END"


def _normalize_day_end(value: str) -> str:
    """``2026-11-28`` → ``2026-11-28 23:59:59``（当天最后那一刻）。

    只给了日期时，结束时间要含当天，否则当天的断点会被时间范围漏掉。
    """
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) == 10:
        return f"{text} 23:59:59"
    return text


def _now() -> str:
    """当前时间，统一 ``YYYY-MM-DD HH:MM:SS`` 形态。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class SourceHealth:
    """一个数据源的健康状态。

    Attributes:
        source: 源名（``batch_xlsx`` / ``his_db_view`` / ``mdm_api``）。
        status: 状态，取 ``ok`` / ``stale`` / ``failed`` / ``unconfigured``。
        last_success_at: 上次取数成功时间。
        stale_since: 从这一刻起不可用（陈旧状态有值）。
        event_count: 最近一次取到的条数。
        message: 给页面顶部摘要条看的一句话。
    """

    source: str
    status: str = SOURCE_UNCONFIGURED
    last_success_at: str = ""
    stale_since: str = ""
    event_count: int = 0
    message: str = ""

    @property
    def label(self) -> str:
        """数据源的中文名（未登记的源回落到源名本身）。"""
        return SOURCE_LABELS.get(self.source, self.source)

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "source": self.source,
            "label": self.label,
            "status": self.status,
            "last_success_at": self.last_success_at,
            "stale_since": self.stale_since,
            "event_count": self.event_count,
            "message": self.message,
        }


@dataclass
class RunSummary:
    """一轮判定的运行摘要（页面顶部摘要条的数据源）。

    Attributes:
        batch_no: 本批批次号。
        clause_version: 判定所用的条款表版本。
        visits: 本批判定的住院数。
        breakpoints: 本批断点总数。
        new_breakpoints: 本批**新增**断点数（重复数据不重复计）。
        rejects: 待人工判定条数（系统没判出来）。
        amended: 补记标记条数。
        pending_human: 待人工判定队列条数（拒判 + 补记标记；系统没判出来的全部）。
        compliant: 判为合规的条数。
        duration_ms: 本批耗时（毫秒）。
        pending_resends: 待重发整改单数。
        issued: 已开整改单数（回执台账里的条数）。
        memory_mb: 当前进程内存占用（MB）。
        sources: 各数据源健康状态。
        updated_at: 摘要更新时间。
        items: 本轮**新增**断点的明细（只进 SSE 载荷，不进摘要接口）。
    """

    batch_no: str = ""
    clause_version: str = ""
    visits: int = 0
    breakpoints: int = 0
    new_breakpoints: int = 0
    rejects: int = 0
    amended: int = 0
    pending_human: int = 0
    compliant: int = 0
    duration_ms: int = 0
    pending_resends: int = 0
    issued: int = 0
    memory_mb: float = 0.0
    sources: List[SourceHealth] = field(default_factory=list)
    updated_at: str = ""
    items: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "batch_no": self.batch_no,
            "clause_version": self.clause_version,
            "visits": self.visits,
            "breakpoints": self.breakpoints,
            "new_breakpoints": self.new_breakpoints,
            "rejects": self.rejects,
            "amended": self.amended,
            "pending_human": self.pending_human,
            "compliant": self.compliant,
            "duration_ms": self.duration_ms,
            "pending_resends": self.pending_resends,
            "issued": self.issued,
            "memory_mb": self.memory_mb,
            "sources": [item.as_dict() for item in self.sources],
            "updated_at": self.updated_at,
        }


class JudgeWorker:
    """判定 worker。

    Attributes:
        db_path: 本地库路径。
        table: 条款表（规则真源）。
        bus: 事件总线。
        index: 条款表版本索引；给了它就按事件发生时间选版本判。
    """

    def __init__(
        self,
        *,
        db_path: Path,
        table: RuleTable,
        bus: Optional[EventBus] = None,
        clock=time.monotonic,
        index: Optional[RuleTableIndex] = None,
        logger: Optional[StructuredLogger] = None,
    ) -> None:
        """Args:
        db_path: SQLite 库路径。
        table: 条款表。
        bus: 事件总线；缺省自建一个。
        clock: 计时函数（测试可注入假时钟）。
        index: 条款表版本索引；缺省单表模式。
        logger: 结构化日志器；缺省不记日志（测试与库内调用用）。
        """
        self.db_path = Path(db_path)
        self.table = table
        self.index = index
        self.bus = bus or EventBus()
        self.clock = clock
        self.logger = logger
        self.engine = JudgeEngine(table, index=index)
        self.placement = PlacementEngine(table=table)
        self.resolver = EvidenceResolver(table, index=index)
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._inflight = 0
        self._idle = threading.Condition()
        self._health: Dict[str, SourceHealth] = {}
        self._summary = RunSummary(clause_version=table.version, updated_at=_now())

    # —— 数据源健康 ——

    def mark_source(
        self,
        source: str,
        status: str,
        message: str = "",
        *,
        last_success_at: str = "",
        stale_since: str = "",
        event_count: int = 0,
    ) -> SourceHealth:
        """登记一个数据源的健康状态并推送。

        ``last_success_at`` 与 ``stale_since`` 缺省沿用上一次的值——取数失败
        **不抹掉**「上次成功时间」，那正是现场最想知道的一句话。

        状态为「陈旧」时，摘要条上那句话由
        :func:`~csqc.ingest.base.source_status_message` 统一生成
        （「数据源 X 自 HH:MM 起不可用，已按最后快照显示」），与取数层降级
        时的文案逐字一致——两处各写一份，改了一处页面就与日志对不上。

        Args:
            source: 源名。
            status: 状态。
            message: 摘要条上显示的一句话（陈旧状态会被统一文案接管）。
            last_success_at: 上次取数成功时间。
            stale_since: 从这一刻起不可用。
            event_count: 最近一次取到的条数。

        Returns:
            落定的 :class:`SourceHealth`。
        """
        with self._state_lock:
            previous = self._health.get(source)
            effective_last_success = last_success_at or (
                previous.last_success_at if previous else ""
            )
            if status == SOURCE_STALE:
                effective_stale_since = stale_since or (
                    previous.stale_since if previous else ""
                )
            else:
                # 源不是陈旧状态了（恢复正常 / 变成失败）：**陈旧起点要清掉**。
                # 不清的话，源早就好了，页面上还挂着一句「自 21:46 起不可用」——
                # 现场会以为它还没恢复。
                effective_stale_since = stale_since
            effective_event_count = event_count or (
                previous.event_count if previous else 0
            )
            if status == SOURCE_STALE:
                message = source_status_message(
                    source,
                    status,
                    stale_since_text=effective_stale_since,
                    event_count=effective_event_count,
                    reason=message,
                )
            elif status == SOURCE_FAILED:
                message = source_status_message(source, status, reason=message)
            health = SourceHealth(
                source=source,
                status=status,
                last_success_at=effective_last_success,
                stale_since=effective_stale_since,
                event_count=effective_event_count,
                message=message,
            )
            self._health[source] = health
            # 首次登记不算「状态变化」：服务一起来四个源各登记一次，
            # 若每次都记一条快照，开机瞬间就是四条噪声日志。
            status_changed = previous is not None and previous.status != status
        self.bus.publish(EVENT_SOURCE, health.as_dict())
        self._log(
            EVENT_SOURCE_STATUS,
            result=status,
            source=source,
            last_success_at=health.last_success_at,
            stale_since=health.stale_since,
            event_count=health.event_count,
            message=health.message,
        )
        if status_changed:
            # 状态变了（「好 → 陈旧」「陈旧 → 失败」）是现场最该知道的一件事：
            # 记一条运行摘要快照，不必等下一批判定才有日志可查。
            self._log_run_summary("source_status")
        return health

    def sources(self) -> List[SourceHealth]:
        """各数据源健康状态（按登记顺序）。"""
        with self._state_lock:
            return list(self._health.values())

    # —— 判定主路径 ——

    def process_events(
        self,
        events: Sequence,
        *,
        source: str,
        batch_no: str = "",
        visit_depts: Optional[Mapping[str, str]] = None,
    ) -> RunSummary:
        """判定一批事件，落库并推送。

        Args:
            events: 取数适配层产出的内部结构事件序列。
            source: 来源标识（写进运行记录与审计）。
            batch_no: 批次号。
            visit_depts: 住院号 → 科室编码（或科室名）。给了才按科室适用
                范围剔除归位到的制度环节。

        Returns:
            本轮 :class:`RunSummary`。
        """
        started = self.clock()
        events = list(events)

        with self._idle:
            self._inflight += 1
        try:
            with self._write_lock:
                with session(self.db_path) as connection:
                    summary = self._judge_and_store(
                        connection,
                        events,
                        source=source,
                        batch_no=batch_no,
                        visit_depts=visit_depts,
                    )

            summary.duration_ms = int((self.clock() - started) * 1000)
            summary.sources = self.sources()
            summary.memory_mb = memory_usage_mb()
            summary.updated_at = _now()

            with self._state_lock:
                self._summary = summary

            if summary.new_breakpoints:
                self.bus.publish(
                    EVENT_BREAKPOINTS,
                    {
                        "count": summary.new_breakpoints,
                        "items": summary.items,
                        "source": source,
                        "batch_no": batch_no,
                    },
                )
            self.bus.publish(EVENT_SUMMARY, summary.as_dict())
            self._log(
                EVENT_JUDGE_BATCH,
                duration_ms=summary.duration_ms,
                result="ok",
                source=source,
                batch_no=batch_no,
                visits=summary.visits,
                breakpoints=summary.breakpoints,
                new_breakpoints=summary.new_breakpoints,
                rejects=summary.rejects,
                amended=summary.amended,
                compliant=summary.compliant,
                pending_resends=summary.pending_resends,
                memory_mb=summary.memory_mb,
            )
            # 每批判完记一条运行摘要快照：此刻各源健不健康、还欠多少单，
            # 与页面顶部摘要条上的数字同源，不靠翻批次历史才看得到现状。
            self._log_run_summary("batch")
            return summary
        finally:
            with self._idle:
                self._inflight -= 1
                if self._inflight <= 0:
                    self._idle.notify_all()

    def _judge_and_store(
        self,
        connection: sqlite3.Connection,
        events: List,
        *,
        source: str,
        batch_no: str,
        visit_depts: Optional[Mapping[str, str]] = None,
    ) -> RunSummary:
        """判定 + 落库（在同一事务里做完）。"""
        summary = RunSummary(
            batch_no=batch_no,
            clause_version=self.table.version,
            updated_at=_now(),
        )
        if not events:
            summary.sources = self.sources()
            return summary

        visits = sorted({event.visit_no for event in events})
        summary.visits = len(visits)

        # 归位：模板码优先，段落标题兜底，都不唯一时拒判不猜；
        # 科室适用范围外的制度环节在归位阶段就剔出，不进结论。
        placements = place_events(
            events,
            self.table,
            engine=self.placement,
            visit_depts=visit_depts,
        )
        placements_by_visit: Dict[str, Dict[str, Any]] = {}
        for event in events:
            placements_by_visit.setdefault(event.visit_no, {})[event.doc_id] = (
                placements.get(event.doc_id)
            )

        contexts = build_contexts(events, placements=placements_by_visit)
        judgement = self.engine.judge_batch(contexts)
        breakpoints = judgement.breakpoints

        # 证据索引：同一次住院的证据边连掩码一起落库——采信的、簇外制度的、
        # 被补记版本的、未归位的都留着。页面回指时只展开采信文书，其余带着
        # 剔除原因一起返回，质控员问「这条为什么没进结论」时有得答。
        store = SnapshotStore(connection)
        run_at = summary.updated_at
        for ctx, visit_judgement in zip(contexts, judgement.visits):
            index = index_visit_events(
                ctx.events,
                self.table,
                placements=placements_by_visit.get(ctx.visit_no, {}),
            )
            store.store_evidence_index(ctx.visit_no, index)

            # 判定输入快照：把当时那套判定输入（事件 + 归位 + 院内上下文 +
            # 签名）留一份。回放时按它重跑，历史结论才站得住。
            upsert_judgement_input(
                connection,
                ctx.visit_no,
                self.table.version,
                run_at,
                json.dumps(
                    capture_input(ctx),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )

            # 判定留痕：每条结论落条款文本快照（条款号、原文摘录、算子、
            # 参数、依赖边两侧时间字段），并把条款快照 id 写回证据行。
            self._record_verdicts(store, ctx, visit_judgement, index, run_at)

            self._log(
                EVENT_JUDGE_VISIT,
                visit_no=ctx.visit_no,
                result="ok",
                verdicts=len(visit_judgement.verdicts),
                breakpoints=len(visit_judgement.breakpoints),
                rejects=len(visit_judgement.rejects),
                compliant=visit_judgement.compliant,
                notes=len(visit_judgement.notes),
            )

        summary.breakpoints = len(breakpoints)
        summary.rejects = len(judgement.rejects)
        summary.amended = len(judgement.amended)
        summary.pending_human = judgement.pending_human_count
        summary.compliant = judgement.compliant

        # 落库：住院根实体 → 文书事件 → 断点。
        # 科室从批次清单的「抽查科室」带过来：断点墙按科室筛选时，
        # 断点本身不存科室，得靠住院根实体这一层挂上去。
        dept_map = dict(visit_depts or {})
        for visit_no in visits:
            upsert_visit(
                connection,
                visit_no,
                dept_code=str(dept_map.get(visit_no, "") or ""),
                batch_no=batch_no,
            )
        insert_doc_events(connection, [asdict(event) for event in events])

        states = StateStore(connection)
        known = self._known_breakpoint_keys(connection)
        new_items: List[Dict[str, Any]] = []
        for item in breakpoints:
            key = BreakpointKey(
                item.visit_no, item.rule_code, item.node_kind, item.doc_id
            )
            states.register(
                key,
                rule_clause=item.rule_clause,
                verdict=item.verdict,
                basis_clause=item.basis_clause,
                doc_time=item.doc_time.strftime("%Y-%m-%d %H:%M:%S"),
                expected_time_field=item.expected_time_field,
                clause_version=self.table.version,
            )
            if key.as_row() in known:
                continue
            known.add(key.as_row())
            new_items.append(self.breakpoint_dict(item))
            self._log(
                EVENT_BREAKPOINT,
                visit_no=item.visit_no,
                result=item.verdict,
                rule_code=item.rule_code,
                rule_clause=item.rule_clause,
                node_kind=item.node_kind,
                doc_id=item.doc_id,
                doc_time=item.doc_time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            log_judgement(
                connection,
                item.visit_no,
                item.rule_code,
                operator="判定 worker",
                detail=(
                    f"{item.rule_clause}｜{item.node_kind}｜{item.verdict}"
                    f"｜依据文书 {item.doc_id or '（无）'}"
                ),
                clause_version=self.table.version,
            )

        summary.new_breakpoints = len(new_items)
        summary.items = new_items
        summary.pending_resends = self._pending_resends(connection)

        record_run(
            connection,
            batch_no,
            source,
            "ok",
            stats={
                "visits": summary.visits,
                "breakpoints": summary.breakpoints,
                "new_breakpoints": summary.new_breakpoints,
                "rejects": summary.rejects,
                "amended": summary.amended,
                "compliant": summary.compliant,
                "clause_version": self.table.version,
            },
            started_at=summary.updated_at,
            finished_at=_now(),
        )
        return summary

    # —— 查询 ——

    def in_flight(self) -> int:
        """当前正在跑的判定数。

        停机时用它判断「还有没有半截的活没落库」。
        """
        with self._idle:
            return self._inflight

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """等在途判定跑完。

        Args:
            timeout: 最长等多久（秒）。

        Returns:
            已经空闲返回 ``True``；超时仍有在途判定返回 ``False``。
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._idle:
            while self._inflight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._idle.wait(remaining)
            return True

    def _record_verdicts(
        self,
        store: SnapshotStore,
        ctx,
        visit_judgement,
        index,
        decided_at: str,
    ) -> None:
        """把一次住院的判定结论逐条落留痕。

        落三样：条款文本快照（条款号、原文摘录、算子、参数、依赖边两侧时间
        字段）、判定留痕（结论 + 依据 + 结论哈希）、证据行上的条款快照 id。

        结论**全部**落，不只落断点：拒判与补记标记也要留痕——等级评审现场
        被问「这一条系统为什么没判」，答案得在库里。
        """
        for verdict in visit_judgement.verdicts:
            rule, version_table = self.resolver.rule_for(verdict)
            evidence = self.resolver.evidence_for(verdict, index, rule)
            record_judgement(
                store,
                ctx.visit_no,
                verdict,
                self.table,
                rule=rule,
                evidence=evidence,
                operator=self.resolver.operator_of(verdict),
                decided_at=decided_at,
                version_table=version_table,
            )

    def summary(self) -> RunSummary:
        """当前运行摘要（待重发单数、已开单数与内存占用实时取）。"""
        with self._state_lock:
            current = self._summary
        try:
            with session(self.db_path) as connection:
                current.pending_resends = self._pending_resends(connection)
                current.issued = self._issued_count(connection)
        except sqlite3.Error:
            pass
        current.sources = self.sources()
        current.memory_mb = memory_usage_mb()
        return current

    def summary_banner(self) -> Dict[str, Any]:
        """页面顶部运行摘要条的内容（页面直接照这两行显示）。

        摘要条回答的是现场最常问的两句话：

        * **数据在不在** —— 每个源上次成功是什么时候，现在是不是不可用；
        * **还欠多少** —— 断点、待人工判定、待重发单数。

        「数据源 X 自 HH:MM 起不可用，已按最后快照显示」这句由
        :func:`~csqc.ingest.base.source_status_message` 生成，与取数层
        降级文案、与日志里记的那句，逐字一致。

        Returns:
            ``{"ok": [...], "stale": [...], "sources": [...], "metrics": {...}}``。
            ``sources`` 是各源的**结构化**健康状态（含各源上次成功时间），
            页面据此渲染数据源状态行；``ok`` / ``stale`` 两行仍是一句话的
            人话，两者不冲突：**一句话给现场看，结构化数据给机器读**。
        """
        current = self.summary()
        ok_lines: List[str] = []
        stale_lines: List[str] = []
        for health in current.sources:
            if health.status == SOURCE_STALE:
                stale_lines.append(health.message)
            elif health.status == SOURCE_FAILED:
                stale_lines.append(health.message)
            elif health.status == SOURCE_UNCONFIGURED:
                ok_lines.append(health.message)
            else:
                ok_lines.append(health.message)
        log_state = self.log_state()
        return {
            "ok": ok_lines,
            "stale": stale_lines,
            "sources": [item.as_dict() for item in current.sources],
            "metrics": {
                "batch_no": current.batch_no,
                "clause_version": current.clause_version,
                "visits": current.visits,
                "breakpoints": current.breakpoints,
                "new_breakpoints": current.new_breakpoints,
                "rejects": current.rejects,
                "pending_human": current.pending_human,
                "compliant": current.compliant,
                "pending_resends": current.pending_resends,
                "issued": current.issued,
                "duration_ms": current.duration_ms,
                "memory_mb": current.memory_mb,
                "updated_at": current.updated_at,
                "log_path": log_state["path"],
                "log_degraded": log_state["degraded"],
                "log_write_errors": log_state["write_errors"],
            },
        }

    def log_state(self) -> Dict[str, Any]:
        """日志器状态（路径 / 是否降级 / 累计写失败次数）。

        没装配日志器时给空路径与「未降级」——库里调用与测试没有日志文件，
        不该在摘要条上显示成故障。
        """
        if self.logger is None:
            return {"path": "", "degraded": False, "write_errors": 0}
        try:
            return self.logger.status()
        except Exception:  # noqa: BLE001 - 度量取不到不许影响摘要条
            return {"path": "", "degraded": False, "write_errors": 0}

    def run_summary_payload(self) -> Dict[str, Any]:
        """此刻的运行状态（结构化日志与页面摘要条共用同一份数字）。

        字段与 :meth:`summary_banner` 的 ``metrics`` 对齐，另加各源健康
        明细——「还欠多少」看数字，「数据在不在」看每一条源。
        """
        current = self.summary()
        return {
            "batch_no": current.batch_no,
            "clause_version": current.clause_version,
            "visits": current.visits,
            "breakpoints": current.breakpoints,
            "new_breakpoints": current.new_breakpoints,
            "rejects": current.rejects,
            "pending_human": current.pending_human,
            "compliant": current.compliant,
            "pending_resends": current.pending_resends,
            "issued": current.issued,
            "duration_ms": current.duration_ms,
            "memory_mb": current.memory_mb,
            "updated_at": current.updated_at,
            "sources": [
                {
                    "source": health.source,
                    "label": health.label,
                    "status": health.status,
                    "last_success_at": health.last_success_at,
                    "stale_since": health.stale_since,
                    "event_count": health.event_count,
                }
                for health in current.sources
            ],
        }

    def _log_run_summary(self, reason: str) -> None:
        """记一条运行摘要快照。

        什么时候记：每批判定跑完、以及某个数据源的状态发生变化时。
        **不**在页面每次轮询摘要时记——那是每十秒一次，记下来全是噪声。

        Args:
            reason: 触发原因（``batch`` / ``source_status``）。
        """
        if self.logger is None:
            return
        try:
            payload = self.run_summary_payload()
        except Exception:  # noqa: BLE001 - 摘要取不到就不记，不影响业务
            return
        sources = payload.pop("sources", [])
        payload["reason"] = reason
        payload["source_count"] = len(sources)
        payload["sources"] = sources
        self._log(EVENT_RUN_SUMMARY, result="ok", **payload)

    def list_breakpoints(
        self,
        *,
        visit_no: str = "",
        rule_code: str = "",
        node_kind: str = "",
        state: str = "",
        dept: str = "",
        keyword: str = "",
        time_from: str = "",
        time_to: str = "",
        batch_no: str = "",
        sort: str = SORT_PRIORITY,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """查断点清单（只读）。

        断点墙是核查类主界面，筛选、排序、分页三件事都在这里落：
        科室 / 条款 / 状态 / 时间范围四类筛选，缺环与倒挂优先的排序，
        以及给页面用的分页元信息。

        Args:
            visit_no: 按住院号过滤。
            rule_code: 按条款号过滤。
            node_kind: 按制度节点过滤。
            state: 按断点状态过滤（``detected`` 等）。
            dept: 按抽查科室过滤（住院根实体上的科室）。
            keyword: 关键词，住院号或文书号模糊匹配（质控员只记得片段时用）。
            time_from: 事件时间下界（含）；只给日期时按当天 00:00:00 起算。
            time_to: 事件时间上界（含）；只给日期时含当天整日。
            batch_no: 按核查批次过滤（批次挂在住院根实体上）。
            sort: 排序方式（``priority`` 缺环与倒挂优先 / ``time`` 时间序 /
                ``visit`` 按住院号）。
            limit: 每页条数。
            offset: 偏移量。

        Returns:
            ``{"total": 总条数, "limit": …, "offset": …, "page": …,
            "pages": …, "sort": …, "items": [...]}``。
        """
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where: List[str] = []
        params: List[Any] = []
        for column, value in (
            ("b.visit_no", visit_no),
            ("b.rule_code", rule_code),
            ("b.node_kind", node_kind),
            ("v.dept_code", dept),
            ("v.batch_no", batch_no),
        ):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        word = (keyword or "").strip()
        if word:
            where.append("(b.visit_no LIKE ? OR b.doc_id LIKE ?)")
            params.extend([f"%{word}%", f"%{word}%"])
        if state:
            where.append("COALESCE(s.state, 'detected') = ?")
            params.append(state)
        lower = (time_from or "").strip()
        upper = _normalize_day_end(time_to)
        if lower:
            where.append("b.doc_time >= ?")
            params.append(lower)
        if upper:
            where.append("b.doc_time <= ?")
            params.append(upper)
        clause = (" WHERE " + " AND ".join(where)) if where else ""

        join = (
            " LEFT JOIN breakpoint_state s"
            " ON s.visit_no = b.visit_no AND s.rule_code = b.rule_code"
            " AND s.node_kind = b.node_kind AND s.doc_id = b.doc_id"
            " LEFT JOIN visits v ON v.visit_no = b.visit_no"
        )
        if sort == SORT_TIME:
            order = " ORDER BY b.doc_time ASC, b.visit_no ASC, b.id ASC"
        elif sort == SORT_VISIT:
            order = " ORDER BY b.visit_no ASC, b.rule_code ASC, b.doc_id ASC"
        else:
            order = (
                f" ORDER BY {_verdict_priority_sql()} ASC,"
                " b.visit_no ASC, b.doc_time ASC, b.id ASC"
            )
        with session(self.db_path) as connection:
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM breakpoints b{join}{clause}", params
                ).fetchone()[0]
            )
            rows = connection.execute(
                f"SELECT b.*, COALESCE(s.state, 'detected') AS state,"
                f" COALESCE(s.receipt_no, '') AS receipt_no,"
                f" COALESCE(s.updated_by, '') AS updated_by,"
                f" COALESCE(v.dept_code, '') AS dept_code"
                f" FROM breakpoints b{join}{clause}{order}"
                " LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()

        items = []
        for row in rows:
            record = dict(row)
            record["state_label"] = STATE_LABELS.get(
                record.get("state", "detected"), record.get("state", "")
            )
            # 制度节点显示条款表里登记的中文名（术前讨论记录），页面不摆
            # ``preop_discussion`` 这种内部键——质控员看的是文书类型。
            node_kind = str(record.get("node_kind", "") or "")
            node_spec = self.table.node(node_kind) if node_kind else None
            record["node_label"] = node_spec.label if node_spec else node_kind
            items.append(record)
        pages = max(1, (total + limit - 1) // limit)
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "page": offset // limit + 1,
            "pages": pages,
            "sort": sort,
            "items": items,
        }

    def list_breakpoint_facets(self) -> Dict[str, Any]:
        """断点墙的筛选可选项（科室 / 条款 / 状态）。

        给页面的下拉框用。取的是**全量**断点的可选项，不受当前筛选影响——
        否则选了「普外科」之后，科室下拉里就只剩「普外科」，没法改回来。
        """
        with session(self.db_path) as connection:
            dept_rows = connection.execute(
                """
                SELECT DISTINCT COALESCE(v.dept_code, '') AS dept_code
                  FROM breakpoints b
                  LEFT JOIN visits v ON v.visit_no = b.visit_no
                 WHERE COALESCE(v.dept_code, '') != ''
                 ORDER BY dept_code
                """
            ).fetchall()
            rule_rows = connection.execute(
                """
                SELECT rule_code, MAX(rule_clause) AS rule_clause,
                       COUNT(*) AS hits
                  FROM breakpoints
                 GROUP BY rule_code
                 ORDER BY rule_code
                """
            ).fetchall()
            state_rows = connection.execute(
                """
                SELECT COALESCE(s.state, 'detected') AS state, COUNT(*) AS hits
                  FROM breakpoints b
                  LEFT JOIN breakpoint_state s
                    ON s.visit_no = b.visit_no AND s.rule_code = b.rule_code
                   AND s.node_kind = b.node_kind AND s.doc_id = b.doc_id
                 GROUP BY COALESCE(s.state, 'detected')
                """
            ).fetchall()
        return {
            "depts": [str(row["dept_code"]) for row in dept_rows],
            "rules": [
                {
                    "rule_code": str(row["rule_code"]),
                    "rule_clause": str(row["rule_clause"] or ""),
                    "hits": int(row["hits"]),
                }
                for row in rule_rows
            ],
            "states": [
                {
                    "state": str(row["state"]),
                    "state_label": STATE_LABELS.get(str(row["state"]), str(row["state"])),
                    "hits": int(row["hits"]),
                }
                for row in state_rows
            ],
        }

    def list_visits(self, batch_no: str = "") -> List[Dict[str, Any]]:
        """列住院（带断点数与待处理数）。

        Args:
            batch_no: 按核查批次过滤；给了就只列这一批抽查的住院。
        """
        clause = ""
        params: List[Any] = []
        if batch_no:
            clause = " WHERE v.batch_no = ?"
            params.append(batch_no)
        with session(self.db_path) as connection:
            rows = connection.execute(
                """
                SELECT v.visit_no AS visit_no,
                       v.dept_code AS dept_code,
                       v.batch_no AS batch_no,
                       v.in_time AS in_time,
                       v.out_time AS out_time,
                       (SELECT COUNT(*) FROM breakpoints b
                         WHERE b.visit_no = v.visit_no) AS breakpoint_count,
                       (SELECT COUNT(*) FROM breakpoints b
                          JOIN breakpoint_state s
                            ON s.visit_no = b.visit_no
                           AND s.rule_code = b.rule_code
                           AND s.node_kind = b.node_kind
                           AND s.doc_id = b.doc_id
                         WHERE b.visit_no = v.visit_no
                           AND COALESCE(s.state, 'detected')
                               IN ('detected', 'confirmed')) AS pending_count
                  FROM visits v
                """
                + clause
                + " ORDER BY v.visit_no",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_batches(self) -> List[Dict[str, Any]]:
        """列已核查过的批次（页头批次下拉的数据源）。

        一行一个批次：批次号、来源、判完时间、住院数、断点数。批次号来自
        运行记录表（``runs``），住院数与断点数现算——**下拉框里摆的是真
        数据**，不是页面上写死的示例批次。

        同一个批次被重复投递时（幂等重跑）会留下多条运行记录，这里只保留
        最后一条，免得下拉框里出现两个一模一样的批次。
        """
        with session(self.db_path) as connection:
            rows = connection.execute(
                """
                SELECT r.batch_no AS batch_no,
                       r.source AS source,
                       r.status AS status,
                       r.started_at AS started_at,
                       r.finished_at AS finished_at,
                       r.stats AS stats,
                       (SELECT COUNT(*) FROM visits v
                         WHERE v.batch_no = r.batch_no) AS visit_count,
                       (SELECT COUNT(*) FROM breakpoints b
                          JOIN visits v ON v.visit_no = b.visit_no
                         WHERE v.batch_no = r.batch_no) AS breakpoint_count
                  FROM runs r
                 WHERE r.batch_no != ''
                 ORDER BY r.id DESC
                """
            ).fetchall()
        items: List[Dict[str, Any]] = []
        seen: set = set()
        for row in rows:
            record = dict(row)
            batch_no = str(record.get("batch_no", "") or "")
            if batch_no in seen:
                continue
            seen.add(batch_no)
            try:
                stats = json.loads(str(record.get("stats") or "{}"))
            except (TypeError, ValueError):
                stats = {}
            if not isinstance(stats, dict):
                stats = {}
            record["stats"] = stats
            record["visit_count"] = int(record.get("visit_count") or 0)
            record["breakpoint_count"] = int(record.get("breakpoint_count") or 0)
            record["clause_version"] = str(stats.get("clause_version", "") or "")
            items.append(record)
        return items

    def breakpoint_detail(
        self,
        visit_no: str,
        rule_code: str,
        node_kind: str = "",
        doc_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        """查一条断点的**证据抽屉**数据（只读）。

        抽屉是人工确认这一段的主界面：质控员要在这里同时看到「判的是哪
        一条」「依据哪一版条款的哪句话」「采信了哪几份文书」「为什么别的
        文书没算数」，然后才决定确认还是驳回。缺一样都做不了决定。

        四块内容：

        1. **断点本身**：结论、条款定位、判定时间、条款表版本、当前状态与
           回执号；
        2. **条款文本快照**：判定当时那一版条款的原文摘录与文号——按快照
           id 取，旧结论不被新版本污染；
        3. **采信文书**：采信边（文书号 + 原文行号 + 事件时间 + 来源指针）；
        4. **剔除边**：被剔除的边与剔除原因（簇外制度 / 被补记版本 /
           同环节后续版本 / 未归位），不静默消失。

        Args:
            visit_no: 住院号。
            rule_code: 条款号。
            node_kind: 制度节点类型；可留空（只按住院号 + 条款号定位）。
            doc_id: 文书号；可留空。

        Returns:
            抽屉载荷；断点不存在时返回 ``None``（由接口层转 404）。
        """
        with session(self.db_path) as connection:
            row = connection.execute(
                """
                SELECT b.*, COALESCE(s.state, 'detected') AS state,
                       COALESCE(s.reason, '') AS state_reason,
                       COALESCE(s.receipt_no, '') AS receipt_no,
                       COALESCE(s.updated_by, '') AS updated_by,
                       COALESCE(s.updated_at, '') AS updated_at,
                       COALESCE(v.dept_code, '') AS dept_code
                  FROM breakpoints b
                  LEFT JOIN breakpoint_state s
                    ON s.visit_no = b.visit_no AND s.rule_code = b.rule_code
                   AND s.node_kind = b.node_kind AND s.doc_id = b.doc_id
                  LEFT JOIN visits v ON v.visit_no = b.visit_no
                 WHERE b.visit_no = ? AND b.rule_code = ?
                   AND (? = '' OR b.node_kind = ?)
                   AND (? = '' OR b.doc_id = ?)
                 ORDER BY b.id LIMIT 1
                """,
                (
                    visit_no,
                    rule_code,
                    node_kind,
                    node_kind,
                    doc_id,
                    doc_id,
                ),
            ).fetchone()
            if row is None:
                return None
            record = dict(row)

            # 判定留痕：取最近一版（条款表改过版时旧结论仍按旧版回放）。
            judgements = [
                item
                for item in SnapshotStore(connection).judgements(visit_no=visit_no)
                if item.rule_code == rule_code
                and (not node_kind or item.node_kind == node_kind)
                and (not doc_id or item.doc_id == doc_id)
            ]
            judgement = judgements[-1] if judgements else None

            clause = None
            if judgement is not None and judgement.snapshot_id:
                clause = SnapshotStore(connection).clause(judgement.snapshot_id)

            index = SnapshotStore(connection).evidence_index(visit_no)

        def _label(kind: str) -> str:
            """制度节点的中文名（条款表登记的 label）。"""
            node_spec = self.table.node(kind) if kind else None
            return node_spec.label if node_spec else kind

        def _adopted(edge) -> Dict[str, Any]:
            ref = index.line_ref(edge.doc_id)
            return {
                "doc_id": edge.doc_id,
                "node_kind": edge.node_kind,
                "node_label": _label(edge.node_kind),
                "relation": edge.triplet.relation,
                "event_time": edge.triplet.event_time,
                "line_no": edge.triplet.line_no,
                "paragraph_no": edge.triplet.paragraph_no,
                "source_ref": edge.triplet.source_ref,
                "pointer": ref.pointer if ref is not None else edge.doc_id,
                "amend_flag": bool(edge.triplet.amend_flag),
            }

        def _dropped(edge) -> Dict[str, Any]:
            return {
                "doc_id": edge.doc_id,
                "node_kind": edge.node_kind,
                "node_label": _label(edge.node_kind),
                "relation": edge.triplet.relation,
                "event_time": edge.triplet.event_time,
                "line_no": edge.triplet.line_no,
                "mask_reason": edge.reason.value,
                "detail": edge.detail,
            }

        def _by_document(edges) -> List[Dict[str, Any]]:
            """边 → **文书**清单（同一份文书只列一行）。

            证据索引按「文书 + 制度节点 + 关系」存边，同一份文书可能出现在
            好几条边上（它既是甲的前置、又是乙的后置）。抽屉里摆的是
            「采信了哪几份文书」——按文书去重，关系名并到一格里，质控员
            看到的才是文书清单而不是边表。

            Args:
                edges: 边列表。

            Returns:
                按首次出现顺序排好的文书清单。
            """
            merged: Dict[str, Dict[str, Any]] = {}
            for edge in edges:
                item = _adopted(edge) if edge.adopted else _dropped(edge)
                key = item["doc_id"]
                existing = merged.get(key)
                if existing is None:
                    item["relations"] = [item["relation"]]
                    merged[key] = item
                    continue
                if item["relation"] not in existing["relations"]:
                    existing["relations"].append(item["relation"])
            return list(merged.values())

        node_kind_value = str(record.get("node_kind", "") or "")
        state_value = str(record.get("state", "detected") or "detected")
        payload: Dict[str, Any] = {
            "visit_no": str(record.get("visit_no", "")),
            "dept_code": str(record.get("dept_code", "")),
            "rule_code": str(record.get("rule_code", "")),
            "rule_clause": str(record.get("rule_clause", "")),
            "node_kind": node_kind_value,
            "node_label": _label(node_kind_value),
            "doc_id": str(record.get("doc_id", "")),
            "doc_time": str(record.get("doc_time", "")),
            "expected_time_field": str(record.get("expected_time_field", "")),
            "verdict": str(record.get("verdict", "")),
            "basis_clause": str(record.get("basis_clause", "")),
            "clause_version": str(record.get("clause_version", "")),
            "detected_at": str(record.get("detected_at", "")),
            "idempotency_key": str(record.get("idempotency_key", "")),
            "state": state_value,
            "state_label": STATE_LABELS.get(state_value, state_value),
            "state_reason": str(record.get("state_reason", "")),
            "receipt_no": str(record.get("receipt_no", "")),
            "updated_by": str(record.get("updated_by", "")),
            "updated_at": str(record.get("updated_at", "")),
            "decided_at": judgement.decided_at if judgement is not None else "",
            "operator": judgement.operator if judgement is not None else "",
            "decision_hash": judgement.decision_hash if judgement is not None else "",
            "judge_operator": judgement.operator if judgement is not None else "",
            "clause_quote": clause.clause_quote if clause is not None else "",
            "clause_snapshot_id": clause.snapshot_id if clause is not None else "",
            "basis_title": clause.basis_title if clause is not None else "",
            "basis_doc_number": clause.basis_doc_number if clause is not None else "",
            "basis_source_file": clause.basis_source_file if clause is not None else "",
            "adopted": _by_document(index.adopted_edges),
            "dropped": _by_document(index.dropped_edges),
            "adopted_edges": len(index.adopted_edges),
            "dropped_edges": len(index.dropped_edges),
            "counts": index.mask_counts(),
        }
        return payload

    def list_evidence(self, visit_no: str) -> Dict[str, Any]:
        """查某次住院的证据索引（只读）。

        页面回指时**只展开采信文书**；被剔除的边（簇外制度 / 被补记版本 /
        同环节后续版本 / 未归位）也一并返回，带着剔除原因，让质控员看得懂
        「为什么这条没进结论」。

        Args:
            visit_no: 住院号。

        Returns:
            ``{"visit_no": …, "counts": {…}, "adopted": [...],
            "dropped": [...]}``。
        """
        with session(self.db_path) as connection:
            index = SnapshotStore(connection).evidence_index(visit_no)

        def _item(edge) -> Dict[str, Any]:
            ref = index.line_ref(edge.doc_id)
            return {
                "doc_id": edge.doc_id,
                "node_kind": edge.node_kind,
                "relation": edge.triplet.relation,
                "event_time": edge.triplet.event_time,
                "source_ref": edge.triplet.source_ref,
                "line_no": edge.triplet.line_no,
                "paragraph_no": edge.triplet.paragraph_no,
                "snapshot_id": edge.triplet.snapshot_id,
                "mask_reason": edge.reason.value,
                "detail": edge.detail,
                "pointer": ref.pointer if ref is not None else edge.doc_id,
            }

        return {
            "visit_no": visit_no,
            "counts": index.mask_counts(),
            "adopted": [_item(edge) for edge in index.adopted_edges],
            "dropped": [_item(edge) for edge in index.dropped_edges],
        }

    def list_chain(self, visit_no: str) -> Dict[str, Any]:
        """某次住院的制度执行链图（只读）。

        「制度链自绘 SVG」那一屏的数据源：顶点与依赖边来自建图模块（条款表
        声明的依赖 × 本次住院的实际文书），倒挂与缺环来自判定内核**已经落库**
        的结论。页面不重新判定、不重算时间口径。

        Args:
            visit_no: 住院号。

        Returns:
            见 :func:`csqc.service.chain.build_chain_payload`。
        """
        from .chain import build_chain_payload

        with session(self.db_path) as connection:
            return build_chain_payload(
                connection,
                self.table,
                visit_no,
                engine=self.placement,
            )

    def list_audit(
        self,
        visit_no: str = "",
        *,
        rule_code: str = "",
        event_type: str = "",
        limit: int = 200,
    ) -> Dict[str, Any]:
        """查判定与确认历史（只读）。

        页面上的「这条住院这次到底怎么判的、谁确认的、依据哪一版条款」读
        这个：审计事件时间线 + 判定留痕（带条款表版本）+ 断点状态 + 整改单
        回执，一次给齐。

        Args:
            visit_no: 住院号；留空只给最近的事件时间线。
            rule_code: 按条款号过滤（只作用于事件时间线）。
            event_type: 按事件类型过滤（只作用于事件时间线）。
            limit: 最多取多少条。

        Returns:
            见 :func:`csqc.audit.fetch_visit_history`。
        """
        with session(self.db_path) as connection:
            payload = fetch_visit_history(
                connection,
                visit_no,
                rule_code=rule_code,
                event_type=event_type,
                limit=limit,
            )
        for item in payload.get("breakpoints", []):
            state = str(item.get("state", "detected"))
            item["state_label"] = STATE_LABELS.get(state, state)
        return payload

    def has_events(self) -> bool:
        """库里是否已有文书事件（用于「陈旧但尚无数据」时补种子）。"""
        with session(self.db_path) as connection:
            count = int(
                connection.execute("SELECT COUNT(*) FROM doc_events").fetchone()[0]
            )
        return count > 0

    # —— 内部 ——

    def _log(self, name: str, **fields: Any) -> None:
        """记一条结构化日志。

        没装配日志器时什么也不做（库内调用与测试不需要日志文件）；
        装配了但写不进去也不抛异常——日志是给人看的，不该把判定带崩。
        """
        if self.logger is None:
            return
        try:
            self.logger.event(name, **fields)
        except Exception:  # noqa: BLE001 - 日志失败不许影响业务
            pass

    @staticmethod
    def breakpoint_dict(item: Breakpoint) -> Dict[str, Any]:
        """断点 → 可 JSON 序列化的字典。"""
        return {
            "visit_no": item.visit_no,
            "rule_code": item.rule_code,
            "rule_clause": item.rule_clause,
            "node_kind": item.node_kind,
            "doc_id": item.doc_id,
            "doc_time": item.doc_time.strftime("%Y-%m-%d %H:%M:%S"),
            "expected_time_field": item.expected_time_field,
            "verdict": item.verdict,
            "basis_clause": item.basis_clause,
        }

    @staticmethod
    def _known_breakpoint_keys(
        connection: sqlite3.Connection,
    ) -> set:
        """已登记的断点定位键集合（判定新增与重复用）。"""
        rows = connection.execute(
            "SELECT visit_no, rule_code, node_kind, doc_id FROM breakpoints"
        ).fetchall()
        return {
            (row["visit_no"], row["rule_code"], row["node_kind"], row["doc_id"])
            for row in rows
        }

    @staticmethod
    def _pending_resends(connection: sqlite3.Connection) -> int:
        """待重发整改单数。"""
        try:
            return int(Outbox(connection).count_pending())
        except sqlite3.Error:
            return 0

    @staticmethod
    def _issued_count(connection: sqlite3.Connection) -> int:
        """已开整改单数（回执台账里的条数）。

        取回执台账而不是断点状态表：回执是「对端真的收了单」的凭据，
        幂等重投也只留一条——这个数字对得上医务科那边的单量。
        """
        try:
            return int(
                connection.execute("SELECT COUNT(*) FROM issue_receipts").fetchone()[0]
            )
        except sqlite3.Error:
            return 0


__all__ = [
    "RunSummary",
    "SourceHealth",
    "JudgeWorker",
    "SOURCE_FAILED",
    "SOURCE_OK",
    "SOURCE_STALE",
    "SOURCE_UNCONFIGURED",
    "STATE_LABELS",
]
