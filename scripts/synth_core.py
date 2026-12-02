#!/usr/bin/env python3
"""合成住院病历数据集的生成核心。

真实院内数据本轮拿不到（HIS 库表与整改单系统未开放凭据），因此本模块
按「配置化生成器」的路子造一份**脱敏合成**住院病历数据集，用来验规模、
性能与鲁棒性。

三条纪律（与 ``tests/stress/README.md`` 一致）：

1. **合成产物只进** ``tests/stress/``，**不参与通过判定**。判定质量只认
   ``tests/gold/`` 的人工标注集。
2. **不得冒充真数据**：不含患者姓名、身份证、真实住院号。住院号一律写成
   ``<SYNTH_VISIT_xxxx>`` 占位；脏形态（补零尾、科学计数法尾）也只改占位
   里的数字部分，绝不让它长得像真住院号。
3. **同 seed 逐字节一致**：生成过程只用固定 seed 派生的随机数与固定基准
   时间，不碰 ``datetime.now()``，因此同 seed 重跑产物哈希不变。

字段口径对齐 HIS 只读视图四张表（``v_ip_visit`` / ``v_ip_doc`` /
``v_ip_order`` / ``v_lab_critical_result``）与批次 xlsx 的真实形态，
制度节点与模板码取自产品条款表（``src/csqc/rules/core_systems.yaml`` 指向的当前版本文件），
不在本模块里另抄一份节点清单。
"""

from __future__ import annotations

import hashlib
import random
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# 让脚本可以脱离安装直接跑：把 src 挂到 sys.path。
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from csqc.ingest.base import CANONICAL_TEMPLATE_CODE  # noqa: E402
from csqc.ingest.normalize import normalize_visit_no  # noqa: E402
from csqc.rules.schema import RuleTable  # noqa: E402

#: 住院号占位模板。数字位宽 4 位，与 ``<SYNTH_VISIT_0001>`` 一致。
VISIT_ID_TEMPLATE = "<SYNTH_VISIT_{:04d}>"

#: 住院号占位的任意写法（含脏形态：补零尾、科学计数法尾）。
VISIT_ID_RE = re.compile(r"^<SYNTH_VISIT_(.+)>$")

#: 合成住院号占位里绝不允许出现的形态检查用的正则（真住院号是纯数字）。
PLAIN_NUMERIC_RE = re.compile(r"^\d+$")

#: 抽查科室（院内科室名，不含患者信息）。
DEPARTMENTS: Tuple[str, ...] = (
    "骨科",
    "普外科",
    "神经外科",
    "心脏外科",
    "胸外科",
    "泌尿外科",
    "消化内科",
    "呼吸内科",
    "急诊医学科",
    "重症医学科",
)

#: 生成基准入院时间。所有时间由它推导，不读系统时钟。
BASE_IN_TIME = datetime(2026, 11, 2, 8, 0)

#: 书写人 / 开立人的合成工号。
STAFF_CODES: Tuple[str, ...] = tuple(f"STAFF-{index:04d}" for index in range(1, 61))

#: 非制度节点的文书（v_ip_doc 里什么都有，判定内核只认制度节点）。
FILLER_DOCS: Tuple[Tuple[str, str], ...] = (
    ("ADMISSION", "入院记录"),
    ("PROGRESS_FIRST", "首次病程记录"),
    ("OBSERVATION", "病情观察记录"),
    ("NURSING_RECORD", "护理记录"),
)

#: 合成住院的常见医嘱类型。
ORDER_TYPES: Tuple[str, ...] = (
    "检验医嘱",
    "检查医嘱",
    "治疗医嘱",
    "抗生素医嘱",
    "输血医嘱",
    "护理医嘱",
    "长期医嘱",
)

#: 四类必检的时序问题样本（任务要求的口径：每类 ≥40 例）。
INVERSION_TYPES: Tuple[str, ...] = (
    "preop_after_order",
    "consult_over_24h",
    "critical_missing_recheck",
    "ward_round_insufficient",
)

