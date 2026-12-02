"""取数适配器注册表与统一取数入口。

三条入站适配层（批次 xlsx 投递 / HIS 只读视图 / MDM 主数据接口）各管各的
形态，但「取哪些源」这件事得有一个统一入口，否则常驻服务里会散落一堆
「哪个源可用」的判断。这个模块提供：

* :class:`AdapterRegistry` —— 按源名注册适配器，统一 ``fetch``；
* :func:`build_registry` —— 按环境变量装配三条入站适配器。

**未注册的源直接报错并列出已注册项**：起服务时拼错源名（比如把
``mdm_api`` 写成 ``mdm``）如果静默跳过，现场表现是「查房频次条款永远判不了」，
极难排查。这里宁可起不来并说清楚。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from ..rules.table import RuleTable
from .base import AdapterError, AdapterResult, BaseAdapter
from .db_view import SOURCE as DB_VIEW_SOURCE
from .db_view import DbViewAdapter
from .file_drop import SOURCE as BATCH_SOURCE
from .file_drop import BatchFileAdapter
from .mdm_api import SOURCE as MDM_SOURCE
from .mdm_api import MdmApiAdapter

#: 三条入站适配层的源名（登记顺序即页面摘要条的展示顺序）。
KNOWN_SOURCES = (BATCH_SOURCE, DB_VIEW_SOURCE, MDM_SOURCE)


class AdapterRegistry:
    """按源名注册适配器，并统一取数。

    Attributes:
        adapters: 源名 → 适配器。
    """

    def __init__(self, adapters: Optional[Mapping[str, BaseAdapter]] = None) -> None:
        """Args:
        adapters: 初始适配器映射。
        """
        self._adapters: Dict[str, BaseAdapter] = dict(adapters or {})

    # —— 注册 ——

    def register(self, name: str, adapter: BaseAdapter) -> None:
        """注册一个适配器。

        Args:
            name: 源名。
            adapter: 适配器实例。

        Raises:
            AdapterError: 源名为空，或同名已注册。
        """
        key = (name or "").strip()
        if not key:
            raise AdapterError("registry", "取数源名为空")
        if key in self._adapters:
            raise AdapterError(
                "registry",
                f"取数源 {key} 已注册，换个名字或先注销",
                f"已注册：{'、'.join(self.names())}",
            )
        self._adapters[key] = adapter

    def unregister(self, name: str) -> None:
        """注销一个适配器（注销不存在的源不报错）。"""
        self._adapters.pop(name, None)

    def names(self) -> List[str]:
        """已注册的源名清单（按登记顺序）。"""
        return list(self._adapters)

    # —— 取用 ——

    def get(self, name: str) -> BaseAdapter:
        """按源名取适配器。

        Args:
            name: 源名。

        Returns:
            :class:`~csqc.ingest.base.BaseAdapter`。

        Raises:
            AdapterError: 源未注册（错误消息列出已注册项）。
        """
        key = (name or "").strip()
        adapter = self._adapters.get(key)
        if adapter is None:
            known = "、".join(self.names()) if self._adapters else "（一个都没有）"
            raise AdapterError(
                "registry",
                f"取数源 {key or '（空）'} 未注册",
                f"已注册：{known}。请检查源名拼写或补齐装配代码",
            )
        return adapter

    def require(self, name: str) -> BaseAdapter:
        """按源名取适配器，取不到**立刻**报错（起服务时用）。

        与 :meth:`get` 行为一致，单独起一个名字是为了让调用处读起来像
        「这条源必须存在」的断言。
        """
        return self.get(name)

    def fetch(self, name: str) -> AdapterResult:
        """取一个源的数据。

        取数失败**不抛**——失败已由适配器降级为快照 / failed 状态，
        状态与错误消息在 :class:`~csqc.ingest.base.AdapterResult` 里。
        """
        return self.get(name).fetch()

    def fetch_all(self) -> Dict[str, AdapterResult]:
        """把所有已注册的源都取一遍。

        单个源取数失败不影响其他源：失败已降级成 stale / failed 的结果，
        页面按源分别显示。
        """
        results: Dict[str, AdapterResult] = {}
        for name, adapter in self._adapters.items():
            results[name] = adapter.fetch()
        return results

    def __contains__(self, name: object) -> bool:
        """是否注册了某个源。"""
        return str(name) in self._adapters

    def __len__(self) -> int:
        """已注册的源数量。"""
        return len(self._adapters)


def build_registry(
    table: RuleTable,
    *,
    env: Optional[Mapping[str, str]] = None,
    store=None,
    batch_dir: Optional[Path] = None,
) -> AdapterRegistry:
    """按环境变量装配三条入站适配器。

    Args:
        table: 条款表。
        env: 环境变量映射，缺省用 :data:`os.environ`。
        store: 快照存储。
        batch_dir: 批次投递目录；缺省取 ``$CSQC_BATCH_DIR`` 或默认目录。

    Returns:
        :class:`AdapterRegistry`。

    Raises:
        AdapterError: 凭据缺失（列出缺哪几项），或某个源装配失败。
    """
    source: Mapping[str, str] = env if env is not None else os.environ

    missing: List[str] = []
    his_values = {
        "HIS_DB_DSN": str(source.get("HIS_DB_DSN", "")).strip(),
        "HIS_DB_USER": str(source.get("HIS_DB_USER", "")).strip(),
        "HIS_DB_PASSWORD": str(source.get("HIS_DB_PASSWORD", "")),
    }
    missing.extend(name for name, value in his_values.items() if not value)
    mdm_values = {
        "MDM_BASE_URL": str(source.get("MDM_BASE_URL", "")).strip(),
        "MDM_TOKEN": str(source.get("MDM_TOKEN", "")).strip(),
    }
    missing.extend(name for name, value in mdm_values.items() if not value)
    if missing:
        raise AdapterError(
            "registry",
            "取数源凭据缺失：" + "、".join(missing)
            + "（凭据只从环境变量读，不写进代码）",
        )

    directory = (
        Path(batch_dir)
        if batch_dir is not None
        else Path(str(source.get("CSQC_BATCH_DIR", "") or "inbox/batch/"))
    )

    registry = AdapterRegistry()
    registry.register(
        BATCH_SOURCE,
        BatchFileAdapter(directory, table, store=store),
    )
    registry.register(
        DB_VIEW_SOURCE,
        DbViewAdapter(
            his_values["HIS_DB_DSN"],
            his_values["HIS_DB_USER"],
            his_values["HIS_DB_PASSWORD"],
            table,
            store=store,
        ),
    )
    registry.register(
        MDM_SOURCE,
        MdmApiAdapter(
            mdm_values["MDM_BASE_URL"],
            mdm_values["MDM_TOKEN"],
            store=store,
        ),
    )
    return registry


__all__ = [
    "AdapterRegistry",
    "KNOWN_SOURCES",
    "build_registry",
]
