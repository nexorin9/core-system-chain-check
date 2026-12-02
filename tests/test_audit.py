"""审计事件落库与判定历史回放查询的验收。

这组测试守四件事：

1. **五类事件各落一条** —— 判定 / 确认 / 驳回 / 写回 / 重试，一类都不能少；
2. **驳回必填理由** —— 没有理由的驳回在评审现场说不清，直接拒收；
3. **可查** —— 按住院号、条款号、事件类型过滤，按时间正序返回；
4. **一次住院的历史一次取齐** —— 事件时间线、判定留痕（带条款表版本）、
   断点状态、整改单回执，页面上「这条怎么判的、谁确认的、依据哪一版条款」
   问得出答案。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from csqc.auth import ROLE_DEPT, ROLE_QC_OFFICER, PermissionDenied
from csqc.audit import (
    AUDIT_PERMISSION_DENIED,
    AUDIT_CONFIRMED,
    AUDIT_EVENT_TYPES,
    AUDIT_JUDGED,
    AUDIT_REJECTED,
    AUDIT_RETRY,
    AUDIT_WRITTEN_BACK,
    AuditEvent,
    event_label,
    fetch_audit,
    fetch_visit_history,
    log_confirmation,
    log_permission_denied,
    log_event,
    log_judgement,
    log_rejection,
    log_retry,
    log_writeback,
)
from csqc.db import DB_FILENAME, init_db
from csqc.evidence.snapshot import SnapshotStore, record_judgement
from csqc.issues.client import IssueEvidence, QcIssueRequest
from csqc.issues.outbox import Outbox
from csqc.issues.state import BreakpointKey, StateStore
from csqc.models import Verdict
from csqc.rules.table import load_table


@pytest.fixture
def connection(tmp_path):
    conn = init_db(tmp_path / DB_FILENAME)
    yield conn
    conn.close()


def test_all_event_types_are_defined():
    """六类事件齐全，少一类就意味着有一种动作查不到痕迹。

    第六类是 ``permission_denied``（越权被拒）——**没推进任何状态**的
    那次尝试同样要留痕，「谁试图越权」本身就是评审现场要问的事。
    """
    assert AUDIT_EVENT_TYPES == (
        AUDIT_JUDGED,
        AUDIT_CONFIRMED,
        AUDIT_REJECTED,
        AUDIT_WRITTEN_BACK,
        AUDIT_RETRY,
        AUDIT_PERMISSION_DENIED,
    )
    assert event_label(AUDIT_JUDGED) == "判定"
    assert event_label(AUDIT_WRITTEN_BACK) == "写回"
    assert event_label(AUDIT_PERMISSION_DENIED) == "越权被拒"


def test_every_event_type_each_lands_in_audit_log(connection):
    """六类事件各记一条，库里查得到。"""
    log_judgement(connection, "V001", "R1", operator="qc01", detail="倒挂")
    log_confirmation(connection, "V001", "R1", operator="qc01")
    log_rejection(connection, "V001", "R1", reason="文书时间登记有误", operator="qc02")
    log_writeback(connection, "V001", "R1", receipt_no="QC-2026-0001", operator="qc01")
    log_retry(
        connection,
        "V001",
        "R1",
        attempt=2,
        error="对端返回 503",
        operator="qc01",
    )
    log_permission_denied(
        connection,
        "V001",
        "R1",
        operator="科室主任 dept01（科室）",
        detail='{"error": "permission_denied"}',
    )

    rows = fetch_audit(connection)
    assert len(rows) == 6
    assert [row["event_type"] for row in rows] == list(AUDIT_EVENT_TYPES)


def test_every_event_carries_operator_and_timestamp(connection):
    """每条事件带操作人与时间戳。"""
    log_judgement(connection, "V001", "R1", operator="qc01", clause_version="2026.12.01")
    row = fetch_audit(connection)[0]
    assert row["operator"] == "qc01"
    assert row["visit_no"] == "V001"
    assert row["rule_code"] == "R1"
    assert row["clause_version"] == "2026.12.01"
    assert row["created_at"].strip() != ""
    assert len(row["created_at"]) == 19, "时间统一 YYYY-MM-DD HH:MM:SS"


def test_rejection_without_reason_is_rejected(connection):
    """没有理由的驳回不给记。"""
    with pytest.raises(ValueError, match="驳回必须写理由"):
        log_rejection(connection, "V001", "R1", reason="", operator="qc01")
    with pytest.raises(ValueError, match="驳回必须写理由"):
        log_rejection(connection, "V001", "R1", reason="   ", operator="qc01")
    assert fetch_audit(connection) == []


def test_unknown_event_type_is_rejected(connection):
    """未知事件类型直接拒收，并列出全部合法取值。"""
    with pytest.raises(ValueError) as excinfo:
        AuditEvent(event_type="whatever", visit_no="V001")
    message = str(excinfo.value)
    assert "judged" in message and "written_back" in message
    assert fetch_audit(connection) == []


def test_writeback_detail_carries_receipt_number(connection):
    """写回事件里带整改单回执号，页面能点回医务科的单。"""
    log_writeback(connection, "V001", "R1", receipt_no="QC-2026-0001", operator="qc01")
    row = fetch_audit(connection)[0]
    payload = json.loads(row["detail"])
    assert payload["receipt_no"] == "QC-2026-0001"


def test_retry_detail_carries_attempt_and_error(connection):
    """重试事件带第几次重试与失败原因，排障时不用翻日志。"""
    log_retry(connection, "V001", "R1", attempt=3, error="对端返回 503")
    row = fetch_audit(connection)[0]
    payload = json.loads(row["detail"])
    assert payload["attempt"] == 3
    assert payload["error"] == "对端返回 503"


def test_fetch_audit_filters_by_visit_rule_and_type(connection):
    """可按住院号、条款号、事件类型过滤。"""
    log_judgement(connection, "V001", "R1", operator="qc01")
    log_judgement(connection, "V002", "R1", operator="qc01")
    log_confirmation(connection, "V001", "R2", operator="qc01")

    assert len(fetch_audit(connection, visit_no="V001")) == 2
    assert len(fetch_audit(connection, rule_code="R1")) == 2
    assert len(fetch_audit(connection, event_type=AUDIT_JUDGED)) == 2
    assert len(fetch_audit(connection, visit_no="V001", event_type=AUDIT_JUDGED)) == 1
    assert fetch_audit(connection, visit_no="V999") == []


def test_fetch_audit_returns_time_order(connection):
    """历史按写入时间正序返回，页面上「谁在什么时候做了什么」读得下去。"""
    log_judgement(connection, "V001", "R1", operator="qc01")
    log_confirmation(connection, "V001", "R1", operator="qc01")
    log_rejection(connection, "V001", "R1", reason="时间登记有误", operator="qc02")

    rows = fetch_audit(connection)
    assert [row["event_type"] for row in rows] == [
        AUDIT_JUDGED,
        AUDIT_CONFIRMED,
        AUDIT_REJECTED,
    ]
    assert [row["id"] for row in rows] == sorted(row["id"] for row in rows)


def test_fetch_audit_limit_returns_most_recent_first_ordered(connection):
    """取最近 N 条时返回最近的几条，但仍按时间正序排。"""
    for index in range(5):
        log_judgement(connection, "V001", f"R{index + 1}", operator="qc01")
    rows = fetch_audit(connection, limit=2)
    assert len(rows) == 2
    assert [row["rule_code"] for row in rows] == ["R4", "R5"]


def test_log_event_inserts_row_with_generated_id(connection):
    """直接落事件也能拿到行 id（页面反馈与后续关联要用）。"""
    row_id = log_event(
        connection,
        AuditEvent(
            event_type=AUDIT_JUDGED,
            visit_no="V001",
            rule_code="R1",
            operator="qc01",
            detail="时序倒挂",
            clause_version="2026.12.01",
        ),
    )
    assert row_id > 0
    row = fetch_audit(connection)[0]
    assert row["detail"] == "时序倒挂"


# —— 判定历史回放查询 ——


def _inversion_verdict(
    rule_code: str = "R1",
    doc_id: str = "DOC-0001",
    node_kind: str = "preop_discussion",
) -> Verdict:
    """一条「术前讨论晚于手术医嘱」的判定结论。"""
    return Verdict(
        rule_code=rule_code,
        rule_clause="八、术前讨论制度 · 第 3 条",
        node_kind=node_kind,
        verdict="倒挂",
        basis_clause=(
            "八、术前讨论制度 · 第 3 条｜"
            "术前讨论完成后，方可开具手术医嘱，签署手术知情同意书。"
        ),
        doc_id=doc_id,
        doc_time=datetime(2026, 11, 28, 9, 30),
        expected_time_field="doc_time",
    )


def test_fetch_visit_history_returns_four_sections(connection):
    """一次住院的历史一次取齐：事件、判定留痕、断点状态、整改单回执。"""
    table = load_table(None)

    # 判定留痕（条款文本快照 + 结论哈希 + 条款表版本）。
    record_judgement(
        SnapshotStore(connection), "V001", _inversion_verdict(), table
    )
    # 审计事件：判定事件 + 状态推进自动落的确认事件。
    log_judgement(
        connection,
        "V001",
        "R1",
        operator="判定 worker",
        detail="八、术前讨论制度 · 第 3 条｜preop_discussion｜倒挂",
        clause_version=table.version,
    )
    states = StateStore(connection)
    key = BreakpointKey("V001", "R1", "preop_discussion", "DOC-0001")
    states.register(
        key,
        rule_clause="八、术前讨论制度 · 第 3 条",
        verdict="倒挂",
        basis_clause="八、术前讨论制度 · 第 3 条",
        doc_time="2026-11-28 09:30:00",
        clause_version=table.version,
    )
    states.transition(
        key,
        "confirmed",
        operator="qc01",
        clause_version=table.version, roles=[ROLE_QC_OFFICER]
    )
    # 整改单回执台账。
    connection.execute(
        """
        INSERT INTO issue_receipts (
            idempotency_key, visit_no, rule_code, receipt_no, payload, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "V001|R1|abc123",
            "V001",
            "R1",
            "QC-2026-0001",
            "{}",
            "2026-12-01 09:00:00",
        ),
    )
    connection.commit()

    payload = fetch_visit_history(connection, "V001")

    assert payload["visit_no"] == "V001"
    assert payload["counts"] == {
        "events": 2,
        "judgements": 1,
        "breakpoints": 1,
        "receipts": 1,
    }
    assert payload["clause_versions"] == [table.version]

    # 事件时间线：判定在前、确认在后，每条带操作人与条款版本。
    assert [item["event_type"] for item in payload["events"]] == [
        AUDIT_JUDGED,
        AUDIT_CONFIRMED,
    ]
    assert [item["event_label"] for item in payload["events"]] == ["判定", "确认"]
    assert all(item["clause_version"] == table.version for item in payload["events"])
    assert payload["events"][1]["operator"] == "qc01"

    # 判定留痕：带条款表版本、结论哈希与依据串。
    judgement = payload["judgements"][0]
    assert judgement["rule_code"] == "R1"
    assert judgement["node_kind"] == "preop_discussion"
    assert judgement["doc_id"] == "DOC-0001"
    assert judgement["verdict"] == "倒挂"
    assert judgement["table_version"] == table.version
    assert len(judgement["decision_hash"]) == 64
    assert "术前讨论完成后" in judgement["basis_clause"]

    # 断点状态：谁确认的、什么时候。
    breakpoint = payload["breakpoints"][0]
    assert breakpoint["state"] == "confirmed"
    assert breakpoint["updated_by"] == "qc01"
    assert breakpoint["updated_at"].strip() != ""
    assert breakpoint["clause_version"] == table.version

    # 回执台账：开出去的单对得上。
    assert payload["receipts"][0]["receipt_no"] == "QC-2026-0001"


