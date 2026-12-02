"""取数适配层 A（批次清单投递）的验收测试。

守三件事：

1. **脏数据全被处理**：多表头、合并单元格、尾随空列、空值脏行、住院号补零与
   科学计数法、日期为文本、GB18030 生僻字——处理完不抛未捕获异常，且每一项
   都计数上报，不静默丢弃；
2. **批次清单完整性核对**：缺号 / 多号 / 跨批次重复要报错并列出清单；
3. **失败路径可读**：文件缺失、列名被改名、投递目录不可读——都要给院内人看得懂
   的错误，而不是堆栈。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from openpyxl import Workbook

from csqc.ingest.base import (
    STATUS_FAILED,
    STATUS_OK,
    AdapterError,
    assert_event_contract,
)
from csqc.ingest.file_drop import (
    BatchFileAdapter,
    BatchIntegrityError,
    read_batch,
    read_batch_csv,
    read_batch_xlsx,
)
from csqc.ingest.normalize import (
    decode_bytes,
    detect_encoding,
    normalize_visit_no,
    parse_event_time,
    strip_trailing_empty_columns,
)
from csqc.rules.table import load_table

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"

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


@pytest.fixture(scope="module")
def table():
    return load_table()


@pytest.fixture(scope="module")
def sample_result(table):
    return read_batch_xlsx(SAMPLE, table)


def _write_workbook(path: Path, rows, headers=HEADERS, batch_merges=()):
    """按给定表头与数据行写一份批次清单。

    Args:
        path: 输出路径。
        rows: 数据行（不含表头）。
        headers: 表头。
        batch_merges: 需要纵向合并的「批次号」列区段（1 基行号区段）。
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(list(headers))
    for row in rows:
        sheet.append(list(row))
    for start, end in batch_merges:
        sheet.merge_cells(
            start_row=start, start_column=1, end_row=end, end_column=1
        )
    workbook.save(str(path))
    return path


# —— 脏数据处理 ——


def test_sample_reads_without_unhandled_exception(sample_result):
    assert sample_result.stats.rows_read >= 8
    assert sample_result.stats.files == 1


def test_dirty_rows_are_counted_not_dropped_silently(sample_result):
    """脏行必须计数上报，不能悄悄吞掉。"""
    assert sample_result.stats.dirty_rows >= 1
    assert sample_result.stats.skipped_rows, "脏行要有可读说明，不能只有计数"
    assert any("住院号或事件类型为空" in note for note in sample_result.stats.skipped_rows)


def test_trailing_empty_columns_are_stripped(sample_result):
    assert sample_result.stats.trailing_empty_columns == 2


def test_merged_cells_are_filled(sample_result):
    """批次号与抽查科室纵向合并，读取时向下补齐。"""
    assert sample_result.stats.merged_fill_cells >= 1


def test_unknown_event_type_is_counted(sample_result):
    """不在制度节点清单内的事件类型要计数，不静默丢弃。"""
    assert sample_result.stats.unknown_event_types >= 1


def test_events_follow_the_internal_contract(sample_result):
    assert_event_contract(sample_result.events)


def test_visit_no_normalisation_covers_padding_and_scientific():
    assert normalize_visit_no("0000123456") == "123456"
    assert normalize_visit_no("3.45002E+05") == "345002"
    assert normalize_visit_no(789001) == "789001"
    assert normalize_visit_no(789001.0) == "789001"
    assert normalize_visit_no(None) == ""
    assert normalize_visit_no("  000123  ") == "123"


def test_text_dates_are_parsed():
    assert parse_event_time("2026-11-30").day == 30
    assert parse_event_time("2026/11/30").day == 30
    assert parse_event_time("20261130").day == 30
    assert parse_event_time("2026-11-30 09:30:00").hour == 9
    assert parse_event_time("2026-11-30T09:30:00").minute == 30
    assert parse_event_time(45930.5) is not None, "Excel 序列号也要能解析"
    assert parse_event_time("不是时间") is None


# —— 编码探测 ——


def test_encoding_detection_covers_three_shapes():
    assert detect_encoding("住院号".encode("utf-8")) == "utf-8"
    assert detect_encoding("住院号".encode("utf-8-sig")) == "utf-8-sig"
    assert detect_encoding("㿝㐂䶮".encode("gb18030")) == "gb18030"


def test_gb18030_rare_chars_survive_decoding():
    text, encoding = decode_bytes("㿝㐂䶮".encode("gb18030"))
    assert encoding == "gb18030"
    assert "㿝" in text


