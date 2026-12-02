"""断点状态机的验收。

这组测试守四件事：

1. **主链走得通** —— ``detected → confirmed → issued → rectifying → closed``
   逐段推进，每段都落库；
2. **只由人推进** —— 每次推进必须带操作人，缺操作人直接拒收；
3. **驳回必留理由** —— 没有理由的驳回在评审现场说不清，直接拒收；
4. **开单后不许撤回** —— ``issued`` 之后只能追加关闭，不能退回
   ``detected`` / ``confirmed``；``closed`` 与 ``rejected`` 是终态。
"""

from __future__ import annotations

import pytest

from csqc import db
from csqc.audit import (
    AUDIT_CONFIRMED,
    AUDIT_REJECTED,
    AUDIT_WRITTEN_BACK,
    fetch_audit,
)
from csqc.issues.state import (
    ALLOWED_TRANSITIONS,
    BreakpointKey,
    IllegalTransition,
    NotConfirmedError,
    ReasonRequired,
    STATE_LABELS,
    StateError,
    StateStore,
    assert_confirmed,
)
from csqc.auth import ROLE_DEPT, ROLE_QC_OFFICER
from csqc.models import BreakpointState

#: 各目标状态允许推进的角色（与 :mod:`csqc.auth` 的权限矩阵一致：
#: 整改中只有科室能推进，其余环节由质控岗推进）。
ROLES_BY_TARGET = {
    BreakpointState.CONFIRMED.value: [ROLE_QC_OFFICER],
    BreakpointState.ISSUED.value: [ROLE_QC_OFFICER],
    BreakpointState.RECTIFYING.value: [ROLE_DEPT],
    BreakpointState.CLOSED.value: [ROLE_QC_OFFICER],
    BreakpointState.REJECTED.value: [ROLE_QC_OFFICER],
}


@pytest.fixture()
def connection(tmp_path):
    """一份干净的本地库连接。"""
    conn = db.init_db(tmp_path / "csqc.db")
    yield conn
    conn.close()


@pytest.fixture()
def store(connection):
    """状态存储。"""
    return StateStore(connection)


@pytest.fixture()
def key():
    """一条断点的定位键。"""
    return BreakpointKey(
        visit_no="123456",
        rule_code="R1",
        node_kind="preop_discussion",
        doc_id="DOC-0001",
    )


def test_register_starts_at_detected(store, key):
    """登记即待确认。"""
    store.register(key, rule_clause="八、术前讨论制度 · 第 3 条")
    assert store.state_of(key) == BreakpointState.DETECTED.value
    assert store.record(key)["state"] == BreakpointState.DETECTED.value


def test_register_is_idempotent(store, key):
    """同一条断点重复登记不覆盖已推进的状态。"""
    store.register(key)
    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    store.register(key)
    assert store.state_of(key) == BreakpointState.CONFIRMED.value


def test_full_chain_reaches_closed(store, key):
    """主链逐段推进到已关闭。"""
    store.register(key)
    for state in (
        BreakpointState.CONFIRMED.value,
        BreakpointState.ISSUED.value,
        BreakpointState.RECTIFYING.value,
        BreakpointState.CLOSED.value,
    ):
        store.transition(
            key,
            state,
            operator="质控员 A",
            roles=ROLES_BY_TARGET[state],
        )
    assert store.state_of(key) == BreakpointState.CLOSED.value