#: 倒挂样本类型 → 条款号（依据条款表）。
INVERSION_RULES: Dict[str, str] = {
    "preop_after_order": "R1",
    "consult_over_24h": "R5",
    "critical_missing_recheck": "R10",
    "ward_round_insufficient": "R7",
    "missing_preop_discussion": "R2",
    "critical_missing_notify": "R11",
    "rescue_over_6h": "R14",
    "death_discussion_over_7d": "R15",
}

#: 上下文字段缺失的口径：任务点名的四个字段。
CONTEXT_GAP_FIELDS: Tuple[str, ...] = (
    "emergency_surgery_flag",
    "consult_urgency",
    "surgery_grade",
    "critical_notify_source",
)


@dataclass
class SynthDoc:
    """一条文书事件（对齐 ``v_ip_doc`` 的列）。"""

    visit_no: str
    doc_id: str
    node_kind: str
    doc_type: str
    template_code: str
    doc_time: datetime
    staff_code: str
    amend_flag: bool
    title: str


@dataclass
class SynthOrder:
    """一条医嘱（对齐 ``v_ip_order`` 的列）。"""

    order_no: str
    visit_no: str
    order_time: datetime
    order_type: str
    surgeon_code: str
    consult_urgency: str = ""
    surgery_grade: str = ""


@dataclass
class SynthCritical:
    """一条危急值结果（对齐 ``v_lab_critical_result`` 的列）。"""

    lab_result_id: str
    visit_no: str
    report_time: datetime
    receive_time: datetime
    handle_time: Optional[datetime]
    check_staff: str
    receive_staff: str


@dataclass
class SynthVisit:
    """一次住院的根实体（对齐 ``v_ip_visit`` 的列）。"""

    visit_no: str
    seq: int
    dept_code: str
    in_time: datetime
    out_time: datetime
    in_dept: str
    status: str
    context: Dict[str, str] = field(default_factory=dict)


@dataclass
class SynthLabel:
    """一条已知的时序问题样本（压力集的真值标签）。"""

    visit_no: str
    inversion_type: str
    rule_code: str
    doc_id: str
    related_id: str
    detail: str


@dataclass
class SynthGap:
    """一条上下文字段缺失记录。"""

    visit_no: str
    field: str
    note: str


@dataclass
class Dataset:
    """一份合成数据集。"""

    visits: List[SynthVisit] = field(default_factory=list)
    docs: List[SynthDoc] = field(default_factory=list)
    orders: List[SynthOrder] = field(default_factory=list)
    criticals: List[SynthCritical] = field(default_factory=list)
    labels: List[SynthLabel] = field(default_factory=list)
    gaps: List[SynthGap] = field(default_factory=list)

    def counts(self) -> Dict[str, int]:
        """返回各产物的条数（写进脚本摘要与测试断言）。"""
        return {
            "visits": len(self.visits),
            "docs": len(self.docs),
            "orders": len(self.orders),
            "criticals": len(self.criticals),
            "labels": len(self.labels),
            "gaps": len(self.gaps),
        }


def canonical_visit_no(raw: object) -> str:
    """把住院号的各种写法归一成 ``<SYNTH_VISIT_xxxx>`` 占位。

    现场导出表里同一住院号有补零（``00001234``）与科学计数法
    （``1.234E+03``）两种写法。合成数据集把这两类脏形态放在占位的
    **数字尾部**，既复刻了「同一个号多种写法」的现象，又保证任何形态
    都不会长得像真住院号。

    Args:
        raw: 原始写法，如 ``<SYNTH_VISIT_00001234>``。

    Returns:
        归一后的占位；不是占位形态时原样返回（不猜、不改写）。
    """
    text = str(raw or "").strip()
    match = VISIT_ID_RE.match(text)
    if match is None:
        return text
    tail = normalize_visit_no(match.group(1))
    if not tail or not tail.isdigit():
        return text
    return VISIT_ID_TEMPLATE.format(int(tail))


def zero_padded_form(seq: int, width: int = 8) -> str:
    """补零形态的占位（导出工具补零）。"""
    return f"<SYNTH_VISIT_{seq:0{width}d}>"


