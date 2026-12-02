"""FastAPI 应用：只读查询端点 + 一条 SSE 连接。

这是常驻服务对浏览器的那一面。职责边界很清楚：

* **只读端点**：断点清单、住院清单、运行摘要、源健康、判定与确认历史——都是
  查，不改业务状态。写回（确认 / 开单）走整改单闭环那一段，不在本任务范围内。
* **一条 SSE 连接**：``/api/stream`` 把服务里的变化推给页面：新断点、状态
  变更、摘要刷新、源健康。页面不再轮询，变化到了就亮。

静态资源与设计令牌也由本应用托管：``/`` 出主屏，``/tokens.css`` **回源**到
``design-system/default/tokens.css``（不复制一份，避免两份令牌漂移）。
"""

from __future__ import annotations

import asyncio
import queue
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..auth import (
    Identity,
    PermissionDenied,
    identity_from_headers,
    identity_header_names,
)
from ..db import session
from ..issues.client import (
    IssueEvidence,
    QcIssueClient,
    QcIssueRequest,
    ReceiptStore,
)
from ..issues.outbox import Outbox
from ..issues.service import IssueService
from ..issues.state import (
    STATE_LABELS,
    BreakpointKey,
    IllegalTransition,
    NotConfirmedError,
    StateError,
    StateStore,
)
from ..models import BreakpointState
from ..web.serve import STATIC_DIR, TOKENS_CSS
from .bus import EVENT_STATE, EventBus, sse_frame
from .worker import SORT_PRIORITY, JudgeWorker

#: SSE 心跳间隔（秒）：中间代理常掐断长时间无数据的连接。
HEARTBEAT_SECONDS = 15.0


class BreakpointRef(BaseModel):
    """断点定位键（一条断点的四元组）。

    与 ``breakpoints`` / ``breakpoint_state`` 两张表的主键一致。
    """

    visit_no: str = Field(..., description="住院号")
    rule_code: str = Field(..., description="条款号，如 R1")
    node_kind: str = Field("", description="制度节点类型")
    doc_id: str = Field("", description="证据文书号")


class BreakpointAction(BreakpointRef):
    """一次人工动作的请求体。

    Attributes:
        reason: 理由；驳回时**必填**。
        suggest_owner_dept: 建议整改责任科室（开整改单时带上）。
    """

    reason: str = Field("", description="理由（驳回必填）")
    suggest_owner_dept: str = Field("", description="建议整改责任科室")


class BatchConfirmRequest(BaseModel):
    """批量确认的请求体。

    批量与逐条**走同一套服务端确认逻辑**（同一个状态机、同一套权限校验、
    同一份审计留痕）；批量只是把「确认一条」这个动作按条跑一遍，然后
    **逐条回执**。

    Attributes:
        items: 待确认的断点列表。
        reason: 确认备注（可选，逐条带到审计里）。
    """

    items: List[BreakpointRef] = Field(
        default_factory=list, description="待确认的断点列表"
    )
    reason: str = Field("", description="确认备注（可选）")


