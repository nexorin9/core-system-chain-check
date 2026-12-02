"""出站整改单客户端的验收。

这组测试守四件事：

1. **请求体逐字段符合规范** —— 对端收到的 JSON 与 ``docs/qc-issue-api.md``
   一字不差，认证头带 Bearer；
2. **幂等键稳定** —— 同一批证据键相同，证据变了键必变；重复推送拿到同一个
   回执号，不产生第二张单；
3. **退避只对可重试错误** —— ``429`` / ``5xx`` / 超时按 ``1s / 2s / 4s`` 退避
   重试 3 次；参数错、权限不足当场返回，不浪费重试；
4. **协议违规不当成功** —— 返回体缺 ``receipt_no`` 时不认成功（重试会重复
   建单）。

替身是真 HTTP 服务（回环地址 + 真 ``httpx`` 客户端），只作测试数据层；
正式对接是院内医务科整改单系统的 ``POST /api/v1/qc-issues``。
"""

from __future__ import annotations

import pytest

from csqc.issues.client import (
    BACKOFF_SECONDS,
    ISSUE_PATH,
    IssueConfigError,
    IssueEvidence,
    IssueReceipt,
    QcIssueClient,
    QcIssueRequest,
    ReceiptStore,
    evidence_hash,
    make_idempotency_key,
    status_semantics,
)


@pytest.fixture()
def request_obj():
    """一条整改单请求。"""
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


def _client(server, sleeps, **kwargs) -> QcIssueClient:
    """按替身装配客户端（假休眠 + 短超时）。"""
    return QcIssueClient(
        server.base_url,
        "test-token",
        sleep=lambda seconds: sleeps.append(seconds),
        **kwargs,
    )


# —— 请求体 ——


def test_request_body_matches_spec(qc_issue_server, request_obj, sleeps):
    """请求体逐字段符合接口规范。"""
    server = qc_issue_server()
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is True
    assert result.receipt_no.startswith("QC-TEST-")
    assert len(server.requests) == 1

    record = server.requests[0]
    assert record["path"] == ISSUE_PATH
    assert record["authorization"] == "Bearer test-token"
    assert record["content_type"] == "application/json"

    payload = record["payload"]
    assert payload["visit_no"] == "123456"
    assert payload["rule_code"] == "R1"
    assert payload["rule_clause"] == "八、术前讨论制度 · 第 3 条"
    assert payload["suggest_owner_dept"] == "GK"
    assert payload["idempotency_key"] == request_obj.idempotency_key
    assert payload["evidence"] == [
        {"doc_id": "DOC-0001", "doc_time": "2026-11-28 09:30:00", "doc_type": "术前讨论记录"},
        {"doc_id": "ORD-0007", "doc_time": "2026-11-28 08:00:00", "doc_type": "手术医嘱"},
    ]


def test_request_body_has_no_patient_identifiers(qc_issue_server, request_obj, sleeps):
    """请求体不带患者姓名、身份证一类身份信息。"""
    server = qc_issue_server()
    _client(server, sleeps).submit(request_obj)

    raw = server.requests[0]["raw"]
    assert "id_card" not in raw
    assert "patient_name" not in raw
    assert "姓名" not in raw


# —— 幂等 ——


def test_idempotency_key_is_stable_across_order(request_obj):
    """同一批证据，顺序不同也得到同一把键。"""
    shuffled = QcIssueRequest(
        visit_no=request_obj.visit_no,
        rule_code=request_obj.rule_code,
        rule_clause=request_obj.rule_clause,
        evidence=tuple(reversed(request_obj.evidence)),
        suggest_owner_dept=request_obj.suggest_owner_dept,
    )
    assert shuffled.idempotency_key == request_obj.idempotency_key


def test_idempotency_key_changes_with_evidence(request_obj):
    """证据变了键必变。"""
    other = QcIssueRequest(
        visit_no=request_obj.visit_no,
        rule_code=request_obj.rule_code,
        rule_clause=request_obj.rule_clause,
        evidence=request_obj.evidence[:1],
    )
    assert other.idempotency_key != request_obj.idempotency_key
    assert make_idempotency_key(
        request_obj.visit_no, request_obj.rule_code, request_obj.evidence
    ).startswith("123456|R1|")


def test_evidence_hash_is_16_hex(request_obj):
    """证据哈希是定长的十六进制串。"""
    digest = evidence_hash(request_obj.evidence)
    assert len(digest) == 16
    assert all(char in "0123456789abcdef" for char in digest)


def test_duplicate_push_returns_same_receipt(qc_issue_server, request_obj, sleeps):
    """重复推送拿到同一个回执号，不产生第二张单。"""
    server = qc_issue_server()
    client = _client(server, sleeps)

    first = client.submit(request_obj)
    second = client.submit(request_obj)

    assert first.ok and second.ok
    assert first.receipt_no == second.receipt_no
    assert second.remote_duplicate is True
    assert len(server.receipts) == 1


