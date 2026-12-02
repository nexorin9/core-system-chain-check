#!/usr/bin/env python3
"""合成数据集的落盘层：CSV 产物、真实形态投递样例与哈希清单。

与 :mod:`synth_core` 分开是因为「造数」与「写文件」是两件事：
前者只管数据长什么样，后者只管写出来长什么样、能不能逐字节复现。

**逐字节一致**的关键：xlsx 本质是 zip，zip 条目默认带当前时间戳，
同一份数据两次保存的字节不同。这里统一把 zip 条目的时间戳固定成
1980-01-01，并把工作簿属性里的创建/修改时间也钉死，因此同 seed 重跑
产出的 xlsx 哈希不变。
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from synth_core import (
    Dataset,
    SynthDoc,
    SynthVisit,
    canonical_visit_no,
    scientific_form,
    zero_padded_form,
)

#: 时间列统一格式（与产品内部结构一致）。
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

#: 固定的工作簿属性时间（钉死 xlsx 的字节）。
FIXED_TIMESTAMP = datetime(2020, 1, 1, 0, 0, 0)

#: xlsx 保存时 openpyxl 会把「修改时间」写成当前时刻，破坏逐字节一致性；
#: 落盘时把这一段替换成固定时间。
MODIFIED_RE = re.compile(
    rb"(<dcterms:modified[^>]*>)[^<]*(</dcterms:modified>)"
)

#: 固定的 ISO 时间串（与 :data:`FIXED_TIMESTAMP` 对应）。
FIXED_TIMESTAMP_TEXT = b"2020-01-01T00:00:00Z"

#: 批次投递样例的表头（与院内导出模板同形）。
BATCH_HEADERS: Tuple[str, ...] = (
    "批次号",
    "住院号",
    "抽查科室",
    "抽查日期",
    "事件类型",
    "文书时间",
    "医嘱时间",
    "事件ID",
    "记录性质",
    "书写人工号",
)

#: 批次投递样例的备注列（放在表头之后单独写，模拟导出模板的备注块）。
BATCH_REMARK_HEADER = "抽查备注"

#: GBK 装不下、GB18030 装得下的生僻字（外院系统粘贴时常见）。
RARE_CHARS = "㿝㐂䶮"

#: 标题横幅。
BATCH_TITLE = "住院病历核心制度执行链抽查批次明细表（合成压力集）"

#: 分组表头。
BATCH_GROUPS: Tuple[Tuple[int, int, str], ...] = (
    (1, 2, "批次信息"),
    (3, 3, "抽查信息"),
    (4, len(BATCH_HEADERS), "制度节点事件"),
)


def _write_csv(path: Path, header: Sequence[str], rows: Iterable[Sequence[object]]) -> int:
    """写一份 UTF-8 CSV，返回数据行数。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(list(header))
        for row in rows:
            writer.writerow(list(row))
            count += 1
    return count


def write_visits_csv(path: Path, visits: Sequence[SynthVisit]) -> int:
    """写住院根实体（对齐 ``v_ip_visit``，后接院内上下文字段）。"""
    header = [
        "visit_no",
        "dept_code",
        "in_time",
        "out_time",
        "in_dept",
        "status",
        "emergency_surgery_flag",
        "consult_urgency",
        "surgery_grade",
        "critical_patient_flag",
        "night_or_emergency",
    ]
    rows = []
    for visit in visits:
        rows.append(
            [
                visit.visit_no,
                visit.dept_code,
                visit.in_time.strftime(TIME_FORMAT),
                visit.out_time.strftime(TIME_FORMAT),
                visit.in_dept,
                visit.status,
                visit.context.get("emergency_surgery_flag", ""),
                visit.context.get("consult_urgency", ""),
                visit.context.get("surgery_grade", ""),
                visit.context.get("critical_patient_flag", ""),
                visit.context.get("night_or_emergency", ""),
            ]
        )
    return _write_csv(path, header, rows)


