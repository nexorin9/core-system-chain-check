"""对端错误码 → 本地断点状态 + 页面提示。

出站是本产品**唯一的真实业务状态变更点**：医务科的工单系统里真多了一张
整改单。因此对端回一个错，页面上必须说清三件事：

* 这条断点**现在是什么状态**（已开单 / 仍是已确认 / 已进待重发）；
* **接下来怎么办**（等系统重发，还是找信息科改配置）；
* **要不要等人**（可重试的自动重发，不可重试的必须人去处理）。

本模块给一张映射表 :data:`ERROR_CODES`，四类对端错误码各一条：

======================  ==============  ==============  ======  ======
对端错误码              本地状态        是否重试        入队列  页面一句话
======================  ==============  ==============  ======  ======
``duplicate``           已开单          否              否      已开过单，未重复建单
``param_invalid``       已确认（未开单）否              否      请求体字段不合法
``permission_denied``  已确认（未开单）否              否      令牌无效或无开单权限
``service_unavailable`` 已确认（未开单）是              是      对端暂时不可用，自动重发
======================  ==============  ==============  ======  ======

**为什么参数错与权限不足不重试**：这两个错重试一万次也还是错，只会把永久
失败拖成待重发队列里的脏条目，还让人以为「系统正在努力」。当场把原因给
出来，由人去改配置或改请求——这才是对现场有用的做法。

映射表在 ``docs/qc-issue-api.md`` 第八节有同样的表格；
``tests/test_qc_issue_contract.py`` 会拿文档表格与本表逐行对照，文档改了
代码没改，契约测试立刻红。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Mapping, Tuple

from ..models import BreakpointState

#: 对端错误码：重复单（对端已存在同一幂等键的单据）。
CODE_DUPLICATE = "duplicate"

#: 对端错误码：参数错（请求体字段不合法）。
CODE_PARAM_INVALID = "param_invalid"

#: 对端错误码：权限不足（令牌无效或没有开单权限）。
CODE_PERMISSION_DENIED = "permission_denied"

#: 对端错误码：服务不可用（5xx）。
CODE_SERVICE_UNAVAILABLE = "service_unavailable"

#: 对端错误码：限流（429）。
CODE_RATE_LIMITED = "rate_limited"

#: 对端错误码：接口不存在（404）。
CODE_ENDPOINT_NOT_FOUND = "endpoint_not_found"

#: 对端错误码：网络不可达（超时或连不上）。
CODE_NETWORK_UNREACHABLE = "network_unreachable"

#: 对端错误码：协议违规（返回体缺回执号或类型不对）。
CODE_PROTOCOL_VIOLATION = "protocol_violation"

#: 对端错误码：重复单但没带回执号（409 且响应体缺 ``receipt_no``）。
CODE_DUPLICATE_NO_RECEIPT = "duplicate_without_receipt"

#: 本地错误码：请求体没过本地契约校验（根本没发出去）。
CODE_CONTRACT_VIOLATION = "contract_violation"

#: 本地错误码：未登记的错误。
CODE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class ErrorHandling:
    """一类对端错误的处理口径。

    Attributes:
        code: 机器可读的错误码。
        semantic: 中文语义（重复单 / 参数错 / 权限不足 / 服务不可用）。
        retryable: 是否值得重试（换个时间点可能成功）。
        queued: 是否进待重发队列。
        local_state: 处理之后这条断点的本地状态。
        page_hint: 页面提示（给质控员看的一句话）。
        operator_hint: 排查提示（给信息科看的一句话）。
    """

    code: str
    semantic: str
    retryable: bool
    queued: bool
    local_state: str
    page_hint: str
    operator_hint: str

    def as_row(self) -> Tuple[str, str, str, str, str, str]:
        """转成表格一行（错误码 / 语义 / 本地状态 / 重试 / 入队列 / 页面提示）。"""
        return (
            self.code,
            self.semantic,
            self.local_state,
            "是" if self.retryable else "否",
            "是" if self.queued else "否",
            self.page_hint,
        )


#: 错误码 → 处理口径。**这张表是页面提示与本地状态的唯一真源。**
ERROR_CODES: Mapping[str, ErrorHandling] = {
    CODE_DUPLICATE: ErrorHandling(
        code=CODE_DUPLICATE,
        semantic="重复单",
        retryable=False,
        queued=False,
        local_state=BreakpointState.ISSUED.value,
        page_hint="该断点已开过整改单，未重复建单",
        operator_hint="对端已存在同一幂等键的单据",
    ),
    CODE_DUPLICATE_NO_RECEIPT: ErrorHandling(
        code=CODE_DUPLICATE_NO_RECEIPT,
        semantic="重复单",
        retryable=False,
        queued=False,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="对端提示已存在同一张单但没给回执号，请到医务科工单系统核对后手工关单",
        operator_hint="对端已存在同一幂等键的单据，但返回体缺 receipt_no",
    ),
    CODE_PARAM_INVALID: ErrorHandling(
        code=CODE_PARAM_INVALID,
        semantic="参数错",
        retryable=False,
        queued=False,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="整改单系统认为请求体字段不合法，请核对接口字段规范",
        operator_hint=(
            "整改单系统认为请求体字段不合法，请核对 docs/qc-issue-api.md 的字段规范"
        ),
    ),
    CODE_PERMISSION_DENIED: ErrorHandling(
        code=CODE_PERMISSION_DENIED,
        semantic="权限不足",
        retryable=False,
        queued=False,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="整改单令牌无效或没有开单权限，请联系信息科处理",
        operator_hint=(
            "整改单令牌无效或已过期，请检查环境变量 QC_ISSUE_TOKEN；"
            "403 说明令牌有效但没有开单权限，请让医务科为质控侧开通写回权限"
        ),
    ),
    CODE_ENDPOINT_NOT_FOUND: ErrorHandling(
        code=CODE_ENDPOINT_NOT_FOUND,
        semantic="接口不存在",
        retryable=False,
        queued=False,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="整改单接口路径不存在，请核对接口地址与版本",
        operator_hint="整改单接口路径不存在，请核对 QC_ISSUE_BASE_URL 与接口版本",
    ),
    CODE_SERVICE_UNAVAILABLE: ErrorHandling(
        code=CODE_SERVICE_UNAVAILABLE,
        semantic="服务不可用",
        retryable=True,
        queued=True,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="整改单系统暂时不可用，这条单会进待重发队列，系统稍后自动重发",
        operator_hint="整改单系统服务端错误，请让信息科查整改单服务日志",
    ),
    CODE_RATE_LIMITED: ErrorHandling(
        code=CODE_RATE_LIMITED,
        semantic="限流",
        retryable=True,
        queued=True,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="整改单系统限流，这条单会进待重发队列，系统稍后自动重发",
        operator_hint="整改单系统限流，请稍后重试或让信息科放宽调用频率",
    ),
    CODE_NETWORK_UNREACHABLE: ErrorHandling(
        code=CODE_NETWORK_UNREACHABLE,
        semantic="网络不可达",
        retryable=True,
        queued=True,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="连不上整改单系统，这条单会进待重发队列，系统稍后自动重发",
        operator_hint="连不上整改单系统，请检查 QC_ISSUE_BASE_URL 与院内网连通性",
    ),
    CODE_PROTOCOL_VIOLATION: ErrorHandling(
        code=CODE_PROTOCOL_VIOLATION,
        semantic="协议违规",
        retryable=False,
        queued=False,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="整改单系统返回体不符合接口规范（缺回执号），未当作开单成功，请核对接口规范",
        operator_hint=(
            "整改单系统返回体缺少 receipt_no：该响应不能当作开单成功"
            "（重试会重复建单），请核对接口规范"
        ),
    ),
    CODE_CONTRACT_VIOLATION: ErrorHandling(
        code=CODE_CONTRACT_VIOLATION,
        semantic="字段不合规",
        retryable=False,
        queued=False,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="这条整改单的字段没过本地校验，没有发出去，请联系信息科核对字段规范",
        operator_hint="请求体没过本地契约校验，已在出站前拦下（一个字节都没发出去）",
    ),
    CODE_UNKNOWN: ErrorHandling(
        code=CODE_UNKNOWN,
        semantic="接口异常",
        retryable=False,
        queued=False,
        local_state=BreakpointState.CONFIRMED.value,
        page_hint="整改单系统返回了预期外的状态，请联系信息科核对接口规范",
        operator_hint="整改单系统返回异常状态，请核对接口规范",
    ),
}

#: HTTP 状态码 → 错误码。
STATUS_TO_CODE: Mapping[int, str] = {
    400: CODE_PARAM_INVALID,
    401: CODE_PERMISSION_DENIED,
    403: CODE_PERMISSION_DENIED,
    404: CODE_ENDPOINT_NOT_FOUND,
    409: CODE_DUPLICATE,
    422: CODE_PARAM_INVALID,
    429: CODE_RATE_LIMITED,
}


def handling_for_code(code: str) -> ErrorHandling:
    """按错误码取处理口径。

    Args:
        code: 错误码。

    Returns:
        :class:`ErrorHandling`；未登记的错误码按「接口异常」处理。
    """
    return ERROR_CODES.get(str(code).strip(), ERROR_CODES[CODE_UNKNOWN])


def code_for_status(status_code: int) -> str:
    """HTTP 状态码 → 错误码。

    Args:
        status_code: HTTP 状态码。

    Returns:
        错误码；5xx 归为「服务不可用」，其余未登记的归为「接口异常」。
    """
    if status_code in STATUS_TO_CODE:
        return STATUS_TO_CODE[status_code]
    if 500 <= status_code < 600:
        return CODE_SERVICE_UNAVAILABLE
    return CODE_UNKNOWN


def handling_for_status(status_code: int) -> ErrorHandling:
    """HTTP 状态码 → 处理口径。

    Args:
        status_code: HTTP 状态码。

    Returns:
        :class:`ErrorHandling`。
    """
    return handling_for_code(code_for_status(status_code))


def status_semantics(status_code: int) -> Tuple[str, bool, str]:
    """HTTP 状态码 → ``(语义, 是否可重试, 排查提示)``。

    与 :data:`ERROR_CODES` 同一张表，保留这个三件套的函数是为了让既有调用点
    （出站客户端的错误文案）不必改签名。

    Args:
        status_code: HTTP 状态码。

    Returns:
        三元组。
    """
    handling = handling_for_status(status_code)
    hint = handling.operator_hint
    if 500 <= status_code < 600:
        hint = f"整改单系统服务端错误（HTTP {status_code}）：请让信息科查整改单服务日志"
    elif status_code not in STATUS_TO_CODE:
        hint = f"整改单系统返回异常状态（HTTP {status_code}）：请核对接口规范"
    return (handling.semantic, handling.retryable, hint)


def mapping_rows() -> Dict[str, Dict[str, object]]:
    """映射表（给文档与页面用）。

    Returns:
        错误码 → 语义 / 本地状态 / 是否重试 / 是否入队 / 页面提示 / 排查提示。
    """
    rows: Dict[str, Dict[str, object]] = {}
    for code, handling in ERROR_CODES.items():
        rows[code] = {
            "semantic": handling.semantic,
            "local_state": handling.local_state,
            "retryable": handling.retryable,
            "queued": handling.queued,
            "page_hint": handling.page_hint,
            "operator_hint": handling.operator_hint,
        }
    return rows


__all__ = [
    "CODE_CONTRACT_VIOLATION",
    "CODE_DUPLICATE",
    "CODE_DUPLICATE_NO_RECEIPT",
    "CODE_ENDPOINT_NOT_FOUND",
    "CODE_NETWORK_UNREACHABLE",
    "CODE_PARAM_INVALID",
    "CODE_PERMISSION_DENIED",
    "CODE_PROTOCOL_VIOLATION",
    "CODE_RATE_LIMITED",
    "CODE_SERVICE_UNAVAILABLE",
    "CODE_UNKNOWN",
    "ERROR_CODES",
    "STATUS_TO_CODE",
    "ErrorHandling",
    "code_for_status",
    "handling_for_code",
    "handling_for_status",
    "mapping_rows",
    "status_semantics",
]