def test_receipt_store_keeps_one_row_per_key(tmp_path, request_obj):
    """回执台账按幂等键唯一。"""
    from csqc import db

    connection = db.init_db(tmp_path / "csqc.db")
    store = ReceiptStore(connection)

    assert store.find(request_obj.idempotency_key) is None
    store.save(
        IssueReceipt(
            idempotency_key=request_obj.idempotency_key,
            visit_no="123456",
            rule_code="R1",
            receipt_no="QC-20261128-0001",
        )
    )
    store.save(
        IssueReceipt(
            idempotency_key=request_obj.idempotency_key,
            visit_no="123456",
            rule_code="R1",
            receipt_no="QC-20261128-0002",
        )
    )
    rows = store.list_receipts("123456")
    assert len(rows) == 1
    assert store.find(request_obj.idempotency_key).receipt_no == "QC-20261128-0002"
    connection.close()


# —— 退避 ——


def test_429_backs_off_and_reports_retryable(qc_issue_server, request_obj, sleeps):
    """429 按 1s / 2s / 4s 退避重试 3 次后仍失败，可重试。"""
    server = qc_issue_server(statuses=[429, 429, 429, 429])
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is True
    assert result.attempts == 4
    assert sleeps == list(BACKOFF_SECONDS)
    assert len(server.requests) == 4
    assert "限流" in result.error


def test_5xx_backs_off_and_reports_retryable(qc_issue_server, request_obj, sleeps):
    """5xx 同样退避重试。"""
    server = qc_issue_server(statuses=[503, 503, 503, 503])
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is True
    assert sleeps == [1.0, 2.0, 4.0]
    assert "服务不可用" in result.error


def test_transient_failure_recovers_on_later_attempt(qc_issue_server, request_obj, sleeps):
    """前两次失败、第三次成功时，最终是成功且拿到回执号。"""
    server = qc_issue_server(statuses=[429, 503])
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is True
    assert result.attempts == 3
    assert sleeps == [1.0, 2.0]


def test_timeout_is_retryable(qc_issue_server, request_obj, sleeps):
    """超时按可重试处理。"""
    server = qc_issue_server(delay=1.0)
    client = _client(server, sleeps, timeout=0.3)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is True
    assert "超时" in result.error
    assert sleeps == [1.0, 2.0, 4.0]


# —— 永久错误不重试 ——


def test_400_is_not_retried(qc_issue_server, request_obj, sleeps):
    """参数错当场返回，不重试。"""
    server = qc_issue_server(statuses=[400])
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is False
    assert result.attempts == 1
    assert sleeps == []
    assert "参数错" in result.error


def test_401_is_not_retried(qc_issue_server, request_obj, sleeps):
    """权限不足当场返回，不重试。"""
    server = qc_issue_server(statuses=[401])
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is False
    assert "权限不足" in result.error
    assert "QC_ISSUE_TOKEN" in result.error


def test_409_without_receipt_is_permanent(qc_issue_server, request_obj, sleeps):
    """对端回 409 且没带回执号时按永久错误处理，不重试。"""
    server = qc_issue_server(statuses=[409])
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is False
    assert result.status_code == 409
    assert "重复单" in result.error
    assert sleeps == []


# —— 协议违规 ——


def test_missing_receipt_no_is_not_a_success(qc_issue_server, request_obj, sleeps):
    """返回体缺 receipt_no 不认成功，也不重试。"""
    server = qc_issue_server(omit_receipt=True)
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is False
    assert "receipt_no" in result.error
    assert len(server.requests) == 1


def test_non_json_body_is_not_a_success(qc_issue_server, request_obj, sleeps):
    """返回不是 JSON 时不认成功。"""
    server = qc_issue_server(raw_body=b"<html>502</html>")
    client = _client(server, sleeps)

    result = client.submit(request_obj)

    assert result.ok is False
    assert result.retryable is False
    assert "receipt_no" in result.error


# —— 配置与状态语义 ——


def test_missing_credentials_are_named():
    """凭据缺失时点名缺哪几项。"""
    with pytest.raises(IssueConfigError) as excinfo:
        QcIssueClient.from_env(env={})
    assert "QC_ISSUE_BASE_URL" in str(excinfo.value)
    assert "QC_ISSUE_TOKEN" in str(excinfo.value)
    assert excinfo.value.missing == ["QC_ISSUE_BASE_URL", "QC_ISSUE_TOKEN"]


def test_client_reads_credentials_from_env():
    """凭据只从环境变量读。"""
    client = QcIssueClient.from_env(
        env={
            "QC_ISSUE_BASE_URL": "http://qc-issue.intra/",
            "QC_ISSUE_TOKEN": "token-from-env",
        }
    )
    assert client.base_url == "http://qc-issue.intra"
    assert client.endpoint == "http://qc-issue.intra/api/v1/qc-issues"


def test_status_semantics_table():
    """错误码语义表覆盖可重试与不可重试两档。"""
    assert status_semantics(429)[1] is True
    assert status_semantics(503)[1] is True
    assert status_semantics(400)[0] == "参数错"
    assert status_semantics(401)[0] == "权限不足"
    assert status_semantics(403)[0] == "权限不足"
    assert status_semantics(404)[0] == "接口不存在"
    assert status_semantics(409)[0] == "重复单"
    assert status_semantics(422)[0] == "参数错"


def test_source_has_no_hardcoded_credential():
    """源码里不写死对端地址与令牌。"""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    source = (root / "src" / "csqc" / "issues" / "client.py").read_text(encoding="utf-8")
    assert "qc-issue.intra" not in source
    assert "password=" not in source
    assert "QC_ISSUE_TOKEN" in source  # 只是变量名，不是取值
