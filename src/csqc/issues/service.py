"""整改单闭环：确认 → 外发 → 回执回填 → 状态推进。

这是本产品**唯一的真实业务状态变更点**：医务科的工单系统里真多了一张整改
单。本模块把三段拼起来，并守住四条纪律：

1. **未确认不外发**：断点没经质控员确认（状态不是 ``confirmed``）就调外发
   客户端，直接报错并说明当前状态——服务不替人开单。
2. **不重复建单**：幂等键 = ``visit_no + rule_code + 证据哈希``。本地回执
   台账命中即返回既有回执号，**不发起第二次外发请求**。
3. **失败不静默**：可重试错误（429 / 5xx / 超时）落 ``outbox`` 待重发，
   页面显示「待重发」；永久错误（参数错 / 权限不足）当场返回原因，
   不进队列（重试也白试）。
4. **越权不外发**：开整改单这一段限质控岗 / 医务科（见 :mod:`csqc.auth`），
   角色对不上直接拒绝——**一个外发请求都不发**，状态保持不变，并写一条
   ``permission_denied`` 审计事件。
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence

from ..audit import log_permission_denied
from ..auth import Identity, PermissionDenied, check_action
from ..models import BreakpointState
from .client import IssueReceipt, IssueResult, QcIssueClient, QcIssueRequest, ReceiptStore
from .outbox import Outbox, ReplayOutcome
from .state import BreakpointKey, IllegalTransition, StateStore, assert_confirmed


class IssueService:
    """整改单闭环的编排入口。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        client: QcIssueClient,
        *,
        states: Optional[StateStore] = None,
        receipts: Optional[ReceiptStore] = None,
        outbox: Optional[Outbox] = None,
    ) -> None:
        """Args:
        connection: 数据库连接。
        client: 出站客户端。
        states: 状态存储；缺省自建。
        receipts: 回执台账；缺省自建。
        outbox: 待重发队列；缺省自建。
        """
        self.connection = connection
        self.client = client
        self.states = states or StateStore(connection)
        self.receipts = receipts or ReceiptStore(connection)
        self.outbox = outbox or Outbox(connection)

    def submit_confirmed(
        self,
        key: BreakpointKey,
        request: QcIssueRequest,
        *,
        operator: str,
        roles: Optional[Sequence[str]] = None,
        identity: Optional[Identity] = None,
        clause_version: str = "",
    ) -> IssueResult:
        """把一条已确认的断点开成医务科整改单。

        **写回入口同样校验角色**：开整改单这一段限质控岗 / 医务科，越权
        直接拒绝——**一个外发请求都不发**，状态保持不变，并写一条
        ``permission_denied`` 审计事件。

        Args:
            key: 断点定位键。
            request: 出站请求。
            operator: 操作人（质控员工号或姓名）。
            roles: 操作人的角色键（见 :mod:`csqc.auth`）；**必填**。
            identity: 操作人身份（院方 SSO 注入的那个）；给了它就以它为准。
            clause_version: 判定时所用的条款表版本（写审计用）。

        Returns:
            :class:`~csqc.issues.client.IssueResult`。失败时看 ``retryable``
            区分「可重试、已入待重发队列」与「永久失败」。

        Raises:
            PermissionDenied: 操作人没有「开整改单」这一段的角色。
            NotConfirmedError: 断点未确认就外发。
            StateError: 操作人为空。
        """
        # 权限先于一切：越权的人连「这张单开过没有」都不该知道，
        # 更不该触发任何外发请求。
        actor = identity or Identity(
            user=str(operator).strip(),
            roles=tuple(roles or ()),
        )
        try:
            check_action(
                actor,
                "issue",
                visit_no=key.visit_no,
                rule_code=key.rule_code,
            )
        except PermissionDenied as denial:
            log_permission_denied(
                self.connection,
                key.visit_no,
                key.rule_code,
                operator=denial.actor_label or str(operator).strip(),
                detail=denial.audit_detail(),
                # 版本号取这条断点**当初判定时**用的那一版——审计事件要回答
                # 「依据哪一版条款」，断点行上登记的版本比调用方口头传的可靠。
                clause_version=(
                    str(clause_version).strip()
                    or self.states.recorded_clause_version(key)
                ),
            )
            raise

        # 再查回执台账：同一批证据已经开过单就直接回既有回执号，
        # 不再走「未确认不许外发」那道闸——闸门拦的是「新单」，不是「查旧单」。
        existing = self.receipts.find(request.idempotency_key)
        if existing is not None:
            return IssueResult(
                ok=True,
                receipt_no=existing.receipt_no,
                status_code=200,
                attempts=0,
                idempotent_hit=True,
            )

        assert_confirmed(self.states, key)

        result = self.client.submit(request)

        if result.ok:
            self.receipts.save(
                IssueReceipt(
                    idempotency_key=request.idempotency_key,
                    visit_no=request.visit_no,
                    rule_code=request.rule_code,
                    receipt_no=result.receipt_no,
                    payload=_dump(request),
                    created_at="",
                )
            )
            self.states.transition(
                key,
                BreakpointState.ISSUED.value,
                operator=operator,
                roles=tuple(roles or ()),
                identity=identity,
                reason="整改单已外发并拿到回执号",
                receipt_no=result.receipt_no,
                clause_version=clause_version,
            )
            # 单已经开出去了，之前那次失败留在队列里的同键条目就该销掉——
            # 否则页面一边说「已开单」、一边还挂着「待重发」，两处说法打架。
            if self.outbox.find(request.idempotency_key) is not None:
                self.outbox.mark_sent(request.idempotency_key, result.receipt_no)
            return result

        if result.retryable:
            self.outbox.enqueue(request, result.error, operator=operator, key=key)
            # 进了待重发队列，页面该说「待重发」，而不是「外发失败」——
            # 状态没变（仍是已确认），但去向变了。
            return replace(
                result,
                page_hint=self.outbox.page_hint(request.idempotency_key),
                local_state=self.states.state_of(key),
            )

        # 永久错误：状态保持「已确认」，不动；把本地状态与页面提示带给调用方。
        return replace(result, local_state=self.states.state_of(key))

    def replay_pending(
        self,
        *,
        limit: Optional[int] = None,
    ) -> List[ReplayOutcome]:
        """重放待重发的整改单。

        重发成功后把断点推进到「已开单」并回填回执号——状态不能停在「已确认」，
        否则页面上的单子永远开不出去。

        Args:
            limit: 最多重放几条。

        Returns:
            每条的重发结果。
        """
        return self.outbox.replay(
            self.client,
            limit=limit,
            receipts=self.receipts,
            on_sent=self._advance_state,
        )

    def _advance_state(self, entry, receipt_no: str) -> None:
        """重发成功后的状态推进（队列条目 → 断点定位键 → 「已开单」）。

        这一步是**系统重放**：那张单当初已经由有权限的人确认过，重放只是把
        同一个已授权的动作补发一次，因此走 ``system=True`` 这条窄口子
        （只允许「已确认 → 已开单」），其余迁移用系统身份一律报错。
        """
        key = entry.breakpoint_key()
        if key is None:
            return
        operator = entry.operator() or "待重发重放"
        try:
            self.states.transition(
                key,
                BreakpointState.ISSUED.value,
                operator=operator,
                system=True,
                reason="待重发队列重放成功，拿到回执号",
                receipt_no=receipt_no,
            )
        except IllegalTransition:
            # 状态已被别的路径推进过（例如人工先开过单）：回执照样落库，
            # 不去回退既有状态。
            return

    def pending_count(self) -> int:
        """待重发条数（页面运行摘要条用）。"""
        return self.outbox.count_pending()

    def receipt_ledger(self, visit_no: Optional[str] = None) -> List[Dict[str, Any]]:
        """回执台账（按住院号过滤）。"""
        return self.receipts.list_receipts(visit_no)


def _dump(request: QcIssueRequest) -> str:
    """请求体 → JSON 串（留档，便于回看发了什么）。"""
    import json

    return json.dumps(request.as_payload(), ensure_ascii=False, sort_keys=True)


__all__ = ["IssueService"]
