#!/usr/bin/env python3
"""生成三路一致性用的批次清单样例。

这份样例与 ``tests/test_conformance.py`` 里的只读视图替身、主数据接口替身
**说的是同一份事实**：一次住院的三条制度事件。

同一份事实在三条通道上写法不同，这正是要验的东西：

* **投递通道**（本样例）：「书写人工号」列写的是**主数据员工号**
  （``MDM-000123``）——质控科的导出模板取自主数据系统；
* **只读视图通道**（测试里的 Oracle 替身）：``staff_code`` 写的是
  **HIS 工号**（``S001``）；
* **主数据通道**（测试里的 MDM 替身）：两个人员编号的对照表。

绑完人之后三条通道的事实必须**逐字段相等**。

样例同时带现场的脏点：多表头（标题横幅行 + 表头行）、合并单元格（批次号与
抽查科室纵向合并）、空值脏行、尾随空列、住院号补零、日期为文本。

用法：

.. code-block:: bash

    python scripts/make_conformance_sample.py --out tests/samples/conformance_batch.xlsx

脚本可重复执行，同一份代码产出同一份文件（不依赖随机数）。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

TITLE = "住院病历核心制度执行链抽查批次明细表（三路一致性对照片）"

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
    "书写人工号",
]

#: 三条共享事实（与只读视图替身、主数据替身逐条对应）。
#: 批次号 / 住院号 / 科室 / 抽查日期 / 备注 / 事件类型 / 文书时间 / 医嘱时间 /
#: 事件ID / 记录性质 / 书写人工号
ROWS = [
    ("B2026-48", "0000123456", "骨科", "2026-11-30", "术前讨论已完成，需核对开单时序",
     "术前讨论记录", "2026-11-28 09:30:00", None, "DOC-0001", "首次记录",
     "MDM-000123"),
    (None, "0000123456", None, None, None,
     "手术医嘱", None, "2026-11-28 08:00:00", "ORD-0001", "首次记录",
     "MDM-000124"),
    (None, "0000123456", None, None, None,
     "日常病程记录", "2026-11-28 10:00:00", None, "DOC-0002", "首次记录",
     "S999"),
    # 脏行：住院号为空，读取时跳过并计数，不得静默当成一条事实。
    (None, None, None, None, None,
     "术前讨论记录", "2026-11-28 11:00:00", None, "DOC-0099", "首次记录",
     "MDM-000123"),
]


def build_workbook() -> Workbook:
    """构造工作簿（标题横幅 + 表头 + 数据行 + 尾随空列）。"""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "抽查明细"

    sheet.cell(row=1, column=1, value=TITLE)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(HEADERS))
    title_cell = sheet.cell(row=1, column=1)
    title_cell.font = Font(bold=True, size=13)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 24

    header_fill = PatternFill("solid", fgColor="DCE6F1")
    for index, name in enumerate(HEADERS, start=1):
        cell = sheet.cell(row=2, column=index, value=name)
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for offset, row in enumerate(ROWS):
        excel_row = 3 + offset
        for index, value in enumerate(row, start=1):
            sheet.cell(row=excel_row, column=index, value=value)

    # 批次号与抽查科室纵向合并（现场导出模板的常见做法）。
    sheet.merge_cells(start_row=3, start_column=1, end_row=3 + len(ROWS) - 1, end_column=1)
    sheet.merge_cells(start_row=3, start_column=3, end_row=3 + len(ROWS) - 1, end_column=3)

    # 尾随空列：有列宽、有边框、无表头无内容。
    sheet.column_dimensions[get_column_letter(len(HEADERS) + 1)].width = 12

    widths = [14, 14, 12, 12, 26, 16, 20, 20, 12, 12, 16]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    return workbook


def main() -> None:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="生成三路一致性对照片")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("tests/samples/conformance_batch.xlsx"),
        help="输出路径（默认 tests/samples/conformance_batch.xlsx）",
    )
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    build_workbook().save(args.out)
    print(f"已生成 {args.out}")


if __name__ == "__main__":
    main()
