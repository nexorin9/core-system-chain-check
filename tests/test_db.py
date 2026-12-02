"""本地库（SQLite）建表与基础读写的验收。

常驻服务的判定结果、断点状态与待重发队列都要落在进程之外，因此这层必须
先立住：**表齐、幂等、不静默丢数据**。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from csqc.db import (
    DB_FILENAME,
    connect,
    fetch_doc_events,
    fetch_visits,
    init_db,
    insert_doc_events,
    insert_edges,
    record_run,
    table_names,
    upsert_visit,
)

EXPECTED_TABLES = {
    "visits",
    "doc_events",
    "edges",
    "breakpoints",
    "breakpoint_state",
    "outbox",
    "audit_log",
    "runs",
}


@pytest.fixture
def db_path(tmp_path) -> Path:
    return tmp_path / DB_FILENAME


@pytest.fixture
def connection(db_path):
    conn = init_db(db_path)
    yield conn
    conn.close()


def test_init_db_creates_every_table(connection):
    assert EXPECTED_TABLES.issubset(set(table_names(connection)))


def test_init_db_is_idempotent(db_path):
    """常驻服务每次启动都建表一遍，不能报错也不能改结构。"""
    first = init_db(db_path)
    columns = [row[1] for row in first.execute("PRAGMA table_info(doc_events)")]
    first.close()
    second = init_db(db_path)
    again = [row[1] for row in second.execute("PRAGMA table_info(doc_events)")]
    second.close()
    assert columns == again


def test_connect_creates_parent_directory(tmp_path):
    target = tmp_path / "nested" / "dir" / DB_FILENAME
    conn = connect(target)
    conn.close()
    assert target.parent.is_dir()


def test_upsert_visit_inserts_then_updates(connection):
    upsert_visit(connection, "123456", dept_code="骨科", in_time="2026-11-20 08:00:00")
    upsert_visit(connection, "123456", out_time="2026-12-01 09:00:00", status="在院")
    visits = fetch_visits(connection)
    assert len(visits) == 1
    assert visits[0]["dept_code"] == "骨科", "空值不该把已有科室抹掉"
    assert visits[0]["out_time"] == "2026-12-01 09:00:00"
    assert visits[0]["status"] == "在院"


def test_insert_doc_events_is_idempotent(connection):
    events = [
        {
            "visit_no": "123456",
            "doc_id": "DOC-0001",
            "node_kind": "preop_discussion",
            "event_time": "2026-11-28 09:30:00",
            "staff_code": "D001",
            "template_code": "T01",
            "amend_flag": False,
            "source_ref": "batch_xlsx:batch_sample.xlsx#行3",
        }
    ]
    assert insert_doc_events(connection, events) == 1
    assert insert_doc_events(connection, events) == 0, "同一条事件重复投递不重复入库"
    assert len(fetch_doc_events(connection)) == 1
    assert len(fetch_doc_events(connection, "123456")) == 1


def test_fetch_doc_events_can_filter_by_visit(connection):
    insert_doc_events(
        connection,
        [
            {"visit_no": "1", "doc_id": "A", "node_kind": "n", "event_time": "t"},
            {"visit_no": "2", "doc_id": "B", "node_kind": "n", "event_time": "t"},
        ],
    )
    assert len(fetch_doc_events(connection, "1")) == 1
    assert len(fetch_doc_events(connection, "2")) == 1
    assert len(fetch_doc_events(connection, "3")) == 0


def test_amend_flag_is_stored_as_integer(connection):
    insert_doc_events(
        connection,
        [{"visit_no": "1", "doc_id": "A", "node_kind": "n", "amend_flag": True}],
    )
    row = fetch_doc_events(connection, "1")[0]
    assert row["amend_flag"] == 1


def test_insert_edges_is_idempotent(connection):
    edge = {
        "visit_no": "123456",
        "from_kind": "preop_discussion",
        "relation": "precedes",
        "to_kind": "surgery_order",
        "left_time_field": "doc_time",
        "right_time_field": "order_time",
        "rule_code": "R1",
    }
    assert insert_edges(connection, [edge]) == 1
    assert insert_edges(connection, [edge]) == 0
    rows = connection.execute("SELECT * FROM edges").fetchall()
    assert len(rows) == 1
    assert rows[0]["relation"] == "precedes"


def test_record_run_keeps_stats_as_json(connection):
    run_id = record_run(
        connection,
        batch_no="B2026W48",
        source="batch_xlsx",
        status="ok",
        stats={"断点": 2, "合规": 2},
        started_at="2026-11-30 09:00:00",
        finished_at="2026-11-30 09:00:03",
    )
    assert run_id > 0
    row = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert row["batch_no"] == "B2026W48"
    assert "断点" in row["stats"], "统计要存成可读的 JSON 而不是散列"
