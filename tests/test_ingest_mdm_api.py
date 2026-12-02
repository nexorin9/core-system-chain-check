"""取数适配层 C（院内主数据 MDM 正式接口）的验收测试。

守四件事：

1. **正常取数**：科室与人员两个 GET 取回来，主数据条目并入**同一内部结构**，
   人员级别与科室适用范围解析到位；
2. **失败路径可读**：401 未授权 / 分页游标 / 返回空列表 / 超时——四类都要给
   院内人看得懂的错误，并降级为「沿用上次成功快照并标黄」，不静默改数据；
3. **人员双键绑定**：MDM 人员主键与 HIS 工号绑到同一个人；绑不上就**拒绝
   绑定**（不猜、不按姓名模糊匹配），相关判定转拒判并说明「人员无法绑定」；
4. **凭据不硬编码**：基址与令牌只从环境变量读，代码与测试里都不写死。

本文件用的是 :class:`tests.conftest.FakeMdmServer`——跑在本机回环地址上的
**测试替身**，只作测试数据层；正式对接是院内主数据 MDM 的两个 GET 接口。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from csqc.ingest.base import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_STALE,
    AdapterError,
    assert_event_contract,
)
from csqc.ingest.binding import (
    UNBOUND_REASON_PREFIX,
    StaffBindingTable,
    StaffRecord,
    bind_events,
    unbound_reject_verdicts,
)
from csqc.ingest.mdm_api import (
    DEPT_PATH,
    NODE_DEPT_PROFILE,
    NODE_STAFF_PROFILE,
    SOURCE,
    STAFF_PATH,
    MdmApiAdapter,
    master_data_events,
    parse_staff_items,
    status_hint,
)
from csqc.ingest.snapshot import SnapshotStore
from csqc.models import NodeState

#: 替身用的令牌（只出现在测试里；产品代码只从环境变量读）。
TOKEN = "mdm-token-for-test"


@pytest.fixture()
def table():
    """条款表（归位与主数据适用范围共用）。"""
    from csqc.rules.table import load_table

    return load_table()


@pytest.fixture()
def store(tmp_path):
    """快照存储（降级回退用）。"""
    return SnapshotStore(tmp_path / "snapshots")


def _adapter(server, store=None, **kwargs) -> MdmApiAdapter:
    """按替身服务装配适配器。"""
    return MdmApiAdapter(
        server.base_url,
        TOKEN,
        store=store,
        **kwargs,
    )


# —— 正常取数 ——


def test_正常取数_主数据条目并入同一内部结构(mdm_server, staff_page, dept_page):
    """科室与人员条目都落进 VisitDocEvent，字段不多不少。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page()],
        }
    )
    result = _adapter(server).fetch()

    assert result.status == STATUS_OK
    assert result.source == SOURCE
    assert result.errors == []

    # 1 个科室 + 1 个人员 = 2 条主数据条目。
    assert len(result.events) == 2
    assert_event_contract(result.events)

    kinds = [event.node_kind for event in result.events]
    assert kinds == [NODE_DEPT_PROFILE, NODE_STAFF_PROFILE]


def test_正常取数_解析科室适用范围与人员级别(mdm_server, staff_page, dept_page):
    """适用范围与级别医师判定都要解析出来（查房频次条款靠它）。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page(scope=["preop_discussion", "surgery_order"])],
            STAFF_PATH: [staff_page(level="chief", his_code="S002")],
        }
    )
    result = _adapter(server).fetch()

    assert result.meta["dept_scope"]["GK"] == ["preop_discussion", "surgery_order"]
    assert result.meta["staff_levels"]["MDM-000123"] == "chief"

    staff_event = result.events[1]
    assert staff_event.staff_code == "S002"
    assert staff_event.template_code == "chief"
    assert staff_event.source_ref == f"mdm_api:{STAFF_PATH}#MDM-000123"


def test_请求带_bearer_令牌且走正式路径(mdm_server, staff_page, dept_page):
    """认证头、接口路径、分页参数都要对。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page()],
        }
    )
    _adapter(server).fetch()

    dept_requests = server.requests_for(DEPT_PATH)
    assert dept_requests, "科室接口没有被调用"
    assert dept_requests[0]["authorization"] == f"Bearer {TOKEN}"
    assert dept_requests[0]["accept"] == "application/json"
    assert dept_requests[0]["limit"]


def test_人员条目缺主键_跳过并计数不静默丢弃(staff_page):
    """没有主键的人员条目没法参与绑定，跳过但计数上报。"""
    from csqc.ingest.base import IngestStats

    stats = IngestStats()
    records = parse_staff_items(
        [{"his_code": "S001", "level": "attending"}, staff_page()["items"][0]],
        stats,
    )
    assert len(records) == 1
    assert stats.dirty_rows == 1
    assert stats.skipped_rows


