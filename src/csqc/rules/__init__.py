"""条款表模块。

条款表是本产品唯一的规则真源，按**版本**维护：版本索引（``core_systems.yaml``）
登记每个版本的文件名与生效区间，判定时按**事件发生时间**选版本——旧结论不被
新版本污染。详见 ``docs/rules-versioning.md``。
"""

from .loader import RuleTableIndex, TableVersion, load_index
from .table import NodeSpec, RuleSpec, RuleTable, load_table

__all__ = [
    "NodeSpec",
    "RuleSpec",
    "RuleTable",
    "RuleTableIndex",
    "TableVersion",
    "load_index",
    "load_table",
]
