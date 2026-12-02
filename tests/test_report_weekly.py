"""《核心制度执行链核查表》聚合导出验收。

这组测试守住四件事：

1. **导出行数与断点数一致**——核查表不能少写、不能多写；
2. **每行都带得住依据**——住院号、条款号、条款定位、证据文书 ID 一个不缺；
3. **「系统没判」与「系统判为不违规」分得开**——拒判、判不了、补记标记、
   本次不判说明各自单列成数，不能混进合规；
4. **材料脱敏**——住院号按院内脱敏规则掩码，材料里不出现患者姓名与身份证。
"""

from __future__ import annotations

import csv
import re
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from csqc.models import BREAKPOINT_COLUMNS
from csqc.report.masking import MASK_KEEP_PREFIX, mask_visit_no
from csqc.report.weekly import (
    BREAKPOINTS_FILENAME,
    CHECK_TABLE_HEADERS,
    PENDING_HEADERS,
    STATS_HEADERS,
    WEEKLY_TABLE_FILENAME,
    build_from_batch,
    build_from_db,
    export_weekly_check_table,
    write_weekly_check_table,
)
from csqc.rules.table import load_table

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"

#: 身份证号形态（18 位，末位可能为 X）。
ID_CARD_RE = re.compile(r"\b\d{17}[\dXx]\b")


@pytest.fixture(scope="module")
def table():
    return load_table()


@pytest.fixture(scope="module")
def check_table(table):
    return build_from_batch([SAMPLE], table=table)


