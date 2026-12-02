"""出站整改单接口的字段契约：请求体逐字段校验 + 响应回执解析校验。

``docs/qc-issue-api.md`` 是本轮即落盘的**正式字段规范**。本模块把那份规范
变成**可执行的契约**：请求体少一个字段、类型不对、证据列表是空的，都在外发
之前被拦住——不给院内整改单系统发一份不合规的请求体。

四条纪律：

1. **规范即真源**：字段名、类型、必填与示例都登记在 :data:`REQUEST_FIELDS`
   与 :data:`EVIDENCE_FIELDS`；``tests/test_qc_issue_contract.py`` 会拿它们
   与 ``docs/qc-issue-api.md`` 的表格**逐行对照**——文档改了正文没改代码，
   契约测试立刻红。
2. **外发前拦**：不合规的请求体**一个字节都不发**（对端收不到请求），本地
   状态保持不变，也不进待重发队列（重发同样不合规）。
3. **响应也要校**：返回体缺 ``receipt_no``、或 ``receipt_no`` 不是字符串时
   **不当开单成功**——当成成功会重复建单，而重复建单在医务科那边是要挨批的。
4. **提示说人话**：报错带上字段路径（``evidence[].doc_time``），让人一眼知道
   哪一处不合规，而不是「参数错」三个字了事。

本模块只管**字段合规**；对端错误码怎么映射到本地状态与页面提示，见
:mod:`csqc.issues.errors`。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Tuple

#: 字段类型：字符串。
TYPE_STRING = "string"

#: 字段类型：数组。
TYPE_ARRAY = "array"


@dataclass(frozen=True)
class FieldSpec:
    """一条字段规范。

    Attributes:
        name: 字段名（``evidence`` 数组内的字段不带前缀）。
        type: 字段类型，取 :data:`TYPE_STRING` / :data:`TYPE_ARRAY`。
        required: 是否必填。
        note: 字段含义（与接口规范文档同义）。
        example: 示例值。
    """

    name: str
    type: str
    required: bool
    note: str
    example: str

    def as_row(self) -> Tuple[str, str, bool, str, str]:
        """转成表格一行（字段名 / 类型 / 必填 / 说明 / 示例）。"""
        return (self.name, self.type, self.required, self.note, self.example)


class ContractViolation(ValueError):
    """请求体或响应体不符合接口规范。

    Attributes:
        field: 不合规的字段路径（如 ``evidence[].doc_time``）。
        reason: 不合规的原因。
    """

    def __init__(self, field: str, reason: str) -> None:
        self.field = field
        self.reason = reason
        super().__init__(f"整改单接口契约不符：{field} —— {reason}")


#: 请求体字段规范（与 ``docs/qc-issue-api.md`` 第二节逐行对应）。
REQUEST_FIELDS: Tuple[FieldSpec, ...] = (
    FieldSpec(
        "visit_no",
        TYPE_STRING,
        True,
        "住院号（已去补零、去科学计数法）",
        "123456",
    ),
    FieldSpec(
        "rule_code",
        TYPE_STRING,
        True,
        "条款号，与本产品条款表一致",
        "R1",
    ),
    FieldSpec(
        "rule_clause",
        TYPE_STRING,
        True,
        "条款号全文，含制度名与条号",
        "八、术前讨论制度 · 第 3 条",
    ),
    FieldSpec(
        "evidence",
        TYPE_ARRAY,
        True,
        "证据文书列表，至少一条；按文书时间正序",
        "见下",
    ),
    FieldSpec(
        "suggest_owner_dept",
        TYPE_STRING,
        False,
        "建议整改责任科室编码；未知时留空串",
        "GK",
    ),
    FieldSpec(
        "idempotency_key",
        TYPE_STRING,
        True,
        "幂等键",
        "123456|R1|3f2a91c40d7b8e55",
    ),
)

#: ``evidence`` 数组内每个条目的字段规范。
EVIDENCE_FIELDS: Tuple[FieldSpec, ...] = (
    FieldSpec("doc_id", TYPE_STRING, True, "文书号 / 医嘱号", "DOC-0001"),
    FieldSpec(
        "doc_time",
        TYPE_STRING,
        True,
        "文书时间 YYYY-MM-DD HH:MM:SS",
        "2026-11-28 09:30:00",
    ),
    FieldSpec("doc_type", TYPE_STRING, True, "文书类型名称", "术前讨论记录"),
)


def request_field_names() -> Tuple[str, ...]:
    """请求体字段名（按规范顺序）。"""
    return tuple(spec.name for spec in REQUEST_FIELDS)


def evidence_field_names() -> Tuple[str, ...]:
    """证据条目字段名（按规范顺序）。"""
    return tuple(spec.name for spec in EVIDENCE_FIELDS)


def _type_name(value: Any) -> str:
    """值的类型名（用于报错文案）。"""
    return type(value).__name__


def validate_request_payload(payload: Mapping[str, Any]) -> None:
    """校验出站请求体是否符合接口规范。

    Args:
        payload: 请求体（字段名与 ``docs/qc-issue-api.md`` 一致）。

    Raises:
        ContractViolation: 必填字段缺失、字段类型不符、证据列表为空或证据条目
            字段缺失 / 类型不符。
    """
    if not isinstance(payload, Mapping):
        raise ContractViolation("body", f"请求体必须是 JSON 对象，实际为 {_type_name(payload)}")

    for spec in REQUEST_FIELDS:
        if spec.name not in payload:
            if spec.required:
                raise ContractViolation(spec.name, "必填字段缺失")
            continue
        value = payload[spec.name]
        if spec.type == TYPE_STRING:
            if not isinstance(value, str):
                raise ContractViolation(
                    spec.name,
                    f"字段类型应为 string，实际为 {_type_name(value)}",
                )
            if spec.required and not value.strip():
                raise ContractViolation(spec.name, "必填字段不能是空串")
        elif spec.type == TYPE_ARRAY:
            if not isinstance(value, list):
                raise ContractViolation(
                    spec.name,
                    f"字段类型应为 array，实际为 {_type_name(value)}",
                )

    evidence = payload.get("evidence")
    if isinstance(evidence, list):
        if not evidence:
            raise ContractViolation("evidence", "证据列表至少要有一条，不能为空")
        for index, item in enumerate(evidence):
            _validate_evidence_item(item, index)


def _validate_evidence_item(item: Any, index: int) -> None:
    """校验一条证据条目。

    Args:
        item: 证据条目。
        index: 条目下标（报错时写明是第几条）。

    Raises:
        ContractViolation: 条目不是对象、字段缺失或类型不符。
    """
    path = f"evidence[{index}]"
    if not isinstance(item, Mapping):
        raise ContractViolation(path, f"证据条目必须是对象，实际为 {_type_name(item)}")
    for spec in EVIDENCE_FIELDS:
        field_path = f"{path}.{spec.name}"
        if spec.name not in item:
            raise ContractViolation(field_path, "必填字段缺失")
        value = item[spec.name]
        if not isinstance(value, str):
            raise ContractViolation(
                field_path,
                f"字段类型应为 string，实际为 {_type_name(value)}",
            )
        if not value.strip():
            raise ContractViolation(field_path, "必填字段不能是空串")


def validate_response_payload(payload: Mapping[str, Any]) -> str:
    """校验响应体并取出回执号。

    Args:
        payload: 对端返回体。

    Returns:
        回执号（``receipt_no``）。

    Raises:
        ContractViolation: 返回体不是对象、缺 ``receipt_no``、或 ``receipt_no``
            不是非空字符串。
    """
    if not isinstance(payload, Mapping):
        raise ContractViolation("body", f"返回体必须是 JSON 对象，实际为 {_type_name(payload)}")
    if "receipt_no" not in payload:
        raise ContractViolation(
            "receipt_no",
            "返回体缺少必填字段；缺回执号不能当作开单成功（重试会重复建单）",
        )
    receipt_no = payload["receipt_no"]
    if not isinstance(receipt_no, str):
        raise ContractViolation(
            "receipt_no",
            f"字段类型应为 string，实际为 {_type_name(receipt_no)}",
        )
    if not receipt_no.strip():
        raise ContractViolation("receipt_no", "回执号不能是空串")
    return receipt_no


def contract_rows() -> List[Dict[str, Any]]:
    """契约表（给文档与页面用的一行行字段规范）。

    Returns:
        每行含 ``name`` / ``type`` / ``required`` / ``note`` / ``example``。
    """
    rows: List[Dict[str, Any]] = []
    for spec in REQUEST_FIELDS:
        name, type_name, required, note, example = spec.as_row()
        rows.append(
            {
                "name": name,
                "type": type_name,
                "required": required,
                "note": note,
                "example": example,
            }
        )
    for spec in EVIDENCE_FIELDS:
        name, type_name, required, note, example = spec.as_row()
        rows.append(
            {
                "name": f"evidence[].{name}",
                "type": type_name,
                "required": required,
                "note": note,
                "example": example,
            }
        )
    return rows


__all__ = [
    "EVIDENCE_FIELDS",
    "REQUEST_FIELDS",
    "TYPE_ARRAY",
    "TYPE_STRING",
    "ContractViolation",
    "FieldSpec",
    "contract_rows",
    "evidence_field_names",
    "request_field_names",
    "validate_request_payload",
    "validate_response_payload",
]