def write_doc_events_csv(path: Path, docs: Sequence[SynthDoc]) -> int:
    """写文书事件（对齐 ``v_ip_doc``）。"""
    header = [
        "doc_id",
        "visit_no",
        "doc_type",
        "template_code",
        "doc_time",
        "staff_code",
        "title",
        "amend_flag",
    ]
    rows = []
    for doc in sorted(docs, key=lambda item: (item.visit_no, item.doc_time, item.doc_id)):
        rows.append(
            [
                doc.doc_id,
                doc.visit_no,
                doc.doc_type,
                doc.template_code,
                doc.doc_time.strftime(TIME_FORMAT),
                doc.staff_code,
                doc.title,
                "1" if doc.amend_flag else "0",
            ]
        )
    return _write_csv(path, header, rows)


def write_orders_csv(path: Path, orders: Sequence) -> int:
    """写医嘱（对齐 ``v_ip_order``，后接条款表声明的两个上下文字段）。"""
    header = [
        "order_no",
        "visit_no",
        "order_time",
        "order_type",
        "surgeon_code",
        "consult_urgency",
        "surgery_grade",
    ]
    rows = []
    for order in sorted(orders, key=lambda item: (item.visit_no, item.order_time, item.order_no)):
        rows.append(
            [
                order.order_no,
                order.visit_no,
                order.order_time.strftime(TIME_FORMAT),
                order.order_type,
                order.surgeon_code,
                order.consult_urgency,
                order.surgery_grade,
            ]
        )
    return _write_csv(path, header, rows)


def write_critical_csv(path: Path, criticals: Sequence) -> int:
    """写危急值结果（对齐 ``v_lab_critical_result``）。"""
    header = [
        "lab_result_id",
        "visit_no",
        "report_time",
        "receive_time",
        "handle_time",
        "check_staff",
        "receive_staff",
    ]
    rows = []
    for item in sorted(criticals, key=lambda row: (row.visit_no, row.report_time, row.lab_result_id)):
        rows.append(
            [
                item.lab_result_id,
                item.visit_no,
                item.report_time.strftime(TIME_FORMAT),
                item.receive_time.strftime(TIME_FORMAT),
                item.handle_time.strftime(TIME_FORMAT) if item.handle_time else "",
                item.check_staff,
                item.receive_staff,
            ]
        )
    return _write_csv(path, header, rows)


def write_labels_csv(path: Path, labels: Sequence) -> int:
    """写时序问题样本的真值标签。"""
    header = [
        "visit_no",
        "inversion_type",
        "rule_code",
        "doc_id",
        "related_id",
        "detail",
    ]
    rows = []
    for label in sorted(labels, key=lambda item: (item.visit_no, item.inversion_type)):
        rows.append(
            [
                label.visit_no,
                label.inversion_type,
                label.rule_code,
                label.doc_id,
                label.related_id,
                label.detail,
            ]
        )
    return _write_csv(path, header, rows)


def write_gaps_csv(path: Path, gaps: Sequence) -> int:
    """写上下文字段缺失清单。"""
    header = ["visit_no", "field", "note"]
    rows = []
    for gap in sorted(gaps, key=lambda item: (item.visit_no, item.field)):
        rows.append([gap.visit_no, gap.field, gap.note])
    return _write_csv(path, header, rows)


def _delivery_visit_form(visit: SynthVisit) -> str:
    """给一次住院挑一种「脏写法」的住院号。

    同一个住院在表里必须写成同一个值（否则完整性核对会把正常住院报成
    跨批次重复），所以按住院序号统一挑一种写法。
    """
    seq = visit.seq
    if seq % 5 == 1:
        return zero_padded_form(seq + 1)
    if seq % 5 == 2:
        return scientific_form(seq + 1)
    return canonical_visit_no(visit.visit_no)


