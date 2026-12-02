"""出站整改单接口的**契约测试**。

``docs/qc-issue-api.md`` 是本轮即落盘的正式字段规范。这组测试把那份规范变成
可执行的断言——**文档、代码、对端收到的报文三者必须一致**：

1. **字段逐个对齐** —— 规范文档第二节的字段表与代码里的字段真源
   （``REQUEST_FIELDS`` / ``EVIDENCE_FIELDS``）逐行相等；对端收到的请求体
   字段集与规范一字不差，类型与必填性都对得上；
2. **不合规即失败** —— 必填字段缺失、字段类型不对、证据列表为空、证据条目
   少字段，一律被本地契约闸拦下，**一个字节都不发出去**；
3. **响应也要校** —— 返回体缺 ``receipt_no``、或 ``receipt_no`` 不是字符串，
   不当作开单成功（当成成功会重复建单）；
4. **错误码 → 本地状态 + 页面提示** —— 四类对端错误码（重复单 / 参数错 /
   权限不足 / 服务不可用）各有确定的本地落点与页面文案，且规范文档第八节的
   映射表与代码里的 ``ERROR_CODES`` 逐行相等；
5. **幂等重投不产生第二张单** —— 同一批证据重复推，拿到同一个回执号，对端只
   收到一次请求；
6. **边界清楚** —— 本机回环替身只在测试数据层，凭据只从环境变量读，产品代码
   里既不写死对端地址与令牌，也不引用替身。

替身是真 HTTP 服务（回环地址 + 真 ``httpx`` 客户端），只作测试数据层；正式
对接是院内医务科整改单系统的 ``POST /api/v1/qc-issues``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import pytest

from csqc import db
from csqc.auth import ROLE_LABELS, ROLE_QC_OFFICER
from csqc.issues.client import (
    ISSUE_PATH,
    IssueEvidence,
    QcIssueClient,
    QcIssueRequest,
)
from csqc.issues.contract import (
    EVIDENCE_FIELDS,
    REQUEST_FIELDS,
    ContractViolation,
    contract_rows,
    evidence_field_names,
    request_field_names,
    validate_request_payload,
    validate_response_payload,
)
from csqc.issues.errors import (
    CODE_CONTRACT_VIOLATION,
    CODE_DUPLICATE,
    CODE_DUPLICATE_NO_RECEIPT,
    CODE_NETWORK_UNREACHABLE,
    CODE_PARAM_INVALID,
    CODE_PERMISSION_DENIED,
    CODE_PROTOCOL_VIOLATION,
    CODE_RATE_LIMITED,
    CODE_SERVICE_UNAVAILABLE,
    ERROR_CODES,
    handling_for_code,
)
from csqc.issues.outbox import Outbox
from csqc.issues.service import IssueService
from csqc.issues.state import BreakpointKey, StateStore
from csqc.models import STATE_LABELS, BreakpointState

DB_FILENAME = "csqc.db"
DOC_PATH = Path(__file__).resolve().parents[1] / "docs" / "qc-issue-api.md"
SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "csqc"

#: 规范文档里的类型写法 → 代码里的类型标记。
DOC_TYPE_ALIASES = {"array[object]": "array", "array[object]": "array"}


# —— 规范文档解析 ——


def _doc_text() -> str:
    """规范文档全文。"""
    return DOC_PATH.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """取某个二级标题下的正文。"""
    marker = f"## {heading}"
    assert marker in text, f"规范文档里找不到章节：{heading}"
    start = text.index(marker) + len(marker)
    rest = text[start:]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


def _table_rows(section_text: str) -> List[List[str]]:
    """取一张 Markdown 表格的单元格（跳过表头与分隔行）。"""
    rows: List[List[str]] = []
    for line in section_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells or set("".join(cells)) <= set("-: "):
            continue
        rows.append(cells)
    return rows[1:]  # 第一行是表头


def _doc_field_rows() -> Dict[str, Tuple[str, bool]]:
    """规范文档第二节的字段表：字段名 → (类型, 必填)。"""
    section = _section(_doc_text(), "二、请求体字段规范")
    fields: Dict[str, Tuple[str, bool]] = {}
    for cells in _table_rows(section):
        assert len(cells) >= 3, f"字段表行数不对：{cells}"
        name = cells[0].strip("`")
        type_text = DOC_TYPE_ALIASES.get(cells[1], cells[1])
        fields[name] = (type_text, cells[2] == "是")
    return fields


def _doc_mapping_rows() -> Dict[str, Dict[str, str]]:
    """规范文档第八节的映射表：错误码 → 语义 / 本地状态 / 重试 / 入队 / 提示。"""
    section = _section(_doc_text(), "八、错误码 → 本地状态与页面提示映射")
    rows: Dict[str, Dict[str, str]] = {}
    for cells in _table_rows(section):
        assert len(cells) >= 6, f"映射表行数不对：{cells}"
        rows[cells[0].strip("`")] = {
            "semantic": cells[1],
            "local_state": cells[2],
            "retryable": cells[3],
            "queued": cells[4],
            "page_hint": cells[5],
        }
    return rows


# —— 夹具 ——


@pytest.fixture()
def request_obj():
    """一条整改单请求（字段与规范文档的样例一致）。"""
    return QcIssueRequest(
        visit_no="123456",
        rule_code="R1",
        rule_clause="八、术前讨论制度 · 第 3 条",
        evidence=(
            IssueEvidence("DOC-0001", "2026-11-28 09:30:00", "术前讨论记录"),
            IssueEvidence("ORD-0007", "2026-11-28 08:00:00", "手术医嘱"),
        ),
        suggest_owner_dept="GK",
    )


@pytest.fixture()
def sleeps():
    """假休眠：记录退避间隔，不真的等。"""
    recorded: list = []
    return recorded


@pytest.fixture()
def connection(tmp_path):
    """数据库连接。"""
    conn = db.init_db(tmp_path / DB_FILENAME)
    yield conn
    conn.close()


@pytest.fixture()
def key():
    """一条断点的定位键。"""
    return BreakpointKey("123456", "R1", "preop_discussion", "DOC-0001")


@pytest.fixture()
def confirmed_breakpoint(connection, key):
    """一条已经过质控岗确认的断点（外发的前置条件）。"""
    states = StateStore(connection)
    states.register(
        key,
        rule_clause="八、术前讨论制度 · 第 3 条",
        verdict="倒挂",
        basis_clause="八、术前讨论制度 · 第 3 条",
        doc_time="2026-11-28 09:30:00",
        clause_version="2026.12.01",
    )
    states.transition(
        key,
        BreakpointState.CONFIRMED.value,
        operator=f"示例人员（{ROLE_LABELS[ROLE_QC_OFFICER]}）",
        roles=[ROLE_QC_OFFICER],
        reason="质控员确认该断点",
    )
    return states


def _client(server, sleeps, **kwargs) -> QcIssueClient:
    """按替身装配客户端（假休眠 + 短超时）。"""
    return QcIssueClient(
        server.base_url,
        "test-token",
        sleep=lambda seconds: sleeps.append(seconds),
        **kwargs,
    )


def _operator(role: str = ROLE_QC_OFFICER, name: str = "示例人员") -> str:
    """操作人字符串（带角色，便于回看时看清是谁干的）。"""
    return f"{name}（{ROLE_LABELS[role]}）"


class _BrokenRequest(QcIssueRequest):
    """请求体被改坏的请求（用来验证出站前的本地契约闸）。

    产品代码里的请求对象总是字段齐全的，这里刻意把报文改坏，看看外发之前
    有没有人拦。
    """

    def __init__(self, payload: Mapping[str, Any]) -> None:
        """Args:
        payload: 故意不合规的请求体。
        """
        super().__init__(visit_no="", rule_code="", rule_clause="", evidence=())
        self._broken_payload = dict(payload)

    def as_payload(self) -> Dict[str, Any]:
        """返回那份不合规的请求体。"""
        return dict(self._broken_payload)


# —— 规范文档 ↔ 代码字段表 ——


def test_doc_field_table_matches_code_spec():
    """规范文档第二节的字段表与代码里的字段真源逐行相等。"""
    doc_fields = _doc_field_rows()
    code_fields: Dict[str, Tuple[str, bool]] = {}
    for spec in REQUEST_FIELDS:
        code_fields[spec.name] = (spec.type, spec.required)
    for spec in EVIDENCE_FIELDS:
        code_fields[f"evidence[].{spec.name}"] = (spec.type, spec.required)

    assert set(doc_fields) == set(code_fields), (
        f"规范文档与代码的字段集不一致：文档 {sorted(doc_fields)}，"
        f"代码 {sorted(code_fields)}"
    )
    for name, (type_text, required) in doc_fields.items():
        assert code_fields[name] == (type_text, required), f"字段 {name} 不一致"


def test_doc_field_table_covers_every_contract_row():
    """契约表里的每一行都在规范文档里有对应条目。"""
    doc_fields = _doc_field_rows()
    for row in contract_rows():
        assert row["name"] in doc_fields, f"契约表里的 {row['name']} 没写进规范文档"


# —— 请求体逐字段 ——


def test_request_payload_matches_spec_field_by_field(qc_issue_server, request_obj, sleeps):
    """对端收到的请求体与规范逐字段一致。"""
    server = qc_issue_server()
    result = _client(server, sleeps).submit(request_obj)

    assert result.ok is True
    assert len(server.requests) == 1
    record = server.requests[0]
    assert record["path"] == ISSUE_PATH
    assert record["authorization"] == "Bearer test-token"
    assert record["content_type"] == "application/json"

    payload = record["payload"]
    assert set(payload) == set(request_field_names())
    for spec in REQUEST_FIELDS:
        value = payload[spec.name]
        if spec.type == "string":
            assert isinstance(value, str), spec.name
        else:
            assert isinstance(value, list), spec.name
    for item in payload["evidence"]:
        assert set(item) == set(evidence_field_names())


def test_request_payload_values_match_the_documented_example(request_obj):
    """请求体的值与规范文档的样例一致。"""
    payload = request_obj.as_payload()
    assert payload["visit_no"] == "123456"
    assert payload["rule_code"] == "R1"
    assert payload["rule_clause"] == "八、术前讨论制度 · 第 3 条"
    assert payload["suggest_owner_dept"] == "GK"
    assert payload["idempotency_key"].startswith("123456|R1|")
    assert payload["evidence"][0] == {
        "doc_id": "DOC-0001",
        "doc_time": "2026-11-28 09:30:00",
        "doc_type": "术前讨论记录",
    }


def test_request_body_carries_no_patient_identifiers(qc_issue_server, request_obj, sleeps):
    """请求体不带患者姓名、身份证一类身份信息。"""
    server = qc_issue_server()
    _client(server, sleeps).submit(request_obj)

    raw = server.requests[0]["raw"]
    for token in ("id_card", "patient_name", "姓名", "身份证"):
        assert token not in raw


# —— 字段缺失 / 类型不符即失败 ——


@pytest.mark.parametrize(
    "field",
    ["visit_no", "rule_code", "rule_clause", "evidence", "idempotency_key"],
)
def test_missing_required_field_is_rejected(field, request_obj):
    """必填字段缺失即失败，并点名是哪个字段。"""
    payload = request_obj.as_payload()
    payload.pop(field)

    with pytest.raises(ContractViolation) as excinfo:
        validate_request_payload(payload)
    assert excinfo.value.field == field


@pytest.mark.parametrize(
    "field,value",
    [
        ("visit_no", 123456),
        ("rule_code", None),
        ("rule_clause", ["八、术前讨论制度 · 第 3 条"]),
        ("evidence", {"doc_id": "DOC-0001"}),
        ("suggest_owner_dept", 7),
    ],
)
def test_wrong_field_type_is_rejected(field, value, request_obj):
    """字段类型不符即失败，并点名是哪个字段。"""
    payload = request_obj.as_payload()
    payload[field] = value

    with pytest.raises(ContractViolation) as excinfo:
        validate_request_payload(payload)
    assert excinfo.value.field == field


def test_empty_evidence_is_rejected(request_obj):
    """证据列表不能为空——没有证据的整改单开出去说不清。"""
    payload = request_obj.as_payload()
    payload["evidence"] = []

    with pytest.raises(ContractViolation) as excinfo:
        validate_request_payload(payload)
    assert excinfo.value.field == "evidence"


def test_blank_required_string_is_rejected(request_obj):
    """必填字段不能是空串。"""
    payload = request_obj.as_payload()
    payload["visit_no"] = "   "

    with pytest.raises(ContractViolation) as excinfo:
        validate_request_payload(payload)
    assert excinfo.value.field == "visit_no"


def test_evidence_item_missing_field_is_rejected(request_obj):
    """证据条目少字段即失败，并给出条目下标。"""
    payload = request_obj.as_payload()
    payload["evidence"][0].pop("doc_time")

    with pytest.raises(ContractViolation) as excinfo:
        validate_request_payload(payload)
    assert excinfo.value.field == "evidence[0].doc_time"


def test_evidence_item_wrong_type_is_rejected(request_obj):
    """证据条目字段类型不对即失败。"""
    payload = request_obj.as_payload()
    payload["evidence"][0]["doc_time"] = 20261128

    with pytest.raises(ContractViolation) as excinfo:
        validate_request_payload(payload)
    assert excinfo.value.field == "evidence[0].doc_time"


def test_non_object_payload_is_rejected():
    """请求体必须是 JSON 对象。"""
    with pytest.raises(ContractViolation) as excinfo:
        validate_request_payload(["not", "an", "object"])  # type: ignore[arg-type]
    assert excinfo.value.field == "body"


def test_contract_violation_never_reaches_the_peer(qc_issue_server, request_obj, sleeps):
    """不合规的请求体一个字节都不发出去。"""
    server = qc_issue_server()
    payload = request_obj.as_payload()
    payload.pop("rule_clause")

    result = _client(server, sleeps).submit(_BrokenRequest(payload))

    assert result.ok is False
    assert result.retryable is False
    assert result.attempts == 0
    assert result.error_code == CODE_CONTRACT_VIOLATION
    assert "rule_clause" in result.error
    assert server.requests == [], "不合规的请求体不该发出去"


def test_contract_violation_keeps_state_untouched(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """不合规的请求体：不外发、不入队、状态不动。"""
    server = qc_issue_server()
    service = IssueService(connection, _client(server, sleeps))
    payload = request_obj.as_payload()
    payload["visit_no"] = 123456

    result = service.submit_confirmed(
        key,
        _BrokenRequest(payload),
        operator=_operator(),
        roles=[ROLE_QC_OFFICER],
    )

    assert result.ok is False
    assert result.error_code == CODE_CONTRACT_VIOLATION
    assert server.requests == []
    assert Outbox(connection).count_pending() == 0
    assert confirmed_breakpoint.state_of(key) == BreakpointState.CONFIRMED.value


# —— 响应回执解析 ——


def test_response_receipt_is_parsed(qc_issue_server, request_obj, sleeps):
    """成功响应里的回执号被解析出来。"""
    server = qc_issue_server()
    result = _client(server, sleeps).submit(request_obj)

    assert result.ok is True
    assert result.receipt_no.startswith("QC-TEST-")
    assert result.payload["status"] == "created"
    assert result.local_state == BreakpointState.ISSUED.value


def test_response_without_receipt_no_is_not_a_success(qc_issue_server, request_obj, sleeps):
    """返回体缺 receipt_no 不认成功，也不重试（重试会重复建单）。"""
    server = qc_issue_server(omit_receipt=True)
    result = _client(server, sleeps).submit(request_obj)

    assert result.ok is False
    assert result.retryable is False
    assert result.error_code == CODE_PROTOCOL_VIOLATION
    assert result.local_state == BreakpointState.CONFIRMED.value
    assert result.page_hint
    assert len(server.requests) == 1


def test_response_with_non_string_receipt_no_is_not_a_success(
    qc_issue_server, request_obj, sleeps
):
    """receipt_no 不是字符串也不认成功。"""
    body = json.dumps({"receipt_no": 12345, "status": "created"}).encode("utf-8")
    server = qc_issue_server(raw_body=body)
    result = _client(server, sleeps).submit(request_obj)

    assert result.ok is False
    assert result.error_code == CODE_PROTOCOL_VIOLATION
    assert "receipt_no" in result.error


def test_response_validator_rejects_blank_receipt_no():
    """回执号不能是空串。"""
    with pytest.raises(ContractViolation) as excinfo:
        validate_response_payload({"receipt_no": "   "})
    assert excinfo.value.field == "receipt_no"


# —— 错误码 → 本地状态 + 页面提示 ——


def test_doc_mapping_table_matches_code():
    """规范文档第八节的映射表与代码里的 ERROR_CODES 逐行相等。"""
    doc_rows = _doc_mapping_rows()
    assert set(doc_rows) == set(ERROR_CODES), (
        f"映射表与代码不一致：文档 {sorted(doc_rows)}，代码 {sorted(ERROR_CODES)}"
    )
    for code, row in doc_rows.items():
        handling = ERROR_CODES[code]
        assert row["semantic"] == handling.semantic, code
        assert row["local_state"] == STATE_LABELS[handling.local_state], code
        assert row["retryable"] == ("是" if handling.retryable else "否"), code
        assert row["queued"] == ("是" if handling.queued else "否"), code
        assert row["page_hint"] == handling.page_hint, code


@pytest.mark.parametrize(
    "code,local_state,retryable,queued",
    [
        (CODE_DUPLICATE, BreakpointState.ISSUED.value, False, False),
        (CODE_PARAM_INVALID, BreakpointState.CONFIRMED.value, False, False),
        (CODE_PERMISSION_DENIED, BreakpointState.CONFIRMED.value, False, False),
        (CODE_SERVICE_UNAVAILABLE, BreakpointState.CONFIRMED.value, True, True),
        (CODE_RATE_LIMITED, BreakpointState.CONFIRMED.value, True, True),
        (CODE_NETWORK_UNREACHABLE, BreakpointState.CONFIRMED.value, True, True),
    ],
)
def test_error_code_mapping(code, local_state, retryable, queued):
    """四类对端错误码（外加限流与网络不可达）各有确定的本地落点。"""
    handling = handling_for_code(code)
    assert handling.local_state == local_state
    assert handling.retryable is retryable
    assert handling.queued is queued
    assert handling.page_hint, "每个错误码都得给页面一句说人话的提示"


def test_param_invalid_maps_to_confirmed_without_queue(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """参数错：当场返回，不重试、不入队，状态停在「已确认」。"""
    server = qc_issue_server(statuses=[400])
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(
        key,
        request_obj,
        operator=_operator(),
        roles=[ROLE_QC_OFFICER],
    )

    assert result.ok is False
    assert result.retryable is False
    assert result.error_code == CODE_PARAM_INVALID
    assert result.local_state == BreakpointState.CONFIRMED.value
    assert "字段" in result.page_hint
    assert len(server.requests) == 1, "参数错不该重试"
    assert Outbox(connection).count_pending() == 0
    assert confirmed_breakpoint.state_of(key) == BreakpointState.CONFIRMED.value


@pytest.mark.parametrize("status", [401, 403])
def test_permission_denied_maps_to_confirmed_without_queue(
    status, connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """权限不足：当场返回，不重试、不入队，状态停在「已确认」。"""
    server = qc_issue_server(statuses=[status])
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(
        key,
        request_obj,
        operator=_operator(),
        roles=[ROLE_QC_OFFICER],
    )

    assert result.ok is False
    assert result.retryable is False
    assert result.error_code == CODE_PERMISSION_DENIED
    assert result.local_state == BreakpointState.CONFIRMED.value
    assert "令牌" in result.page_hint or "权限" in result.page_hint
    assert len(server.requests) == 1, "权限不足不该重试"
    assert Outbox(connection).count_pending() == 0
    assert confirmed_breakpoint.state_of(key) == BreakpointState.CONFIRMED.value


def test_service_unavailable_maps_to_pending_resend(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """服务不可用：进待重发队列，状态停在「已确认」，页面说「待重发」。"""
    server = qc_issue_server(statuses=[503, 503, 503, 503])
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(
        key,
        request_obj,
        operator=_operator(),
        roles=[ROLE_QC_OFFICER],
    )

    assert result.ok is False
    assert result.retryable is True
    assert result.error_code == CODE_SERVICE_UNAVAILABLE
    assert result.local_state == BreakpointState.CONFIRMED.value
    assert Outbox(connection).count_pending() == 1
    assert "待重发" in result.page_hint
    assert confirmed_breakpoint.state_of(key) == BreakpointState.CONFIRMED.value


def test_rate_limited_maps_to_pending_resend(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """限流：同样进待重发队列。"""
    server = qc_issue_server(statuses=[429, 429, 429, 429])
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(
        key,
        request_obj,
        operator=_operator(),
        roles=[ROLE_QC_OFFICER],
    )

    assert result.retryable is True
    assert result.error_code == CODE_RATE_LIMITED
    assert Outbox(connection).count_pending() == 1
    assert confirmed_breakpoint.state_of(key) == BreakpointState.CONFIRMED.value


def test_duplicate_with_receipt_maps_to_issued(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """对端说「重复单」并带回执号：本地推进到「已开单」，不重复建单。"""
    server = qc_issue_server(
        statuses=[409],
        bodies={
            409: {
                "receipt_no": "QC-20261128-0001",
                "status": "duplicate",
                "idempotency_key": request_obj.idempotency_key,
            }
        },
    )
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(
        key,
        request_obj,
        operator=_operator(),
        roles=[ROLE_QC_OFFICER],
    )

    assert result.ok is True
    assert result.receipt_no == "QC-20261128-0001"
    assert result.remote_duplicate is True
    assert result.error_code == CODE_DUPLICATE
    assert result.local_state == BreakpointState.ISSUED.value
    assert "未重复建单" in result.page_hint
    assert confirmed_breakpoint.state_of(key) == BreakpointState.ISSUED.value
    assert len(server.requests) == 1, "重复单不该再发一次"
    assert len(service.receipt_ledger("123456")) == 1, "回执台账只有一条"


def test_duplicate_without_receipt_keeps_confirmed(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """对端说「重复单」却没给回执号：不能当成已开单，状态停在「已确认」。"""
    server = qc_issue_server(statuses=[409])
    service = IssueService(connection, _client(server, sleeps))

    result = service.submit_confirmed(
        key,
        request_obj,
        operator=_operator(),
        roles=[ROLE_QC_OFFICER],
    )

    assert result.ok is False
    assert result.retryable is False
    assert result.error_code == CODE_DUPLICATE_NO_RECEIPT
    assert result.local_state == BreakpointState.CONFIRMED.value
    assert confirmed_breakpoint.state_of(key) == BreakpointState.CONFIRMED.value


# —— 幂等重投不产生第二张单 ——


def test_successful_push_closes_the_pending_queue_entry(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """单开出去了，之前留在队列里的同键条目就销掉——页面不能说两套话。"""
    server = qc_issue_server(statuses=[503, 503, 503, 503])
    service = IssueService(connection, _client(server, sleeps))

    failed = service.submit_confirmed(
        key, request_obj, operator=_operator(), roles=[ROLE_QC_OFFICER]
    )
    assert failed.retryable is True
    assert Outbox(connection).count_pending() == 1

    # 对端恢复后再推一次（这次成功）
    ok = service.submit_confirmed(
        key, request_obj, operator=_operator(), roles=[ROLE_QC_OFFICER]
    )

    assert ok.ok is True
    assert Outbox(connection).count_pending() == 0
    assert confirmed_breakpoint.state_of(key) == BreakpointState.ISSUED.value


def test_idempotent_repost_returns_existing_receipt_without_second_issue(
    connection, confirmed_breakpoint, key, qc_issue_server, request_obj, sleeps
):
    """同一批证据重复推：同一个回执号，对端只收到一次请求，只开一张单。"""
    server = qc_issue_server()
    service = IssueService(connection, _client(server, sleeps))

    first = service.submit_confirmed(
        key, request_obj, operator=_operator(), roles=[ROLE_QC_OFFICER]
    )
    second = service.submit_confirmed(
        key, request_obj, operator=_operator(), roles=[ROLE_QC_OFFICER]
    )

    assert first.ok is True
    assert second.ok is True
    assert first.receipt_no == second.receipt_no
    assert second.idempotent_hit is True
    assert len(server.requests) == 1, "第二次不该再发出去"
    assert len(server.receipts) == 1, "对端只该开一张单"
    assert len(service.receipt_ledger("123456")) == 1


def test_remote_duplicate_still_keeps_one_issue(qc_issue_server, request_obj, sleeps):
    """本地台账清空后重推：对端按幂等键回重复单，仍只有一张单。"""
    server = qc_issue_server()
    client = _client(server, sleeps)

    first = client.submit(request_obj)
    second = client.submit(request_obj)

    assert first.receipt_no == second.receipt_no
    assert second.remote_duplicate is True
    assert len(server.receipts) == 1
    assert len(server.requests) == 2


# —— 边界 ——


def test_credentials_are_read_from_env_only():
    """凭据只从环境变量读，代码里不写死对端地址与令牌。"""
    client = QcIssueClient.from_env(
        env={
            "QC_ISSUE_BASE_URL": "http://qc-issue.intra/",
            "QC_ISSUE_TOKEN": "token-from-env",
        }
    )
    assert client.base_url == "http://qc-issue.intra"
    assert client.endpoint == "http://qc-issue.intra/api/v1/qc-issues"


def test_product_code_has_no_stand_in_and_no_hardcoded_credential():
    """产品代码里既没有替身，也没有写死的对端地址与令牌。"""
    sources = []
    for path in sorted((SRC_DIR / "issues").rglob("*.py")):
        sources.append(path.read_text(encoding="utf-8"))
    joined = "\n".join(sources)

    assert "FakeQcIssueServer" not in joined
    assert "qc-issue.intra" not in joined
    assert "password=" not in joined
    assert "test-token" not in joined


def test_doc_states_the_integration_boundary():
    """规范文档写明替身只作测试数据层、正式对接是院内整改单系统。"""
    text = _doc_text()
    assert "测试数据层" in text
    assert "POST {QC_ISSUE_BASE_URL}/api/v1/qc-issues" in text
    assert "环境变量" in text