def test_科室条目缺编码_跳过并计数(mdm_server, staff_page, dept_page):
    """科室条目没有编码就没法判适用范围，跳过但要计数。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [
                {
                    "items": [{"dept_name": "骨科"}],
                    "next_cursor": "",
                }
            ],
            STAFF_PATH: [staff_page()],
        }
    )
    result = _adapter(server).fetch()

    assert result.status == STATUS_OK
    assert result.stats.dirty_rows == 1
    assert result.stats.skipped_rows


def test_主数据一对多_取数结果里标出来(mdm_server, staff_page, dept_page):
    """同一个工号挂两个人：取数结果里要能看出主数据待清理。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [
                {
                    "items": [
                        {
                            "staff_pk": "MDM-000123",
                            "his_code": "S001",
                            "name": "甲",
                            "level": "attending",
                            "dept_code": "GK",
                        },
                        {
                            "staff_pk": "MDM-000456",
                            "his_code": "S001",
                            "name": "乙",
                            "level": "resident",
                            "dept_code": "GK",
                        },
                    ],
                    "next_cursor": "",
                }
            ],
        }
    )
    result = _adapter(server).fetch()

    assert result.meta["ambiguous_keys"] == ["S001"]


def test_凭据不硬编码_源码里没有写死的院内地址与令牌():
    """基址与令牌只能从环境变量进来，源码里不写死院内地址。"""
    from csqc.ingest import mdm_api as mdm_api_module

    source = Path(mdm_api_module.__file__).read_text(encoding="utf-8")
    for literal in ("mdm.intra", "http://mdm", "Bearer mdm-"):
        assert literal not in source


# —— 失败路径 ——


def test_401_未授权_报错并降级为上次快照(mdm_server, staff_page, dept_page, store):
    """先成功一次再 401：应回退到快照并标陈旧，而不是报 failed。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page()],
        }
    )
    adapter = _adapter(server, store=store)
    first = adapter.fetch()
    assert first.status == STATUS_OK
    assert len(first.events) == 2

    server.status_by_path[STAFF_PATH] = 401
    second = adapter.fetch()

    assert second.status == STATUS_STALE
    assert second.stale_since is not None
    assert any("未授权" in message for message in second.errors)
    # 快照里的数据还在，页面不会因为一次 401 就白屏。
    assert len(second.events) == 2


def test_401_无快照时状态为失败且消息可读(mdm_server, staff_page, dept_page):
    """没有成功过就没有快照可退，状态是 failed 并说清原因。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page()],
        }
    )
    server.status_by_path[STAFF_PATH] = 401
    result = _adapter(server).fetch()

    assert result.status == STATUS_FAILED
    assert result.events == []
    assert any("MDM_TOKEN" in message for message in result.errors)


def test_分页_按游标把人员翻完(mdm_server, staff_page, dept_page):
    """游标分页要翻到底，三页人员一条不少。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [
                staff_page(cursor="c1", staff_pk="MDM-000123", his_code="S001"),
                staff_page(cursor="c2", staff_pk="MDM-000124", his_code="S002"),
                staff_page(cursor="", staff_pk="MDM-000125", his_code="S003"),
            ],
        }
    )
    result = _adapter(server).fetch()

    assert result.status == STATUS_OK
    assert result.meta["pages"]["staff"] == 3
    assert result.meta["staff_levels"] == {
        "MDM-000123": "attending",
        "MDM-000124": "attending",
        "MDM-000125": "attending",
    }
    cursors = [item["cursor"] for item in server.requests_for(STAFF_PATH)]
    assert cursors == ["", "c1", "c2"]


def test_分页游标重复_报错中止不死循环(mdm_server, staff_page, dept_page):
    """对端游标不收敛时要中止，不能一直翻。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page(cursor="c1")],
        }
    )
    result = _adapter(server).fetch()

    assert result.status == STATUS_FAILED
    assert any("分页游标重复出现" in message for message in result.errors)


def test_分页页数超限_报错(mdm_server, staff_page, dept_page):
    """页数超上限也要报错（防止对端无限翻页）。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [
                staff_page(cursor="c1", staff_pk="MDM-000123"),
                staff_page(cursor="c2", staff_pk="MDM-000124"),
                staff_page(cursor="c3", staff_pk="MDM-000125"),
            ],
        }
    )
    result = _adapter(server, page_limit=2).fetch()

    assert result.status == STATUS_FAILED
    assert any("仍未结束" in message for message in result.errors)


def test_空_items_部分成功_报错并降级(mdm_server, staff_page, dept_page, store):
    """200 但 items 为空：算取数失败，降级沿用快照并标黄。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page()],
        }
    )
    adapter = _adapter(server, store=store)
    adapter.fetch()

    server.pages_by_path[STAFF_PATH] = [{"items": [], "next_cursor": ""}]
    result = adapter.fetch()

    assert result.status == STATUS_STALE
    assert result.stale_since is not None
    assert any("返回空列表" in message for message in result.errors)
    # 快照里的人员条目还在，页面显示的是最后一份可用主数据。
    assert any(event.node_kind == NODE_STAFF_PROFILE for event in result.events)