def test_issued_can_close_directly(store, key):
    """已开单可以直接追加关闭（科室还没交整改说明的情形）。"""
    store.register(key)
    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    store.transition(key, BreakpointState.ISSUED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    store.transition(key, BreakpointState.CLOSED.value, operator="质控员 B", roles=[ROLE_QC_OFFICER])
    assert store.state_of(key) == BreakpointState.CLOSED.value


def test_transition_requires_operator(store, key):
    """状态只由人推进：缺操作人直接拒收。"""
    store.register(key)
    with pytest.raises(StateError) as excinfo:
        store.transition(key, BreakpointState.CONFIRMED.value, operator="  ", roles=[ROLE_QC_OFFICER])
    assert "操作人" in str(excinfo.value)


def test_reject_requires_reason(store, key):
    """驳回必留理由。"""
    store.register(key)
    with pytest.raises(ReasonRequired):
        store.transition(key, BreakpointState.REJECTED.value, operator="质控员 A", reason="  ", roles=[ROLE_QC_OFFICER])
    store.transition(
        key, BreakpointState.REJECTED.value, operator="质控员 A", reason="经查为急诊豁免", roles=[ROLE_QC_OFFICER]
    )
    assert store.state_of(key) == BreakpointState.REJECTED.value


def test_illegal_transition_is_rejected(store, key):
    """``closed → detected`` 这类回退被拒，终态不再接受任何推进。"""
    store.register(key)
    for state in (
        BreakpointState.CONFIRMED.value,
        BreakpointState.ISSUED.value,
        BreakpointState.RECTIFYING.value,
        BreakpointState.CLOSED.value,
    ):
        store.transition(
            key,
            state,
            operator="质控员 A",
            roles=ROLES_BY_TARGET[state],
        )
    with pytest.raises(IllegalTransition) as excinfo:
        store.transition(key, BreakpointState.DETECTED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    assert "终态" in str(excinfo.value)


def test_skipping_a_step_is_rejected(store, key):
    """跳过中间状态（``detected → issued``）被拒，并说清当前与目标。"""
    store.register(key)
    with pytest.raises(IllegalTransition) as excinfo:
        store.transition(key, BreakpointState.ISSUED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    message = str(excinfo.value)
    assert "不能推进到" in message
    assert "待确认" in message
    assert "已开单" in message


def test_issued_cannot_be_withdrawn(store, key):
    """已开单不许撤回，只能追加关闭。"""
    store.register(key)
    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    store.transition(key, BreakpointState.ISSUED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    for target in (BreakpointState.DETECTED.value, BreakpointState.CONFIRMED.value):
        with pytest.raises(IllegalTransition) as excinfo:
            store.transition(key, target, operator="质控员 A")
        assert "不允许撤回" in str(excinfo.value)


def test_terminal_states_accept_nothing(store, key):
    """终态不再接受任何推进。"""
    store.register(key)
    store.transition(
        key, BreakpointState.REJECTED.value, operator="质控员 A", reason="误报", roles=[ROLE_QC_OFFICER]
    )
    with pytest.raises(IllegalTransition) as excinfo:
        store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    assert "终态" in str(excinfo.value)


def test_unknown_target_state_is_rejected(store, key):
    """状态枚举外的取值直接拒收。"""
    store.register(key)
    with pytest.raises(StateError) as excinfo:
        store.transition(key, "archived", operator="质控员 A")
    assert "断点状态必须是" in str(excinfo.value)


def test_state_record_keeps_operator_and_time(store, key):
    """状态记录留操作人与时间。"""
    store.register(key)
    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    record = store.record(key)
    assert record["updated_by"] == "质控员 A"
    assert len(record["updated_at"]) == 19
    assert record["updated_at"][:4].isdigit()


def test_receipt_no_is_stored_on_issued(store, key):
    """开单时把回执号落到状态记录上。"""
    store.register(key)
    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    store.transition(
        key,
        BreakpointState.ISSUED.value,
        operator="质控员 A",
        receipt_no="QC-20261128-0001", roles=[ROLE_QC_OFFICER]
    )
    assert store.record(key)["receipt_no"] == "QC-20261128-0001"


def test_receipt_no_survives_later_transitions(store, key):
    """回执号只增不减：后面「整改中 / 已关闭」两步不该把它抹掉。

    回执号是已经发生的事实（那张单确实开出去了），后面的动作不带回执号
    时若把它冲成空，证据抽屉与回执台账就再也对不上号——这条是协作闭环
    剧本真跑出来的缺陷，这里钉死。
    """
    store.register(key)
    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    store.transition(
        key,
        BreakpointState.ISSUED.value,
        operator="质控员 A",
        receipt_no="QC-20261128-0001",
        roles=[ROLE_QC_OFFICER],
    )
    store.transition(key, BreakpointState.RECTIFYING.value, operator="科室 B", roles=[ROLE_DEPT])
    assert store.record(key)["receipt_no"] == "QC-20261128-0001"
    store.transition(key, BreakpointState.CLOSED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    record = store.record(key)
    assert record["receipt_no"] == "QC-20261128-0001"
    assert record["state"] == BreakpointState.CLOSED.value


def test_audit_events_recorded(store, connection, key):
    """确认 / 驳回 / 写回三类落到审计表。"""
    store.register(key)
    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    store.transition(
        key,
        BreakpointState.ISSUED.value,
        operator="质控员 A",
        receipt_no="QC-20261128-0001", roles=[ROLE_QC_OFFICER]
    )
    events = fetch_audit(connection, visit_no="123456")
    kinds = [event["event_type"] for event in events]
    assert kinds == [AUDIT_CONFIRMED, AUDIT_WRITTEN_BACK]

    other = BreakpointKey("123456", "R2", "consult_record", "DOC-0009")
    store.register(other)
    store.transition(
        other, BreakpointState.REJECTED.value, operator="质控员 A", reason="已补记", roles=[ROLE_QC_OFFICER]
    )
    rejected = fetch_audit(connection, event_type=AUDIT_REJECTED)
    assert len(rejected) == 1
    assert rejected[0]["detail"] == "已补记"


def test_assert_confirmed_gate(store, key):
    """未确认不许外发。"""
    store.register(key)
    with pytest.raises(NotConfirmedError) as excinfo:
        assert_confirmed(store, key)
    assert "未经质控员确认不得外发" in str(excinfo.value)

    store.transition(key, BreakpointState.CONFIRMED.value, operator="质控员 A", roles=[ROLE_QC_OFFICER])
    assert assert_confirmed(store, key) == BreakpointState.CONFIRMED.value


def test_transition_table_matches_states():
    """迁移表覆盖全部状态，且终态没有出边。"""
    assert set(ALLOWED_TRANSITIONS) == set(BreakpointState.values())
    for terminal in (BreakpointState.CLOSED.value, BreakpointState.REJECTED.value):
        assert ALLOWED_TRANSITIONS[terminal] == frozenset()


def test_state_labels_cover_states():
    """每个状态都有中文标签。"""
    assert set(STATE_LABELS) == set(BreakpointState.values())
    assert STATE_LABELS[BreakpointState.ISSUED.value] == "已开单"
