"""待重发队列与整改单闭环的验收。

这组测试守任务点名的四件事：

1. **未确认不外发** —— 断点没经质控员确认就调外发客户端，直接报错；
2. **幂等重投不产生第二张单** —— 本地回执台账命中即返回既有回执号，
   **不发起第二次外发请求**；
3. **429 退避后进 outbox** —— 退避重试耗尽后条目落队列，页面显示「待重发」；
4. **issued 之后不允许撤回** —— 只能追加关闭。

替身是真 HTTP 服务（回环地址 + 真 ``httpx`` 客户端），只作测试数据层；
正式对接是院内医务科整改单系统的 ``POST /api/v1/qc-issues``。
"""

from __future__ import annotations

import pytest

from csqc import db
from csqc.issues.client import IssueEvidence, QcIssueClient, QcIssueRequest
from csqc.issues.outbox import (
    OUTBOX_FAILED,
    OUTBOX_PENDING,
    OUTBOX_SENT,
    PAGE_STATUS,
    Outbox,
)
from csqc.issues.service import IssueService
from csqc.auth import ROLE_QC_OFFICER
from csqc.issues.state import (
    BreakpointKey,
    IllegalTransition,
    NotConfirmedError,
    StateStore,
)
from csqc.models import BreakpointState
from csqc.report.breakpoints_csv import write_issue_receipts_csv


@pytest.fixture()
def connection(tmp_path):
    """一份干净的本地库连接。"""
    conn = db.init_db(tmp_path / "csqc.db")
    yield conn
    conn.close()


@pytest.fixture()
def key():
    """一条断点的定位键。"""
    return BreakpointKey(
        visit_no="123456",
        rule_code="R1",
        node_kind="preop_discussion",
        doc_id="DOC-0001",
    )


@pytest.fixture()
def request_obj():
    """一条整改单请求。"""
    return QcIssueRequest(
        visit_no="123456",
        rule_code="R1",
        rule_clause="八、术前讨论制度 · 第 3 条",
        evidence=(
            IssueEvidence("DOC-0001", "2026-11-28 09:30:00", "术前讨论记录"),
            IssueEvidence("ORD-0007", "2026-11-28 08:00:00", "手术医嘱"),
        ),
        suggest_owner_dept="GK",
    )


@pytest.fixture()
def sleeps():
    """假休眠：记录退避间隔，不真的等。"""
    recorded: list = []
    return recorded


def _client(server, sleeps, **kwargs) -> QcIssueClient:
    """按替身装配客户端（假休眠）。"""
    return QcIssueClient(
        server.base_url,
        "test-token",
        sleep=lambda seconds: sleeps.append(seconds),
        **kwargs,
    )


def _confirmed(states: StateStore, key: BreakpointKey) -> None:
    """把断点推进到「已确认」。"""
    states.register(key)
    states.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])


# —— 未确认不外发 ——


def test_not_confirmed_is_not_sent(qc_issue_server, connection, key, request_obj, sleeps):
    """未确认就外发：直接报错，一个请求都不发。"""
    server = qc_issue_server()
    states = StateStore(connection)
    states.register(key)
    service = IssueService(connection, _client(server, sleeps))

    with pytest.raises(NotConfirmedError) as excinfo:
        service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    assert "未经质控员确认不得外发整改单" in str(excinfo.value)
    assert server.requests == []
    assert states.state_of(key) == BreakpointState.DETECTED.value


def test_confirmed_but_rejected_cannot_be_sent(qc_issue_server, connection, key, request_obj, sleeps):
    """已驳回的断点也不许外发。"""
    server = qc_issue_server()
    states = StateStore(connection)
    states.register(key)
    states.transition(
        key, BreakpointState.REJECTED.value, operator="质控员 A", reason="误报", roles=[ROLE_QC_OFFICER]
    )
    service = IssueService(connection, _client(server, sleeps))

    with pytest.raises(NotConfirmedError):
        service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    assert server.requests == []


# —— 幂等重投不产生第二张单 ——


def test_repeat_submit_does_not_create_second_ticket(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """同一条断点重复推送：第二次不发起外发请求，回执号不变。"""
    server = qc_issue_server()
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))

    first = service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    second = service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    assert first.ok and second.ok
    assert first.receipt_no == second.receipt_no
    assert second.idempotent_hit is True
    assert len(server.requests) == 1
    assert len(service.receipt_ledger("123456")) == 1


def test_submit_advances_state_and_records_receipt(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """外发成功后状态推进到「已开单」，回执号落库。"""
    server = qc_issue_server()
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    assert result.ok is True
    assert states.state_of(key) == BreakpointState.ISSUED.value
    record = states.record(key)
    assert record["receipt_no"] == result.receipt_no
    assert record["updated_by"] == "质控员 A"


def test_issued_cannot_be_withdrawn_after_submit(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """已开单后不许撤回，只能追加关闭。"""
    server = qc_issue_server()
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))
    service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    with pytest.raises(IllegalTransition) as excinfo:
        states.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    assert "不允许撤回" in str(excinfo.value)

    states.transition(key, BreakpointState.CLOSED.value, operator="质控员 B", roles=[ROLE_QC_OFFICER])
    assert states.state_of(key) == BreakpointState.CLOSED.value


# —— 429 退避后进 outbox ——


