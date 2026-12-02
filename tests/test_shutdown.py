"""优雅停机的验收测试。

常驻服务最怕两件事：**停机时把在途判定丢了**，以及**停机时把页面上的长连接
撂下不管**（systemd 要等到超时才动手，重启看起来像「卡住了」）。

这一组测试覆盖停机的四步收尾：

* **停轮询** —— 停机事件置位后不再接新活；
* **断推送** —— SSE 连接收到一帧 ``shutdown`` 后自己收尾；
* **等在途判定** —— 正在跑的判定要跑完并落库（不等就丢数据）；
* **落盘** —— WAL checkpoint + 运行状态文件（停机时间、条款表版本、库里还剩
  多少断点）。

另外验信号接管：SIGTERM 打到服务上，要走我们自己的收尾流程，而不是直接
把进程砍掉。
"""

from __future__ import annotations

import contextlib
import json
import signal
import threading
from pathlib import Path

import pytest

from csqc.rules.table import load_table
from csqc.service.bus import EventBus
from csqc.service.runtime import ServiceRuntime
from csqc.service.shutdown import (
    build_runtime_state,
    checkpoint_database,
    install_signal_handlers,
    write_runtime_state,
)
from csqc.service.watcher import BatchWatcher
from csqc.service.worker import JudgeWorker

SAMPLE_BATCH = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"


@pytest.fixture()
def table():
    """条款表。"""
    return load_table(None)


@pytest.fixture()
def worker(tmp_path, table):
    """判定 worker（临时库）。"""
    return JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=EventBus())


@pytest.fixture()
def events(table):
    """真实形态批次样例读出来的事件。"""
    from csqc.ingest.file_drop import read_batch

    return read_batch(SAMPLE_BATCH, table).events


@pytest.fixture()
def runtime(tmp_path, table, worker):
    """服务运行时（无只读源轮询器）。"""
    watcher = BatchWatcher(
        directory=tmp_path / "inbox" / "batch", table=table, worker=worker, interval=1.0
    )
    return ServiceRuntime(
        worker=worker,
        bus=worker.bus,
        watcher=watcher,
        pollers=[],
        app=None,
        state_path=tmp_path / "data" / "runtime-state.json",
    )


# —— 在途判定 ——


def _start_slow_judgement(worker, events, *, block=None):
    """起一条会卡住的判定，返回 (线程, 进入判定, 放行) 三件套。"""
    entered = threading.Event()
    release = threading.Event()
    original = worker._judge_and_store

    def slow(connection, batch, **kwargs):
        entered.set()
        if block is not None:
            block.wait(10)
        else:
            release.wait(10)
        return original(connection, batch, **kwargs)

    worker._judge_and_store = slow
    thread = threading.Thread(
        target=lambda: worker.process_events(events, source="batch_xlsx"),
        daemon=True,
    )
    thread.start()
    assert entered.wait(10), "判定没有进入"
    return thread, entered, release


def test_wait_idle_reports_busy_while_judgement_runs(worker, events):
    """在途判定没跑完时 wait_idle 返回 False，跑完后返回 True。"""
    thread, _, release = _start_slow_judgement(worker, events)

    try:
        assert worker.in_flight() == 1
        assert worker.wait_idle(timeout=0.2) is False
    finally:
        release.set()
        thread.join(10)

    assert worker.wait_idle(timeout=2) is True
    assert worker.in_flight() == 0


def test_shutdown_waits_for_in_flight_judgement_before_flushing(
    tmp_path, table, worker, events, runtime
):
    """停机要等在途判定跑完并落库，落盘状态里能看到这批断点。"""
    thread, _, release = _start_slow_judgement(worker, events)

    def release_later():
        release.wait(0.4)
        release.set()

    releaser = threading.Thread(target=release_later, daemon=True)
    releaser.start()

    report = runtime.shutdown(reason="测试停机", timeout=10)

    thread.join(10)
    assert report.in_flight_finished is True
    assert report.in_flight_remaining == 0
    assert report.stopped_watcher is True

    # 落盘状态里能看到这批判定落库的断点——说明是「跑完再落盘」，
    # 不是「落盘时还在途」。
    state = json.loads(Path(report.state_path).read_text(encoding="utf-8"))
    assert state["breakpoints"] == worker.list_breakpoints()["total"]
    assert state["breakpoints"] > 0
    assert state["clause_version"] == table.version
    assert state["stop_reason"] == "测试停机"


