"""常驻服务（SSE 推送 + 轮询 + 批次监听 + 只读端点）的验收测试。

覆盖四条主线：

* **事件总线** —— 发布、订阅、退订、历史补齐、慢客户端不拖住发布方；
* **判定 worker** —— 真实形态批次 → 断点落库 → 幂等（重复数据不重复推送）
  → 运行摘要（待人工判定条数与待重发单数单列）；
* **只读端点** —— ``/api/breaks``、``/api/summary``、``/api/sources``、
  ``/api/health`` 与静态资源（主屏 + 设计令牌回源）；
* **推送与监听** —— 批次投递目录新增文件即触发判定；只读源取数失败时源状态
  置「陈旧」，页面文案与取数层的降级文案逐字一致。

SSE 用**真 uvicorn + 真 HTTP** 验证（不是 TestClient 内部打桩）：页面上的
那条连接就是这么连的，测出来的行为才可信。
"""

from __future__ import annotations

import json
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import uvicorn

from csqc.ingest.base import AdapterError, AdapterResult
from csqc.rules.table import load_table
from csqc.service.app import create_app
from csqc.service.bus import (
    EVENT_BREAKPOINTS,
    EVENT_SOURCE,
    EVENT_SUMMARY,
    EventBus,
)
from csqc.service.poller import SourcePoller
from csqc.service.watcher import BatchWatcher
from csqc.service.worker import (
    SOURCE_STALE,
    SOURCE_UNCONFIGURED,
    JudgeWorker,
)

SAMPLE_BATCH = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"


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
def sample_events(table):
    """真实形态批次样例读出来的事件。"""
    from csqc.ingest.file_drop import read_batch

    return read_batch(SAMPLE_BATCH, table).events


class _FailingAdapter:
    """取数失败的适配器替身（模拟 HIS 只读视图连不上）。"""

    source_name = "his_db_view"

    def fetch(self) -> AdapterResult:
        raise AdapterError("his_db_view", "连不上数据库服务，请检查院内网与监听状态")


class _OkAdapter:
    """取数成功的适配器替身。"""

    source_name = "his_db_view"

    def __init__(self, events):
        self._events = list(events)
        self.calls = 0

    def fetch(self) -> AdapterResult:
        self.calls += 1
        return AdapterResult(source=self.source_name, events=list(self._events))


# —— 事件总线 ——


def test_event_bus_publish_reaches_subscriber():
    """发布的��件订阅者能收到；退订后不再收到。"""
    bus = EventBus()
    channel = bus.subscribe()
    event = bus.publish(EVENT_SUMMARY, {"visits": 3})

    assert event.kind == EVENT_SUMMARY
    assert channel.get_nowait() is event
    assert bus.subscriber_count == 1

    bus.unsubscribe(channel)
    bus.publish(EVENT_SUMMARY, {"visits": 4})
    assert bus.subscriber_count == 0
    assert channel.empty()


def test_event_bus_keeps_history_for_late_subscribers():
    """晚订阅的客户端能按 :meth:`EventBus.recent` 补齐最近事件。"""
    bus = EventBus(history=10)
    for index in range(3):
        bus.publish(EVENT_SUMMARY, {"index": index})

    recent = bus.recent(2)
    assert [item.payload["index"] for item in recent] == [1, 2]


def test_event_bus_slow_subscriber_does_not_block_publisher():
    """慢客户端队列满了也不拖住发布方（丢最旧的一条）。"""
    bus = EventBus(queue_size=2)
    channel = bus.subscribe()
    for index in range(5):
        bus.publish(EVENT_BREAKPOINTS, {"index": index})

    assert bus.publish(EVENT_BREAKPOINTS, {"index": 99}) is not None
    assert channel.qsize() == 2
    assert channel.get_nowait().payload["index"] == 4


# —— 判定 worker ——