def test_429_after_backoff_lands_in_outbox(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """429 退避重试耗尽后条目落待重发队列，页面显示「待重发」。"""
    server = qc_issue_server(statuses=[429, 429, 429, 429])
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    assert result.ok is False
    assert result.retryable is True
    assert sleeps == [1.0, 2.0, 4.0]

    outbox = Outbox(connection)
    assert outbox.count_pending() == 1
    entry = outbox.find(request_obj.idempotency_key)
    assert entry is not None
    assert entry.status == OUTBOX_PENDING
    assert entry.page_state()["label"] == "待重发"
    assert entry.page_state()["tone"] == "warning"
    # 状态未被推进：还没开单，不能算「已开单」
    assert states.state_of(key) == BreakpointState.CONFIRMED.value


def test_same_key_enqueue_twice_keeps_one_entry(connection, request_obj):
    """同幂等键重复入队只更新尝试次数，不产生第二条。"""
    outbox = Outbox(connection)

    outbox.enqueue(request_obj, "整改单系统限流")
    outbox.enqueue(request_obj, "整改单系统限流")

    entries = outbox.entries(status=OUTBOX_PENDING)
    assert len(entries) == 1
    assert entries[0].attempts == 2


def test_replay_sends_pending_and_marks_sent(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """重放把待重发的单发出去，回执落库、队列置为已发出。"""
    server = qc_issue_server(statuses=[429, 429, 429, 429])
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))
    service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    assert service.pending_count() == 1

    # 对端恢复：替身强制状态用完后即按正常开单处理，重放即可成功
    outcomes = service.replay_pending()

    assert len(outcomes) == 1
    assert outcomes[0].ok is True
    assert outcomes[0].receipt_no.startswith("QC-TEST-")
    assert service.pending_count() == 0
    assert Outbox(connection).find(request_obj.idempotency_key).status == OUTBOX_SENT
    assert len(service.receipt_ledger("123456")) == 1
    # 重发成功后断点状态必须推进到「已开单」，不能停在「已确认」
    assert states.state_of(key) == BreakpointState.ISSUED.value
    assert states.record(key)["receipt_no"] == outcomes[0].receipt_no


def test_replay_advances_state_and_records_operator(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """重发成功后状态推进记在确认人名下。"""
    server = qc_issue_server(statuses=[429] * 4)
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))
    service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    service.replay_pending()

    record = states.record(key)
    assert record["state"] == BreakpointState.ISSUED.value
    assert record["updated_by"] == "质控员 A"


def test_replay_failure_keeps_entry_and_counts_attempts(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """重发仍失败时条目留在队列里，尝试次数累加，不消失。"""
    server = qc_issue_server(statuses=[429] * 8)
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))
    service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    outcomes = service.replay_pending()

    assert len(outcomes) == 1
    assert outcomes[0].ok is False
    assert outcomes[0].attempts >= 1
    entry = Outbox(connection).find(request_obj.idempotency_key)
    assert entry is not None
    assert entry.status == OUTBOX_FAILED
    assert entry.page_state()["label"] == "重发仍失败"


def test_pending_page_state_mapping():
    """队列三档状态都有页面标签与语气。"""
    assert set(PAGE_STATUS) == {OUTBOX_PENDING, OUTBOX_SENT, OUTBOX_FAILED}
    assert PAGE_STATUS[OUTBOX_PENDING]["label"] == "待重发"
    assert PAGE_STATUS[OUTBOX_SENT]["label"] == "已发出"
    assert PAGE_STATUS[OUTBOX_FAILED]["label"] == "重发仍失败"
    for tone in ("success", "warning", "danger"):
        assert tone in {item["tone"] for item in PAGE_STATUS.values()}


def test_permanent_failure_does_not_enter_outbox(
    qc_issue_server, connection, key, request_obj, sleeps
):
    """参数错这类永久错误不进待重发队列（重试也白试）。"""
    server = qc_issue_server(statuses=[400])
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    assert result.ok is False
    assert result.retryable is False
    assert service.pending_count() == 0
    assert states.state_of(key) == BreakpointState.CONFIRMED.value


def test_outbox_payload_can_rebuild_request(connection, request_obj):
    """队列里落的是原请求体，能原样还原重发。"""
    outbox = Outbox(connection)
    entry = outbox.enqueue(request_obj, "整改单系统限流")

    rebuilt = entry.request()
    assert rebuilt.visit_no == request_obj.visit_no
    assert rebuilt.rule_code == request_obj.rule_code
    assert rebuilt.evidence == request_obj.evidence
    assert rebuilt.idempotency_key == request_obj.idempotency_key


def test_receipt_ledger_csv_is_written(
    qc_issue_server, connection, key, request_obj, sleeps, tmp_path
):
    """回执台账导出成 CSV：质控科拿它跟医务科对账。"""
    server = qc_issue_server()
    states = StateStore(connection)
    _confirmed(states, key)
    service = IssueService(connection, _client(server, sleeps))
    service.submit_confirmed(key, request_obj, operator="质控员 A", roles=[ROLE_QC_OFFICER])

    out_path = write_issue_receipts_csv(
        service.receipt_ledger(), tmp_path / "out" / "issue-receipts.csv"
    )

    lines = out_path.read_text(encoding="utf-8").strip().splitlines()
    assert lines[0] == "visit_no,rule_code,receipt_no,idempotency_key,created_at"
    assert len(lines) == 2
    assert lines[1].startswith("123456,R1,QC-TEST-")
    assert request_obj.idempotency_key in lines[1]
