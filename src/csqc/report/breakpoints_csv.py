"""断点清单导出。

断点清单是本产品最早的正式产物：质控专员把它带进等级评审材料，也用它核对
每一条断点到底依据哪一条款。列序固定为 :data:`csqc.models.BREAKPOINT_COLUMNS`，
上游判定期与下游出定期共用一份列定义，避免两边对不上。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterable, List, Mapping, Sequence

from ..judge.cluster import RectificationItem
from ..models import BREAKPOINT_COLUMNS, Breakpoint
from .masking import mask_visit_no

#: 整改单回执台账的固定列序。
RECEIPT_COLUMNS: List[str] = [
    "visit_no",
    "rule_code",
    "receipt_no",
    "idempotency_key",
    "created_at",
]

#: 缺环归因台账的固定列序。
#:
#: 断点清单回答「哪几条断了」，这张台账回答「一条断点牵连出几环、先补哪一环」。
#: 质控员按 ``minimal_action`` 开**一张**单，而不是按环数开一串单。
MISSING_CHAIN_COLUMNS: List[str] = [
    "visit_no",
    "rule_code",
    "root_node_kind",
    "root_label",
    "missing_path",
    "collateral_node_kinds",
    "minimal_action",
    "rule_codes",
]

#: 整改项清单的固定列序。
#:
#: 断点清单是「逐条」的视角；这张表是「按共因归并」的视角——同一批次里
#: 12 条同源断点在这里是**一行**，质控员按这一行开**一张**整改单，
#: 医务科不必逐张销项。
RECTIFICATION_COLUMNS: List[str] = [
    "整改项序号",
    "整改项标识",
    "制度类型",
    "责任科室",
    "书写人或责任班组",
    "时段窗口",
    "断点条数",
    "住院号（已脱敏）",
    "证据文书ID",
    "代表条款号",
    "代表文书ID",
    "代表时间",
    "依据条款原文",
    "归并状态",
    "说明",
]


def write_breakpoint_rows_csv(
    rows: Iterable[Sequence[str]], out_path: Path
) -> Path:
    """按固定列序写断点清单。

    行已经备好时用这个入口（例如《核查表》的配套清单，住院号已按院内
    脱敏规则掩码），列序仍由 :data:`BREAKPOINT_COLUMNS` 说了算，不允许
    各写各的。

    Args:
        rows: 断点行，每行按 :data:`BREAKPOINT_COLUMNS` 的列序取值。
        out_path: 输出路径，父目录不存在会自动创建。

    Returns:
        实际写出的路径。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    all_rows: List[List[str]] = [list(BREAKPOINT_COLUMNS)]
    for row in rows:
        all_rows.append([str(value) for value in row])

    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows(all_rows)
    return out_path


def write_breakpoints_csv(
    breakpoints: Iterable[Breakpoint], out_path: Path
) -> Path:
    """把断点写成 CSV。

    Args:
        breakpoints: 断点列表。
        out_path: 输出路径，父目录不存在会自动创建。

    Returns:
        实际写出的路径。
    """
    return write_breakpoint_rows_csv(
        [breakpoint_.as_row() for breakpoint_ in breakpoints], out_path
    )


def write_missing_chain_csv(
    breakpoints: Iterable[Breakpoint],
    out_path: Path,
) -> Path:
    """把缺环归因写成 CSV（缺环路径 + 最小整改项）。

    收录全部带归因证据的缺环断点：单环缺失的连带列为空，链式的把连带环节
    逐条列出，质控员按 ``minimal_action`` 开**一张**单。

    Args:
        breakpoints: 断点列表。
        out_path: 输出路径，父目录不存在会自动创建。

    Returns:
        实际写出的路径。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rows: List[List[str]] = [list(MISSING_CHAIN_COLUMNS)]
    for breakpoint_ in breakpoints:
        evidence = breakpoint_.chain_evidence
        if evidence is None:
            continue
        rows.append(
            [
                breakpoint_.visit_no,
                breakpoint_.rule_code,
                evidence.root_node_kind,
                evidence.root_label,
                " → ".join(evidence.missing_path),
                "、".join(evidence.collateral_node_kinds),
                evidence.minimal_action,
                "、".join(evidence.rule_codes),
            ]
        )

    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)
    return out_path


def write_rectification_items_csv(
    items: Iterable[RectificationItem],
    out_path: Path,
) -> Path:
    """把整改项写成 CSV（共因归并后的批次级视角）。

    住院号按院内脱敏规则掩码，与《核查表》同一套规则。

    Args:
        items: 整改项列表。
        out_path: 输出路径，父目录不存在会自动创建。

    Returns:
        实际写出的路径。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rows: List[List[str]] = [list(RECTIFICATION_COLUMNS)]
    for index, item in enumerate(items, start=1):
        representative = item.representative_breakpoint
        kind = item.part(0)
        if item.kind_label and item.kind_label != kind:
            kind = f"{item.kind_label}（{kind}）"
        rows.append(
            [
                str(index),
                item.item_id,
                kind,
                item.part(1),
                item.part(2),
                item.part(3),
                str(item.size),
                "、".join(mask_visit_no(visit_no) for visit_no in item.visit_nos),
                "、".join(item.doc_ids),
                representative.rule_code if representative is not None else "",
                representative.doc_id if representative is not None else "",
                (
                    representative.doc_time.strftime("%Y-%m-%d %H:%M:%S")
                    if representative is not None and representative.doc_time
                    else ""
                ),
                representative.basis_clause if representative is not None else "",
                "已归并" if item.is_grouped else "逐条",
                item.ungrouped_reason
                or (
                    f"同一共因键下 {item.size} 条断点归为一条整改项"
                    if item.is_grouped
                    else "该共因键下仅此一条断点"
                ),
            ]
        )

    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)
    return out_path


def write_issue_receipts_csv(
    receipts: Iterable[Mapping[str, object]],
    out_path: Path,
) -> Path:
    """把整改单回执台账写成 CSV。

    回执台账是「医务科那边真开了几张单」的**唯一凭据**：质控科要拿它跟
    医务科对账（「我们推了几张单、对方收了几张单」），等级评审现场也拿它
    说明整改单确实开出去了。

    Args:
        receipts: 回执记录（字段见 :data:`RECEIPT_COLUMNS`）。
        out_path: 输出路径，父目录不存在会自动创建。

    Returns:
        实际写出的路径。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rows: List[List[str]] = [list(RECEIPT_COLUMNS)]
    for receipt in receipts:
        rows.append([str(receipt.get(name, "")) for name in RECEIPT_COLUMNS])

    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)
    return out_path