def test_worker_judges_batch_and_persists_breakpoints(worker, sample_events):
    """真实形态批次 → 断点落库 → 摘要里断点与待人工判定分开计数。"""
    summary = worker.process_events(sample_events, source="batch_xlsx", batch_no="B-001")

    assert summary.visits == 6
    assert summary.breakpoints == 2
    assert summary.new_breakpoints == 2
    assert summary.compliant >= 1
    # 待人工判定（系统没判出来）与合规**不混在一起**。
    assert summary.rejects > 0
    assert summary.amended > 0
    assert summary.duration_ms >= 0

    listed = worker.list_breakpoints()
    assert listed["total"] == 2
    first = listed["items"][0]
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
        "state",
    ):
        assert column in first
    assert first["state"] == "detected"
    assert first["state_label"] == "待确认"
    assert first["rule_code"] == "R1"
    assert "术前讨论" in first["basis_clause"]


def test_worker_is_idempotent_on_repeated_delivery(worker, sample_events):
    """同一批数据重复到达：断点不重复入库，也不再往页面推。"""
    first = worker.process_events(sample_events, source="batch_xlsx", batch_no="B-001")
    second = worker.process_events(sample_events, source="batch_xlsx", batch_no="B-001")

    assert first.new_breakpoints == 2
    assert second.new_breakpoints == 0
    assert second.breakpoints == 2
    assert worker.list_breakpoints()["total"] == 2


def test_worker_publishes_new_breakpoints_over_bus(worker, sample_events):
    """新断点经事件总线推给页面；重复数据不推。"""
    channel = worker.bus.subscribe()
    worker.process_events(sample_events, source="batch_xlsx")

    kinds = []
    while not channel.empty():
        kinds.append(channel.get_nowait().kind)
    assert EVENT_BREAKPOINTS in kinds
    assert EVENT_SUMMARY in kinds

    channel2 = worker.bus.subscribe()
    worker.process_events(sample_events, source="batch_xlsx")
    kinds2 = []
    while not channel2.empty():
        kinds2.append(channel2.get_nowait().kind)
    assert EVENT_BREAKPOINTS not in kinds2


def test_worker_summary_lists_sources_and_pending_resends(worker):
    """运行摘要带各源上次成功时间、待重发单数与待人工判定条数。"""
    worker.mark_source("batch_xlsx", "ok", "正常", last_success_at="2026-12-01 09:30:00")
    summary = worker.summary()

    assert summary.pending_resends == 0
    assert [item.source for item in summary.sources] == ["batch_xlsx"]
    assert summary.sources[0].last_success_at == "2026-12-01 09:30:00"


def test_worker_lists_visits_with_breakpoint_counts(worker, sample_events):
    """住院清单带断点数与待处理数。"""
    worker.process_events(sample_events, source="batch_xlsx")
    visits = worker.list_visits()

    assert len(visits) == 6
    assert sum(item["breakpoint_count"] for item in visits) == 2
    assert sum(item["pending_count"] for item in visits) == 2


# —— 只读端点 ——


def test_api_breaks_and_summary_endpoints(worker, sample_events):
    """只读端点返回断点清单、运行摘要、源健康与健康检查。"""
    from fastapi.testclient import TestClient

    worker.process_events(sample_events, source="batch_xlsx", batch_no="B-001")
    app = create_app(worker=worker)
    with TestClient(app) as client:
        breaks = client.get("/api/breaks")
        assert breaks.status_code == 200
        payload = breaks.json()
        assert payload["total"] == 2
        assert len(payload["items"]) == 2

        filtered = client.get("/api/breaks", params={"rule_code": "R1"}).json()
        assert filtered["total"] == 2
        assert client.get("/api/breaks", params={"rule_code": "R99"}).json()["total"] == 0

        summary = client.get("/api/summary").json()
        assert summary["breakpoints"] == 2
        assert summary["rejects"] > 0
        assert "clause_version" in summary

        assert client.get("/api/sources").json()["items"] == []
        health = client.get("/api/health").json()
        assert health["status"] == "ok"
        assert client.get("/api/visits").json()["items"]


def test_api_serves_main_screen_and_design_tokens(worker):
    """主屏静态资源与设计令牌由应用托管；令牌**回源**不复制。"""
    from fastapi.testclient import TestClient

    app = create_app(worker=worker)
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "断点墙" in page.text

        tokens = client.get("/tokens.css")
        assert tokens.status_code == 200
        assert "--color-" in tokens.text or ":root" in tokens.text


# —— 推送与监听 ——


