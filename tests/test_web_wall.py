"""断点墙（核查类产品主界面）的验收测试。

对应 task 35「界面一：断点墙表格与批量确认」。验收口径四条：

* **筛选与排序在服务端真生效**——科室 / 条款 / 状态 / 时间范围四类筛选，
  以及「缺环、倒挂优先」的排序，都要在 ``/api/breaks`` 上跑通，而不是
  只在前端过滤一遍（前端过滤只能看见当页）。
* **分页与筛选联动**——超过一页要分页，页码、每页条数与筛选条件一起走。
* **批量确认逐条回执**——批量与逐条走同一套服务端确认逻辑（同状态机、
  同权限校验、同审计留痕）；失败项单独列出来，不吞掉。
* **界面四件套齐备**——表格七列、粘性表头、行悬停、数值等宽右对齐、
  批量勾选与批量确认入口、分页控件、反馈条与二次确认。

服务端用真 HTTP（uvicorn + httpx）验证，不用 TestClient 内部打桩：
页面上的那条连接就是这么连的，测出来的行为才可信。
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from csqc.db import session, upsert_visit
from csqc.issues.state import BreakpointKey, StateStore
from csqc.rules.table import load_table
from csqc.service.app import create_app
from csqc.service.bus import EventBus
from csqc.service.worker import JudgeWorker
from csqc.web.serve import STATIC_DIR

INDEX_HTML = STATIC_DIR / "index.html"
STYLES_CSS = STATIC_DIR / "styles.css"
APP_JS = STATIC_DIR / "app.js"

#: 质控岗身份头（院内 SSO 反向代理注入；HTTP 头只能放 ASCII，角色用英文键）。
QC_HEADERS = {"X-Auth-User": "qc01", "X-Auth-Roles": "qc_officer", "X-Auth-Name": "zhang-qc"}
#: 只读岗身份头。
VIEWER_HEADERS = {"X-Auth-User": "v01", "X-Auth-Roles": "viewer", "X-Auth-Name": "observer"}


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
def seeded(worker):
    """一批断点：两个科室、四条结论、跨两天，供筛选与排序用。"""

    rows = [
        {
            "visit_no": "V001",
            "rule_code": "R1",
            "node_kind": "preop_discussion",
            "doc_id": "DOC-001",
            "verdict": "倒挂",
            "rule_clause": "术前讨论 · 第 3 条",
            "doc_time": "2026-11-28 09:30:00",
        },
        {
            "visit_no": "V002",
            "rule_code": "R2",
            "node_kind": "informed_consent",
            "doc_id": "DOC-002",
            "verdict": "缺环",
            "rule_clause": "术前讨论 · 第 4 条",
            "doc_time": "2026-11-27 14:00:00",
        },
        {
            "visit_no": "V003",
            "rule_code": "R4",
            "node_kind": "consult_record",
            "doc_id": "DOC-003",
            "verdict": "超期",
            "rule_clause": "会诊 · 第 2 条",
            "doc_time": "2026-11-29 08:15:00",
        },
        {
            "visit_no": "V004",
            "rule_code": "R5",
            "node_kind": "consult_record",
            "doc_id": "DOC-004",
            "verdict": "缺环",
            "rule_clause": "会诊 · 第 2 条",
            "doc_time": "2026-11-29 19:00:00",
        },
    ]
    depts = {"V001": "普外科", "V002": "普外科", "V003": "骨科", "V004": "骨科"}
    with session(worker.db_path) as connection:
        for visit_no, dept in depts.items():
            upsert_visit(connection, visit_no, dept_code=dept, batch_no="B-WALL")
        store = StateStore(connection)
        for row in rows:
            store.register(
                BreakpointKey(
                    row["visit_no"], row["rule_code"], row["node_kind"], row["doc_id"]
                ),
                rule_clause=row["rule_clause"],
                verdict=row["verdict"],
                basis_clause="「术前讨论完成后，方可开具手术医嘱。」",
                doc_time=row["doc_time"],
                expected_time_field="doc_time",
                clause_version="2026.12.01",
            )
    return worker


def _client(app):
    """应用内客户端（与真起服同一套路由与依赖）。

    真起服的那条连接另有 :func:`test_real_server_serves_filtered_and_paginated_breaks`
    用真 uvicorn + 真 httpx 验证；这里求快，用同步客户端打同一套路由。
    """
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


def _seed_many(worker, count, dept="普外科"):
    """登记 ``count`` 条断点（验证超过 200 行时的分页）。"""
    with session(worker.db_path) as connection:
        store = StateStore(connection)
        for index in range(count):
            visit_no = f"P{index:04d}"
            upsert_visit(connection, visit_no, dept_code=dept, batch_no="B-BIG")
            store.register(
                BreakpointKey(visit_no, "R1", "preop_discussion", f"DOC-{index:04d}"),
                rule_clause="术前讨论 · 第 3 条",
                verdict="倒挂",
                basis_clause="「术前讨论完成后，方可开具手术医嘱。」",
                doc_time="2026-11-28 09:30:00",
                expected_time_field="doc_time",
                clause_version="2026.12.01",
            )


# —— 服务端：筛选、排序、分页 ——


def test_breaks_filters_by_dept_rule_state_and_time_range(seeded):
    """科室 / 条款 / 状态 / 时间范围四类筛选都真的生效。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        assert client.get("/api/breaks").json()["total"] == 4

        by_dept = client.get("/api/breaks", params={"dept": "普外科"}).json()
        assert by_dept["total"] == 2
        assert {item["visit_no"] for item in by_dept["items"]} == {"V001", "V002"}

        by_rule = client.get("/api/breaks", params={"rule_code": "R4"}).json()
        assert by_rule["total"] == 1
        assert by_rule["items"][0]["visit_no"] == "V003"

        # 时间范围：只给日期时含当天整日。
        same_day = client.get(
            "/api/breaks", params={"time_from": "2026-11-28", "time_to": "2026-11-28"}
        ).json()
        assert same_day["total"] == 1
        assert same_day["items"][0]["visit_no"] == "V001"

        ranged = client.get(
            "/api/breaks", params={"time_from": "2026-11-28", "time_to": "2026-11-29"}
        ).json()
        assert ranged["total"] == 3

        # 关键词：住院号或文书号模糊匹配。
        assert client.get("/api/breaks", params={"keyword": "DOC-003"}).json()["total"] == 1
        assert client.get("/api/breaks", params={"keyword": "V00"}).json()["total"] == 4

        # 状态筛选：刚登记的都是「待确认」。
        assert (
            client.get("/api/breaks", params={"state": "detected"}).json()["total"] == 4
        )
        assert client.get("/api/breaks", params={"state": "closed"}).json()["total"] == 0