@pytest.fixture(scope="module")
def exported(check_table, tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("weekly")
    return write_weekly_check_table(check_table, out_dir)


def _sheet_rows(exported, name):
    workbook = load_workbook(exported.table_path)
    sheet = workbook[name]
    rows = [tuple(row) for row in sheet.iter_rows(values_only=True)]
    workbook.close()
    return rows


def _cell_text(value) -> str:
    return "" if value is None else str(value)


# --------------------------------------------------------------------------- 脱敏规则


def test_mask_visit_no_keeps_prefix_and_masks_the_rest():
    """住院号保留前 4 位，其余等长掩码。"""
    assert mask_visit_no("123456") == "1234**"
    assert mask_visit_no("345002") == "3450**"
    assert mask_visit_no("678005") == "6780**"
    assert len(mask_visit_no("123456")) == len("123456"), "掩码不得改变长度"
    assert mask_visit_no("345") == "***", "位数不足时整体掩码"
    assert mask_visit_no("") == ""
    assert mask_visit_no(None) == ""


def test_mask_visit_no_does_not_leak_the_original_number():
    masked = mask_visit_no("123456")
    assert "3456" not in masked
    assert masked.count("*") == 2 == len("123456") - MASK_KEEP_PREFIX


# --------------------------------------------------------------------------- 主表


def test_exported_row_count_matches_breakpoint_count(check_table, exported):
    """导出行的条数与断点数一致（表头不算）。"""
    rows = _sheet_rows(exported, "核心制度执行链核查表")
    assert len(rows) - 1 == len(check_table.rows)
    assert len(check_table.rows) >= 1, "样例批次至少应跑出一条断点"


def test_each_row_carries_visit_rule_clause_and_doc_id(exported):
    """每行都带住院号、条款号、条款定位与证据文书 ID。"""
    rows = _sheet_rows(exported, "核心制度执行链核查表")
    header = [str(value) for value in rows[0]]
    assert header == list(CHECK_TABLE_HEADERS)
    index = {name: position for position, name in enumerate(header)}
    for row in rows[1:]:
        assert _cell_text(row[index["住院号（已脱敏）"]]), "住院号不能为空"
        assert _cell_text(row[index["条款号"]]), "条款号不能为空"
        assert _cell_text(row[index["条款定位"]]), "条款定位不能为空"
        assert _cell_text(row[index["证据文书ID"]]), "证据文书 ID 不能为空"
        assert _cell_text(row[index["依据条款原文"]]), "依据条款原文不能为空"


def test_row_clause_matches_the_rule_table(check_table):
    """核查表里的条款定位与依据原文，取自条款表本身。"""
    rule_table = load_table()
    r1 = rule_table.rule("R1")
    assert r1 is not None
    row = next(item for item in check_table.rows if item.rule_code == "R1")
    assert row.rule_clause == r1.clause
    assert r1.clause_quote in row.basis_clause
    assert row.clause_version == rule_table.version


# --------------------------------------------------------------------------- 统计口径


def test_stats_sheet_separates_rejects_from_compliant(check_table, exported):
    """「系统没判」与「系统判为不违规」必须分得开。"""
    rows = _sheet_rows(exported, "统计口径")
    header = [str(value) for value in rows[0]]
    assert header == list(STATS_HEADERS)
    values = {str(row[0]): _cell_text(row[1]) for row in rows[1:]}

    assert int(values["断点条数（待人工核对）"]) == len(check_table.rows)
    assert int(values["合规条数"]) == check_table.stats.compliant
    assert int(values["待人工判定（拒判）条数"]) == check_table.stats.rejected
    assert int(values["判不了条数"]) == check_table.stats.undecidable
    assert int(values["补记标记条数"]) == check_table.stats.amended
    assert int(values["抽查住院数"]) == check_table.stats.visits

    assert check_table.stats.rejected > 0, "样例批次应至少有一条待人工判定"
    assert check_table.stats.rejected != check_table.stats.compliant, (
        "待人工判定与合规不是同一件事，样例里两者不应恰好相等"
    )
    assert check_table.stats.breakpoints > 0


def test_stats_sheet_records_clause_version_and_basis(exported):
    """表内注明所用的条款表版本号与依据文号。"""
    rows = _sheet_rows(exported, "统计口径")
    values = {str(row[0]): _cell_text(row[1]) for row in rows[1:]}
    rule_table = load_table()
    assert values["条款表版本"] == rule_table.version
    assert values["依据文号"] == rule_table.basis["doc_number"]
    assert values["依据标题"] == rule_table.basis["title"]
    assert values["依据文件"]
    assert "脱敏" in values["脱敏规则"]


def test_pending_sheet_lists_rejects_with_missing_fields(check_table, exported):
    """待人工判定清单逐条写明缺哪个字段。"""
    rows = _sheet_rows(exported, "待人工判定")
    header = [str(value) for value in rows[0]]
    assert header == list(PENDING_HEADERS)
    assert len(rows) - 1 == len(check_table.pending) == check_table.stats.rejected
    for row in rows[1:]:
        assert _cell_text(row[3]), "必须写明缺少哪个字段"
        assert "无法判定" in _cell_text(row[4])


# --------------------------------------------------------------------------- 脱敏断言


def test_exported_visit_numbers_are_masked(check_table, exported, table):
    """导出材料里的住院号一律掩码，原始住院号不出现。"""
    from csqc.ingest.file_drop import read_batch_xlsx

    raw_visits = {
        event.visit_no for event in read_batch_xlsx(SAMPLE, table).events
    }
    assert raw_visits, "样例应至少有一个住院"
    workbook = load_workbook(exported.table_path)
    try:
        blob = "\n".join(
            _cell_text(cell)
            for sheet in workbook.worksheets
            for row in sheet.iter_rows(values_only=True)
            for cell in row
        )
    finally:
        workbook.close()
    for visit_no in raw_visits:
        assert visit_no not in blob, f"材料里出现了未脱敏的住院号 {visit_no}"
        assert mask_visit_no(visit_no) in blob
    assert check_table.rows[0].visit_no == mask_visit_no(
        check_table.rows[0].visit_no
    ), "核查表行的住院号本身就是掩码后的"


def test_breakpoints_csv_is_masked_and_keeps_column_order(exported):
    """配套断点清单：列序不变，住院号已脱敏。"""
    with exported.breakpoints_path.open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == list(BREAKPOINT_COLUMNS)
    assert len(rows) - 1 >= 1
    for row in rows[1:]:
        assert "*" in row[0], "断点清单的住院号必须是掩码后的"
        assert row[0].count("*") == len(row[0]) - MASK_KEEP_PREFIX


def _write_batch_with_phi(path: Path) -> Path:
    """造一份带「患者姓名 / 身份证号」两列的批次清单。

    现场导出表常带这两列；产品内部结构本来就不收它们，导出材料更不能带。
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([
        "批次号", "住院号", "抽查科室", "事件类型", "文书时间", "医嘱时间",
        "事件ID", "患者姓名", "身份证号",
    ])
    sheet.append([
        "B2026-W48-01", "0000123456", "骨科", "术前讨论记录",
        "2026-11-28 09:30:00", None, "DOC-0001", "张三", "110101199003074512",
    ])
    sheet.append([
        None, "0000123456", None, "手术医嘱", None, "2026-11-28 08:00:00",
        "ORD-0001", "张三", "110101199003074512",
    ])
    sheet.append([
        None, "567004", "心脏外科", "术前讨论记录", "2026-11-23 20:00:00",
        None, "DOC-0005", "李四", "310101198807156612",
    ])
    sheet.append([
        None, "567004", None, "手术医嘱", None, "2026-11-23 15:00:00",
        "ORD-0006", "李四", "310101198807156612",
    ])
    workbook.save(path)
    workbook.close()
    return path


def test_material_carries_no_patient_name_or_id_card(table, tmp_path):
    """源表带姓名与身份证，导出材料里一个都不许有。"""
    batch = _write_batch_with_phi(tmp_path / "phi_batch.xlsx")
    out_dir = tmp_path / "out"
    export = export_weekly_check_table(
        batch_paths=[batch], out_dir=out_dir, table=table
    )
    assert export.rows >= 1, "样例应至少跑出一条断点"

    workbook = load_workbook(export.table_path)
    try:
        blob = "\n".join(
            _cell_text(cell)
            for sheet in workbook.worksheets
            for row in sheet.iter_rows(values_only=True)
            for cell in row
        )
    finally:
        workbook.close()

    assert "张三" not in blob and "李四" not in blob
    assert "110101199003074512" not in blob
    assert not ID_CARD_RE.search(blob), "材料里不应出现身份证号形态的数字"

    with export.breakpoints_path.open(encoding="utf-8") as handle:
        csv_blob = handle.read()
    assert "张三" not in csv_blob and "李四" not in csv_blob
    assert not ID_CARD_RE.search(csv_blob)


# --------------------------------------------------------------------------- 常驻库口径


def test_db_mode_reads_breakpoints_and_states(table, tmp_path):
    """常驻库口径：断点、整改状态与住院数都从库里读。"""
    from csqc.service.worker import JudgeWorker

    db_path = tmp_path / "csqc.db"
    worker = JudgeWorker(db_path=db_path, table=table)
    events = _sample_events()
    worker.process_events(events, source="batch_xlsx", batch_no="B2026-W48-01")

    check_table = build_from_db(db_path, table=table)
    assert len(check_table.rows) == 2, "库里两条断点，核查表应出两行"
    assert check_table.stats.breakpoints == 2
    assert check_table.stats.visits >= 1
    assert all(row.state == "detected" for row in check_table.rows)
    assert all(row.state_label == "待确认" for row in check_table.rows)
    assert check_table.rows[0].visit_no.count("*") >= 1, "库里口径同样脱敏"

    export = write_weekly_check_table(check_table, tmp_path / "out")
    assert export.table_path.exists()
    assert export.breakpoints_path.exists()


def test_db_mode_stats_sheet_marks_unavailable_counts_as_unlisted(table, tmp_path):
    """常驻摘要没单列的项写「未单列」，不冒充 0。"""
    from csqc.service.worker import JudgeWorker

    db_path = tmp_path / "csqc.db"
    worker = JudgeWorker(db_path=db_path, table=table)
    worker.process_events(_sample_events(), source="batch_xlsx", batch_no="B1")

    check_table = build_from_db(db_path, table=table)
    export = write_weekly_check_table(check_table, tmp_path / "out")
    rows = _sheet_rows(export, "统计口径")
    values = {str(row[0]): _cell_text(row[1]) for row in rows[1:]}
    assert values["判不了条数"] == "未单列"
    assert values["本次不判说明条数"] == "未单列"
    assert values["待人工判定（拒判）条数"].isdigit()


def _sample_events():
    """两条会判出倒挂的住院事件。"""
    from datetime import datetime

    from csqc.models import VisitDocEvent

    def event(visit_no, doc_id, node_kind, hour, minute=0, amend=False):
        return VisitDocEvent(
            visit_no=visit_no,
            doc_id=doc_id,
            node_kind=node_kind,
            event_time=datetime(2026, 11, 28, hour, minute),
            staff_code="S001",
            template_code="",
            amend_flag=amend,
            source_ref="batch_xlsx:sample.xlsx#行4",
        )

    return [
        event("123456", "DOC-0001", "preop_discussion", 9, 30),
        event("123456", "ORD-0001", "surgery_order", 8, 0),
        event("567004", "DOC-0005", "preop_discussion", 20, 0),
        event("567004", "ORD-0006", "surgery_order", 15, 0),
    ]


# --------------------------------------------------------------------------- 空批与命令行


def test_empty_batch_produces_empty_table_with_headers(table, tmp_path):
    """空批次（只有表头没有数据行）不崩：表头还在，条数为 0。"""
    empty = tmp_path / "empty.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([
        "批次号", "住院号", "抽查科室", "抽查日期", "抽查备注",
        "事件类型", "文书时间", "医嘱时间", "事件ID", "记录性质",
    ])
    workbook.save(empty)
    workbook.close()

    export = export_weekly_check_table(
        batch_paths=[empty], out_dir=tmp_path / "out", table=table
    )
    assert export.rows == 0
    rows = _sheet_rows(export, "核心制度执行链核查表")
    assert len(rows) == 1, "只有表头，没有数据行"
    assert [str(value) for value in rows[0]] == list(CHECK_TABLE_HEADERS)


def test_export_requires_exactly_one_input(table, tmp_path):
    """两个输入都没给、或都给了，都要报错而不是猜。"""
    with pytest.raises(ValueError):
        export_weekly_check_table(out_dir=tmp_path, table=table)
    with pytest.raises(ValueError):
        export_weekly_check_table(
            batch_paths=[SAMPLE], db_path=tmp_path / "csqc.db", table=table
        )


def test_db_mode_with_clause_index_picks_version_by_event_time(table, tmp_path):
    """常驻库口径带版本索引时，按**事件发生时间**选版本。

    这条守住 ``python -m csqc.cli weekly --db ...``：CLI 会把版本索引一起
    传进来，库里每条断点记的是**当时**那版条款，11 月的住院不能被 12 月
    发布的新版条款污染。
    """
    from csqc.rules.loader import load_index
    from csqc.service.worker import JudgeWorker

    index = load_index()
    assert index is not None, "随包条款表应带版本索引"

    db_path = tmp_path / "csqc.db"
    worker = JudgeWorker(db_path=db_path, table=table)
    worker.process_events(_sample_events(), source="batch_xlsx", batch_no="B1")

    export = export_weekly_check_table(
        db_path=db_path,
        out_dir=tmp_path / "out",
        table=table,
        index=index,
    )
    assert export.rows == 2
    check_table = build_from_db(db_path, table=table, index=index)
    versions = {row.clause_version for row in check_table.rows}
    assert versions == {"2026.12.01"}, f"11 月的住院应按当时那版条款：{versions}"
    assert "2026.12.01" in check_table.meta["条款表版本区间"]


def test_cli_weekly_from_resident_db_runs(table, tmp_path):
    """常驻库口径的 CLI 也能跑通（README「快速开始」里写着这条命令）。"""
    from csqc.service.worker import JudgeWorker

    db_path = tmp_path / "csqc.db"
    worker = JudgeWorker(db_path=db_path, table=table)
    worker.process_events(_sample_events(), source="batch_xlsx", batch_no="B1")

    out_dir = tmp_path / "out"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "weekly",
            "--db",
            str(db_path),
            "--out-dir",
            str(out_dir),
        ],
        cwd=str(PROJECT_ROOT),
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "统计口径" in result.stdout
    assert (out_dir / WEEKLY_TABLE_FILENAME).exists()
    assert (out_dir / BREAKPOINTS_FILENAME).exists()


def test_cli_weekly_command_runs(tmp_path):
    """一条命令出核查表（离线路径）。"""
    out_dir = tmp_path / "out"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "weekly",
            "--batch",
            str(SAMPLE),
            "--out-dir",
            str(out_dir),
        ],
        cwd=str(PROJECT_ROOT),
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "待人工判定" in result.stdout
    assert "脱敏" in result.stdout
    assert (out_dir / WEEKLY_TABLE_FILENAME).exists()
    assert (out_dir / BREAKPOINTS_FILENAME).exists()


def test_cli_weekly_rejects_two_inputs(tmp_path):
    """同时给批次与库要报错，不是二选一之外的第三种行为。"""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "weekly",
            "--batch",
            str(SAMPLE),
            "--db",
            str(tmp_path / "csqc.db"),
            "--out-dir",
            str(tmp_path / "out"),
        ],
        cwd=str(PROJECT_ROOT),
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "二选一" in result.stderr
