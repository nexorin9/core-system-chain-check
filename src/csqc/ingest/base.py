"""取数适配层的公共契约。

三条入站（批次 xlsx 文件投递 / HIS 只读视图 / MDM 主数据接口）产出的是
**同一个内部结构** :class:`~csqc.models.VisitDocEvent`，字段固定八个：

``visit_no / doc_id / node_kind / event_time / staff_code / template_code /
amend_flag / source_ref``

判定内核只认这个结构，不认来源。**任何新增字段都必须同步三条适配层**，
否则三路一致性测试会失败——这是取数层唯一的硬纪律。

本模块放三样东西：

* :class:`IngestStats` —— 一次取数的统计。脏数据**不静默丢弃**，一律计数上报；
* :class:`AdapterResult` —— 一次取数的结果，带**源状态**（正常 / 陈旧 / 失败）；
* :class:`BaseAdapter` —— 适配器模板方法：成功则落快照，失败则回退到上次
  成功快照并标 ``stale_since``，让「取数失败」与「未违规」在页面上分开显示。

另外提供 :func:`place_event`——文书归位的**最小**实现（模板码优先、
文书类型名兜底）。归不上就返回 ``None`` 并由调用方计数上报，**不猜**。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple

import yaml

from ..models import VisitDocEvent
from ..rules.placement_map import PlacementMapError, default_placement_map
from ..rules.schema import RuleTable
from .snapshot import Snapshot, SnapshotStore

#: 三条入站适配层共同产出的内部结构字段（顺序即契约）。
EVENT_FIELDS: Tuple[str, ...] = (
    "visit_no",
    "doc_id",
    "node_kind",
    "event_time",
    "staff_code",
    "template_code",
    "amend_flag",
    "source_ref",
)

#: 取数源状态。
STATUS_OK = "ok"
STATUS_STALE = "stale"
STATUS_FAILED = "failed"
#: 取数源状态：未配置凭据（该通道本轮不参与取数）。
STATUS_UNCONFIGURED = "unconfigured"

#: 院内文书模板码 → 制度节点类型的最小映射（**内置兜底表**）。
#:
#: 只读视图同时带 ``template_code`` 与中文 ``doc_type``；模板码比类型名稳定，
#: 因此归位时模板码优先，类型名（含同义别名）兜底。
#:
#: 正式真源是归位映射表 ``csqc/rules/placement_map.yaml``（质控科维护），
#: 这份内置表只在映射表不可读时兜底，两表共有部分由
#: ``tests/test_placement_map.py`` 的一致性断言守着。
_FALLBACK_TEMPLATE_CODE_NODE_MAP: Mapping[str, str] = {
    "PREOP_DISCUSS": "preop_discussion",
    "PREOP_DISCUSSION": "preop_discussion",
    "OPR_ORDER": "surgery_order",
    "SURGERY_ORDER": "surgery_order",
    "INFORMED_CONSENT": "informed_consent",
    "OPR_RECORD": "surgery_record",
    "CONSULT_REQ": "consult_request",
    "CONSULT_REC": "consult_record",
    "WARD_ROUND": "ward_round",
    "SURGEON_ROUND": "surgeon_ward_round",
    "CRITICAL_REPORT": "critical_value_report",
    "CRITICAL_CHECK": "critical_value_check",
    "CRITICAL_NOTIFY": "critical_value_notify",
    "HANDOVER": "handover_record",
    "BEDSIDE_HANDOVER": "bedside_handover",
    "RESCUE_REC": "rescue_record",
    "DEATH_DISCUSSION": "death_case_discussion",
}


def _load_template_code_map() -> Mapping[str, str]:
    """从归位映射表读模板码 → 制度节点；读不到时退回内置兜底表。

    归位映射表随包分发，正常不会读不到；真读不到时用内置表继续跑，
    免得整条取数链路因为一个附属文件停摆（一致性断言会把这个偏差报出来）。
    """
    try:
        placement_map = default_placement_map()
    except (FileNotFoundError, PlacementMapError, yaml.YAMLError):
        return dict(_FALLBACK_TEMPLATE_CODE_NODE_MAP)
    return {
        code: entry.node_kind for code, entry in placement_map.template_codes.items()
    }


#: 院内文书模板码 → 制度节点类型。
#:
#: 真源是归位映射表（质控科维护），本常量由它派生，供三路一致性比较时把
#: 不同通道的模板码写法归一到同一节点。
TEMPLATE_CODE_NODE_MAP: Mapping[str, str] = _load_template_code_map()


def _canonical_template_codes() -> Dict[str, str]:
    """制度节点 → 规范模板码。

    同一节点取登记顺序上的第一个模板码（确定性，不随运行变化）。
    """
    mapping: Dict[str, str] = {}
    for code, kind in TEMPLATE_CODE_NODE_MAP.items():
        mapping.setdefault(kind, code)
    return mapping


#: 制度节点 → 规范模板码（三路一致性比较用）。
#:
#: 三条通道给同一份事实时模板码写法不同：投递表不带模板码，只读视图带
#: ``PREOP_DISCUSS``。比较时归一到节点对应的**规范模板码**，比的才是
#: 「这份文书属于哪个制度节点」，不是「哪个系统给的名字」。
CANONICAL_TEMPLATE_CODE: Mapping[str, str] = _canonical_template_codes()


def source_status_message(
    source: str,
    status: str,
    *,
    stale_since: Optional[datetime] = None,
    stale_since_text: str = "",
    event_count: int = 0,
    reason: str = "",
) -> str:
    """数据源状态 → 页面摘要条上的那一句话。

    **全站只有这一份文案**：取数层降级时写它，判定 worker 登记源状态时
    也写它。两处各写一份的话，改了一处另一处就变成两套说法，现场看到的
    文案和页面上的对不上。

    取数失败与「没有违规」是两回事，这句话就是把两者分开的那一句：
    「数据源 X 自 09:12 起不可用，已按最后快照显示」。

    陈旧状态下**失败原因会跟在后面**（「…已按最后快照显示｜视图 v_ip_doc
    的列被改名…」）：现场要知道找谁——是信息科改视图，还是换令牌。
    调用方已经写了同一句时只去掉重复的前缀，原因不丢。

    Args:
        source: 源名。
        status: 状态，取 :data:`STATUS_OK` / :data:`STATUS_STALE` /
            :data:`STATUS_FAILED` / :data:`STATUS_UNCONFIGURED` 之一。
        stale_since: 从这一刻起不可用（时间对象形态）。
        stale_since_text: 从这一刻起不可用（``HH:MM`` 文本形态）。
        event_count: 最近一次取到的条数。
        reason: 补充说明（失败原因、批次读入详情等）。

    Returns:
        给页面顶部摘要条显示的一句话。
    """
    detail = (reason or "").strip()

    if status == STATUS_STALE:
        since = stale_since_text.strip()
        if not since and stale_since is not None:
            since = stale_since.strftime("%H:%M")
        if since:
            text = f"数据源 {source} 自 {since} 起不可用，已按最后快照显示"
        else:
            text = f"数据源 {source} 不可用，已按最后快照显示"
        if detail:
            if text in detail:
                # 调用方已经写了同一句（后面还带着失败原因，如 ORA-00904、
                # HTTP 401）：只把重复的前缀去掉，**原因要留着**——
                # 现场要知道找谁（信息科改视图？还是换令牌？）。
                remainder = detail.split(text, 1)[1].lstrip("｜").strip()
                if remainder:
                    text = f"{text}｜{remainder}"
            elif "已按最后快照显示" not in detail:
                # 调用方若已经写了同一句（如取数层降级文案），不再重复拼一遍。
                text = f"{text}｜{detail}"
        return text

    if status == STATUS_FAILED:
        # 调用方若已经写了完整那句（如取数层降级文案），原样保留。
        if detail.startswith(f"数据源 {source} 不可用"):
            return detail
        return f"数据源 {source} 不可用：{detail or '未知原因'}"

    if status == STATUS_OK:
        text = f"数据源 {source} 正常"
        if event_count:
            text += f"，本次取到事件 {event_count} 条"
        if detail:
            text += f"｜{detail}"
        return text

    # 未配置凭据：这句话要点名缺哪个环境变量，所以原样保留调用方的说法。
    return detail or f"数据源 {source} 未配置凭据，本轮不参与取数"


class AdapterError(RuntimeError):
    """取数失败。

    取数失败**不是**「没查出错」，也不是「没违规」：它是一条独立的状态，
    页面必须与判定结论分开显示。因此这里统一用一种异常类型，消息写成人能
    直接照着排查的话。

    Attributes:
        source: 取数源标识，如 ``batch_xlsx`` / ``his_db_view``。
        message: 可读的失败原因。
        detail: 补充信息（错误码、视图名等）。
    """

    def __init__(self, source: str, message: str, detail: str = "") -> None:
        self.source = source
        self.message = message
        self.detail = detail
        text = f"[{source}] {message}"
        if detail:
            text = f"{text}（{detail}）"
        super().__init__(text)


@dataclass
class IngestStats:
    """一次取数的统计。

    脏数据不静默丢弃，一律计数上报：脏行跳过了几条、合并单元格补齐了几格、
    尾随空列剔除了几列、事件归不上位有几条——都进这个结构。
    """

    files: int = 0
    rows_read: int = 0
    dirty_rows: int = 0
    missing_time: int = 0
    unknown_event_types: int = 0
    merged_fill_cells: int = 0
    trailing_empty_columns: int = 0
    duplicate_events: int = 0
    unplaced_events: int = 0
    skipped_rows: List[str] = field(default_factory=list)

    def merge(self, other: "IngestStats") -> None:
        """把另一次取数的统计并进来（多文件投递时用）。"""
        self.files += other.files
        self.rows_read += other.rows_read
        self.dirty_rows += other.dirty_rows
        self.missing_time += other.missing_time
        self.unknown_event_types += other.unknown_event_types
        self.merged_fill_cells += other.merged_fill_cells
        self.trailing_empty_columns += other.trailing_empty_columns
        self.duplicate_events += other.duplicate_events
        self.unplaced_events += other.unplaced_events
        self.skipped_rows.extend(other.skipped_rows)


@dataclass
class AdapterResult:
    """一次取数的结果。

    Attributes:
        source: 取数源标识。
        events: 内部结构事件列表。
        stats: 脏数据与跳过计数。
        status: 源状态，取 :data:`STATUS_OK` / :data:`STATUS_STALE` /
            :data:`STATUS_FAILED`。
        stale_since: 数据源从这一刻起不可用（只有陈旧状态有值）。
        last_success_at: 上次**取数成功**的时间；降级时取快照的抓取时间。
        errors: 可读的失败原因列表。
        meta: 适配层自带的附加产物（如住院根实体列表）。
    """

    source: str
    events: List[VisitDocEvent] = field(default_factory=list)
    stats: IngestStats = field(default_factory=IngestStats)
    status: str = STATUS_OK
    stale_since: Optional[datetime] = None
    last_success_at: str = ""
    errors: List[str] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_ok(self) -> bool:
        """是否为正常取数（无陈旧、无失败）。"""
        return self.status == STATUS_OK

    @property
    def is_stale(self) -> bool:
        """是否为陈旧数据（按最后一次成功快照显示）。"""
        return self.status == STATUS_STALE

    @property
    def is_failed(self) -> bool:
        """是否为取数失败（没有任何可用数据）。"""
        return self.status == STATUS_FAILED

    def summary(self) -> str:
        """给页面顶部的运行摘要条用的一行话。

        文案在 :func:`source_status_message` 里，判定 worker 登记源状态时
        用的是同一份，两处不会各说一套。

        **失败原因跟着走**：陈旧或失败时把第一条错误带上（视图列被改名？
        令牌失效？），现场才知道该找谁。
        """
        reason = self.errors[0] if self.errors else ""
        if self.is_failed and not reason:
            reason = "未知原因"
        return source_status_message(
            self.source,
            self.status,
            stale_since=self.stale_since,
            event_count=len(self.events),
            reason=reason,
        )


def place_event(
    table: RuleTable,
    *,
    template_code: str = "",
    doc_type: str = "",
) -> Tuple[Optional[str], str]:
    """把一条文书归位到制度节点。

    模板码优先，其次文书类型名。两条线索都取自**归位映射表**
    （``csqc/rules/placement_map.yaml``，质控科维护），取数层只做「逐字
    命中」的最小归位：候选不唯一时不猜（交回 ``None``），由图层的归位引擎
    记录候选集并拒判。

    Args:
        table: 条款表。
        template_code: 院内文书模板码。
        doc_type: 文书类型名。

    Returns:
        ``(节点类型, 归位依据)``；归不上位时节点类型为 ``None``，依据为空串。
        调用方须据此计数上报，**不猜、不静默丢弃**。
    """
    code = (template_code or "").strip().upper()
    if code:
        node_kind = TEMPLATE_CODE_NODE_MAP.get(code)
        if node_kind and table.node(node_kind) is not None:
            return node_kind, f"模板码 {template_code}"

    label = (doc_type or "").strip()
    if label:
        entry = default_placement_map().title_entry_by_exact(label)
        if entry is not None and table.node(entry.node_kind) is not None:
            return entry.node_kind, f"文书类型 {label}"
        node = table.node_by_label(label) or table.node_by_alias(label)
        if node is not None:
            return node.node_kind, f"文书类型 {label}"

    return None, ""


def assert_event_contract(events: List[VisitDocEvent]) -> None:
    """断言一批事件符合内部结构契约。

    三条适配层共用这一个契约：字段名与顺序必须与 :data:`EVENT_FIELDS` 一致，
    且每条事件的字段集合不多不少。

    Raises:
        AssertionError: 字段集合与契约不一致。
    """
    expected = set(EVENT_FIELDS)
    for index, event in enumerate(events):
        actual = {field.name for field in event.__dataclass_fields__.values()}
        if actual != expected:
            raise AssertionError(
                f"第 {index + 1} 条事件字段与内部结构契约不一致："
                f"多出 {sorted(actual - expected)}，缺少 {sorted(expected - actual)}"
            )


def canonical_fact(event: VisitDocEvent) -> Dict[str, Any]:
    """把一条事件归一成可跨通道比较的「事实」。

    比的是同一份事实的**语义**，不是各通道的写法：

    * ``visit_no`` 已去补零（归一化层做）；
    * ``template_code`` 归一到该制度节点的规范模板码（见
      :data:`CANONICAL_TEMPLATE_CODE`）；
    * ``staff_code`` 取**绑定后**的 HIS 工号（绑定由 MDM 主数据适配层做，
      投递表写主键、只读视图写工号，绑完才能比）；
    * ``source_ref`` **不参与比较**——它按设计就带通道信息
      （``batch_xlsx:…`` / ``db_view:…`` / ``mdm_api:…``），各路不同才对。

    Args:
        event: 一条事件。

    Returns:
        七个字段的字典。
    """
    return {
        "visit_no": event.visit_no,
        "doc_id": event.doc_id,
        "node_kind": event.node_kind,
        "event_time": event.event_time.strftime("%Y-%m-%d %H:%M:%S"),
        "staff_code": event.staff_code,
        "template_code": CANONICAL_TEMPLATE_CODE.get(event.node_kind, ""),
        "amend_flag": bool(event.amend_flag),
    }


def canonical_facts(events: List[VisitDocEvent]) -> List[Dict[str, Any]]:
    """一批事件的归一事实列表（按文书号排序，便于逐字段比较）。"""
    facts = [canonical_fact(event) for event in events]
    return sorted(facts, key=lambda item: (item["doc_id"], item["node_kind"]))


class BaseAdapter:
    """适配器模板方法基类。

    子类只需实现 :meth:`_load`：真正去把数据取回来。取数成功则落快照；
    取数失败则回退到上次成功快照并标 ``stale_since``，让页面能显示
    「数据源 X 自 HH:MM 起不可用，已按最后快照显示」。

    失败**不吞掉**：错误消息进 :attr:`AdapterResult.errors`，源状态置为
    ``stale``（有快照）或 ``failed``（无快照）。判定内核拿到的永远是事件，
    但页面能分清「没数据」与「查了没问题」。
    """

    #: 取数源标识，子类覆盖。
    source_name: str = "base"

    #: 是否落快照。文件投递形态每次都重读，不需要快照。
    persist_snapshot: bool = True

    def __init__(self, store: Optional[SnapshotStore] = None) -> None:
        """Args:
        store: 快照存储；缺省不落快照（失败时直接报 failed）。
        """
        self.store = store
        self._watermark: Dict[str, str] = {}
        self._watermark_loaded = False

    # —— 子类实现 ——

    def _load(self) -> AdapterResult:
        """真正取数。子类必须覆盖。"""
        raise NotImplementedError("适配器必须实现 _load()")

    # —— 模板方法 ——

    def fetch(self) -> AdapterResult:
        """取一次数。

        Returns:
            :class:`AdapterResult`。取数失败时按上次成功快照降级，
            状态为 ``stale`` 或 ``failed``，错误消息在 ``errors`` 里。
        """
        try:
            result = self._load()
        except AdapterError as error:
            return self._degrade(error)
        result.source = self.source_name
        result.status = STATUS_OK
        result.stale_since = None
        result.last_success_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._persist(result)
        return result

    def watermark(self) -> Dict[str, str]:
        """当前增量水位（视图 → 上次取到的最大时间）。"""
        if not self._watermark_loaded:
            self._watermark_loaded = True
            snapshot = self._load_snapshot()
            if snapshot is not None:
                self._watermark = dict(snapshot.watermark)
        return dict(self._watermark)

    # —— 内部 ——

    def _load_snapshot(self) -> Optional[Snapshot]:
        if self.store is None:
            return None
        return self.store.load(self.source_name)

    def _persist(self, result: AdapterResult) -> None:
        """把本次成功取数落成快照。"""
        if not self.persist_snapshot or self.store is None:
            return
        self.store.save(
            Snapshot(
                source=self.source_name,
                events=list(result.events),
                watermark=self.watermark(),
                fetched_at=datetime.now(),
            )
        )

    def _degrade(self, error: AdapterError) -> AdapterResult:
        """取数失败后的降级：回退到上次成功快照并标陈旧起点。"""
        stats = IngestStats()
        snapshot = self._load_snapshot()
        if snapshot is None:
            return AdapterResult(
                source=self.source_name,
                events=[],
                stats=stats,
                status=STATUS_FAILED,
                errors=[str(error)],
            )

        stale_since = snapshot.stale_since or datetime.now()
        self.store.save(
            Snapshot(
                source=snapshot.source,
                events=list(snapshot.events),
                watermark=dict(snapshot.watermark),
                fetched_at=snapshot.fetched_at,
                stale_since=stale_since,
            )
        )
        return AdapterResult(
            source=self.source_name,
            events=list(snapshot.events),
            stats=stats,
            status=STATUS_STALE,
            stale_since=stale_since,
            # 上次取数成功的时间 = 快照的抓取时间；取数失败**不抹掉**它。
            last_success_at=snapshot.fetched_at.strftime("%Y-%m-%d %H:%M:%S"),
            errors=[str(error)],
        )