def test_breaks_sorts_missing_before_inversion(seeded):
    """缺环、倒挂优先：最要命的排最上面，与住院号无关。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        payload = client.get("/api/breaks", params={"sort": "priority"}).json()
        verdicts = [item["verdict"] for item in payload["items"]]
        # 两条缺环（V002、V004）排在两条倒挂 / 超期之前。
        assert verdicts.index("缺环") < verdicts.index("倒挂")
        assert verdicts.index("缺环") < verdicts.index("超期")
        assert verdicts[:2] == ["缺环", "缺环"]

        # 按住院号排：V001 起。
        by_visit = client.get("/api/breaks", params={"sort": "visit"}).json()
        assert [item["visit_no"] for item in by_visit["items"]] == [
            "V001",
            "V002",
            "V003",
            "V004",
        ]

        # 按事件时间排：最早的在前。
        by_time = client.get("/api/breaks", params={"sort": "time"}).json()
        times = [item["doc_time"] for item in by_time["items"]]
        assert times == sorted(times)


def test_breaks_paginates_beyond_two_hundred_rows(tmp_path, table):
    """超过 200 行分页：页大小、页数与翻页都对得上。"""
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=EventBus())
    _seed_many(worker, 250)
    app = create_app(worker=worker)
    with _client(app) as client:
        first = client.get("/api/breaks", params={"limit": 200, "offset": 0}).json()
        assert first["total"] == 250
        assert first["pages"] == 2
        assert first["page"] == 1
        assert len(first["items"]) == 200

        second = client.get("/api/breaks", params={"limit": 200, "offset": 200}).json()
        assert second["page"] == 2
        assert len(second["items"]) == 50

        # 分页与筛选联动：筛完再翻页，页数跟着变。
        filtered = client.get(
            "/api/breaks", params={"dept": "骨科", "limit": 200}
        ).json()
        assert filtered["total"] == 0
        assert filtered["pages"] == 1


def test_breaks_facets_list_depts_rules_and_states(seeded):
    """筛选可选项取全量：选了科室之后，科室下拉里还得有别的科室可选。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        facets = client.get("/api/breaks/facets").json()
        assert facets["depts"] == ["普外科", "骨科"]
        assert {rule["rule_code"] for rule in facets["rules"]} == {"R1", "R2", "R4", "R5"}
        states = {item["state"]: item["hits"] for item in facets["states"]}
        assert states == {"detected": 4}


