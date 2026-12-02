"""三路一致性：同一份事实在三条取数通道下产出逐字段相等的内部结构。

三条入站通道：

============  ============================================================
通道           同一份事实怎么送进来
============  ============================================================
投递通道       批次 xlsx（``tests/samples/conformance_batch.xlsx``），
              「书写人工号」列写的是**主数据员工号** ``MDM-000123``
只读视图通道   HIS / EMR 的 ``v_ip_doc.staff_code`` 写的是 **HIS 工号** ``S001``
主数据通道     MDM ``/api/v1/staff`` 给出两个编号的对照表与医师级别
============  ============================================================

**同一个人两套编号**，所以「同一份事实」在三条通道上的写法本来就不一样。
主数据适配层把人绑上之后，三条通道的事实必须**逐字段相等**——否则判定内核
拿到的就是两套互相打架的住院数据。

比较的是归一后的事实（:func:`csqc.ingest.base.canonical_fact`）：

* ``visit_no`` 去补零后相等；
* ``template_code`` 归一到该制度节点的规范模板码；
* ``staff_code`` 取**绑定后**的 HIS 工号；
* ``source_ref`` **不参与比较**——它按设计就带通道信息。

本文件里的 Oracle 替身与 MDM 替身都只在**测试数据层**使用；正式对接是院内
HIS / EMR 只读视图与主数据 MDM 接口。
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from csqc.ingest.base import (
    STATUS_OK,
    assert_event_contract,
    canonical_facts,
)
from csqc.ingest.binding import (
    UNBOUND_REASON_PREFIX,
    StaffBindingTable,
    bind_events,
    unbound_reject_verdicts,
)
from csqc.ingest.db_view import VIEW_COLUMNS, DbViewAdapter
from csqc.ingest.file_drop import BatchFileAdapter
from csqc.ingest.mdm_api import DEPT_PATH, SOURCE as MDM_SOURCE
from csqc.ingest.mdm_api import STAFF_PATH, MdmApiAdapter
from csqc.models import NodeState

#: 样例批次清单（与 Oracle 替身、主数据替身说的是同一份事实）。
SAMPLE = Path(__file__).parent / "samples" / "conformance_batch.xlsx"

#: 替身令牌（只出现在测试里）。
TOKEN = "mdm-token-for-test"

#: 主数据里的人员（主键 ↔ 工号 ↔ 级别）。
STAFF_ITEMS: List[Dict[str, Any]] = [
    {
        "staff_pk": "MDM-000123",
        "his_code": "S001",
        "name": "示例医师甲",
        "level": "attending",
        "dept_code": "GK",
        "active": True,
        "effective_from": "2026-01-01",
    },
    {
        "staff_pk": "MDM-000124",
        "his_code": "S002",
        "name": "示例医师乙",
        "level": "chief",
        "dept_code": "GK",
        "active": True,
        "effective_from": "2026-01-01",
    },
    {
        "staff_pk": "MDM-000125",
        "his_code": "S003",
        "name": "示例医师丙",
        "level": "resident",
        "dept_code": "URO",
        "active": True,
        "effective_from": "2026-01-01",
    },
]

DEPT_ITEMS: List[Dict[str, Any]] = [
    {
        "dept_code": "GK",
        "dept_name": "骨科",
        "scope": [
            "preop_discussion",
            "surgery_order",
            "informed_consent",
            "surgery_record",
            "ward_round",
        ],
        "effective_from": "2026-01-01",
    }
]

#: 只读视图替身返回的行（列序与 ``VIEW_COLUMNS`` 完全一致）。
VISIT_ROWS: List[Tuple[Any, ...]] = [
    (
        "123456",
        "GK",
        datetime(2026, 11, 20, 9, 0),
        None,
        "骨科",
        "in_hospital",
    )
]

DOC_ROWS: List[Tuple[Any, ...]] = [
    (
        "DOC-0001",
        "123456",
        "术前讨论记录表",
        "PREOP_DISCUSS",
        datetime(2026, 11, 28, 9, 30),
        "S001",
        "术前讨论记录",
    ),
    (
        "DOC-0002",
        "123456",
        "日常病程记录",
        "WARD_ROUND",
        datetime(2026, 11, 28, 10, 0),
        "S999",
        "日常病程记录",
    ),
]

ORDER_ROWS: List[Tuple[Any, ...]] = [
    (
        "ORD-0001",
        "123456",
        datetime(2026, 11, 28, 8, 0),
        "手术医嘱",
        "S002",
    )
]

CRITICAL_ROWS: List[Tuple[Any, ...]] = []


class FakeCursor:
    """游标替身：按视图固定列序返回行。"""

    def __init__(self, rows_by_view: Dict[str, List[Tuple[Any, ...]]]) -> None:
        self._rows_by_view = rows_by_view
        self._rows: List[Tuple[Any, ...]] = []

    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> None:
        """执行取数 SQL（替身只认视图名，不做增量过滤）。"""
        for view in VIEW_COLUMNS:
            if f"FROM {view}" in sql:
                self._rows = list(self._rows_by_view.get(view, []))
                return
        raise AssertionError(f"取数 SQL 里认不出视图：{sql}")

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return list(self._rows)

    def close(self) -> None:
        return None


class FakeConnection:
    """连接替身。"""

    def __init__(self, rows_by_view: Dict[str, List[Tuple[Any, ...]]]) -> None:
        self._rows_by_view = rows_by_view

    def cursor(self) -> FakeCursor:
        return FakeCursor(self._rows_by_view)

    def close(self) -> None:
        return None


def _connection_factory(dsn: str, user: str, password: str) -> FakeConnection:
    """连接工厂（注入适配器用）。"""
    return FakeConnection(
        {
            "v_ip_visit": VISIT_ROWS,
            "v_ip_doc": DOC_ROWS,
            "v_ip_order": ORDER_ROWS,
            "v_lab_critical_result": CRITICAL_ROWS,
        }
    )


@pytest.fixture()
def table():
    """条款表。"""
    from csqc.rules.table import load_table

    return load_table()


@pytest.fixture()
def batch_events(tmp_path, table):
    """投递通道：把样例批次清单放进投递目录，读成内部事件。"""
    inbox = tmp_path / "inbox" / "batch"
    inbox.mkdir(parents=True)
    shutil.copy(SAMPLE, inbox / SAMPLE.name)
    result = BatchFileAdapter(inbox, table).fetch()
    assert result.status == STATUS_OK
    return result


@pytest.fixture()
def db_events(table):
    """只读视图通道：Oracle 替身返回同一份事实。"""
    adapter = DbViewAdapter(
        "oracle+oracledb://readonly_qc@his-db.intra:1521/HISPROD",
        "readonly_qc",
        "口令从环境变量来",
        table,
        connection_factory=_connection_factory,
    )
    result = adapter.fetch()
    assert result.status == STATUS_OK
    return result


@pytest.fixture()
def mdm_result(mdm_server):
    """主数据通道：MDM 替身返回人员与科室主数据。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [{"items": DEPT_ITEMS, "next_cursor": ""}],
            STAFF_PATH: [{"items": STAFF_ITEMS, "next_cursor": ""}],
        }
    )
    adapter = MdmApiAdapter(server.base_url, TOKEN)
    result = adapter.fetch()
    assert result.status == STATUS_OK
    return result