def test_fetch_visit_history_orders_events_by_time(connection):
    """历史按写入时间正序返回，且每条都带条款版本字段。"""
    log_judgement(connection, "V001", "R1", operator="qc01", clause_version="2026.12.01")
    log_confirmation(connection, "V001", "R1", operator="qc01", clause_version="2026.12.01")
    log_rejection(
        connection,
        "V001",
        "R1",
        reason="文书时间登记有误",
        operator="qc02",
        clause_version="2026.12.01",
    )

    payload = fetch_visit_history(connection, "V001")
    events = payload["events"]
    assert [item["event_type"] for item in events] == [
        AUDIT_JUDGED,
        AUDIT_CONFIRMED,
        AUDIT_REJECTED,
    ]
    assert [item["id"] for item in events] == sorted(item["id"] for item in events)
    assert all("clause_version" in item for item in events)
    assert all(item["clause_version"] == "2026.12.01" for item in events)


def test_fetch_visit_history_excludes_other_visits(connection):
    """查一次住院只看得到这次住院的事，别人的单不混进来。"""
    log_judgement(connection, "V001", "R1", operator="qc01")
    log_judgement(connection, "V002", "R1", operator="qc01")
    log_judgement(connection, "V002", "R2", operator="qc01")

    payload = fetch_visit_history(connection, "V001")
    assert payload["counts"]["events"] == 1
    assert payload["events"][0]["visit_no"] == "V001"


