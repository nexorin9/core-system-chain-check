"""出站客户端：向医务科整改单系统开单。

现场形态：质控员在页面上逐条勾选确认后，本产品向医务科整改单系统发一条
整改单。接口是 ``POST {QC_ISSUE_BASE_URL}/api/v1/qc-issues``，认证是
``Authorization: Bearer $QC_ISSUE_TOKEN``。**字段规范见
``docs/qc-issue-api.md``**（本轮即落盘的正式规范，不是「预留」）。

三件事必须守住：

1. **幂等**：幂等键 = ``visit_no + rule_code + 证据哈希``。同一批证据重复
   推送**不产生第二张单**——本地回执台账命中即直接返回既有回执号，请求体里
   同时带上幂等键，让对端也能再去一次重。两道闸门任一生效即可防重复建单。
2. **退避**：``429``（限流）与 ``5xx``（服务不可用）视为可重试，按
   ``1s / 2s / 4s`` 退避重试 3 次；参数错、权限不足这类**永久错误不重试**
   （重试也白试，只会把永久失败拖成待重发队列里的脏条目）。
3. **不静默丢单**：可重试错误耗尽重试后由调用方落 ``outbox``，页面显示
   「待重发」；永久错误当场返回原因，不进队列。

外发之前还有一道**本地契约闸**：请求体按 ``docs/qc-issue-api.md`` 逐字段
校验（见 :mod:`csqc.issues.contract`），不合规的请求体一个字节都不发出去。
对端错误码怎么映射成「本地状态 + 页面提示」，见 :mod:`csqc.issues.errors`。

凭据只从环境变量读，**代码与测试都不硬编码**。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from ..models import BreakpointState
from .contract import (
    ContractViolation,
    validate_request_payload,
    validate_response_payload,
)
from .errors import (
    CODE_CONTRACT_VIOLATION,
    CODE_DUPLICATE,
    CODE_DUPLICATE_NO_RECEIPT,
    CODE_NETWORK_UNREACHABLE,
    CODE_PROTOCOL_VIOLATION,
    ErrorHandling,
    handling_for_code,
    handling_for_status,
    status_semantics,
)

#: 整改单接口路径。
ISSUE_PATH = "/api/v1/qc-issues"

#: 出站源标识（审计与日志用）。
SOURCE = "qc_issue_api"

#: 指数退避间隔（秒）：第 1、2、3 次重试各等这么久。
BACKOFF_SECONDS: Tuple[float, ...] = (1.0, 2.0, 4.0)

#: 单次请求超时（秒）。
DEFAULT_TIMEOUT = 10.0

#: 幂等键里证据哈希的十六进制位数（够区分，且键长度可控）。
EVIDENCE_HASH_LENGTH = 16

#: 客户端工厂签名：``() -> httpx.Client``。
ClientFactory = Callable[[], httpx.Client]

#: 重试回调签名：``(attempt, error) -> None``。
RetryCallback = Callable[[int, str], None]


class IssueConfigError(ValueError):
    """出站凭据缺失。

    Attributes:
        missing: 缺失或为空的环境变量名。
    """

    def __init__(self, missing: Sequence[str]) -> None:
        self.missing: List[str] = list(missing)
        detail = "、".join(self.missing)
        super().__init__(
            f"整改单系统凭据缺失：{detail}。"
            "凭据只从环境变量读，不写进代码；请按 .env.example 填写"
        )


@dataclass(frozen=True)
class IssueEvidence:
    """一条证据文书。

    Attributes:
        doc_id: 文书号。
        doc_time: 文书时间（``YYYY-MM-DD HH:MM:SS``）。
        doc_type: 文书类型名称。
    """

    doc_id: str
    doc_time: str
    doc_type: str

    def as_dict(self) -> Dict[str, str]:
        """转成请求体里的证据条目。"""
        return {
            "doc_id": self.doc_id,
            "doc_time": self.doc_time,
            "doc_type": self.doc_type,
        }


def evidence_hash(evidence: Sequence[IssueEvidence]) -> str:
    """证据集合的哈希（幂等键的一半）。

    按 ``(doc_id, doc_time, doc_type)`` 排序后拼接再取 sha256：同一批证据
    无论传入顺序如何都得到同一个哈希，证据变了哈希必变。

    Args:
        evidence: 证据列表。

    Returns:
        十六进制哈希串（截断到 :data:`EVIDENCE_HASH_LENGTH` 位）。
    """
    canonical = sorted(
        (item.doc_id, item.doc_time, item.doc_type) for item in evidence
    )
    joined = "|".join("".join(part for part in row) for row in canonical)
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return digest[:EVIDENCE_HASH_LENGTH]


def make_idempotency_key(
    visit_no: str,
    rule_code: str,
    evidence: Sequence[IssueEvidence],
) -> str:
    """幂等键 = 住院号 + 条款号 + 证据哈希。

    Args:
        visit_no: 住院号。
        rule_code: 条款号。
        evidence: 证据列表。

    Returns:
        幂等键字符串。
    """
    return f"{visit_no}|{rule_code}|{evidence_hash(evidence)}"


@dataclass(frozen=True)
class QcIssueRequest:
    """一条整改单请求。

    Attributes:
        visit_no: 住院号。
        rule_code: 条款号。
        rule_clause: 条款号全文（如「八、术前讨论制度 · 第 3 条」）。
        evidence: 证据文书列表。
        suggest_owner_dept: 建议整改责任科室。
    """

    visit_no: str
    rule_code: str
    rule_clause: str
    evidence: Tuple[IssueEvidence, ...] = ()
    suggest_owner_dept: str = ""

    @property
    def idempotency_key(self) -> str:
        """本请求的幂等键。"""
        return make_idempotency_key(self.visit_no, self.rule_code, self.evidence)

    def as_payload(self) -> Dict[str, Any]:
        """转成出站请求体（字段名与 ``docs/qc-issue-api.md`` 一致）。"""
        return {
            "visit_no": self.visit_no,
            "rule_code": self.rule_code,
            "rule_clause": self.rule_clause,
            "evidence": [item.as_dict() for item in self.evidence],
            "suggest_owner_dept": self.suggest_owner_dept,
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "QcIssueRequest":
        """从落盘的请求体还原请求（待重发队列重放时用）。"""
        raw_evidence = payload.get("evidence") or []
        evidence = tuple(
            IssueEvidence(
                doc_id=str(item.get("doc_id", "")),
                doc_time=str(item.get("doc_time", "")),
                doc_type=str(item.get("doc_type", "")),
            )
            for item in raw_evidence
            if isinstance(item, Mapping)
        )
        return cls(
            visit_no=str(payload.get("visit_no", "")),
            rule_code=str(payload.get("rule_code", "")),
            rule_clause=str(payload.get("rule_clause", "")),
            evidence=evidence,
            suggest_owner_dept=str(payload.get("suggest_owner_dept", "")),
        )


@dataclass
class IssueResult:
    """一次出站提交的结果。

    Attributes:
        ok: 是否成功拿到回执号。
        receipt_no: 回执号。
        status_code: HTTP 状态码（没拿到响应时为 0）。
        error: 失败原因（中文，可直接显示）。
        retryable: 是否属于可重试错误（429 / 5xx / 超时 / 连不上）。
        attempts: 实际发起的请求次数。
        idempotent_hit: 是否命中本地回执台账（**没有发出第二次请求**）。
        remote_duplicate: 对端是否回的是「重复单」。
        payload: 对端返回体（解析失败时为空）。
        error_code: 机器可读的错误码（见 :mod:`csqc.issues.errors`）。
        local_state: 处理之后这条断点的本地状态（断点状态机取值）。
        page_hint: 页面提示（给质控员看的一句话）。
    """

    ok: bool = False
    receipt_no: str = ""
    status_code: int = 0
    error: str = ""
    retryable: bool = False
    attempts: int = 0
    idempotent_hit: bool = False
    remote_duplicate: bool = False
    payload: Dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    local_state: str = ""
    page_hint: str = ""

    def summary(self) -> str:
        """给页面与审计用的一行结论。"""
        if self.ok:
            if self.idempotent_hit:
                return f"该断点已开过单（回执号 {self.receipt_no}），未重复建单"
            if self.remote_duplicate:
                return f"对端回执为重复单（回执号 {self.receipt_no}），未新建单"
            return f"整改单已外发，回执号 {self.receipt_no}"
        return self.error or "整改单外发失败"


@dataclass(frozen=True)
class IssueReceipt:
    """一张已开出的整改单回执。

    Attributes:
        idempotency_key: 幂等键。
        visit_no: 住院号。
        rule_code: 条款号。
        receipt_no: 回执号。
        payload: 出站请求体（留档，便于回看发了什么）。
        created_at: 记录时间。
    """

    idempotency_key: str
    visit_no: str
    rule_code: str
    receipt_no: str
    payload: str = ""
    created_at: str = ""


class ReceiptStore:
    """整改单回执台账（幂等键 → 回执号）。

    落 ``issue_receipts`` 表。这张表是「不重复建单」的本地闸门：同一幂等键
    再来一次，直接返回既有回执号，**不发起第二次外发请求**。
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Args:
        connection: 数据库连接。
        """
        self.connection = connection

    def find(self, idempotency_key: str) -> Optional[IssueReceipt]:
        """按幂等键取回执；没有则返回 ``None``。"""
        row = self.connection.execute(
            "SELECT * FROM issue_receipts WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        return IssueReceipt(
            idempotency_key=str(row["idempotency_key"]),
            visit_no=str(row["visit_no"]),
            rule_code=str(row["rule_code"]),
            receipt_no=str(row["receipt_no"]),
            payload=str(row["payload"]),
            created_at=str(row["created_at"]),
        )

    def save(self, receipt: IssueReceipt) -> None:
        """落一张回执（同键覆盖，不产生第二条）。"""
        self.connection.execute(
            """
            INSERT INTO issue_receipts (
                idempotency_key, visit_no, rule_code, receipt_no,
                payload, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(idempotency_key) DO UPDATE SET
                receipt_no = excluded.receipt_no,
                payload    = excluded.payload
            """,
            (
                receipt.idempotency_key,
                receipt.visit_no,
                receipt.rule_code,
                receipt.receipt_no,
                receipt.payload,
                receipt.created_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )

    def list_receipts(self, visit_no: Optional[str] = None) -> List[Dict[str, Any]]:
        """列出回执；给住院号时只列该次住院的。"""
        if visit_no is None:
            rows = self.connection.execute(
                "SELECT * FROM issue_receipts ORDER BY created_at, idempotency_key"
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM issue_receipts WHERE visit_no = ? "
                "ORDER BY created_at, idempotency_key",
                (visit_no,),
            ).fetchall()
        return [dict(row) for row in rows]


#: HTTP 状态码 → 对端错误语义与是否可重试。
#:
#: 映射的真源是 :mod:`csqc.issues.errors` 的
#: :data:`~csqc.issues.errors.ERROR_CODES`（那张表同时给出「本地状态 + 页面
#: 提示」）；本模块只是把同一个函数再导出一次，免得既有调用点改 import。


class QcIssueClient:
    """医务科整改单系统的出站客户端。

    只发一条 POST；幂等键、退避重试与回执解析都在这里。
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        backoff: Sequence[float] = BACKOFF_SECONDS,
        sleep: Optional[Callable[[float], None]] = None,
        client_factory: Optional[ClientFactory] = None,
        on_retry: Optional[RetryCallback] = None,
    ) -> None:
        """Args:
        base_url: ``$QC_ISSUE_BASE_URL``。
        token: ``$QC_ISSUE_TOKEN``。
        timeout: 单次请求超时（秒）。
        backoff: 退避间隔序列（秒）。
        sleep: 休眠函数；测试注入假实现，避免真的等 1s / 2s / 4s。
        client_factory: 客户端工厂；缺省用 httpx。
        on_retry: 每次重试前的回调（用于写审计）。
        """
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.backoff: Tuple[float, ...] = tuple(backoff)
        self.sleep: Callable[[float], None] = sleep if sleep is not None else time.sleep
        self.client_factory: ClientFactory = client_factory or self._default_client
        self.on_retry = on_retry
        #: 最近一次响应处理留下的错误信息（可重试错误靠它传给退避逻辑）。
        self._last_error = ""
        #: 最近一次响应处理留下的错误码（机器可读，见 :mod:`csqc.issues.errors`）。
        self._last_code = ""
        #: 最近一次响应处理留下的处理口径（本地状态 + 页面提示）。
        self._last_handling: Optional[ErrorHandling] = None

    def _default_client(self) -> httpx.Client:
        """默认客户端：Bearer 认证 + 超时。"""
        return httpx.Client(
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=self.timeout,
        )

    @classmethod
    def from_env(
        cls,
        *,
        env: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> "QcIssueClient":
        """按环境变量装配客户端。

        Args:
            env: 环境变量映射，缺省用 :data:`os.environ`。
            **kwargs: 透传给构造函数。

        Returns:
            :class:`QcIssueClient`。

        Raises:
            IssueConfigError: 凭据缺失（列出缺哪几项）。
        """
        source: Mapping[str, str] = env if env is not None else os.environ
        values = {
            "QC_ISSUE_BASE_URL": str(source.get("QC_ISSUE_BASE_URL", "")).strip(),
            "QC_ISSUE_TOKEN": str(source.get("QC_ISSUE_TOKEN", "")).strip(),
        }
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise IssueConfigError(missing)
        return cls(values["QC_ISSUE_BASE_URL"], values["QC_ISSUE_TOKEN"], **kwargs)

    @property
    def endpoint(self) -> str:
        """完整接口地址。"""
        return f"{self.base_url}{ISSUE_PATH}"

    def submit(self, request: QcIssueRequest) -> IssueResult:
        """发一条整改单。

        可重试错误按 ``1s / 2s / 4s`` 退避重试 3 次（连同首次共 4 次尝试）；
        重试耗尽返回 ``ok=False, retryable=True``，由调用方落 outbox。
        永久错误不重试，直接返回原因。

        **出站前先过本地契约闸**：请求体按 ``docs/qc-issue-api.md`` 逐字段
        校验，不合规就**一个字节都不发**，返回 ``error_code=contract_violation``。

        Args:
            request: 整改单请求。

        Returns:
            :class:`IssueResult`。
        """
        payload = request.as_payload()
        try:
            validate_request_payload(payload)
        except ContractViolation as violation:
            handling = handling_for_code(CODE_CONTRACT_VIOLATION)
            return IssueResult(
                ok=False,
                status_code=0,
                error=str(violation),
                retryable=False,
                attempts=0,
                error_code=CODE_CONTRACT_VIOLATION,
                local_state=handling.local_state,
                page_hint=handling.page_hint,
            )

        url = self.endpoint
        max_attempts = len(self.backoff) + 1
        last_error = ""
        last_status = 0
        last_code = ""
        last_handling: Optional[ErrorHandling] = None
        attempt = 0

        for attempt in range(1, max_attempts + 1):
            self._last_error = ""
            try:
                response = self._post(url, payload)
            except httpx.TimeoutException as error:
                last_error = (
                    f"整改单系统请求超时（{self.timeout}s）："
                    f"院内网到医务科工单系统不通，请检查网络与服务状态（{error}）"
                )
                last_status = 0
                last_code = CODE_NETWORK_UNREACHABLE
                last_handling = handling_for_code(last_code)
            except httpx.HTTPError as error:
                last_error = (
                    "连不上整改单系统，请检查 QC_ISSUE_BASE_URL 与院内网连通性"
                    f"（{error}）"
                )
                last_status = 0
                last_code = CODE_NETWORK_UNREACHABLE
                last_handling = handling_for_code(last_code)
            else:
                last_status = response.status_code
                result = self._handle_response(response, attempt)
                if result is not None:
                    return result
                last_error = self._last_error or last_error
                last_code = self._last_code
                last_handling = self._last_handling
            if attempt < max_attempts:
                if self.on_retry is not None:
                    self.on_retry(attempt, last_error)
                self.sleep(self.backoff[attempt - 1])

        handling = last_handling or handling_for_code(CODE_NETWORK_UNREACHABLE)
        return IssueResult(
            ok=False,
            status_code=last_status,
            error=last_error or "整改单外发失败，已重试到底",
            retryable=True,
            attempts=attempt,
            error_code=last_code or handling.code,
            local_state=handling.local_state,
            page_hint=handling.page_hint,
        )

    # —— 内部 ——

    def _post(self, url: str, payload: Mapping[str, Any]) -> httpx.Response:
        """发一次 POST（客户端用完即关）。"""
        client = self.client_factory()
        try:
            return client.post(url, json=dict(payload), timeout=self.timeout)
        finally:
            try:
                client.close()
            except Exception:  # pragma: no cover - 清理路径
                pass

    def _handle_response(
        self,
        response: httpx.Response,
        attempt: int,
    ) -> Optional[IssueResult]:
        """处理一次响应。

        Returns:
            终局结果（成功 / 永久失败）；可重试时返回 ``None``，由调用方继续
            退避重试。
        """
        self._last_error = ""
        self._last_code = ""
        self._last_handling = None
        status = response.status_code

        if 200 <= status < 300:
            payload = self._parse(response)
            try:
                receipt_no = validate_response_payload(payload)
            except ContractViolation as violation:
                handling = handling_for_code(CODE_PROTOCOL_VIOLATION)
                self._last_error = str(violation)
                self._last_code = CODE_PROTOCOL_VIOLATION
                self._last_handling = handling
                return IssueResult(
                    ok=False,
                    status_code=status,
                    error=self._last_error,
                    retryable=False,
                    attempts=attempt,
                    payload=payload,
                    error_code=CODE_PROTOCOL_VIOLATION,
                    local_state=handling.local_state,
                    page_hint=handling.page_hint,
                )
            duplicate = str(payload.get("status", "")).strip().lower() == "duplicate"
            handling = handling_for_code(CODE_DUPLICATE)
            return IssueResult(
                ok=True,
                receipt_no=receipt_no,
                status_code=status,
                attempts=attempt,
                remote_duplicate=duplicate,
                payload=payload,
                error_code=CODE_DUPLICATE if duplicate else "",
                local_state=BreakpointState.ISSUED.value,
                page_hint=handling.page_hint if duplicate else "",
            )

        semantic, retryable, hint = status_semantics(status)
        self._last_error = f"整改单系统返回「{semantic}」（HTTP {status}）：{hint}"

        if status == 409:
            payload = self._parse(response)
            try:
                receipt_no = validate_response_payload(payload)
            except ContractViolation:
                receipt_no = ""
            if receipt_no:
                handling = handling_for_code(CODE_DUPLICATE)
                return IssueResult(
                    ok=True,
                    receipt_no=receipt_no,
                    status_code=status,
                    attempts=attempt,
                    remote_duplicate=True,
                    payload=payload,
                    error_code=CODE_DUPLICATE,
                    local_state=BreakpointState.ISSUED.value,
                    page_hint=handling.page_hint,
                )
            # 409 但没带回执号：对端说有单，却没给单号——不能当成已开单。
            handling = handling_for_code(CODE_DUPLICATE_NO_RECEIPT)
            self._last_code = CODE_DUPLICATE_NO_RECEIPT
            self._last_handling = handling
            return IssueResult(
                ok=False,
                status_code=status,
                error=self._last_error,
                retryable=False,
                attempts=attempt,
                error_code=CODE_DUPLICATE_NO_RECEIPT,
                local_state=handling.local_state,
                page_hint=handling.page_hint,
            )

        handling = handling_for_status(status)
        self._last_code = handling.code
        self._last_handling = handling

        if retryable:
            return None

        return IssueResult(
            ok=False,
            status_code=status,
            error=self._last_error,
            retryable=False,
            attempts=attempt,
            error_code=handling.code,
            local_state=handling.local_state,
            page_hint=handling.page_hint,
        )

    def _parse(self, response: httpx.Response) -> Dict[str, Any]:
        """解析返回体；不是 JSON 对象时返回空字典（错误信息另行给出）。"""
        try:
            payload = response.json()
        except ValueError:
            return {}
        return dict(payload) if isinstance(payload, dict) else {}


__all__ = [
    "BACKOFF_SECONDS",
    "ClientFactory",
    "EVIDENCE_HASH_LENGTH",
    "ISSUE_PATH",
    "IssueConfigError",
    "IssueEvidence",
    "IssueReceipt",
    "IssueResult",
    "QcIssueClient",
    "QcIssueRequest",
    "ReceiptStore",
    "SOURCE",
    "evidence_hash",
    "make_idempotency_key",
    "status_semantics",
]