def test_shutdown_reports_remaining_in_flight_when_timeout(tmp_path, worker, events, runtime):
    """排空超时：报告里要写清还有几条在途判定没跑完（不假装都结束了）。"""
    thread, _, release = _start_slow_judgement(worker, events)
    try:
        report = runtime.shutdown(reason="测试超时停机", timeout=0.2)
        assert report.in_flight_finished is False
        assert report.in_flight_remaining == 1
    finally:
        release.set()
        thread.join(10)


def test_shutdown_reason_from_signal_is_recorded_in_state_file(tmp_path, runtime):
    """信号触发的停机：原因写进运行状态文件（运维看得到「为什么停的」）。"""
    runtime.request_shutdown(reason="收到 SIGTERM")

    report = runtime.shutdown(timeout=5)

    assert report.reason == "收到 SIGTERM"
    state = json.loads(Path(report.state_path).read_text(encoding="utf-8"))
    assert state["stop_reason"] == "收到 SIGTERM"
    assert state["stopped_at"]


def test_shutdown_is_idempotent(runtime):
    """重复停机只收尾一次，第二次拿到同一份报告。"""
    first = runtime.shutdown(reason="第一次")
    second = runtime.shutdown(reason="第二次")

    assert first is second
    assert second.reason == "第一次"


def test_shutdown_sets_the_event_and_stops_the_watcher(tmp_path, table, worker, runtime):
    """停机事件置位；批次监听线程停掉。"""
    runtime.watcher.start()
    assert runtime.watcher.running

    runtime.shutdown(reason="测试停机")

    assert runtime.shutdown_event.is_set()
    assert not runtime.watcher.running


# —— 落盘 ——


def test_runtime_state_file_records_version_and_counts(tmp_path, worker):
    """运行状态文件：条款表版本、库路径、住院与断点条数都在。"""
    payload = build_runtime_state(db_path=worker.db_path, clause_version="2026.12.01")
    written = write_runtime_state(tmp_path / "data" / "runtime-state.json", payload)

    stored = json.loads(written.read_text(encoding="utf-8"))
    assert stored["clause_version"] == "2026.12.01"
    assert stored["db_path"] == str(worker.db_path)
    assert stored["visits"] == 0
    assert stored["breakpoints"] == 0
    assert stored["updated_at"]


def test_checkpoint_database_merges_wal_into_main_file(tmp_path, worker):
    """WAL checkpoint：状态并回主库文件。"""
    from csqc.db import session

    with session(worker.db_path) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO visits (visit_no, batch_no) VALUES ('1', 'B')"
        )

    assert checkpoint_database(worker.db_path) is True
    # checkpoint 之后主库文件自己能读到那行。
    with session(worker.db_path) as connection:
        count = int(
            connection.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
        )
    assert count == 1


def test_checkpoint_database_on_missing_file_returns_false(tmp_path):
    """库文件不在位：checkpoint 返回 False，不抛异常。"""
    assert checkpoint_database(tmp_path / "no-such.db") is False


# —— SSE 收尾 ——


def test_sse_stream_ends_with_shutdown_frame_when_event_set(tmp_path, table, worker):
    """停机事件置位后，SSE 连接发一帧 shutdown 并自己断开。"""
    from fastapi.testclient import TestClient

    from csqc.service.app import create_app

    stop = threading.Event()
    stop.set()
    app = create_app(worker=worker, shutdown_event=stop)

    with TestClient(app) as client:
        with client.stream("GET", "/api/stream") as response:
            assert response.status_code == 200
            text = "".join(response.iter_text())

    assert "event: shutdown" in text
    assert "服务正在停止" in text


# —— 信号接管 ——


class _FakeServer:
    """只提供 uvicorn 那个信号上下文管理器接口的假服务器。"""

    def __init__(self) -> None:
        self.entered = 0

    @contextlib.contextmanager
    def capture_signals(self):
        """模拟 uvicorn 的信号上下文。"""
        self.entered += 1
        yield


def test_install_signal_handlers_takes_over_sigterm():
    """接管 SIGTERM / SIGINT：处理器在 uvicorn 装完之后换上我们自己的。"""
    server = _FakeServer()
    received = []

    previous_term = signal.getsignal(signal.SIGTERM)
    previous_int = signal.getsignal(signal.SIGINT)
    try:
        assert install_signal_handlers(server, lambda s, f: received.append(s)) is True

        with server.capture_signals():
            assert signal.getsignal(signal.SIGTERM) is not previous_term
            assert signal.getsignal(signal.SIGINT) is not previous_int
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)


def test_install_signal_handlers_declines_off_main_thread():
    """不在主线程时不接管（装不了信号处理器），返回 False。"""
    server = _FakeServer()
    result = {}

    def worker():
        result["value"] = install_signal_handlers(server, lambda s, f: None)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(5)

    assert result["value"] is False


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