def test_fetch_visit_history_keeps_both_clause_versions(connection):
    """条款表改版后，两个版本的留痕都在，历史不被新版污染。"""
    old_table = load_table(None, version="2026.12.01")
    new_table = load_table(None, version="2026.12.15")

    record_judgement(
        SnapshotStore(connection), "V001", _inversion_verdict(), old_table
    )
    record_judgement(
        SnapshotStore(connection), "V001", _inversion_verdict(), new_table
    )

    payload = fetch_visit_history(connection, "V001")
    assert payload["clause_versions"] == ["2026.12.01", "2026.12.15"]
    assert [item["table_version"] for item in payload["judgements"]] == [
        "2026.12.01",
        "2026.12.15",
    ]
    # 两版各留一份，结论哈希互不相同（依据不同）。
    hashes = {item["decision_hash"] for item in payload["judgements"]}
    assert len(hashes) == 2


def test_fetch_visit_history_of_unknown_visit_is_empty(connection):
    """查一个没见过的住院号：返回空，不报错。"""
    payload = fetch_visit_history(connection, "V999")
    assert payload["counts"] == {
        "events": 0,
        "judgements": 0,
        "breakpoints": 0,
        "receipts": 0,
    }
    assert payload["events"] == []


def test_fetch_visit_history_without_visit_no_gives_recent_timeline(connection):
    """不给住院号只给最近的事件时间线：没有「这一次」，就不查留痕。"""
    log_judgement(connection, "V001", "R1", operator="qc01")
    log_judgement(connection, "V002", "R1", operator="qc01")

    payload = fetch_visit_history(connection)
    assert payload["visit_no"] == ""
    assert payload["counts"]["events"] == 2
    assert payload["counts"]["judgements"] == 0
    assert payload["counts"]["breakpoints"] == 0