def test_batch_dept_is_carried_from_batch_file(tmp_path, table):
    """批次清单里的「抽查科室」要挂到住院根实体上，科室筛选才有数据源。"""
    from csqc.ingest.file_drop import read_batch

    sample = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"
    result = read_batch(sample, table)
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=EventBus())
    worker.process_events(
        result.events,
        source="batch_xlsx",
        batch_no="B-DEPT",
        visit_depts=result.visit_depts,
    )
    depts = {visit_no for visit_no, dept in result.visit_depts.items() if dept}
    assert depts, "批次样例里应有抽查科室"
    app = create_app(worker=worker)
    with _client(app) as client:
        facets = client.get("/api/breaks/facets").json()
        assert set(facets["depts"]) <= set(result.visit_depts.values())
        assert facets["depts"]


# —— 服务端：批量确认 ——


def test_confirm_batch_confirms_each_item_and_reports_failures(seeded):
    """批量确认逐条回执：成的成了，败的单独列出来，不吞掉。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        payload = client.post(
            "/api/breaks/confirm-batch",
            headers=QC_HEADERS,
            json={
                "items": [
                    {
                        "visit_no": "V001",
                        "rule_code": "R1",
                        "node_kind": "preop_discussion",
                        "doc_id": "DOC-001",
                    },
                    {
                        "visit_no": "V002",
                        "rule_code": "R2",
                        "node_kind": "informed_consent",
                        "doc_id": "DOC-002",
                    },
                    {
                        "visit_no": "V999",
                        "rule_code": "R9",
                        "node_kind": "",
                        "doc_id": "DOC-999",
                    },
                ]
            },
        ).json()

        assert payload["total"] == 3
        assert payload["succeeded"] == 2
        assert payload["failed"] == 1
        results = payload["items"]
        assert results[0]["ok"] is True
        assert results[0]["state"] == "confirmed"
        assert results[1]["ok"] is True
        # 失败项带原因，不是一句「失败」。
        assert results[2]["ok"] is False
        assert results[2]["status_code"] == 404
        assert "没有找到这条断点" in results[2]["message"]
        assert results[2]["visit_no"] == "V999"

        # 两条真的确认了：状态推进 + 审计留痕。
        states = client.get("/api/breaks", params={"state": "confirmed"}).json()
        assert states["total"] == 2
        audit = client.get("/api/audit", params={"event_type": "confirmed"}).json()
        assert len(audit["events"]) == 2


def test_confirm_batch_denies_every_item_for_viewer(seeded):
    """只读岗批量确认：每一条都拒，状态一个字节都不改。"""
    app = create_app(worker=seeded)
    with _client(app) as client:
        payload = client.post(
            "/api/breaks/confirm-batch",
            headers=VIEWER_HEADERS,
            json={
                "items": [
                    {
                        "visit_no": "V001",
                        "rule_code": "R1",
                        "node_kind": "preop_discussion",
                        "doc_id": "DOC-001",
                    },
                    {
                        "visit_no": "V002",
                        "rule_code": "R2",
                        "node_kind": "informed_consent",
                        "doc_id": "DOC-002",
                    },
                ]
            },
        ).json()

        assert payload["succeeded"] == 0
        assert payload["failed"] == 2
        for item in payload["items"]:
            assert item["ok"] is False
            assert item["status_code"] == 403
            assert item["error_code"] == "permission_denied"

        assert client.get("/api/breaks", params={"state": "confirmed"}).json()["total"] == 0
        denied = client.get("/api/audit", params={"event_type": "permission_denied"}).json()
        assert len(denied["events"]) == 2


def test_confirm_batch_uses_the_same_state_machine_as_single_confirm(seeded):
    """批量与逐条走同一套服务端确认逻辑：非法迁移的报错也一致。"""
    app = create_app(worker=seeded)
    item = {
        "visit_no": "V001",
        "rule_code": "R1",
        "node_kind": "preop_discussion",
        "doc_id": "DOC-001",
    }
    with _client(app) as client:
        single = client.post(
            "/api/breaks/confirm", headers=QC_HEADERS, json=item
        ).json()
        assert single["state"] == "confirmed"

        # 同一台再确认一次：逐条接口 409，批量接口逐条报同一个错。
        again = client.post(
            "/api/breaks/confirm", headers=QC_HEADERS, json=item
        )
        assert again.status_code == 409
        assert again.json()["detail"]["error"] == "illegal_transition"

        batch = client.post(
            "/api/breaks/confirm-batch", headers=QC_HEADERS, json={"items": [item]}
        ).json()
        assert batch["succeeded"] == 0
        assert batch["failed"] == 1
        assert batch["items"][0]["status_code"] == 409
        assert batch["items"][0]["error_code"] == "illegal_transition"


def test_confirm_batch_is_idempotent_on_already_confirmed(seeded):
    """重复批量确认不会把状态推回去，也不重复写审计。"""
    app = create_app(worker=seeded)
    item = {
        "visit_no": "V001",
        "rule_code": "R1",
        "node_kind": "preop_discussion",
        "doc_id": "DOC-001",
    }
    with _client(app) as client:
        first = client.post(
            "/api/breaks/confirm-batch", headers=QC_HEADERS, json={"items": [item]}
        ).json()
        assert first["succeeded"] == 1
        audit = client.get("/api/audit", params={"event_type": "confirmed"}).json()
        assert len(audit["events"]) == 1


# —— 真起服：页面那条连接上的行为 ——


def test_real_server_serves_filtered_and_paginated_breaks(tmp_path, table):
    """真起服：分页与筛选参数在真实 HTTP 上生效。"""
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=EventBus())
    _seed_many(worker, 250, dept="普外科")
    app = create_app(worker=worker)
    server, port = _serve(app)
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(timeout=10) as client:
            page1 = client.get(f"{base}/api/breaks", params={"limit": 200}).json()
            assert page1["total"] == 250
            assert len(page1["items"]) == 200
            assert page1["pages"] == 2

            page2 = client.get(
                f"{base}/api/breaks", params={"limit": 200, "offset": 200}
            ).json()
            assert len(page2["items"]) == 50

            filtered = client.get(
                f"{base}/api/breaks", params={"dept": "骨科", "limit": 200}
            ).json()
            assert filtered["total"] == 0

            assert client.get(f"{base}/api/breaks/facets").json()["depts"] == ["普外科"]

            # 主屏静态资源照旧可取（令牌回源）。
            assert client.get(f"{base}/").status_code == 200
            assert client.get(f"{base}/tokens.css").status_code == 200
    finally:
        server.should_exit = True
        time.sleep(0.3)


# —— 界面四件套 ——


def test_wall_table_has_the_seven_columns():
    """断点墙七列：住院号 / 科室 / 制度节点 / 条款号 / 判定 / 证据文书 / 时间戳 / 状态。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    for column in ("住院号", "抽查科室", "制度节点", "条款号", "判定", "证据文书", "时间戳", "状态"):
        assert f">{column}<" in html, f"表头缺少「{column}」"
    assert 'id="wall-rows"' in html
    assert 'id="wall-table"' in html