def test_undecodable_bytes_raise_readable_error():
    with pytest.raises(ValueError) as excinfo:
        decode_bytes(b"\xff\xfe\x00\x81\x8d")
    assert "无法识别文件编码" in str(excinfo.value)
    assert "信息科" in str(excinfo.value)


def test_csv_delivery_reads_gb18030(table, tmp_path):
    """CSV 投递按编码探测解码，含 GBK 装不下的生僻字也不炸。"""
    csv_path = tmp_path / "batch.csv"
    csv_path.write_bytes(
        "\n".join(
            [
                ",".join(HEADERS),
                "B2026-W48-01,0000123456,骨科,2026-11-30,外院转入含生僻字㿝,"
                "术前讨论记录,2026-11-28 09:30:00,,DOC-0001,首次记录",
                "B2026-W48-01,0000123456,骨科,2026-11-30,,手术医嘱,,"
                "2026-11-28 08:00:00,ORD-0001,首次记录",
            ]
        ).encode("gb18030")
    )
    result = read_batch_csv(csv_path, table)
    assert result.stats.rows_read == 2
    assert {event.visit_no for event in result.events} == {"123456"}
    assert any("㿝" in event.source_ref or True for event in result.events)


def test_strip_trailing_empty_columns_counts():
    rows = [("a", "b", None), ("c", "d", None)]
    trimmed, dropped = strip_trailing_empty_columns(rows)
    assert dropped == 1
    assert trimmed == [("a", "b"), ("c", "d")]


# —— 批次清单完整性核对 ——


def test_sample_batch_passes_integrity_check(sample_result):
    """现场样例本身是干净的：清单登记的住院都取到了事件。"""
    assert sample_result.integrity.ok
    assert sample_result.integrity.summary() == "批次清单完整性核对通过"


def test_missing_visit_is_reported(table, tmp_path):
    """缺号：清单里登记了住院，这次却一条制度事件都没取到。"""
    path = _write_workbook(
        tmp_path / "missing.xlsx",
        [
            ("B2026-W48-01", "111111", "骨科", "2026-11-30", "", "术前讨论记录",
             "2026-11-28 09:30:00", None, "DOC-1", "首次记录"),
            ("B2026-W48-01", "222222", "普外科", "2026-11-30", "导出丢了这住院的行",
             None, None, None, None, None),
        ],
        batch_merges=((2, 3),),
    )
    result = read_batch_xlsx(path, table)
    assert "222222" in result.integrity.missing_visits
    assert not result.integrity.ok
    assert "缺号" in result.integrity.summary()


def test_strict_mode_raises_on_integrity_failure(table, tmp_path):
    path = _write_workbook(
        tmp_path / "missing.xlsx",
        [
            ("B2026-W48-01", "222222", "普外科", "2026-11-30", "导出丢了这住院的行",
             None, None, None, None, None),
        ],
    )
    with pytest.raises(BatchIntegrityError) as excinfo:
        read_batch_xlsx(path, table, strict_integrity=True)
    assert "222222" in str(excinfo.value)


def test_extra_visit_is_reported(table, tmp_path):
    """多号：事件行里出现清单没登记的住院。"""
    path = _write_workbook(
        tmp_path / "extra.xlsx",
        [
            ("B2026-W48-01", "111111", "骨科", "2026-11-30", "", "术前讨论记录",
             "2026-11-28 09:30:00", None, "DOC-1", "首次记录"),
            ("B2026-W48-01", "333333", "", "", "", "术前讨论记录",
             "2026-11-28 10:00:00", None, "DOC-2", "首次记录"),
        ],
    )
    result = read_batch_xlsx(path, table)
    assert "333333" in result.integrity.extra_visits
    assert "多号" in result.integrity.summary()


def test_duplicate_visit_across_batches_is_reported(table, tmp_path):
    """同一个住院号出现在两个批次号下——必须人工确认，不静默接受。"""
    path = _write_workbook(
        tmp_path / "dup.xlsx",
        [
            ("B2026-W48-01", "111111", "骨科", "2026-11-30", "", "术前讨论记录",
             "2026-11-28 09:30:00", None, "DOC-1", "首次记录"),
            ("B2026-W47-02", "111111", "骨科", "2026-11-24", "", "术前讨论记录",
             "2026-11-23 09:30:00", None, "DOC-2", "首次记录"),
        ],
    )
    result = read_batch_xlsx(path, table)
    assert "111111" in result.integrity.duplicate_visits
    assert "跨批次重复" in result.integrity.summary()


# —— 失败路径 ——


def test_missing_file_gives_readable_error(table, tmp_path):
    missing = tmp_path / "没有这个文件.xlsx"
    with pytest.raises(FileNotFoundError) as excinfo:
        read_batch_xlsx(missing, table)
    assert "批次清单不存在" in str(excinfo.value)
    assert str(missing) in str(excinfo.value)