# —— 只读端点 ——


def test_api_audit_endpoint_returns_visit_history(tmp_path):
    """``/api/audit?visit_no=…`` 返回这次住院的完整历史。"""
    from fastapi.testclient import TestClient

    from csqc.ingest.file_drop import read_batch
    from csqc.service.app import create_app
    from csqc.service.bus import EventBus
    from csqc.service.worker import JudgeWorker

    table = load_table(None)
    sample = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"
    events = read_batch(sample, table).events

    worker = JudgeWorker(
        db_path=tmp_path / "csqc.db", table=table, bus=EventBus()
    )
    worker.process_events(events, source="batch_xlsx", batch_no="B-001")

    app = create_app(worker=worker)
    with TestClient(app) as client:
        response = client.get("/api/audit", params={"visit_no": "123456"})
        assert response.status_code == 200
        payload = response.json()

        assert payload["visit_no"] == "123456"
        assert payload["counts"]["breakpoints"] == 1
        assert payload["counts"]["judgements"] > 0
        assert payload["counts"]["events"] >= 1
        assert payload["clause_versions"] == [table.version]

        # 判定事件带条款版本；断点带中文状态标签。
        assert all(item["clause_version"] == table.version for item in payload["events"])
        breakpoint = payload["breakpoints"][0]
        assert breakpoint["rule_code"] == "R1"
        assert breakpoint["state"] == "detected"
        assert breakpoint["state_label"] == "待确认"

        # 别的住院查不到这条住院的事。
        other = client.get("/api/audit", params={"visit_no": "567004"}).json()
        assert other["visit_no"] == "567004"
        assert all(item["visit_no"] == "567004" for item in other["events"])

        # 不给住院号：只给跨住院的最近事件时间线。
        timeline = client.get("/api/audit").json()
        assert timeline["visit_no"] == ""
        assert timeline["counts"]["events"] >= 2
        assert timeline["counts"]["judgements"] == 0


