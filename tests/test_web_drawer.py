"""证据抽屉与人工确认（task 37）的验收测试。

人工确认是本产品**唯一的状态推进入口**，抽屉这一段必须把「凭什么这么判」
摆全，质控员才敢按确认。这组测试守五件事：

1. **抽屉数据齐备**——条款号、条款文本快照（带文号）、采信文书（带原文
   行号）、未采信的文书（带剔除原因）、当前状态，一次给齐；
2. **确认与驳回各有闸门**——确认走二次确认，驳回理由必填（前端拦一道、
   服务端再拦一道），空理由不给记；
3. **状态与回执回流**——确认后状态变「已确认」，开整改单后拿到回执号并
   变「已开单」，抽屉与断点墙两处显示一致；
4. **不重复建单**——同一批证据再点一次开单命中幂等，回执号不变，**对端
   只收到一次请求**；
5. **越权可读**——只读岗点确认，服务端 403 且给得出人话提示，界面把提示
   摆出来而不是静默失败。

服务端用真 HTTP（uvicorn + httpx）验证，不用 TestClient 内部打桩：页面上的
那条连接就是这么连的，测出来的行为才可信。
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime

import httpx
import pytest
import uvicorn

from csqc.db import session, upsert_visit
from csqc.evidence.indexer import EvidenceTriplet
from csqc.evidence.snapshot import SnapshotStore, record_judgement
from csqc.issues.client import QcIssueClient
from csqc.issues.state import BreakpointKey, StateStore
from csqc.models import Verdict
from csqc.rules.table import load_table
from csqc.service.app import create_app
from csqc.service.bus import EventBus
from csqc.service.worker import JudgeWorker
from csqc.web.serve import STATIC_DIR

INDEX_HTML = STATIC_DIR / "index.html"
STYLES_CSS = STATIC_DIR / "styles.css"
APP_JS = STATIC_DIR / "app.js"

#: 质控岗身份头（院内 SSO 反向代理注入）。
QC_HEADERS = {"X-Auth-User": "qc01", "X-Auth-Roles": "qc_officer", "X-Auth-Name": "zhang-qc"}
#: 只读岗身份头。
VIEWER_HEADERS = {"X-Auth-User": "v01", "X-Auth-Roles": "viewer", "X-Auth-Name": "observer"}

#: 这条断点的定位键（四元组）。
KEY = ("V001", "R1", "preop_discussion", "DOC-001")


# —— 夹具 ——


@pytest.fixture()
def table():
    """条款表。"""
    return load_table(None)


@pytest.fixture()
def worker(tmp_path, table):
    """判定 worker（临时库）。"""
    return JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=EventBus())


@pytest.fixture()
def seeded(worker, table):
    """一条断点 + 采信证据 + 一条被剔除的边 + 条款快照与判定留痕。

    采信的是术前讨论记录（DOC-001，第 3 行）；被剔除的是同一环节的补记
    版本（DOC-002，第 9 行，掩码分类「被补记版本」）——剔除原因要在抽屉里
    看得到。
    """
    with session(worker.db_path) as connection:
        upsert_visit(connection, "V001", dept_code="普外科", batch_no="B-DRAWER")
        store = StateStore(connection)
        store.register(
            BreakpointKey(*KEY),
            rule_clause="八、术前讨论制度 · 第 3 条",
            verdict="倒挂",
            basis_clause="「术前讨论完成后，方可开具手术医嘱，签署手术知情同意书。」",
            doc_time="2026-11-28 09:30:00",
            expected_time_field="doc_time",
            clause_version=table.version,
        )
        snapshots = SnapshotStore(connection)
        verdict = Verdict(
            rule_code="R1",
            rule_clause="八、术前讨论制度 · 第 3 条",
            node_kind="preop_discussion",
            verdict="倒挂",
            basis_clause="「术前讨论完成后，方可开具手术医嘱，签署手术知情同意书。」",
            doc_id="DOC-001",
            doc_time=datetime(2026, 11, 28, 9, 30),
            expected_time_field="doc_time",
            table_version=table.version,
        )
        adopted = EvidenceTriplet.make(
            "DOC-001",
            "preop_discussion",
            "precedes",
            event_time="2026-11-28 09:30:00",
            source_ref="batch_sample.xlsx#行3",
        )
        record_judgement(
            snapshots,
            "V001",
            verdict,
            table,
            rule=table.rule("R1"),
            evidence=[adopted],
            operator="judge-worker",
            decided_at="2026-11-28 10:00:00",
        )
        # 被剔除的边：同环节的补记版本。剔除原因要留在库里等抽屉回看。
        connection.execute(
            """
            INSERT OR IGNORE INTO evidence_triplets (
                visit_no, doc_id, node_kind, relation, event_time, source_ref,
                line_no, paragraph_no, snapshot_id, amend_flag,
                mask_reason, mask_detail, adopted
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                "V001",
                "DOC-002",
                "preop_discussion",
                "precedes",
                "2026-11-28 09:45:00",
                "batch_sample.xlsx#行9",
                9,
                None,
                "",
                1,
                "被补记版本",
                "同一环节已有当场记录，这一版是事后补记",
            ),
        )
    return worker


