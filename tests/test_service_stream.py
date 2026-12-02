"""前后端契约联调（SSE 断线重连 + 乐观更新失败回滚 + 推送与查询一致）。

这一组测的是「常驻服务 + 浏览器实时页」形态的最后一公里。页面上的三条
链路必须对得上：

1. **断线重连能补拉** —— 页面断了线重连时带着游标回来，服务端把断线期间
   那几条补给它（不漏、不重）。补不全时服务端给 ``resync``，页面整屏重取。
2. **乐观更新失败要回滚** —— 质控员点了「确认」，请求失败时界面回到**服务端
   真值**并说清原因，绝不停在自说自话的「已确认」上。服务端那侧的事实是：
   失败的请求**一个字节都不改**，越权直接 403。
3. **推送与主动查询结果一致** —— SSE 推来的断点条数与 ``/api/breaks`` 查
   出来的条数必须一致；推的只是「有变化」的信号，页面显示的永远是主动
   查询取回来的真值。

SSE 与接口一律走**真 uvicorn + 真 HTTP**（不是 TestClient 内部打桩）：页面
上的那条连接就是这么连的，测出来的行为才可信。客户端那半边（断线重连的
退避与游标、乐观更新回滚）由 **真 stream.js** 在 node 里跑一遍——node 是
可选依赖，没有就跳过这半边（服务端那半边永远跑）。

另外补一条**批次清单契约**：页头批次下拉里的批次来自服务端，不是页面上
写死的示例批次；选了批次之后，断点墙与住院清单说的是同一批。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import httpx
import pytest
import uvicorn

from csqc.ingest.file_drop import read_batch
from csqc.rules.table import load_table
from csqc.service.app import create_app
from csqc.service.bus import EventBus
from csqc.service.worker import JudgeWorker

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_BATCH = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"
STREAM_JS = PROJECT_ROOT / "src" / "csqc" / "web" / "static" / "stream.js"

#: 质控岗（可确认断点）与只读岗（只能看）的身份头。
QC_HEADERS = {"X-Auth-User": "qc01", "X-Auth-Roles": "qc_officer"}
VIEWER_HEADERS = {"X-Auth-User": "view01", "X-Auth-Roles": "viewer"}


# —— 夹具 ——


@pytest.fixture()
def table():
    """条款表。"""
    return load_table(None)


@pytest.fixture()
def sample_events(table):
    """真实形态批次样例读出来的事件。"""
    return read_batch(SAMPLE_BATCH, table).events


@pytest.fixture()
def runtime(tmp_path, table, sample_events):
    """真起一个服务：返回 (base_url, worker, bus, server)。"""
    bus = EventBus()
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=bus)
    app = create_app(worker=worker, bus=bus)
    server, port = _serve(app)
    try:
        yield f"http://127.0.0.1:{port}", worker, bus, server
    finally:
        server.should_exit = True
        time.sleep(0.3)


def _serve(app):
    """在随机端口真起一个 uvicorn 服务，返回 (server, port)。"""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn 未能按时启动"
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, port


# —— SSE 帧解析 ——


def _iter_frames(lines: Iterator[str]) -> Iterator[Dict[str, Any]]:
    """把 SSE 行流解析成 ``{"id", "event", "data"}`` 帧。

    只认标准字段：``id:``（游标）、``event:``（事件名）、``data:``（载荷）。
    注释行（``:`` 心跳）跳过。
    """
    frame_id = ""
    event = ""
    data: List[str] = []
    for line in lines:
        if line == "":
            if event:
                yield {
                    "id": frame_id,
                    "event": event,
                    "data": "".join(data),
                }
            frame_id, event, data = "", "", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "id":
            frame_id = value
        elif field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if event:
        yield {"id": frame_id, "event": event, "data": "".join(data)}


def _payload(frame: Dict[str, Any]) -> Dict[str, Any]:
    """帧的 JSON 载荷（解析不了就当空对象）。"""
    try:
        return json.loads(frame["data"] or "{}")
    except (TypeError, ValueError):
        return {}


def _collect(
    lines: Iterator[str],
    *,
    stop_after=None,
    count: int = 0,
    timeout: float = 15.0,
) -> List[Dict[str, Any]]:
    """读 SSE 帧，读到满足条件 / 读满 ``count`` 帧 / 超时为止。

    **读超时不算失败**：服务端隔一阵才推一帧，中间是心跳注释。读超时
    只说明「这段时间没有新帧」，按已读到的返回，由断言自己判断够不够。
    """
    frames: List[Dict[str, Any]] = []
    deadline = time.time() + timeout
    try:
        for frame in _iter_frames(lines):
            frames.append(frame)
            if stop_after is not None and stop_after(frame):
                break
            if count and len(frames) >= count:
                break
            if time.time() > deadline:
                break
    except httpx.ReadTimeout:
        pass
    return frames


def _stream_timeout(seconds: float = 10.0) -> httpx.Timeout:
    """SSE 连接的读写超时。

    读超时必须给上：SSE 是长连接，服务端隔一阵才推一帧，没有读超时
    就会一直挂着（心跳不算帧）。
    """
    return httpx.Timeout(seconds, connect=5.0, read=seconds, write=5.0, pool=5.0)


# —— 1. 断线重连补拉 ——


def test_reconnect_replays_missed_events_by_cursor(runtime, sample_events):
    """断线期间漏掉的那几条，重连时按游标补回来（不漏、不重）。

    走真 uvicorn + 真 HTTP：连上 → 记下游标 → 断开 → 断线期间质控员在另一
    个页面上确认了一条断点（服务端推了一条状态事件）→ 带着游标重连 → 断线
    期间那一条必须原样补到。
    """
    base_url, worker, bus, _server = runtime

    # 先判完一批，让服务端有事件历史（游标才不是 0，重连才真的走
    # 「按游标补拉」这条路径，而不是「首次连接补最近历史」那条）。
    worker.process_events(sample_events, source="batch_xlsx", batch_no="B-FIRST")

    # 第一次连接：拿到 hello 帧与当前游标。
    with httpx.stream(
        "GET", f"{base_url}/api/stream", timeout=_stream_timeout()
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = _collect(response.iter_lines(), count=1)
        assert frames[0]["event"] == "hello"
        hello = _payload(frames[0])
        cursor = int(hello["latest_seq"])
    assert cursor > 0, "服务端应已有事件历史"

    # 断开期间：质控岗在另一个页面上确认了一条断点（真实业务动作）。
    with httpx.Client(timeout=20) as client:
        listed = client.get(f"{base_url}/api/breaks").json()
        target = listed["items"][0]
        key = {
            "visit_no": target["visit_no"],
            "rule_code": target["rule_code"],
            "node_kind": target["node_kind"],
            "doc_id": target["doc_id"],
        }
        confirmed = client.post(
            f"{base_url}/api/breaks/confirm", json=key, headers=QC_HEADERS
        )
        assert confirmed.status_code == 200
    missed_seq = bus.latest_seq()
    assert missed_seq > cursor, "断线期间确实产生了新事件"

    # 带着游标重连：服务端把这中间的几条补回来。
    with httpx.stream(
        "GET",
        f"{base_url}/api/stream?cursor={cursor}",
        timeout=_stream_timeout(),
    ) as response:
        assert response.status_code == 200
        frames = _collect(
            response.iter_lines(),
            stop_after=lambda frame: frame["event"] == "state",
            timeout=15,
        )

    replayed = [frame for frame in frames if frame["event"] != "hello"]
    assert replayed, "重连后没有补拉到任何事件"
    seqs = [int(frame["id"]) for frame in replayed]
    assert all(seq > cursor for seq in seqs), "补拉的事件序号必须都大于断线前的游标"
    assert seqs == sorted(seqs), "补拉的事件按序号升序"
    assert len(set(seqs)) == len(seqs), "补拉的事件不重复"

    kinds = [frame["event"] for frame in replayed]
    assert "state" in kinds, f"断线期间的状态推送没补回来：{kinds}"
    state_payload = _payload(next(f for f in replayed if f["event"] == "state"))
    assert state_payload["visit_no"] == key["visit_no"]
    assert state_payload["rule_code"] == key["rule_code"]
    assert state_payload["state"] == "confirmed"


def test_client_side_stream_module_keeps_cursor_and_backoff():
    """客户端那半边：收到带序号的事件就记住游标；重连地址带上游标。

    真 stream.js（页面用的就是这一份），在 node 里跑。node 是可选依赖——
    院内网不一定有，没有就跳过这半边（服务端那半边永远跑）。
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有 node，跳过客户端那半边（服务端那半边已覆盖）")

    script = PROJECT_ROOT / "scripts" / "verify_stream_contract.cjs"
    env = dict(os.environ)
    env["CSQC_STREAM_JS"] = str(STREAM_JS)
    result = subprocess.run(
        [node, str(script)],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"客户端契约核验未通过：\n{result.stdout}\n{result.stderr}"
    )
    assert "STREAM_CONTRACT_RESULT OK" in result.stdout