def _delivery_rows(dataset: Dataset, limit: int) -> List[Dict[str, str]]:
    """组装批次投递样例的数据行（真实形态的脏点都掺进来）。"""
    rows: List[Dict[str, str]] = []
    batch_size = 20
    for visit in dataset.visits[:limit]:
        batch_no = f"SYNTH-W{(visit.seq // batch_size) + 1:02d}"
        visit_form = _delivery_visit_form(visit)
        visit_docs = [doc for doc in dataset.docs if doc.visit_no == visit.visit_no]
        wanted = (
            "preop_discussion",
            "surgery_order",
            "informed_consent",
            "consult_request",
            "consult_record",
            "ward_round",
            "handover_record",
            "critical_value_report",
            "critical_value_check",
        )
        chosen: List[SynthDoc] = []
        for kind in wanted:
            matches = [doc for doc in visit_docs if doc.node_kind == kind]
            if kind == "ward_round":
                matches = matches[:2]
            chosen.extend(matches[:1])
        for index, doc in enumerate(chosen):
            rows.append(
                {
                    "批次号": batch_no,
                    "住院号": visit_form,
                    "抽查科室": visit.dept_code,
                    "抽查日期": visit.in_time.strftime("%Y-%m-%d"),
                    "事件类型": doc.doc_type,
                    "文书时间": (
                        doc.doc_time.strftime(TIME_FORMAT)
                        if doc.node_kind != "surgery_order"
                        else ""
                    ),
                    "医嘱时间": (
                        doc.doc_time.strftime(TIME_FORMAT)
                        if doc.node_kind == "surgery_order"
                        else ""
                    ),
                    "事件ID": doc.doc_id,
                    "记录性质": "补记" if doc.amend_flag else "首次记录",
                    "书写人工号": doc.staff_code,
                    "抽查备注": (
                        f"第 {index + 1} 条制度事件，抽查备注留空"
                        if index % 3
                        else f"外院转入记录含生僻字（{RARE_CHARS}），核对时注意编码"
                    ),
                    "_visit": visit.visit_no,
                }
            )
    return rows


def _contiguous_ranges(values: Sequence[str]) -> List[Tuple[int, int]]:
    """把一列取值切成连续同值区间（``[(起, 止), ...]``，含首尾）。"""
    ranges: List[Tuple[int, int]] = []
    start = 0
    for index in range(1, len(values) + 1):
        if index == len(values) or values[index] != values[start]:
            ranges.append((start, index - 1))
            start = index
    return ranges


def _write_deterministic_xlsx(workbook: Workbook, path: Path) -> None:
    """保存工作簿并把 zip 条目时间戳钉死，保证逐字节可复现。"""
    workbook.properties.created = FIXED_TIMESTAMP
    workbook.properties.modified = FIXED_TIMESTAMP
    workbook.properties.creator = "csqc-gen-dataset"
    workbook.properties.lastModifiedBy = "csqc-gen-dataset"
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    workbook.save(temp_path)
    with zipfile.ZipFile(temp_path) as source:
        names = sorted(source.namelist())
        payloads = {name: source.read(name) for name in names}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
        for name in names:
            payload = payloads[name]
            if name == "docProps/core.xml":
                payload = MODIFIED_RE.sub(
                    rb"\g<1>" + FIXED_TIMESTAMP_TEXT + rb"\g<2>", payload
                )
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            target.writestr(info, payload)
    temp_path.unlink()