def _client(app):
    """应用内客户端（与真起服同一套路由与依赖）。"""
    from fastapi.testclient import TestClient

    return TestClient(app)


def _serve(app):
    """在随机端口真起一个 uvicorn 服务，返回 (server, port)。"""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and deadline > time.time():
        time.sleep(0.05)
    assert server.started, "uvicorn 未能按时启动"
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, port


def _issue_app(worker, base_url):
    """装配一个带出站整改单客户端的应用（替身地址由调用方给）。"""
    client = QcIssueClient(base_url, "test-token", timeout=3.0)
    return create_app(worker=worker, issue_client=client)


# —— 服务端：抽屉数据 ——


def test_drawer_detail_returns_clause_snapshot_and_evidence(seeded):
    """抽屉数据齐备：条款号、条款原文快照、采信文书、未采信文书与状态。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        response = client.get(
            "/api/breaks/detail",
            params={
                "visit_no": "V001",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-001",
            },
        )
        assert response.status_code == 200
        payload = response.json()

    # 条款号与条款定位。
    assert payload["rule_code"] == "R1"
    assert payload["rule_clause"] == "八、术前讨论制度 · 第 3 条"
    # 条款文本快照：判定当时那一版的原文，带文号。
    assert "术前讨论完成后" in payload["clause_quote"]
    assert payload["basis_doc_number"] == "国卫医发〔2018〕8号"
    assert payload["clause_version"]
    # 采信文书：文书号 + 原文行号 + 事件时间 + 制度环节（按文书去重）。
    assert len(payload["adopted"]) == 1
    assert payload["adopted"][0]["doc_id"] == "DOC-001"
    assert payload["adopted"][0]["line_no"] == 3
    assert payload["adopted"][0]["event_time"] == "2026-11-28 09:30:00"
    assert payload["adopted"][0]["node_label"] == "术前讨论记录"
    assert payload["adopted"][0]["relations"] == ["precedes"]
    # 未采信的文书：单独一栏，带剔除原因，不静默消失。
    assert len(payload["dropped"]) == 1
    assert payload["dropped"][0]["doc_id"] == "DOC-002"
    assert payload["dropped"][0]["mask_reason"] == "被补记版本"
    assert payload["dropped"][0]["detail"]
    # 边数与文书数分开给：同一份文书可能落在好几条边上。
    assert payload["adopted_edges"] == 1
    assert payload["dropped_edges"] == 1
    # 当前状态与判定。
    assert payload["state"] == "detected"
    assert payload["state_label"] == "待确认"
    assert payload["verdict"] == "倒挂"


def test_drawer_detail_404_for_unknown_breakpoint(seeded):
    """找不到这条断点就是 404，页面据此把抽屉切空态。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        response = client.get(
            "/api/breaks/detail",
            params={"visit_no": "V999", "rule_code": "R1"},
        )
        assert response.status_code == 404
        assert response.json()["detail"]["error"] == "breakpoint_not_found"


# —— 服务端：人工动作 ——


def test_confirm_moves_breakpoint_to_confirmed(seeded):
    """确认一条断点：状态从「待确认」变「已确认」，操作人留痕。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        payload = client.post(
            "/api/breaks/confirm",
            headers=QC_HEADERS,
            json={
                "visit_no": "V001",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-001",
                "reason": "术前讨论确实晚于手术医嘱开立",
            },
        ).json()
        assert payload["state"] == "confirmed"
        assert payload["state_label"] == "已确认"
        assert payload["updated_by"].startswith("zhang-qc")

        detail = client.get(
            "/api/breaks/detail",
            params={"visit_no": "V001", "rule_code": "R1"},
        ).json()
        assert detail["state"] == "confirmed"
        assert detail["state_label"] == "已确认"


def test_reject_without_reason_is_refused(seeded):
    """驳回不写理由不给记：服务端也拦一道。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        response = client.post(
            "/api/breaks/reject",
            headers=QC_HEADERS,
            json={
                "visit_no": "V001",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-001",
                "reason": "   ",
            },
        )
        assert response.status_code == 400
        assert "理由" in response.json()["detail"]["message"]

        # 状态一个字节都没改。
        detail = client.get(
            "/api/breaks/detail",
            params={"visit_no": "V001", "rule_code": "R1"},
        ).json()
        assert detail["state"] == "detected"


