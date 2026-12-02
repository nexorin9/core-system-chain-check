"""取数适配层 B（HIS / EMR Oracle 只读视图）的验收测试。

守四件事：

1. **正常取数**：四张视图按院内固定列序读出，产出与其他适配层同一份内部结构；
2. **增量水位**：按 ``doc_time`` / ``order_time`` / ``report_time`` 取增量，
   重复运行不重复取、不重复入边；
3. **失败路径可读**：连不上、视图或列被改名、字符集不对、只读账号没权限——
   四类都要给院内人看得懂的错误，并保留上次成功快照；
4. **凭据不硬编码**：DSN、账号、口令只从环境变量读，代码与测试里都不写死。

本文件里的 :class:`FakeOracle` 是**测试替身**，只在本测试层使用；正式对接
是院内 HIS / EMR 的只读视图，连接由 :func:`default_connection_factory` 用
Oracle 官方驱动建立。
"""

from __future__ import annotations

import importlib.util
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from csqc.ingest.base import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_STALE,
    AdapterError,
    assert_event_contract,
)
from csqc.ingest.db_view import (
    SOURCE,
    VIEW_COLUMNS,
    DbViewAdapter,
    default_connection_factory,
    oracle_error_code,
    parse_dsn,
    translate_db_error,
)
from csqc.ingest.snapshot import SnapshotStore
from csqc.rules.table import load_table

#: 替身里用的样例数据：列序与 VIEW_COLUMNS 完全一致。
#: 日期列按 Oracle DATE 的行为给 ``datetime`` 对象（驱动就是这么返回的）。
VISIT_ROWS: List[Dict[str, Any]] = [
    {
        "visit_no": "0000123456",
        "dept_code": "GK",
        "in_time": datetime(2026, 11, 20, 9, 0, 0),
        "out_time": None,
        "in_dept": "骨科",
        "status": "in_hospital",
    }
]

DOC_ROWS: List[Dict[str, Any]] = [
    {
        "doc_id": "DOC-1",
        "visit_no": "123456",
        "doc_type": "术前讨论记录表",
        "template_code": "PREOP_DISCUSS",
        "doc_time": datetime(2026, 11, 28, 9, 30, 0),
        "staff_code": "S001",
        "title": "术前讨论记录",
    },
    {
        "doc_id": "DOC-2",
        "visit_no": "123456",
        "doc_type": "病程记录",
        "template_code": "WARD_ROUND",
        "doc_time": datetime(2026, 11, 28, 10, 0, 0),
        "staff_code": "S002",
        "title": "日常病程记录",
    },
    {
        "doc_id": "DOC-3",
        "visit_no": "123456",
        "doc_type": "某某记录",
        "template_code": "",
        "doc_time": datetime(2026, 11, 28, 11, 0, 0),
        "staff_code": "S003",
        "title": "归不上位的文书",
    },
]

ORDER_ROWS: List[Dict[str, Any]] = [
    {
        "order_no": "ORD-1",
        "visit_no": "123456",
        "order_time": datetime(2026, 11, 28, 8, 0, 0),
        "order_type": "手术医嘱",
        "surgeon_code": "S004",
    }
]

CRITICAL_ROWS: List[Dict[str, Any]] = [
    {
        "lab_result_id": "LAB-1",
        "visit_no": "123456",
        "report_time": datetime(2026, 11, 29, 13, 0, 0),
        "receive_time": datetime(2026, 11, 29, 13, 5, 0),
        "handle_time": datetime(2026, 11, 29, 13, 20, 0),
        "check_staff": "S005",
        "receive_staff": "S006",
    }
]