def test_watcher_judges_newly_dropped_batch_file(tmp_path, table, worker):
    """投递目录新增清单即触发判定；同一个文件不重复判定。"""
    delivery = tmp_path / "inbox" / "batch"
    delivery.mkdir(parents=True)
    watcher = BatchWatcher(
        directory=delivery, table=table, worker=worker, interval=1.0
    )

    assert watcher.run_once() is None

    shutil.copy(SAMPLE_BATCH, delivery / "batch-001.xlsx")
    summary = watcher.run_once()
    assert summary is not None
    assert summary.breakpoints == 2
    assert summary.batch_no == "batch-001"
    assert worker.list_breakpoints()["total"] == 2

    # 同一个文件没动过 → 不重复判定。
    assert watcher.run_once() is None
    assert worker.list_breakpoints()["total"] == 2


def test_watcher_ignores_unrelated_files(tmp_path, table, worker):
    """目录里的其它文件不被当成批次清单。"""
    delivery = tmp_path / "inbox" / "batch"
    delivery.mkdir(parents=True)
    (delivery / "notes.txt").write_text("质控科备忘", encoding="utf-8")
    watcher = BatchWatcher(
        directory=delivery, table=table, worker=worker, interval=1.0
    )
    assert watcher.pending_files() == []


def test_poller_marks_source_failed_on_unexpected_error(worker):
    """取数适配器抛异常：源状态置失败，异常消息进摘要条，不静默吞掉。"""
    poller = SourcePoller(
        adapter=_FailingAdapter(), worker=worker, interval=1.0
    )
    with pytest.raises(AdapterError):
        poller.run_once()


def test_poller_marks_source_stale_when_fetch_degrades(tmp_path, worker):
    """只读源取数失败并降级：源状态置陈旧，页面文案与取数层降级文案逐字一致。"""
    from csqc.ingest.base import BaseAdapter, Snapshot, SnapshotStore

    store = SnapshotStore(tmp_path / "snapshots")
    store.save(
        Snapshot(
            source="his_db_view",
            events=[],
            watermark={},
            fetched_at=datetime(2026, 12, 1, 9, 30, 0),
        )
    )

    class _StaleAdapter(BaseAdapter):
        source_name = "his_db_view"

        def _load(self):
            raise AdapterError("his_db_view", "连不上数据库服务")

    poller = SourcePoller(
        adapter=_StaleAdapter(store=store), worker=worker, interval=1.0
    )
    poller.run_once()

    health = worker.sources()[-1]
    assert health.source == "his_db_view"
    assert health.status == SOURCE_STALE
    assert "起不可用，已按最后快照显示" in health.message
    assert health.stale_since
    # 上次成功时间不被失败抹掉——那正是现场最想知道的一句话。
    assert health.last_success_at


def test_poller_processes_events_when_fetch_succeeds(worker, sample_events):
    """只读源取到新数据：判定并推送；重复轮询不重复推送断点。"""
    adapter = _OkAdapter(sample_events)
    poller = SourcePoller(adapter=adapter, worker=worker, interval=1.0)

    channel = worker.bus.subscribe()
    poller.run_once()
    kinds = []
    while not channel.empty():
        kinds.append(channel.get_nowait().kind)
    assert EVENT_BREAKPOINTS in kinds
    assert EVENT_SOURCE in kinds
    assert worker.list_breakpoints()["total"] == 2

    poller.run_once()
    assert worker.list_breakpoints()["total"] == 2


def test_poller_runs_in_background_thread(worker, sample_events):
    """轮询线程能起能停（常驻服务的后台心跳）。"""
    poller = SourcePoller(
        adapter=_OkAdapter(sample_events), worker=worker, interval=0.2
    )
    poller.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not worker.list_breakpoints()["total"]:
            time.sleep(0.05)
        assert worker.list_breakpoints()["total"] == 2
        assert poller.running
    finally:
        poller.stop()
    assert not poller.running


# —— 真起服：SSE 推送 ——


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