def test_all_event_types_carry_clause_version_through_product_paths(connection):
    """六类事件经**产品路径**落库时都带条款版本。

    评审现场问「这张单是按哪一版条款开的、依据哪一版判的」，答案得从
    事件里直接读出来。确认 / 驳回 / 写回由状态机落，重试由待重发队列落，
    判定由判定 worker 落——三条路径都要带得上版本。
    """
    table = load_table(None)

    # 判定事件：判定 worker 落的那条。
    log_judgement(
        connection,
        "V001",
        "R1",
        operator="判定 worker",
        detail="八、术前讨论制度 · 第 3 条｜preop_discussion｜倒挂",
        clause_version=table.version,
    )

    states = StateStore(connection)
    issued_key = BreakpointKey("V001", "R1", "preop_discussion", "DOC-0001")
    rejected_key = BreakpointKey("V001", "R2", "consultation", "DOC-0009")
    for key in (issued_key, rejected_key):
        states.register(
            key,
            rule_clause="八、术前讨论制度 · 第 3 条",
            verdict="倒挂",
            basis_clause="八、术前讨论制度 · 第 3 条",
            doc_time="2026-11-28 09:30:00",
            clause_version=table.version,
        )

    # 确认 → 已开单：确认事件 + 写回事件（调用方不传版本，兜底取断点行的版本）。
    states.transition(issued_key, "confirmed", operator="qc01", roles=[ROLE_QC_OFFICER])
    states.transition(
        issued_key,
        "issued",
        operator="qc01",
        receipt_no="QC-2026-0001", roles=[ROLE_QC_OFFICER]
    )
    # 驳回事件（理由必填）。
    states.transition(
        rejected_key,
        "rejected",
        operator="qc02",
        reason="文书时间登记有误", roles=[ROLE_QC_OFFICER]
    )

    # 重试事件：整改单外发失败入待重发队列。
    Outbox(connection).enqueue(
        QcIssueRequest(
            visit_no="V001",
            rule_code="R1",
            rule_clause="八、术前讨论制度 · 第 3 条",
            evidence=(
                IssueEvidence(
                    doc_id="DOC-0001",
                    doc_time="2026-11-28 09:30:00",
                    doc_type="术前讨论记录",
                ),
            ),
        ),
        "对端返回 503",
        operator="qc01",
        key=issued_key,
    )
    # 越权被拒：科室想关单，质控岗才有这一段——事件照样带版本。
    with pytest.raises(PermissionDenied):
        states.transition(
            issued_key,
            "closed",
            operator="科室主任 dept01",
            roles=[ROLE_DEPT],
            clause_version=table.version,
        )

    connection.commit()

    events = fetch_audit(connection, visit_no="V001")
    assert {item["event_type"] for item in events} == set(AUDIT_EVENT_TYPES)
    for item in events:
        assert item["clause_version"] == table.version, (
            f"{item['event_type']} 事件没带条款版本"
        )
        assert item["operator"].strip() != ""
        assert item["created_at"].strip() != ""
