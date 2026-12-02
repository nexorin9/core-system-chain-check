"""取数适配层 B：HIS / EMR Oracle 只读视图。

现场形态：院内 HIS / EMR 给质控侧暴露四张**只读视图**：

===================================  ==========================================================
视图                                 列
===================================  ==========================================================
``v_ip_visit``                       visit_no / dept_code / in_time / out_time / in_dept / status
``v_ip_doc``                         doc_id / visit_no / doc_type / template_code / doc_time / staff_code / title
``v_ip_order``                       order_no / visit_no / order_time / order_type / surgeon_code
``v_lab_critical_result``            lab_result_id / visit_no / report_time / receive_time / handle_time / check_staff / receive_staff
===================================  ==========================================================

凭据来自环境变量 ``$HIS_DB_DSN`` / ``$HIS_DB_USER`` / ``$HIS_DB_PASSWORD``，
**代码与测试都不硬编码**。只读账号，本模块没有任何写库路径。

取数失败**不静默**：保留上次成功快照并标 ``stale_since``，页面顶部显示
「数据源 HIS 只读视图 自 09:12 起不可用，已按最后快照显示」——取数失败与
未违规在页面上分开显示。

**增量**：按 ``doc_time`` / ``order_time`` / ``report_time`` 记水位，重复运行
不重复取、不重复入边；取数失败期间水位不推进，恢复后补齐那段数据。

危急值一行拆三条事件（报出 / 接收 / 处置），对应条款表登记的三个制度节点；
来源列写在 ``source_ref`` 里，时间语义以条款表为准。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..models import VisitDocEvent
from ..rules.table import RuleTable
from .base import (
    AdapterError,
    AdapterResult,
    BaseAdapter,
    IngestStats,
    STATUS_OK,
    place_event,
)
from .normalize import normalize_visit_no, parse_event_time

#: 取数源标识。
SOURCE = "his_db_view"

#: 四张只读视图的固定列顺序（与院内视图规范一致，取数按位置取列）。
VIEW_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "v_ip_visit": (
        "visit_no",
        "dept_code",
        "in_time",
        "out_time",
        "in_dept",
        "status",
    ),
    "v_ip_doc": (
        "doc_id",
        "visit_no",
        "doc_type",
        "template_code",
        "doc_time",
        "staff_code",
        "title",
    ),
    "v_ip_order": (
        "order_no",
        "visit_no",
        "order_time",
        "order_type",
        "surgeon_code",
    ),
    "v_lab_critical_result": (
        "lab_result_id",
        "visit_no",
        "report_time",
        "receive_time",
        "handle_time",
        "check_staff",
        "receive_staff",
    ),
}

#: 各视图的增量水位列。
WATERMARK_COLUMN: Dict[str, str] = {
    "v_ip_doc": "doc_time",
    "v_ip_order": "order_time",
    "v_lab_critical_result": "report_time",
}

#: DSN 形态：``oracle+oracledb://用户名@主机:1521/服务名`` 或 ``主机:1521/服务名``。
_DSN_RE = re.compile(
    r"^(?:(?P<scheme>[A-Za-z0-9+._-]+)://)?"
    r"(?:(?P<user>[^:@/]+)(?::(?P<password>[^@/]*))?@)?"
    r"(?P<host>[^:/?#]+)"
    r"(?::(?P<port>\d+))?"
    r"/(?P<service>[^/?#]+)"
)

#: Oracle 错误码 → 院内可读的排查提示。
#: ``DPY-*`` 是 thin 模式驱动自己的一组码（连不上、认证失败等），
#: 院内网环境里 thin 模式用得更多，一并映射。
_ORACLE_HINTS: Tuple[Tuple[str, str], ...] = (
    ("ORA-01031", "只读账号没有该对象的权限，请让信息科给该账号授权"),
    ("ORA-00942", "视图不存在或不可访问，可能被改名或未给账号授权"),
    ("ORA-00904", "视图的列被改名或不存在，请核对院内视图规范"),
    ("ORA-01017", "账号或密码无效"),
    ("ORA-28000", "账号已锁定或已过期"),
    ("ORA-28001", "密码已过期，需重置"),
    ("ORA-12154", "连不上数据库服务，请检查院内网与监听状态"),
    ("ORA-12514", "监听器里没有这个服务名"),
    ("ORA-12541", "目标主机上没有数据库监听器"),
    ("DPY-6005", "连不上数据库服务，请检查院内网与监听状态"),
    ("DPY-6003", "与数据库握手失败，可能是网络中断或服务端异常"),
    ("DPY-7002", "与数据库的连接被意外中断，请检查网络"),
    ("DPY-4010", "账号或口令无效"),
    ("DPY-3002", "该连接配置不被 thin 模式支持"),
)

#: 连接工厂签名：``(dsn, user, password) -> connection``。
ConnectionFactory = Callable[[str, str, str], Any]


@dataclass
class VisitRow:
    """住院根实体的一行（来自 ``v_ip_visit``）。"""

    visit_no: str
    dept_code: str
    in_time: str
    out_time: str
    in_dept: str
    status: str

    def as_dict(self) -> Dict[str, str]:
        """转成字典（落 ``visits`` 表与页面住院列表用）。"""
        return {
            "visit_no": self.visit_no,
            "dept_code": self.dept_code,
            "in_time": self.in_time,
            "out_time": self.out_time,
            "in_dept": self.in_dept,
            "status": self.status,
        }


def parse_dsn(dsn: str) -> Dict[str, str]:
    """把 DSN 拆成连接参数。

    Args:
        dsn: ``oracle+oracledb://用户名@主机:1521/服务名`` 或 ``主机:1521/服务名``。

    Returns:
        ``{"scheme", "user", "host", "port", "service"}``。DSN 里内嵌的口令
        **不采用**——口令一律从 ``$HIS_DB_PASSWORD`` 读。

    Raises:
        AdapterError: DSN 形态不认识。
    """
    match = _DSN_RE.match((dsn or "").strip())
    if match is None:
        raise AdapterError(
            SOURCE,
            f"无法解析 HIS_DB_DSN：{dsn!r}，应形如 "
            "oracle+oracledb://用户名@主机:1521/服务名",
            "DSN 解析失败",
        )
    parts = match.groupdict()
    return {
        "scheme": parts.get("scheme") or "oracle+oracledb",
        "user": parts.get("user") or "",
        "host": parts.get("host") or "",
        "port": parts.get("port") or "1521",
        "service": parts.get("service") or "",
    }


def oracle_error_code(error: Exception) -> str:
    """从异常里取 Oracle 错误码；取不到返回空串。

    服务端错误码（``ORA-01031``）挂在异常的 ``code`` 属性上；thin 模式驱动的
    一组码（``DPY-6005``）只出现在消息里，两处都找。
    """
    code = getattr(error, "code", None)
    if isinstance(code, str) and code:
        return code
    match = re.search(r"(?:ORA-\d{5}|DPY-\d{4})", str(error))
    return match.group(0) if match else ""


def translate_db_error(error: Exception, view: str = "") -> AdapterError:
    """把驱动异常翻译成院内可读的错误。

    Args:
        error: 驱动抛出的原始异常。
        view: 出错的视图名（连接级错误可为空）。

    Returns:
        :class:`~csqc.ingest.base.AdapterError`，消息里带错误码与排查方向。
    """
    if isinstance(error, AdapterError):
        return error
    code = oracle_error_code(error)
    where = f"视图 {view} " if view else ""
    for prefix, hint in _ORACLE_HINTS:
        if code.startswith(prefix):
            return AdapterError(SOURCE, f"{where}{hint}", f"{code} {error}".strip())
    if isinstance(error, UnicodeDecodeError):
        return AdapterError(
            SOURCE,
            f"{where}返回的字符集不是 UTF-8，无法安全解码"
            "（请让信息科把会话字符集改成 AL32UTF8）",
            str(error),
        )
    return AdapterError(
        SOURCE,
        f"查询只读视图失败{f'（{view}）' if view else ''}",
        f"{code} {error}".strip(),
    )


def default_connection_factory(dsn: str, user: str, password: str) -> Any:
    """用 Oracle 官方驱动连只读视图。

    Args:
        dsn: ``$HIS_DB_DSN``。
        user: ``$HIS_DB_USER``。
        password: ``$HIS_DB_PASSWORD``。

    Returns:
        数据库连接对象。

    Raises:
        AdapterError: 驱动未安装、DSN 不可解析或连不上。
    """
    try:
        import oracledb
    except ImportError as error:  # pragma: no cover - 环境缺驱动时才走
        raise AdapterError(
            SOURCE,
            "未安装 Oracle 驱动 oracledb，无法连接 HIS 只读视图",
            "pip install oracledb",
        ) from error

    parts = parse_dsn(dsn)
    target = f"{parts['host']}:{parts['port']}/{parts['service']}"
    try:
        return oracledb.connect(user=user, password=password, dsn=target)
    except Exception as error:
        translated = translate_db_error(error)
        raise AdapterError(
            SOURCE,
            f"{translated.message}（目标 {target}）",
            translated.detail,
        ) from error


def _select_sql(view: str, watermark: str = "") -> str:
    """拼取数 SQL。

    有水位时按水位增量取；没有水位时全量取一次（``WHERE doc_time > ''``
    在 Oracle 里会当成无效日期，必须省掉）。
    """
    columns = ", ".join(VIEW_COLUMNS[view])
    watermark_column = WATERMARK_COLUMN.get(view)
    if watermark_column is None:
        return f"SELECT {columns} FROM {view}"
    if not watermark:
        return f"SELECT {columns} FROM {view} ORDER BY {watermark_column}"
    return (
        f"SELECT {columns} FROM {view} "
        f"WHERE {watermark_column} > :wm ORDER BY {watermark_column}"
    )


def _close_quietly(resource: Any) -> None:
    """关连接 / 游标，失败不抛（清理路径不该盖掉真正的错误）。"""
    if resource is None:
        return
    try:
        resource.close()
    except Exception:  # pragma: no cover - 清理路径
        pass


class DbViewAdapter(BaseAdapter):
    """HIS / EMR Oracle 只读视图适配器。

    只读：连接账号只对四张视图有 SELECT 权限，本模块没有任何写库路径。

    取数失败不抛给调用方，而是回退到上次成功快照并标陈旧（见
    :class:`~csqc.ingest.base.BaseAdapter`）。要区分「取数失败」与
    「查了没问题」，看 :attr:`AdapterResult.status`。
    """

    source_name = SOURCE

    def __init__(
        self,
        dsn: str,
        user: str,
        password: str,
        table: RuleTable,
        *,
        connection_factory: Optional[ConnectionFactory] = None,
        store=None,
    ) -> None:
        """Args:
        dsn: ``$HIS_DB_DSN``。
        user: ``$HIS_DB_USER``。
        password: ``$HIS_DB_PASSWORD``。
        table: 条款表。
        connection_factory: 连接工厂；缺省用 Oracle 驱动。测试注入本地替身。
        store: 快照存储。
        """
        super().__init__(store=store)
        self.dsn = dsn
        self.user = user
        self.password = password
        self.table = table
        self.connection_factory: ConnectionFactory = (
            connection_factory or default_connection_factory
        )

    @classmethod
    def from_env(
        cls,
        table: RuleTable,
        store=None,
        env: Optional[Mapping[str, str]] = None,
    ) -> "DbViewAdapter":
        """按环境变量装配适配器。

        Raises:
            AdapterError: 凭据缺失（列出缺哪一项）。
        """
        source: Mapping[str, str] = env if env is not None else os.environ
        values = {
            "HIS_DB_DSN": str(source.get("HIS_DB_DSN", "")).strip(),
            "HIS_DB_USER": str(source.get("HIS_DB_USER", "")).strip(),
            "HIS_DB_PASSWORD": str(source.get("HIS_DB_PASSWORD", "")),
        }
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise AdapterError(
                SOURCE,
                "HIS 只读视图凭据缺失：" + "、".join(missing)
                + "（凭据只从环境变量读，不写进代码）",
            )
        return cls(
            values["HIS_DB_DSN"],
            values["HIS_DB_USER"],
            values["HIS_DB_PASSWORD"],
            table,
            store=store,
        )

    # —— 取数主体 ——

    def _load(self) -> AdapterResult:
        """连库取四张视图。"""
        stats = IngestStats()
        watermark = self.watermark()

        try:
            connection = self.connection_factory(self.dsn, self.user, self.password)
        except AdapterError:
            raise
        except Exception as error:
            raise translate_db_error(error) from error

        try:
            visits = self._read_visits(connection, stats)
            events, new_watermark = self._read_events(connection, stats, watermark)
        finally:
            _close_quietly(connection)

        self._watermark.update(new_watermark)
        return AdapterResult(
            source=self.source_name,
            events=events,
            stats=stats,
            status=STATUS_OK,
            meta={"visits": [item.as_dict() for item in visits]},
        )

    def _query(
        self,
        connection: Any,
        view: str,
        watermark: str = "",
    ) -> List[Tuple[Any, ...]]:
        """执行一次查询并取回全部行。"""
        params: Dict[str, Any] = {}
        if watermark:
            params["wm"] = datetime.fromisoformat(watermark)
        sql = _select_sql(view, watermark)
        cursor = connection.cursor()
        try:
            cursor.execute(sql, params)
            rows = cursor.fetchall()
        except AdapterError:
            raise
        except Exception as error:
            raise translate_db_error(error, view=view) from error
        finally:
            _close_quietly(cursor)
        return list(rows)

    def _row_to_dict(
        self,
        view: str,
        row: Sequence[Any],
    ) -> Dict[str, Any]:
        """把一行按视图固定列顺序转成字典。

        Raises:
            AdapterError: 列数与视图规范不符（视图被改过）。
        """
        columns = VIEW_COLUMNS[view]
        if len(row) != len(columns):
            raise AdapterError(
                SOURCE,
                f"视图 {view} 的列数与院内视图规范不符"
                f"（预期 {len(columns)} 列，实际 {len(row)} 列），视图可能被改过",
                f"列序应为：{', '.join(columns)}",
            )
        return {name: self._decode(value) for name, value in zip(columns, row)}

    @staticmethod
    def _decode(value: Any) -> Any:
        """解码字节列；非 UTF-8 字节直接判失败，不做猜解码。"""
        if isinstance(value, (bytes, bytearray)):
            try:
                return bytes(value).decode("utf-8")
            except UnicodeDecodeError as error:
                raise AdapterError(
                    SOURCE,
                    "视图返回的字符集不是 UTF-8，无法安全解码"
                    "（请让信息科把会话字符集改成 AL32UTF8）",
                    str(error),
                ) from error
        return value

    def _read_visits(
        self,
        connection: Any,
        stats: IngestStats,
    ) -> List[VisitRow]:
        """读住院根实体。"""
        rows = self._query(connection, "v_ip_visit")
        visits: List[VisitRow] = []
        for row in rows:
            values = self._row_to_dict("v_ip_visit", row)
            visit_no = normalize_visit_no(values["visit_no"])
            if not visit_no:
                stats.dirty_rows += 1
                stats.skipped_rows.append("v_ip_visit：住院号为空")
                continue
            visits.append(
                VisitRow(
                    visit_no=visit_no,
                    dept_code=str(values["dept_code"] or ""),
                    in_time=str(values["in_time"] or ""),
                    out_time=str(values["out_time"] or ""),
                    in_dept=str(values["in_dept"] or ""),
                    status=str(values["status"] or ""),
                )
            )
        return visits

    def _read_events(
        self,
        connection: Any,
        stats: IngestStats,
        watermark: Mapping[str, str],
    ) -> Tuple[List[VisitDocEvent], Dict[str, str]]:
        """读文书、医嘱与危急值，产出内部事件与新的增量水位。"""
        events: List[VisitDocEvent] = []
        seen: set = set()
        new_watermark: Dict[str, str] = {}

        def add(event: VisitDocEvent) -> None:
            key = (event.visit_no, event.node_kind, event.doc_id)
            if key in seen:
                stats.duplicate_events += 1
                return
            seen.add(key)
            events.append(event)

        # —— 文书 ——
        doc_rows = self._query(
            connection, "v_ip_doc", watermark.get("v_ip_doc", "")
        )
        latest_doc_time = ""
        for row in doc_rows:
            values = self._row_to_dict("v_ip_doc", row)
            doc_id = str(values["doc_id"] or "").strip()
            visit_no = normalize_visit_no(values["visit_no"])
            doc_time = parse_event_time(values["doc_time"])
            # 水位按**视图返回的全部行**推进，与归位结果无关：
            # 否则归不上位的文书会被反复拉取。
            if doc_time is not None:
                stamp = doc_time.strftime("%Y-%m-%d %H:%M:%S")
                if stamp > latest_doc_time:
                    latest_doc_time = stamp
            if not doc_id or not visit_no or doc_time is None:
                stats.dirty_rows += 1
                stats.missing_time += 1 if doc_time is None else 0
                stats.skipped_rows.append(
                    f"db_view:v_ip_doc#{doc_id or '（空）'}：住院号或文书时间缺失"
                )
                continue

            node_kind, _basis = place_event(
                self.table,
                template_code=str(values["template_code"] or ""),
                doc_type=str(values["doc_type"] or ""),
            )
            if node_kind is None:
                stats.unplaced_events += 1
                stats.skipped_rows.append(
                    f"db_view:v_ip_doc#{doc_id}：文书类型「{values['doc_type']}」"
                    f"模板码「{values['template_code']}」归不上制度节点"
                )
                continue

            title = str(values["title"] or "")
            doc_type = str(values["doc_type"] or "")
            add(
                VisitDocEvent(
                    visit_no=visit_no,
                    doc_id=doc_id,
                    node_kind=node_kind,
                    event_time=doc_time,
                    staff_code=str(values["staff_code"] or "").strip(),
                    template_code=str(values["template_code"] or "").strip(),
                    amend_flag=("补记" in title) or ("补记" in doc_type),
                    source_ref=f"db_view:v_ip_doc#{doc_id}",
                )
            )
            if doc_time.strftime("%Y-%m-%d %H:%M:%S") > latest_doc_time:
                latest_doc_time = doc_time.strftime("%Y-%m-%d %H:%M:%S")
        if latest_doc_time:
            new_watermark["v_ip_doc"] = latest_doc_time

        # —— 医嘱 ——
        order_rows = self._query(
            connection, "v_ip_order", watermark.get("v_ip_order", "")
        )
        latest_order_time = ""
        for row in order_rows:
            values = self._row_to_dict("v_ip_order", row)
            order_no = str(values["order_no"] or "").strip()
            visit_no = normalize_visit_no(values["visit_no"])
            order_time = parse_event_time(values["order_time"])
            if order_time is not None:
                stamp = order_time.strftime("%Y-%m-%d %H:%M:%S")
                if stamp > latest_order_time:
                    latest_order_time = stamp
            if not order_no or not visit_no or order_time is None:
                stats.dirty_rows += 1
                stats.missing_time += 1 if order_time is None else 0
                stats.skipped_rows.append(
                    f"db_view:v_ip_order#{order_no or '（空）'}：住院号或开单时间缺失"
                )
                continue

            node_kind, _basis = place_event(
                self.table, doc_type=str(values["order_type"] or "")
            )
            if node_kind is None:
                stats.unplaced_events += 1
                stats.skipped_rows.append(
                    f"db_view:v_ip_order#{order_no}：医嘱类型「{values['order_type']}」"
                    "归不上制度节点"
                )
                continue

            add(
                VisitDocEvent(
                    visit_no=visit_no,
                    doc_id=order_no,
                    node_kind=node_kind,
                    event_time=order_time,
                    staff_code=str(values["surgeon_code"] or "").strip(),
                    template_code="",
                    amend_flag=False,
                    source_ref=f"db_view:v_ip_order#{order_no}",
                )
            )
        if latest_order_time:
            new_watermark["v_ip_order"] = latest_order_time

        # —— 危急值：一行拆三条事件（报出 / 接收 / 处置）——
        critical_rows = self._query(
            connection,
            "v_lab_critical_result",
            watermark.get("v_lab_critical_result", ""),
        )
        latest_report_time = ""
        for row in critical_rows:
            values = self._row_to_dict("v_lab_critical_result", row)
            lab_id = str(values["lab_result_id"] or "").strip()
            visit_no = normalize_visit_no(values["visit_no"])
            report_moment = parse_event_time(values["report_time"])
            if report_moment is not None:
                stamp = report_moment.strftime("%Y-%m-%d %H:%M:%S")
                if stamp > latest_report_time:
                    latest_report_time = stamp
            if not lab_id or not visit_no:
                stats.dirty_rows += 1
                stats.skipped_rows.append(
                    f"db_view:v_lab_critical_result#{lab_id or '（空）'}：住院号缺失"
                )
                continue

            for suffix, node_kind, column, staff in (
                ("report", "critical_value_report", "report_time", "check_staff"),
                ("receive", "critical_value_receive", "receive_time", "receive_staff"),
                ("handle", "critical_value_handle", "handle_time", ""),
            ):
                moment = parse_event_time(values[column])
                if moment is None:
                    stats.missing_time += 1
                    stats.skipped_rows.append(
                        f"db_view:v_lab_critical_result#{lab_id}：{column} 缺失"
                    )
                    continue
                add(
                    VisitDocEvent(
                        visit_no=visit_no,
                        doc_id=f"{lab_id}-{suffix}",
                        node_kind=node_kind,
                        event_time=moment,
                        staff_code=str(values.get(staff, "") or "").strip(),
                        template_code="",
                        amend_flag=False,
                        source_ref=(
                            f"db_view:v_lab_critical_result#{lab_id}#{suffix}"
                            f"（时间列 {column}）"
                        ),
                    )
                )
        if latest_report_time:
            new_watermark["v_lab_critical_result"] = latest_report_time

        return events, new_watermark


__all__ = [
    "ConnectionFactory",
    "DbViewAdapter",
    "SOURCE",
    "VIEW_COLUMNS",
    "VisitRow",
    "WATERMARK_COLUMN",
    "default_connection_factory",
    "oracle_error_code",
    "parse_dsn",
    "translate_db_error",
]
