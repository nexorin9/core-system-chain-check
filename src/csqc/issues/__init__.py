"""整改单闭环（本产品唯一的真实业务状态变更点）。

断点经质控员人工确认后，向医务科整改单系统开单，带回执号回填页面；科室
整改与质控科复核关闭的状态直接回流。模块分工：

* :mod:`csqc.issues.state` —— 断点状态机（``detected → confirmed → issued →
  rectifying → closed`` + ``rejected``），状态只由人推进；
* :mod:`csqc.issues.client` —— 出站客户端（``POST /api/v1/qc-issues``）、
  幂等键与指数退避；
* :mod:`csqc.issues.outbox` —— 待重发队列（持久化 / 重放 / 页面状态映射）；
* :mod:`csqc.issues.service` —— 三段闭环的编排（确认 → 外发 → 回执回填 →
  状态推进）。

字段规范见 ``docs/qc-issue-api.md``；凭据全部来自环境变量。
"""

from .client import (
    IssueConfigError,
    IssueEvidence,
    IssueReceipt,
    IssueResult,
    QcIssueClient,
    QcIssueRequest,
    ReceiptStore,
    evidence_hash,
    make_idempotency_key,
)
from .outbox import Outbox, OutboxEntry, PAGE_STATUS, ReplayOutcome
from .service import IssueService
from .state import (
    ALLOWED_TRANSITIONS,
    BreakpointKey,
    IllegalTransition,
    NotConfirmedError,
    ReasonRequired,
    STATE_LABELS,
    StateError,
    StateStore,
    assert_confirmed,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "BreakpointKey",
    "IllegalTransition",
    "IssueConfigError",
    "IssueEvidence",
    "IssueReceipt",
    "IssueResult",
    "IssueService",
    "NotConfirmedError",
    "Outbox",
    "OutboxEntry",
    "PAGE_STATUS",
    "QcIssueClient",
    "QcIssueRequest",
    "ReasonRequired",
    "ReceiptStore",
    "ReplayOutcome",
    "STATE_LABELS",
    "StateError",
    "StateStore",
    "assert_confirmed",
    "evidence_hash",
    "make_idempotency_key",
]
