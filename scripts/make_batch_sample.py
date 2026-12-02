#!/usr/bin/env python3
"""生成测试用的真实形态批次清单 xlsx。

样例刻意复刻质控科从院内系统导出时的脏点：多表头、合并单元格、尾随空列、
空值脏行、住院号补零与科学计数法、日期为文本、GB18030 生僻字。

用法：

.. code-block:: bash

    python scripts/make_batch_sample.py --out tests/samples/batch_sample.xlsx

脚本可重复执行，同一份代码产出同一份文件（不依赖随机数）。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

HEADERS = [
    "批次号",
    "住院号",
    "抽查科室",
    "抽查日期",
    "抽查备注",
    "事件类型",
    "文书时间",
    "医嘱时间",
    "事件ID",
    "记录性质",
]

#: GBK 装不下、GB18030 装得下的生僻字（现场从外院系统粘贴时常见）。
#: 㿝 是「疝」的异体字，在旧病历与外院系统中确实会出现。
RARE_CHARS = "㿝㐂䶮"

TITLE = "住院病历核心制度执行链抽查批次明细表（2026 年第 48 周）"

# 每条记录：住院号原样写法 / 科室 / 抽查日期 / 备注 / 事件类型 / 文书时间 /
# 医嘱时间 / 事件ID / 记录性质
ROWS = [
    # —— 批次一 ——
    ("0000123456", "骨科", "2026-11-30", "术前讨论已完成，需核对开单时序",
     "术前讨论记录", "2026-11-28 09:30:00", None, "DOC-0001", "首次记录"),
    ("0000123456", None, None, None,
     "手术医嘱", None, "2026-11-28 08:00:00", "ORD-0001", "首次记录"),
    ("0000123456", None, None, None,
     "首次病程记录", "2026-11-28 10:00:00", None, "DOC-0002", "首次记录"),
    (789001, "泌尿外科", "2026-11-30", "常规抽查",
     "术前讨论记录", "2026-11-27 08:00:00", None, "DOC-0003", "首次记录"),
    (789001, None, None, None,
     "手术医嘱", None, "2026-11-27 09:30:00", "ORD-0002", "首次记录"),
    (789001, None, None, None,
     "手术医嘱", None, "2026-11-27 11:00:00", "ORD-0003", "首次记录"),
    ("3.45002E+05", "普外科", "2026/11/30",
     f"外院转入，既往记录含生僻字（{RARE_CHARS}），核对时注意编码",
     "术前讨论记录", "2026-11-29 14:00:00", None, "DOC-0004", "补记"),
    ("3.45002E+05", None, None, None,
     "手术医嘱", None, "2026-11-29 10:00:00", "ORD-0004", "首次记录"),
    ("456003", "神经外科", "2026-11-30", "",
     "手术医嘱", None, "2026-11-29 16:00:00", "ORD-0005", "首次记录"),
    (None, None, None, "（本行由旧版导出模板产生，缺住院号与事件类型）",
     None, None, None, None, None),
    (None, "消化内科", None, "抽查备注行：住院号被导出工具吞掉",
     None, None, None, None, None),
    # —— 批次二 ——
    ("567004", "心脏外科", "2026-11-24", "术前讨论时间与开单时间需核对",
     "术前讨论记录", "2026-11-23 20:00:00", None, "DOC-0005", "首次记录"),
    ("567004", None, None, None,
     "手术医嘱", None, "2026-11-23 15:00:00", "ORD-0006", "首次记录"),
    ("0000678005", "胸外科", "2026-11-24", "术前讨论时间待核",
     "术前讨论记录", "2026-11-23 10:00:00", None, "DOC-0006", "首次记录"),
    ("0000678005", None, None, None,
     "手术医嘱", None, "2026-11-23 12:00:00", "ORD-0007", "首次记录"),
]

#: 批次号按住院分批：前 11 行属批次一，后 5 行属批次二。
BATCH_BOUNDARY = 11
BATCH_IDS = ["B2026-W48-01", "B2026-W47-02"]

THIN = Side(style="thin", color="D0D7E2")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEADER_FILL = PatternFill("solid", fgColor="E8EDF5")
BANNER_FILL = PatternFill("solid", fgColor="F2F5FA")


def build_workbook() -> Workbook:
    """按真实形态构造工作簿。"""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "抽查批次明细"

    last_col = len(HEADERS)
    title_row = 1
    group_row = 2
    header_row = 3
    first_data_row = 4

    # 标题横幅（横向合并）
    sheet.cell(row=title_row, column=1, value=TITLE)
    sheet.merge_cells(start_row=title_row, start_column=1, end_row=title_row, end_column=last_col)
    title_cell = sheet.cell(row=title_row, column=1)
    title_cell.font = Font(bold=True, size=13)
    title_cell.fill = BANNER_FILL
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[title_row].height = 26

    # 分组表头（横向合并）
    for start, end, label in (
        (1, 2, "批次信息"),
        (3, 5, "抽查信息"),
        (6, last_col, "制度节点事件"),
    ):
        cell = sheet.cell(row=group_row, column=start, value=label)
        sheet.merge_cells(start_row=group_row, start_column=start, end_row=group_row, end_column=end)
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal="center")
        cell.border = BORDER

    # 真正表头行
    for index, name in enumerate(HEADERS, start=1):
        cell = sheet.cell(row=header_row, column=index, value=name)
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
        cell.border = BORDER
        cell.alignment = Alignment(horizontal="center")

    # 数据行
    for offset, row_values in enumerate(ROWS):
        excel_row = first_data_row + offset
        batch_index = 0 if offset < BATCH_BOUNDARY else 1
        (
            visit_no,
            dept,
            check_date,
            remark,
            event_type,
            doc_time,
            order_time,
            event_id,
            amend,
        ) = row_values
        values = [
            BATCH_IDS[batch_index],
            visit_no,
            dept,
            check_date,
            remark,
            event_type,
            doc_time,
            order_time,
            event_id,
            amend,
        ]
        for column_index, value in enumerate(values, start=1):
            if value is None:
                continue
            cell = sheet.cell(row=excel_row, column=column_index, value=value)
            cell.border = BORDER
            if column_index in (7, 8):
                cell.number_format = "@"  # 时间按文本存放，考验日期解析
            if column_index == 2 and isinstance(value, int):
                cell.number_format = "0"

    last_data_row = first_data_row + len(ROWS) - 1

    # 批次号纵向合并（读表时需要向下补齐）
    sheet.merge_cells(
        start_row=first_data_row, start_column=1,
        end_row=first_data_row + BATCH_BOUNDARY - 1, end_column=1,
    )
    sheet.merge_cells(
        start_row=first_data_row + BATCH_BOUNDARY, start_column=1,
        end_row=last_data_row, end_column=1,
    )
    for row in range(first_data_row, last_data_row + 1):
        cell = sheet.cell(row=row, column=1)
        cell.border = BORDER
        cell.alignment = Alignment(horizontal="center", vertical="center")

    # 抽查科室按住院纵向合并（同一住院只填一次科室）
    visit_blocks = [
        (first_data_row, first_data_row + 2),
        (first_data_row + 3, first_data_row + 5),
        (first_data_row + 6, first_data_row + 7),
        (first_data_row + 8, first_data_row + 8),
        (first_data_row + 11, first_data_row + 12),
        (first_data_row + 13, first_data_row + 14),
    ]
    for start, end in visit_blocks:
        if end > start:
            sheet.merge_cells(start_row=start, start_column=3, end_row=end, end_column=3)
        cell = sheet.cell(row=start, column=3)
        cell.border = BORDER
        for row in range(start, end + 1):
            sheet.cell(row=row, column=3).border = BORDER

    # 尾部两个空列：导出模板多带出来的列（有列宽与边框，无表头无内容）
    for column_index in (last_col + 1, last_col + 2):
        letter = get_column_letter(column_index)
        sheet.column_dimensions[letter].width = 9
        for row in range(header_row, last_data_row + 1):
            sheet.cell(row=row, column=column_index).border = BORDER

    # 整行为空的脏行（导出工具留下的空行）
    sheet.cell(row=last_data_row + 1, column=1).border = BORDER

    widths = {"A": 16, "B": 14, "C": 12, "D": 13, "E": 34, "F": 16, "G": 21, "H": 21, "I": 12, "J": 11}
    for letter, width in widths.items():
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A4"

    return workbook


def main() -> int:
    parser = argparse.ArgumentParser(description="生成真实形态批次清单样例")
    parser.add_argument(
        "--out",
        default="tests/samples/batch_sample.xlsx",
        help="输出路径，默认 tests/samples/batch_sample.xlsx",
    )
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    workbook = build_workbook()
    workbook.save(out_path)
    print(f"已生成 {out_path}（{len(ROWS)} 行明细，含 2 个批次、{len(BATCH_IDS)} 段合并表头）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