class FakeOracleError(Exception):
    """模拟 Oracle 驱动异常（带错误码）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class FakeCursor:
    """游标替身：按视图固定列序返回行，并按水位过滤。"""

    def __init__(self, oracle: "FakeOracle") -> None:
        self._oracle = oracle
        self._rows: List[Tuple[Any, ...]] = []

    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> None:
        self._oracle.executed.append((sql, dict(params or {})))
        view = self._view_of(sql)
        error = self._oracle.errors.get(view)
        if error is not None:
            raise error
        rows = list(self._oracle.rows.get(view, []))
        watermark = (params or {}).get("wm")
        if watermark is not None:
            column = self._watermark_column_of(sql)
            rows = [row for row in rows if row[column] > watermark]
        # 按视图固定列序拼行；数据里缺的列就不拼（模拟视图列被改过）。
        self._rows = [
            tuple(row[column] for column in VIEW_COLUMNS[view] if column in row)
            for row in rows
        ]

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return list(self._rows)

    def close(self) -> None:
        return None

    @staticmethod
    def _view_of(sql: str) -> str:
        for view in VIEW_COLUMNS:
            if f"FROM {view}" in sql:
                return view
        raise AssertionError(f"取数 SQL 里认不出视图：{sql}")

    @staticmethod
    def _watermark_column_of(sql: str) -> str:
        marker = "WHERE "
        start = sql.index(marker) + len(marker)
        end = sql.index(" > ", start)
        return sql[start:end].strip()


class FakeConnection:
    """连接替身。"""

    def __init__(self, oracle: "FakeOracle") -> None:
        self._oracle = oracle

    def cursor(self) -> FakeCursor:
        return FakeCursor(self._oracle)

    def close(self) -> None:
        self._oracle.closed = True


class FakeOracle:
    """本地替身：按 Oracle 行为返回固定列序的行，可按视图抛错。

    只在测试数据层使用，不是最终对接方式。
    """

    def __init__(
        self,
        rows: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        errors: Optional[Dict[str, Exception]] = None,
        connect_error: Optional[Exception] = None,
    ) -> None:
        self.rows = rows if rows is not None else {
            "v_ip_visit": VISIT_ROWS,
            "v_ip_doc": DOC_ROWS,
            "v_ip_order": ORDER_ROWS,
            "v_lab_critical_result": CRITICAL_ROWS,
        }
        self.errors = errors or {}
        self.connect_error = connect_error
        self.executed: List[Tuple[str, Dict[str, Any]]] = []
        self.closed = False

    def connect(self) -> FakeConnection:
        if self.connect_error is not None:
            raise self.connect_error
        return FakeConnection(self)

    def factory(self, dsn: str, user: str, password: str) -> FakeConnection:
        """连接工厂（注入适配器用）。"""
        return self.connect()


@pytest.fixture(scope="module")
def table():
    return load_table()


@pytest.fixture()
def oracle():
    return FakeOracle()


@pytest.fixture()
def store(tmp_path):
    return SnapshotStore(tmp_path / "snapshots")


def _adapter(table, oracle, store=None):
    return DbViewAdapter(
        "oracle+oracledb://readonly_qc@his-db.intra:1521/HISPROD",
        "readonly_qc",
        "口令从环境变量来",
        table,
        connection_factory=oracle.factory,
        store=store,
    )


# —— 正常取数 ——


def test_reads_all_four_views(table, oracle, store):
    result = _adapter(table, oracle, store).fetch()
    assert result.status == STATUS_OK
    assert result.is_ok
    assert result.errors == []
    assert len(oracle.executed) == 4, "四张视图都要取"


def test_events_follow_the_internal_contract(table, oracle, store):
    result = _adapter(table, oracle, store).fetch()
    assert_event_contract(result.events)


def test_doc_events_are_placed_by_template_code_first(table, oracle, store):
    """模板码优先于文书类型名：DOC-2 的类型名是「病程记录」，但模板码是查房。"""
    result = _adapter(table, oracle, store).fetch()
    kinds = {event.doc_id: event.node_kind for event in result.events}
    assert kinds["DOC-1"] == "preop_discussion"
    assert kinds["DOC-2"] == "ward_round"


def test_order_and_critical_value_events(table, oracle, store):
    result = _adapter(table, oracle, store).fetch()
    by_doc = {event.doc_id: event for event in result.events}
    assert by_doc["ORD-1"].node_kind == "surgery_order"
    assert by_doc["ORD-1"].event_time.strftime("%Y-%m-%d %H:%M:%S") == (
        "2026-11-28 08:00:00"
    )
    assert by_doc["ORD-1"].staff_code == "S004"
    assert by_doc["LAB-1-report"].node_kind == "critical_value_report"
    assert by_doc["LAB-1-receive"].node_kind == "critical_value_receive"
    assert by_doc["LAB-1-handle"].node_kind == "critical_value_handle"
    assert by_doc["LAB-1-receive"].staff_code == "S006"


def test_visit_no_is_normalised(table, oracle, store):
    result = _adapter(table, oracle, store).fetch()
    assert {event.visit_no for event in result.events} == {"123456"}
    assert result.meta["visits"][0]["visit_no"] == "123456"


def test_unplaceable_doc_is_counted_not_dropped(table, oracle, store):
    result = _adapter(table, oracle, store).fetch()
    assert result.stats.unplaced_events == 1
    assert any("DOC-3" in note for note in result.stats.skipped_rows)
    assert "DOC-3" not in {event.doc_id for event in result.events}


def test_source_ref_points_back_to_the_view(table, oracle, store):
    result = _adapter(table, oracle, store).fetch()
    refs = {event.source_ref for event in result.events}
    assert "db_view:v_ip_doc#DOC-1" in refs
    assert "db_view:v_ip_order#ORD-1" in refs
    assert any(ref.startswith("db_view:v_lab_critical_result#LAB-1#") for ref in refs)


# —— 增量水位 ——


def test_watermark_is_recorded_and_reused(table, oracle, store):
    adapter = _adapter(table, oracle, store)
    first = adapter.fetch()
    assert first.events
    snapshot = store.load(SOURCE)
    assert snapshot is not None
    assert snapshot.watermark["v_ip_doc"] == "2026-11-28 11:00:00"
    assert snapshot.watermark["v_ip_order"] == "2026-11-28 08:00:00"
    assert snapshot.watermark["v_lab_critical_result"] == "2026-11-29 13:00:00"


def test_second_run_does_not_refetch_or_duplicate(table, oracle, store):
    """重复运行不重复取、不重复入边。"""
    first = _adapter(table, oracle, store).fetch()
    count_before = len(first.events)
    oracle.executed.clear()

    second = _adapter(table, oracle, store).fetch()
    assert second.events == [], "水位之后没有新数据，不应重复取回"
    doc_sql = next(
        sql for sql, _ in oracle.executed if "FROM v_ip_doc" in sql
    )
    assert "WHERE doc_time > :wm" in doc_sql
    assert count_before > 0


def test_watermark_does_not_advance_on_failure(table, store):
    """取数失败期间水位不推进，恢复后补齐那段数据。"""
    good = FakeOracle()
    _adapter(table, good, store).fetch()
    snapshot_before = store.load(SOURCE).watermark

    broken = FakeOracle(connect_error=FakeOracleError("ORA-12154", "无法解析"))
    result = _adapter(table, broken, store).fetch()
    assert result.status == STATUS_STALE
    assert store.load(SOURCE).watermark == snapshot_before


# —— 失败路径 ——


def test_connection_failure_is_readable(table, store):
    broken = FakeOracle(connect_error=FakeOracleError("ORA-12154", "TNS: 解析失败"))
    result = _adapter(table, broken, store).fetch()
    assert result.status == STATUS_FAILED
    assert result.is_failed
    assert "连不上数据库服务" in result.errors[0]
    assert "ORA-12154" in result.errors[0]


def test_view_renamed_is_readable(table, store):
    """视图被改名：ORA-00942 要点名是哪个视图。"""
    broken = FakeOracle(
        errors={"v_ip_doc": FakeOracleError("ORA-00942", "表或视图不存在")}
    )
    result = _adapter(table, broken, store).fetch()
    assert result.status == STATUS_FAILED
    assert "v_ip_doc" in result.errors[0]
    assert "视图不存在" in result.errors[0]


def test_column_renamed_is_readable(table, store):
    """视图列被改名：ORA-00904。"""
    broken = FakeOracle(
        errors={"v_ip_doc": FakeOracleError("ORA-00904", "无效标识符")}
    )
    result = _adapter(table, broken, store).fetch()
    assert "列被改名" in result.errors[0]


def test_readonly_account_without_permission_is_readable(table, store):
    """只读账号没权限：ORA-01031。"""
    broken = FakeOracle(
        errors={"v_ip_order": FakeOracleError("ORA-01031", "权限不足")}
    )
    result = _adapter(table, broken, store).fetch()
    assert "权限" in result.errors[0]
    assert "授权" in result.errors[0]


def test_non_utf8_charset_is_refused(table, store):
    """会话字符集不是 UTF-8 时不做猜解码，直接判失败。"""
    rows = [dict(row) for row in DOC_ROWS]
    rows[0]["title"] = "术前讨论记录㿝".encode("gb18030")
    broken = FakeOracle(rows={"v_ip_doc": rows})
    result = _adapter(table, broken, store).fetch()
    assert result.status == STATUS_FAILED
    assert "字符集不是 UTF-8" in result.errors[0]


def test_column_count_mismatch_is_reported(table, store):
    """视图列数变了（被改过）要能查出来。"""
    rows = [dict(row) for row in DOC_ROWS]
    del rows[0]["title"]
    broken = FakeOracle(rows={"v_ip_doc": rows})
    result = _adapter(table, broken, store).fetch()
    assert "列数与院内视图规范不符" in result.errors[0]


def test_stale_snapshot_is_kept_and_marked(table, store):
    """取数失败保留上次成功快照，并标 stale 起点。"""
    _adapter(table, FakeOracle(), store).fetch()
    broken = FakeOracle(connect_error=FakeOracleError("ORA-12541", "无监听器"))
    result = _adapter(table, broken, store).fetch()
    assert result.status == STATUS_STALE
    assert result.is_stale
    assert result.stale_since is not None
    assert result.events, "失败时仍按最后一次成功快照显示"
    assert "起不可用" in result.summary()
    assert "最后快照" in result.summary()


def test_failure_without_snapshot_reports_failed(table, store):
    """从来没有成功过就失败：状态是 failed，不是 stale，也不假装有数据。"""
    broken = FakeOracle(connect_error=FakeOracleError("ORA-01017", "用户名或口令无效"))
    result = _adapter(table, broken, store).fetch()
    assert result.status == STATUS_FAILED
    assert result.events == []
    assert "账号或密码无效" in result.errors[0]


# —— DSN 与凭据 ——


def test_dsn_parsing():
    parts = parse_dsn("oracle+oracledb://readonly_qc@his-db.intra:1521/HISPROD")
    assert parts["host"] == "his-db.intra"
    assert parts["port"] == "1521"
    assert parts["service"] == "HISPROD"
    assert parts["user"] == "readonly_qc"

    plain = parse_dsn("his-db.intra:1521/HISPROD")
    assert plain["host"] == "his-db.intra"
    assert plain["service"] == "HISPROD"


def test_bad_dsn_gives_readable_error():
    with pytest.raises(AdapterError) as excinfo:
        parse_dsn("这不是一个 DSN")
    assert "无法解析 HIS_DB_DSN" in str(excinfo.value)


def test_from_env_requires_all_three_credentials(table):
    with pytest.raises(AdapterError) as excinfo:
        DbViewAdapter.from_env(table, env={"HIS_DB_DSN": "x"})
    message = str(excinfo.value)
    assert "HIS_DB_USER" in message
    assert "HIS_DB_PASSWORD" in message
    assert "环境变量" in message


def test_from_env_builds_adapter_without_hardcoded_secret(table):
    adapter = DbViewAdapter.from_env(
        table,
        env={
            "HIS_DB_DSN": "oracle+oracledb://u@h:1521/S",
            "HIS_DB_USER": "u",
            "HIS_DB_PASSWORD": "口令",
        },
    )
    assert adapter.user == "u"
    assert adapter.password == "口令"
    assert adapter.connection_factory is default_connection_factory


def test_credentials_are_not_hardcoded_in_source():
    """模块源码里不得出现示例 DSN、示例账号或写死的口令。"""
    source = Path(
        Path(__file__).resolve().parents[1] / "src" / "csqc" / "ingest" / "db_view.py"
    ).read_text(encoding="utf-8")
    for forbidden in ("his-db.intra", "readonly_qc", "HISPROD", "qc-issue.intra"):
        assert forbidden not in source, f"源码里出现了写死的凭据片段：{forbidden}"
    literal_password = re.search(
        r"password\s*=\s*[\"'][^\"']+[\"']", source
    )
    assert literal_password is None, "源码里不得给口令写死字面量"


def test_oracle_error_code_extraction():
    assert oracle_error_code(FakeOracleError("ORA-01031", "权限不足")) == "ORA-01031"
    assert oracle_error_code(RuntimeError("ORA-00942: 表或视图不存在")) == "ORA-00942"
    assert oracle_error_code(RuntimeError("普通错误")) == ""


def test_translate_db_error_keeps_code_in_detail():
    error = translate_db_error(FakeOracleError("ORA-00942", "表或视图不存在"), "v_ip_doc")
    assert "ORA-00942" in error.detail
    assert "v_ip_doc" in error.message


def test_thin_mode_driver_code_is_mapped():
    """thin 模式驱动的 DPY 码只出现在消息里，也要能翻译。"""
    error = RuntimeError(
        "DPY-6005: cannot connect to database (CONNECTION_ID=xxx).\n"
        "[Errno 61] Connection refused"
    )
    assert oracle_error_code(error) == "DPY-6005"
    translated = translate_db_error(error)
    assert "连不上数据库服务" in translated.message


def test_real_driver_reports_unreachable_database_readably():
    """正式驱动（不是替身）连不可达地址时，错误要能照着排查。

    这条测试走的是真 ``oracledb`` 驱动与真 DSN 解析，只验证失败路径的
    可读性——院内真实凭据本轮未开放。
    """
    import socket

    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", 1)) == 0:
            pytest.skip("该端口有服务在监听，跳过不可达场景")
    if importlib.util.find_spec("oracledb") is None:
        pytest.skip("未安装 Oracle 驱动，跳过真实驱动路径")

    with pytest.raises(AdapterError) as excinfo:
        default_connection_factory(
            "oracle+oracledb://u@127.0.0.1:1/NOSUCH", "u", "口令"
        )
    message = str(excinfo.value)
    assert "连不上数据库服务" in message
    assert "127.0.0.1:1/NOSUCH" in message, "错误里要写清连的是哪台哪台哪个服务"
