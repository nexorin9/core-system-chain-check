"""取数适配层 C：院内主数据 MDM 正式接口。

现场形态：院内主数据服务（MDM）给质控侧两个 **GET** 接口：

===========================================  =========================================
接口                                          用途
===========================================  =========================================
``GET {MDM_BASE_URL}/api/v1/dept``           科室主数据 → 该科室适用哪些制度节点
``GET {MDM_BASE_URL}/api/v1/staff``          人员主数据 → ``staff.level``（级别医师）
===========================================  =========================================

认证是 ``Authorization: Bearer $MDM_TOKEN``。凭据只从环境变量读，**代码与测试
都不硬编码**。

**取数失败不静默**：401 / 超时 / 连不上 / 返回空列表一律降级为「沿用上次成功
快照并标黄」，页面顶部显示「数据源 mdm_api 自 09:12 起不可用，已按最后快照
显示」——取数失败与「查了没问题」在页面上分开显示。

**分页**：两个接口都按游标分页（``next_cursor``），本模块把游标走完；游标
重复出现或页数超限会中止并报错，不会死循环。

主数据本身不是制度事件，但它**并入同一内部结构**
(:class:`~csqc.models.VisitDocEvent`)：人员条目落 ``node_kind="staff_profile"``，
科室条目落 ``node_kind="dept_profile"``。这两类条目**不参与制度链的时序判定**，
只提供绑定与适用范围；判定内核按条款表的节点清单过滤，自然不会把它们当制度节点。

接口返回体形态：

.. code-block:: json

    {
      "items": [
        {"staff_pk": "MDM-000123", "his_code": "S001", "name": "示例医师",
         "level": "attending", "dept_code": "GK", "active": true,
         "effective_from": "2026-01-01"}
      ],
      "next_cursor": null
    }
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from ..models import VisitDocEvent
from .base import (
    AdapterError,
    AdapterResult,
    BaseAdapter,
    IngestStats,
    STATUS_OK,
)
from .binding import StaffBindingTable, StaffRecord, bind_events
from .normalize import parse_event_time

#: 取数源标识。
SOURCE = "mdm_api"

#: 科室主数据接口路径。
DEPT_PATH = "/api/v1/dept"

#: 人员主数据接口路径。
STAFF_PATH = "/api/v1/staff"

#: 主数据条目的节点类型（**不是**制度节点，不参与制度链时序判定）。
NODE_STAFF_PROFILE = "staff_profile"
NODE_DEPT_PROFILE = "dept_profile"

#: 生效时间缺失时用的占位时间（纪元）。主数据没有时序语义，占位即可，
#: 页面按主数据条目展示，不参与时间比较。
EPOCH = datetime(1970, 1, 1)

#: 单页条数。
DEFAULT_PAGE_SIZE = 100

#: 最多翻多少页（防止对端游标不收敛时死循环）。
DEFAULT_PAGE_LIMIT = 50

#: HTTP 状态码 → 院内可读的排查提示。
_STATUS_HINTS: Tuple[Tuple[int, str], ...] = (
    (401, "MDM 主数据接口未授权（HTTP 401）：令牌无效或已过期，请检查环境变量 MDM_TOKEN"),
    (403, "MDM 主数据接口禁止访问（HTTP 403）：该令牌没有主数据读取权限"),
    (404, "MDM 主数据接口路径不存在（HTTP 404）：请核对 MDM_BASE_URL 与接口版本"),
    (408, "MDM 主数据接口请求超时（HTTP 408）：院内网到主数据服务不通"),
    (429, "MDM 主数据接口限流（HTTP 429）：请稍后重试或让信息科放宽调用频率"),
)

#: 客户端工厂签名：``() -> httpx.Client``。
ClientFactory = Callable[[], httpx.Client]


@dataclass(frozen=True)
class DeptRecord:
    """一条科室主数据。

    Attributes:
        dept_code: 科室编码。
        dept_name: 科室名称。
        scope: 该科室适用的制度节点（条款表里的节点键）。
        effective_from: 生效日期。
    """

    dept_code: str
    dept_name: str
    scope: Tuple[str, ...] = ()
    effective_from: str = ""

    def as_dict(self) -> Dict[str, Any]:
        """转成字典（落主数据快照与页面展示用）。"""
        return {
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "scope": list(self.scope),
            "effective_from": self.effective_from,
        }


@dataclass
class MdmPayload:
    """一次 MDM 取数解析出来的结果。"""

    depts: List[DeptRecord] = field(default_factory=list)
    staff: List[StaffRecord] = field(default_factory=list)
    stats: IngestStats = field(default_factory=IngestStats)
    pages: Dict[str, int] = field(default_factory=dict)


def _as_bool(value: object) -> bool:
    """把接口里的布尔值转成 ``bool``（字符串 ``"false"`` 也算假）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "是"}
    return bool(value)


