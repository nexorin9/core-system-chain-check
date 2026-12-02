"""取数适配层 A：质控科批次清单文件投递。

现场形态：质控专员把一份「住院病历核心制度执行链抽查批次明细表」放进
``inbox/batch/``，服务读到后与 HIS 只读视图补齐的文书事件合并判定。

这份导出表的真实脏点，本模块必须全部吃掉：

* 多表头（标题横幅行 + 分组表头行 + 真正表头行）；
* 合并单元格（批次号纵向合并、抽查科室按住院分块合并，读取时非锚点单元格为空）；
* 尾随空列（导出时多带出来、无表头无内容的列）；
* 空值脏行（整行为空，或只有备注没有住院号）；
* 住院号补零（``0000123456``）与科学计数法（``3.45002E+05``）；
* 抽查日期为文本（``2026-11-30`` / ``2026/11/30``）；
* GB18030 生僻字（GBK 装不下的字符）——CSV 投递时按编码探测解码。

**批次清单的完整性核对**：清单里列了住院、这次却一条制度事件都没取到
（缺号）；事件行里冒出清单没登记的住院（多号）；同一个住院号出现在两个批次
（重复）——三种情况都**报错并列出清单**，不静默丢弃。核对只在清单确实带
「抽查信息」块时生效，其他导出模板自动跳过。

适配层只负责把表读成内部结构 :class:`~csqc.models.VisitDocEvent`，
判定与口径不归它管。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from openpyxl import load_workbook

from ..models import VisitDocEvent
from ..rules.table import RuleTable
from .base import (
    AdapterError,
    AdapterResult,
    BaseAdapter,
    IngestStats,
    STATUS_OK,
    place_event,
)
from .normalize import (
    cell_text,
    decode_bytes,
    is_blank_row,
    normalize_header,
    normalize_visit_no,
    parse_event_time,
    strip_trailing_empty_columns,
)

#: 取数源标识。
SOURCE = "batch_xlsx"

#: 规范时间语义 → 本投递形态的列名。其他取数形态（HIS 只读视图）映射到同一规范语义。
DELIVERY_TIME_COLUMNS: Dict[str, str] = {
    "doc_time": "文书时间",
    "order_time": "医嘱时间",
}

#: 必须出现的表头列，用于在多表头里定位真正的表头行。
REQUIRED_HEADERS: Tuple[str, ...] = ("批次号", "住院号", "事件类型")

#: 关键列名。
BATCH_NO_COLUMN = "批次号"
VISIT_NO_COLUMN = "住院号"
DEPT_COLUMN = "抽查科室"
EVENT_TYPE_COLUMN = "事件类型"
EVENT_ID_COLUMN = "事件ID"
AMEND_COLUMN = "记录性质"

#: 批次清单里可能出现的「书写人」列名。
#:
#: 质控科的导出模板不一：有的写主数据员工号（MDM 人员主键），有的写 HIS
#: 工号。两种写法都要收下——**绑定成同一个人由 MDM 适配层做**，本层只管
#: 原样带上，不猜是哪一套编号。没有这一列时工号留空，判定内核据此把
#: 「查房频次」这类要人员级别的子项转拒判。
STAFF_COLUMN_CANDIDATES: Tuple[str, ...] = (
    "书写人工号",
    "书写人",
    "经治医师工号",
    "经治医生工号",
)

#: 批次清单里可能出现的「段落序号」列名。
#:
#: 一份文书里含多段时（文书正文里既有术前讨论记录段、又有查房记录段），
#: 导出表会给出该事件对应的是文书的第几段。带了这一列，证据回指就不只
#: 能指到导出表的那一行，还能指到文书里的那一段；没有这一列时照旧只给
#: 行号，**不猜**段落序号。
PARAGRAPH_COLUMN_CANDIDATES: Tuple[str, ...] = (
    "段落序号",
    "文书段落序号",
    "段号",
)

#: 投递目录里认的扩展名。
DELIVERY_SUFFIXES: Tuple[str, ...] = (".xlsx", ".csv")


@dataclass
class BatchIntegrity:
    """批次清单的完整性核对结果。

    Attributes:
        missing_visits: 缺号——清单里登记了、这次却一条制度事件都没取到的住院。
        extra_visits: 多号——事件行里出现、但清单没登记的住院。
        duplicate_visits: 同一个住院号出现在多个批次号下。
        notes: 核对过程中的说明（如某项核对因导出模板缺列而跳过）。
    """

    missing_visits: List[str] = field(default_factory=list)
    extra_visits: List[str] = field(default_factory=list)
    duplicate_visits: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """核对是否通过（没有缺号、多号与重复）。"""
        return not (self.missing_visits or self.extra_visits or self.duplicate_visits)

    @property
    def issue_count(self) -> int:
        """问题条目总数。"""
        return (
            len(self.missing_visits)
            + len(self.extra_visits)
            + len(self.duplicate_visits)
        )

    def summary(self) -> str:
        """一句话说明核对结果；通过时给出通过语。"""
        if self.ok:
            return "批次清单完整性核对通过"
        parts: List[str] = []
        if self.missing_visits:
            parts.append(
                f"缺号 {len(self.missing_visits)} 个（清单里登记了但本次导出没有任何制度事件）："
                + "、".join(self.missing_visits)
            )
        if self.extra_visits:
            parts.append(
                f"多号 {len(self.extra_visits)} 个（事件行里出现但清单未登记）："
                + "、".join(self.extra_visits)
            )
        if self.duplicate_visits:
            parts.append(
                f"跨批次重复 {len(self.duplicate_visits)} 个（同一住院号出现在多个批次）："
                + "、".join(self.duplicate_visits)
            )
        return "批次清单完整性核对不通过：" + "；".join(parts)


class BatchIntegrityError(ValueError):
    """批次清单完整性核对不通过。

    Attributes:
        integrity: 核对结果明细。
    """

    def __init__(self, integrity: BatchIntegrity) -> None:
        self.integrity = integrity
        super().__init__(integrity.summary())


@dataclass
class BatchReadResult:
    """一次投递读取的结果。

    Attributes:
        events: 内部事件列表。
        stats: 脏数据统计。
        integrity: 批次清单完整性核对结果。
        files: 读到的文件名。
        visit_depts: 住院号 → 抽查科室。核查表按科室分组要用它，
            所以随事件一起交出去，不让报表层重新解析一遍表。
    """

    events: List[VisitDocEvent] = field(default_factory=list)
    stats: IngestStats = field(default_factory=IngestStats)
    integrity: BatchIntegrity = field(default_factory=BatchIntegrity)
    files: List[str] = field(default_factory=list)
    visit_depts: Dict[str, str] = field(default_factory=dict)


@dataclass
class _VisitState:
    """一个住院在清单里的登记情况。"""

    declared: bool = False
    events: int = 0
    batches: List[str] = field(default_factory=list)
    dept: str = ""


def _column_index(headers: Sequence[str], name: str) -> Optional[int]:
    """按列名取列下标；没有这一列返回 ``None``。"""
    if name in headers:
        return headers.index(name)
    return None


def _vertical_fill_rows(
    merged_ranges: Sequence,
    rows: List[Tuple[object, ...]],
) -> Dict[int, Dict[int, object]]:
    """算出纵向合并单元格的向下补齐表。

    返回 ``{行下标: {列下标: 锚点值}}``。**只补真正落在合并区里的格**，
    导出工具留下的真空格不补——补错了会把脏行伪装成有科室的行。
    """
    fills: Dict[int, Dict[int, object]] = {}
    for rng in merged_ranges:
        if rng.min_row == rng.max_row or rng.min_col != rng.max_col:
            continue
        anchor_row = rng.min_row - 1
        column = rng.min_col - 1
        if anchor_row >= len(rows):
            continue
        anchor_row_values = rows[anchor_row]
        if column >= len(anchor_row_values):
            continue
        anchor_value = anchor_row_values[column]
        if cell_text(anchor_value) == "":
            continue
        for row in range(rng.min_row, rng.max_row + 1):
            fills.setdefault(row - 1, {})[column] = anchor_value
    return fills


def _find_header_row(rows: List[Tuple[object, ...]]) -> Optional[int]:
    """在多表头里定位真正的表头行下标；找不到返回 ``None``。"""
    for index, row in enumerate(rows):
        texts = {normalize_header(cell) for cell in row}
        if all(header in texts for header in REQUIRED_HEADERS):
            return index
    return None


def _build_events(
    rows: List[Tuple[object, ...]],
    headers: Sequence[str],
    fill_rows: Dict[int, Dict[int, object]],
    table: RuleTable,
    stats: IngestStats,
    source_prefix: str,
    row_number_offset: int,
) -> Tuple[List[VisitDocEvent], Dict[str, _VisitState]]:
    """把数据行转成内部事件，并顺带做批次清单完整性核对。

    Args:
        rows: 数据行（不含表头）。
        headers: 归一后的表头。
        fill_rows: 纵向合并的补齐表。
        table: 条款表。
        stats: 统计累加器。
        source_prefix: 来源指针前缀（如 ``batch_xlsx:xxx.xlsx``）。
        row_number_offset: 数据行第一行在原文件中的行号（用于行号回指）。

    Returns:
        ``(事件列表, 住院登记情况)``。
    """
    visit_col = _column_index(headers, VISIT_NO_COLUMN)
    type_col = _column_index(headers, EVENT_TYPE_COLUMN)
    id_col = _column_index(headers, EVENT_ID_COLUMN)
    amend_col = _column_index(headers, AMEND_COLUMN)
    batch_col = _column_index(headers, BATCH_NO_COLUMN)
    dept_col = _column_index(headers, DEPT_COLUMN)
    staff_col = None
    for candidate in STAFF_COLUMN_CANDIDATES:
        if candidate in headers:
            staff_col = headers.index(candidate)
            break
    paragraph_col = None
    for candidate in PARAGRAPH_COLUMN_CANDIDATES:
        if candidate in headers:
            paragraph_col = headers.index(candidate)
            break

    events: List[VisitDocEvent] = []
    visit_states: Dict[str, _VisitState] = {}
    seen_keys: set = set()

    for offset, row in enumerate(rows):
        excel_row = row_number_offset + offset
        if is_blank_row(row):
            stats.dirty_rows += 1
            stats.skipped_rows.append(f"{source_prefix}#行{excel_row}：整行为空")
            continue

        values = list(row)
        for column, anchor_value in fill_rows.get(offset, {}).items():
            if column >= len(values):
                continue
            if cell_text(values[column]) != "":
                continue
            values[column] = anchor_value
            stats.merged_fill_cells += 1

        if visit_col is None or type_col is None:
            continue

        visit_no = normalize_visit_no(values[visit_col])
        if visit_no:
            # 住院登记在脏行判定**之前**记一笔：清单里登记了住院、这次却
            # 一条制度事件都没取到（缺号），要能被查出来。
            state = visit_states.setdefault(visit_no, _VisitState())
            if dept_col is not None and dept_col < len(values):
                dept_text = cell_text(values[dept_col])
                if dept_text != "":
                    state.declared = True
                    state.dept = dept_text
            if batch_col is not None and batch_col < len(values):
                batch_no = cell_text(values[batch_col])
                if batch_no and batch_no not in state.batches:
                    state.batches.append(batch_no)

        event_label = cell_text(values[type_col])
        if not visit_no or not event_label:
            stats.dirty_rows += 1
            stats.skipped_rows.append(
                f"{source_prefix}#行{excel_row}：住院号或事件类型为空"
            )
            continue

        node_kind, _basis = place_event(table, doc_type=event_label)
        if node_kind is None:
            stats.unknown_event_types += 1
            stats.skipped_rows.append(
                f"{source_prefix}#行{excel_row}：事件类型「{event_label}」不在制度节点清单内"
            )
            continue

        node = table.node(node_kind)
        time_column = DELIVERY_TIME_COLUMNS.get(node.time_field) if node else None
        time_index = _column_index(headers, time_column) if time_column else None
        if time_column is None or time_index is None:
            stats.missing_time += 1
            stats.skipped_rows.append(
                f"{source_prefix}#行{excel_row}：缺少 {time_column or '事件时间'} 列"
            )
            continue

        event_time = parse_event_time(values[time_index])
        if event_time is None:
            stats.missing_time += 1
            stats.skipped_rows.append(
                f"{source_prefix}#行{excel_row}：{time_column} 无法解析为时间"
            )
            continue

        doc_id = cell_text(values[id_col]) if id_col is not None else ""
        if not doc_id:
            doc_id = f"{visit_no}-{node_kind}-{excel_row}"

        amend_flag = False
        if amend_col is not None and amend_col < len(values):
            amend_flag = "补记" in cell_text(values[amend_col])

        staff_code = ""
        if staff_col is not None and staff_col < len(values):
            staff_code = cell_text(values[staff_col])

        # 段落序号：导出表给了才带，给的是文书的第几段；没给不猜。
        paragraph_no = ""
        if paragraph_col is not None and paragraph_col < len(values):
            paragraph_no = cell_text(values[paragraph_col])

        key = (visit_no, node_kind, doc_id)
        if key in seen_keys:
            stats.duplicate_events += 1
            continue
        seen_keys.add(key)

        source_ref = f"{source_prefix}#行{excel_row}"
        if paragraph_no:
            source_ref = f"{source_ref}#段{paragraph_no}"

        events.append(
            VisitDocEvent(
                visit_no=visit_no,
                doc_id=doc_id,
                node_kind=node_kind,
                event_time=event_time,
                staff_code=staff_code,
                template_code="",
                amend_flag=amend_flag,
                source_ref=source_ref,
            )
        )
        state.events += 1
        stats.rows_read += 1

    return events, visit_states


def _check_integrity(
    visit_states: Dict[str, _VisitState],
    has_dept_column: bool,
) -> BatchIntegrity:
    """批次清单完整性核对。

    缺号：清单登记了住院但一条制度事件都没取到；
    多号：事件行里出现清单未登记的住院；
    重复：同一住院号出现在多个批次号下。

    清单里完全没有「抽查信息」列时（其他导出模板），缺号与多号无从核对，
    自动跳过并在备注里说明。
    """
    integrity = BatchIntegrity()
    if not has_dept_column:
        integrity.notes.append("本导出模板无抽查科室列，缺号与多号核对已跳过")
        return integrity

    declared_any = any(state.declared for state in visit_states.values())
    if not declared_any:
        integrity.notes.append("清单未登记抽查科室，缺号与多号核对已跳过")
    else:
        for visit_no, state in visit_states.items():
            if state.declared and state.events == 0:
                integrity.missing_visits.append(visit_no)
            elif not state.declared:
                integrity.extra_visits.append(visit_no)

    for visit_no, state in visit_states.items():
        if len(state.batches) > 1:
            integrity.duplicate_visits.append(visit_no)

    return integrity


def read_batch_xlsx(
    path: Path,
    table: RuleTable,
    *,
    strict_integrity: bool = False,
) -> BatchReadResult:
    """读一份批次清单 xlsx，产出内部事件列表。

    Args:
        path: 批次清单 xlsx 路径。
        table: 条款表，用于把文书类型归位到制度节点。
        strict_integrity: 为真时，完整性核对不通过直接抛
            :class:`BatchIntegrityError`。

    Returns:
        :class:`BatchReadResult`：事件列表 + 脏数据统计 + 完整性核对结果。

    Raises:
        FileNotFoundError: 文件不存在。
        ValueError: 找不到表头行（列被改名时给出可读错误）。
        BatchIntegrityError: ``strict_integrity`` 为真且核对不通过。
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"批次清单不存在：{path}")

    workbook = load_workbook(filename=str(path), data_only=True, read_only=False)
    sheet = workbook.active
    rows = [tuple(row) for row in sheet.iter_rows(values_only=True)]
    merged_ranges = list(sheet.merged_cells.ranges)
    workbook.close()

    stats = IngestStats(files=1)
    header_index = _find_header_row(rows)
    if header_index is None:
        raise ValueError(
            f"批次清单 {path.name} 找不到表头行（需要 {', '.join(REQUIRED_HEADERS)}），"
            "可能列名被改名，请检查导出模板"
        )

    trimmed, dropped_columns = strip_trailing_empty_columns(rows)
    stats.trailing_empty_columns += dropped_columns
    headers = [normalize_header(cell) for cell in trimmed[header_index]]

    visit_col = _column_index(headers, VISIT_NO_COLUMN)
    type_col = _column_index(headers, EVENT_TYPE_COLUMN)
    if visit_col is None or type_col is None:
        raise ValueError(
            f"批次清单 {path.name} 缺少列 {VISIT_NO_COLUMN} / {EVENT_TYPE_COLUMN}"
        )

    fill_rows = _vertical_fill_rows(merged_ranges, trimmed)
    source_prefix = f"batch_xlsx:{path.name}"
    events, visit_states = _build_events(
        rows=trimmed[header_index + 1 :],
        headers=headers,
        fill_rows={key - header_index - 1: value for key, value in fill_rows.items()},
        table=table,
        stats=stats,
        source_prefix=source_prefix,
        row_number_offset=header_index + 2,
    )

    integrity = _check_integrity(visit_states, DEPT_COLUMN in headers)
    if strict_integrity and not integrity.ok:
        raise BatchIntegrityError(integrity)

    return BatchReadResult(
        events=events,
        stats=stats,
        integrity=integrity,
        files=[path.name],
        visit_depts={
            visit_no: state.dept
            for visit_no, state in visit_states.items()
            if state.dept
        },
    )


