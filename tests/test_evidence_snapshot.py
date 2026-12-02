"""条款依据快照与判定留痕的验收。

这组测试守三件事：

1. **同版本重跑结论一致** —— 同一次住院、同一版条款表、同一批事件重跑，
   结论哈希逐字相同，且不会多出第二条留痕；
2. **版本切换后旧结论仍可按旧版本回放** —— 条款改版后，2026 年 11 月判的
   那次结论，依据仍是当时那版的条款原文，不被新版本污染；
3. **快照可回指** —— 结论带条款原文、算子名与参数、采信的证据三元组
   （文书号 + 原文行号），落库后能原样取回。

回放入口（:mod:`csqc.replay`）也在这里验：回放用**当时的条款表版本**与
**当时的判定输入**重跑，逐条比对历史留痕。三类各至少一例：

* 同版本重跑 → 回放逐条「一致」；
* 版本切换 → 旧结论按旧版本仍能回放，且依据仍是旧版原文；
* 快照哈希稳定 → 同内容同 id，条款改一个字 id 就变。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime

import pytest

from csqc.db import DB_FILENAME, init_db, upsert_judgement_input
from csqc.evidence.indexer import EvidenceTriplet
from csqc.evidence.snapshot import (
    SnapshotStore,
    make_clause_snapshot,
    make_judgement_snapshot,
    record_judgement,
)
from csqc.judge.context import build_visit_context
from csqc.judge.engine import JudgeEngine
from csqc.judge.verdicts import VERDICT_INVERSION, VERDICT_REJECTED
from csqc.models import Verdict, VisitDocEvent
from csqc.replay import (
    REPLAY_MATCHED,
    REPLAY_MISMATCHED,
    ReplayError,
    capture_input,
    replay_visit,
    restore_input,
)
from csqc.rules.loader import load_index
from csqc.rules.schema import load_rule_table

TABLE = load_rule_table()
ENGINE = JudgeEngine(TABLE)


@pytest.fixture
def connection(tmp_path):
    conn = init_db(tmp_path / DB_FILENAME)
    yield conn
    conn.close()


@pytest.fixture
def store(connection) -> SnapshotStore:
    return SnapshotStore(connection)


def _events() -> list:
    """一次住院的两条事件：术前讨论晚于手术医嘱（R1 倒挂）。"""
    return [
        VisitDocEvent(
            visit_no="V001",
            doc_id="DOC-0001",
            node_kind="preop_discussion",
            event_time=datetime(2026, 11, 28, 9, 30),
            staff_code="S001",
            template_code="",
            amend_flag=False,
            source_ref="batch_sample.xlsx#行3",
        ),
        VisitDocEvent(
            visit_no="V001",
            doc_id="ORD-0001",
            node_kind="surgery_order",
            event_time=datetime(2026, 11, 28, 8, 0),
            staff_code="S002",
            template_code="",
            amend_flag=False,
            source_ref="batch_sample.xlsx#行4",
        ),
    ]


def _r1_verdict() -> Verdict:
    """跑真判定内核，取 R1 的时序倒挂结论。"""
    ctx = build_visit_context("V001", _events(), dept_code="0703")
    judgement = ENGINE.judge_visit(ctx)
    verdicts = [
        item
        for item in judgement.verdicts
        if item.rule_code == "R1" and item.verdict == VERDICT_INVERSION
    ]
    assert verdicts, "样例应判出 R1 时序倒挂，实际结论：" + str(
        [item.verdict for item in judgement.verdicts]
    )
    return verdicts[0]


def _evidence() -> list:
    """采信的证据三元组。"""
    return [
        EvidenceTriplet.make(
            "DOC-0001",
            "preop_discussion",
            "precedes",
            event_time="2026-11-28 09:30:00",
            source_ref="batch_sample.xlsx#行3",
        )
    ]


def test_same_version_rerun_gives_identical_decision_hash(store):
    """同一次住院 + 同一版条款重跑：结论哈希一致，且不新增留痕。"""
    rule = TABLE.rule("R1")
    first = record_judgement(
        store, "V001", _r1_verdict(), TABLE, rule=rule, evidence=_evidence()
    )
    second = record_judgement(
        store, "V001", _r1_verdict(), TABLE, rule=rule, evidence=_evidence()
    )

    assert first.decision_hash == second.decision_hash
    assert first.snapshot_id == second.snapshot_id
    assert len(store.judgements(visit_no="V001")) == 1, "重跑不该多出第二条留痕"


def test_old_conclusion_survives_version_switch(store):
    """条款表改版后，旧结论仍按旧版本回放，且依据仍是旧版原文。"""
    rule_v1 = TABLE.rule("R1")
    old = record_judgement(
        store, "V001", _r1_verdict(), TABLE, rule=rule_v1, evidence=_evidence()
    )

    # 条款表改版：版本号与条款原文都变了
    new_table = dataclasses.replace(TABLE, version="2026.12.15")
    new_rule = dataclasses.replace(rule_v1, clause_quote="（改版后的条款表述）")
    new_verdict = dataclasses.replace(
        _r1_verdict(), basis_clause=new_rule.basis_clause
    )
    new = record_judgement(
        store, "V001", new_verdict, new_table, rule=new_rule, evidence=_evidence()
    )

    assert store.versions("V001") == ["2026.12.01", "2026.12.15"]

    replayed = store.replay("V001", "2026.12.01")
    assert len(replayed) == 1, "旧版本结论必须还能取到"
    assert replayed[0].snapshot_id == old.snapshot_id
    assert replayed[0].decision_hash == old.decision_hash
    assert replayed[0].basis_clause == rule_v1.basis_clause, "旧结论的依据不被新版本污染"

    clause = store.clause(replayed[0].snapshot_id)
    assert clause.clause_quote == rule_v1.clause_quote
    assert clause.table_version == "2026.12.01"

    assert new.snapshot_id != old.snapshot_id, "条款原文变了，快照 id 必须变"
    assert store.clause(new.snapshot_id).clause_quote == "（改版后的条款表述）"


def test_snapshot_id_is_content_hash():
    """快照 id 是内容哈希：同内容同 id，条款改一个字 id 就变。"""
    rule = TABLE.rule("R1")
    first = make_clause_snapshot(rule, TABLE)
    again = make_clause_snapshot(rule, TABLE)
    assert first.snapshot_id == again.snapshot_id

    changed = dataclasses.replace(rule, clause_quote="换了表述")
    assert make_clause_snapshot(changed, TABLE).snapshot_id != first.snapshot_id

    other_version = dataclasses.replace(TABLE, version="2026.12.15")
    assert make_clause_snapshot(rule, other_version).snapshot_id != first.snapshot_id


def test_snapshot_carries_operator_params_and_time_fields():
    """快照带算子名、参数与依赖边两侧的时间口径。"""
    snapshot = make_clause_snapshot(TABLE.rule("R1"), TABLE)
    assert snapshot.operator == "inversion"
    assert snapshot.left_time_field == "doc_time"
    assert snapshot.right_time_field == "order_time"
    assert snapshot.basis_doc_number == "国卫医发〔2018〕8号"
    assert snapshot.basis_source_file.endswith("core_systems_18_医疗质量安全核心制度要点18项全文.html")
    # R1 带急诊手术豁免（急诊手术医嘱先开、术前讨论补记是抢救流程的常态）。
    assert snapshot.params["exempt_when"]["field"] == "emergency_surgery_flag"
    assert snapshot.params["exempt_when"]["equals"] == "true"
    assert snapshot.params["exempt_when"]["on_missing"] == "not_exempt"


def test_snapshot_keeps_clause_params(store):
    """带参数的条款（如 R4 急会诊时限）把参数一起快照。"""
    rule = TABLE.rule("R4")
    snapshot = make_clause_snapshot(rule, TABLE)
    assert snapshot.operator == "conditional"
    assert snapshot.params["max_minutes"] == 10
    branch = snapshot.params["trigger_when"]["any_of"][0]
    assert branch["field"] == "consult_urgency"
    assert branch["max_minutes"] == 10


def test_evidence_is_persisted_and_points_back(store):
    """采信的证据落库后仍带文书号与原文行号。"""
    record_judgement(
        store,
        "V001",
        _r1_verdict(),
        TABLE,
        rule=TABLE.rule("R1"),
        evidence=_evidence(),
    )
    stored = store.evidence("V001")
    assert len(stored) == 1
    assert stored[0].doc_id == "DOC-0001"
    assert stored[0].node_kind == "preop_discussion"
    assert stored[0].line_no == 3
    assert stored[0].pointer == "DOC-0001 第 3 行"


def test_store_clause_and_judgement_are_idempotent(store):
    """同一份快照与同一条留痕重复落库不会变成两条。"""
    snapshot = make_clause_snapshot(TABLE.rule("R1"), TABLE)
    assert store.store_clause(snapshot) is True
    assert store.store_clause(snapshot) is False

    verdict = _r1_verdict()
    clause_snapshot = make_clause_snapshot(TABLE.rule("R1"), TABLE)
    record = make_judgement_snapshot(
        "V001", verdict, clause_snapshot, _evidence()
    )
    assert store.store_judgement(record) is True
    assert store.store_judgement(record) is False
    assert len(store.judgements(visit_no="V001")) == 1


def test_framework_verdict_without_rule_still_leaves_trace(store):
    """框架算子的结论（拒判 / 补记 / 判不了）没有条款声明，也要留痕。"""
    verdict = Verdict(
        rule_code="",
        rule_clause="",
        node_kind="",
        verdict=VERDICT_REJECTED,
        basis_clause="",
        missing_fields=("staff_level",),
        reason="因缺少 医师级别 无法判定",
    )
    record = record_judgement(store, "V002", verdict, TABLE)

    assert record.snapshot_id
    assert record.verdict == VERDICT_REJECTED
    assert len(store.judgements(visit_no="V002")) == 1
    clause = store.clause(record.snapshot_id)
    assert clause.rule_code == ""
    assert clause.table_version == TABLE.version


def test_judgements_are_ordered_and_filterable(store):
    """留痕列表排序固定，可按住院号与版本过滤。"""
    rule_v1 = TABLE.rule("R1")
    record_judgement(
        store, "V001", _r1_verdict(), TABLE, rule=rule_v1, evidence=_evidence()
    )
    other = dataclasses.replace(TABLE, version="2026.12.15")
    record_judgement(
        store,
        "V002",
        _r1_verdict(),
        other,
        rule=dataclasses.replace(rule_v1, clause_quote="（改版后的条款表述）"),
        evidence=_evidence(),
    )

    everything = store.judgements()
    assert [item.visit_no for item in everything] == ["V001", "V002"]
    assert len(store.judgements(visit_no="V001")) == 1
    assert len(store.judgements(table_version="2026.12.15")) == 1
    assert store.judgements(visit_no="V001", table_version="2026.12.15") == []


# ————————————————————————————————————————————————————————————
# 回放入口（task 26）
# ————————————————————————————————————————————————————————————


def _events_for(visit_no: str = "V001", day: int = 28) -> list:
    """一次住院的两条事件：术前讨论晚于手术医嘱（R1 倒挂）。

    Args:
        visit_no: 住院号。
        day: 事件日期（用于跨版本场景落在不同版本窗口内）。
    """
    return [
        VisitDocEvent(
            visit_no=visit_no,
            doc_id="DOC-0001",
            node_kind="preop_discussion",
            event_time=datetime(2026, 11, day, 9, 30),
            staff_code="S001",
            template_code="",
            amend_flag=False,
            source_ref="batch_sample.xlsx#行3",
        ),
        VisitDocEvent(
            visit_no=visit_no,
            doc_id="ORD-0001",
            node_kind="surgery_order",
            event_time=datetime(2026, 11, day, 8, 0),
            staff_code="S002",
            template_code="",
            amend_flag=False,
            source_ref="batch_sample.xlsx#行4",
        ),
    ]


def _record_visit(
    connection,
    ctx,
    table,
    *,
    decided_at: str = "2026-12-01 10:00:00",
) -> None:
    """按常驻服务的口径留痕：结论逐条落 + 判定输入快照落一份。

    Args:
        connection: 库连接。
        ctx: 判定上下文。
        table: 判定所用的条款表。
        decided_at: 本次判定的时刻。
    """
    store = SnapshotStore(connection)
    judgement = JudgeEngine(table, index=None).judge_visit(ctx)
    for verdict in judgement.verdicts:
        rule = table.rule(verdict.rule_code) if verdict.rule_code else None
        record_judgement(
            store,
            ctx.visit_no,
            verdict,
            table,
            rule=rule,
            decided_at=decided_at,
        )
    upsert_judgement_input(
        connection,
        ctx.visit_no,
        table.version,
        decided_at,
        json.dumps(capture_input(ctx), ensure_ascii=False, sort_keys=True),
    )


def test_same_version_replay_matches_recorded_conclusions(connection):
    """同版本重跑结论一致：回放逐条「一致」，且不多出也不少了条目。"""
    ctx = build_visit_context("V001", _events(), dept_code="0703")
    _record_visit(connection, ctx, TABLE)

    store = SnapshotStore(connection)
    recorded = store.judgements(visit_no="V001")
    assert recorded, "留痕必须先落下来，才有东西可回放"

    result = replay_visit(connection, "V001", TABLE.version, table=TABLE)

    assert result.input_source == "判定输入快照"
    assert result.as_of == "2026-12-01 10:00:00"
    assert len(result.items) == len(recorded)
    assert result.consistent, "同版本回放应逐条一致：" + result.summary()
    assert len(result.matched) == len(recorded)
    assert not result.mismatched
    assert not result.only_recorded
    assert not result.only_replayed
    # R1 的倒挂结论确实在里面，且逐字对上
    r1 = [item for item in result.items if item.rule_code == "R1"]
    assert r1, "R1 的结论必须参与比对"
    assert r1[0].recorded_verdict == VERDICT_INVERSION
    assert r1[0].replayed_verdict == VERDICT_INVERSION
    assert r1[0].status == REPLAY_MATCHED


def test_replay_reports_mismatch_instead_of_hiding_it(connection):
    """回放与历史留痕对不上时，明说「不一致」，不假装一致。"""
    ctx = build_visit_context("V001", _events(), dept_code="0703")
    _record_visit(connection, ctx, TABLE)

    # 篡改一条留痕的结论（模拟历史结论被改坏）
    connection.execute(
        "UPDATE judgement_snapshots SET verdict = '合规' "
        "WHERE visit_no = 'V001' AND rule_code = 'R1'"
    )
    connection.commit()

    result = replay_visit(connection, "V001", TABLE.version, table=TABLE)

    assert not result.consistent
    assert len(result.mismatched) == 1
    item = result.mismatched[0]
    assert item.status == REPLAY_MISMATCHED
    assert item.rule_code == "R1"
    assert item.recorded_verdict == "合规"
    assert item.replayed_verdict == VERDICT_INVERSION
    assert "R1" in item.reason or "条款" in item.reason


def test_replay_without_recorded_conclusion_raises_readable_error(connection):
    """没有留痕就回放不了——错误要说清缺什么，不静默返回空。"""
    with pytest.raises(ReplayError) as error:
        replay_visit(connection, "V999", TABLE.version, table=TABLE)
    assert "没有判定留痕" in str(error.value)
    assert "V999" in str(error.value)


def test_version_switch_keeps_old_conclusion_replayable(connection):
    """版本切换后旧结论仍按旧版本可回放，且依据仍是旧版原文。"""
    index = load_index()
    assert index is not None
    v1 = next(item for item in index.versions if item.version == "2026.12.01")
    v2 = next(item for item in index.versions if item.version == "2026.12.15")

    # 事件落在 v1 窗口（2026-12-14 之前）→ 结论按 v1
    ctx_v1 = build_visit_context("V001", _events_for("V001", day=28), dept_code="0703")
    _record_visit(connection, ctx_v1, v1.table, decided_at="2026-12-01 10:00:00")

    # 事件落在 v2 窗口（2026-12-15 之后）→ 结论按 v2
    late = [
        dataclasses.replace(event, event_time=datetime(2026, 12, 20, 9, 30))
        if event.doc_id == "DOC-0001"
        else dataclasses.replace(event, event_time=datetime(2026, 12, 20, 8, 0))
        for event in _events_for("V002", day=28)
    ]
    ctx_v2 = build_visit_context("V002", late, dept_code="0703")
    _record_visit(connection, ctx_v2, v2.table, decided_at="2026-12-20 10:00:00")

    store = SnapshotStore(connection)
    assert store.versions("V001") == ["2026.12.01"]
    assert store.versions("V002") == ["2026.12.15"]

    # 旧结论按旧版本回放：逐条一致
    result_v1 = replay_visit(connection, "V001", "2026.12.01", index=index)
    assert result_v1.consistent, result_v1.summary()
    assert result_v1.matched

    # 新结论按新版本回放：同样逐条一致
    result_v2 = replay_visit(connection, "V002", "2026.12.15", index=index)
    assert result_v2.consistent, result_v2.summary()

    # 旧结论不被新版本污染：按 v2 查 V001 查不到留痕
    assert store.replay("V001", "2026.12.15") == []
    clause = store.clause(store.judgements(visit_no="V001")[0].snapshot_id)
    assert clause.table_version == "2026.12.01"
    assert clause.clause_quote == v1.table.rule("R1").clause_quote


def test_snapshot_hash_is_stable_across_runs(connection):
    """快照哈希稳定：同内容同 id，条款改一个字 id 就变。"""
    rule = TABLE.rule("R1")
    first = make_clause_snapshot(rule, TABLE)
    again = make_clause_snapshot(rule, TABLE)
    assert first.snapshot_id == again.snapshot_id

    # 条款原文改一个字 → id 变
    changed_quote = dataclasses.replace(rule, clause_quote="换了表述")
    assert make_clause_snapshot(changed_quote, TABLE).snapshot_id != first.snapshot_id

    # 参数改一个值 → id 变（参数进哈希）
    changed_params = dataclasses.replace(rule, params={"max_minutes": 99})
    assert make_clause_snapshot(changed_params, TABLE).snapshot_id != first.snapshot_id

    # 依赖边两侧的时间口径改一个 → id 变（口径进哈希）
    edge = rule.edges[0]
    changed_edge = dataclasses.replace(
        rule,
        edges=(
            dataclasses.replace(edge, left_time_field="order_time"),
        ),
    )
    assert make_clause_snapshot(changed_edge, TABLE).snapshot_id != first.snapshot_id

    # 版本变 → id 变
    other_version = dataclasses.replace(TABLE, version="2026.12.15")
    assert make_clause_snapshot(rule, other_version).snapshot_id != first.snapshot_id

    # 落库后取回的 id 与算出来的一致（哈希稳定到库里）
    store = SnapshotStore(connection)
    store.store_clause(first)
    stored = store.clause(first.snapshot_id)
    assert stored is not None
    assert stored.snapshot_id == first.snapshot_id
    assert stored.clause_quote == first.clause_quote


def test_clause_snapshot_keeps_every_dependency_edge(connection):
    """条款快照留全依赖边两侧的时间字段（一条条款可能有多条依赖边）。"""
    snapshot = make_clause_snapshot(TABLE.rule("R1"), TABLE)
    assert snapshot.operator == "inversion"
    assert snapshot.left_time_field == "doc_time"
    assert snapshot.right_time_field == "order_time"
    assert len(snapshot.edges) == len(TABLE.rule("R1").edges)
    for edge, row in zip(TABLE.rule("R1").edges, snapshot.edges):
        assert row["from_kind"] == edge.left_node_kind
        assert row["to_kind"] == edge.right_node_kind
        assert row["relation"] == edge.relation
        assert row["left_time_field"] == edge.left_time_field
        assert row["right_time_field"] == edge.right_time_field

    # 多边条款：R11 危急值三条依赖边，三条都要留
    r11 = make_clause_snapshot(TABLE.rule("R11"), TABLE)
    assert len(r11.edges) == 3
    assert len({(row["from_kind"], row["to_kind"]) for row in r11.edges}) == 3
    assert all(row["left_time_field"] and row["right_time_field"] for row in r11.edges)

    # 判定留痕行自带参数与依赖边，导出材料不必再关联条款快照表
    store = SnapshotStore(connection)
    verdict = _r1_verdict()
    record = record_judgement(
        store, "V001", verdict, TABLE, rule=TABLE.rule("R1"), evidence=_evidence()
    )
    stored = store.judgements(visit_no="V001")[0]
    assert stored.params_json == record.params_json
    assert stored.edges == snapshot.edges
    assert stored.operator == "inversion"


def test_input_snapshot_round_trip_keeps_conclusion(connection):
    """判定输入快照采集 → 还原，重跑结论逐字不变。"""
    ctx = build_visit_context("V001", _events(), dept_code="0703")
    payload = capture_input(ctx)
    restored = restore_input("V001", payload)

    assert restored.dept_code == ctx.dept_code
    assert len(restored.events) == len(ctx.events)
    assert restored.placements.keys() == ctx.placements.keys()

    before = JudgeEngine(TABLE, index=None).judge_visit(ctx)
    after = JudgeEngine(TABLE, index=None).judge_visit(restored)
    assert [(v.rule_code, v.verdict) for v in after.verdicts] == [
        (v.rule_code, v.verdict) for v in before.verdicts
    ]


def test_resident_service_path_records_trace_and_replays(tmp_path):
    """常驻服务判定路径要留下留痕与输入快照，并能按当时的依据回放。

    这一条守的是「落生产」：回放入口不能只在单测里能用——真跑一次常驻
    判定（走 worker），留下的留痕与输入快照就要能直接回放。
    """
    from csqc.service.worker import JudgeWorker

    db_path = tmp_path / "csqc.db"
    worker = JudgeWorker(db_path=db_path, table=TABLE)
    summary = worker.process_events(
        _events(), source="batch_xlsx", batch_no="B2026-1201"
    )
    assert summary.visits == 1
    assert summary.breakpoints == 1, "样例应判出 1 条 R1 倒挂断点"

    connection = init_db(db_path)
    try:
        store = SnapshotStore(connection)
        recorded = store.judgements(visit_no="V001")
        assert recorded, "常驻判定路径必须留下判定留痕"
        assert store.versions("V001") == [TABLE.version]

        # 判定输入快照落了，且能被取回
        stored_input = connection.execute(
            "SELECT COUNT(*) FROM judgement_inputs WHERE visit_no = 'V001'"
        ).fetchone()[0]
        assert stored_input == 1

        # 留痕带算子名、条款号与依据原文
        r1 = [item for item in recorded if item.rule_code == "R1"]
        assert r1, "R1 的结论必须留痕"
        assert r1[0].operator == "inversion"
        assert r1[0].basis_clause

        # 条款快照 id 写回证据行（只挂唯一归属的边）
        evidence = store.evidence("V001")
        assert evidence, "证据行必须落库"
        clause_ids = {
            row["snapshot_id"]
            for row in connection.execute(
                "SELECT snapshot_id FROM clause_snapshots"
            ).fetchall()
        }
        for item in evidence:
            if item.snapshot_id:
                assert item.snapshot_id in clause_ids

        # 回放：逐条一致
        result = replay_visit(connection, "V001", TABLE.version, table=TABLE)
        assert result.consistent, result.summary()
        assert result.matched
    finally:
        connection.close()


def test_replay_falls_back_to_event_stream_and_says_so(connection):
    """当时没留判定输入快照时按事件流重建，并明说不完整。

    退路必须**说清楚**：归位结果、院内上下文与签名当时没留，涉及它们的条款
    回放为拒判——不假装一致，也不静默返回空。
    """
    events = _events()
    connection.execute(
        "INSERT INTO visits (visit_no, dept_code) VALUES ('V001', '0703')"
    )
    for event in events:
        connection.execute(
            """
            INSERT INTO doc_events (
                visit_no, doc_id, node_kind, event_time, staff_code,
                template_code, amend_flag, source_ref, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                event.visit_no,
                event.doc_id,
                event.node_kind,
                event.event_time.strftime("%Y-%m-%d %H:%M:%S"),
                event.staff_code,
                event.template_code,
                event.source_ref,
                "2026-11-29 09:00:00",
            ),
        )
    connection.commit()

    # 只留痕，不留输入快照
    ctx = build_visit_context("V001", events, dept_code="0703")
    store = SnapshotStore(connection)
    for verdict in JudgeEngine(TABLE, index=None).judge_visit(ctx).verdicts:
        record_judgement(
            store,
            "V001",
            verdict,
            TABLE,
            rule=TABLE.rule(verdict.rule_code) if verdict.rule_code else None,
            decided_at="2026-12-01 10:00:00",
        )
    connection.commit()
    assert (
        connection.execute(
            "SELECT COUNT(*) FROM judgement_inputs WHERE visit_no = 'V001'"
        ).fetchone()[0]
        == 0
    )

    result = replay_visit(connection, "V001", TABLE.version, table=TABLE)

    assert result.input_source == "事件流重建"
    assert "没留判定输入快照" in result.input_note
    assert "不代表当时结论有误" in result.input_note
    assert result.matched, "重建后仍应能比对上"
