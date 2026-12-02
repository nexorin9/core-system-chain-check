"""四角色权限矩阵与身份解析。

本产品的协作模型是「质控岗判定 → 医务科确认 → 科室整改 → 质控科复核关闭」
四个角色在**同一条链**上推进。每个人只推进自己那一段——越权推进直接拒绝，
既有状态一个字节都不改。

三条纪律：

1. **服务端校验，身份来自院方**：身份取自**院内 SSO 反向代理注入的身份头**
   （默认 ``X-Auth-User`` / ``X-Auth-Roles`` / ``X-Auth-Name``）。服务端
   **不建账号体系**——不存口令、不做登录、不发令牌。账号归院方 SSO 管，
   本服务只回答两个问题：**这个人是谁**、**他在哪一段有权**。
2. **越权直接拒绝**：角色对不上就是 403，状态保持不变，**不静默改数据**，
   也不把「他本来能干什么」透露给没权限的人（越权先于非法迁移判定）。
3. **拒绝也要留痕**：每一次越权推进都写一条审计事件
   （``permission_denied``），带上操作人、当前状态、目标状态与所需角色——
   「谁试图越权」本身就是要查的事。

角色矩阵（迁移 → 允许的角色）：

====================  ==================  ==============================
迁移                   段                 允许的角色
====================  ==================  ==============================
``detected`` → ``confirmed`` 确认断点   质控岗 / 医务科
``detected`` → ``rejected``  驳回断点   质控岗 / 医务科
``confirmed`` → ``issued``   开整改单   质控岗 / 医务科
``confirmed`` → ``rejected`` 驳回断点   质控岗 / 医务科
``issued`` → ``rectifying``  科室整改   科室
``issued`` → ``closed``      复核关闭   质控岗
``rectifying`` → ``closed``  复核关闭   质控岗
====================  ==================  ==============================

只读角色一个迁移都不许推进——它只能查。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

from .models import STATE_LABELS, BreakpointState

#: 质控岗：核对原文、确认断点、复核关闭。
ROLE_QC_OFFICER = "qc_officer"
#: 医务科质量岗：核对原文、确认断点、受理并开整改单。
ROLE_MEDICAL_AFFAIRS = "medical_affairs"
#: 临床科室：整改。
ROLE_DEPT = "dept"
#: 只读：只查，不推进任何状态。
ROLE_VIEWER = "viewer"

#: 全部角色。
ALL_ROLES: Tuple[str, ...] = (
    ROLE_QC_OFFICER,
    ROLE_MEDICAL_AFFAIRS,
    ROLE_DEPT,
    ROLE_VIEWER,
)

#: 角色的中文说法（页面、错误消息、审计详情用）。
ROLE_LABELS: Mapping[str, str] = {
    ROLE_QC_OFFICER: "质控岗",
    ROLE_MEDICAL_AFFAIRS: "医务科",
    ROLE_DEPT: "科室",
    ROLE_VIEWER: "只读",
}

#: 角色别名：院方 SSO 里可能给中文名、英文缩写或别的叫法，都归一到同一角色。
ROLE_ALIASES: Mapping[str, str] = {
    "qc_officer": ROLE_QC_OFFICER,
    "qc": ROLE_QC_OFFICER,
    "quality": ROLE_QC_OFFICER,
    "质控岗": ROLE_QC_OFFICER,
    "质控科": ROLE_QC_OFFICER,
    "质控员": ROLE_QC_OFFICER,
    "medical_affairs": ROLE_MEDICAL_AFFAIRS,
    "ma": ROLE_MEDICAL_AFFAIRS,
    "医务科": ROLE_MEDICAL_AFFAIRS,
    "医务科质量岗": ROLE_MEDICAL_AFFAIRS,
    "dept": ROLE_DEPT,
    "department": ROLE_DEPT,
    "科室": ROLE_DEPT,
    "临床科室": ROLE_DEPT,
    "viewer": ROLE_VIEWER,
    "readonly": ROLE_VIEWER,
    "read_only": ROLE_VIEWER,
    "只读": ROLE_VIEWER,
    "只读岗": ROLE_VIEWER,
}

#: 默认身份头：院内 SSO 反向代理注入。
DEFAULT_IDENTITY_USER_HEADER = "X-Auth-User"
DEFAULT_IDENTITY_ROLES_HEADER = "X-Auth-Roles"
DEFAULT_IDENTITY_NAME_HEADER = "X-Auth-Name"

#: 迁移 → 允许的角色集合。**这份表就是协作模型的全部权限**。
TRANSITION_ROLES: Mapping[Tuple[str, str], FrozenSet[str]] = {
    (
        BreakpointState.DETECTED.value,
        BreakpointState.CONFIRMED.value,
    ): frozenset({ROLE_QC_OFFICER, ROLE_MEDICAL_AFFAIRS}),
    (
        BreakpointState.DETECTED.value,
        BreakpointState.REJECTED.value,
    ): frozenset({ROLE_QC_OFFICER, ROLE_MEDICAL_AFFAIRS}),
    (
        BreakpointState.CONFIRMED.value,
        BreakpointState.ISSUED.value,
    ): frozenset({ROLE_QC_OFFICER, ROLE_MEDICAL_AFFAIRS}),
    (
        BreakpointState.CONFIRMED.value,
        BreakpointState.REJECTED.value,
    ): frozenset({ROLE_QC_OFFICER, ROLE_MEDICAL_AFFAIRS}),
    (
        BreakpointState.ISSUED.value,
        BreakpointState.RECTIFYING.value,
    ): frozenset({ROLE_DEPT}),
    (
        BreakpointState.ISSUED.value,
        BreakpointState.CLOSED.value,
    ): frozenset({ROLE_QC_OFFICER}),
    (
        BreakpointState.RECTIFYING.value,
        BreakpointState.CLOSED.value,
    ): frozenset({ROLE_QC_OFFICER}),
}

#: 迁移 → 这一段的中文说法。
SEGMENT_LABELS: Mapping[Tuple[str, str], str] = {
    (BreakpointState.DETECTED.value, BreakpointState.CONFIRMED.value): "确认断点",
    (BreakpointState.DETECTED.value, BreakpointState.REJECTED.value): "驳回断点",
    (BreakpointState.CONFIRMED.value, BreakpointState.ISSUED.value): "开整改单",
    (BreakpointState.CONFIRMED.value, BreakpointState.REJECTED.value): "驳回断点",
    (BreakpointState.ISSUED.value, BreakpointState.RECTIFYING.value): "科室整改",
    (BreakpointState.ISSUED.value, BreakpointState.CLOSED.value): "复核关闭",
    (BreakpointState.RECTIFYING.value, BreakpointState.CLOSED.value): "复核关闭",
}

#: 写回（开整改单）这一段允许的角色。
ISSUE_ROLES: FrozenSet[str] = TRANSITION_ROLES[
    (BreakpointState.CONFIRMED.value, BreakpointState.ISSUED.value)
]

#: 角色名的分隔符：逗号、分号、顿号、斜杠、空格都算。
_ROLE_SPLIT = re.compile(r"[,;、/\s]+")


class PermissionDenied(Exception):
    """越权写入被拒。

    状态**不改动**：拒绝发生在任何写动作之前，既有状态保持原样。

    Attributes:
        required_roles: 这一步允许的角色。
        actor: 操作人（院内工号）。
        actor_roles: 操作人实际带的角色。
        visit_no: 住院号。
        rule_code: 条款号。
        current_state: 断点当前状态。
        target_state: 想推进到的状态。
    """

    #: HTTP 状态码：403。
    http_status = 403

    def __init__(
        self,
        message: str,
        *,
        required_roles: Iterable[str] = (),
        actor: str = "",
        actor_roles: Iterable[str] = (),
        actor_label: str = "",
        visit_no: str = "",
        rule_code: str = "",
        current_state: str = "",
        target_state: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.required_roles: Tuple[str, ...] = tuple(required_roles)
        self.actor = actor
        self.actor_roles: Tuple[str, ...] = tuple(actor_roles)
        self.actor_label = actor_label or actor
        self.visit_no = visit_no
        self.rule_code = rule_code
        self.current_state = current_state
        self.target_state = target_state

    def as_detail(self) -> Dict[str, Any]:
        """给 HTTP 响应体与审计详情用的结构化内容。"""
        return {
            "error": "permission_denied",
            "message": self.message,
            "required_roles": list(self.required_roles),
            "required_role_labels": [
                ROLE_LABELS.get(role, role) for role in self.required_roles
            ],
            "actor": self.actor,
            "actor_label": self.actor_label,
            "actor_roles": list(self.actor_roles),
            "actor_role_labels": [
                ROLE_LABELS.get(role, role) for role in self.actor_roles
            ],
            "current_state": self.current_state,
            "target_state": self.target_state,
        }

    def audit_detail(self) -> str:
        """审计事件里的明细（JSON 串）。"""
        return json.dumps(self.as_detail(), ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class Identity:
    """一个操作人的身份。

    身份**只从院方 SSO 反向代理注入的身份头取**，服务端不建账号体系。

    Attributes:
        user: 院内工号。
        roles: 已归一的角色键。
        display_name: 姓名 / 显示名。
        unknown_roles: 身份头里给了、但本产品不认的角色原样留着（便于排障）。
    """

    user: str = ""
    roles: Tuple[str, ...] = ()
    display_name: str = ""
    unknown_roles: Tuple[str, ...] = ()

    @property
    def is_anonymous(self) -> bool:
        """没取到身份。"""
        return not self.user.strip()

    @property
    def name(self) -> str:
        """显示用的人名（姓名优先，其次工号）。"""
        return self.display_name.strip() or self.user.strip()

    @property
    def operator(self) -> str:
        """写进状态历史与审计的操作人（带角色，便于回看时一眼看清是谁干的）。"""
        if self.is_anonymous:
            return "（未取到身份）"
        return f"{self.name}（{self.role_labels()}）"

    def has_role(self, role: str) -> bool:
        """是否带某个角色。"""
        return role in self.roles

    def role_labels(self) -> str:
        """角色的中文说法。"""
        if not self.roles:
            return "（无角色）"
        return "、".join(ROLE_LABELS.get(role, role) for role in self.roles)

    def as_dict(self) -> Dict[str, Any]:
        """可 JSON 序列化的身份摘要。"""
        return {
            "user": self.user,
            "name": self.name,
            "roles": list(self.roles),
            "role_labels": self.role_labels(),
            "unknown_roles": list(self.unknown_roles),
            "anonymous": self.is_anonymous,
        }


def normalize_role(raw: str) -> str:
    """把一个角色名归一成角色键；不认的返回空串。

    Args:
        raw: 原始角色名（中文说法或英文缩写）。

    Returns:
        角色键；不认识则空串。
    """
    token = str(raw or "").strip()
    if not token:
        return ""
    return ROLE_ALIASES.get(token) or ROLE_ALIASES.get(token.lower(), "")


def parse_roles(raw: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """解析身份头里的角色串。

    Args:
        raw: 逗号 / 分号 / 顿号 / 空格分隔的角色串。

    Returns:
        ``(已归一的角色键, 不认识的角色原样)``；去重且保持先后。
    """
    known: List[str] = []
    unknown: List[str] = []
    for piece in _ROLE_SPLIT.split(str(raw or "")):
        token = piece.strip()
        if not token:
            continue
        canonical = normalize_role(token)
        if canonical:
            if canonical not in known:
                known.append(canonical)
        elif token not in unknown:
            unknown.append(token)
    return tuple(known), tuple(unknown)


def _header_value(headers: Any, name: str) -> str:
    """从请求头里取一个值（大小写不敏感）。"""
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if getter is not None:
        value = getter(name, "")
        if value:
            return str(value).strip()
    # 普通字典：逐个比大小写。
    try:
        items = headers.items()
    except AttributeError:
        return ""
    lowered = name.lower()
    for key, value in items:
        if str(key).lower() == lowered:
            return str(value or "").strip()
    return ""


def identity_header_names(
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[str, str, str]:
    """身份头名（不同院区的 SSO 产品注入的头名不一样，可配置）。

    Args:
        env: 环境变量映射；缺省用 :data:`os.environ`。

    Returns:
        ``(工号头, 角色头, 姓名头)``；没配就用默认的三个。
    """
    source: Mapping[str, str] = env if env is not None else os.environ
    names = []
    for variable, default in (
        ("CSQC_IDENTITY_USER_HEADER", DEFAULT_IDENTITY_USER_HEADER),
        ("CSQC_IDENTITY_ROLES_HEADER", DEFAULT_IDENTITY_ROLES_HEADER),
        ("CSQC_IDENTITY_NAME_HEADER", DEFAULT_IDENTITY_NAME_HEADER),
    ):
        value = str(source.get(variable, "") or "").strip()
        names.append(value or default)
    return names[0], names[1], names[2]


def identity_from_headers(
    headers: Any,
    *,
    user_header: str = DEFAULT_IDENTITY_USER_HEADER,
    roles_header: str = DEFAULT_IDENTITY_ROLES_HEADER,
    name_header: str = DEFAULT_IDENTITY_NAME_HEADER,
) -> Identity:
    """从请求头解析身份。

    Args:
        headers: 请求头（``starlette.datastructures.Headers`` 或普通字典）。
        user_header: 工号头名。
        roles_header: 角色头名。
        name_header: 姓名头名。

    Returns:
        :class:`Identity`；取不到身份时返回匿名身份（``is_anonymous`` 为真）。
    """
    user = _header_value(headers, user_header)
    display_name = _header_value(headers, name_header)
    roles, unknown = parse_roles(_header_value(headers, roles_header))
    return Identity(
        user=user,
        roles=roles,
        display_name=display_name,
        unknown_roles=unknown,
    )


def allowed_roles_for(current: str, target: str) -> FrozenSet[str]:
    """某个迁移允许的角色。

    Args:
        current: 当前状态。
        target: 目标状态。

    Returns:
        允许的角色集合；**空集**表示这个迁移根本不在权限矩阵里（非法迁移，
        交给状态机判，而不是当成越权）。
    """
    return TRANSITION_ROLES.get((str(current), str(target)), frozenset())


def segment_label(current: str, target: str) -> str:
    """迁移所属环节的中文说法。"""
    return SEGMENT_LABELS.get((str(current), str(target)), "")


def check_transition(
    identity: Identity,
    current: str,
    target: str,
    *,
    visit_no: str = "",
    rule_code: str = "",
) -> None:
    """校验一次状态推进是否越权。

    Args:
        identity: 操作人身份。
        current: 当前状态。
        target: 目标状态。
        visit_no: 住院号（写审计用）。
        rule_code: 条款号（写审计用）。

    Raises:
        PermissionDenied: 操作人没有这一段的角色，或压根没取到身份。
    """
    allowed = allowed_roles_for(current, target)
    if not allowed:
        # 不是越权，是这一步本身不成立——由状态机给出更准确的提示。
        return
    segment = segment_label(current, target) or "推进断点状态"
    if identity.is_anonymous:
        raise PermissionDenied(
            f"未取到院内 SSO 身份头，{segment}这一步不给写；"
            "请从院内统一门户进入（反向代理注入身份头）",
            required_roles=allowed,
            actor="",
            actor_roles=(),
            actor_label="",
            visit_no=visit_no,
            rule_code=rule_code,
            current_state=current,
            target_state=target,
        )
    if any(identity.has_role(role) for role in allowed):
        return
    labels = "、".join(ROLE_LABELS.get(role, role) for role in sorted(allowed))
    raise PermissionDenied(
        f"{identity.operator} 没有「{segment}」这一段的角色，"
        f"这一步限 {labels} 推进；状态保持不变",
        required_roles=allowed,
        actor=identity.user,
        actor_roles=identity.roles,
        actor_label=identity.operator,
        visit_no=visit_no,
        rule_code=rule_code,
        current_state=current,
        target_state=target,
    )


def check_action(
    identity: Identity,
    action: str,
    *,
    visit_no: str = "",
    rule_code: str = "",
) -> None:
    """校验一次业务动作是否越权（写回客户端用）。

    Args:
        identity: 操作人身份。
        action: 动作名，取 :data:`ISSUE_ACTIONS` 的取值。
        visit_no: 住院号（写审计用）。
        rule_code: 条款号（写审计用）。

    Raises:
        PermissionDenied: 操作人没有该动作的角色，或没取到身份。
    """
    pairs = ISSUE_ACTIONS.get(action)
    if pairs is None:
        raise ValueError(
            f"未登记的动作 {action!r}；已登记：{'、'.join(sorted(ISSUE_ACTIONS))}"
        )
    current, target = pairs
    check_transition(
        identity,
        current,
        target,
        visit_no=visit_no,
        rule_code=rule_code,
    )


#: 业务动作 → 它对应的状态迁移。
ISSUE_ACTIONS: Mapping[str, Tuple[str, str]] = {
    "issue": (BreakpointState.CONFIRMED.value, BreakpointState.ISSUED.value),
    "confirm": (BreakpointState.DETECTED.value, BreakpointState.CONFIRMED.value),
    "reject": (BreakpointState.DETECTED.value, BreakpointState.REJECTED.value),
    "rectify": (BreakpointState.ISSUED.value, BreakpointState.RECTIFYING.value),
    "close": (BreakpointState.RECTIFYING.value, BreakpointState.CLOSED.value),
}


def role_matrix_rows() -> List[Dict[str, str]]:
    """权限矩阵的可读表（写文档 / README 用）。

    Returns:
        每行给当前状态、目标状态、环节与允许的角色。
    """
    rows: List[Dict[str, str]] = []
    for (current, target), roles in TRANSITION_ROLES.items():
        rows.append(
            {
                "from_state": current,
                "from_label": STATE_LABELS.get(current, current),
                "to_state": target,
                "to_label": STATE_LABELS.get(target, target),
                "segment": segment_label(current, target),
                "roles": "、".join(
                    ROLE_LABELS.get(role, role) for role in sorted(roles)
                ),
            }
        )
    rows.sort(key=lambda item: (item["from_state"], item["to_state"]))
    return rows


def role_summary_rows() -> List[Dict[str, str]]:
    """按角色汇总的表（写文档 / README 用）。"""
    rows: List[Dict[str, str]] = []
    for role in ALL_ROLES:
        segments = [
            f"{row['segment']}（{row['from_label']} → {row['to_label']}）"
            for row in role_matrix_rows()
            if role in TRANSITION_ROLES.get((row["from_state"], row["to_state"]), frozenset())
        ]
        rows.append(
            {
                "role": role,
                "role_label": ROLE_LABELS.get(role, role),
                "segments": "；".join(segments) if segments else "（只查，不推进状态）",
            }
        )
    return rows


__all__ = [
    "ALL_ROLES",
    "DEFAULT_IDENTITY_NAME_HEADER",
    "DEFAULT_IDENTITY_ROLES_HEADER",
    "DEFAULT_IDENTITY_USER_HEADER",
    "ISSUE_ACTIONS",
    "ISSUE_ROLES",
    "ROLE_ALIASES",
    "ROLE_DEPT",
    "ROLE_LABELS",
    "ROLE_MEDICAL_AFFAIRS",
    "ROLE_QC_OFFICER",
    "ROLE_VIEWER",
    "SEGMENT_LABELS",
    "TRANSITION_ROLES",
    "Identity",
    "PermissionDenied",
    "allowed_roles_for",
    "check_action",
    "check_transition",
    "identity_from_headers",
    "identity_header_names",
    "normalize_role",
    "parse_roles",
    "role_matrix_rows",
    "role_summary_rows",
    "segment_label",
]