def create_app(
    *,
    worker: JudgeWorker,
    bus: Optional[EventBus] = None,
    static_dir: Path = STATIC_DIR,
    tokens_css: Path = TOKENS_CSS,
    issue_client: Optional[QcIssueClient] = None,
    on_startup=None,
    on_shutdown=None,
    shutdown_event: Optional[threading.Event] = None,
) -> FastAPI:
    """构造 FastAPI 应用。

    Args:
        worker: 判定 worker（数据都从它这里取）。
        bus: 事件总线；缺省用 worker 自带的那个。
        static_dir: 静态资源目录。
        tokens_css: 设计令牌文件。
        issue_client: 出站整改单客户端；缺省则「开整改单」端点返回 503
            （本轮只做核查，不外发整改单）。
        on_startup: 启动钩子（起轮询与监听线程）。
        on_shutdown: 停机钩子（停线程，等在途判定结束，落盘）。
        shutdown_event: 停机总闸；置位后 SSE 连接自己收尾（发一帧
            ``shutdown`` 再断开），否则长连接会一直挂着，systemd 要等到
            超时才动手。

    Returns:
        :class:`fastapi.FastAPI`。
    """
    channel_bus = bus or worker.bus
    stop_event = shutdown_event if shutdown_event is not None else threading.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """起停钩子：起轮询与监听线程，停机时等在途判定结束。"""
        if on_startup is not None:
            on_startup()
        try:
            yield
        finally:
            if on_shutdown is not None:
                on_shutdown()

    app = FastAPI(
        title="核心制度执行链核查系统",
        description="住院病历核心制度执行链核查：断点实时推送与只读查询",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.worker = worker
    app.state.bus = channel_bus

    # —— 只读查询端点 ——

    @app.get("/api/health")
    def health() -> Dict[str, Any]:
        """健康检查：服务活着、条款表版本、订阅者数量。"""
        summary = worker.summary()
        return {
            "status": "ok",
            "service": "csqc",
            "clause_version": summary.clause_version,
            "sources": len(summary.sources),
            "subscribers": channel_bus.subscriber_count,
            "memory_mb": summary.memory_mb,
            "updated_at": summary.updated_at,
        }

    @app.get("/api/summary")
    def summary() -> Dict[str, Any]:
        """运行摘要（页面顶部摘要条的数据源）。

        除了各数字，还给 ``banner``：摘要条上那两行话（数据源在不在、
        还欠多少）。文案由取数层与 worker 共用同一份生成函数，页面照抄
        即可，不必自己拼句子。
        """
        payload = worker.summary().as_dict()
        payload["banner"] = worker.summary_banner()
        return payload

    @app.get("/api/sources")
    def sources() -> Dict[str, Any]:
        """各数据源健康状态。"""
        return {"items": [item.as_dict() for item in worker.sources()]}

    @app.get("/api/breaks")
    def breaks(
        visit_no: str = "",
        rule_code: str = "",
        node_kind: str = "",
        state: str = "",
        dept: str = "",
        keyword: str = "",
        time_from: str = "",
        time_to: str = "",
        batch_no: str = "",
        sort: str = SORT_PRIORITY,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> Dict[str, Any]:
        """断点清单（只读，支持筛选、排序与分页）。

        断点墙是核查类产品的主界面，这四类筛选（科室 / 条款 / 状态 /
        时间范围）与缺环、倒挂优先的排序都在这里生效；``limit`` 与
        ``offset`` 给分页用；``batch_no`` 按核查批次过滤（页头批次下拉
        选了哪一批，断点墙就只摆哪一批）。
        """
        return worker.list_breakpoints(
            visit_no=visit_no,
            rule_code=rule_code,
            node_kind=node_kind,
            state=state,
            dept=dept,
            keyword=keyword,
            time_from=time_from,
            time_to=time_to,
            batch_no=batch_no,
            sort=sort,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/breaks/facets")
    def breaks_facets() -> Dict[str, Any]:
        """断点墙的筛选可选项（科室 / 条款 / 状态）。

        取全量断点的可选项，不受当前筛选影响——否则选了「普外科」之后
        科室下拉里就只剩「普外科」，没法改回来。
        """
        return worker.list_breakpoint_facets()

    @app.get("/api/breaks/detail")
    def breaks_detail(
        visit_no: str = Query(..., description="住院号"),
        rule_code: str = Query(..., description="条款号"),
        node_kind: str = Query("", description="制度节点类型"),
        doc_id: str = Query("", description="文书号"),
    ) -> Dict[str, Any]:
        """一条断点的**证据抽屉**数据（只读）。

        人工确认这一段的主界面数据源：判的是哪一条、依据哪一版条款的哪句
        原文、采信了哪几份文书（带原文行号）、哪些边被剔除（带原因）、当前
        状态与回执号，一次给齐——质控员不必来回切页面。

        找不到这条断点就是 404（不是权限问题）：页面据此把抽屉切到空态。
        """
        payload = worker.breakpoint_detail(
            visit_no,
            rule_code,
            node_kind=node_kind,
            doc_id=doc_id,
        )
        if payload is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "breakpoint_not_found",
                    "message": f"没有找到这条断点：{visit_no} / {rule_code}"
                    + (f" / {node_kind}" if node_kind else "")
                    + (f" / {doc_id}" if doc_id else ""),
                },
            )
        return payload

    @app.get("/api/visits")
    def visits(batch_no: str = "") -> Dict[str, Any]:
        """住院清单（带断点数与待处理数）。

        给 ``batch_no`` 就只列这一批抽查的住院——页头批次下拉与左栏住院
        列表必须说的是同一批，否则点开一条断点却对不上左栏。
        """
        return {"items": worker.list_visits(batch_no=batch_no)}

    @app.get("/api/batches")
    def batches() -> Dict[str, Any]:
        """已核查过的批次（页头批次下拉的数据源）。

        ``items`` 一行一个批次：批次号、来源、判完时间、住院数、断点数；
        ``current`` 是最近判完的那一批，页面据此默认选中——不选中批次就
        看断点墙，质控员会以为自己查的是上一批。
        """
        items = worker.list_batches()
        current = str(getattr(worker.summary(), "batch_no", "") or "")
        if current and not any(item.get("batch_no") == current for item in items):
            current = ""
        return {"items": items, "current": current}

    @app.get("/api/audit")
    def audit(
        visit_no: str = "",
        rule_code: str = "",
        event_type: str = "",
        limit: int = Query(200, ge=1, le=1000),
    ) -> Dict[str, Any]:
        """判定与确认历史（只读）。

        给住院号时返回**这一次住院的完整历史**：审计事件时间线（判定 /
        确认 / 驳回 / 写回 / 重试）、判定留痕（每条结论都留，带条款表版本
        与结论哈希）、断点当前状态、整改单回执——等级评审现场被问「这条
        凭什么判的、谁确认的、依据哪一版条款」，答案一次取齐。

        不给住院号时只返回最近的事件时间线（跨住院）：没有住院号就没有
        「这一次」，全表扫一遍对谁都没用。
        """
        return worker.list_audit(
            visit_no,
            rule_code=rule_code,
            event_type=event_type,
            limit=limit,
        )

    @app.get("/api/evidence/{visit_no}")
    def evidence(visit_no: str) -> Dict[str, Any]:
        """某次住院的证据索引（只读）。

        证据抽屉据此展开：``adopted`` 是采信的文书（带回指行号），
        ``dropped`` 是被剔除的边（带剔除原因）。页面只展开前者。
        """
        return worker.list_evidence(visit_no)

    @app.get("/api/chain/{visit_no}")
    def chain(visit_no: str) -> Dict[str, Any]:
        """某次住院的制度执行链图（只读）。

        「制度链自绘 SVG」那一屏的数据源：``nodes`` 是制度节点（已发生 /
        补记 / 未发生占位 / 归位不确定），``edges`` 是条款表声明的依赖边，
        倒挂的边带 ``inverted`` 标记与依据原文。

        数据来自判定内核**已经落库**的结论与建图模块建的图，页面不重新判定。
        """
        return worker.list_chain(visit_no)

    # —— 人工动作端点（角色校验在服务端，越权直接 403）——

    def _identity_of(request: Request) -> Identity:
        """从院方 SSO 反向代理注入的身份头取身份。

        头名可配（``CSQC_IDENTITY_USER_HEADER`` 等）——不同院区的 SSO 产品
        注入的头名不一样。
        """
        user_header, roles_header, name_header = identity_header_names()
        return identity_from_headers(
            request.headers,
            user_header=user_header,
            roles_header=roles_header,
            name_header=name_header,
        )

    @staticmethod
    def _key_of(payload: BreakpointRef) -> BreakpointKey:
        """请求体 → 断点定位键。"""
        return BreakpointKey(
            payload.visit_no,
            payload.rule_code,
            payload.node_kind,
            payload.doc_id,
        )

    @staticmethod
    def _require_breakpoint(connection, key: BreakpointKey) -> Dict[str, Any]:
        """取断点行；没有这条断点就 404（不是权限问题）。"""
        row = connection.execute(
            """
            SELECT * FROM breakpoints
             WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
            """,
            key.as_row(),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "breakpoint_not_found",
                    "message": f"没有找到这条断点：{key.label()}",
                },
            )
        return dict(row)

    def _advance(
        request: Request,
        payload: BreakpointAction,
        target_state: str,
    ) -> Dict[str, Any]:
        """推进一条断点的状态。

        角色对不上就是 **403**，既有状态一个字节都不改，并留一条
        ``permission_denied`` 审计事件——审计写在同一个事务里，被拒之后
        事务照常提交，痕迹留得住。
        """
        identity = _identity_of(request)
        key = _key_of(payload)
        denial: Optional[PermissionDenied] = None
        outcome: Dict[str, Any] = {}
        with session(worker.db_path) as connection:
            _require_breakpoint(connection, key)
            store = StateStore(connection)
            try:
                state = store.transition(
                    key,
                    target_state,
                    operator=identity.operator,
                    roles=identity.roles,
                    identity=identity,
                    reason=payload.reason,
                )
            except PermissionDenied as error:
                # 不把异常抛出事务：让事务正常提交，越权痕迹才留得住。
                denial = error
                state = ""
            except IllegalTransition as error:
                raise HTTPException(
                    status_code=409,
                    detail={"error": "illegal_transition", "message": str(error)},
                )
            except StateError as error:
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_action", "message": str(error)},
                )
            else:
                outcome = {
                    "visit_no": key.visit_no,
                    "rule_code": key.rule_code,
                    "node_kind": key.node_kind,
                    "doc_id": key.doc_id,
                    "state": state,
                    "state_label": STATE_LABELS.get(state, state),
                    "updated_by": identity.operator,
                }
        if denial is not None:
            raise HTTPException(status_code=403, detail=denial.as_detail())
        # 状态变了就推一条 ``state`` 事件：别的页面（医务科同时开着单子）
        # 立刻看到这条断点已被质控岗确认，不必等自己下一次刷新。
        # 推送只是「有变化」的信号，页面显示的仍是自己查回来的服务端真值。
        channel_bus.publish(EVENT_STATE, dict(outcome))
        return outcome

    @app.post("/api/breaks/confirm")
    def confirm_break(payload: BreakpointAction, request: Request) -> Dict[str, Any]:
        """确认一条断点（质控岗 / 医务科）。"""
        return _advance(request, payload, BreakpointState.CONFIRMED.value)

    @app.post("/api/breaks/confirm-batch")
    def confirm_break_batch(
        payload: BatchConfirmRequest, request: Request
    ) -> Dict[str, Any]:
        """批量确认断点（质控岗 / 医务科）。

        **批量与逐条走同一套服务端确认逻辑**：每一条都调同一个
        :func:`_advance`，因此状态机、权限校验、审计留痕三处与逐条确认
        完全一致，不存在「批量这条路漏了校验」的可能。

        返回**逐条回执**：哪几条确认成功、哪几条失败、失败原因是什么，
        一条都不吞。页面据此把失败的那几行单独标出来，质控员看得见
        「这一批里还有哪几条没确认上」，而不是只看到一个总数。
        """
        results: List[Dict[str, Any]] = []
        succeeded = 0
        failed = 0
        for item in payload.items:
            action = BreakpointAction(
                visit_no=item.visit_no,
                rule_code=item.rule_code,
                node_kind=item.node_kind,
                doc_id=item.doc_id,
                reason=payload.reason,
            )
            try:
                outcome = _advance(request, action, BreakpointState.CONFIRMED.value)
            except HTTPException as error:
                detail = error.detail if isinstance(error.detail, dict) else {}
                failed += 1
                results.append(
                    {
                        "ok": False,
                        "visit_no": item.visit_no,
                        "rule_code": item.rule_code,
                        "node_kind": item.node_kind,
                        "doc_id": item.doc_id,
                        "status_code": error.status_code,
                        "error_code": str(detail.get("error", "")),
                        "message": str(
                            detail.get("message", "")
                            or getattr(error, "detail", "")
                        ),
                    }
                )
                continue
            succeeded += 1
            results.append({"ok": True, **outcome})
        return {
            "total": len(payload.items),
            "succeeded": succeeded,
            "failed": failed,
            "items": results,
        }

    @app.post("/api/breaks/reject")
    def reject_break(payload: BreakpointAction, request: Request) -> Dict[str, Any]:
        """驳回一条断点（**理由必填**；质控岗 / 医务科）。"""
        return _advance(request, payload, BreakpointState.REJECTED.value)

    @app.post("/api/breaks/rectifying")
    def rectifying_break(payload: BreakpointAction, request: Request) -> Dict[str, Any]:
        """标记整改中（**科室**）。"""
        return _advance(request, payload, BreakpointState.RECTIFYING.value)

    @app.post("/api/breaks/close")
    def close_break(payload: BreakpointAction, request: Request) -> Dict[str, Any]:
        """复核关闭（**质控岗**）。"""
        return _advance(request, payload, BreakpointState.CLOSED.value)

    @app.post("/api/breaks/issue")
    def issue_break(payload: BreakpointAction, request: Request) -> Dict[str, Any]:
        """开整改单：外发到医务科整改单系统（质控岗 / 医务科）。

        越权直接 403，**一个外发请求都不发**；未确认就外发 409。
        """
        if issue_client is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "issue_system_unconfigured",
                    "message": "整改单系统未配置（QC_ISSUE_BASE_URL / QC_ISSUE_TOKEN）；"
                    "本轮只做核查，不外发整改单",
                },
            )
        identity = _identity_of(request)
        key = _key_of(payload)
        denial: Optional[PermissionDenied] = None
        outcome: Dict[str, Any] = {}
        with session(worker.db_path) as connection:
            row = _require_breakpoint(connection, key)
            doc_row = connection.execute(
                """
                SELECT template_code, node_kind, event_time FROM doc_events
                 WHERE visit_no = ? AND doc_id = ?
                 ORDER BY id LIMIT 1
                """,
                (key.visit_no, key.doc_id),
            ).fetchone()
            doc_type = str(row.get("node_kind", "") or "")
            doc_time = str(row.get("doc_time", "") or "")
            if doc_row is not None:
                doc_type = str(doc_row["template_code"] or doc_type)
                doc_time = str(doc_row["event_time"] or doc_time)
            service = IssueService(
                connection,
                issue_client,
                states=StateStore(connection),
                receipts=ReceiptStore(connection),
                outbox=Outbox(connection),
            )
            issue_request = QcIssueRequest(
                visit_no=key.visit_no,
                rule_code=key.rule_code,
                rule_clause=str(row.get("rule_clause", "")),
                evidence=(
                    IssueEvidence(
                        doc_id=key.doc_id,
                        doc_time=doc_time,
                        doc_type=doc_type,
                    ),
                ),
                suggest_owner_dept=payload.suggest_owner_dept,
            )
            try:
                result = service.submit_confirmed(
                    key,
                    issue_request,
                    operator=identity.operator,
                    roles=identity.roles,
                    identity=identity,
                )
            except PermissionDenied as error:
                denial = error
                result = None
            except NotConfirmedError as error:
                raise HTTPException(
                    status_code=409,
                    detail={"error": "not_confirmed", "message": str(error)},
                )
            except StateError as error:
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_action", "message": str(error)},
                )
            else:
                outcome = {
                    "visit_no": key.visit_no,
                    "rule_code": key.rule_code,
                    "ok": result.ok,
                    "receipt_no": result.receipt_no,
                    "idempotent_hit": result.idempotent_hit,
                    "remote_duplicate": result.remote_duplicate,
                    "attempts": result.attempts,
                    "retryable": result.retryable,
                    "error": result.error,
                    "error_code": result.error_code,
                    "local_state": result.local_state,
                    "local_state_label": STATE_LABELS.get(result.local_state, ""),
                    "page_hint": result.page_hint,
                    "summary": result.summary(),
                }
        if denial is not None:
            raise HTTPException(status_code=403, detail=denial.as_detail())
        return outcome

    # —— SSE ——

    def _resume_cursor(request: Request, cursor: str) -> int:
        """断线重连的游标。

        浏览器 ``EventSource`` 断线重连时会自动把最后收到的 ``id:`` 放进
        ``Last-Event-ID`` 请求头；页面自己带 ``?cursor=`` 也行。两处都没有
        就是**首次连接**（游标 0）。

        Args:
            request: 当前请求。
            cursor: 查询串里的游标（备用通道）。

        Returns:
            游标序号；解析不出来按 0 处理（当首次连接，补最近的历史）。
        """
        raw = request.headers.get("last-event-id") or cursor or ""
        try:
            return max(0, int(str(raw).strip()))
        except (TypeError, ValueError):
            return 0

    @app.get("/api/stream")
    async def stream(request: Request, cursor: str = "") -> StreamingResponse:
        """服务端事件流：新断点 / 状态变更 / 摘要刷新 / 源健康。

        **断线重连按游标补拉**：页面带着最后收到的序号回来，服务端先把
        断线期间那几条补给它，再接着推新的。补不全时（游标太老，中间几条
        已滚出历史）先给一帧 ``resync``，页面据此整屏重取——宁可多取一次，
        也不能让页面停在旧数据上。
        """

        async def generator():
            resume = _resume_cursor(request, cursor)
            channel = channel_bus.subscribe()
            try:
                # 先给一条 hello：让页面知道连接通了，并补上当前摘要。
                # id 写成当前最新序号：即使一条业务事件都还没发生，页面
                # 也拿到了一个有效游标（断线重连时不必从头再来）。
                yield sse_frame(
                    "hello",
                    {
                        "summary": worker.summary().as_dict(),
                        "server": "csqc",
                        "cursor": resume,
                        "latest_seq": channel_bus.latest_seq(),
                    },
                    channel_bus.latest_seq(),
                )
                if resume:
                    oldest = channel_bus.oldest_seq()
                    if oldest and resume + 1 < oldest:
                        # 中间那几条已经滚出历史，补不回来：老实说，
                        # 让页面整屏重取，而不是悄悄少给几条。
                        yield sse_frame(
                            "resync",
                            {
                                "reason": "断线期间的事件已超出历史保留范围，请整屏重取",
                                "cursor": resume,
                                "oldest_seq": oldest,
                            },
                        )
                    else:
                        for event in channel_bus.events_after(resume):
                            yield event.to_sse()
                else:
                    # 首次连接（或没有游标）：补最近的历史事件，
                    # 晚打开的页面不至于空着。
                    for event in channel_bus.recent(10):
                        yield event.to_sse()
                waited = 0.0
                while True:
                    # 停机总闸置位：给页面一帧 shutdown 再断开。
                    # 不这样做的话这条长连接会一直挂着，systemd 要等到
                    # 超时强杀才能收尾。
                    if stop_event.is_set():
                        yield sse_frame("shutdown", {"reason": "服务正在停止"})
                        break
                    try:
                        event = channel.get_nowait()
                    except queue.Empty:
                        waited += 0.25
                        if waited >= HEARTBEAT_SECONDS:
                            waited = 0.0
                            yield ": heartbeat\n\n"
                        await asyncio.sleep(0.25)
                        continue
                    waited = 0.0
                    yield event.to_sse()
            finally:
                channel_bus.unsubscribe(channel)

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    # —— 静态资源 ——

    @app.get("/tokens.css")
    def tokens() -> FileResponse:
        """设计令牌：回源到 ``design-system/default/tokens.css``。"""
        if not Path(tokens_css).is_file():
            from fastapi.responses import JSONResponse

            return JSONResponse(
                status_code=500,
                content={"detail": f"设计令牌不存在：{tokens_css}"},
            )
        return FileResponse(
            str(tokens_css),
            media_type="text/css",
            headers={"Cache-Control": "no-store"},
        )

    app.mount(
        "/",
        StaticFiles(directory=str(static_dir), html=True),
        name="static",
    )
    return app


__all__ = ["HEARTBEAT_SECONDS", "create_app"]