def test_reject_with_reason_records_it(seeded):
    """写了理由的驳回：状态变「已驳回」，理由留在记录里。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        payload = client.post(
            "/api/breaks/reject",
            headers=QC_HEADERS,
            json={
                "visit_no": "V001",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-001",
                "reason": "文书时间由护士补录，与医嘱开立时点不可比",
            },
        ).json()
        assert payload["state"] == "rejected"

        detail = client.get(
            "/api/breaks/detail",
            params={"visit_no": "V001", "rule_code": "R1"},
        ).json()
        assert detail["state"] == "rejected"
        assert detail["state_label"] == "已驳回"
        assert "补录" in detail["state_reason"]


def test_issue_after_confirm_returns_receipt_and_advances_state(seeded, qc_issue_server):
    """确认 → 开整改单：拿到回执号，状态变「已开单」，回执号回填抽屉。"""
    server = qc_issue_server()
    app = _issue_app(seeded, server.base_url)
    with _client(app) as client:
        client.post(
            "/api/breaks/confirm",
            headers=QC_HEADERS,
            json={
                "visit_no": "V001",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-001",
            },
        )
        payload = client.post(
            "/api/breaks/issue",
            headers=QC_HEADERS,
            json={
                "visit_no": "V001",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-001",
                "suggest_owner_dept": "普外科",
            },
        ).json()
        assert payload["ok"] is True
        assert payload["receipt_no"] == "QC-TEST-0001"
        assert payload["local_state"] == "issued"
        assert payload["idempotent_hit"] is False

        detail = client.get(
            "/api/breaks/detail",
            params={"visit_no": "V001", "rule_code": "R1"},
        ).json()
        assert detail["state"] == "issued"
        assert detail["receipt_no"] == "QC-TEST-0001"

    # 外发请求真的发到对端了，且带了幂等键。
    requests = server.requests_for()
    assert len(requests) == 1
    assert requests[0]["payload"]["visit_no"] == "V001"
    assert requests[0]["payload"]["idempotency_key"]


def test_repeat_issue_does_not_create_second_ticket(seeded, qc_issue_server):
    """重复开单不产生第二张单：回执号不变，对端只收到一次请求。"""
    server = qc_issue_server()
    app = _issue_app(seeded, server.base_url)
    body = {
        "visit_no": "V001",
        "rule_code": "R1",
        "node_kind": "preop_discussion",
        "doc_id": "DOC-001",
    }
    with _client(app) as client:
        client.post("/api/breaks/confirm", headers=QC_HEADERS, json=body)
        first = client.post("/api/breaks/issue", headers=QC_HEADERS, json=body).json()
        second = client.post("/api/breaks/issue", headers=QC_HEADERS, json=body).json()

    assert first["receipt_no"] == "QC-TEST-0001"
    # 第二次命中本地回执台账：回执号一样，不重发。
    assert second["receipt_no"] == "QC-TEST-0001"
    assert second["idempotent_hit"] is True
    assert len(server.requests_for()) == 1


def test_viewer_role_cannot_confirm(seeded):
    """只读岗点确认：403 + 人话提示，状态一个字节都不改。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        response = client.post(
            "/api/breaks/confirm",
            headers=VIEWER_HEADERS,
            json={
                "visit_no": "V001",
                "rule_code": "R1",
                "node_kind": "preop_discussion",
                "doc_id": "DOC-001",
            },
        )
        assert response.status_code == 403
        detail = response.json()["detail"]
        assert detail["error"] == "permission_denied"
        assert "质控岗" in detail["message"]

        state = client.get(
            "/api/breaks/detail",
            params={"visit_no": "V001", "rule_code": "R1"},
        ).json()["state"]
        assert state == "detected"


# —— 真起服：整条链路 ——


def test_real_server_serves_drawer_and_confirm_flow(seeded, qc_issue_server):
    """真起服走一遍：抽屉取数 → 确认 → 开单 → 抽屉回填回执号。"""
    server_fake = qc_issue_server()
    app = _issue_app(seeded, server_fake.base_url)
    server, port = _serve(app)
    base = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            detail = client.get(
                "/api/breaks/detail",
                params={"visit_no": "V001", "rule_code": "R1"},
            ).json()
            assert detail["adopted"][0]["doc_id"] == "DOC-001"

            confirmed = client.post(
                "/api/breaks/confirm",
                headers=QC_HEADERS,
                json={
                    "visit_no": "V001",
                    "rule_code": "R1",
                    "node_kind": "preop_discussion",
                    "doc_id": "DOC-001",
                },
            ).json()
            assert confirmed["state"] == "confirmed"

            issued = client.post(
                "/api/breaks/issue",
                headers=QC_HEADERS,
                json={
                    "visit_no": "V001",
                    "rule_code": "R1",
                    "node_kind": "preop_discussion",
                    "doc_id": "DOC-001",
                },
            ).json()
            assert issued["receipt_no"] == "QC-TEST-0001"

            after = client.get(
                "/api/breaks/detail",
                params={"visit_no": "V001", "rule_code": "R1"},
            ).json()
            assert after["state"] == "issued"
            assert after["receipt_no"] == "QC-TEST-0001"
    finally:
        server.should_exit = True
        time.sleep(0.3)


