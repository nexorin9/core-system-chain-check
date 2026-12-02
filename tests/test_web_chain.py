"""制度链自绘 SVG（界面二）的验收测试。

对应 task 36「界面二：制度链自绘 SVG（时序轴 + 依赖边 + 倒挂箭头 + 聚焦）」。
验收口径四条：

* **链图数据不是另画的一套**——顶点与依赖边来自建图模块（:mod:`csqc.graph.builder`）
  建的图，倒挂与缺环来自判定内核**已经落库**的结论，页面不重新判定；
* **倒挂标得出来**——告警色、反向箭头、依据原文，三样都在；
* **缺环看得见**——虚线占位标「未发生」，且连着上下游那一环；
* **页面画出来的节点数与依赖边数跟后端一致**——真浏览器渲染后数 DOM。

最后一条用真 Chrome（headless）跑：起真的 uvicorn 服务，让页面真去取数、
真去画，再把渲染后的 DOM 数一遍，和接口返回的条数逐个对上。没有 Chrome 的
环境跳过这一条，其余照跑。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
import uvicorn

from csqc.db import session, upsert_visit
from csqc.ingest.file_drop import read_batch
from csqc.issues.state import BreakpointKey, StateStore
from csqc.rules.table import load_table
from csqc.service.app import create_app
from csqc.service.bus import EventBus
from csqc.service.worker import JudgeWorker
from csqc.web.serve import STATIC_DIR

CHAIN_JS = STATIC_DIR / "chain.js"
INDEX_HTML = STATIC_DIR / "index.html"
STYLES_CSS = STATIC_DIR / "styles.css"
SAMPLE = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"

#: 被核查的住院号（批次样例里的倒挂那一例）。
VISIT_NO = "123456"

#: 缺环那一例：知情同意书没写（条款 R3 声明术前讨论 → 知情同意）。
MISSING_NODE_KIND = "informed_consent"

#: 本机 Chrome（headless）。没有就跳过真浏览器那一条。
CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
)


def _chrome_path() -> str:
    """找本机的 Chrome；找不到返回空串。"""
    for candidate in CHROME_CANDIDATES:
        if candidate and Path(candidate).exists():
            return candidate
    return ""


# —— 夹具 ——


@pytest.fixture()
def table():
    """条款表。"""
    return load_table(None)


@pytest.fixture()
def chain_worker(tmp_path, table):
    """判定 worker：批次样例真判一遍，再补一条缺环结论。

    样例里住院 ``123456`` 有术前讨论与手术医嘱，且时间写反了（R1 倒挂）；
    另外手工登记一条「知情同意书未发生」，用来验证缺环占位节点。
    """
    result = read_batch(SAMPLE, table)
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=EventBus())
    worker.process_events(
        result.events,
        source="batch_xlsx",
        batch_no="B-CHAIN",
        visit_depts=result.visit_depts,
    )
    with session(worker.db_path) as connection:
        upsert_visit(connection, VISIT_NO, dept_code="普外科", batch_no="B-CHAIN")
        StateStore(connection).register(
            BreakpointKey(VISIT_NO, "R3", MISSING_NODE_KIND, ""),
            rule_clause="八、术前讨论制度 · 第 4 条",
            verdict="缺环",
            basis_clause="「知情同意书应当术前签署。」",
            doc_time="",
            expected_time_field="doc_time",
            clause_version="2026.12.01",
        )
    return worker


@pytest.fixture()
def chain_client(chain_worker):
    """应用内客户端（与真起服同一套路由与依赖）。"""
    from fastapi.testclient import TestClient

    app = create_app(worker=chain_worker)
    with TestClient(app) as client:
        yield client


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


@pytest.fixture()
def focus_worker(tmp_path, table):
    """带一条**无关制度链**的住院。

    聚焦验证要的是「聚焦手术链时，会诊链那些节点降透明度」——同一次住院里
    还得有另一条链的节点，才谈得上「其余」。
    """
    from csqc.models import VisitDocEvent

    result = read_batch(SAMPLE, table)
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=EventBus())
    events = list(result.events) + [
        VisitDocEvent(
            visit_no=VISIT_NO,
            doc_id="DOC-CONSULT-1",
            node_kind="consult_request",
            event_time=datetime(2026, 11, 28, 10, 0, 0),
            staff_code="S003",
            template_code="CONSULT_REQUEST",
            amend_flag=False,
            source_ref="batch:DOC-CONSULT-1",
        )
    ]
    worker.process_events(
        events,
        source="batch_xlsx",
        batch_no="B-CHAIN",
        visit_depts=result.visit_depts,
    )
    return worker


# —— 服务端：链图数据 ——


def test_chain_payload_nodes_and_edges_match_graph_builder(chain_worker):
    """链图的顶点与依赖边就是建图模块建出来的那张图（外加缺环占位）。"""
    from csqc.graph.builder import build_visit_graph
    from csqc.graph.placement import PlacementEngine, place_events

    payload = chain_worker.list_chain(VISIT_NO)

    # 独立复算一遍建图结果，与接口给的条数逐个对上。
    with session(chain_worker.db_path) as connection:
        rows = connection.execute(
            """
            SELECT visit_no, doc_id, node_kind, event_time, staff_code,
                   template_code, amend_flag, source_ref
              FROM doc_events WHERE visit_no = ?
            """,
            (VISIT_NO,),
        ).fetchall()
    assert rows, "批次样例里应有这次住院的文书事件"

    from csqc.models import VisitDocEvent
    from csqc.ingest.normalize import parse_event_time

    events = []
    for row in rows:
        events.append(
            VisitDocEvent(
                visit_no=str(row["visit_no"]),
                doc_id=str(row["doc_id"]),
                node_kind=str(row["node_kind"]),
                event_time=parse_event_time(str(row["event_time"])),
                staff_code=str(row["staff_code"]),
                template_code=str(row["template_code"]),
                amend_flag=bool(row["amend_flag"]),
                source_ref=str(row["source_ref"]),
            )
        )
    table = chain_worker.table
    engine = PlacementEngine(table=table)
    graph = build_visit_graph(
        table,
        events,
        visit_no=VISIT_NO,
        placements=place_events(events, table, engine=engine),
        engine=engine,
    )
    instance_nodes = [node for node in graph.nodes if not node.is_root]
    instance_edges = len(graph.edges)

    missing_nodes = [
        node for node in payload["nodes"] if node["state"] == "missing"
    ]
    missing_links = [
        edge for edge in payload["edges"] if edge.get("missing_link")
    ]

    assert payload["counts"]["nodes"] == len(instance_nodes) + len(missing_nodes)
    assert payload["counts"]["edges"] == instance_edges + len(missing_links)
    assert payload["counts"]["missing"] == len(missing_nodes) == 1
    assert payload["counts"]["inverted"] == 1

    # 顶点 id 唯一，边两端都指得到。
    node_ids = [node["id"] for node in payload["nodes"]]
    assert len(node_ids) == len(set(node_ids))
    for edge in payload["edges"]:
        assert edge["source"] in node_ids
        assert edge["target"] in node_ids


def test_chain_endpoint_returns_axis_chains_and_counts(chain_client):
    """接口给全：时间轴、制度链分层、计数。"""
    response = chain_client.get(f"/api/chain/{VISIT_NO}")
    assert response.status_code == 200
    payload = response.json()

    assert payload["visit_no"] == VISIT_NO
    assert payload["clause_version"] == chain_client.get("/api/health").json()[
        "clause_version"
    ]
    assert payload["axis"]["min"] < payload["axis"]["max"]
    assert payload["axis"]["ticks"], "时间轴要给刻度"
    assert payload["chains"], "制度链分层要给出来"
    assert payload["chains"][0]["name"] == "手术链"
    assert payload["counts"]["nodes"] == len(payload["nodes"])
    assert payload["counts"]["edges"] == len(payload["edges"])

    # 住院不存在时给空图，不报错。
    empty = chain_client.get("/api/chain/NOPE").json()
    assert empty["nodes"] == []
    assert empty["counts"]["nodes"] == 0


def test_chain_marks_inverted_edge_with_basis(chain_client):
    """倒挂的边：告警标记 + 依据原文 + 条款号。"""
    payload = chain_client.get(f"/api/chain/{VISIT_NO}").json()
    inverted = [edge for edge in payload["edges"] if edge["inverted"]]
    assert len(inverted) == 1
    edge = inverted[0]
    assert edge["rule_codes"] == ["R1"]
    assert edge["verdict"] == "倒挂"
    assert "术前讨论" in edge["basis_clause"]

    # 倒挂的那一侧节点时间确实晚于另一侧——页面箭头的方向由此而来。
    by_id = {node["id"]: node for node in payload["nodes"]}
    source = by_id[edge["source"]]
    target = by_id[edge["target"]]
    assert source["event_time"] > target["event_time"]


def test_chain_renders_missing_node_as_dashed_placeholder(chain_client):
    """缺环：虚线占位 + 「未发生」，并连着上游那一环。"""
    payload = chain_client.get(f"/api/chain/{VISIT_NO}").json()
    missing = [node for node in payload["nodes"] if node["state"] == "missing"]
    assert len(missing) == 1
    node = missing[0]
    assert node["node_kind"] == MISSING_NODE_KIND
    assert node["state_label"] == "未发生"
    assert node["doc_id"] == ""
    assert node["chain"] == "手术链"

    links = [
        edge
        for edge in payload["edges"]
        if edge.get("missing_link")
        and (edge["source"] == node["id"] or edge["target"] == node["id"])
    ]
    assert links, "缺环占位要连着上下游，否则看不出缺在哪一步"
    assert "R3" in links[0]["rule_codes"]


def test_chain_marks_amended_and_uncertain_nodes(chain_client):
    """补记只标记、归位不确定也标出来——两者都不是违规，不该画成断点色。"""
    payload = chain_client.get(f"/api/chain/{VISIT_NO}").json()
    states = {node["state"] for node in payload["nodes"]}
    assert "happened" in states
    for node in payload["nodes"]:
        if node["state"] == "amended":
            assert node["state_label"].startswith("补记")
        if node["state"] == "uncertain":
            assert node["state_label"] == "归位不确定"


# —— 前端：静态资源与交互接线 ——


def test_chain_assets_wire_zoom_pan_focus_and_states():
    """链图这一屏的四件套齐备：缩放、平移、聚焦、三态。"""
    js = CHAIN_JS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    # —— 缩放与平移 ——
    assert re.search(r'addEventListener\(\s*"wheel"', js)
    assert "passive: false" in js
    assert "zoomAt" in js and "ZOOM_STEP" in js
    assert re.search(r'addEventListener\(\s*"pointerdown"', js)
    assert re.search(r'addEventListener\(\s*"pointermove"', js)
    assert "is-panning" in js
    assert "MIN_ZOOM" in js and "MAX_ZOOM" in js

    # —— 聚焦 ——
    assert "relatedNodes" in js
    assert "applyFocus" in js
    assert "is-focused" in js and "is-dimmed" in js

    # —— 倒挂与缺环的画法 ——
    assert "chain-edge--inverted" in js
    assert "chain-node--" in js
    assert "未发生" in js
    assert "倒挂" in js

    # —— 三态与入口 ——
    assert 'id="chain-svg"' in html
    assert 'data-role="chain-open"' in html
    assert 'data-role="chain-zoom-in"' in html
    assert 'data-role="chain-zoom-out"' in html
    assert 'data-role="chain-reset"' in html
    assert 'data-role="chain-close"' in html
    assert 'data-role="chain-focus"' in html
    assert 'class="region region--ready"' in html
    assert 'class="region region--loading"' in html
    assert 'class="region region--empty"' in html
    assert 'class="region region--error"' in html
    assert "<script src=\"chain.js\" defer></script>" in html

    # —— 样式走令牌，不散写色值 ——
    assert ".chain-node__box" in css
    assert ".chain-edge--inverted" in css
    assert ".chain-node--missing" in css
    assert "var(--color-chain-edge)" in css
    assert not re.search(r"#[0-9a-fA-F]{6}", css)


def test_chain_node_is_keyboard_reachable():
    """节点可聚焦、可用键盘触发聚焦——不是只能拿鼠标点。"""
    js = CHAIN_JS.read_text(encoding="utf-8")
    assert 'tabindex: "0"' in js
    assert 'role: "button"' in js
    assert 'event.key !== "Enter"' in js
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert ".chain-node:focus-visible" in css


# —— 真浏览器：渲染出来的条数与后端一致 ——


def test_browser_renders_same_node_and_edge_counts(chain_worker):
    """真浏览器渲染后，DOM 里的节点数与依赖边数 == 接口返回的条数。

    起真的 uvicorn 服务，用 headless Chrome 真打开页面（页面自己去取数、
    真去画），把渲染后的 DOM 数一遍。
    """
    chrome = _chrome_path()
    if not chrome:
        pytest.skip("本机没有 Chrome，跳过真浏览器渲染核对")

    app = create_app(worker=chain_worker)
    server, port = _serve(app)
    try:
        import httpx

        expected = httpx.get(
            f"http://127.0.0.1:{port}/api/chain/{VISIT_NO}", timeout=10
        ).json()
        with __import__("tempfile").TemporaryDirectory() as profile:
            result = subprocess.run(
                [
                    chrome,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    f"--user-data-dir={profile}",
                    "--dump-dom",
                    "--virtual-time-budget=6000",
                    f"http://127.0.0.1:{port}/?chain={VISIT_NO}&live=off",
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
        dom = result.stdout
        assert 'id="chain-svg"' in dom, "页面没有渲染出链图画布"

        rendered_nodes = len(re.findall(r'<g class="chain-node ', dom))
        rendered_edges = len(re.findall(r'<path class="chain-edge[ "]', dom))
        assert rendered_nodes == len(expected["nodes"])
        assert rendered_edges == len(expected["edges"])

        # 画布上自报的条数也要一致（页面自己记的账）。
        declared = re.search(r'data-nodes="(\d+)" data-edges="(\d+)"', dom)
        assert declared is not None
        assert int(declared.group(1)) == len(expected["nodes"])
        assert int(declared.group(2)) == len(expected["edges"])

        # 倒挂那条边在 DOM 上带着告警类名。
        assert "chain-edge--inverted" in dom
        # 缺环占位在 DOM 上是虚线那一类。
        assert "chain-node--missing" in dom
    finally:
        server.should_exit = True
        time.sleep(0.3)


def test_browser_focus_highlights_upstream_and_downstream(focus_worker):
    """真浏览器里点节点：它的上下游高亮，其余降透明度。

    用 ``?chain=…&focus=<节点 id>`` 直接落到那一环（页面支持这个深链），
    再看渲染后的 DOM：被聚焦的节点带 ``is-focused``，无关的节点带
    ``is-dimmed``。
    """
    chrome = _chrome_path()
    if not chrome:
        pytest.skip("本机没有 Chrome，跳过真浏览器聚焦核对")

    app = create_app(worker=focus_worker)
    server, port = _serve(app)
    try:
        import httpx

        payload = httpx.get(
            f"http://127.0.0.1:{port}/api/chain/{VISIT_NO}", timeout=10
        ).json()
        # 聚焦术前讨论记录那一节点：它与手术医嘱之间有一条倒挂边。
        focus_id = next(
            node["id"]
            for node in payload["nodes"]
            if node["node_kind"] == "preop_discussion"
        )
        # 会诊链的节点与手术链没有依赖关系，聚焦后必须降透明度。
        other_id = next(
            node["id"]
            for node in payload["nodes"]
            if node["node_kind"] == "consult_request"
        )
        with __import__("tempfile").TemporaryDirectory() as profile:
            result = subprocess.run(
                [
                    chrome,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    f"--user-data-dir={profile}",
                    "--dump-dom",
                    "--virtual-time-budget=6000",
                    f"http://127.0.0.1:{port}/?chain={VISIT_NO}&focus={focus_id}&live=off",
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
        dom = result.stdout
        assert "is-focused" in dom, "聚焦的节点没有高亮"
        assert "is-dimmed" in dom, "无关的节点没有降透明度"
        focused = re.findall(
            r'<g class="chain-node[^"]*is-focused" data-node-id="([^"]+)"', dom
        )
        dimmed = re.findall(
            r'<g class="chain-node[^"]*is-dimmed" data-node-id="([^"]+)"', dom
        )
        # 聚焦的那一环与它的下游（手术医嘱）都高亮。
        assert focus_id in focused
        assert "e:ORD-0001" in focused, "下游节点没有跟着高亮"
        # 另一条制度链（会诊链）与它没有依赖关系，降透明度。
        assert other_id in dimmed, "无关制度的节点没有降透明度"
        assert other_id not in focused
    finally:
        server.should_exit = True
        time.sleep(0.3)
