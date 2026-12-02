"""制度节点名的两套词汇与归一。

条款表（``rules/core_systems.yaml`` 版本索引指向的当前版本文件的 ``nodes`` 段）与质控科金标准案例集
（``tests/gold/gold_set.jsonl``）对同一个制度环节用了两套节点名：

======================  ========================
条款表                  金标准案例集
======================  ========================
``surgery_record``     ``operation_record``
``consult_record``     ``consult_note``
``consult_opinion_treatment``  ``progress_note``
``critical_value_report``     ``critical_report``
``critical_value_check``      ``critical_recheck``
``critical_value_notify``     ``critical_notify``
``critical_value_handle``     ``critical_handle``
``handover_record``    ``handover``
``death_case_discussion``      ``death_discussion``
======================  ========================

金标准案例集写于条款表之前，用的是当时约定的业务口语名；条款表后来按制度
节点重新命名。两套名指的是同一件事，**判定内核不该因此判不出来**，所以这里
做一次显式归一：别名表是**白名单**（不是模糊匹配），未登记的名字原样返回，
不会被「猜」成一个节点。

归一方向是**单向**的：金标准名 → 条款表名。反向不提供，因为条款表名才是
判定的真源。
"""

from __future__ import annotations

from typing import Dict, Mapping

#: 金标准案例集节点名 → 条款表节点名。
#:
#: 只登记**确知同义**的名字。像 ``progress_note`` 这种泛称之所以能进表，
#: 是因为金标准里它专指「会诊意见处置记录」这一环；泛称本身不作为别名
#: 出现在条款表里。
NODE_KIND_ALIASES: Mapping[str, str] = {
    "operation_record": "surgery_record",
    "consult_note": "consult_record",
    "progress_note": "consult_opinion_treatment",
    "critical_report": "critical_value_report",
    "critical_recheck": "critical_value_check",
    "critical_notify": "critical_value_notify",
    "critical_handle": "critical_value_handle",
    "handover": "handover_record",
    "death_discussion": "death_case_discussion",
}


def normalize_node_kind(node_kind: str) -> str:
    """把节点名归一到条款表口径。

    Args:
        node_kind: 原始节点名。

    Returns:
        条款表口径的节点名；未登记的别名原样返回。
    """
    if not node_kind:
        return ""
    return NODE_KIND_ALIASES.get(node_kind, node_kind)


def build_node_alias_map(extra: Mapping[str, str]) -> Dict[str, str]:
    """在默认别名表上叠加一批额外别名。

    Args:
        extra: 额外别名（同样是金标准名 → 条款表名）。

    Returns:
        合并后的别名表。
    """
    merged: Dict[str, str] = dict(NODE_KIND_ALIASES)
    merged.update(extra)
    return merged