def parse_dept_items(
    items: Sequence[Mapping[str, Any]],
    stats: Optional[IngestStats] = None,
) -> List[DeptRecord]:
    """把科室条目解析成 :class:`DeptRecord`。

    字段名不同或缺字段的条目**跳过并计数**，不静默丢弃。
    """
    records: List[DeptRecord] = []
    for item in items:
        dept_code = str(item.get("dept_code") or "").strip()
        if not dept_code:
            if stats is not None:
                stats.dirty_rows += 1
                stats.skipped_rows.append("mdm_api:/api/v1/dept：科室条目缺 dept_code")
            continue
        raw_scope = item.get("scope") or []
        scope = tuple(
            str(value).strip()
            for value in raw_scope
            if str(value).strip()
        ) if isinstance(raw_scope, (list, tuple)) else ()
        records.append(
            DeptRecord(
                dept_code=dept_code,
                dept_name=str(item.get("dept_name") or "").strip(),
                scope=scope,
                effective_from=str(item.get("effective_from") or "").strip(),
            )
        )
    return records


def parse_staff_items(
    items: Sequence[Mapping[str, Any]],
    stats: Optional[IngestStats] = None,
) -> List[StaffRecord]:
    """把人员条目解析成 :class:`~csqc.ingest.binding.StaffRecord`。

    没有主键的条目**跳过并计数**：没有主键就没法参与双键绑定，留着只会
    变成一条永远绑不上的噪声。
    """
    records: List[StaffRecord] = []
    for item in items:
        staff_pk = str(item.get("staff_pk") or "").strip()
        if not staff_pk:
            if stats is not None:
                stats.dirty_rows += 1
                stats.skipped_rows.append("mdm_api:/api/v1/staff：人员条目缺 staff_pk")
            continue
        records.append(
            StaffRecord(
                staff_pk=staff_pk,
                his_code=str(item.get("his_code") or "").strip(),
                name=str(item.get("name") or "").strip(),
                level=str(item.get("level") or "").strip(),
                dept_code=str(item.get("dept_code") or "").strip(),
                active=_as_bool(item.get("active", True)),
                effective_from=str(item.get("effective_from") or "").strip(),
            )
        )
    return records


def status_hint(status: int) -> str:
    """HTTP 状态码 → 院内可读的排查提示。"""
    for code, hint in _STATUS_HINTS:
        if status == code:
            return hint
    if 500 <= status < 600:
        return f"MDM 主数据接口服务端错误（HTTP {status}）：请让信息科查主数据服务日志"
    return f"MDM 主数据接口返回异常状态（HTTP {status}）"


def master_data_events(
    depts: Sequence[DeptRecord],
    staff: Sequence[StaffRecord],
) -> List[VisitDocEvent]:
    """把主数据条目转成**同一内部结构**的事件列表。

    主数据不是制度事件，但它并入同一结构后，判定内核与页面拿到的就是
    一条流；两类条目的 ``node_kind`` 不在条款表的节点清单里，制度链判定
    自然不会把它们当成制度节点。

    Args:
        depts: 科室条目。
        staff: 人员条目。

    Returns:
        :class:`~csqc.models.VisitDocEvent` 列表（科室在前，人员在后）。
    """
    events: List[VisitDocEvent] = []

    for dept in depts:
        events.append(
            VisitDocEvent(
                visit_no="",
                doc_id=f"DEPT-{dept.dept_code}",
                node_kind=NODE_DEPT_PROFILE,
                event_time=parse_event_time(dept.effective_from) or EPOCH,
                staff_code="",
                template_code=dept.dept_name,
                amend_flag=False,
                source_ref=f"mdm_api:{DEPT_PATH}#{dept.dept_code}",
            )
        )

    for person in staff:
        events.append(
            VisitDocEvent(
                visit_no="",
                doc_id=f"STAFF-{person.staff_pk}",
                node_kind=NODE_STAFF_PROFILE,
                event_time=parse_event_time(person.effective_from) or EPOCH,
                staff_code=person.his_code or person.staff_pk,
                template_code=person.level,
                amend_flag=False,
                source_ref=f"mdm_api:{STAFF_PATH}#{person.staff_pk}",
            )
        )

    return events