def test_空_items_无快照时状态为失败(mdm_server, staff_page, dept_page):
    """没有成功过就只能是 failed。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [{"items": [], "next_cursor": ""}],
        }
    )
    result = _adapter(server).fetch()

    assert result.status == STATUS_FAILED
    assert any("部分成功" in message for message in result.errors)


def test_超时_报错含超时且不静默改数据(mdm_server, staff_page, dept_page):
    """院内网不通时要报超时，判定不能因此当成「查了没问题」。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page()],
        },
        delay=1.0,
    )
    result = _adapter(server, timeout=0.3).fetch()

    assert result.status == STATUS_FAILED
    assert any("超时" in message for message in result.errors)
    assert result.events == []


def test_返回非_json_报错(mdm_server, staff_page, dept_page):
    """返回体不是 JSON 要说清楚，不能当空数据处理。"""
    server = mdm_server(
        pages_by_path={
            DEPT_PATH: [dept_page()],
            STAFF_PATH: [staff_page()],
        },
        raw_by_path={STAFF_PATH: b"<html>maintenance</html>"},
    )
    result = _adapter(server).fetch()

    assert result.status == STATUS_FAILED
    assert any("不是合法 JSON" in message for message in result.errors)


def test_接口路径不存在_报错点明路径(mdm_server, staff_page):
    """404 要说清是哪个接口路径。"""
    server = mdm_server(pages_by_path={STAFF_PATH: [staff_page()]})
    result = _adapter(server).fetch()

    assert result.status == STATUS_FAILED
    assert any("接口路径不存在" in message for message in result.errors)


def test_状态码提示可读():
    """状态码 → 排查提示的映射要覆盖常见几类。"""
    assert "MDM_TOKEN" in status_hint(401)
    assert "权限" in status_hint(403)
    assert "MDM_BASE_URL" in status_hint(404)
    assert "服务端错误" in status_hint(500)


# —— 凭据 ——


def test_凭据缺失_列出缺哪一项():
    """凭据只从环境变量读，缺失时点名，不带着空令牌去连。"""
    with pytest.raises(AdapterError) as excinfo:
        MdmApiAdapter.from_env(env={"MDM_BASE_URL": "http://mdm.intra"})

    message = str(excinfo.value)
    assert "MDM_TOKEN" in message
    assert "环境变量" in message


def test_凭据齐全_按环境变量装配():
    """基址与令牌都从环境变量取，不写死在代码里。"""
    adapter = MdmApiAdapter.from_env(
        env={
            "MDM_BASE_URL": "http://mdm.intra/api-root",
            "MDM_TOKEN": "from-env-token",
        }
    )
    assert adapter.base_url == "http://mdm.intra/api-root"
    assert adapter.token == "from-env-token"


# —— 人员双键绑定 ——


def test_双键绑定_主键与工号指向同一个人():
    """MDM 主键与 HIS 工号是同一个人的两个编号。"""
    table = StaffBindingTable(
        [
            StaffRecord(
                staff_pk="MDM-000123",
                his_code="S001",
                name="示例医师",
                level="attending",
                dept_code="GK",
            )
        ]
    )
    by_pk = table.resolve("MDM-000123")
    by_his_code = table.resolve("S001")

    assert by_pk is not None and by_his_code is not None
    assert by_pk.staff_pk == by_his_code.staff_pk == "MDM-000123"
    assert by_pk.level == by_his_code.level == "attending"
    assert table.level_of("MDM-000123") == "attending"


def test_姓名相同但编号不同_拒绝绑定不猜():
    """同名不是同一个人：没有编号对应就拒绝绑定。"""
    table = StaffBindingTable(
        [
            StaffRecord(
                staff_pk="MDM-000123",
                his_code="S001",
                name="张伟",
                level="attending",
                dept_code="GK",
            ),
            StaffRecord(
                staff_pk="MDM-000999",
                his_code="S999",
                name="张伟",
                level="resident",
                dept_code="泌尿外科",
            ),
        ]
    )
    # 查不到编号就查不到；姓名在这里根本不参与匹配。
    assert table.resolve("MDM-000777") is None
    assert table.resolve("S777") is None
    assert "姓名" not in table.explain_failure("S777")


