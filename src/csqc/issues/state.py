"""断点状态机：detected → confirmed → issued → rectifying → closed，另有 rejected。

状态**只由人推进**：判定内核能算出断点，轮询 worker 能把断点送到页面上，
但它们都不能替质控员确认，更不能替质控员关单。因此每次推进都必须带操作人，
缺操作人直接报错——「系统自己把单确认了」是等级评审现场最解释不清的事。

推进规则：

* 主链 ``detected → confirmed → issued → rectifying → closed`` 逐段前进；
* ``detected`` / ``confirmed`` 可被 ``rejected``（**驳回必留理由**，没有理由
  的驳回在评审现场说不清）；
* **``issued`` 之后不允许撤回**：整改单已经开到医务科，只能追加关闭
  （``issued → closed``）或继续整改（``issued → rectifying``），不能退回
  ``detected`` / ``confirmed``；
* ``closed`` 与 ``rejected`` 是终态，不再接受任何迁移。
* **回执号只增不减**：``issued`` 那一步拿到的整改单回执号一直留在状态行上，
  后面「科室整改 → 复核关闭」两步不带回执号时**不会把它抹掉**——回执号是
  已经发生的事实，后面的动作不该把它冲掉（证据抽屉与回执台账都靠它核对）。

留痕分工：状态历史由 ``breakpoint_state`` 表承载（只进不退，逐条记
``updated_by`` 与 ``updated_at``）；``audit_log`` 记六类关键业务事件
（判定 / 确认 / 驳回 / 写回 / 重试 / 越权被拒），状态推进落到其中的确认、
驳回与写回三类——``rectifying`` / ``closed`` 这类流转由状态表逐条留痕，
不占用审计事件类型。

**权限在状态机入口就校验**（见 :mod:`csqc.auth`）：四角色各推进自己那一段，
越权推进直接拒绝（403），既有状态一个字节都不改，并写一条 ``permission_denied``
审计事件——「谁试图越权」本身就是要查的事。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, Mapping, Optional, Sequence, Tuple

from ..audit import (
    log_confirmation,
    log_permission_denied,
    log_rejection,
    log_writeback,
)
from ..auth import Identity, PermissionDenied, check_transition
from ..models import STATE_LABELS, BreakpointState

#: 允许的状态迁移表：当前状态 → 允许推进到的状态集合。
ALLOWED_TRANSITIONS: Mapping[str, FrozenSet[str]] = {
    BreakpointState.DETECTED.value: frozenset(
        {BreakpointState.CONFIRMED.value, BreakpointState.REJECTED.value}
    ),
    BreakpointState.CONFIRMED.value: frozenset(
        {BreakpointState.ISSUED.value, BreakpointState.REJECTED.value}
    ),
    BreakpointState.ISSUED.value: frozenset(
        {BreakpointState.RECTIFYING.value, BreakpointState.CLOSED.value}
    ),
    BreakpointState.RECTIFYING.value: frozenset({BreakpointState.CLOSED.value}),
    BreakpointState.CLOSED.value: frozenset(),
    BreakpointState.REJECTED.value: frozenset(),
}

#: 状态中文标签定义在 :mod:`csqc.models`（此处随 import 一并导出，既有引用照旧）。

#: 终态：不再接受任何迁移。
TERMINAL_STATES: FrozenSet[str] = frozenset(
    {BreakpointState.CLOSED.value, BreakpointState.REJECTED.value}
)

#: 已开单之后不许回退到的状态（撤回）。
NO_WITHDRAW_FROM_ISSUED: FrozenSet[str] = frozenset(
    {BreakpointState.DETECTED.value, BreakpointState.CONFIRMED.value}
)


class StateError(ValueError):
    """状态推进出错。"""


class IllegalTransition(StateError):
    """非法状态迁移。

    Attributes:
        current: 当前状态。
        target: 想推进到的状态。
    """

    def __init__(self, current: str, target: str, reason: str = "") -> None:
        self.current = current
        self.target = target
        detail = reason or f"断点当前是「{STATE_LABELS.get(current, current)}」，不能推进到「{STATE_LABELS.get(target, target)}」"
        super().__init__(detail)


class ReasonRequired(StateError):
    """驳回未写理由。"""


class NotConfirmedError(StateError):
    """未确认就外发整改单。"""


@dataclass(frozen=True)
class BreakpointKey:
    """一条断点的定位键。

    与 ``breakpoints`` / ``breakpoint_state`` 两张表的主键一致：同一次住院、
    同一条款、同一个制度节点、同一个文书号。

    Attributes:
        visit_no: 住院号。
        rule_code: 条款号，如 ``R1``。
        node_kind: 制度节点类型。
        doc_id: 证据文书号。
    """

    visit_no: str
    rule_code: str
    node_kind: str = ""
    doc_id: str = ""

    def as_row(self) -> Tuple[str, str, str, str]:
        """转成 SQL 过滤用的四元组。"""
        return (self.visit_no, self.rule_code, self.node_kind, self.doc_id)

    def label(self) -> str:
        """给页面与错误消息用的一行说明。"""
        node = self.node_kind or "（未归位）"
        doc = self.doc_id or "（无文书号）"
        return f"{self.visit_no} / {self.rule_code} / {node} / {doc}"


def _now() -> str:
    """当前时间，统一 ``YYYY-MM-DD HH:MM:SS`` 形态。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class StateStore:
    """断点状态的登记、读取与推进。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Args:
        connection: 数据库连接。
        """
        self.connection = connection

    # —— 登记与读取 ——

    def register(
        self,
        key: BreakpointKey,
        *,
        rule_clause: str = "",
        verdict: str = "",
        basis_clause: str = "",
        doc_time: str = "",
        expected_time_field: str = "",
        clause_version: str = "",
    ) -> None:
        """登记一条新断点，初始状态为 ``detected``。

        幂等：同一条断点重复登记不会覆盖已推进的状态（``INSERT OR IGNORE``）。
        """
        self.connection.execute(
            """
            INSERT OR IGNORE INTO breakpoints (
                visit_no, rule_code, rule_clause, node_kind, doc_id, doc_time,
                expected_time_field, verdict, basis_clause, clause_version,
                detected_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key.visit_no,
                key.rule_code,
                rule_clause,
                key.node_kind,
                key.doc_id,
                doc_time,
                expected_time_field,
                verdict,
                basis_clause,
                clause_version,
                _now(),
            ),
        )
        self.connection.execute(
            """
            INSERT OR IGNORE INTO breakpoint_state (
                visit_no, rule_code, node_kind, doc_id, state, reason,
                receipt_no, updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, '', '', '', ?)
            """,
            (key.visit_no, key.rule_code, key.node_kind, key.doc_id,
             BreakpointState.DETECTED.value, _now()),
        )

    def state_of(self, key: BreakpointKey) -> str:
        """当前状态；从未登记过时按 ``detected`` 算。"""
        row = self.connection.execute(
            """
            SELECT state FROM breakpoint_state
            WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
            """,
            key.as_row(),
        ).fetchone()
        if row is None:
            return BreakpointState.DETECTED.value
        return str(row["state"])

    def record(self, key: BreakpointKey) -> Optional[Dict[str, Any]]:
        """取一条断点的状态记录；没有则返回 ``None``。"""
        row = self.connection.execute(
            """
            SELECT * FROM breakpoint_state
            WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
            """,
            key.as_row(),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_states(self, visit_no: Optional[str] = None) -> list:
        """列出状态记录；给住院号时只列该次住院的。"""
        if visit_no is None:
            rows = self.connection.execute(
                "SELECT * FROM breakpoint_state ORDER BY visit_no, rule_code, node_kind, doc_id"
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM breakpoint_state WHERE visit_no = ? "
                "ORDER BY rule_code, node_kind, doc_id",
                (visit_no,),
            ).fetchall()
        return [dict(row) for row in rows]

    # —— 推进 ——

    def transition(
        self,
        key: BreakpointKey,
        to_state: str,
        *,
        operator: str = "",
        roles: Optional[Sequence[str]] = None,
        identity: Optional[Identity] = None,
        reason: str = "",
        receipt_no: str = "",
        clause_version: str = "",
        system: bool = False,
    ) -> str:
        """推进一条断点的状态。

        **权限在状态机入口就校验**：角色对不上直接拒绝（``PermissionDenied``，
        对应 HTTP 403），既有状态一个字节都不改，越权先于非法迁移判定——
        没权限的人不该拿到状态机的内部规则。

        Args:
            key: 断点定位键。
            to_state: 目标状态，取 :class:`~csqc.models.BreakpointState` 的取值。
            operator: 操作人（院内工号或姓名），**必填**。
            roles: 操作人的角色键（见 :mod:`csqc.auth`）；**必填**（系统重放
                除外）。
            identity: 操作人身份（院方 SSO 注入的那个）。给了它就以它为准——
                这样「压根没取到身份」与「取到了身份但没这一段的角色」两件事
                不会混成一条错。
            reason: 理由；推进到 ``rejected`` 时必填。
            receipt_no: 回执号；推进到 ``issued`` 时带上（来自整改单系统）。
            clause_version: 判定时所用的条款表版本。
            system: 系统重放标记。只给「待重发队列重放」那一条路用
                （``confirmed → issued``），其余迁移用系统身份推进一律报错。

        Returns:
            推进后的状态。

        Raises:
            StateError: 操作人为空（状态只由人推进）、驳回未写理由，或
                系统身份推进了不允许的迁移。
            PermissionDenied: 操作人没有这一段的角色。
            IllegalTransition: 迁移不被允许。
        """
        actor = identity
        if actor is None:
            actor = Identity(
                user=str(operator).strip(),
                roles=tuple(roles or ()),
            )
        if not str(operator).strip():
            if identity is None:
                raise StateError(
                    "状态只能由人推进，必须记录操作人（院内工号或姓名）；"
                    "数据流水线不得代为推进断点状态"
                )
            operator = identity.operator

        target = str(to_state).strip()
        if target not in BreakpointState.values():
            known = "、".join(BreakpointState.values())
            raise StateError(f"断点状态必须是 {known} 之一，实际为 {target!r}")

        current = self.state_of(key)

        # —— 权限校验：越权直接拒绝，状态保持不变 ——
        if system:
            self._assert_system_transition(current, target)
        else:
            try:
                check_transition(
                    actor,
                    current,
                    target,
                    visit_no=key.visit_no,
                    rule_code=key.rule_code,
                )
            except PermissionDenied as denial:
                # 越权也要留痕：谁试图越权、想从哪一步推到哪一步，都记下来。
                log_permission_denied(
                    self.connection,
                    key.visit_no,
                    key.rule_code,
                    operator=denial.actor_label or str(operator).strip(),
                    detail=denial.audit_detail(),
                    clause_version=(
                        str(clause_version).strip() or self.recorded_clause_version(key)
                    ),
                )
                raise

        allowed = ALLOWED_TRANSITIONS.get(current, frozenset())

        if current == BreakpointState.ISSUED.value and target in NO_WITHDRAW_FROM_ISSUED:
            raise IllegalTransition(
                current,
                target,
                "整改单已开出，不允许撤回，只能追加关闭",
            )
        if target not in allowed:
            if current in TERMINAL_STATES:
                raise IllegalTransition(
                    current,
                    target,
                    f"断点已「{STATE_LABELS.get(current, current)}」，是终态，不再接受任何推进",
                )
            raise IllegalTransition(current, target)

        if target == BreakpointState.REJECTED.value and not str(reason).strip():
            raise ReasonRequired("驳回必须写理由，没有理由的驳回不给记")

        self.connection.execute(
            """
            UPDATE breakpoint_state
               SET state = ?,
                   reason = ?,
                   receipt_no = COALESCE(NULLIF(?, ''), receipt_no),
                   updated_by = ?,
                   updated_at = ?
             WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
            """,
            (
                target,
                str(reason).strip(),
                str(receipt_no).strip(),
                str(operator).strip(),
                _now(),
                *key.as_row(),
            ),
        )
        self._audit(
            key,
            target,
            operator=operator,
            reason=reason,
            receipt_no=receipt_no,
            clause_version=str(clause_version).strip() or self.recorded_clause_version(key),
        )
        return target

    def _assert_system_transition(self, current: str, target: str) -> None:
        """系统身份只允许重放「已确认 → 已开单」这一步。

        「系统代替人推进状态」不是本产品允许的事——唯一例外是**待重发队列
        重放**：那张单当初已经由有权限的人确认过，重放只是把同一个已授权的
        动作补发一次，不新开一张单、不推进别的环节。

        Args:
            current: 当前状态。
            target: 目标状态。

        Raises:
            StateError: 系统身份推进了别的迁移。
        """
        allowed_pair = (
            BreakpointState.CONFIRMED.value,
            BreakpointState.ISSUED.value,
        )
        if (current, target) == allowed_pair:
            return
        raise StateError(
            "系统身份只能重放「已确认 → 已开单」这一步（待重发队列重放），"
            f"实际是「{STATE_LABELS.get(current, current)} → "
            f"{STATE_LABELS.get(target, target)}」；"
            "其余环节必须由有权限的人推进"
        )

    def recorded_clause_version(self, key: BreakpointKey) -> str:
        """这条断点**当初判定时**所用的条款表版本。

        调用方没带版本时用它兜底：审计事件要回答「依据哪一版条款」，而
        版本号登记在断点行上，比调用方口头传更可靠。查不到就留空——不猜。
        """
        row = self.connection.execute(
            """
            SELECT clause_version FROM breakpoints
             WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
            """,
            key.as_row(),
        ).fetchone()
        if row is None:
            return ""
        return str(row["clause_version"] or "")

    def _audit(
        self,
        key: BreakpointKey,
        target: str,
        *,
        operator: str,
        reason: str,
        receipt_no: str,
        clause_version: str,
    ) -> None:
        """把状态推进落到 ``audit_log`` 的三类关键事件上。"""
        if target == BreakpointState.CONFIRMED.value:
            log_confirmation(
                self.connection,
                key.visit_no,
                key.rule_code,
                operator=operator,
                detail=reason or "质控员确认该断点",
                clause_version=clause_version,
            )
        elif target == BreakpointState.REJECTED.value:
            log_rejection(
                self.connection,
                key.visit_no,
                key.rule_code,
                reason,
                operator=operator,
                clause_version=clause_version,
            )
        elif target == BreakpointState.ISSUED.value:
            log_writeback(
                self.connection,
                key.visit_no,
                key.rule_code,
                receipt_no,
                operator=operator,
                detail=reason or "整改单已外发",
                clause_version=clause_version,
            )
        # rectifying / closed 由 breakpoint_state 逐条留痕，不占用审计事件类型。


def assert_confirmed(store: StateStore, key: BreakpointKey) -> str:
    """断言一条断点已确认，可外发整改单。

    Args:
        store: 状态存储。
        key: 断点定位键。

    Returns:
        当前状态（必为 ``confirmed``）。

    Raises:
        NotConfirmedError: 还没确认就外发——服务不自动开单。
    """
    state = store.state_of(key)
    if state != BreakpointState.CONFIRMED.value:
        raise NotConfirmedError(
            f"断点 {key.label()} 当前是「{STATE_LABELS.get(state, state)}」，"
            "未经质控员确认不得外发整改单"
        )
    return state


__all__ = [
    "ALLOWED_TRANSITIONS",
    "BreakpointKey",
    "IllegalTransition",
    "PermissionDenied",
    "NO_WITHDRAW_FROM_ISSUED",
    "NotConfirmedError",
    "ReasonRequired",
    "STATE_LABELS",
    "StateError",
    "StateStore",
    "TERMINAL_STATES",
    "assert_confirmed",
]