# —— 2. 乐观更新失败回滚 ——


def test_optimistic_rollback_restores_server_truth(runtime, sample_events):
    """确认请求失败：界面回到服务端真值，并说清失败原因。

    服务端那侧的事实先钉住：失败的请求**一个字节都不改**（状态仍是
    ``detected``），越权直接 403 并带可读原因——页面据此还原界面。

    客户端那半边（真 stream.js 的回滚纪律）由 node 跑：对着真服务发一次
    越权确认，断言乐观补丁被回滚、失败原因原样交回上层。
    """
    base_url, worker, bus, _server = runtime
    worker.process_events(sample_events, source="batch_xlsx", batch_no="B-ROLLBACK")

    with httpx.Client(timeout=20) as client:
        listed = client.get(f"{base_url}/api/breaks").json()
        assert listed["total"] == 2
        target = listed["items"][0]
        key = {
            "visit_no": target["visit_no"],
            "rule_code": target["rule_code"],
            "node_kind": target["node_kind"],
            "doc_id": target["doc_id"],
        }

        # 客户端那半边先跑：真 stream.js 对着真服务发一次越权确认，断言
        # 回滚（此时这条断点还没被确认过，服务端真值是「待确认」）。
        node = shutil.which("node")
        if node:
            script = PROJECT_ROOT / "scripts" / "verify_optimistic_rollback.cjs"
            result = subprocess.run(
                [node, str(script), base_url, json.dumps(key, ensure_ascii=False)],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert result.returncode == 0, (
                f"乐观更新回滚核验未通过：\n{result.stdout}\n{result.stderr}"
            )
            assert "OPTIMISTIC_ROLLBACK_RESULT OK" in result.stdout

        # 越权确认：只读岗没有确认权限。
        denied = client.post(
            f"{base_url}/api/breaks/confirm", json=key, headers=VIEWER_HEADERS
        )
        assert denied.status_code == 403, "越权确认必须被服务端拒绝"
        detail = denied.json()["detail"]
        assert detail["error"], "403 要带错误码"
        assert detail["message"], "403 要带可读原因，页面据此提示"

        # 服务端真值：状态一点没变。
        detail_payload = client.get(
            f"{base_url}/api/breaks/detail",
            params={
                "visit_no": key["visit_no"],
                "rule_code": key["rule_code"],
                "node_kind": key["node_kind"],
                "doc_id": key["doc_id"],
            },
        ).json()
        assert detail_payload["state"] == "detected", "失败的确认不得改动服务端状态"
        assert detail_payload["state_label"] == "待确认"

        # 质控岗确认：成功，服务端真值推进。
        ok = client.post(
            f"{base_url}/api/breaks/confirm", json=key, headers=QC_HEADERS
        )
        assert ok.status_code == 200
        assert ok.json()["state"] == "confirmed"
        after = client.get(
            f"{base_url}/api/breaks/detail",
            params={
                "visit_no": key["visit_no"],
                "rule_code": key["rule_code"],
                "node_kind": key["node_kind"],
                "doc_id": key["doc_id"],
            },
        ).json()
        assert after["state"] == "confirmed", "确认成功后服务端真值要跟上"

    if not node:
        pytest.skip("本机没有 node，跳过客户端那半边（服务端那半边已覆盖）")


# —— 3. 推送与主动查询结果一致 ——


def test_pushed_breakpoints_match_active_query(runtime, sample_events):
    """SSE 推来的断点，与 ``/api/breaks`` 查出来的逐字段一致。

    推送只是「有变化」的信号；页面显示的永远是主动查询取回来的真值——
    两边对不上，页面就会在「推的」和「查的」之间反复跳。
    """
    base_url, worker, bus, _server = runtime

    # 判定放在另一个线程里跑：SSE 连接先连上，判定一落库，服务端就把
    # 新断点推过来——这样测的是**实时推送**，不是翻历史。
    def _judge():
        time.sleep(0.3)
        worker.process_events(sample_events, source="batch_xlsx", batch_no="B-PUSH")

    judge_thread = threading.Thread(target=_judge, daemon=True)
    judge_thread.start()
    with httpx.stream(
        "GET", f"{base_url}/api/stream", timeout=_stream_timeout()
    ) as response:
        assert response.status_code == 200
        frames = _collect(
            response.iter_lines(),
            stop_after=lambda frame: frame["event"] == "breakpoints",
            timeout=20,
        )
        pushed = [_payload(frame) for frame in frames if frame["event"] == "breakpoints"]
    judge_thread.join(timeout=30)

    assert pushed, "没有收到断点推送"
    frame = pushed[0]
    assert frame["count"] == 2
    assert len(frame["items"]) == 2

    with httpx.Client(timeout=20) as client:
        queried = client.get(f"{base_url}/api/breaks").json()
        visits = client.get(f"{base_url}/api/visits").json()["items"]

    assert queried["total"] == frame["count"], "推送条数与查询条数必须一致"

    def _key_of(item: Dict[str, Any]) -> str:
        return "|".join(
            [
                str(item.get("visit_no", "")),
                str(item.get("rule_code", "")),
                str(item.get("node_kind", "")),
                str(item.get("doc_id", "")),
            ]
        )

    pushed_by_key = {_key_of(item): item for item in frame["items"]}
    queried_by_key = {_key_of(item): item for item in queried["items"]}
    assert set(pushed_by_key) == set(queried_by_key), "推送与查询的断点集合必须一致"

    for key, pushed_item in pushed_by_key.items():
        queried_item = queried_by_key[key]
        for column in (
            "visit_no",
            "rule_code",
            "rule_clause",
            "node_kind",
            "doc_id",
            "doc_time",
            "expected_time_field",
            "verdict",
            "basis_clause",
        ):
            assert pushed_item.get(column) == queried_item.get(column), (
                f"推送与查询在 {column} 上不一致：{key}"
            )

    # 左栏住院清单的断点数与推送里同一住院的条数也要一致。
    pushed_per_visit: Dict[str, int] = {}
    for item in frame["items"]:
        pushed_per_visit[item["visit_no"]] = pushed_per_visit.get(item["visit_no"], 0) + 1
    for visit in visits:
        expected = pushed_per_visit.get(visit["visit_no"], 0)
        assert visit["breakpoint_count"] == expected, (
            f"住院 {visit['visit_no']} 的断点数与推送不一致"
        )


# —— 批次清单契约 ——


def test_batches_endpoint_lists_judged_batches(runtime, sample_events):
    """批次下拉里的批次来自服务端，且选批次后两边说的是同一批。"""
    base_url, worker, bus, _server = runtime

    with httpx.Client(timeout=20) as client:
        empty = client.get(f"{base_url}/api/batches").json()
        assert empty["items"] == [], "还没判过批次时列表为空（不摆示例批次）"

        worker.process_events(sample_events, source="batch_xlsx", batch_no="B-2026-1201")
        payload = client.get(f"{base_url}/api/batches").json()
        assert payload["current"] == "B-2026-1201", "当前批次是最近判完的那批"
        assert len(payload["items"]) == 1
        item = payload["items"][0]
        assert item["batch_no"] == "B-2026-1201"
        assert item["visit_count"] == 6
        assert item["breakpoint_count"] == 2
        assert item["source"] == "batch_xlsx"
        assert item["finished_at"], "批次要带判完时间"

        # 按批次过滤：断点墙与住院清单都只摆这一批。
        scoped = client.get(
            f"{base_url}/api/breaks", params={"batch_no": "B-2026-1201"}
        ).json()
        assert scoped["total"] == 2
        scoped_visits = client.get(
            f"{base_url}/api/visits", params={"batch_no": "B-2026-1201"}
        ).json()["items"]
        assert len(scoped_visits) == 6
        assert all(visit["batch_no"] == "B-2026-1201" for visit in scoped_visits)

        # 换一个批次号过滤：查不到东西（不静默把别的批次摆出来）。
        other = client.get(
            f"{base_url}/api/breaks", params={"batch_no": "B-NOT-EXIST"}
        ).json()
        assert other["total"] == 0


def test_frontend_requests_batches_and_filters_by_batch():
    """前端那半边：页头下拉的数据来自 ``/api/batches``，筛选带批次号。

    结构断言（不跑浏览器）：页面里确实去取批次清单、把它填进下拉框，
    并把批次号带进断点墙与住院清单的查询串。
    """
    app_js = (PROJECT_ROOT / "src" / "csqc" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    index_html = (
        PROJECT_ROOT / "src" / "csqc" / "web" / "static" / "index.html"
    ).read_text(encoding="utf-8")

    assert '"/api/batches"' in app_js, "前端要向服务端取批次清单"
    assert 'params.set("batch_no", wall.batchNo)' in app_js, "断点墙查询串要带批次号"
    assert "batch_no=" in app_js, "住院清单查询串要带批次号"
    assert "sample-01" not in index_html, "页头下拉里不能摆写死的示例批次"
    assert "示例批次" not in index_html, "页头下拉里不能摆写死的示例批次"
    assert 'data-role="clause-version"' in index_html, "条款表版本要由服务端驱动"


def test_browser_renders_wall_rows_matching_the_api(runtime, sample_events):
    """真浏览器：断点墙画出来的行与接口返回的**逐条一致**。

    这一条是「界面与后端契约」的最后一公里，也是本任务修掉的一个真 bug
    的守门人：数据渲染原先挂在 ``document.startViewTransition`` 的回调上，
    回调在 headless / 后台标签里迟迟不来，断点墙就一直停在骨架示例数据上
    （看着像没刷新）。现在渲染有兜底，浏览器里画出来的必须是接口真值。
    """
    chrome = _chrome_path()
    if not chrome:
        pytest.skip("本机没有 Chrome，跳过真浏览器渲染核对")

    base_url, worker, bus, _server = runtime
    worker.process_events(sample_events, source="batch_xlsx", batch_no="B-BROWSER")

    with httpx.Client(timeout=20) as client:
        expected = client.get(f"{base_url}/api/breaks").json()
        visits = client.get(f"{base_url}/api/visits").json()["items"]
        batches = client.get(f"{base_url}/api/batches").json()

    dom = _dump_dom(chrome, f"{base_url}/?live=off")
    assert dom, "headless Chrome 没吐出 DOM"

    rows = re.findall(r'<tr class="row[^"]*"[^>]*>(.*?)</tr>', dom, re.S)
    assert len(rows) == expected["total"], (
        f"断点墙画了 {len(rows)} 行，接口返回 {expected['total']} 条"
    )
    for row, item in zip(rows, expected["items"]):
        cells = [
            re.sub(r"<[^>]+>", "", cell).strip()
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        ]
        assert item["visit_no"] in cells, f"住院号没画出来：{cells}"
        assert item["dept_code"] in cells, f"抽查科室没画出来：{cells}"
        assert item["doc_id"] in cells, f"证据文书号没画出来：{cells}"
        assert item["state_label"] in cells, f"状态没画出来：{cells}"

    # 页头批次下拉里是服务端给的批次，不是写死的示例。
    assert batches["current"] in dom, "批次下拉里没有当前批次"
    assert "示例批次" not in dom, "页头还摆着写死的示例批次"
    # 左栏住院清单与接口一致。
    for visit in visits:
        assert visit["visit_no"] in dom, f"住院 {visit['visit_no']} 没画出来"


def _chrome_path() -> Optional[str]:
    """本机 Chrome 路径（没有就返回 None，测试跳过）。"""
    for path in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ):
        if path and Path(path).exists():
            return path
    return None


def _dump_dom(chrome: str, url: str, timeout: float = 60.0) -> str:
    """用 headless Chrome 真打开页面，把渲染后的 DOM 取回来。

    ``?live=off``（静态模式）：不连实时通道——长连接会让 headless 的
    虚拟时钟一直停在「有请求未完成」，页面永远等不到抓图那一刻。
    """
    import tempfile

    with tempfile.TemporaryDirectory() as profile:
        result = subprocess.run(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={profile}",
                "--dump-dom",
                "--virtual-time-budget=8000",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    return result.stdout