def scientific_form(seq: int) -> str:
    """科学计数法形态的占位（导出工具把长号当数值存）。"""
    digits = str(seq)
    mantissa = digits[0]
    if len(digits) > 1:
        mantissa += "." + digits[1:].ljust(3, "0")[:3]
    return f"<SYNTH_VISIT_{mantissa}E+{len(digits) - 1:02d}>"


def _rng(seed: int, seq: int) -> random.Random:
    """按 (seed, 序号) 派生一个确定性随机源。

    用 SHA-256 派生整数种子而不是 ``hash()``：``hash()`` 带进程级随机盐，
    跨进程不稳定，会毁掉「同 seed 逐字节一致」。
    """
    digest = hashlib.sha256(f"{seed}:{seq}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _is_workday(moment: datetime) -> bool:
    """是否工作日（周一至周五）。

    生成器自带的粗口径工作日历，只用来决定「工作日查房 2 次 / 非工作日
    1 次」这类样本形态；产品侧的院内日历由条款表 ``rules/calendar.yaml``
    单独落地，不共用本函数。
    """
    return moment.weekday() < 5


class _VisitBuilder:
    """把一次住院的事件、医嘱、危急值与标签攒起来。"""

    def __init__(self, seq: int, seed: int, table: RuleTable) -> None:
        self.seq = seq
        self.rng = _rng(seed, seq)
        self.table = table
        self.visit_no = VISIT_ID_TEMPLATE.format(seq + 1)
        self.docs: List[SynthDoc] = []
        self.orders: List[SynthOrder] = []
        self.criticals: List[SynthCritical] = []
        self.labels: List[SynthLabel] = []
        self.gaps: List[SynthGap] = []
        self._doc_counter = 0
        self._order_counter = 0

    # —— 基础件 ——

    def _staff(self) -> str:
        """取一个合成工号。"""
        return self.rng.choice(STAFF_CODES)

    def add_doc(
        self,
        node_kind: str,
        when: datetime,
        *,
        staff_code: str = "",
        amend: bool = False,
        template_code: Optional[str] = None,
        doc_type: Optional[str] = None,
    ) -> str:
        """登记一条文书事件，返回文书号。

        Args:
            node_kind: 制度节点类型；非制度节点用 ``filler:<类型>``。
            when: 事件时间。
            staff_code: 书写人工号；空串表示「来源不明」（缺字段样本）。
            amend: 是否补记。
            template_code: 覆盖模板码（默认取条款表登记的规范模板码）。
            doc_type: 覆盖文书类型名（默认取节点标签）。
        """
        self._doc_counter += 1
        doc_id = f"DOC-{self.seq + 1:04d}-{self._doc_counter:03d}"
        node = self.table.node(node_kind)
        if node is not None:
            resolved_type = doc_type or node.label
            resolved_template = template_code or CANONICAL_TEMPLATE_CODE.get(node_kind, "")
        else:
            resolved_type = doc_type or node_kind
            resolved_template = template_code or ""
        self.docs.append(
            SynthDoc(
                visit_no=self.visit_no,
                doc_id=doc_id,
                node_kind=node_kind,
                doc_type=resolved_type,
                template_code=resolved_template,
                doc_time=when,
                staff_code=staff_code,
                amend_flag=amend,
                title=resolved_type,
            )
        )
        return doc_id

    def add_order(
        self,
        order_type: str,
        when: datetime,
        *,
        surgeon_code: str = "",
        consult_urgency: str = "",
        surgery_grade: str = "",
        order_no: str = "",
    ) -> str:
        """登记一条医嘱，返回医嘱号。"""
        self._order_counter += 1
        resolved_no = order_no or f"ORD-{self.seq + 1:04d}-{self._order_counter:03d}"
        self.orders.append(
            SynthOrder(
                order_no=resolved_no,
                visit_no=self.visit_no,
                order_time=when,
                order_type=order_type,
                surgeon_code=surgeon_code,
                consult_urgency=consult_urgency,
                surgery_grade=surgery_grade,
            )
        )
        return resolved_no

    def add_label(
        self,
        inversion_type: str,
        doc_id: str,
        related_id: str,
        detail: str,
    ) -> None:
        """登记一条已知时序问题样本。"""
        self.labels.append(
            SynthLabel(
                visit_no=self.visit_no,
                inversion_type=inversion_type,
                rule_code=INVERSION_RULES.get(inversion_type, ""),
                doc_id=doc_id,
                related_id=related_id,
                detail=detail,
            )
        )

    def add_gap(self, gap_field: str, note: str) -> None:
        """登记一条上下文字段缺失。"""
        self.gaps.append(
            SynthGap(visit_no=self.visit_no, field=gap_field, note=note)
        )


def _plan_types(seq: int) -> List[str]:
    """按序号规划这次住院带哪些时序问题样本。"""
    types: List[str] = []
    if seq % 5 == 0:
        types.append("preop_after_order")
    if seq % 7 == 1:
        types.append("consult_over_24h")
    if seq % 7 == 3:
        types.append("critical_missing_recheck")
    if seq % 7 == 5:
        types.append("ward_round_insufficient")
    if seq % 13 == 6:
        types.append("missing_preop_discussion")
    if seq % 11 == 5:
        types.append("critical_missing_notify")
    if seq % 25 == 1:
        types.append("rescue_over_6h")
    if seq % 17 == 9:
        types.append("death_discussion_over_7d")
    return types


def _build_context(seq: int, builder: _VisitBuilder) -> Dict[str, str]:
    """组装这次住院的院内上下文字段（缺的字段就不给值）。"""
    context: Dict[str, str] = {}
    if seq % 9 != 3:
        context["emergency_surgery_flag"] = "true" if seq % 11 == 0 else "false"
    else:
        builder.add_gap("emergency_surgery_flag", "急诊手术豁免标志未从住院视图取到")
    if seq % 11 != 5:
        context["consult_urgency"] = "urgent" if seq % 13 == 0 else "normal"
    else:
        builder.add_gap("consult_urgency", "会诊紧急度未从医嘱视图取到")
    if seq % 13 != 7:
        context["surgery_grade"] = str(1 + seq % 4)
    else:
        builder.add_gap("surgery_grade", "手术分级未从医嘱视图取到")
    context["critical_patient_flag"] = "true" if seq % 17 == 0 else "false"
    context["night_or_emergency"] = "true" if seq % 19 == 0 else "false"
    return context


def _build_visit(seq: int, seed: int, table: RuleTable) -> Tuple[
    SynthVisit, _VisitBuilder
]:
    """生成一次住院的全部数据。"""
    builder = _VisitBuilder(seq, seed, table)
    rng = builder.rng
    types = _plan_types(seq)

    dept = DEPARTMENTS[seq % len(DEPARTMENTS)]
    in_time = BASE_IN_TIME + timedelta(minutes=seq * 137)
    stay_days = 6 + (seq % 6)
    out_time = in_time + timedelta(days=stay_days, hours=rng.randrange(0, 7))
    status = "出院" if seq % 5 == 4 else "在院"
    surgical = seq % 4 != 3

    context = _build_context(seq, builder)

    visit = SynthVisit(
        visit_no=builder.visit_no,
        seq=seq,
        dept_code=dept,
        in_time=in_time,
        out_time=out_time,
        in_dept=dept,
        status=status,
        context=context,
    )

    _build_filler_docs(builder, in_time, stay_days)
    _build_ward_rounds(builder, in_time, stay_days, types)
    _build_handover(builder, in_time, stay_days, surgical, context)
    _build_consults(builder, in_time, stay_days, types, context)
    if surgical:
        _build_surgery_chain(builder, in_time, stay_days, types, context)
    _build_critical_values(builder, in_time, stay_days, types, context)
    _build_orders(builder, in_time, stay_days, surgical, context)
    if seq % 5 == 1:
        _build_rescue(builder, in_time, stay_days, types)
    if seq % 17 == 9:
        _build_death(builder, in_time, stay_days, types)

    return visit, builder


def _build_filler_docs(
    builder: _VisitBuilder, in_time: datetime, stay_days: int
) -> None:
    """非制度节点文书（v_ip_doc 里什么都有，判定内核只认制度节点）。"""
    for template_code, doc_type in FILLER_DOCS:
        count = 1 if template_code in ("ADMISSION", "PROGRESS_FIRST") else 4
        for index in range(count):
            when = in_time + timedelta(
                days=min(stay_days - 1, index), hours=8 + index, minutes=rng_offset(index)
            )
            builder.add_doc(
                f"filler:{template_code}",
                when,
                staff_code=builder._staff(),
                template_code=template_code,
                doc_type=doc_type,
            )


def rng_offset(index: int) -> int:
    """文书时间的分钟抖动（确定性，不读随机源）。"""
    return (index * 17) % 60


def _build_ward_rounds(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    types: Sequence[str],
) -> None:
    """查房记录：工作日 2 次、非工作日 1 次；频次不足样本少一次。"""
    insufficient = "ward_round_insufficient" in types
    short_day = -1
    if insufficient:
        for day in range(1, stay_days):
            if _is_workday(in_time + timedelta(days=day)):
                short_day = day
                break

    for day in range(stay_days):
        day_start = in_time + timedelta(days=day)
        workday = _is_workday(day_start)
        required = 2 if workday else 1
        actual = required
        if insufficient and day == short_day:
            actual = required - 1
        day_doc_ids: List[str] = []
        for index in range(actual):
            hour = 9 if index == 0 else 15
            when = day_start.replace(hour=hour, minute=0)
            day_doc_ids.append(
                builder.add_doc(
                    "ward_round",
                    when,
                    staff_code=builder._staff(),
                    amend=builder.rng.random() < 0.04,
                )
            )
        if short_day == day:
            builder.add_label(
                "ward_round_insufficient",
                day_doc_ids[0] if day_doc_ids else "",
                "",
                f"住院第 {day + 1} 天为工作日，应查房 2 次，实际只有 {actual} 次",
            )


def _build_handover(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    surgical: bool,
    context: Dict[str, str],
) -> None:
    """交接班记录；四级手术或急危重患者另加床旁交班。"""
    need_bedside = surgical and context.get("surgery_grade") == "4"
    need_bedside = need_bedside or context.get("critical_patient_flag") == "true"
    bedside_day = -1
    for day in range(stay_days):
        when = in_time + timedelta(days=day, hours=17, minutes=30)
        builder.add_doc("handover_record", when, staff_code=builder._staff())
        if need_bedside and bedside_day < 0 and day == 0:
            bedside_day = day
            builder.add_doc(
                "bedside_handover",
                when + timedelta(minutes=20),
                staff_code=builder._staff(),
            )


def _build_consults(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    types: Sequence[str],
    context: Dict[str, str],
) -> None:
    """会诊三件套：申请 → 会诊记录 → 会诊意见处置；含超 24 小时样本。"""
    over = "consult_over_24h" in types
    count = 3 if builder.seq % 5 == 2 else 2
    for index in range(count):
        request_time = in_time + timedelta(
            days=builder.rng.randrange(0, stay_days),
            hours=builder.rng.randrange(7, 20),
            minutes=builder.rng.randrange(0, 60),
        )
        if over and index == 0:
            gap = builder.rng.randrange(1500, 4320)
        else:
            gap = builder.rng.randrange(20, 1200)
        record_time = request_time + timedelta(minutes=gap)
        request_id = builder.add_doc(
            "consult_request", request_time, staff_code=builder._staff()
        )
        record_id = builder.add_doc(
            "consult_record", record_time, staff_code=builder._staff()
        )
        builder.add_doc(
            "consult_opinion_treatment",
            record_time + timedelta(minutes=builder.rng.randrange(5, 120)),
            staff_code=builder._staff(),
        )
        builder.add_order(
            "会诊医嘱",
            request_time,
            surgeon_code=builder._staff(),
            consult_urgency=context.get("consult_urgency", ""),
        )
        if over and index == 0:
            builder.add_label(
                "consult_over_24h",
                record_id,
                request_id,
                f"会诊申请后 {gap} 分钟才有会诊记录，超过普通会诊 24 小时时限",
            )


def _build_surgery_chain(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    types: Sequence[str],
    context: Dict[str, str],
) -> None:
    """手术链：术前讨论 → 手术医嘱 → 知情同意 → 手术记录 → 术者查房。"""
    after_order = "preop_after_order" in types
    missing_preop = "missing_preop_discussion" in types

    preop_time = in_time + timedelta(
        days=builder.rng.randrange(1, max(2, stay_days - 1)),
        hours=builder.rng.randrange(8, 16),
        minutes=builder.rng.randrange(0, 60),
    )
    operation_time = preop_time + timedelta(hours=builder.rng.randrange(4, 20))
    if after_order:
        order_time = preop_time - timedelta(hours=builder.rng.randrange(1, 6))
    else:
        order_time = preop_time + timedelta(hours=builder.rng.randrange(1, 6))

    order_id = builder.add_order(
        "手术医嘱",
        order_time,
        surgeon_code=builder._staff(),
        surgery_grade=context.get("surgery_grade", ""),
    )

    preop_id = ""
    if not missing_preop:
        preop_id = builder.add_doc(
            "preop_discussion", preop_time, staff_code=builder._staff()
        )
    else:
        builder.add_label(
            "missing_preop_discussion",
            order_id,
            order_id,
            "有手术医嘱与手术记录，但全院无术前讨论记录（缺环）",
        )

    builder.add_doc(
        "informed_consent",
        preop_time + timedelta(minutes=builder.rng.randrange(5, 90)),
        staff_code=builder._staff(),
    )
    builder.add_doc(
        "surgery_record",
        operation_time + timedelta(minutes=builder.rng.randrange(30, 180)),
        staff_code=builder._staff(),
    )
    builder.add_doc(
        "surgeon_ward_round",
        operation_time + timedelta(hours=builder.rng.randrange(2, 20)),
        staff_code=builder._staff(),
    )

    if after_order and preop_id:
        builder.add_label(
            "preop_after_order",
            preop_id,
            order_id,
            f"术前讨论记录时间晚于手术医嘱开立时间（倒挂 {int((preop_time - order_time).total_seconds() // 60)} 分钟）",
        )


def _build_critical_values(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    types: Sequence[str],
    context: Dict[str, str],
) -> None:
    """危急值五件套：报告 → 接收 → 核对（复读）→ 通知 → 处置。"""
    missing_recheck = "critical_missing_recheck" in types
    missing_notify = "critical_missing_notify" in types
    notify_source_gap = builder.seq % 8 == 2
    count = 2 + (1 if builder.seq % 3 == 0 else 0) + (1 if builder.seq % 9 == 0 else 0)

    for index in range(count):
        report_time = in_time + timedelta(
            days=builder.rng.randrange(0, stay_days),
            hours=builder.rng.randrange(0, 24),
            minutes=builder.rng.randrange(0, 60),
        )
        receive_time = report_time + timedelta(
            minutes=builder.rng.randrange(1, 12)
        )
        handle_time = receive_time + timedelta(
            minutes=builder.rng.randrange(5, 240)
        )
        lab_result_id = f"LAB-{builder.seq + 1:04d}-{index + 1:03d}"
        check_staff = "" if (missing_recheck and index == 0) else builder._staff()
        receive_staff = builder._staff()

        builder.criticals.append(
            SynthCritical(
                lab_result_id=lab_result_id,
                visit_no=builder.visit_no,
                report_time=report_time,
                receive_time=receive_time,
                handle_time=handle_time,
                check_staff=check_staff,
                receive_staff=receive_staff,
            )
        )

        report_id = builder.add_doc(
            "critical_value_report",
            report_time,
            staff_code=builder._staff(),
        )
        builder.add_doc(
            "critical_value_receive", receive_time, staff_code=receive_staff
        )
        if missing_recheck and index == 0:
            builder.add_label(
                "critical_missing_recheck",
                report_id,
                lab_result_id,
                "危急值报出后无复读（双人核对）记录",
            )
        else:
            builder.add_doc(
                "critical_value_check",
                report_time + timedelta(minutes=builder.rng.randrange(0, 5)),
                staff_code=check_staff,
            )
        if missing_notify and index == 0:
            builder.add_label(
                "critical_missing_notify",
                report_id,
                lab_result_id,
                "危急值接收后无通知医师记录",
            )
        else:
            notify_staff = "" if notify_source_gap else builder._staff()
            builder.add_doc(
                "critical_value_notify",
                report_time + timedelta(minutes=builder.rng.randrange(3, 20)),
                staff_code=notify_staff,
            )
        builder.add_doc(
            "critical_value_handle",
            handle_time,
            staff_code=builder._staff(),
        )

    if notify_source_gap:
        builder.add_gap(
            "critical_notify_source",
            "危急值通知医师记录未写明通知来源（工号为空）",
        )


def _build_orders(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    surgical: bool,
    context: Dict[str, str],
) -> None:
    """常规医嘱：检验、检查、治疗、抗生素、输血、护理、长期。"""
    counts = (3, 2, 3, 1, 1, 2, 1)
    for order_type, count in zip(ORDER_TYPES, counts):
        for index in range(count):
            when = in_time + timedelta(
                days=builder.rng.randrange(0, stay_days),
                hours=builder.rng.randrange(0, 24),
                minutes=builder.rng.randrange(0, 60),
            )
            builder.add_order(order_type, when, surgeon_code=builder._staff())


def _build_rescue(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    types: Sequence[str],
) -> None:
    """抢救事件与抢救记录；含超 6 小时样本。"""
    event_time = in_time + timedelta(
        days=builder.rng.randrange(0, stay_days),
        hours=builder.rng.randrange(0, 24),
    )
    over = "rescue_over_6h" in types
    gap = builder.rng.randrange(400, 800) if over else builder.rng.randrange(20, 300)
    record_time = event_time + timedelta(minutes=gap)
    event_id = builder.add_doc("rescue_event", event_time, staff_code=builder._staff())
    record_id = builder.add_doc(
        "rescue_record", record_time, staff_code=builder._staff()
    )
    if over:
        builder.add_label(
            "rescue_over_6h",
            record_id,
            event_id,
            f"抢救完成后 {gap} 分钟才记入抢救记录，超过 6 小时",
        )


def _build_death(
    builder: _VisitBuilder,
    in_time: datetime,
    stay_days: int,
    types: Sequence[str],
) -> None:
    """死亡时间与死亡病例讨论；含超 1 周样本。"""
    death_time = in_time + timedelta(
        days=stay_days, hours=builder.rng.randrange(0, 24)
    )
    over = "death_discussion_over_7d" in types
    gap_days = builder.rng.randrange(8, 15) if over else builder.rng.randrange(1, 6)
    discussion_time = death_time + timedelta(days=gap_days)
    death_id = builder.add_doc("death_time", death_time, staff_code=builder._staff())
    discussion_id = builder.add_doc(
        "death_case_discussion", discussion_time, staff_code=builder._staff()
    )
    if over:
        builder.add_label(
            "death_discussion_over_7d",
            discussion_id,
            death_id,
            f"死亡后第 {gap_days} 天才完成病例讨论，超过 1 周",
        )


def build_dataset(visits: int, seed: int, table: RuleTable) -> Dataset:
    """生成一份合成数据集。

    Args:
        visits: 住院例数。
        seed: 随机种子（同 seed 产出逐字节一致）。
        table: 条款表（取制度节点标签与规范模板码）。

    Returns:
        :class:`Dataset`。
    """
    dataset = Dataset()
    for seq in range(visits):
        visit, builder = _build_visit(seq, seed, table)
        dataset.visits.append(visit)
        dataset.docs.extend(builder.docs)
        dataset.orders.extend(builder.orders)
        dataset.criticals.extend(builder.criticals)
        dataset.labels.extend(builder.labels)
        dataset.gaps.extend(builder.gaps)
    return dataset


__all__ = [
    "BASE_IN_TIME",
    "CONTEXT_GAP_FIELDS",
    "DEPARTMENTS",
    "INVERSION_RULES",
    "INVERSION_TYPES",
    "VISIT_ID_TEMPLATE",
    "Dataset",
    "SynthCritical",
    "SynthDoc",
    "SynthGap",
    "SynthLabel",
    "SynthOrder",
    "SynthVisit",
    "build_dataset",
    "canonical_visit_no",
    "scientific_form",
    "zero_padded_form",
]