@pytest.fixture()
def binding(mdm_result):
    """人员绑定表（取自主数据通道这一轮真取到的数据）。"""
    from csqc.ingest.mdm_api import parse_staff_items

    return StaffBindingTable(parse_staff_items(mdm_result.meta["staff"]))


# —— 三路一致性 ——


def test_三条通道_产出同一内部结构(batch_events, db_events, mdm_result):
    """三条通道的事件字段集合不多不少，都符合内部结构契约。"""
    assert_event_contract(batch_events.events)
    assert_event_contract(db_events.events)
    assert_event_contract(mdm_result.events)


def test_绑定后_投递通道与只读视图通道逐字段相等(
    batch_events,
    db_events,
    binding,
):
    """同一份事实，两条通道绑完人之后必须逐字段相等。"""
    batch_bound = bind_events(batch_events.events, binding)
    db_bound = bind_events(db_events.events, binding)

    facts_batch = canonical_facts(batch_bound.events)
    facts_db = canonical_facts(db_bound.events)

    assert facts_batch == facts_db
    assert len(facts_batch) == 3


def test_逐字段相等_住院号归一后一致(batch_events, db_events, binding):
    """住院号在投递表里是补零的、视图里是原样的，归一后要一样。"""
    batch_bound = bind_events(batch_events.events, binding)
    db_bound = bind_events(db_events.events, binding)

    by_doc_batch = {item["doc_id"]: item for item in canonical_facts(batch_bound.events)}
    by_doc_db = {item["doc_id"]: item for item in canonical_facts(db_bound.events)}

    assert by_doc_batch["DOC-0001"]["visit_no"] == "123456"
    assert by_doc_batch["DOC-0001"]["visit_no"] == by_doc_db["DOC-0001"]["visit_no"]


