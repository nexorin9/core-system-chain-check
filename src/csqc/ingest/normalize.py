"""取数层归一化：把现场的各种写法收敛成同一套内部表示。

现场导出表与只读视图里，同一件事有很多种写法。这层把它们抹平：

* **编码**：UTF-8 / UTF-8-BOM / GB18030。现场从外院系统粘过来的表常是
  GB18030——含 GBK 装不下的生僻字，按 GBK 解会直接抛 ``UnicodeDecodeError``；
* **住院号**：``0000123456`` 补零、``3.45002E+05`` 科学计数法、Excel 数值型；
* **时间**：``2026-11-30`` / ``2026/11/30`` / ``20261130`` / 带时分秒 /
  Excel 序列号 / ``datetime`` 对象；
* **尾随空列**：导出模板多带出来的无内容列；
* **脏行**：整行为空、或关键字段为空的行——跳过但计数，**不静默丢弃**。

所有函数都是纯函数，不碰文件、不碰数据库，便于单独测试与被三条适配层共用。
"""

from __future__ import annotations

import codecs
import math
import re
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

#: 编码探测顺序：先试 UTF-8，再退 GB18030。
#: GB18030 能编几乎所有字节序列，所以必须放在 UTF-8 之后。
_ENCODING_CANDIDATES: Tuple[str, ...] = ("utf-8", "gb18030")

#: 科学计数法形态的住院号。
_SCIENTIFIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")

#: 日期分隔符（``/`` 与 ``.`` 都要归一成 ``-``）。
_DATE_SEP_RE = re.compile(r"[/.]")

#: 紧凑日期形态 ``20261130``。
_COMPACT_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")

#: 支持的时间文本格式。
_TIME_FORMATS: Tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
)

#: Excel 序列号的基准日（Excel 以 1899-12-30 为第 0 天）。
_EXCEL_EPOCH = datetime(1899, 12, 30)


def detect_encoding(data: bytes) -> str:
    """探测一段字节的编码。

    Args:
        data: 原始字节。

    Returns:
        编码名：``utf-8`` / ``utf-8-sig`` / ``gb18030``。

    Raises:
        ValueError: 既不是 UTF-8 也不是 GB18030（消息写明该找谁处理）。
    """
    if data.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    for encoding in _ENCODING_CANDIDATES:
        try:
            data.decode(encoding)
        except UnicodeDecodeError:
            continue
        return encoding
    raise ValueError(
        "无法识别文件编码：既不是 UTF-8 也不是 GB18030。"
        "请让信息科在导出时指定编码，或把文件另存为 UTF-8 后重新投递"
    )


def decode_bytes(data: bytes) -> Tuple[str, str]:
    """解码一段字节，返回 ``(文本, 编码名)``。"""
    encoding = detect_encoding(data)
    return data.decode(encoding), encoding


def normalize_visit_no(value: object) -> str:
    """把住院号归一到字符串形态。

    去掉补零前导零、消掉科学计数法、去掉小数点尾巴；
    数字型住院号（Excel 里被当成数值）按整数还原。

    Args:
        value: 原始住院号（字符串 / 整数 / 浮点 / ``None``）。

    Returns:
        归一后的住院号；空值返回空串。
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        if value.is_integer():
            return str(int(value))
        return str(value)

    text = str(value).strip()
    if not text:
        return ""
    if _SCIENTIFIC_RE.match(text):
        try:
            number = float(text)
        except ValueError:
            return text
        text = str(int(number)) if number.is_integer() else str(number)
    if "." in text and text.replace(".", "", 1).isdigit():
        text = text.split(".", 1)[0]
    text = text.lstrip("0")
    return text or "0"


def parse_event_time(value: object) -> Optional[datetime]:
    """把单元格值解析成时间。

    支持 ``datetime`` / ``date`` 对象、``2026-11-30``、``2026/11/30``、
    ``2026.11.30``、``20261130``、``2026-11-30 09:30:00``、
    ``2026-11-30 09:30``、``2026-11-30T09:30:00`` 与 Excel 序列号。

    解析不出来返回 ``None``，由调用方计入缺字段——**不静默当成「时间正常」**。

    Args:
        value: 原始时间值。

    Returns:
        解析出的时间；解析失败返回 ``None``。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _excel_serial_to_datetime(float(value))

    text = str(value).strip()
    if not text:
        return None

    compact = _COMPACT_DATE_RE.match(text)
    if compact:
        year, month, day = compact.groups()
        try:
            return datetime(int(year), int(month), int(day))
        except ValueError:
            return None

    normalized = _DATE_SEP_RE.sub("-", text)
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    return None


def _excel_serial_to_datetime(serial: float) -> Optional[datetime]:
    """Excel 序列号转时间。"""
    if serial <= 0 or serial > 2958466:  # 9999-12-31 之后
        return None
    try:
        return _EXCEL_EPOCH + timedelta(days=serial)
    except (OverflowError, ValueError):
        return None


def cell_text(value: object) -> str:
    """单元格转成去空白的字符串（``datetime`` 走标准形态）。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def is_blank_row(values: Tuple[object, ...]) -> bool:
    """整行是否没有内容（导出工具留下的空行）。"""
    return all(cell_text(value) == "" for value in values)


def strip_trailing_empty_columns(
    rows: List[Tuple[object, ...]],
) -> Tuple[List[Tuple[object, ...]], int]:
    """剔除表格尾部的空列。

    导出模板常常多带出来一两列：有列宽、有边框、无表头无内容。

    Args:
        rows: 表格所有行。

    Returns:
        ``(裁剪后的行, 剔除的列数)``。
    """
    last_used = -1
    for row in rows:
        for index, cell in enumerate(row):
            if cell_text(cell) != "":
                last_used = max(last_used, index)
    if last_used < 0:
        return list(rows), 0
    width = last_used + 1
    trimmed = [row[:width] for row in rows]
    original_width = max((len(row) for row in rows), default=0)
    return trimmed, max(0, original_width - width)


def normalize_header(text: object) -> str:
    """表头归一：去空白、全角括号转半角、去掉尾部冒号。

    现场表头常带全角冒号与空格，列名对不上就会读不到数据。
    """
    value = cell_text(text)
    if not value:
        return ""
    value = value.replace("：", ":").replace("（", "(").replace("）", ")")
    value = re.sub(r"\s+", "", value)
    return value.rstrip(":").strip()