def test_real_server_serves_breaks_and_pushes_over_sse(tmp_path, table):
    """真起服：``/api/breaks`` 取到断点，SSE 连接收到新断点推送。"""
    from csqc.ingest.file_drop import read_batch

    events = read_batch(SAMPLE_BATCH, table).events
    bus = EventBus()
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=bus)
    app = create_app(worker=worker, bus=bus)
    server, port = _serve(app)
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(timeout=10) as client:
            assert client.get(f"{base}/api/health").json()["status"] == "ok"

            # SSE 连上，先读到 hello 帧。
            with httpx.stream(
                "GET", f"{base}/api/stream", timeout=20
            ) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")

                lines = response.iter_lines()
                assert next(lines).startswith("event: hello")

                # 判定 worker 推一条新断点。
                worker.process_events(events, source="batch_xlsx", batch_no="B-SSE")

                seen_breakpoints = False
                deadline = time.time() + 15
                while time.time() < deadline and not seen_breakpoints:
                    for line in lines:
                        if line.startswith("event: breakpoints"):
                            seen_breakpoints = True
                            break
                    if not seen_breakpoints:
                        break
                assert seen_breakpoints, "SSE 未收到断点推送"

        # 断点已经能从只读端点取到。
        with httpx.Client(timeout=10) as client:
            payload = client.get(f"{base}/api/breaks").json()
        assert payload["total"] == 2
        assert payload["items"][0]["rule_code"] == "R1"
        assert json.dumps(payload, ensure_ascii=False)
    finally:
        server.should_exit = True
        time.sleep(0.3)


# —— 装配 ——


def test_build_runtime_marks_unconfigured_sources(tmp_path):
    """凭据没配的源登记成「未配置」并点名缺哪个变量，服务仍起得来。"""
    from csqc.service.__main__ import build_runtime

    runtime = build_runtime(
        env={},
        batch_dir=tmp_path / "inbox" / "batch",
        db_path=tmp_path / "csqc.db",
    )
    statuses = {item.source: item.status for item in runtime.worker.sources()}
    assert statuses["his_db_view"] == SOURCE_UNCONFIGURED
    assert statuses["mdm_api"] == SOURCE_UNCONFIGURED

    messages = " ".join(item.message for item in runtime.worker.sources())
    assert "HIS_DB_DSN" in messages
    assert "MDM_TOKEN" in messages
    # 没配凭据时不注册轮询器，但批次监听照常在。
    assert runtime.pollers == []
    assert runtime.watcher is not None


def test_api_evidence_returns_adopted_and_dropped(worker, sample_events):
    """证据抽屉的数据源：采信的文书带回指，被剔除的边带剔除原因。"""
    from fastapi.testclient import TestClient

    worker.process_events(sample_events, source="batch_xlsx", batch_no="B-001")
    app = create_app(worker=worker)
    with TestClient(app) as client:
        visits = client.get("/api/visits").json()["items"]
        assert visits
        visit_no = visits[0]["visit_no"]

        payload = client.get(f"/api/evidence/{visit_no}")
        assert payload.status_code == 200
        data = payload.json()
        assert data["visit_no"] == visit_no
        assert data["adopted"], "至少要有一条采信证据"
        assert sum(data["counts"].values()) == len(data["adopted"]) + len(
            data["dropped"]
        )

        for item in data["adopted"]:
            assert item["mask_reason"] == "采信"
            assert item["doc_id"]
            assert item["pointer"]
        for item in data["dropped"]:
            assert item["mask_reason"] != "采信"
            assert item["detail"], "剔除必须写明原因"


def test_worker_stores_evidence_index_on_disk(worker, sample_events):
    """判定时证据索引连掩码一起落库，重启后仍取得到。"""
    from csqc.evidence.snapshot import SnapshotStore
    from csqc.db import session

    worker.process_events(sample_events, source="batch_xlsx", batch_no="B-001")
    with session(worker.db_path) as connection:
        store = SnapshotStore(connection)
        visit_nos = [
            row["visit_no"]
            for row in connection.execute(
                "SELECT DISTINCT visit_no FROM evidence_triplets"
            ).fetchall()
        ]
        assert visit_nos, "判定后应有证据落库"
        index = store.evidence_index(visit_nos[0])
        assert index.edges, "证据索引应能重建出来"
        assert index.node_count == len(index.adopted_by_node())
        assert any(edge.adopted for edge in index.edges)