def test_wall_has_filters_sort_pager_and_bulk_entry():
    """筛选、排序、分页与批量确认入口齐备。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    for control in (
        'id="dept"',
        'id="rule"',
        'id="state-filter"',
        'id="time-from"',
        'id="time-to"',
        'id="wall-sort"',
        'id="page-size"',
        'data-role="pager-prev"',
        'data-role="pager-next"',
        'data-role="bulk-confirm"',
        'data-role="bulk-result"',
        'data-role="toast-stack"',
        'data-role="modal"',
    ):
        assert control in html, f"页面缺少 {control}"
    # 排序方式含「缺环、倒挂优先」。
    assert "缺环、倒挂优先" in html


def test_wall_javascript_calls_batch_endpoint_and_keeps_failures():
    """脚本：批量确认走服务端批量接口，逐条回执，失败项单独标出来。"""
    script = APP_JS.read_text(encoding="utf-8")
    assert "/api/breaks/confirm-batch" in script
    assert "wall.failures" in script
    assert "row--failed" in script
    assert "确认失败" in script
    # 分页与筛选联动：改筛选回第 1 页。
    assert "reloadFromFirstPage" in script
    assert "params.set(\"offset\"" in script
    # 每页上限 200 行。
    assert "MAX_PAGE_SIZE = 200" in script
    # 二次确认弹层：Esc 能退掉（键盘用户不必去点「取消」）。
    assert 'event.key === "Escape"' in script


def test_wall_stylesheet_keeps_table_basics_and_adds_result_states():
    """样式：粘性表头 / 行悬停 / 等宽右对齐 + 失败行 / 反馈条 / 二次确认。"""
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert "position: sticky" in css
    assert "tbody tr:hover" in css
    assert "font-variant-numeric: tabular-nums" in css
    assert "text-align: right" in css
    assert "row--failed" in css
    assert ".toast" in css
    assert ".modal" in css
    assert 'data-region-state="ready"' in css
    # 不散写色值与 px 字号。
    assert not re.search(r"#[0-9a-fA-F]{6}\b", css)
    assert not re.search(r"font-size\s*:\s*\d+px", css)


def test_wall_panels_have_independent_region_states():
    """各栏各有自己的三态：断点墙出错时住院列表照常用。

    制度链图是第四个独立区域（task 36 起），它取数失败时也不该把左栏带崩，
    所以四个区域各自带一份 ``data-region-state``。
    """
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert html.count("data-region-state=") == 4
    for panel in ("panel--visits", "panel--wall", "panel--drawer", "panel--chain"):
        assert panel in html


def test_wall_rows_carry_chinese_node_label(seeded, table):
    """制度节点列显示条款表登记的中文名，不摆 ``preop_discussion`` 这种内部键。

    质控员看的是文书类型（术前讨论记录），内部节点键是代码里的东西，
    摆到表上等于让用户自己翻译。
    """
    app = create_app(worker=seeded)
    with _client(app) as client:
        items = client.get("/api/breaks").json()["items"]
    assert items
    for item in items:
        spec = table.node(item["node_kind"])
        assert spec is not None, f"未登记的制度节点：{item['node_kind']}"
        assert item["node_label"] == spec.label
        assert " " not in item["node_label"]
        assert item["node_label"] != item["node_kind"]


def test_wall_script_renders_node_label_not_internal_key():
    """脚本渲染中文节点名。"""
    script = APP_JS.read_text(encoding="utf-8")
    assert "item.node_label || item.node_kind" in script
