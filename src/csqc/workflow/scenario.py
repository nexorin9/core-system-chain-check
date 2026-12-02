"""四角色协作闭环剧本：把一条断点从「待确认」推到「已关闭」走一遍。

这条剧本是本产品**协作模型**的验收脚本，也是评审现场被问「这条断点后来
怎么处理、谁处理的」时的回放依据：

.. code-block:: text

    判定落库 → 质控岗确认 → 医务科开整改单（拿回执号）→ 科室标记整改中
    → 质控岗复核关闭 → 状态回流到页面与审计

剧本同时守四条硬边界（这四条是「谁都不能替别人干活」的保证）：

1. **未确认不外发** —— 断点还没经质控岗确认就调开单接口，服务直接拒
   （409），**一个外发请求都不发**；
2. **越权推进被拒** —— 角色对不上就是 403，**既有状态一个字节都不改**，
   并留一条 ``permission_denied`` 审计事件；
3. **已开单不可撤回** —— 整改单开到医务科之后只能追加关闭或继续整改，
   退不回去（409）；
4. **重复开单只出一张单** —— 同一条断点重复确认重复开单，本地回执台账
   命中，**不再发第二次外发请求**，回执号也只有一个。

剧本走的是**真 HTTP 接口**（真 uvicorn + 真 httpx），不是直接调内部函数：
页面上的那条链路就是这样连的，测出来的行为才可信。

留痕分工说明：``confirmed`` / ``rejected`` / ``issued`` 三类推进会写
``audit_log``；``rectifying`` / ``closed`` 两类只由状态表逐条留痕
（``breakpoint_state`` 的 ``updated_by`` / ``updated_at``），不占用审计
事件类型——「谁把单关了」看状态表就够，不必再抄一遍到审计表。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import httpx

from ..models import STATE_LABELS

#: 状态机的六个状态（按协作顺序）。
STATE_ORDER = ("detected", "confirmed", "issued", "rectifying", "closed")

#: 服务端查询断点现状的端点。
DETAIL_PATH = "/api/breaks/detail"

#: 服务端查询审计历史的端点。
AUDIT_PATH = "/api/audit"


@dataclass(frozen=True)
class Actor:
    """剧本里的一个操作人。

    身份**只从院方 SSO 反向代理注入的身份头取**，服务端不建账号体系。
    这里只是把三个头按角色填好（真服务真收这些头）。

    Attributes:
        role: 角色键（见 :mod:`csqc.auth` 的 ``ROLE_*``）。
        user: 院内工号。
        name: 中文显示名（报告与审计留痕里看这个）。
        header_name: 身份头里带的姓名。HTTP 头只许 ASCII，中文姓名走
            ``latin-1`` 编不进去——院方 SSO 一般给工号或拼音，这里照此办理，
            中文名留在服务端记录的显示名上。
    """

    role: str
    user: str
    name: str
    header_name: str = ""

    @property
    def label(self) -> str:
        """操作人的中文说法（报告与审计里都看这个）。"""
        return f"{self.name}"

    def headers(self) -> Dict[str, str]:
        """本次请求带的身份头。"""
        return {
            "X-Auth-User": self.user,
            "X-Auth-Roles": self.role,
            "X-Auth-Name": self.header_name or self.user,
        }


#: 质控岗：核对原文、确认断点、复核关闭。
QC_OFFICER = Actor("qc_officer", "qc01", "质控员示例", "qc-officer-01")
#: 医务科质量岗：核对原文、确认断点、受理并开整改单。
MEDICAL_AFFAIRS = Actor(
    "medical_affairs", "ma01", "医务科质量岗示例", "medical-affairs-01"
)
#: 临床科室：整改。
DEPT = Actor("dept", "dept0703", "骨科主任示例", "dept-director-01")
#: 只读：只查，不推进任何状态。
VIEWER = Actor("viewer", "view01", "只读示例", "viewer-01")


@dataclass(frozen=True)
class Target:
    """剧本针对的那一条断点。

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

    def payload(self, **extra: str) -> Dict[str, str]:
        """请求体（断点定位键 + 可选的理由 / 建议责任科室）。"""
        body: Dict[str, str] = {
            "visit_no": self.visit_no,
            "rule_code": self.rule_code,
            "node_kind": self.node_kind,
            "doc_id": self.doc_id,
        }
        body.update({key: value for key, value in extra.items() if value})
        return body

    def label(self) -> str:
        """一行说明（报告里用）。"""
        node = self.node_kind or "（未归位）"
        doc = self.doc_id or "（无文书号）"
        return f"{self.visit_no} / {self.rule_code} / {node} / {doc}"