def write_batch_xlsx(path: Path, dataset: Dataset, limit: int = 60) -> int:
    """写真实形态的批次投递样例 xlsx。

    刻意复刻现场导出表的脏点：多表头（横幅 + 分组表头 + 真表头）、
    批次号与抽查科室纵向合并、尾随空列、整行为空的脏行、缺住院号与缺
    事件类型的行、日期为文本、住院号补零与科学计数法、GB18030 生僻字。
    """
    rows = _delivery_rows(dataset, limit)
    headers = list(BATCH_HEADERS[:3]) + [BATCH_REMARK_HEADER] + list(BATCH_HEADERS[3:])
    last_col = len(headers)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "抽查批次明细"

    thin = Side(style="thin", color="D0D7E2")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="E8EDF5")
    banner_fill = PatternFill("solid", fgColor="F2F5FA")

    sheet.cell(row=1, column=1, value=BATCH_TITLE)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    title_cell = sheet.cell(row=1, column=1)
    title_cell.font = Font(bold=True, size=13)
    title_cell.fill = banner_fill
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 26

    for start, end, label in BATCH_GROUPS:
        cell = sheet.cell(row=2, column=start, value=label)
        sheet.merge_cells(start_row=2, start_column=start, end_row=2, end_column=end)
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = border

    for index, name in enumerate(headers, start=1):
        cell = sheet.cell(row=3, column=index, value=name)
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center")

    first_data_row = 4
    for offset, row in enumerate(rows):
        excel_row = first_data_row + offset
        for column_index, name in enumerate(headers, start=1):
            value = row.get(name, "")
            cell = sheet.cell(row=excel_row, column=column_index, value=value)
            cell.border = border
            if name in ("文书时间", "医嘱时间", "抽查日期"):
                cell.number_format = "@"

    last_data_row = first_data_row + len(rows) - 1

    # 批次号纵向合并（一个批次号覆盖整批住院的行，导出模板就是这么导的）
    batch_ranges = _contiguous_ranges([row["批次号"] for row in rows])
    for start, end in batch_ranges:
        if end > start:
            sheet.merge_cells(
                start_row=first_data_row + start,
                start_column=1,
                end_row=first_data_row + end,
                end_column=1,
            )

    # 抽查科室按住院纵向合并（同一住院只填一次科室）
    visit_ranges = _contiguous_ranges([row["_visit"] for row in rows])
    for start, end in visit_ranges:
        if end > start:
            sheet.merge_cells(
                start_row=first_data_row + start,
                start_column=3,
                end_row=first_data_row + end,
                end_column=3,
            )
        for offset in range(start, end + 1):
            cell = sheet.cell(row=first_data_row + offset, column=3)
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center")

    # 尾随两个空列（导出模板多带出来的列）
    for column_index in (last_col + 1, last_col + 2):
        letter = get_column_letter(column_index)
        sheet.column_dimensions[letter].width = 9
        for row in range(3, last_data_row + 1):
            sheet.cell(row=row, column=column_index).border = border

    # 脏行：整行为空、缺住院号、缺事件类型
    dirty_row = last_data_row + 1
    sheet.cell(row=dirty_row, column=1).border = border
    sheet.cell(row=dirty_row + 1, column=4, value="本行住院号被导出工具吞掉").border = border
    sheet.cell(row=dirty_row + 2, column=5, value="（本行由旧版导出模板产生，缺事件类型）").border = border

    widths = {
        "A": 20,
        "B": 22,
        "C": 12,
        "D": 13,
        "E": 40,
        "F": 16,
        "G": 21,
        "H": 21,
        "I": 14,
        "J": 11,
        "K": 14,
    }
    for letter, width in widths.items():
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A4"

    _write_deterministic_xlsx(workbook, path)
    return len(rows)


def write_batch_csv(path: Path, dataset: Dataset, limit: int = 60) -> int:
    """写 GB18030 编码的批次投递样例 CSV（含 GBK 装不下的生僻字）。"""
    rows = _delivery_rows(dataset, limit)
    headers = list(BATCH_HEADERS[:3]) + [BATCH_REMARK_HEADER] + list(BATCH_HEADERS[3:])
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([row.get(name, "") for name in headers])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buffer.getvalue().encode("gb18030"))
    return len(rows)


def write_manifest(directory: Path, filename: str = "MANIFEST.sha256") -> Path:
    """写哈希清单（sha256sum 格式，文件名字典序）。

    Args:
        directory: 产物目录。
        filename: 清单文件名。

    Returns:
        清单文件路径。
    """
    entries: List[Tuple[str, str]] = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.name == filename:
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append((digest, path.name))
    content = "".join(f"{digest}  {name}\n" for digest, name in entries)
    manifest_path = directory / filename
    manifest_path.write_text(content, encoding="utf-8")
    return manifest_path


__all__ = [
    "BATCH_HEADERS",
    "RARE_CHARS",
    "write_batch_csv",
    "write_batch_xlsx",
    "write_critical_csv",
    "write_doc_events_csv",
    "write_gaps_csv",
    "write_labels_csv",
    "write_manifest",
    "write_orders_csv",
    "write_visits_csv",
]
