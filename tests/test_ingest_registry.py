"""取数适配器注册表与统一入口的验收测试。

守三件事：

1. **按源名注册与取用**，统一 ``fetch`` 入口；
2. **未注册的源立刻报错并列出已注册项**——起服务时把 ``mdm_api`` 写成
   ``mdm``，如果静默跳过，现场表现是「查房频次条款永远判不了」，极难排查；
3. **按环境变量装配三条入站**，凭据缺失时点名缺哪几项，不带着空密码去连。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from csqc.ingest.base import AdapterError, AdapterResult, BaseAdapter
from csqc.ingest.registry import (
    KNOWN_SOURCES,
    AdapterRegistry,
    build_registry,
)


class StubAdapter(BaseAdapter):
    """测试替身：固定返回若干条事件，不碰网络与数据库。"""

    source_name = "stub"

    def __init__(self, source: str = "stub", events=None) -> None:
        super().__init__(store=None)
        self.source_name = source
        self._events = events or []
        self.fetched = 0

    def _load(self) -> AdapterResult:
        self.fetched += 1
        return AdapterResult(source=self.source_name, events=list(self._events))


@pytest.fixture()
def table():
    """条款表。"""
    from csqc.rules.table import load_table

    return load_table()


def test_注册与取用():
    """注册后能按名取到适配器。"""
    registry = AdapterRegistry()
    adapter = StubAdapter("batch_xlsx")
    registry.register("batch_xlsx", adapter)

    assert registry.names() == ["batch_xlsx"]
    assert registry.get("batch_xlsx") is adapter
    assert "batch_xlsx" in registry
    assert len(registry) == 1


def test_未注册的源_报错并列出已注册项():
    """拼错源名要立刻说清楚，而不是静默跳过。"""
    registry = AdapterRegistry()
    registry.register("batch_xlsx", StubAdapter("batch_xlsx"))
    registry.register("mdm_api", StubAdapter("mdm_api"))

    with pytest.raises(AdapterError) as excinfo:
        registry.get("mdm")

    message = str(excinfo.value)
    assert "mdm" in message
    assert "batch_xlsx" in message
    assert "mdm_api" in message


def test_未注册的源_一个都没注册时也说清楚():
    """空注册表也要给可读提示。"""
    registry = AdapterRegistry()
    with pytest.raises(AdapterError) as excinfo:
        registry.require("his_db_view")

    assert "未注册" in str(excinfo.value)
    assert "一个都没有" in str(excinfo.value)


def test_同名重复注册_报错():
    """重复注册要报错，避免装错源还蒙在鼓里。"""
    registry = AdapterRegistry()
    registry.register("batch_xlsx", StubAdapter("batch_xlsx"))

    with pytest.raises(AdapterError) as excinfo:
        registry.register("batch_xlsx", StubAdapter("batch_xlsx"))

    assert "已注册" in str(excinfo.value)


def test_取数入口_单源与全源():
    """fetch 与 fetch_all 都要走到适配器。"""
    registry = AdapterRegistry()
    first = StubAdapter("batch_xlsx")
    second = StubAdapter("mdm_api")
    registry.register("batch_xlsx", first)
    registry.register("mdm_api", second)

    one = registry.fetch("batch_xlsx")
    assert isinstance(one, AdapterResult)
    assert first.fetched == 1

    results = registry.fetch_all()
    assert set(results) == {"batch_xlsx", "mdm_api"}
    assert second.fetched == 1


def test_取数入口_源未注册时同样报错():
    """fetch 也要挡住未注册的源。"""
    registry = AdapterRegistry()
    with pytest.raises(AdapterError):
        registry.fetch("nope")


def test_注销():
    """注销后源不可用。"""
    registry = AdapterRegistry()
    registry.register("batch_xlsx", StubAdapter("batch_xlsx"))
    registry.unregister("batch_xlsx")

    assert registry.names() == []
    assert "batch_xlsx" not in registry


# —— 按环境变量装配 ——


def test_装配_三条入站都注册上(table, tmp_path):
    """凭据齐全时装配出三条入站适配器。"""
    env = {
        "HIS_DB_DSN": "his-db.intra:1521/HISPROD",
        "HIS_DB_USER": "readonly_qc",
        "HIS_DB_PASSWORD": "口令从环境变量来",
        "MDM_BASE_URL": "http://mdm.intra",
        "MDM_TOKEN": "mdm-token-for-test",
        "CSQC_BATCH_DIR": str(tmp_path),
    }
    registry = build_registry(table, env=env)

    assert registry.names() == list(KNOWN_SOURCES)
    assert isinstance(registry.get("batch_xlsx").directory, Path)
    assert registry.get("his_db_view").dsn == "his-db.intra:1521/HISPROD"
    assert registry.get("mdm_api").base_url == "http://mdm.intra"


def test_装配_凭据缺失_点名缺哪几项(table):
    """凭据缺失要一次说全，别让人一项一项试。"""
    env = {
        "HIS_DB_DSN": "his-db.intra:1521/HISPROD",
        "HIS_DB_USER": "readonly_qc",
        "MDM_BASE_URL": "http://mdm.intra",
    }
    with pytest.raises(AdapterError) as excinfo:
        build_registry(table, env=env)

    message = str(excinfo.value)
    assert "HIS_DB_PASSWORD" in message
    assert "MDM_TOKEN" in message
    assert "环境变量" in message


def test_装配_凭据不硬编码(table, tmp_path):
    """装配出来的凭据就是环境变量里给的那份，代码里不写死。"""
    env = {
        "HIS_DB_DSN": "his-db.intra:1521/HISPROD",
        "HIS_DB_USER": "readonly_qc",
        "HIS_DB_PASSWORD": "口令从环境变量来",
        "MDM_BASE_URL": "http://mdm.intra",
        "MDM_TOKEN": "mdm-token-for-test",
    }
    registry = build_registry(table, env=env)

    assert registry.get("his_db_view").password == "口令从环境变量来"
    assert registry.get("mdm_api").token == "mdm-token-for-test"