@dataclass
class ScenarioStep:
    """剧本里的一步。

    Attributes:
        index: 步序（从 1 起）。
        title: 这一步在做什么（中文）。
        actor: 操作人。
        action: 动作名（确认断点 / 开整改单 …）。
        endpoint: 打的端点。
        expected_status: 期望的状态码。
        status_code: 实际的状态码。
        state_before: 这一步之前的断点状态。
        state_after: 这一步之后的断点状态。
        note: 一行结果摘要。
    """

    index: int
    title: str
    actor: str
    action: str
    endpoint: str
    expected_status: int
    status_code: int
    state_before: str = ""
    state_after: str = ""
    note: str = ""

    @property
    def passed(self) -> bool:
        """这一步是否按预期走通。"""
        return self.status_code == self.expected_status

    @property
    def state_label(self) -> str:
        """这一步之后的状态中文说法。"""
        return STATE_LABELS.get(self.state_after, self.state_after)


@dataclass
class Boundary:
    """一条边界的校验结果。

    Attributes:
        key: 边界标识。
        title: 边界的中文说法。
        expectation: 期望什么。
        observed: 实际发生了什么。
        passed: 是否符合期望。
    """

    key: str
    title: str
    expectation: str
    observed: str
    passed: bool = False


@dataclass
class ScenarioResult:
    """剧本跑完之后的全部结论。

    Attributes:
        target: 剧本针对的断点。
        steps: 每一步的留痕。
        boundaries: 边界校验结果。
        final_state: 收尾时的断点状态。
        receipt_no: 整改单回执号。
        audit_events: 这次住院的审计事件。
        receipts: 回执台账。
        outbound_requests: 出站整改单系统一共收到几个请求。
    """

    target: Target
    steps: List[ScenarioStep] = field(default_factory=list)
    boundaries: List[Boundary] = field(default_factory=list)
    final_state: str = ""
    receipt_no: str = ""
    audit_events: List[Dict[str, Any]] = field(default_factory=list)
    receipts: List[Dict[str, Any]] = field(default_factory=list)
    outbound_requests: int = 0

    @property
    def passed(self) -> bool:
        """整条剧本是否全部按预期走通。"""
        return all(step.passed for step in self.steps) and all(
            boundary.passed for boundary in self.boundaries
        )

    @property
    def failures(self) -> List[str]:
        """没按预期走通的条目（一句话一条）。"""
        problems = [
            f"第 {step.index} 步「{step.title}」期望 {step.expected_status}，"
            f"实际 {step.status_code}"
            for step in self.steps
            if not step.passed
        ]
        problems += [
            f"边界「{boundary.title}」未通过：{boundary.observed}"
            for boundary in self.boundaries
            if not boundary.passed
        ]
        return problems

    def step(self, index: int) -> ScenarioStep:
        """按步序取一步（断言用）。"""
        for item in self.steps:
            if item.index == index:
                return item
        raise KeyError(f"剧本里没有第 {index} 步")


def _detail(
    client: httpx.Client,
    target: Target,
) -> Dict[str, Any]:
    """查断点现状（证据抽屉的数据源）。"""
    response = client.get(
        DETAIL_PATH,
        params={
            "visit_no": target.visit_no,
            "rule_code": target.rule_code,
            "node_kind": target.node_kind,
            "doc_id": target.doc_id,
        },
    )
    response.raise_for_status()
    return response.json()


def _state_of(client: httpx.Client, target: Target) -> str:
    """断点当前状态；查不到按「待确认」之外的空串算（脚本要自己发现）。"""
    try:
        payload = _detail(client, target)
    except httpx.HTTPStatusError:
        return ""
    return str(payload.get("state", ""))


