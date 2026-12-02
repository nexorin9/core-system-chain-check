"""运行可观测性（结构化日志 + 运行摘要条）的验收测试。

覆盖现场最关心的两件事：

* **日志能不能查** —— 每一行都是合法 JSON，六个固定字段（事件名 / 住院号 /
  耗时 / 结果码 / 时间戳 / 级别）一个不少，``grep`` 与 ``jq`` 都能直接用；
* **摘要条说不说清楚** —— 数据源不可用时那句「数据源 X 自 HH:MM 起不可用，
  已按最后快照显示」逐字一致，且与取数层降级文案、与日志里记的那句是
  同一句（**只有一份文案**，两处各写一份就会对不上）。

另外守住两条运维底线：日志路径只从环境变量来；日志写不进去也不能把服务
带崩（磁盘满、目录权限不对时降级为只写标准输出）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from csqc.ingest.base import AdapterError, AdapterResult, source_status_message
from csqc.obs import (
    EVENT_JUDGE_BATCH,
    EVENT_RUN_SUMMARY,
    EVENT_SOURCE_STATUS,
    LOG_PATH_ENV,
    REQUIRED_FIELDS,
    StructuredLogger,
    memory_usage_mb,
)
from csqc.rules.table import load_table
from csqc.service.bus import EventBus
from csqc.service.worker import SOURCE_LABELS, SOURCE_STALE, JudgeWorker
from csqc.web.serve import STATIC_DIR

SAMPLE_BATCH = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"

INDEX_HTML = STATIC_DIR / "index.html"
APP_JS = STATIC_DIR / "app.js"


# —— 夹具 ——


@pytest.fixture()
def table():
    """条款表。"""
    return load_table(None)


@pytest.fixture()
def log_path(tmp_path):
    """日志落盘路径（由环境变量指定的那一个）。"""
    return tmp_path / "logs" / "csqc.log"


@pytest.fixture()
def logger(log_path):
    """结构化日志器（落盘到临时目录）。"""
    instance = StructuredLogger(log_path, clock=lambda: "2026-12-02 09:00:00")
    yield instance
    instance.close()


@pytest.fixture()
def worker(tmp_path, table, logger):
    """判定 worker（临时库 + 结构化日志）。"""
    return JudgeWorker(
        db_path=tmp_path / "csqc.db",
        table=table,
        bus=EventBus(),
        logger=logger,
    )


def _read_lines(path: Path):
    """读日志文件的每一行（去掉空行）。"""
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# —— 结构化日志 ——


def test_log_lines_are_valid_json_with_required_fields(logger, log_path):
    """日志每一行都是合法 JSON，六个固定字段一个不少。"""
    logger.event(
        "judge_batch",
        visit_no="123456",
        duration_ms=12,
        result="ok",
        source="batch_xlsx",
        batch_no="B-001",
    )
    logger.event("source_status", result="stale", source="his_db_view")
    logger.close()

    lines = _read_lines(log_path)
    assert len(lines) == 2

    records = []
    for line in lines:
        payload = json.loads(line)  # 解析失败即抛——这就是「合法 JSON 行」
        assert isinstance(payload, dict)
        records.append(payload)

    for record in records:
        for field in REQUIRED_FIELDS:
            assert field in record, f"日志行缺字段 {field}：{record}"
        assert record["ts"] == "2026-12-02 09:00:00"
        assert record["level"] == "info"

    first = records[0]
    assert first["event"] == "judge_batch"
    assert first["visit_no"] == "123456"
    assert first["duration_ms"] == 12
    assert first["result"] == "ok"
    assert first["source"] == "batch_xlsx"

    second = records[1]
    assert second["event"] == "source_status"
    assert second["result"] == "stale"
    # 与住院、耗时无关的事件：键仍然在，值留空 / null
    assert second["visit_no"] == ""
    assert second["duration_ms"] is None


def test_log_path_comes_from_env(tmp_path, monkeypatch):
    """日志路径只从环境变量来，不写死在代码里。"""
    target = tmp_path / "from-env" / "csqc.log"
    instance = StructuredLogger.from_env({LOG_PATH_ENV: str(target)})
    instance.event("service_start", result="ok")
    instance.close()

    assert target.is_file()
    assert len(_read_lines(target)) == 1

    # 缺变量时落到默认路径（logs/csqc.log），不报错。
    default = StructuredLogger.from_env({})
    assert default.path is not None
    assert default.path.name == "csqc.log"


def test_log_write_failure_does_not_break_service(tmp_path, caplog):
    """日志写不进去时降级（只写标准输出），不抛异常、不影响业务。"""
    blocked = tmp_path / "blocked"
    blocked.write_text("我不是目录", encoding="utf-8")

    instance = StructuredLogger(blocked / "sub" / "csqc.log")
    record = instance.event("judge_batch", result="ok", duration_ms=1)
    assert record["event"] == "judge_batch"
    assert instance.degraded is True
    assert instance.write_errors >= 1
    instance.close()


def test_worker_writes_structured_logs_for_judgement(worker, log_path):
    """判定一批住院：日志里有 judge_batch 与 breakpoint 两条记录。"""
    from csqc.ingest.file_drop import read_batch

    events = read_batch(SAMPLE_BATCH, worker.table).events
    summary = worker.process_events(events, source="batch_xlsx", batch_no="B-001")
    worker.mark_source(
        "batch_xlsx",
        "ok",
        "数据源 batch_xlsx 正常",
        last_success_at="2026-12-02 09:30:00",
        event_count=len(events),
    )
    worker.logger.close()

    records = [json.loads(line) for line in _read_lines(log_path)]
    names = {record["event"] for record in records}
    assert EVENT_JUDGE_BATCH in names
    assert "breakpoint" in names
    assert EVENT_SOURCE_STATUS in names

    batch_record = next(
        record for record in records if record["event"] == EVENT_JUDGE_BATCH
    )
    assert batch_record["result"] == "ok"
    assert batch_record["duration_ms"] >= 0
    assert batch_record["batch_no"] == "B-001"
    assert batch_record["visits"] == summary.visits
    assert batch_record["breakpoints"] == summary.breakpoints
    assert batch_record["rejects"] == summary.rejects

    visit_records = [
        record for record in records if record["event"] == "judge_visit"
    ]
    assert len(visit_records) == summary.visits
    assert all(record["visit_no"] for record in visit_records)


# —— 运行摘要条 ——


def test_summary_banner_has_all_fields(worker):
    """摘要条字段齐全：各源上次成功时间、待重发、拒判、耗时、内存占用。"""
    from csqc.ingest.file_drop import read_batch

    worker.mark_source(
        "batch_xlsx", "ok", "数据源 batch_xlsx 正常", last_success_at="2026-12-02 09:30:00"
    )
    events = read_batch(SAMPLE_BATCH, worker.table).events
    worker.process_events(events, source="batch_xlsx", batch_no="B-001")

    banner = worker.summary_banner()
    assert set(banner) == {"ok", "stale", "sources", "metrics"}

    metrics = banner["metrics"]
    for key in (
        "batch_no",
        "clause_version",
        "visits",
        "breakpoints",
        "new_breakpoints",
        "rejects",
        "pending_human",
        "compliant",
        "pending_resends",
        "issued",
        "duration_ms",
        "memory_mb",
        "updated_at",
    ):
        assert key in metrics, f"摘要条缺字段 {key}"
    assert metrics["batch_no"] == "B-001"
    assert metrics["visits"] == 6
    assert metrics["breakpoints"] == 2
    assert metrics["rejects"] > 0
    assert metrics["duration_ms"] >= 0
    assert metrics["memory_mb"] > 0

    # 各源上次成功时间在摘要里，不只在 /api/sources 里。
    sources = worker.summary().sources
    assert sources[0].source == "batch_xlsx"
    assert sources[0].last_success_at == "2026-12-02 09:30:00"


def test_summary_bar_shows_stale_source_sentence(worker):
    """数据源不可用：摘要条显示「自 HH:MM 起不可用，已按最后快照显示」。"""
    worker.mark_source(
        "his_db_view",
        SOURCE_STALE,
        last_success_at="2026-12-02 09:30:00",
        stale_since="14:32",
    )

    banner = worker.summary_banner()
    assert len(banner["stale"]) == 1
    sentence = banner["stale"][0]
    assert sentence == "数据源 his_db_view 自 14:32 起不可用，已按最后快照显示"
    assert banner["ok"] == []


def test_stale_sentence_has_single_source_of_truth(worker):
    """取数层降级文案、worker 登记的文案、摘要条上的文案，逐字一致。"""
    from csqc.ingest.base import STATUS_STALE
    from datetime import datetime

    degraded = AdapterResult(
        source="his_db_view",
        events=[],
        status=STATUS_STALE,
        stale_since=datetime(2026, 12, 2, 14, 32, 0),
    )
    assert degraded.summary() == (
        "数据源 his_db_view 自 14:32 起不可用，已按最后快照显示"
    )

    # worker 收到取数层的降级文案时，不重复拼一遍。
    worker.mark_source(
        "his_db_view",
        SOURCE_STALE,
        degraded.summary(),
        stale_since="14:32",
    )
    health = worker.sources()[-1]
    assert health.message == degraded.summary()

    # 直接登记时（不带文案），worker 也自己生成同一句。
    worker.mark_source(
        "mdm_api",
        SOURCE_STALE,
        stale_since="09:12",
    )
    assert worker.sources()[-1].message == (
        "数据源 mdm_api 自 09:12 起不可用，已按最后快照显示"
    )


def test_source_status_message_covers_every_status():
    """四种源状态各有一句人话，不出现空句或英文状态码。"""
    ok = source_status_message("batch_xlsx", "ok", event_count=12)
    assert ok == "数据源 batch_xlsx 正常，本次取到事件 12 条"

    stale = source_status_message("his_db_view", "stale", stale_since_text="14:32")
    assert stale == "数据源 his_db_view 自 14:32 起不可用，已按最后快照显示"

    failed = source_status_message("his_db_view", "failed", reason="连不上数据库服务")
    assert failed == "数据源 his_db_view 不可用：连不上数据库服务"

    unconfigured = source_status_message(
        "mdm_api", "unconfigured", reason="未配置 MDM_TOKEN，该数据源本轮不轮询"
    )
    assert "MDM_TOKEN" in unconfigured


def test_memory_usage_is_reported():
    """内存占用取得到且是个正数（取不到时是 0，不报错）。"""
    value = memory_usage_mb()
    assert isinstance(value, float)
    assert value >= 0
    assert value < 1024 * 512, "内存占用读数明显不对"


# —— 接口 ——


def test_api_summary_includes_banner(worker):
    """``/api/summary`` 带上摘要条内容，页面照抄即可。"""
    from fastapi.testclient import TestClient

    from csqc.service.app import create_app

    worker.mark_source(
        "his_db_view",
        SOURCE_STALE,
        last_success_at="2026-12-02 09:30:00",
        stale_since="14:32",
    )
    app = create_app(worker=worker)
    with TestClient(app) as client:
        payload = client.get("/api/summary").json()

    assert payload["memory_mb"] > 0
    assert payload["banner"]["stale"] == [
        "数据源 his_db_view 自 14:32 起不可用，已按最后快照显示"
    ]
    assert payload["banner"]["metrics"]["memory_mb"] > 0
    assert "clause_version" in payload["banner"]["metrics"]


def test_failed_source_is_not_reported_as_ok(worker):
    """取数失败与「没有违规」分开：失败源不进正常行。"""
    worker.mark_source("his_db_view", "failed", "连不上数据库服务")
    banner = worker.summary_banner()
    assert banner["ok"] == []
    assert len(banner["stale"]) == 1
    assert "不可用" in banner["stale"][0]


def test_adapter_error_does_not_break_poller_logging(worker):
    """取数抛异常时轮询仍能记日志（不因日志把轮询带崩）。"""
    from csqc.service.poller import SourcePoller

    class _Failing:
        source_name = "his_db_view"

        def fetch(self):
            raise AdapterError("his_db_view", "连不上数据库服务")

    poller = SourcePoller(adapter=_Failing(), worker=worker, interval=1.0)
    with pytest.raises(AdapterError):
        poller.run_once()


# —— 各源上次成功时间：摘要条上要能看见 ——


def test_banner_carries_per_source_last_success_time(worker):
    """各源上次成功时间进摘要条（结构化），页面据此显示「最后成功 09:30」。"""
    worker.mark_source(
        "his_db_view", "ok", "数据源 his_db_view 正常",
        last_success_at="2026-12-02 09:30:00",
    )
    worker.mark_source(
        "batch_xlsx", "ok", "数据源 batch_xlsx 正常",
        last_success_at="2026-12-02 09:31:00",
    )

    banner = worker.summary_banner()
    sources = {item["source"]: item for item in banner["sources"]}
    assert sources["his_db_view"]["last_success_at"] == "2026-12-02 09:30:00"
    assert sources["batch_xlsx"]["last_success_at"] == "2026-12-02 09:31:00"
    assert sources["his_db_view"]["status"] == "ok"
    # 中文名给页面看，源名仍是接口契约（未登记的源回落到源名本身）。
    assert sources["his_db_view"]["label"] == "HIS 只读视图"
    assert sources["batch_xlsx"]["label"] == "批次文件投递"
    assert SOURCE_LABELS["mdm_api"] == "主数据 MDM"


def test_stale_source_keeps_last_success_time_on_banner(worker):
    """源不可用时，「上次成功时间」不被抹掉——那正是现场最想知道的一句。"""
    worker.mark_source(
        "his_db_view", "ok", "数据源 his_db_view 正常",
        last_success_at="2026-12-02 09:30:00",
    )
    worker.mark_source(
        "his_db_view", SOURCE_STALE, stale_since="14:32",
        last_success_at="2026-12-02 09:30:00",
    )

    sources = {item["source"]: item for item in worker.summary_banner()["sources"]}
    assert sources["his_db_view"]["status"] == "stale"
    assert sources["his_db_view"]["last_success_at"] == "2026-12-02 09:30:00"
    assert sources["his_db_view"]["stale_since"] == "14:32"


# —— 运行摘要快照：结构化日志里也有「此刻现场什么样」 ——


def test_run_summary_logged_after_batch(worker, log_path):
    """每批判完记一条 run_summary：各源健康 + 待重发 + 拒判 + 耗时 + 内存。"""
    from csqc.ingest.file_drop import read_batch

    events = read_batch(SAMPLE_BATCH, worker.table).events
    worker.process_events(events, source="batch_xlsx", batch_no="B-001")
    worker.logger.close()

    records = [json.loads(line) for line in _read_lines(log_path)]
    summaries = [record for record in records if record["event"] == EVENT_RUN_SUMMARY]
    assert summaries, "判定完成后应有 run_summary 快照"

    last = summaries[-1]
    for field in REQUIRED_FIELDS:
        assert field in last, f"run_summary 缺字段 {field}"
    assert last["result"] == "ok"
    assert last["reason"] == "batch"
    assert last["batch_no"] == "B-001"
    assert last["visits"] == 6
    assert last["breakpoints"] == 2
    assert last["rejects"] > 0
    assert last["pending_resends"] >= 0
    assert last["duration_ms"] >= 0
    assert last["memory_mb"] > 0
    assert last["source_count"] == len(last["sources"])


def test_run_summary_logged_on_source_status_change(worker, log_path):
    """源状态变化（好 → 陈旧）立刻记一条快照，不必等下一批判定。"""
    worker.mark_source(
        "his_db_view", "ok", "数据源 his_db_view 正常",
        last_success_at="2026-12-02 09:30:00",
    )
    worker.mark_source(
        "his_db_view", SOURCE_STALE, stale_since="14:32",
        last_success_at="2026-12-02 09:30:00",
    )
    worker.logger.close()

    records = [json.loads(line) for line in _read_lines(log_path)]
    summaries = [record for record in records if record["event"] == EVENT_RUN_SUMMARY]
    assert len(summaries) == 1, "只有状态真的变了才记快照"
    last = summaries[-1]
    assert last["reason"] == "source_status"
    sources = {item["source"]: item for item in last["sources"]}
    assert sources["his_db_view"]["status"] == "stale"
    assert sources["his_db_view"]["last_success_at"] == "2026-12-02 09:30:00"


def test_run_summary_not_logged_on_every_poll(worker, log_path):
    """同一状态反复轮询不刷日志：状态没变就不记快照。"""
    worker.mark_source(
        "his_db_view", "ok", "数据源 his_db_view 正常",
        last_success_at="2026-12-02 09:30:00",
    )
    for _ in range(5):
        worker.mark_source(
            "his_db_view", "ok", "数据源 his_db_view 正常",
            last_success_at="2026-12-02 09:31:00",
        )
    worker.logger.close()

    records = [json.loads(line) for line in _read_lines(log_path)]
    summaries = [record for record in records if record["event"] == EVENT_RUN_SUMMARY]
    assert summaries == [], "状态没变就不该重复记快照"


def test_run_summary_not_logged_on_first_registration(worker, log_path):
    """首次登记源不算状态变化：开机不该被四条快照日志淹没。"""
    for source in ("his_db_view", "mdm_api", "batch_xlsx", "qc_issue"):
        worker.mark_source(source, "unconfigured", "未配置凭据")
    worker.logger.close()

    records = [json.loads(line) for line in _read_lines(log_path)]
    summaries = [record for record in records if record["event"] == EVENT_RUN_SUMMARY]
    assert summaries == []


# —— 日志自身的健康：写不进去要让人知道 ——


def test_log_health_surfaced_on_banner(worker, tmp_path):
    """日志写不进去时摘要条点名「日志写入异常」，服务本身照常跑。"""
    blocked = tmp_path / "blocked"
    blocked.write_text("我不是目录", encoding="utf-8")
    logger = StructuredLogger(blocked / "sub" / "csqc.log")
    worker.logger = logger
    logger.event("service_start", result="ok")

    banner = worker.summary_banner()
    assert banner["metrics"]["log_degraded"] is True
    assert banner["metrics"]["log_write_errors"] >= 1
    assert banner["metrics"]["log_path"].endswith("csqc.log")
    logger.close()


def test_log_health_ok_when_logger_works(worker, logger):
    """日志正常时摘要条显示日志路径，且不报降级。"""
    banner = worker.summary_banner()
    assert banner["metrics"]["log_degraded"] is False
    assert banner["metrics"]["log_write_errors"] == 0
    assert banner["metrics"]["log_path"].endswith("csqc.log")


def test_log_health_without_logger_is_not_a_fault(worker):
    """没装配日志器（库内调用）不算故障，摘要条不误报。"""
    worker.logger = None
    banner = worker.summary_banner()
    assert banner["metrics"]["log_degraded"] is False
    assert banner["metrics"]["log_path"] == ""


# —— 页面接线 ——


def test_page_renders_source_health_row():
    """页面顶部摘要条有数据源健康行与日志落点，由 /api/summary 的 sources 驱动。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'data-role="summary-source-list"' in html
    assert 'data-role="summary-log-text"' in html

    js = APP_JS.read_text(encoding="utf-8")
    assert "renderSources" in js
    assert "banner.sources" in js
    assert "log_degraded" in js
    assert "last_success_at" in js


def test_api_summary_carries_sources_and_log_health(worker):
    """``/api/summary`` 带上各源健康与日志状态，页面照抄即可。"""
    from fastapi.testclient import TestClient

    from csqc.service.app import create_app

    worker.mark_source(
        "his_db_view", "ok", "数据源 his_db_view 正常",
        last_success_at="2026-12-02 09:30:00",
    )
    app = create_app(worker=worker)
    with TestClient(app) as client:
        payload = client.get("/api/summary").json()

    sources = {item["source"]: item for item in payload["banner"]["sources"]}
    assert sources["his_db_view"]["last_success_at"] == "2026-12-02 09:30:00"
    assert sources["his_db_view"]["label"] == "HIS 只读视图"
    assert payload["banner"]["metrics"]["log_degraded"] is False
