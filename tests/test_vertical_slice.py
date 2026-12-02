"""竖切验收：真实形态批次清单 → 带依据的判定 → 落盘断点清单。

这组测试守住的是「一条命令能跑通」与「依据说得出」两件事，
不追求覆盖面（覆盖面在后续任务逐条补）。
"""

from __future__ import annotations

import csv
import subprocess
import sys
from pathlib import Path

import pytest

from csqc.ingest.file_drop import (
    normalize_visit_no,
    parse_event_time,
    read_batch_xlsx,
)
from csqc.judge.inversion import judge_partial_order
from csqc.models import BREAKPOINT_COLUMNS
from csqc.report.breakpoints_csv import write_breakpoints_csv
from csqc.rules.table import load_table

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"


@pytest.fixture(scope="module")
def table():
    return load_table()


@pytest.fixture(scope="module")
def ingest(table):
    return read_batch_xlsx(SAMPLE, table)


@pytest.fixture(scope="module")
def judged(ingest, table):
    return judge_partial_order(ingest.events, table)


def test_sample_exists_and_reads(ingest):
    assert SAMPLE.exists(), "批次样例缺失，先跑 scripts/make_batch_sample.py"
    assert ingest.stats.rows_read >= 8
    assert ingest.stats.dirty_rows >= 1, "脏行应被计数而不是静默丢弃"


def test_vertical_slice_produces_breakpoints(judged):
    assert len(judged.breakpoints) >= 1, "至少应跑出一条带依据的判定"
    row = judged.breakpoints[0].as_row()
    assert len(row) == len(BREAKPOINT_COLUMNS)


def test_breakpoint_carries_clause_and_quote(judged):
    bp = judged.breakpoints[0]
    assert bp.rule_code == "R1"
    assert "术前讨论制度" in bp.rule_clause
    assert "术前讨论完成后，方可开具手术医嘱" in bp.basis_clause
    assert bp.verdict == "倒挂"
    assert bp.node_kind == "preop_discussion"
    assert bp.expected_time_field == "doc_time"


def test_inversion_is_detected_for_the_expected_visit(judged):
    visits = {bp.visit_no for bp in judged.breakpoints}
    assert "123456" in visits, "补零住院号归一后应命中术前讨论晚于手术医嘱的住院"
    assert "567004" in visits, "第二批次的时序倒挂同样应被查出"


def test_compliant_visit_has_no_breakpoint(judged):
    assert "789001" not in {bp.visit_no for bp in judged.breakpoints}
    assert judged.compliant >= 2


def test_amend_is_not_judged_as_inversion(judged):
    """补记只标记，不判违规（官方文件未规定补记违规性）。"""
    assert "345002" not in {bp.visit_no for bp in judged.breakpoints}
    assert any("345002" in note for note in judged.amended)


def test_missing_node_is_undecided_not_compliant(judged):
    """缺一侧记录时是「未判定」，不能静默当成合规。"""
    assert "456003" not in {bp.visit_no for bp in judged.breakpoints}
    assert any("456003" in note for note in judged.undecided)


def test_visit_no_normalisation():
    assert normalize_visit_no("0000123456") == "123456"
    assert normalize_visit_no("0000678005") == "678005"
    assert normalize_visit_no("3.45002E+05") == "345002"
    assert normalize_visit_no(789001) == "789001"
    assert normalize_visit_no(None) == ""


def test_text_datetime_parsing():
    assert parse_event_time("2026-11-28 09:30:00").hour == 9
    assert parse_event_time("2026-11-28 09:30").minute == 30
    assert parse_event_time("2026-11-28").hour == 0
    assert parse_event_time("不是时间") is None


def test_rare_chars_are_gb18030_only():
    """样例里的生僻字必须 GB18030 可编、GBK 不可编，才算真的踩到编码坑。"""
    from openpyxl import load_workbook

    workbook = load_workbook(filename=str(SAMPLE), data_only=True)
    sheet = workbook.active
    text = "\n".join(
        str(value)
        for row in sheet.iter_rows(values_only=True)
        for value in row
        if value is not None
    )
    workbook.close()
    for char in "㿝㐂䶮":
        assert char in text, f"样例缺少生僻字 {char}"
        assert char.encode("gb18030")
        with pytest.raises(UnicodeEncodeError):
            char.encode("gbk")


def test_cli_writes_breakpoint_csv(tmp_path):
    out_path = tmp_path / "breakpoints.csv"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "judge",
            "--batch",
            str(SAMPLE),
            "--out",
            str(out_path),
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
    with out_path.open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == list(BREAKPOINT_COLUMNS)
    assert len(rows) - 1 >= 1
    assert rows[1][0].startswith("1") or rows[1][0].isdigit()


def test_breakpoint_csv_column_order(tmp_path):
    out_path = tmp_path / "b.csv"
    write_breakpoints_csv([], out_path)
    with out_path.open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows == [list(BREAKPOINT_COLUMNS)]