class MdmApiAdapter(BaseAdapter):
    """院内主数据 MDM 接口适配器。

    只读：只发两个 GET，不写任何东西。

    取数失败不抛给调用方，而是回退到上次成功快照并标陈旧（见
    :class:`~csqc.ingest.base.BaseAdapter`）。
    """

    source_name = SOURCE

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 10.0,
        page_size: int = DEFAULT_PAGE_SIZE,
        page_limit: int = DEFAULT_PAGE_LIMIT,
        client_factory: Optional[ClientFactory] = None,
        store=None,
    ) -> None:
        """Args:
        base_url: ``$MDM_BASE_URL``。
        token: ``$MDM_TOKEN``。
        timeout: 单次请求超时（秒）。
        page_size: 单页条数。
        page_limit: 最多翻多少页。
        client_factory: 客户端工厂；缺省用 httpx。测试注入本地替身服务。
        store: 快照存储。
        """
        super().__init__(store=store)
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.page_size = page_size
        self.page_limit = page_limit
        self.client_factory: ClientFactory = client_factory or self._default_client
        self._binding: Optional[StaffBindingTable] = None

    def _default_client(self) -> httpx.Client:
        """默认客户端：Bearer 认证 + 超时。"""
        return httpx.Client(
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
            },
            timeout=self.timeout,
        )

    @classmethod
    def from_env(
        cls,
        *,
        store=None,
        env: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> "MdmApiAdapter":
        """按环境变量装配适配器。

        Args:
            store: 快照存储。
            env: 环境变量映射，缺省用 :data:`os.environ`。
            **kwargs: 透传给构造函数。

        Returns:
            :class:`MdmApiAdapter`。

        Raises:
            AdapterError: 凭据缺失（列出缺哪一项）。
        """
        source: Mapping[str, str] = env if env is not None else os.environ
        values = {
            "MDM_BASE_URL": str(source.get("MDM_BASE_URL", "")).strip(),
            "MDM_TOKEN": str(source.get("MDM_TOKEN", "")).strip(),
        }
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise AdapterError(
                SOURCE,
                "MDM 主数据凭据缺失：" + "、".join(missing)
                + "（凭据只从环境变量读，不写进代码）",
            )
        return cls(
            values["MDM_BASE_URL"],
            values["MDM_TOKEN"],
            store=store,
            **kwargs,
        )

    # —— 取数主体 ——

    def _load(self) -> AdapterResult:
        """取科室与人员主数据。"""
        stats = IngestStats()
        client = self.client_factory()
        try:
            dept_items, dept_pages = self._fetch_all(client, DEPT_PATH)
            staff_items, staff_pages = self._fetch_all(client, STAFF_PATH)
        finally:
            try:
                client.close()
            except Exception:  # pragma: no cover - 清理路径
                pass

        depts = parse_dept_items(dept_items, stats)
        staff = parse_staff_items(staff_items, stats)
        stats.rows_read = len(depts) + len(staff)

        binding = StaffBindingTable(staff)
        self._binding = binding
        events = master_data_events(depts, staff)

        return AdapterResult(
            source=self.source_name,
            events=events,
            stats=stats,
            status=STATUS_OK,
            meta={
                "depts": [item.as_dict() for item in depts],
                "staff": [item.as_dict() for item in staff],
                "dept_scope": {
                    item.dept_code: list(item.scope) for item in depts
                },
                "staff_levels": {
                    person.staff_pk: person.level for person in staff
                },
                "pages": {"dept": dept_pages, "staff": staff_pages},
                # 一对多的键：主数据里同一个编号挂了多个人，绑定时会拒绝，
                # 页面按「主数据待清理」提示。
                "ambiguous_keys": binding.ambiguous_keys(),
            },
        )

    def _fetch_all(
        self,
        client: httpx.Client,
        path: str,
    ) -> Tuple[List[Mapping[str, Any]], int]:
        """按游标把一个接口翻完。

        Args:
            client: HTTP 客户端。
            path: 接口路径。

        Returns:
            ``(条目列表, 翻的页数)``。

        Raises:
            AdapterError: 接口报错、返回体不合法、游标不收敛。
        """
        items: List[Mapping[str, Any]] = []
        cursor = ""
        seen: List[str] = []
        pages = 0

        for _ in range(self.page_limit):
            payload = self._request(client, path, cursor)
            pages += 1
            page_items = payload.get("items")
            if not isinstance(page_items, list):
                raise AdapterError(
                    SOURCE,
                    f"MDM 接口 {path} 返回体缺少 items 数组",
                    "返回体与接口规范不符，请让信息科核对 MDM 接口版本",
                )
            if not page_items:
                if cursor:
                    raise AdapterError(
                        SOURCE,
                        f"MDM 接口 {path} 分页中途返回空页（cursor={cursor}）",
                        "分页游标与返回内容不一致",
                    )
                raise AdapterError(
                    SOURCE,
                    f"MDM 接口 {path} 返回空列表（items 为空）："
                    "可能是分页参数写错或主数据尚未同步",
                    "部分成功：接口通但没有数据",
                )
            items.extend(item for item in page_items if isinstance(item, dict))

            next_cursor = str(payload.get("next_cursor") or "").strip()
            if not next_cursor:
                return items, pages
            if next_cursor in seen:
                raise AdapterError(
                    SOURCE,
                    f"MDM 接口 {path} 分页游标重复出现（{next_cursor}），已中止",
                    "对端游标不收敛，继续翻会死循环",
                )
            seen.append(next_cursor)
            cursor = next_cursor

        raise AdapterError(
            SOURCE,
            f"MDM 接口 {path} 翻到第 {self.page_limit} 页仍未结束",
            "对端分页游标不收敛",
        )

    def _request(
        self,
        client: httpx.Client,
        path: str,
        cursor: str,
    ) -> Mapping[str, Any]:
        """发一次 GET 并解析返回体。"""
        url = f"{self.base_url}{path}"
        params = {"limit": str(self.page_size)}
        if cursor:
            params["cursor"] = cursor

        try:
            response = client.get(url, params=params, timeout=self.timeout)
        except httpx.TimeoutException as error:
            raise AdapterError(
                SOURCE,
                f"MDM 主数据接口请求超时（{self.timeout}s）："
                "院内网到主数据服务不通，请检查网络与服务状态",
                str(error),
            ) from error
        except httpx.HTTPError as error:
            raise AdapterError(
                SOURCE,
                "连不上 MDM 主数据服务，请检查 MDM_BASE_URL 与院内网连通性",
                str(error),
            ) from error

        if response.status_code != 200:
            raise AdapterError(
                SOURCE,
                status_hint(response.status_code),
                f"GET {url} → HTTP {response.status_code}",
            )

        try:
            payload = response.json()
        except ValueError as error:
            raise AdapterError(
                SOURCE,
                f"MDM 接口 {path} 返回的不是合法 JSON",
                str(error),
            ) from error

        if not isinstance(payload, dict):
            raise AdapterError(
                SOURCE,
                f"MDM 接口 {path} 返回体不是 JSON 对象",
                f"实际类型 {type(payload).__name__}",
            )
        return payload

    # —— 绑定 ——

    def binding_table(self) -> StaffBindingTable:
        """最近一次成功取数的人员绑定表；没成功过则返回空表。"""
        if self._binding is None:
            self._binding = StaffBindingTable([])
        return self._binding

    def bind(self, events: Sequence[VisitDocEvent]):
        """把事件上的人员键绑到主数据人员（见 :func:`csqc.ingest.binding.bind_events`）。"""
        return bind_events(events, self.binding_table())


__all__ = [
    "DEPT_PATH",
    "DeptRecord",
    "EPOCH",
    "MdmApiAdapter",
    "MdmPayload",
    "NODE_DEPT_PROFILE",
    "NODE_STAFF_PROFILE",
    "SOURCE",
    "STAFF_PATH",
    "master_data_events",
    "parse_dept_items",
    "parse_staff_items",
    "status_hint",
]