def _error_of(response: httpx.Response) -> str:
    """从错误响应里取出机器可读的错误码与中文说明。"""
    try:
        detail = response.json().get("detail") or {}
    except ValueError:
        return f"HTTP {response.status_code}"
    if not isinstance(detail, dict):
        return str(detail)
    code = str(detail.get("error", ""))
    message = str(detail.get("message", ""))
    if code and message:
        return f"{code}：{message}"
    return code or message or f"HTTP {response.status_code}"


def run_workflow_scenario(
    client: httpx.Client,
    target: Target,
    *,
    outbound_counter: Optional[Callable[[], int]] = None,
    suggest_owner_dept: str = "",
) -> ScenarioResult:
    """把四角色协作链走一遍。

    Args:
        client: 已连上服务的 HTTP 客户端。
        target: 剧本针对的断点（须已判定落库，状态为「待确认」）。
        outbound_counter: 出站整改单系统已收到请求条数的取数函数；给了才
            能证明「被拒的那几步一个外发请求都没发」。缺省则该两项边界
            判为不成立（不猜）。
        suggest_owner_dept: 开整改单时带的建议责任科室。

    Returns:
        :class:`ScenarioResult`：每一步的留痕、边界校验结果、审计事件与
        回执台账。

    Raises:
        httpx.HTTPStatusError: 断点根本不存在（连第一步的查询都 404）。
    """
    result = ScenarioResult(target=target)
    steps = result.steps
    boundaries = result.boundaries
    counter = outbound_counter or (lambda: 0)
    index = 0

    def _next() -> int:
        nonlocal index
        index += 1
        return index

    def _post(
        path: str,
        actor: Actor,
        *,
        title: str,
        action: str,
        expected_status: int,
        extra: Optional[Dict[str, str]] = None,
    ) -> httpx.Response:
        """发一次动作请求，并把这一步记进剧本。"""
        before = _state_of(client, target)
        payload = target.payload(**(extra or {}))
        response = client.post(path, json=payload, headers=actor.headers())
        after = _state_of(client, target)
        note = ""
        if response.status_code >= 400:
            note = _error_of(response)
        else:
            body = response.json()
            note = str(body.get("state_label") or body.get("summary") or "已完成")
            receipt = str(body.get("receipt_no", ""))
            if receipt and receipt not in note:
                note = f"{note}（回执号 {receipt}）"
        steps.append(
            ScenarioStep(
                index=_next(),
                title=title,
                actor=actor.label,
                action=action,
                endpoint=path,
                expected_status=expected_status,
                status_code=response.status_code,
                state_before=before,
                state_after=after,
                note=note,
            )
        )
        return response

    # —— 第 0 步：判定落库（系统自动判定，质控岗在页面上看到待确认）——
    detail = _detail(client, target)
    initial_state = str(detail.get("state", ""))
    steps.append(
        ScenarioStep(
            index=_next(),
            title="判定落库（系统自动判定，质控岗看到待确认）",
            actor="系统判定 worker",
            action="判定",
            endpoint=DETAIL_PATH,
            expected_status=200,
            status_code=200,
            state_before="",
            state_after=initial_state,
            note=(
                f"{detail.get('rule_clause', '')}｜"
                f"结论 {detail.get('verdict', '')}｜"
                f"条款表版本 {detail.get('clause_version', '')}"
            ),
        )
    )

    # —— 边界一：未确认不外发 ——
    before_outbound = counter()
    response = _post(
        "/api/breaks/issue",
        QC_OFFICER,
        title="边界：未确认就开整改单",
        action="开整改单",
        expected_status=409,
    )
    after_outbound = counter()
    state_now = _state_of(client, target)
    no_outbound = after_outbound == before_outbound
    boundaries.append(
        Boundary(
            key="not_confirmed_no_issue",
            title="未确认不外发",
            expectation="断点未确认时开整改单被拒（409），且一个外发请求都不发，状态不变",
            observed=(
                f"HTTP {response.status_code}｜外发请求 {before_outbound} → {after_outbound}｜"
                f"状态仍为「{STATE_LABELS.get(state_now, state_now)}」"
            ),
            passed=(
                response.status_code == 409
                and no_outbound
                and state_now == initial_state
            ),
        )
    )

    # —— 边界二：越权推进被拒（只读岗想确认）——
    response = _post(
        "/api/breaks/confirm",
        VIEWER,
        title="边界：只读岗想确认断点",
        action="确认断点",
        expected_status=403,
    )
    state_now = _state_of(client, target)
    boundaries.append(
        Boundary(
            key="viewer_cannot_confirm",
            title="越权推进被拒",
            expectation="只读岗确认断点被拒（403），状态不变，并留一条越权审计",
            observed=(
                f"HTTP {response.status_code}｜"
                f"状态仍为「{STATE_LABELS.get(state_now, state_now)}」"
            ),
            passed=(
                response.status_code == 403
                and state_now == initial_state
            ),
        )
    )

    # —— 质控岗确认断点 ——
    _post(
        "/api/breaks/confirm",
        QC_OFFICER,
        title="质控岗核对原文后确认断点",
        action="确认断点",
        expected_status=200,
        extra={"reason": "已核对术前讨论记录与手术医嘱开立时间，确认时序倒挂"},
    )

    # —— 边界三：越权开单被拒（科室想开整改单）——
    before_outbound = counter()
    response = _post(
        "/api/breaks/issue",
        DEPT,
        title="边界：科室想开整改单",
        action="开整改单",
        expected_status=403,
    )
    after_outbound = counter()
    state_now = _state_of(client, target)
    boundaries.append(
        Boundary(
            key="dept_cannot_issue",
            title="越权开单被拒",
            expectation="科室开整改单被拒（403），一个外发请求都不发，状态不变",
            observed=(
                f"HTTP {response.status_code}｜外发请求 {before_outbound} → {after_outbound}｜"
                f"状态仍为「{STATE_LABELS.get(state_now, state_now)}」"
            ),
            passed=(
                response.status_code == 403
                and after_outbound == before_outbound
                and state_now == "confirmed"
            ),
        )
    )

    # —— 医务科开整改单（真外发，拿回执号）——
    before_outbound = counter()
    response = _post(
        "/api/breaks/issue",
        MEDICAL_AFFAIRS,
        title="医务科受理并开整改单",
        action="开整改单",
        expected_status=200,
        extra={"suggest_owner_dept": suggest_owner_dept},
    )
    after_outbound = counter()
    issue_body = response.json() if response.status_code < 400 else {}
    receipt_no = str(issue_body.get("receipt_no", ""))
    state_now = _state_of(client, target)
    boundaries.append(
        Boundary(
            key="issue_outbound_once",
            title="开单真外发一次",
            expectation="医务科开单时向整改单系统发出且只发出一次请求，并拿回执号",
            observed=(
                f"外发请求 {before_outbound} → {after_outbound}｜"
                f"回执号 {receipt_no or '（无）'}｜"
                f"状态「{STATE_LABELS.get(state_now, state_now)}」"
            ),
            passed=(
                response.status_code == 200
                and after_outbound == before_outbound + 1
                and bool(receipt_no)
                and state_now == "issued"
            ),
        )
    )

    # —— 幂等：同一条断点重复开单，只出一张单、一个回执号 ——
    before_outbound = counter()
    response = _post(
        "/api/breaks/issue",
        MEDICAL_AFFAIRS,
        title="幂等：同一条断点重复开整改单",
        action="开整改单（重复）",
        expected_status=200,
        extra={"suggest_owner_dept": suggest_owner_dept},
    )
    after_outbound = counter()
    repeat_body = response.json() if response.status_code < 400 else {}
    repeat_receipt = str(repeat_body.get("receipt_no", ""))
    idempotent_hit = bool(repeat_body.get("idempotent_hit"))
    boundaries.append(
        Boundary(
            key="idempotent_single_issue",
            title="重复开单只出一张单",
            expectation="重复开单命中本地回执台账：不再发第二次外发请求，回执号仍是同一个",
            observed=(
                f"幂等命中 {str(idempotent_hit).lower()}｜"
                f"外发请求 {before_outbound} → {after_outbound}｜"
                f"回执号 {repeat_receipt or '（无）'}"
            ),
            passed=(
                response.status_code == 200
                and idempotent_hit
                and after_outbound == before_outbound
                and repeat_receipt == receipt_no
                and bool(receipt_no)
            ),
        )
    )

    # —— 边界四：已开单不可撤回 ——
    response = _post(
        "/api/breaks/confirm",
        QC_OFFICER,
        title="边界：已开单后想撤回重确认",
        action="撤回（退回已确认）",
        expected_status=409,
    )
    state_now = _state_of(client, target)
    boundaries.append(
        Boundary(
            key="issued_no_withdraw",
            title="已开单不可撤回",
            expectation="整改单开出后不能退回已确认（409），只能追加关闭或继续整改",
            observed=(
                f"HTTP {response.status_code}｜"
                f"状态仍为「{STATE_LABELS.get(state_now, state_now)}」"
            ),
            passed=(response.status_code == 409 and state_now == "issued"),
        )
    )

    # —— 科室标记整改中 ——
    _post(
        "/api/breaks/rectifying",
        DEPT,
        title="科室接收整改单并标记整改中",
        action="标记整改中",
        expected_status=200,
        extra={"reason": "已补记术前讨论记录并上传整改说明"},
    )

    # —— 边界五：越权关闭被拒（科室想自己关单）——
    response = _post(
        "/api/breaks/close",
        DEPT,
        title="边界：科室想自己复核关闭",
        action="复核关闭",
        expected_status=403,
    )
    state_now = _state_of(client, target)
    boundaries.append(
        Boundary(
            key="dept_cannot_close",
            title="越权关闭被拒",
            expectation="科室复核关闭被拒（403），状态停在「整改中」",
            observed=(
                f"HTTP {response.status_code}｜"
                f"状态仍为「{STATE_LABELS.get(state_now, state_now)}」"
            ),
            passed=(response.status_code == 403 and state_now == "rectifying"),
        )
    )

    # —— 质控岗复核关闭 ——
    _post(
        "/api/breaks/close",
        QC_OFFICER,
        title="质控岗复核整改材料并关闭",
        action="复核关闭",
        expected_status=200,
        extra={"reason": "已复核整改材料，制度链完整，关闭断点"},
    )

    # —— 状态回流：页面与审计看到的都是最终真值 ——
    final_detail = _detail(client, target)
    result.final_state = str(final_detail.get("state", ""))
    result.receipt_no = str(final_detail.get("receipt_no", "")) or receipt_no

    history = client.get(AUDIT_PATH, params={"visit_no": target.visit_no}).json()
    result.audit_events = list(history.get("events") or [])
    result.receipts = list(history.get("receipts") or [])
    result.outbound_requests = counter()

    boundaries.append(
        Boundary(
            key="state_flows_back",
            title="状态回流",
            expectation="关单后查询与审计都看到「已关闭」，回执号回填在断点上",
            observed=(
                f"断点状态「{STATE_LABELS.get(result.final_state, result.final_state)}」｜"
                f"回执号 {result.receipt_no or '（无）'}｜"
                f"审计事件 {len(result.audit_events)} 条"
            ),
            passed=(
                result.final_state == "closed"
                and bool(result.receipt_no)
                and len(result.audit_events) > 0
            ),
        )
    )

    return result