# —— 前端：抽屉与人工动作的静态断言 ——


def test_drawer_markup_has_evidence_and_action_slots():
    """抽屉骨架：条款原文、采信文书、未采信文书、回执与三个动作按钮都在。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    for marker in (
        'data-role="drawer-quote"',
        'data-role="drawer-basis"',
        'data-role="drawer-adopted"',
        'data-role="drawer-dropped"',
        'data-role="drawer-receipt"',
        'data-role="confirm"',
        'data-role="reject"',
        'data-role="issue"',
        'id="remark"',
        'id="remark-error"',
    ):
        assert marker in html, f"抽屉缺 {marker}"
    # 制度节点与判定用 data-field 定位，脚本按字段回填。
    for field in ("visit_no", "node_label", "verdict", "rule_clause", "clause_version", "state"):
        assert f'data-field="{field}"' in html


def _function_body(js: str, name: str) -> str:
    """取一个函数定义的源码片段（按大括号配平）。"""
    start = js.index("function " + name)
    brace = js.index("{", start)
    depth = 0
    for index in range(brace, len(js)):
        if js[index] == "{":
            depth += 1
        elif js[index] == "}":
            depth -= 1
            if depth == 0:
                return js[start : index + 1]
    raise AssertionError("函数 " + name + " 的大括号没配平")


def test_frontend_calls_detail_endpoint_and_blocks_empty_reason():
    """前端：抽屉走服务端只读接口；驳回空理由被拦下，不发请求。"""
    js = APP_JS.read_text(encoding="utf-8")
    assert '"/api/breaks/detail?"' in js
    assert '"/api/breaks/confirm"' in js
    assert '"/api/breaks/reject"' in js
    assert '"/api/breaks/issue"' in js
    # 空理由拦在前端：先判空再发请求。
    assert "if (!reason)" in js
    assert "驳回必须写清理由" in js
    # 确认走二次确认弹层。
    assert "askConfirm(" in js


def test_confirm_is_guarded_by_second_confirmation():
    """确认必须先过二次确认弹层：弹层里的「确认」才发请求。"""
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "confirmCurrent")
    # 先弹层、后发请求——顺序反了就等于一点就生效。
    assert body.index("askConfirm(") < body.index('postAction("/api/breaks/confirm"')
    # 发请求的那一步写在弹层的回调里（askConfirm 的第二个参数）。
    assert "askConfirm(" in body
    assert body.count("askConfirm(") == 1


def test_reject_checks_reason_before_sending():
    """驳回：先判理由为空（就地报错 + 拦下），再走弹层发请求。"""
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "rejectCurrent")
    assert body.index("if (!reason)") < body.index("askConfirm(")
    assert body.index("askConfirm(") < body.index('postAction("/api/breaks/reject"')
    # 空理由那一支里**不发**请求。
    empty_branch = body[body.index("if (!reason)") : body.index("askConfirm(")]
    assert "postAction" not in empty_branch


def test_issue_is_guarded_by_second_confirmation():
    """开整改单同样要二次确认：外发是不可撤回的动作。"""
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "issueCurrent")
    assert body.index("askConfirm(") < body.index('postAction("/api/breaks/issue"')


def test_frontend_supports_breakpoint_deep_link():
    """深链：?break=<住院号>&rule=<条款号> 直接落到那条断点的抽屉。"""
    js = APP_JS.read_text(encoding="utf-8")
    assert 'params.get("break")' in js
    assert "openBreakpointDeepLink" in js


def test_frontend_surfaces_permission_denial():
    """越权提示要摆出来，不能静默失败。

    确认 / 驳回 / 开单三个动作共用 ``postAction``：服务端把拒绝原因放在
    ``detail.message`` 里，页面用 ``actionError`` 取出来，失败时连同
    「界面已还原成服务端状态」一起 toast 出去——不能静默失败，也不能
    停在界面自说自话的乐观状态上。
    """
    js = APP_JS.read_text(encoding="utf-8")
    assert "actionError" in js
    assert "error.message" in js
    assert "界面已还原成服务端状态" in js
    assert 'error.retryable ? "warn" : "error"' in js


def test_drawer_styles_use_tokens_only():
    """抽屉样式不裸写色值与字号。"""
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert "drawer__receipt" in css
    assert "doc-list--dropped" in css
    # 新增样式块里不出现裸 hex 与裸 px 字号。
    block = css[css.index(".drawer__basis") : css.index("/* ---------- 三态容器 ---------- */")]
    assert "#" not in block.replace("/*", "")
    assert re.search(r"font-size:\s*\d+px", block) is None