def read_batch_csv(
    path: Path,
    table: RuleTable,
    *,
    strict_integrity: bool = False,
) -> BatchReadResult:
    """读一份 CSV 投递的批次清单。

    CSV 没有多表头与合并单元格，但**有编码坑**：现场从外院系统导出的清单
    常见 GB18030（含 GBK 装不下的生僻字），按 UTF-8 解会直接炸。

    Args:
        path: CSV 路径。
        table: 条款表。
        strict_integrity: 为真时，完整性核对不通过直接抛
            :class:`BatchIntegrityError`。

    Returns:
        :class:`BatchReadResult`。

    Raises:
        FileNotFoundError: 文件不存在。
        ValueError: 表头缺列或编码无法识别。
        BatchIntegrityError: ``strict_integrity`` 为真且核对不通过。
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"批次清单不存在：{path}")

    raw = path.read_bytes()
    try:
        text, _encoding = decode_bytes(raw)
    except ValueError as error:
        raise ValueError(f"批次清单 {path.name} 读取失败：{error}") from error

    rows = [tuple(row) for row in csv.reader(io.StringIO(text))]
    if not rows:
        raise ValueError(f"批次清单 {path.name} 是空文件")

    stats = IngestStats(files=1)
    headers = [normalize_header(cell) for cell in rows[0]]
    if VISIT_NO_COLUMN not in headers or EVENT_TYPE_COLUMN not in headers:
        raise ValueError(
            f"批次清单 {path.name} 缺少列 {VISIT_NO_COLUMN} / {EVENT_TYPE_COLUMN}"
        )

    events, visit_states = _build_events(
        rows=rows[1:],
        headers=headers,
        fill_rows={},
        table=table,
        stats=stats,
        source_prefix=f"batch_csv:{path.name}",
        row_number_offset=2,
    )
    integrity = _check_integrity(visit_states, DEPT_COLUMN in headers)
    if strict_integrity and not integrity.ok:
        raise BatchIntegrityError(integrity)

    return BatchReadResult(
        events=events,
        stats=stats,
        integrity=integrity,
        files=[path.name],
        visit_depts={
            visit_no: state.dept
            for visit_no, state in visit_states.items()
            if state.dept
        },
    )


def read_batch(
    path: Path,
    table: RuleTable,
    *,
    strict_integrity: bool = False,
) -> BatchReadResult:
    """按扩展名分派到 xlsx 或 CSV 读取。"""
    suffix = Path(path).suffix.lower()
    if suffix == ".csv":
        return read_batch_csv(path, table, strict_integrity=strict_integrity)
    return read_batch_xlsx(path, table, strict_integrity=strict_integrity)


class BatchFileAdapter(BaseAdapter):
    """批次清单投递适配器：监听投递目录，把新到的清单读进内部结构。

    文件投递是**无状态**形态：每次读到的就是当下这批，因此不落快照
    (``persist_snapshot = False``)。目录不可读时抛
    :class:`~csqc.ingest.base.AdapterError`，由基类按失败处理。
    """

    source_name = SOURCE
    persist_snapshot = False

    def __init__(
        self,
        directory: Path,
        table: RuleTable,
        store=None,
    ) -> None:
        """Args:
        directory: 投递目录。
        table: 条款表。
        store: 快照存储（本形态不用，保留给基类接口一致）。
        """
        super().__init__(store=store)
        self.directory = Path(directory)
        self.table = table

    def delivery_files(self) -> List[Path]:
        """列出投递目录里认的清单文件（按文件名排序，保证可复现）。"""
        try:
            entries = sorted(self.directory.iterdir())
        except FileNotFoundError as error:
            raise AdapterError(
                SOURCE, f"投递目录不存在：{self.directory}", str(error)
            ) from error
        except PermissionError as error:
            raise AdapterError(
                SOURCE,
                f"投递目录不可读：{self.directory}，请检查目录权限"
                "（质控科投递目录一般只允许信息科账号写入）",
                str(error),
            ) from error
        except OSError as error:
            raise AdapterError(
                SOURCE, f"投递目录读取失败：{self.directory}", str(error)
            ) from error
        return [
            path
            for path in entries
            if path.is_file() and path.suffix.lower() in DELIVERY_SUFFIXES
        ]

    def _load(self) -> AdapterResult:
        """读投递目录里的全部清单。"""
        stats = IngestStats()
        events: List[VisitDocEvent] = []
        files: List[str] = []
        integrities: List[BatchIntegrity] = []

        for path in self.delivery_files():
            try:
                result = read_batch(path, self.table)
            except (ValueError, OSError) as error:
                # 读不出清单（列被改名、编码不对、文件损坏）要变成**取数失败**
                # 交给基类降级，而不是把异常抛给调用方——现场看到的是
                # 「这个源不可用」，不是一个没人接的异常堆栈。
                raise AdapterError(
                    SOURCE,
                    f"批次清单读取失败：{error}",
                    f"{path.name}",
                ) from error
            events.extend(result.events)
            stats.merge(result.stats)
            files.extend(result.files)
            integrities.append(result.integrity)

        merged = BatchIntegrity()
        for item in integrities:
            merged.missing_visits.extend(item.missing_visits)
            merged.extra_visits.extend(item.extra_visits)
            merged.duplicate_visits.extend(item.duplicate_visits)
            merged.notes.extend(item.notes)
        stats.files = len(files)

        return AdapterResult(
            source=self.source_name,
            events=events,
            stats=stats,
            status=STATUS_OK,
            meta={"files": files, "integrity": merged},
        )


__all__ = [
    "BatchFileAdapter",
    "BatchIntegrity",
    "BatchIntegrityError",
    "BatchReadResult",
    "DELIVERY_TIME_COLUMNS",
    "IngestStats",
    "SOURCE",
    "normalize_visit_no",
    "parse_event_time",
    "read_batch",
    "read_batch_csv",
    "read_batch_xlsx",
]