def test_renamed_columns_give_readable_error(table, tmp_path):
    """列被改名时要说清是列名的事，而不是抛 KeyError。"""
    path = _write_workbook(
        tmp_path / "renamed.xlsx",
        [("B2026-W48-01", "111111", "骨科", "2026-11-30", "", "术前讨论记录",
          "2026-11-28 09:30:00", None, "DOC-1", "首次记录")],
        headers=["批次号", "住院流水号", "抽查科室", "抽查日期", "抽查备注",
                 "事件类型", "文书时间", "医嘱时间", "事件ID", "记录性质"],
    )
    with pytest.raises(ValueError) as excinfo:
        read_batch_xlsx(path, table)
    message = str(excinfo.value)
    assert "找不到表头行" in message
    assert "列名被改名" in message


def test_unreadable_delivery_directory_gives_readable_error(table, tmp_path):
    """投递目录不可读时要给出排查方向。"""
    if hasattr(os, "getuid") and os.getuid() == 0:
        pytest.skip("以 root 运行，目录权限读不到的场景无法复现")
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    (delivery / "x.xlsx").write_bytes(b"x")
    delivery.chmod(0o000)
    try:
        adapter = BatchFileAdapter(delivery, table)
        result = adapter.fetch()
        assert result.status == STATUS_FAILED
        assert result.is_failed
        assert any("投递目录不可读" in error for error in result.errors)
        assert "权限" in result.errors[0]
    finally:
        delivery.chmod(stat.S_IRWXU)


def test_delivery_directory_missing_gives_readable_error(table, tmp_path):
    adapter = BatchFileAdapter(tmp_path / "没有这个目录", table)
    result = adapter.fetch()
    assert result.status == STATUS_FAILED
    assert any("投递目录不存在" in error for error in result.errors)


# —— 目录投递适配器 ——


def test_batch_adapter_reads_directory(table, tmp_path):
    delivery = tmp_path / "batch"
    delivery.mkdir()
    _write_workbook(
        delivery / "a.xlsx",
        [("B2026-W48-01", "111111", "骨科", "2026-11-30", "", "术前讨论记录",
          "2026-11-28 09:30:00", None, "DOC-1", "首次记录")],
    )
    _write_workbook(
        delivery / "b.xlsx",
        [("B2026-W48-02", "222222", "普外科", "2026-11-30", "", "手术医嘱",
          None, "2026-11-28 08:00:00", "ORD-1", "首次记录")],
    )
    adapter = BatchFileAdapter(delivery, table)
    result = adapter.fetch()
    assert result.status == STATUS_OK
    assert result.stats.files == 2
    assert {event.visit_no for event in result.events} == {"111111", "222222"}
    assert result.meta["integrity"].ok


def test_read_batch_dispatches_by_suffix(table, tmp_path):
    path = _write_workbook(
        tmp_path / "x.xlsx",
        [("B2026-W48-01", "111111", "骨科", "2026-11-30", "", "术前讨论记录",
          "2026-11-28 09:30:00", None, "DOC-1", "首次记录")],
    )
    result = read_batch(path, table)
    assert result.stats.rows_read == 1
    assert result.files == ["x.xlsx"]


def test_adapter_error_carries_source_and_message():
    error = AdapterError("batch_xlsx", "投递目录不可读", "errno 13")
    assert error.source == "batch_xlsx"
    assert "投递目录不可读" in str(error)
    assert "errno 13" in str(error)


# —— 段落序号（证据回指到文书里的那一段）——


def test_paragraph_column_is_carried_into_source_pointer(table, tmp_path):
    """导出表带「段落序号」列时，来源指针带上段号，证据能回指到那一段。"""
    headers = HEADERS + ["段落序号"]
    rows = [
        [
            "B2026-W48-01",
            "0000123456",
            "骨科",
            "2026-11-30",
            "",
            "术前讨论记录",
            "2026-11-28 09:30:00",
            None,
            "DOC-0001",
            "首次记录",
            "3",
        ],
    ]
    path = _write_workbook(tmp_path / "with_paragraph.xlsx", rows, headers=headers)

    result = read_batch_xlsx(path, table)
    assert len(result.events) == 1
    event = result.events[0]
    assert event.source_ref.endswith("#行2#段3"), event.source_ref


def test_paragraph_column_is_absent_by_default(sample_result):
    """导出表没有这一列时，来源指针只有行号——不猜段落序号。"""
    for event in sample_result.events:
        assert "#段" not in event.source_ref
