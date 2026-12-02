"""增量判定的验收。

这组测试守四件事：

1. **只重判受影响的住院与链路** —— 新增一条事件只碰它涉及的那次住院；
   受影响范围按**制度链**收窄（查房记录变了，手术链不动）；
2. **幂等** —— 同一事件重复投递，指纹逐字相同 → 不重判、不新增断点、
   既有留痕一个字节都不动；
3. **未受影响的断点快照保持原哈希** —— 重判只改写结论确实变了的留痕行，
   结论没变的行连 ``decided_at`` 都保持原样；
4. **不比全量重算慢** —— 批量新增 60 次住院时，逐次增量重算的耗时不高过
   对同一批住院做一次全量重算；「每来一条就全量重判一遍」的朴素做法更是
   高出一个数量级。

还有一条跨路径的纪律：**全量路径与增量路径算出的结论哈希必须逐字相同**。
两条路径若各算各的证据，增量就会把「其实没变的结论」算成变了，
「未受影响」的承诺就成了空话。
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from csqc.db import init_db
from csqc.evidence.resolve import EvidenceResolver
from csqc.evidence.snapshot import SnapshotStore, record_judgement
from csqc.graph.placement import PlacementEngine, place_events
from csqc.issues.client import IssueEvidence, QcIssueRequest, make_idempotency_key
from csqc.judge.engine import JudgeEngine, build_contexts
from csqc.judge.frequency import WorkCalendar
from csqc.judge.incremental import (
    ChangeSet,
    InMemoryEventStore,
    IncrementalJudge,
    SqliteEventStore,
    affected_node_kinds,
    affected_rule_codes,
    issue_evidence,
    visit_fingerprint,
)
from csqc.judge.verdicts import is_violation
from csqc.models import VisitDocEvent
from csqc.rules.schema import load_rule_table
from csqc.service.worker import JudgeWorker

TABLE = load_rule_table()

#: 院内工作日历：周一到周五为工作日。查房频次按它切窗。
CALENDAR = WorkCalendar(
    workdays=frozenset({0, 1, 2, 3, 4}),
    holidays=frozenset(),
    makeup_workdays=frozenset(),
)

#: 住院日：2026-11-23 是周一（工作日），查房频次要求当天 2 次。
RAW_CONTEXTS: Dict[str, Dict[str, str]] = {
    "V001": {"in_date": "2026-11-23", "out_date": "2026-11-23"},
    "V002": {"in_date": "2026-11-23", "out_date": "2026-11-23"},
}


# —— 造数据 ——


def _event(
    doc_id: str,
    node_kind: str,
    when: str,
    *,
    visit: str = "V001",
    staff: str = "S001",
    amend: bool = False,
) -> VisitDocEvent:
    """造一条事件。"""
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code=staff,
        template_code="",
        amend_flag=amend,
        source_ref=f"batch_xlsx:{doc_id}",
    )


def _surgery_events(visit: str, preop_at: str = "2026-11-28 09:30") -> List:
    """一次住院的手术链 + 一次查房：术前讨论晚于手术医嘱（R1 倒挂），
    查房只记了 1 次（工作日要求 2 次 → R7 频次不足）。"""
    return [
        _event(f"{visit}-P", "preop_discussion", preop_at, visit=visit),
        _event(f"{visit}-O", "surgery_order", "2026-11-28 08:00", visit=visit),
        _event(f"{visit}-W", "ward_round", "2026-11-23 09:00", visit=visit),
    ]


def _snapshot_rows(connection) -> Dict[Tuple[str, str, str, str], Tuple[str, str]]:
    """判定留痕表 → ``(住院, 条款, 节点, 文书) → (结论哈希, 判定时刻)``。"""
    rows = connection.execute(
        "SELECT visit_no, rule_code, node_kind, doc_id, decision_hash, decided_at"
        " FROM judgement_snapshots"
    ).fetchall()
    return {
        (
            str(row["visit_no"]),
            str(row["rule_code"]),
            str(row["node_kind"]),
            str(row["doc_id"]),
        ): (str(row["decision_hash"]), str(row["decided_at"]))
        for row in rows
    }


def _judge(tmp_path: Path, events: Sequence[VisitDocEvent], **kwargs):
    """建一个带库的增量判定器，并先把这批事件判一遍。"""
    db_path = tmp_path / "csqc.db"
    connection = init_db(db_path)
    judge = IncrementalJudge(
        TABLE,
        engine=JudgeEngine(TABLE, calendar=CALENDAR),
        connection=connection,
        raw_contexts=RAW_CONTEXTS,
        **kwargs,
    )
    result = judge.apply(ChangeSet(added=tuple(events)), connection=connection)
    return judge, connection, result


# —— 只重判受影响的住院 ——


def test_new_event_rejudges_only_affected_visit(tmp_path):
    """新增事件只重判受影响的那次住院。"""
    events = _surgery_events("V001") + _surgery_events("V002")
    judge, connection, first = _judge(tmp_path, events)
    assert first.judged_visits == ["V001", "V002"]
    assert first.out_of_scope_changes == []

    before = _snapshot_rows(connection)
    result = judge.apply(
        ChangeSet(added=(_event("V001-W2", "ward_round", "2026-11-23 15:00"),)),
        connection=connection,
    )

    assert result.judged_visits == ["V001"]
    assert result.skipped_visits == []
    assert result.out_of_scope_changes == []

    # 没被碰的那次住院，一行留痕都没动。
    after = _snapshot_rows(connection)
    untouched = {key: value for key, value in before.items() if key[0] == "V002"}
    for key, value in untouched.items():
        assert after[key] == value, "未受影响的住院的留痕被改动了"


def test_affected_scope_is_chain_local():
    """受影响子图按制度链收窄：查房变了，手术链不动。"""
    ward_round_scope = affected_node_kinds(TABLE, ["ward_round"])
    assert ward_round_scope == ("ward_round",)

    preop_scope = affected_node_kinds(TABLE, ["preop_discussion"])
    assert set(preop_scope) == {
        "preop_discussion",
        "surgery_order",
        "informed_consent",
        "surgery_record",
        "surgeon_ward_round",
    }
    assert "ward_round" not in preop_scope, "手术链与查房链串了"

    # 受影响条款：查房链只牵动 R7 / R8；手术链牵动 R1 / R2 / R3 / R9 与
    # R13（四级手术那一支的触发条件是「手术记录」，手术记录变了它也得重看）。
    assert set(affected_rule_codes(TABLE, ward_round_scope)) == {"R7", "R8"}
    assert set(affected_rule_codes(TABLE, preop_scope)) == {
        "R1",
        "R2",
        "R3",
        "R9",
        "R13",
    }


def test_scope_reports_changed_and_affected(tmp_path):
    """受影响范围里写清「变了哪些环节、牵连哪些条款」。"""
    events = _surgery_events("V001")
    judge, connection, _ = _judge(tmp_path, events)
    result = judge.apply(
        ChangeSet(
            added=(_event("V001-W2", "ward_round", "2026-11-23 15:00"),),
        ),
        connection=connection,
    )

    scope = result.scopes[0]
    assert scope.visit_no == "V001"
    assert scope.changed_node_kinds == ("ward_round",)
    assert scope.affected_rule_codes == ("R7", "R8")
    assert scope.changed is True
    assert scope.fingerprint and scope.fingerprint != scope.previous_fingerprint


# —— 幂等 ——


def test_repeat_delivery_changes_nothing(tmp_path):
    """同一事件重复投递：什么都不重判，什么都不新增。"""
    events = _surgery_events("V001") + _surgery_events("V002")
    judge, connection, _ = _judge(tmp_path, events)
    before = _snapshot_rows(connection)
    breakpoints_before = connection.execute(
        "SELECT COUNT(*) FROM breakpoints"
    ).fetchone()[0]

    again = ChangeSet(added=tuple(_surgery_events("V001")))
    result = judge.apply(again, connection=connection)

    assert result.judged_visits == []
    assert result.skipped_visits == ["V001"]
    assert result.new_breakpoints == []
    assert result.changed_breakpoints == []
    assert result.breakpoint_count == 0

    # 既有留痕与断点一个字节都没动。
    assert _snapshot_rows(connection) == before
    assert (
        connection.execute("SELECT COUNT(*) FROM breakpoints").fetchone()[0]
        == breakpoints_before
    )

    # 指纹与上次判定逐字相同 → 确认是同一批数据。
    scope = result.scopes[0]
    assert scope.fingerprint == scope.previous_fingerprint
    assert scope.changed is False


def test_visit_fingerprint_is_order_independent():
    """住院指纹与投递顺序无关，内容变了指纹就变。"""
    events = _surgery_events("V001")
    assert visit_fingerprint(events) == visit_fingerprint(list(reversed(events)))

    changed = list(events) + [
        _event("V001-W2", "ward_round", "2026-11-23 15:00"),
    ]
    assert visit_fingerprint(events) != visit_fingerprint(changed)


def test_removed_event_rejudges_visit(tmp_path):
    """文书被撤回 → 这次住院要重判。"""
    events = _surgery_events("V001")
    judge, connection, _ = _judge(tmp_path, events)
    before = _snapshot_rows(connection)

    result = judge.apply(
        ChangeSet(removed=(("V001", "V001-O", "surgery_order"),)),
        connection=connection,
    )
    assert result.judged_visits == ["V001"]
    assert result.scopes[0].changed_node_kinds == ("surgery_order",)

    # 手术医嘱撤了 → 倒挂的根因没了：新的判定里不该再有 R1 的违规结论。
    judgement = result.judgements["V001"]
    assert not [item for item in judgement.breakpoints if item.rule_code == "R1"]

    # 留痕行保留（它记的是「当时确实这么判过」），但要报出「这条不再成立」。
    assert any("R1" in item for item in result.withdrawn_verdicts)
    after = _snapshot_rows(connection)
    assert after[("V001", "R1", "preop_discussion", "V001-P")] == before[
        ("V001", "R1", "preop_discussion", "V001-P")
    ]
    audit = connection.execute(
        "SELECT detail FROM audit_log WHERE rule_code = 'R1' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit and "不再成立" in str(audit["detail"])


# —— 未受影响的断点快照保持原哈希 ——


def test_unaffected_breakpoint_snapshot_keeps_hash(tmp_path):
    """未受影响的断点快照保持原哈希（连判定时刻都不动）。"""
    events = _surgery_events("V001") + _surgery_events("V002")
    judge, connection, _ = _judge(tmp_path, events)
    before = _snapshot_rows(connection)

    # 手术链的时间被更正 → R1 的结论从「倒挂」变成「合规」。
    result = judge.apply(
        ChangeSet(
            updated=(
                _event("V001-P", "preop_discussion", "2026-11-28 07:00"),
            ),
        ),
        connection=connection,
    )
    assert result.judged_visits == ["V001"]
    assert result.snapshots_updated == 1
    assert result.out_of_scope_changes == []

    after = _snapshot_rows(connection)

    # 受影响的 R1：结论变了 → 就地改写（哈希变了），而且**不新增行**。
    key = ("V001", "R1", "preop_discussion", "V001-P")
    assert after[key][0] != before[key][0]
    assert len(after) == len(before), "改写结论时多留了一行留痕"

    # 未受影响的（查房链 R7 / R8、判不了清单 R16–R18）：一个字节都不动。
    for rule_code in ("R7", "R8", "R16", "R17", "R18"):
        for visit in ("V001", "V002"):
            for (v, code, node, doc), value in before.items():
                if v == visit and code == rule_code:
                    assert after[(v, code, node, doc)] == value, (
                        f"{visit} {rule_code} 的快照被改动了"
                    )


def test_worker_seeded_db_is_untouched_by_incremental(tmp_path):
    """生产 worker 先判过的库，增量重算不得改动既有留痕。"""
    db_path = tmp_path / "csqc.db"
    connection = init_db(db_path)
    worker = JudgeWorker(db_path=db_path, table=TABLE)
    worker.process_events(
        _surgery_events("V001") + _surgery_events("V002"),
        source="batch_xlsx",
        batch_no="B1",
    )
    before = _snapshot_rows(connection)

    judge = IncrementalJudge(
        TABLE,
        engine=JudgeEngine(TABLE, calendar=CALENDAR),
        events=SqliteEventStore(db_path),
        connection=connection,
    )
    result = judge.apply(
        ChangeSet(
            added=(_event("V001-W2", "ward_round", "2026-11-23 15:00"),),
        ),
        connection=connection,
    )

    assert result.judged_visits == ["V001"]
    assert result.out_of_scope_changes == []
    after = _snapshot_rows(connection)
    for key, value in before.items():
        assert after[key] == value, f"{key} 的留痕被增量重算改动了"


# —— 幂等键 ——


def test_idempotency_key_matches_outbound_issue_key(tmp_path):
    """断点幂等键与出站整改单的幂等键逐字相同。"""
    events = _surgery_events("V001")
    judge, connection, result = _judge(tmp_path, events)
    rows = connection.execute(
        "SELECT visit_no, rule_code, idempotency_key FROM breakpoints"
        " WHERE visit_no = 'V001' AND rule_code = 'R1'"
    ).fetchall()
    assert rows, "R1 的倒挂断点没有落库"

    row = rows[0]
    verdict = next(
        item
        for item in result.judgements["V001"].verdicts
        if item.rule_code == "R1" and is_violation(item.verdict)
    )
    evidence = issue_evidence(verdict, TABLE)
    assert evidence, "R1 的结论没带证据"

    # 断点上的幂等键与出站整改单请求的幂等键逐字相同 —— 同一条断点重投，
    # 对端不会开第二张单。
    request = QcIssueRequest(
        visit_no=str(row["visit_no"]),
        rule_code=str(row["rule_code"]),
        rule_clause=verdict.rule_clause,
        evidence=evidence,
    )
    assert str(row["idempotency_key"]) == request.idempotency_key
    assert str(row["idempotency_key"]).startswith("V001|R1|")


def test_same_evidence_same_key_different_evidence_different_key():
    """证据顺序不影响幂等键；证据变了键必变。"""
    first = (
        IssueEvidence(doc_id="A", doc_time="2026-11-28 09:30:00", doc_type="术前讨论记录"),
        IssueEvidence(doc_id="B", doc_time="2026-11-28 08:00:00", doc_type="手术医嘱"),
    )
    second = tuple(reversed(first))
    third = first[:1]
    assert make_idempotency_key("V001", "R1", first) == make_idempotency_key(
        "V001", "R1", second
    )
    assert make_idempotency_key("V001", "R1", first) != make_idempotency_key(
        "V001", "R1", third
    )


# —— 跨路径一致性 ——


def test_full_path_and_incremental_path_same_hash(tmp_path):
    """全量路径与增量路径算出的结论哈希逐字相同。"""
    events = _surgery_events("V001")

    # —— 全量路径：与判定 worker 同一套代码（归位 → 上下文 → 判定 → 留痕）——
    full_db = tmp_path / "full.db"
    full_connection = init_db(full_db)
    placements = place_events(
        events, TABLE, engine=PlacementEngine(table=TABLE)
    )
    placements_by_visit = {
        "V001": {event.doc_id: placements.get(event.doc_id) for event in events}
    }
    contexts = build_contexts(
        events,
        placements=placements_by_visit,
        raw_contexts=RAW_CONTEXTS,
    )
    engine = JudgeEngine(TABLE, calendar=CALENDAR)
    judgement = engine.judge_visit(contexts[0])
    resolver = EvidenceResolver(TABLE)
    store = SnapshotStore(full_connection)
    for verdict in judgement.verdicts:
        rule, version_table = resolver.rule_for(verdict)
        record_judgement(
            store,
            "V001",
            verdict,
            TABLE,
            rule=rule,
            evidence=resolver.evidence_for(verdict, _index(events), rule),
            operator=resolver.operator_of(verdict),
            decided_at="2026-12-01 00:00:00",
            version_table=version_table,
        )

    # —— 增量路径 ——
    incremental_db = tmp_path / "incremental.db"
    incremental_connection = init_db(incremental_db)
    judge = IncrementalJudge(
        TABLE,
        engine=engine,
        connection=incremental_connection,
        raw_contexts=RAW_CONTEXTS,
    )
    judge.apply(
        ChangeSet(added=tuple(events)), connection=incremental_connection
    )

    full_hashes = {key: value[0] for key, value in _snapshot_rows(full_connection).items()}
    incremental_hashes = {
        key: value[0] for key, value in _snapshot_rows(incremental_connection).items()
    }
    assert incremental_hashes == full_hashes


def _index(events):
    """证据索引（测试用）。"""
    from csqc.evidence.indexer import index_visit_events

    placements = place_events(events, TABLE, engine=PlacementEngine(table=TABLE))
    placements_by_visit = {
        event.visit_no: {e.doc_id: placements.get(e.doc_id) for e in events}
        for event in events
    }
    return index_visit_events(
        events, TABLE, placements=placements_by_visit.get("V001", {})
    )


# —— 事件仓储 ——


def test_sqlite_event_store_roundtrip(tmp_path):
    """SQLite 事件仓储：写入、替换、删除都能读回来。"""
    db_path = tmp_path / "events.db"
    init_db(db_path)
    store = SqliteEventStore(db_path)

    assert store.events_of("V001") == ()
    store.put(_event("V001-P", "preop_discussion", "2026-11-28 09:30"))
    store.put(_event("V001-O", "surgery_order", "2026-11-28 08:00"))

    events = store.events_of("V001")
    assert len(events) == 2
    assert {event.doc_id for event in events} == {"V001-P", "V001-O"}
    assert store.get("V001", "V001-P").node_kind == "preop_discussion"
    assert store.get("V001", "没有这份") is None
    assert store.visit_nos() == ("V001",)

    # 同文书号再写一次 → 替换，不新增。
    store.put(_event("V001-P", "preop_discussion", "2026-11-28 07:00"))
    assert len(store.events_of("V001")) == 2
    assert store.get("V001", "V001-P").event_time == datetime(2026, 11, 28, 7, 0)

    store.drop("V001", "V001-O")
    assert len(store.events_of("V001")) == 1


def test_in_memory_event_store_replaces_by_doc_id():
    """内存事件仓储：同文书号即同一条文书。"""
    store = InMemoryEventStore()
    store.put(_event("V001-P", "preop_discussion", "2026-11-28 09:30"))
    store.put(_event("V001-P", "preop_discussion", "2026-11-28 07:00"))
    assert len(store.events_of("V001")) == 1
    assert store.get("V001", "V001-P").event_time == datetime(2026, 11, 28, 7, 0)


# —— 性能 ——


def _batch_events(visits: int = 60) -> List[VisitDocEvent]:
    """造一批住院的事件（每例 8 份文书，覆盖手术链 / 查房链 / 会诊链 /
    交接班链 / 危急值链）。"""
    kinds = (
        ("P", "preop_discussion", "2026-11-28 09:30"),
        ("O", "surgery_order", "2026-11-28 08:00"),
        ("W", "ward_round", "2026-11-23 09:00"),
        ("C", "consult_request", "2026-11-24 10:00"),
        ("R", "consult_record", "2026-11-24 12:00"),
        ("H", "handover_record", "2026-11-24 20:00"),
        ("B", "bedside_handover", "2026-11-24 20:05"),
        ("X", "critical_value_report", "2026-11-25 08:00"),
    )
    events: List[VisitDocEvent] = []
    for index in range(visits):
        visit = f"V{index:03d}"
        for suffix, kind, when in kinds:
            events.append(_event(f"{visit}-{suffix}", kind, when, visit=visit))
    return events


def test_batch_incremental_not_slower_than_full_recompute(tmp_path):
    """批量新增 60 次住院：逐次增量重算的耗时不高于全量重算。

    两条路径都走生产口径（写同一个本地库），取三轮里的最好成绩，避免机器
    抖动把结论翻过来。
    """
    events = _batch_events(60)
    by_visit: Dict[str, List[VisitDocEvent]] = {}
    for event in events:
        by_visit.setdefault(event.visit_no, []).append(event)

    def full_batch() -> float:
        """全量重算：判定 worker 一把判完这 60 次住院。"""
        db_path = tmp_path / f"full-{time.time_ns()}.db"
        worker = JudgeWorker(db_path=db_path, table=TABLE)
        started = time.perf_counter()
        worker.process_events(events, source="batch_xlsx", batch_no="B1")
        return time.perf_counter() - started

    def incremental_batch() -> float:
        """增量重算：60 次住院逐次到达，逐次只重判受影响的住院。"""
        db_path = tmp_path / f"incr-{time.time_ns()}.db"
        connection = init_db(db_path)
        judge = IncrementalJudge(
            TABLE,
            engine=JudgeEngine(TABLE, calendar=CALENDAR),
            connection=connection,
            raw_contexts={
                visit: {"in_date": "2026-11-23", "out_date": "2026-11-23"}
                for visit in by_visit
            },
        )
        started = time.perf_counter()
        for visit in sorted(by_visit):
            judge.apply(
                ChangeSet(added=tuple(by_visit[visit])), connection=connection
            )
        return time.perf_counter() - started

    full_times: List[float] = []
    incremental_times: List[float] = []
    for _ in range(3):
        full_times.append(full_batch())
        incremental_times.append(incremental_batch())

    best_full = min(full_times)
    best_incremental = min(incremental_times)
    ratio = best_incremental / best_full

    assert ratio <= 1.05, (
        f"增量重算比全量重算慢：全量 {best_full:.4f}s，增量 "
        f"{best_incremental:.4f}s（{ratio:.3f} 倍）"
    )


def test_incremental_avoids_rejudging_whole_batch_on_each_arrival(tmp_path):
    """每来一条就全量重判一遍（朴素做法）比增量重算慢一个数量级。

    这是常驻服务真正的成本来源：批次里已有 60 次住院时，再来一条事件，
    朴素做法要把 60 次住院全部重判一遍。
    """
    events = _batch_events(60)
    by_visit: Dict[str, List[VisitDocEvent]] = {}
    for event in events:
        by_visit.setdefault(event.visit_no, []).append(event)
    visits = sorted(by_visit)

    engine = JudgeEngine(TABLE, calendar=CALENDAR)

    def naive() -> float:
        """朴素做法：每来一次住院，就把到目前为止的全部住院重判一遍。"""
        seen: List[VisitDocEvent] = []
        started = time.perf_counter()
        for visit in visits:
            seen.extend(by_visit[visit])
            placements = place_events(
                seen, TABLE, engine=PlacementEngine(table=TABLE)
            )
            placements_by_visit: Dict[str, Dict[str, object]] = {}
            for event in seen:
                placements_by_visit.setdefault(event.visit_no, {})[
                    event.doc_id
                ] = placements.get(event.doc_id)
            contexts = build_contexts(seen, placements=placements_by_visit)
            engine.judge_batch(contexts)
        return time.perf_counter() - started

    def incremental() -> float:
        """增量做法：每次只重判受影响的住院。"""
        db_path = tmp_path / f"incr-{time.time_ns()}.db"
        connection = init_db(db_path)
        judge = IncrementalJudge(
            TABLE,
            engine=engine,
            connection=connection,
            raw_contexts={
                visit: {"in_date": "2026-11-23", "out_date": "2026-11-23"}
                for visit in visits
            },
        )
        started = time.perf_counter()
        for visit in visits:
            judge.apply(
                ChangeSet(added=tuple(by_visit[visit])), connection=connection
            )
        return time.perf_counter() - started

    naive_time = min(naive() for _ in range(2))
    incremental_time = min(incremental() for _ in range(2))

    assert incremental_time * 5 <= naive_time, (
        f"增量重算没有拉开量级：朴素全量 {naive_time:.4f}s，"
        f"增量 {incremental_time:.4f}s"
    )


# —— 空变更 ——


def test_empty_changeset_is_noop(tmp_path):
    """没有变更就什么都不做。"""
    judge, connection, _ = _judge(tmp_path, _surgery_events("V001"))
    before = _snapshot_rows(connection)
    result = judge.apply(ChangeSet(), connection=connection)
    assert result.judged_visits == []
    assert result.scopes == []
    assert _snapshot_rows(connection) == before