def test_逐字段相等_两套人员编号绑到同一个人(batch_events, db_events, binding):
    """投递表写主键、视图写工号，绑完必须指向同一个人、同一级别。"""
    batch_bound = bind_events(batch_events.events, binding)
    db_bound = bind_events(db_events.events, binding)

    batch_person = binding.resolve(batch_bound.events[0].staff_code)
    db_person = binding.resolve(db_bound.events[0].staff_code)

    assert batch_person is not None and db_person is not None
    assert batch_person.staff_pk == db_person.staff_pk == "MDM-000123"
    assert batch_person.level == db_person.level == "attending"
    assert batch_person.his_code == db_person.his_code == "S001"


def test_三路指向同一人_主数据通道给出同一套编号(mdm_result, binding):
    """主数据通道是这套编号的出处：主键、工号、级别与绑定表一致。"""
    staff_events = [
        event for event in mdm_result.events if event.node_kind == "staff_profile"
    ]
    assert len(staff_events) == len(STAFF_ITEMS)

    by_pk = {event.doc_id: event for event in staff_events}
    first = by_pk["STAFF-MDM-000123"]
    assert first.staff_code == "S001"
    assert first.template_code == "attending"

    resolved = binding.resolve("MDM-000123")
    assert resolved is not None
    assert resolved.his_code == first.staff_code
    assert resolved.level == first.template_code


def test_三路_模板码写法不同但归一后相等(batch_events, db_events, binding):
    """投递表不带模板码、视图带 PREOP_DISCUSS，归一到节点规范模板码后相等。"""
    batch_event = next(
        event for event in batch_events.events if event.doc_id == "DOC-0001"
    )
    db_event = next(event for event in db_events.events if event.doc_id == "DOC-0001")

    assert batch_event.template_code == ""
    assert db_event.template_code == "PREOP_DISCUSS"

    batch_bound = bind_events([batch_event], binding)
    db_bound = bind_events([db_event], binding)
    assert canonical_facts(batch_bound.events) == canonical_facts(db_bound.events)


def test_来源指针各通道不同_来源信息按设计保留(batch_events, db_events, mdm_result):
    """source_ref 带通道信息，各路不同才对；它不参与事实比较。"""
    refs = {
        event.source_ref.split(":")[0]
        for event in batch_events.events + db_events.events + mdm_result.events
    }
    assert refs == {"batch_xlsx", "db_view", "mdm_api"}


# —— 绑不上的人 ——


def test_绑不上的事实_两条通道都标黄且转拒判(batch_events, db_events, binding):
    """主数据里查不到的人：拒绝绑定，相关判定转拒判而不是判合规。"""
    batch_bound = bind_events(batch_events.events, binding)
    db_bound = bind_events(db_events.events, binding)

    assert len(batch_bound.unbound) == 1
    assert len(db_bound.unbound) == 1
    assert batch_bound.unbound[0].doc_id == db_bound.unbound[0].doc_id == "DOC-0002"
    assert batch_bound.unbound[0].key == db_bound.unbound[0].key == "S999"
    assert batch_bound.unbound[0].reason.startswith(UNBOUND_REASON_PREFIX)

    verdicts = unbound_reject_verdicts(
        batch_bound,
        rule_code="R7",
        rule_clause="三、查房制度 · 第 4 条",
    )
    assert len(verdicts) == 1
    assert verdicts[0].verdict == NodeState.REJECTED.value
    assert verdicts[0].missing_fields == ("staff_level",)


def test_绑不上的事实_两条通道仍逐字段相等(batch_events, db_events, binding):
    """绑不上不等于事实不一致：绑不上的那条两路写法也得一样。"""
    batch_bound = bind_events(batch_events.events, binding)
    db_bound = bind_events(db_events.events, binding)

    assert canonical_facts(batch_bound.events) == canonical_facts(db_bound.events)


# —— 脏数据不静默丢弃 ——


def test_投递通道_脏行计数上报不静默丢弃(batch_events):
    """样例里那条缺住院号的脏行要计数上报，不能悄悄消失。"""
    assert batch_events.stats.dirty_rows >= 1
    assert batch_events.stats.skipped_rows
    # 脏行没有变成一条事实。
    assert len(batch_events.events) == 3


def test_批次清单完整性核对通过(batch_events):
    """清单登记的住院都取到了事件，核对要通过。"""
    integrity = batch_events.meta["integrity"]
    assert integrity.ok
    assert integrity.summary() == "批次清单完整性核对通过"


def test_主数据通道_源标识可区分(batch_events, db_events, mdm_result):
    """三条通道的源标识不同，页面摘要条才分得清哪个源坏了。"""
    assert batch_events.source == "batch_xlsx"
    assert db_events.source == "his_db_view"
    assert mdm_result.source == MDM_SOURCE