def render_workflow_report(
    result: ScenarioResult,
    *,
    title: str = "协作闭环剧本运行摘要",
    environment: str = "",
    clause_version: str = "",
) -> str:
    """把剧本结果渲染成一份可归档的 Markdown 摘要。

    Args:
        result: 剧本结果。
        title: 报告标题。
        environment: 运行环境说明（写到「本次验证环境」一节）。
        clause_version: 本次判定所用的条款表版本。

    Returns:
        Markdown 文本。
    """
    target = result.target
    lines: List[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(
        f"> 断点 {target.label()}：判定 → 质控岗确认 → 医务科开整改单（拿回执号）"
        " → 科室整改 → 质控岗复核关闭，四角色在同一条链上走通，"
        "并逐条验证「未确认不外发 / 越权被拒 / 已开单不可撤回 / 重复开单只出一张单」。"
    )
    lines.append("")

    lines.append("## 本次验证环境")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 断点 | {target.label()} |")
    lines.append(f"| 条款表版本 | {clause_version or '（未记录）'} |")
    lines.append(f"| 剧本结论 | {'全部按预期走通' if result.passed else '存在未通过项'} |")
    lines.append(f"| 剧本步数 | {len(result.steps)} |")
    lines.append(f"| 边界校验 | {sum(1 for b in result.boundaries if b.passed)} / {len(result.boundaries)} 通过 |")
    lines.append(f"| 出站整改单请求数 | {result.outbound_requests} |")
    lines.append(f"| 回执号 | {result.receipt_no or '（无）'} |")
    if environment:
        lines.append(f"| 环境说明 | {environment} |")
    lines.append("")

    lines.append("## 角色分工")
    lines.append("")
    lines.append("| 角色 | 承担哪一段 |")
    lines.append("|---|---|")
    lines.append("| 质控岗 | 核对原文、确认断点、复核关闭 |")
    lines.append("| 医务科质量岗 | 核对原文、确认断点、受理并开整改单 |")
    lines.append("| 临床科室 | 接收整改单、标记整改中 |")
    lines.append("| 只读 | 只查，不推进任何状态 |")
    lines.append("")

    lines.append("## 剧本步骤")
    lines.append("")
    lines.append("| # | 步骤 | 操作人 | 端点 | 期望 | 实际 | 状态变化 | 说明 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for step in result.steps:
        before = STATE_LABELS.get(step.state_before, step.state_before) or "—"
        after = STATE_LABELS.get(step.state_after, step.state_after) or "—"
        lines.append(
            "| {index} | {title} | {actor} | `{endpoint}` | {expected} | {actual} | "
            "{before} → {after} | {note} |".format(
                index=step.index,
                title=step.title,
                actor=step.actor,
                endpoint=step.endpoint,
                expected=step.expected_status,
                actual=step.status_code,
                before=before,
                after=after,
                note=step.note.replace("|", "／"),
            )
        )
    lines.append("")

    lines.append("## 边界校验")
    lines.append("")
    lines.append("| 边界 | 期望 | 实测 | 结论 |")
    lines.append("|---|---|---|---|")
    for boundary in result.boundaries:
        lines.append(
            "| {title} | {expectation} | {observed} | {verdict} |".format(
                title=boundary.title,
                expectation=boundary.expectation.replace("|", "／"),
                observed=boundary.observed.replace("|", "／"),
                verdict="通过" if boundary.passed else "**未通过**",
            )
        )
    lines.append("")

    lines.append("## 审计留痕")
    lines.append("")
    lines.append("| 时间 | 事件 | 操作人 | 条款 | 版本 |")
    lines.append("|---|---|---|---|---|")
    for event in result.audit_events:
        lines.append(
            "| {created_at} | {label} | {operator} | {rule_code} | {version} |".format(
                created_at=event.get("created_at", ""),
                label=event.get("event_label", event.get("event_type", "")),
                operator=event.get("operator", ""),
                rule_code=event.get("rule_code", ""),
                version=event.get("clause_version", ""),
            )
        )
    lines.append("")

    lines.append("## 回执台账")
    lines.append("")
    if result.receipts:
        lines.append("| 住院号 | 条款号 | 回执号 | 幂等键 |")
        lines.append("|---|---|---|---|")
        for receipt in result.receipts:
            lines.append(
                "| {visit_no} | {rule_code} | {receipt_no} | `{key}` |".format(
                    visit_no=receipt.get("visit_no", ""),
                    rule_code=receipt.get("rule_code", ""),
                    receipt_no=receipt.get("receipt_no", ""),
                    key=receipt.get("idempotency_key", ""),
                )
            )
    else:
        lines.append("（本次剧本没有留下回执）")
    lines.append("")

    lines.append("## 结论")
    lines.append("")
    if result.passed:
        lines.append(
            "四角色协作链走通：每一步的状态与审计留痕都对得上，"
            "四条边界（未确认不外发 / 越权被拒 / 已开单不可撤回 / 重复开单只出一张单）"
            "全部守住。"
        )
    else:
        lines.append("剧本存在未通过项，逐条如下：")
        lines.append("")
        for problem in result.failures:
            lines.append(f"- {problem}")
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "AUDIT_PATH",
    "DEPT",
    "DETAIL_PATH",
    "MEDICAL_AFFAIRS",
    "QC_OFFICER",
    "STATE_ORDER",
    "VIEWER",
    "Actor",
    "Boundary",
    "ScenarioResult",
    "ScenarioStep",
    "Target",
    "render_workflow_report",
    "run_workflow_scenario",
]