def test_一对多_拒绝绑定并说明():
    """同一个工号挂在两个人身上：拒绝绑定，说明是哪几个主键。"""
    table = StaffBindingTable(
        [
            StaffRecord(
                staff_pk="MDM-000123",
                his_code="S001",
                name="甲",
                level="attending",
                dept_code="GK",
            ),
            StaffRecord(
                staff_pk="MDM-000456",
                his_code="S001",
                name="乙",
                level="resident",
                dept_code="GK",
            ),
        ]
    )
    assert table.resolve("S001") is None
    assert table.ambiguous_keys() == ["S001"]
    reason = table.explain_failure("S001")
    assert UNBOUND_REASON_PREFIX in reason
    assert "MDM-000123" in reason and "MDM-000456" in reason


def test_绑不上的事件_转拒判并说明人员无法绑定():
    """绑不上人员时结论是拒判，不是「不违规」。"""
    from csqc.models import VisitDocEvent

    table = StaffBindingTable(
        [
            StaffRecord(
                staff_pk="MDM-000123",
                his_code="S001",
                name="示例医师",
                level="attending",
                dept_code="GK",
            )
        ]
    )
    events = [
        VisitDocEvent(
            visit_no="123456",
            doc_id="DOC-0001",
            node_kind="ward_round",
            event_time=datetime(2026, 11, 28, 10, 0),
            staff_code="S999",
            template_code="WARD_ROUND",
            amend_flag=False,
            source_ref="db_view:v_ip_doc#DOC-0001",
        )
    ]
    outcome = bind_events(events, table)

    assert len(outcome.unbound) == 1
    assert outcome.unbound[0].key == "S999"
    assert outcome.unbound[0].reason.startswith(UNBOUND_REASON_PREFIX)
    # 事件本身不丢，仍在结果里（页面要标黄，不是静默丢弃）。
    assert len(outcome.events) == 1

    verdicts = unbound_reject_verdicts(
        outcome,
        rule_code="R7",
        rule_clause="三、查房制度 · 第 4 条",
    )
    assert len(verdicts) == 1
    assert verdicts[0].verdict == NodeState.REJECTED.value
    assert verdicts[0].missing_fields == ("staff_level",)
    assert UNBOUND_REASON_PREFIX in verdicts[0].reason


def test_事件未带工号_不算绑定失败():
    """批次清单没有「书写人」列时不是绑定失败，只是没有人员信息。"""
    from csqc.models import VisitDocEvent

    table = StaffBindingTable([])
    events = [
        VisitDocEvent(
            visit_no="123456",
            doc_id="DOC-0001",
            node_kind="preop_discussion",
            event_time=datetime(2026, 11, 28, 9, 30),
            staff_code="",
            template_code="",
            amend_flag=False,
            source_ref="batch_xlsx:x.xlsx#行3",
        )
    ]
    outcome = bind_events(events, table)

    assert outcome.unbound == []
    assert outcome.events == events


def test_绑定成功_工号归一为_his_工号():
    """投递表写主键、视图写工号，绑完后两边都是 HIS 工号，才能逐字段比较。"""
    from csqc.models import VisitDocEvent

    table = StaffBindingTable(
        [
            StaffRecord(
                staff_pk="MDM-000123",
                his_code="S001",
                name="示例医师",
                level="attending",
                dept_code="GK",
            )
        ]
    )
    events = [
        VisitDocEvent(
            visit_no="123456",
            doc_id="DOC-0001",
            node_kind="preop_discussion",
            event_time=datetime(2026, 11, 28, 9, 30),
            staff_code="MDM-000123",
            template_code="",
            amend_flag=False,
            source_ref="batch_xlsx:x.xlsx#行3",
        )
    ]
    outcome = bind_events(events, table)

    assert outcome.events[0].staff_code == "S001"
    assert outcome.bound["DOC-0001"].level == "attending"


# —— 主数据条目与内部结构 ——


def test_主数据条目_字段与内部结构契约一致():
    """主数据并入同一结构后，字段集合不多不少。"""
    from csqc.ingest.mdm_api import parse_dept_items

    depts = parse_dept_items(
        [{"dept_code": "GK", "dept_name": "骨科", "scope": ["ward_round"]}]
    )
    staff = [
        StaffRecord(
            staff_pk="MDM-000123",
            his_code="S001",
            name="示例医师",
            level="attending",
            dept_code="GK",
            effective_from="2026-01-01",
        )
    ]
    events = master_data_events(depts, staff)

    assert_event_contract(events)
    assert events[0].node_kind == NODE_DEPT_PROFILE
    assert events[0].template_code == "骨科"
    assert events[1].node_kind == NODE_STAFF_PROFILE
    assert events[1].event_time == datetime(2026, 1, 1)


def test_主数据条目_生效时间缺失用占位不报错():
    """生效时间缺失不该让整批主数据取失败。"""
    depts = []
    staff = [
        StaffRecord(
            staff_pk="MDM-000123",
            his_code="S001",
            name="示例医师",
            level="attending",
            dept_code="GK",
        )
    ]
    events = master_data_events(depts, staff)
    assert events[0].event_time == datetime(1970, 1, 1)
