"""条款表读取入口。

条款表是本产品唯一的规则真源。代码里不写死任何阈值、时限与依赖关系，
判定算子只按这里的声明工作；质控科改条款只需改 YAML，不需要改代码。

结构定义与校验在 :mod:`csqc.rules.schema`；本模块只保留一个薄入口，
让既有调用方（取数适配层、判定算子、命令行）不必改 import。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .schema import (
    DEFAULT_TABLE_PATH,
    ContextField,
    DependencyEdge,
    NodeSpec,
    RuleSpec,
    RuleTable,
    RuleTableError,
    TableIndexEntry,
    UndecidableSpec,
    is_table_index,
    load_raw_table,
    load_rule_table,
    normalize_operator,
    read_table_index,
)

__all__ = [
    "ContextField",
    "DEFAULT_TABLE_PATH",
    "DependencyEdge",
    "NodeSpec",
    "RuleSpec",
    "RuleTable",
    "RuleTableError",
    "TableIndexEntry",
    "UndecidableSpec",
    "is_table_index",
    "load_raw_table",
    "load_rule_table",
    "load_table",
    "normalize_operator",
    "read_table_index",
]


def load_table(path: Optional[Path] = None, version: Optional[str] = None) -> RuleTable:
    """读取条款表。

    路径指向**版本索引**时按版本解析（缺省读 ``current_version`` 指向的那
    版）；路径直接指向某一版条款表时读那一版。

    Args:
        path: 条款表或版本索引的 YAML 路径，缺省用随包的分发文件。
        version: 要读哪个版本；缺省读当前版本。

    Returns:
        :class:`~csqc.rules.schema.RuleTable`。

    Raises:
        FileNotFoundError: 文件不存在。
        RuleTableError: 结构不合法（逐条指出出错字段）。
    """
    return load_rule_table(path, version)
