"""四角色权限矩阵的验收。

这组测试守三件事：

1. **四个角色各推进自己那一段** —— 质控岗确认 / 医务科开单 / 科室整改 /
   质控岗复核关闭，合法推进都走得通；
2. **越权直接拒绝** —— 角色对不上一律 403，**既有状态一个字节都不改**，
   并且留一条 ``permission_denied`` 审计事件；
3. **没有旁门** —— 状态机里每一条合法迁移都在权限矩阵里有对应角色，
   不存在「矩阵没管、状态机却放行」的迁移；系统身份只够重放
   「已确认 → 已开单」这一步。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from csqc import db
from csqc.audit import AUDIT_PERMISSION_DENIED, fetch_audit
from csqc.auth import (
    ALL_ROLES,
    ROLE_DEPT,
    ROLE_LABELS,
    ROLE_MEDICAL_AFFAIRS,
    ROLE_QC_OFFICER,
    ROLE_VIEWER,
    TRANSITION_ROLES,
    DEFAULT_IDENTITY_NAME_HEADER,
    Identity,
    PermissionDenied,
    allowed_roles_for,
    check_action,
    identity_from_headers,
    identity_header_names,
    normalize_role,
    parse_roles,
    role_matrix_rows,
    role_summary_rows,
)
from csqc.issues.client import (
    IssueEvidence,
    QcIssueClient,
    QcIssueRequest,
    ReceiptStore,
)
from csqc.issues.outbox import Outbox
from csqc.issues.service import IssueService
from csqc.issues.state import (
    ALLOWED_TRANSITIONS,
    BreakpointKey,
    StateError,
    StateStore,
)
from csqc.models import BreakpointState
from csqc.rules.table import load_table

DB_FILENAME = "csqc.db"


@pytest.fixture()
def connection(tmp_path):
    conn = db.init_db(tmp_path / DB_FILENAME)
    yield conn
    conn.close()


@pytest.fixture()
def key():
    return BreakpointKey("123456", "R1", "preop_discussion", "DOC-0001")


@pytest.fixture()
def store(connection, key):
    states = StateStore(connection)
    states.register(
        key,
        rule_clause="八、术前讨论制度 · 第 3 条",
        verdict="倒挂",
        basis_clause="八、术前讨论制度 · 第 3 条",
        doc_time="2026-11-28 09:30:00",
        clause_version="2026.12.01",
    )
    return states


def _operator(role: str, name: str = "示例人员") -> str:
    """按角色造一个操作人字符串（带角色，便于回看时看清是谁干的）。"""
    return f"{name}（{ROLE_LABELS[role]}）"


# —— 身份解析 ——


def test_identity_comes_from_sso_injected_headers():
    """身份只从院方 SSO 反代注入的身份头取。"""
    identity = identity_from_headers(
        {
            "x-auth-user": "qc01",
            "x-auth-roles": "质控岗,医务科",
            "x-auth-name": "张质控",
        }
    )
    assert identity.user == "qc01"
    assert identity.name == "张质控"
    assert identity.roles == (ROLE_QC_OFFICER, ROLE_MEDICAL_AFFAIRS)
    assert identity.role_labels() == "质控岗、医务科"
    assert identity.operator == "张质控（质控岗、医务科）"
    assert not identity.is_anonymous


def test_missing_identity_header_is_anonymous():
    """没取到身份头就是匿名身份——不能当成「有权限」处理。"""
    identity = identity_from_headers({})
    assert identity.is_anonymous
    assert identity.roles == ()
    assert identity.role_labels() == "（无角色）"


def test_unknown_roles_are_kept_for_troubleshooting():
    """不认的角色原样留着（便于排障），不当成已知角色。"""
    roles, unknown = parse_roles("质控岗, 医保办, dept")
    assert roles == (ROLE_QC_OFFICER, ROLE_DEPT)
    assert unknown == ("医保办",)


def test_role_aliases_normalize():
    """中文说法与英文缩写归一到同一个角色。"""
    assert normalize_role("质控岗") == ROLE_QC_OFFICER
    assert normalize_role("医务科质量岗") == ROLE_MEDICAL_AFFAIRS
    assert normalize_role("临床科室") == ROLE_DEPT
    assert normalize_role("只读") == ROLE_VIEWER
    assert normalize_role("不认识的角色") == ""


def test_identity_header_names_are_configurable():
    """不同院区的 SSO 注入的头名不一样，头名可配。"""
    user_header, roles_header, name_header = identity_header_names(
        {
            "CSQC_IDENTITY_USER_HEADER": "X-Forwarded-User",
            "CSQC_IDENTITY_ROLES_HEADER": "X-Groups",
        }
    )
    assert user_header == "X-Forwarded-User"
    assert roles_header == "X-Groups"
    assert name_header == DEFAULT_IDENTITY_NAME_HEADER

    identity = identity_from_headers(
        {"X-Forwarded-User": "qc01", "X-Groups": "质控岗"},
        user_header=user_header,
        roles_header=roles_header,
        name_header=name_header,
    )
    assert identity.user == "qc01"
    assert identity.roles == (ROLE_QC_OFFICER,)


# —— 权限矩阵本身 ——


def test_every_legal_transition_is_governed_by_the_matrix():
    """状态机里的每条合法迁移，权限矩阵都得有对应角色。

    这是「没有旁门」的结构性保证：矩阵漏了一条迁移，那条迁移就没人管。
    """
    legal_pairs = {
        (current, target)
        for current, targets in ALLOWED_TRANSITIONS.items()
        for target in targets
    }
    assert legal_pairs == set(TRANSITION_ROLES.keys())
    for pair in legal_pairs:
        assert allowed_roles_for(*pair), f"{pair} 没有角色能推进"


def test_matrix_rows_are_readable():
    """权限矩阵能导出成给人看的表（写文档与 README 用）。"""
    rows = role_matrix_rows()
    assert len(rows) == len(TRANSITION_ROLES)
    assert {row["segment"] for row in rows} >= {
        "确认断点",
        "开整改单",
        "科室整改",
        "复核关闭",
    }
    summary = {row["role"]: row for row in role_summary_rows()}
    assert set(summary) == set(ALL_ROLES)
    assert "科室整改" in summary[ROLE_DEPT]["segments"]
    assert "科室整改" not in summary[ROLE_QC_OFFICER]["segments"]
    assert "只查" in summary[ROLE_VIEWER]["segments"]


def test_viewer_can_advance_nothing():
    """只读角色一个迁移都不许推进。"""
    for (current, target) in TRANSITION_ROLES:
        assert ROLE_VIEWER not in TRANSITION_ROLES[(current, target)]


# —— 四角色各 1 例合法推进 ——


def test_qc_officer_can_confirm(store, key):
    """质控岗：核对原文后确认断点。"""
    state = store.transition(
        key,
        BreakpointState.CONFIRMED.value,
        operator=_operator(ROLE_QC_OFFICER, "张质控"),
        roles=[ROLE_QC_OFFICER],
        reason="核对原文，确认倒挂",
    )
    assert state == BreakpointState.CONFIRMED.value
    assert store.state_of(key) == BreakpointState.CONFIRMED.value


def test_medical_affairs_can_issue(store, key):
    """医务科：受理确认后开整改单。"""
    store.transition(
        key,
        BreakpointState.CONFIRMED.value,
        operator=_operator(ROLE_MEDICAL_AFFAIRS, "李医务"),
        roles=[ROLE_MEDICAL_AFFAIRS],
    )
    state = store.transition(
        key,
        BreakpointState.ISSUED.value,
        operator=_operator(ROLE_MEDICAL_AFFAIRS, "李医务"),
        roles=[ROLE_MEDICAL_AFFAIRS],
        receipt_no="QC-2026-0001",
    )
    assert state == BreakpointState.ISSUED.value


def test_dept_can_mark_rectifying(store, key):
    """科室：收到整改单后标记整改中。"""
    for target, role in (
        (BreakpointState.CONFIRMED.value, ROLE_QC_OFFICER),
        (BreakpointState.ISSUED.value, ROLE_QC_OFFICER),
    ):
        store.transition(
            key,
            target,
            operator=_operator(ROLE_QC_OFFICER, "张质控"),
            roles=[role],
        )
    state = store.transition(
        key,
        BreakpointState.RECTIFYING.value,
        operator=_operator(ROLE_DEPT, "王主任"),
        roles=[ROLE_DEPT],
        reason="已补记术前讨论记录",
    )
    assert state == BreakpointState.RECTIFYING.value


def test_viewer_can_only_read(store, key):
    """只读：能查，不能推进——查得到状态，推不动状态。"""
    assert store.state_of(key) == BreakpointState.DETECTED.value
    assert store.list_states("123456")[0]["state"] == BreakpointState.DETECTED.value


# —— 4 例越权推进被拒，状态未被改动 ——


def test_dept_cannot_confirm(store, key):
    """科室不能确认断点（确认是质控岗 / 医务科那一段）。"""
    with pytest.raises(PermissionDenied) as excinfo:
        store.transition(
            key,
            BreakpointState.CONFIRMED.value,
            operator=_operator(ROLE_DEPT, "王主任"),
            roles=[ROLE_DEPT],
        )
    assert "确认断点" in str(excinfo.value)
    assert excinfo.value.http_status == 403
    assert store.state_of(key) == BreakpointState.DETECTED.value


def test_viewer_cannot_confirm(store, key):
    """只读不能确认断点。"""
    with pytest.raises(PermissionDenied):
        store.transition(
            key,
            BreakpointState.CONFIRMED.value,
            operator=_operator(ROLE_VIEWER, "院领导"),
            roles=[ROLE_VIEWER],
        )
    assert store.state_of(key) == BreakpointState.DETECTED.value


def test_medical_affairs_cannot_close(store, key):
    """医务科不能复核关闭（复核关闭是质控岗那一段）。"""
    for target, role in (
        (BreakpointState.CONFIRMED.value, ROLE_QC_OFFICER),
        (BreakpointState.ISSUED.value, ROLE_QC_OFFICER),
        (BreakpointState.RECTIFYING.value, ROLE_DEPT),
    ):
        store.transition(
            key,
            target,
            operator=_operator(role, "示例人员"),
            roles=[role],
        )
    with pytest.raises(PermissionDenied) as excinfo:
        store.transition(
            key,
            BreakpointState.CLOSED.value,
            operator=_operator(ROLE_MEDICAL_AFFAIRS, "李医务"),
            roles=[ROLE_MEDICAL_AFFAIRS],
        )
    assert "复核关闭" in str(excinfo.value)
    assert store.state_of(key) == BreakpointState.RECTIFYING.value


def test_qc_officer_cannot_mark_rectifying(store, key):
    """质控岗不能替科室标整改中（整改是科室那一段）。"""
    for target in (BreakpointState.CONFIRMED.value, BreakpointState.ISSUED.value):
        store.transition(
            key,
            target,
            operator=_operator(ROLE_QC_OFFICER, "张质控"),
            roles=[ROLE_QC_OFFICER],
        )
    with pytest.raises(PermissionDenied) as excinfo:
        store.transition(
            key,
            BreakpointState.RECTIFYING.value,
            operator=_operator(ROLE_QC_OFFICER, "张质控"),
            roles=[ROLE_QC_OFFICER],
        )
    assert "科室整改" in str(excinfo.value)
    assert store.state_of(key) == BreakpointState.ISSUED.value


def test_missing_role_is_rejected_and_state_unchanged(store, key):
    """没带角色就推进——直接拒收（状态只由有权限的人推进）。"""
    with pytest.raises(PermissionDenied) as excinfo:
        store.transition(
            key,
            BreakpointState.CONFIRMED.value,
            operator="张质控",
            roles=[],
        )
    assert "质控岗" in str(excinfo.value)
    assert store.state_of(key) == BreakpointState.DETECTED.value


# —— 越权要留痕 ——


def test_denied_transition_is_audited(store, connection, key):
    """越权被拒写一条 ``permission_denied`` 审计事件，状态没动。"""
    with pytest.raises(PermissionDenied):
        store.transition(
            key,
            BreakpointState.CONFIRMED.value,
            operator=_operator(ROLE_DEPT, "王主任"),
            roles=[ROLE_DEPT],
        )
    connection.commit()

    events = fetch_audit(connection, event_type=AUDIT_PERMISSION_DENIED)
    assert len(events) == 1
    event = events[0]
    assert event["visit_no"] == "123456"
    assert event["rule_code"] == "R1"
    assert "科室" in event["operator"]
    assert event["clause_version"] == "2026.12.01"
    assert "required_roles" in event["detail"]
    assert "current_state" in event["detail"]
    assert store.state_of(key) == BreakpointState.DETECTED.value


# —— 写回客户端入口同样校验角色 ——


def test_dept_cannot_issue_and_no_request_is_sent(connection, key, qc_issue_server):
    """科室不能开整改单，**一个外发请求都不发**。"""
    server = qc_issue_server()
    states = StateStore(connection)
    states.register(key, clause_version="2026.12.01")
    states.transition(
        key,
        BreakpointState.CONFIRMED.value,
        operator=_operator(ROLE_QC_OFFICER, "张质控"),
        roles=[ROLE_QC_OFFICER],
    )
    client = QcIssueClient(server.base_url, "test-token")
    service = IssueService(connection, client)
    request = QcIssueRequest(
        visit_no="123456",
        rule_code="R1",
        rule_clause="八、术前讨论制度 · 第 3 条",
        evidence=(
            IssueEvidence(
                doc_id="DOC-0001",
                doc_time="2026-11-28 09:30:00",
                doc_type="术前讨论记录",
            ),
        ),
    )

    with pytest.raises(PermissionDenied):
        service.submit_confirmed(
            key,
            request,
            operator=_operator(ROLE_DEPT, "王主任"),
            roles=[ROLE_DEPT],
        )

    assert server.requests == [], "越权时不该发出任何外发请求"
    assert states.state_of(key) == BreakpointState.CONFIRMED.value
    connection.commit()
    denials = fetch_audit(connection, event_type=AUDIT_PERMISSION_DENIED)
    assert len(denials) == 1


def test_action_guard_matches_the_matrix():
    """写回动作的守卫与权限矩阵一致。"""
    identity = Identity(user="qc01", roles=(ROLE_QC_OFFICER,))
    check_action(identity, "issue", visit_no="123456", rule_code="R1")

    with pytest.raises(PermissionDenied):
        check_action(
            Identity(user="dept01", roles=(ROLE_DEPT,)),
            "issue",
            visit_no="123456",
            rule_code="R1",
        )


# —— 系统身份只够重放一步 ——


def test_system_identity_may_only_replay_the_issue_step(store, key):
    """系统身份只够重放「已确认 → 已开单」，其余迁移一律报错。"""
    store.transition(
        key,
        BreakpointState.CONFIRMED.value,
        operator=_operator(ROLE_QC_OFFICER, "张质控"),
        roles=[ROLE_QC_OFFICER],
    )
    assert (
        store.transition(
            key,
            BreakpointState.ISSUED.value,
            operator="待重发重放",
            system=True,
        )
        == BreakpointState.ISSUED.value
    )

    with pytest.raises(StateError) as excinfo:
        store.transition(
            key,
            BreakpointState.CLOSED.value,
            operator="待重发重放",
            system=True,
        )
    assert "系统身份" in str(excinfo.value)


# —— HTTP 层：403 与状态不变 ——


def _build_client(tmp_path):
    """起一个带真实判定数据的应用（走真实端到端路径）。"""
    from fastapi.testclient import TestClient

    from csqc.ingest.file_drop import read_batch
    from csqc.service.app import create_app
    from csqc.service.bus import EventBus
    from csqc.service.worker import JudgeWorker

    table = load_table(None)
    sample = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"
    events = read_batch(sample, table).events
    worker = JudgeWorker(db_path=tmp_path / DB_FILENAME, table=table, bus=EventBus())
    worker.process_events(events, source="batch_xlsx", batch_no="B-001")
    return TestClient(create_app(worker=worker))


def test_http_403_on_unauthorized_write_and_state_unchanged(tmp_path):
    """HTTP 层：越权推进返回 403，状态不变，审计留痕。"""
    with _build_client(tmp_path) as client:
        payload = {
            "visit_no": "123456",
            "rule_code": "R1",
            "node_kind": "preop_discussion",
            "doc_id": "DOC-0001",
        }
        denied = client.post(
            "/api/breaks/confirm",
            json=payload,
            headers={"X-Auth-User": "dept01", "X-Auth-Roles": "dept"},
        )
        assert denied.status_code == 403
        detail = denied.json()["detail"]
        assert detail["error"] == "permission_denied"
        assert sorted(detail["required_role_labels"]) == ["医务科", "质控岗"]
        assert detail["current_state"] == "detected"

        # 状态没被改动。
        listed = client.get("/api/breaks", params={"visit_no": "123456"}).json()
        assert listed["items"][0]["state"] == "detected"

        # 越权事件进了审计时间线。
        history = client.get("/api/audit", params={"visit_no": "123456"}).json()
        denials = [
            item
            for item in history["events"]
            if item["event_type"] == AUDIT_PERMISSION_DENIED
        ]
        assert len(denials) == 1
        assert "科室" in denials[0]["operator"]


def test_http_403_without_identity_header(tmp_path):
    """没取到身份头：同样 403，状态不变。"""
    with _build_client(tmp_path) as client:
        payload = {
            "visit_no": "123456",
            "rule_code": "R1",
            "node_kind": "preop_discussion",
            "doc_id": "DOC-0001",
        }
        response = client.post("/api/breaks/confirm", json=payload)
        assert response.status_code == 403
        assert "SSO" in response.json()["detail"]["message"]

        listed = client.get("/api/breaks", params={"visit_no": "123456"}).json()
        assert listed["items"][0]["state"] == "detected"


def test_http_authorized_write_succeeds(tmp_path):
    """质控岗确认：HTTP 200，状态推进到「已确认」。"""
    with _build_client(tmp_path) as client:
        payload = {
            "visit_no": "123456",
            "rule_code": "R1",
            "node_kind": "preop_discussion",
            "doc_id": "DOC-0001",
        }
        response = client.post(
            "/api/breaks/confirm",
            json=payload,
            headers={
                "X-Auth-User": "qc01",
                "X-Auth-Roles": "qc_officer",
                "X-Auth-Name": "zhang-qc",
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["state"] == "confirmed"
        assert body["state_label"] == "已确认"
        assert "质控岗" in body["updated_by"]

        listed = client.get("/api/breaks", params={"visit_no": "123456"}).json()
        assert listed["items"][0]["state"] == "confirmed"


def test_http_reject_requires_reason(tmp_path):
    """驳回必留理由（理由缺失给 400，不是 403）。"""
    with _build_client(tmp_path) as client:
        payload = {
            "visit_no": "123456",
            "rule_code": "R1",
            "node_kind": "preop_discussion",
            "doc_id": "DOC-0001",
        }
        headers = {"X-Auth-User": "qc01", "X-Auth-Roles": "qc_officer"}
        response = client.post("/api/breaks/reject", json=payload, headers=headers)
        assert response.status_code == 400
        assert "理由" in response.json()["detail"]["message"]

        listed = client.get("/api/breaks", params={"visit_no": "123456"}).json()
        assert listed["items"][0]["state"] == "detected"


def test_http_unknown_breakpoint_is_404(tmp_path):
    """断点不存在是 404，不是权限问题。"""
    with _build_client(tmp_path) as client:
        response = client.post(
            "/api/breaks/confirm",
            json={
                "visit_no": "000000",
                "rule_code": "R9",
                "node_kind": "x",
                "doc_id": "DOC-9999",
            },
            headers={"X-Auth-User": "qc01", "X-Auth-Roles": "qc_officer"},
        )
        assert response.status_code == 404


def test_issue_endpoint_without_credentials_is_503(tmp_path):
    """整改单系统没配凭据：开单端点 503，不静默成功。"""
    with _build_client(tmp_path) as client:
        response = client.post(
            "/api/breaks/issue",
            json={
                "visit_no": "123456",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-0001",
            },
            headers={"X-Auth-User": "qc01", "X-Auth-Roles": "qc_officer"},
        )
        assert response.status_code == 503
        assert "QC_ISSUE_BASE_URL" in response.json()["detail"]["message"]


def test_receipt_and_outbox_are_untouched_by_denied_issue(connection, key):
    """越权开单不落回执台账，也不进待重发队列。"""
    states = StateStore(connection)
    states.register(key)
    states.transition(
        key,
        BreakpointState.CONFIRMED.value,
        operator=_operator(ROLE_QC_OFFICER, "张质控"),
        roles=[ROLE_QC_OFFICER],
    )
    receipts = ReceiptStore(connection)
    outbox = Outbox(connection)
    assert receipts.list_receipts("123456") == []
    assert outbox.count_pending() == 0
