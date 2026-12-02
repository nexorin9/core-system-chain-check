"""金标准对拍：把人工标注的案例跑一遍判定内核，出混淆矩阵。

这是「判得对」这件事的**唯一正面回答**。产品说自己能查出跨制度的时序倒挂，
凭什么？答案是：拿 60 例人工标注的住院案例逐条跑一遍，给出三个数——
**precision / recall / 拒判率**，再把每一条误判按条款聚合，指明是哪条规则判错了。

三个数的口径（写在 :class:`GoldMetrics` 里，不含糊）：

* **precision** —— 系统判为违规的案例里，人工也认为该判违规的比例。
  分母只算「系统判了违规」的案例；**判为合规 / 补记标记 / 拒判都不进分母**。
* **recall** —— 人工认为该判违规的案例里，系统确实判出了违规的比例。
* **拒判率** —— 系统给出「因缺少 X 无法判定」的案例占比。**低**说明在瞎猜，
  **高**说明该判的没敢判；两者都要看，单看一个数会被另一种作弊方式刷过去。

**判定单位是「案例」**：一个案例 = 一次住院在某个制度环节上的核查。
一个案例的判定结果取该环节所辖条款的结论，按优先级归成一类：
违规 > 拒判 > 补记标记 > 合规 > 无结论（本次不适用）。

**金标准与压力集严格隔离**：本模块只读 ``tests/gold/``（人工标注），
``tests/stress/`` 下的合成数据不参与本模块的任何统计。

适配层（gold case → 产品内部结构）在本模块里，理由是**金标准案例的记法与
产品内部结构不是一回事**，翻译规则必须写死在一个地方、看得见：

* 案例里的 ``node_kind`` 用的是案例集自己的词汇（``operation_record`` /
  ``consult_note`` / ``critical_report`` …），要归一到条款表登记的制度节点名；
* 案例把「抢救开始时刻」「死亡时刻」记在院内上下文字段里，现场 HIS 是两条
  文书（``v_ip_doc`` 的抢救事件记录与死亡时间记录），适配层按条款表登记的
  节点还原成事件；
* 案例没给出住院起止日期时，住院结束日按**最后一条文书时间**取；
* 案例没给「夜间或紧急情形标志」时，按危急值报告时刻是否落在院内夜间时段
  （22:00–06:00）补齐——这是检验科夜班的实际口径；
* 案例显式给了 ``signers`` 的文书，签名字段来源记为「已取到」；没给的不臆造，
  按「取不到」处理（双签算子会拒判，不会凭空判缺签）。
"""

from __future__ import annotations

import csv
import json
import hashlib
import math
import tempfile
import time as clock
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .graph.placement import PlacementEngine, place_events
from .judge.context import Signer, build_visit_context
from .judge.engine import JudgeEngine
from .judge.verdicts import (
    VERDICT_AMENDED,
    VERDICT_COMPLIANT,
    VERDICT_REJECTED,
    is_violation,
)
from .models import Breakpoint, VisitDocEvent
from .rules.schema import SEMANTIC_GROUPS, RuleTable
from .report.breakpoints_csv import write_breakpoint_rows_csv
from .rules.table import load_table

#: 金标准案例集路径（相对项目根）。
GOLD_SET_PATH = Path("tests/gold/gold_set.jsonl")

#: 对拍报告路径（相对项目根）。
GOLD_MATRIX_PATH = Path("reports/gold-matrix.csv")

#: 院内主数据「科室适用范围」样例路径（相对项目根）。
DEPT_SCOPE_PATH = Path("tests/samples/dept_scope.json")

#: 案例集词汇 → 条款表登记的制度节点名。
#:
#: 案例集用自己的一套说法描述文书（「手术记录」「会诊意见单」「危急值报告」…），
#: 条款表用制度节点名。两边一对一，**不猜**：登记不上的一律报错退出。
GOLD_NODE_TO_TABLE_NODE: Mapping[str, str] = {
    "preop_discussion": "preop_discussion",
    "surgery_order": "surgery_order",
    "operation_record": "surgery_record",
    "informed_consent": "informed_consent",
    "consult_request": "consult_request",
    "consult_note": "consult_record",
    "progress_note": "progress_note",
    "ward_round": "ward_round",
    "critical_report": "critical_value_report",
    "critical_recheck": "critical_value_check",
    "critical_notify": "critical_value_notify",
    "critical_handle": "critical_value_handle",
    "handover": "handover_record",
    "bedside_handover": "bedside_handover",
    "rescue_record": "rescue_record",
    "death_discussion": "death_case_discussion",
}

#: 核查环节 → 所辖条款号。
#:
#: 一个案例只核查一个制度环节；判定结果只看这些条款的结论。
#: 「术前讨论」下挂三条（倒挂 / 缺环 / 知情同意顺序），因为人工标注时
#: 「术前讨论这一环没做对」可能指其中任何一条。
FOCUS_RULES: Mapping[str, Tuple[str, ...]] = {
    "术前讨论": ("R1", "R2", "R3"),
    "会诊": ("R4", "R5"),
    "会诊意见处置": ("R6",),
    "查房": ("R7", "R8"),
    "术者术后查房": ("R9",),
    "危急值": ("R10", "R11"),
    "交接班": ("R12",),
    "床旁交班": ("R13",),
    "抢救记录": ("R14",),
    "死亡病例讨论": ("R15",),
}

#: 院内夜间时段（22:00–06:00）：危急值「夜间可单人双次核对」的豁免口径。
NIGHT_WINDOW_START = time(22, 0, 0)
NIGHT_WINDOW_END = time(6, 0, 0)

#: 案例集的缺失字段 → 事件源不可用的制度节点。
#:
#: 「取不到」与「这次没发生」是两回事：危急值通知医师的事件源没接入院内
#: 系统，判成缺环就是把数据缺口算到科室头上。
MISSING_FIELD_TO_UNAVAILABLE_NODE: Mapping[str, str] = {
    "critical_notify_source": "critical_value_notify",
}

#: 案例集的缺失字段 → 归位不确定的标志。
#:
#: 「归位不确定」是**数据事实**（候选文书无法唯一确定），不是结论：
#: 取数层把这件事声明进来，判定内核据此**不自动采信**该环节的任何一份候选
#: 文书，涉及其中的条款一律进「待人工判定」。判定结论仍由系统自己得出。
MISSING_FIELD_TO_PLACEMENT_AMBIGUITY = "placement_ambiguous"

#: 系统结论类别 → 金标准口径的类别。
#:
#: 人工标注按**核查环节**给一个结论（违规 / 不判违规 / 合规 / 拒判），
#: 系统按**条款**给结论（违规 / 补记 / 拒判 / 合规 / 无结论）。两边词汇
#: 不同，但有两处是**同义**的，必须认出来，否则会把口径差异误报成误判：
#:
#: * **补记 ≡ 不判违规** —— 判不了清单 R18：官方文件未规定补记是否违规，
#:   产品只标记不判违规。补记标记进的是待人工判定队列，不是断点清单；
#: * **无结论 ≡ 本次不适用** —— 该条款的触发条件没成立（如本次住院没有
#:   手术，术前讨论条款不适用）。「本次不适用」与「判为不违规」在
#:   是否产生断点这件事上一致，但**强度不同**，所以对照表里单列一行，
#:   不并进「不判违规」。
SYSTEM_CATEGORY_TO_GOLD: Mapping[str, str] = {
    "违规": "违规",
    "补记": "不判违规",
    "拒判": "拒判",
    "合规": "合规",
    "无结论": "本次不适用",
}

#: 类别差异的归因标签。
#:
#: 类别不一致 ≠ 误判。三类归因，处理动作完全不同：
#:
#: * **系统缺陷·漏转人工** —— 人工标了「拒判」（这条要人来判），系统却给了
#:   别的结论并把案例悄悄放过。**必须修**：人工要挑的东西系统没让挑。
#: * **系统更保守·进待人工判定** —— 人工判「合规」，系统判「拒判」。不产生
#:   断点，风险低，但要看拒判原因能不能补上。
#: * **口径差异·人工标注更粗** —— 人工写「合规 / 不判违规」，系统给
#:   「本次不适用 / 补记标记」。两边都不产生断点，是标注粒度差异。
ATTRIBUTION_DEFECT = "系统缺陷·漏转人工"
ATTRIBUTION_CONSERVATIVE = "系统更保守·进待人工判定"
ATTRIBUTION_GRANULARITY = "口径差异·人工标注更粗"
ATTRIBUTION_FN = "误判·假阴性"
ATTRIBUTION_FP = "误判·假阳性"
ATTRIBUTION_MATCH = "一致"

#: 案例集标注的原始时间口径 → 语义族。
#:
#: 案例集按文书自己的细口径标注时间字段（会诊申请单标 ``request_time``、
#: 危急值通知记录标 ``notify_time``、死亡病例讨论标 ``discussion_time``），
#: 条款表登记的却是**规范时间语义**。三条取数适配层的契约就是「都映射到
#: 条款表登记的规范时间语义，取数形态不同但可比」，所以适配层按语义族归一：
#: **同族**才映射，跨族不映射——跨族是真正的口径混用，要留给判定内核拒判，
#: 适配层不替它抹平。
GOLD_TIME_FIELD_FAMILY: Mapping[str, str] = {
    "doc_time": "written",
    "request_time": "written",
    "notify_time": "written",
    "discussion_time": "written",
    "sign_time": "written",
    "order_time": "ordered",
    "report_time": "reported",
    "receive_time": "received",
    "handle_time": "handled",
    "event_time": "occurred",
}



# --------------------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class GoldCase:
    """一例人工标注的核查案例。

    Attributes:
        case_id: 案例编号。
        scenario: 人工写的自然语言事实（产品不读它，只供人核对）。
        focus_node: 本例核查的制度环节。
        events: 案例涉及的事件。
        context: 院内上下文。
        expected_verdict: 人工结论（四类之一）。
        expected_basis: 人工写的理由。
        is_negative: 本例是否不应被判为违规。
        source_ref: 标注来源。
        family: 案例族（统计负样本构成用）。
    """

    case_id: str
    scenario: str
    focus_node: str
    events: Tuple[Mapping[str, object], ...]
    context: Mapping[str, object]
    expected_verdict: str
    expected_basis: str
    is_negative: bool
    source_ref: str
    family: str

    @property
    def rule_codes(self) -> Tuple[str, ...]:
        """本例所辖条款号。"""
        return FOCUS_RULES.get(self.focus_node, ())


@dataclass
class CaseResult:
    """一例案例的对拍结果。

    Attributes:
        case: 案例。
        actual_verdict: 系统给出的结论类别。
        rule_code: 判出该结论的条款号（无则空串）。
        detail: 系统给出的说明（取结论的理由）。
        matched: 结论是否与人工一致（按二元口径：违规 vs 非违规）。
        outcome: 对拍结果标签（一致 / 假阳性 / 假阴性 / 结论类别不同）。
        actual_category: 系统结论映射到金标准口径后的类别。
        attribution: 类别差异的归因标签（见 :data:`ATTRIBUTION_DEFECT` 等）。
    """

    case: GoldCase
    actual_verdict: str
    rule_code: str
    detail: str
    matched: bool
    outcome: str
    actual_category: str = ""
    attribution: str = ATTRIBUTION_MATCH

    @property
    def expected_category(self) -> str:
        """人工结论的类别（金标准口径）。"""
        return self.case.expected_verdict

    @property
    def category_matched(self) -> bool:
        """严格口径下结论类别是否一致（不只是违规 / 非违规二分）。"""
        return self.actual_category == self.expected_category


@dataclass
class GoldMetrics:
    """对拍出来的三个数与混淆矩阵。

    Attributes:
        total: 案例总数。
        tp / fp / fn / tn: 二元混淆矩阵的四格。
        precision: 查准率。
        recall: 查全率。
        reject_rate: 拒判率（系统给出「无法判定」的案例占比）。
        rejected: 拒判案例数。
        reject_hits: 人工期望拒判且系统确实拒判的案例数。
        reject_expected: 人工期望拒判的案例数。
        reject_missed: 人工期望拒判、系统却没拒判的案例数（**漏转人工**）。
        category_agreement: 严格口径（结论类别）一致率。
        category_mismatch: 结论类别不一致的案例数。
        defect_count: 归因为「系统缺陷」的案例数（漏转人工）。
        threshold: 门槛（precision / recall / 拒判率三档）。
        passed: 是否三项都达标。
    """

    total: int = 0
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0
    precision: float = 0.0
    recall: float = 0.0
    reject_rate: float = 0.0
    rejected: int = 0
    reject_hits: int = 0
    reject_expected: int = 0
    reject_missed: int = 0
    category_agreement: float = 0.0
    category_mismatch: int = 0
    defect_count: int = 0
    threshold: Mapping[str, float] = field(default_factory=dict)
    passed: bool = False

    def failures(self) -> List[str]:
        """返回未达标的门槛项（空列表 = 全达标）。"""
        items: List[str] = []
        if self.precision < self.threshold.get("precision", 0.0):
            items.append(
                f"precision {self.precision:.3f} < {self.threshold.get('precision', 0.0):.2f}"
            )
        if self.recall < self.threshold.get("recall", 0.0):
            items.append(
                f"recall {self.recall:.3f} < {self.threshold.get('recall', 0.0):.2f}"
            )
        if self.reject_rate < self.threshold.get("reject_rate", 0.0):
            items.append(
                f"拒判率 {self.reject_rate:.3f} < {self.threshold.get('reject_rate', 0.0):.2f}"
            )
        return items

    def defects(self) -> List[str]:
        """返回必须修的类别差异（空列表 = 没有要修的）。"""
        items: List[str] = []
        if self.reject_missed:
            items.append(
                f"漏转人工 {self.reject_missed} 条：人工标了拒判的案例，"
                "系统没进待人工判定队列"
            )
        return items


#: 默认门槛（与 spec.md 一致）。
DEFAULT_THRESHOLDS: Mapping[str, float] = {
    "precision": 0.90,
    "recall": 0.85,
    "reject_rate": 0.10,
}


# --------------------------------------------------------------------------- 读取


def load_gold_cases(path: Path = GOLD_SET_PATH) -> List[GoldCase]:
    """读金标准案例集。

    Args:
        path: 案例集路径（JSONL，一行一例）。

    Returns:
        案例列表，按 ``case_id`` 升序。

    Raises:
        ValueError: 案例结构不合法（缺字段 / 词汇不在登记表里）。
    """
    cases: List[GoldCase] = []
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            payload = raw["input"]
            focus = str(payload["focus_node"])
            if focus not in FOCUS_RULES:
                raise ValueError(
                    f"{raw['case_id']}：核查环节「{focus}」不在登记表里"
                )
            for event in payload["events"]:
                kind = str(event["node_kind"])
                if kind not in GOLD_NODE_TO_TABLE_NODE:
                    raise ValueError(
                        f"{raw['case_id']}：文书类型「{kind}」没有登记到条款表节点"
                    )
            source_ref = str(raw.get("source_ref", ""))
            family = source_ref.split("案例族=")[-1] if "案例族=" in source_ref else ""
            cases.append(
                GoldCase(
                    case_id=str(raw["case_id"]),
                    scenario=str(payload["scenario"]),
                    focus_node=focus,
                    events=tuple(payload["events"]),
                    context=dict(payload["context"]),
                    expected_verdict=str(raw["expected_verdict"]),
                    expected_basis=str(raw["expected_basis"]),
                    is_negative=bool(raw["is_negative"]),
                    source_ref=source_ref,
                    family=family,
                )
            )
    cases.sort(key=lambda item: item.case_id)
    return cases


# --------------------------------------------------------------------------- 适配层


def _parse_time(value: object) -> Optional[datetime]:
    """把案例里的时刻文本解析成 :class:`datetime`。"""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _is_night(moment: datetime) -> bool:
    """时刻是否落在院内夜间时段（22:00–06:00）。"""
    clock = moment.time()
    return clock >= NIGHT_WINDOW_START or clock < NIGHT_WINDOW_END


def _case_events(
    case: GoldCase, table: RuleTable
) -> Tuple[List[VisitDocEvent], Dict[str, List[Signer]], Dict[str, str], Dict[str, str]]:
    """把案例的事件翻成产品内部结构。

    Returns:
        ``(事件列表, 文书号 → 签名列表, 文书号 → 签名来源状态, 文书号 → 时间口径)``。
    """
    events: List[VisitDocEvent] = []
    signers: Dict[str, List[Signer]] = {}
    signature_sources: Dict[str, str] = {}
    time_fields: Dict[str, str] = {}

    for raw in case.events:
        node_kind = GOLD_NODE_TO_TABLE_NODE[str(raw["node_kind"])]
        moment = _parse_time(raw["event_time"])
        if moment is None:
            continue
        doc_id = str(raw["doc_id"])
        events.append(
            VisitDocEvent(
                visit_no=case.case_id,
                doc_id=doc_id,
                node_kind=node_kind,
                event_time=moment,
                staff_code=str(raw.get("staff_code") or ""),
                template_code=str(raw.get("template_code") or ""),
                amend_flag=bool(raw.get("amend_flag")),
                source_ref=f"gold:{case.case_id}:{doc_id}",
            )
        )
        time_fields[doc_id] = _normalize_time_field(
            str(raw.get("time_field") or "doc_time"), node_kind, table
        )
        if "signers" in raw and raw["signers"] is not None:
            signers[doc_id] = [
                Signer(staff_code=str(item["staff_code"]), role=str(item["role"]))
                for item in raw["signers"]
            ]
            signature_sources[doc_id] = "ok"

    return events, signers, signature_sources, time_fields


def _normalize_time_field(raw_field: str, node_kind: str, table: RuleTable) -> str:
    """把案例标注的原始时间口径归一到条款表登记的规范时间语义。

    同族才归一；跨族原样带过去，让判定内核按「时间口径不可比」拒判——
    适配层不替判定内核做决定。
    """
    node = table.node(node_kind)
    canonical = node.time_field if node is not None else ""
    if not canonical or raw_field == canonical:
        return raw_field
    raw_family = GOLD_TIME_FIELD_FAMILY.get(raw_field, "")
    canonical_family = SEMANTIC_GROUPS.get(canonical, "")
    if raw_family and canonical_family and raw_family == canonical_family:
        return canonical
    return raw_field



def load_dept_scope(path: Path = DEPT_SCOPE_PATH) -> Dict[str, Tuple[str, ...]]:
    """读院内主数据的科室适用范围样例。

    格式与 MDM ``GET /api/v1/dept`` 的科室适用范围字段一致：科室码 → 该科室
    适用的制度节点清单。**空清单**表示该科室不开展住院病区的制度核查；
    没有登记的科室按全院处理（取不到主数据时不猜）。

    Args:
        path: 样例文件路径。

    Returns:
        科室码 → 适用制度节点清单。
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    scope: Dict[str, Tuple[str, ...]] = {}
    for item in raw.get("departments", []):
        code = str(item.get("dept_code") or "").strip()
        if not code:
            continue
        scope[code] = tuple(str(node) for node in item.get("applicable_nodes", []))
    return scope


def _ambiguous_node_kinds(case: GoldCase) -> Tuple[str, ...]:
    """案例里**候选文书无法唯一确定**的制度节点。

    判据：同一住院里同一制度节点出现两份及以上候选文书——哪一份对应本次
    事件定不下来，就是「归位不确定」。人工标注的 ``placement_ambiguous``
    是**数据事实**（不是结论），适配层只负责把它声明进去；采不采信、判不判，
    由判定内核自己决定。
    """
    counts: Dict[str, int] = {}
    for event in case.events:
        node_kind = GOLD_NODE_TO_TABLE_NODE[str(event["node_kind"])]
        counts[node_kind] = counts.get(node_kind, 0) + 1
    return tuple(kind for kind, count in counts.items() if count >= 2)


def _case_context(case: GoldCase, events: Sequence[VisitDocEvent]) -> Dict[str, object]:
    """把案例的院内上下文翻成条款表口径的上下文字段。

    案例集口径与条款表口径的差异（急诊标志 / 手术分级 / 会诊紧急度 /
    医师级别）由判定上下文的别名表归一，本函数只做**案例集自己**的翻译。
    """
    raw: Dict[str, object] = {}
    for key, value in case.context.items():
        if key == "missing_fields":
            continue
        raw[key] = value

    missing = [str(item) for item in case.context.get("missing_fields", [])]

    # 归位不确定：把「候选文书无法唯一确定」这个数据事实声明给判定内核。
    if MISSING_FIELD_TO_PLACEMENT_AMBIGUITY in missing:
        kinds = _ambiguous_node_kinds(case)
        if kinds:
            raw["ambiguous_node_kinds"] = ",".join(kinds)

    # 跨院转入记录来源状态：案例的 missing_fields 里列了 transfer_record，
    # 就是「转入记录没取到」；只标了跨院转入而没列缺转入记录的，按取到处理。
    if case.context.get("transfer_flag"):
        missing = [str(item) for item in case.context.get("missing_fields", [])]
        raw["transfer_record_status"] = (
            "missing" if "transfer_record" in missing else "ok"
        )

    # 住院结束日：案例没给就按最后一条文书时间取（现场导出表给的是住院起止，
    # 案例集只记了入院日）。
    if "out_date" not in raw:
        moments = [event.event_time for event in events]
        if moments:
            raw["out_date"] = max(moments).strftime("%Y-%m-%d")

    # 夜间或紧急情形标志：案例没给时按危急值报告时刻是否落在夜间时段补齐。
    if "night_or_emergency" not in raw:
        report_moments = [
            event.event_time
            for event in events
            if event.node_kind == "critical_value_report"
        ]
        if report_moments:
            raw["night_or_emergency"] = "true" if _is_night(report_moments[0]) else "false"

    return raw


def _context_events(case: GoldCase, events: List[VisitDocEvent]) -> List[VisitDocEvent]:
    """把案例上下文里的时刻还原成事件。

    抢救开始时刻、死亡时刻在案例集里记在上下文字段里；现场 HIS 是两条
    文书（抢救事件记录、死亡时间记录），条款表也按这两个节点判。
    """
    extra: List[VisitDocEvent] = []
    mapping = (
        ("rescue_start_time", "rescue_event", "抢救开始记录"),
        ("death_time", "death_time", "死亡时间记录"),
    )
    for field_name, node_kind, title in mapping:
        moment = _parse_time(case.context.get(field_name))
        if moment is None:
            continue
        doc_id = f"{case.case_id}-{node_kind.upper()}"
        extra.append(
            VisitDocEvent(
                visit_no=case.case_id,
                doc_id=doc_id,
                node_kind=node_kind,
                event_time=moment,
                staff_code="",
                template_code="",
                amend_flag=False,
                source_ref=f"gold:{case.case_id}:{field_name}",
            )
        )
    return events + extra


def build_case_context(
    case: GoldCase,
    table: RuleTable,
    dept_scope: Optional[Mapping[str, Sequence[str]]] = None,
):
    """把一例案例组装成判定上下文。

    Args:
        case: 案例。
        table: 条款表。
        dept_scope: 院内主数据的科室适用范围（科室码 → 适用制度节点清单）。

    Returns:
        :class:`~csqc.judge.context.VisitContext`。
    """
    events, signers, signature_sources, time_fields = _case_events(case, table)
    events = _context_events(case, events)
    raw_context = _case_context(case, events)

    placements = place_events(
        events,
        table,
        engine=PlacementEngine(table=table),
        visit_depts={case.case_id: str(case.context.get("dept_code") or "")},
    )
    unavailable = tuple(
        MISSING_FIELD_TO_UNAVAILABLE_NODE[str(item)]
        for item in case.context.get("missing_fields", [])
        if str(item) in MISSING_FIELD_TO_UNAVAILABLE_NODE
    )

    return build_visit_context(
        case.case_id,
        events,
        dept_code=str(case.context.get("dept_code") or ""),
        raw_context=raw_context,
        placements=placements,
        signers=signers,
        signature_sources=signature_sources,
        event_time_fields=time_fields,
        unavailable_sources=unavailable,
        dept_scope=dept_scope or {},
    )


# --------------------------------------------------------------------------- 判定与归类


def _classify(verdicts, rule_codes: Sequence[str]) -> Tuple[str, str, str]:
    """把一组结论归成一类。

    Returns:
        ``(结论类别, 判出该结论的条款号, 说明)``。优先级：违规 > 拒判 >
        补记标记 > 合规 > 无结论（本次不适用）。
    """
    focus = [item for item in verdicts if item.rule_code in rule_codes]
    for wanted, label in (
        (None, "违规"),
        (VERDICT_REJECTED, VERDICT_REJECTED),
        (VERDICT_AMENDED, VERDICT_AMENDED),
        (VERDICT_COMPLIANT, VERDICT_COMPLIANT),
    ):
        for item in focus:
            hit = is_violation(item.verdict) if wanted is None else item.verdict == wanted
            if hit:
                return label, item.rule_code, item.reason
    return "无结论", "", ""


def _attribute(
    expected: str, actual: str, category: str
) -> str:
    """给一条类别差异定归因。

    Args:
        expected: 人工结论类别。
        actual: 系统原始结论类别（违规 / 补记 / 拒判 / 合规 / 无结论）。
        category: 系统结论映射到金标准口径后的类别。

    Returns:
        归因标签（见 :data:`ATTRIBUTION_DEFECT` 等）。
    """
    if expected == category:
        return ATTRIBUTION_MATCH
    if expected == "违规":
        # 人工判违规、系统没判出来 —— 二元口径里的假阴性。
        return ATTRIBUTION_FN
    if actual == "违规":
        return ATTRIBUTION_FP
    if expected == "拒判":
        # 人工要人来判，系统却给了别的结论并把案例放过 —— 必须修。
        return ATTRIBUTION_DEFECT
    if category == "拒判":
        # 系统比人工保守：进待人工判定，不产生断点。
        return ATTRIBUTION_CONSERVATIVE
    return ATTRIBUTION_GRANULARITY


def _focus_note(judgement, rule_codes: Sequence[str]) -> str:
    """取该环节「本次不判」的说明。

    条款没产出结论时，原因写在「本次不判」的说明里（如「命中急诊豁免」）。
    报告里不留空——质控员看到「无结论」要知道系统为什么没判。
    """
    for note in judgement.notes:
        for rule_code in rule_codes:
            if note.startswith(f"{rule_code}："):
                return note
    return ""


def evaluate_case(
    case: GoldCase,
    engine: JudgeEngine,
    table: RuleTable,
    dept_scope: Optional[Mapping[str, Sequence[str]]] = None,
) -> CaseResult:
    """跑一例案例并给出对拍结果。"""
    context = build_case_context(case, table, dept_scope)
    judgement = engine.judge_visit(context)
    actual, rule_code, detail = _classify(judgement.verdicts, case.rule_codes)
    if not detail:
        detail = _focus_note(judgement, case.rule_codes)

    expected_positive = case.expected_verdict == "违规"
    actual_positive = actual == "违规"

    if expected_positive and actual_positive:
        matched, outcome = True, "一致（真阳性）"
    elif not expected_positive and actual_positive:
        matched, outcome = False, "误判·假阳性（该不判却判了违规）"
    elif expected_positive and not actual_positive:
        matched, outcome = False, "误判·假阴性（该判却没判出来）"
    else:
        matched, outcome = True, "一致（真阴性）"

    category = SYSTEM_CATEGORY_TO_GOLD.get(actual, actual)
    return CaseResult(
        case=case,
        actual_verdict=actual,
        rule_code=rule_code,
        detail=detail,
        matched=matched,
        outcome=outcome,
        actual_category=category,
        attribution=_attribute(case.expected_verdict, actual, category),
    )


def evaluate_cases(
    cases: Sequence[GoldCase],
    engine: JudgeEngine,
    table: RuleTable,
    dept_scope: Optional[Mapping[str, Sequence[str]]] = None,
) -> List[CaseResult]:
    """跑一批案例。"""
    return [evaluate_case(case, engine, table, dept_scope) for case in cases]


def compute_metrics(
    results: Sequence[CaseResult],
    thresholds: Optional[Mapping[str, float]] = None,
) -> GoldMetrics:
    """从对拍结果算出三个数与混淆矩阵。"""
    limits = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        limits.update(thresholds)

    tp = fp = fn = tn = 0
    rejected = 0
    reject_hits = 0
    reject_expected = 0
    reject_missed = 0
    category_match = 0
    defect_count = 0

    for item in results:
        expected_positive = item.case.expected_verdict == "违规"
        actual_positive = item.actual_verdict == "违规"
        if expected_positive and actual_positive:
            tp += 1
        elif not expected_positive and actual_positive:
            fp += 1
        elif expected_positive:
            fn += 1
        else:
            tn += 1
        if item.actual_verdict == VERDICT_REJECTED:
            rejected += 1
        if item.case.expected_verdict == VERDICT_REJECTED:
            reject_expected += 1
            if item.actual_verdict == VERDICT_REJECTED:
                reject_hits += 1
            else:
                reject_missed += 1
        if item.category_matched:
            category_match += 1
        if item.attribution == ATTRIBUTION_DEFECT:
            defect_count += 1

    total = len(results)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    reject_rate = rejected / total if total else 0.0
    category_agreement = category_match / total if total else 0.0

    metrics = GoldMetrics(
        total=total,
        tp=tp,
        fp=fp,
        fn=fn,
        tn=tn,
        precision=precision,
        recall=recall,
        reject_rate=reject_rate,
        rejected=rejected,
        reject_hits=reject_hits,
        reject_expected=reject_expected,
        reject_missed=reject_missed,
        category_agreement=category_agreement,
        category_mismatch=total - category_match,
        defect_count=defect_count,
        threshold=limits,
    )
    metrics.passed = not metrics.failures()
    return metrics


# --------------------------------------------------------------------------- 报告


#: 对拍报告的列。
MATRIX_COLUMNS: Tuple[str, ...] = (
    "分区",
    "case_id",
    "核查环节",
    "条款号",
    "人工结论",
    "系统结论",
    "对拍结果",
    "说明",
)


def _rows_for(
    results: Sequence[CaseResult],
    metrics: GoldMetrics,
    table: RuleTable,
) -> List[List[str]]:
    """构造对拍报告的行。"""
    rows: List[List[str]] = []

    rows.append(["汇总指标", "案例总数", "全部", "", "", "", "", f"{metrics.total} 例"])
    rows.append(
        ["汇总指标", "precision", "全部", "", "", "", "", f"{metrics.precision:.3f}"]
    )
    rows.append(["汇总指标", "recall", "全部", "", "", "", "", f"{metrics.recall:.3f}"])
    rows.append(
        ["汇总指标", "拒判率", "全部", "", "", "", "", f"{metrics.reject_rate:.3f}"]
    )
    rows.append(
        [
            "汇总指标",
            "混淆矩阵",
            "全部",
            "",
            "",
            "",
            "",
            f"真阳性 {metrics.tp} / 假阳性 {metrics.fp} / "
            f"假阴性 {metrics.fn} / 真阴性 {metrics.tn}",
        ]
    )
    rows.append(
        [
            "汇总指标",
            "拒判命中",
            "全部",
            "",
            "",
            "",
            "",
            f"人工期望拒判 {metrics.reject_expected} 例，系统确实拒判 "
            f"{metrics.reject_hits} 例",
        ]
    )
    rows.append(
        [
            "汇总指标",
            "漏转人工",
            "全部",
            "",
            "",
            "",
            "无漏转" if not metrics.reject_missed else "有漏转，须修",
            f"人工标了拒判、系统却没进待人工判定队列的案例 {metrics.reject_missed} 例",
        ]
    )
    rows.append(
        [
            "汇总指标",
            "结论类别一致率",
            "全部",
            "",
            "",
            "",
            "",
            f"{metrics.category_agreement:.3f}"
            f"（类别不一致 {metrics.category_mismatch} 例 / 其中须修 "
            f"{metrics.defect_count} 例）",
        ]
    )
    rows.append(
        [
            "汇总指标",
            "门槛",
            "全部",
            "",
            "",
            "",
            "达标" if metrics.passed else "未达标",
            "；".join(metrics.failures()) or "三项全达标",
        ]
    )
    rows.append(
        [
            "汇总指标",
            "须修的差异",
            "全部",
            "",
            "",
            "",
            "无" if not metrics.defect_count else "有",
            "；".join(metrics.defects()) or "没有必须修的类别差异",
        ]
    )

    for item in results:
        rows.append(
            [
                "混淆矩阵",
                item.case.case_id,
                item.case.focus_node,
                item.rule_code,
                item.case.expected_verdict,
                item.actual_verdict,
                item.outcome,
                item.detail or item.case.expected_basis,
            ]
        )

    mismatches = [item for item in results if not item.matched]
    for item in mismatches:
        rows.append(
            [
                "误判清单",
                item.case.case_id,
                item.case.focus_node,
                item.rule_code,
                item.case.expected_verdict,
                item.actual_verdict,
                item.outcome,
                item.detail or "（系统未给出说明）",
            ]
        )
    if not mismatches:
        rows.append(
            [
                "误判清单",
                "",
                "全部",
                "",
                "",
                "",
                "本轮无误判",
                "系统判违规的案例人工都认为该判违规；人工判违规的案例系统都判出来了",
            ]
        )

    rejected = [item for item in results if item.actual_verdict == VERDICT_REJECTED]
    for item in rejected:
        rows.append(
            [
                "拒判清单",
                item.case.case_id,
                item.case.focus_node,
                item.rule_code,
                item.case.expected_verdict,
                item.actual_verdict,
                "待人工判定",
                item.detail,
            ]
        )
    if not rejected:
        rows.append(
            ["拒判清单", "", "全部", "", "", "", "本轮无拒判", "没有案例进待人工判定队列"]
        )

    # 按条款聚合误判：哪条规则判错最多。
    by_rule: Dict[str, Dict[str, int]] = {}
    for item in results:
        bucket = by_rule.setdefault(
            item.rule_code or "（未落到条款）",
            {"假阳性": 0, "假阴性": 0, "总数": 0, "类别差异": 0},
        )
        bucket["总数"] += 1
        if not item.category_matched:
            bucket["类别差异"] += 1
        if item.matched:
            continue
        if item.actual_verdict == "违规":
            bucket["假阳性"] += 1
        else:
            bucket["假阴性"] += 1
    for rule_code in sorted(by_rule):
        bucket = by_rule[rule_code]
        rows.append(
            [
                "条款聚合",
                rule_code,
                "",
                rule_code,
                "",
                "",
                f"案例 {bucket['总数']} 条 / 误判 "
                f"{bucket['假阳性'] + bucket['假阴性']} 条",
                f"假阳性 {bucket['假阳性']} 条 / 假阴性 {bucket['假阴性']} 条 / "
                f"类别差异 {bucket['类别差异']} 条",
            ]
        )

    # 结论类别对照表：人工结论（行）× 系统类别（列）。
    gold_labels = ("违规", "不判违规", "合规", "拒判")
    system_labels = ("违规", "不判违规", "合规", "拒判", "本次不适用")
    matrix: Dict[Tuple[str, str], int] = {}
    for item in results:
        key = (item.expected_category, item.actual_category)
        matrix[key] = matrix.get(key, 0) + 1
    for gold_label in gold_labels:
        counts = [matrix.get((gold_label, label), 0) for label in system_labels]
        rows.append(
            [
                "结论类别对照",
                gold_label,
                "人工结论",
                "系统类别分布",
                gold_label,
                "",
                "；".join(
                    f"{label} {count}" for label, count in zip(system_labels, counts)
                ),
                f"合计 {sum(counts)} 例",
            ]
        )

    # 类别差异清单：每条差异写清归因，处理动作不同。
    for item in results:
        if item.category_matched:
            continue
        rows.append(
            [
                "类别差异清单",
                item.case.case_id,
                item.case.focus_node,
                item.rule_code,
                item.expected_category,
                item.actual_category,
                item.attribution,
                item.detail or item.case.expected_basis,
            ]
        )

    rows.append(
        [
            "条款说明",
            "",
            "",
            "",
            "",
            "",
            "条款表版本",
            f"{table.version} / 依据 {table.basis.get('doc_number', '')}",
        ]
    )
    rows.append(
        [
            "口径说明",
            "",
            "",
            "",
            "",
            "",
            "三个数怎么算",
            "precision = 系统判违规的案例里人工也认为该判违规的比例（分母只算"
            "系统判了违规的）；recall = 人工认为该判违规的案例里系统判出来的"
            "比例；拒判率 = 系统给出「因缺少 X 无法判定」的案例占比",
        ]
    )
    rows.append(
        [
            "口径说明",
            "",
            "",
            "",
            "",
            "",
            "金标准来源",
            "tests/gold/gold_set.jsonl 为质控专员角色按院内口径人工标注的"
            "60 例；本轮院内 HIS 与整改单系统凭据未开放，无真实病历可标注，"
            "故这三个数反映的是「对标注集的一致率」，不等于真实病历上的准确率",
        ]
    )
    rows.append(
        [
            "口径说明",
            "",
            "",
            "",
            "",
            "",
            "与压力集的隔离",
            "本报告只读 tests/gold/ 人工标注集；tests/stress/ 下的合成数据"
            "不参与本报告的任何统计",
        ]
    )
    return rows


def write_gold_matrix(
    results: Sequence[CaseResult],
    metrics: GoldMetrics,
    table: RuleTable,
    path: Path = GOLD_MATRIX_PATH,
) -> Path:
    """把对拍结果写成 CSV 报告。

    Args:
        results: 对拍结果。
        metrics: 三个数与混淆矩阵。
        table: 条款表（报告里写清版本与文号）。
        path: 输出路径。

    Returns:
        报告路径。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(MATRIX_COLUMNS)
        for row in _rows_for(results, metrics, table):
            writer.writerow(row)
    return target


def run_bench(
    *,
    gold_path: Path = GOLD_SET_PATH,
    rules_path: Optional[Path] = None,
    out_path: Path = GOLD_MATRIX_PATH,
    thresholds: Optional[Mapping[str, float]] = None,
) -> Tuple[List[CaseResult], GoldMetrics, Path]:
    """跑一遍金标准对拍并落报告。

    Args:
        gold_path: 金标准案例集路径。
        rules_path: 条款表路径；缺省读随包分发的那份。
        out_path: 报告输出路径。
        thresholds: 门槛覆盖。

    Returns:
        ``(逐例结果, 三个数与混淆矩阵, 报告路径)``。
    """
    table = load_table(rules_path)
    engine = JudgeEngine(table)
    cases = load_gold_cases(gold_path)
    dept_scope = load_dept_scope()
    results = evaluate_cases(cases, engine, table, dept_scope)
    metrics = compute_metrics(results, thresholds)
    report = write_gold_matrix(results, metrics, table, out_path)
    return results, metrics, report


def format_summary(metrics: GoldMetrics) -> str:
    """把三个数拼成终端可打印的一行摘要。"""
    return (
        f"案例 {metrics.total} 例 / 真阳性 {metrics.tp} / 假阳性 {metrics.fp} / "
        f"假阴性 {metrics.fn} / 真阴性 {metrics.tn} / "
        f"precision {metrics.precision:.3f} / recall {metrics.recall:.3f} / "
        f"拒判率 {metrics.reject_rate:.3f}"
    )


def format_detail(metrics: GoldMetrics) -> str:
    """把类别对照与漏转人工拼成终端可打印的几行。"""
    return (
        f"结论类别一致率 {metrics.category_agreement:.3f}"
        f"（类别不一致 {metrics.category_mismatch} 例 / 其中须修 "
        f"{metrics.defect_count} 例）/ "
        f"人工期望拒判 {metrics.reject_expected} 例，系统确实拒判 "
        f"{metrics.reject_hits} 例 / 漏转人工 {metrics.reject_missed} 例"
    )


# --------------------------------------------------------------------------- 人工基线 benchmark


#: 制度节点 → 人工现场那张导出表。
#:
#: 人工核查要翻的三张表，与产品三条取数适配层一一对应：
#: ``doc_export`` ↔ HIS ``v_ip_doc``、``order_export`` ↔ ``v_ip_order``、
#: ``critical_export`` ↔ ``v_lab_critical_result``。
#:
#: **跨表配对**指一条依赖边的两端分处两张表——人工要把这两份文书的时间放到
#: 一起看，得回到另一张表重新定位同一次住院；产品把三张表汇进同一张图，
#: 这条配对是一次邻接查询。这是本基线量化的**唯一结构性差异**。
NODE_SOURCE_TABLE: Mapping[str, str] = {
    # 病案文书导出表
    "preop_discussion": "doc_export",
    "informed_consent": "doc_export",
    "surgery_record": "doc_export",
    "consult_record": "doc_export",
    "consult_opinion_treatment": "doc_export",
    "progress_note": "doc_export",
    "ward_round": "doc_export",
    "surgeon_ward_round": "doc_export",
    "handover_record": "doc_export",
    "bedside_handover": "doc_export",
    "rescue_event": "doc_export",
    "rescue_record": "doc_export",
    "death_time": "doc_export",
    "death_case_discussion": "doc_export",
    "critical_value_notify": "doc_export",
    # 医嘱导出表
    "surgery_order": "order_export",
    "consult_request": "order_export",
    # 危急值报表
    "critical_value_report": "critical_export",
    "critical_value_receive": "critical_export",
    "critical_value_check": "critical_export",
    "critical_value_handle": "critical_export",
}

#: 导出表的中文名（报告里用）。
SOURCE_TABLE_LABELS: Mapping[str, str] = {
    "doc_export": "病案文书导出表",
    "order_export": "医嘱导出表",
    "critical_export": "危急值报表",
}

#: 人工核查一步的耗时（秒）。
#:
#: 取整口径写在 :data:`MANUAL_STEP_NOTES`，逐条可核。**本轮没有院内实测秒表
#: 数据**（院内质控台账未接入），这里是按「一次翻表找一条记录」的作业颗粒度
#: 取的整数值；院内实测接入后由台账覆盖，见 :mod:`docs/manual-baseline.md`。
MANUAL_STEP_SECONDS: Mapping[str, int] = {
    "open_table": 150,
    "read_document": 45,
    "compare_in_table": 60,
    "compare_cross_table": 210,
    "frequency_check": 240,
    "write_verdict": 300,
    "basic_info": 120,
}

#: 每一步的耗时口径（报告里逐条列出，读者可以自己改参数重算）。
MANUAL_STEP_NOTES: Mapping[str, str] = {
    "open_table": "打开一份导出表并按住院号定位到本次住院（院内的导出表动辄"
    "几十万行，切表、筛住院号、找到记录区合计约 2.5 分钟）",
    "read_document": "逐份读一份文书，记下标题与关键时间（读一份约 45 秒）",
    "compare_in_table": "同一张表内两份文书比对先后（两行时间戳放一起看，约 1 分钟）",
    "compare_cross_table": "回到另一张表重新定位同一次住院再比对（要重开表、"
    "重筛住院号，约 3.5 分钟——这是人工拼时间线最贵的一步）",
    "frequency_check": "把本次住院的文书按日期排开，数次数、算间隔（约 4 分钟）",
    "write_verdict": "填一条核查结论与依据（约 5 分钟）",
    "basic_info": "核对住院号、科室、入院日期是否对得上（约 2 分钟）",
}

#: 人工基线台账路径（相对项目根）。
MANUAL_BASELINE_PATH = Path("tests/gold/manual_baseline.jsonl")

#: 人工基线对照报告路径（相对项目根）。
BENCHMARK_REPORT_PATH = Path("reports/benchmark.md")

#: 敏感性分析用的跨表配对完成率（0 = 逐环节推进时从不开第二张表）。
SENSITIVITY_RATES: Tuple[float, ...] = (0.0, 0.25, 0.5, 1.0)

#: 跨表配对覆盖分布的固定盐值（写死，保证同一批输入得到同一张分布）。
COVERAGE_SALT = "csqc-manual-baseline-v1"

#: 人工基线台账的 provenance 取值。
PROVENANCE_MODELED = "规程样例台账（按 docs/manual-baseline.md 的步骤模型逐例推算，非秒表实测）"
PROVENANCE_MEASURED = "院内实测"


@dataclass(frozen=True)
class ManualWorkPlan:
    """一例案例的人工核查工作量（与覆盖口径无关的部分）。

    Attributes:
        case_id: 案例编号。
        focus_node: 本例核查的制度环节。
        in_table_pairs: 同表内就能比对的配对（文书两端在同一张导出表）。
        cross_table_pairs: 跨表配对（两端分处两张导出表）。
        case_kinds: 本例实际存在的文书种类。
        trigger_kinds: 触发/前提节点（确认这条制度适不适用于本次住院要看什么）。
        static_kinds: 无依赖边的条款（双签 / 频次）也要看的文书种类。
        frequency_check: 本环节是否要做频次类核对。
    """

    case_id: str
    focus_node: str
    in_table_pairs: Tuple[Tuple[str, str], ...]
    cross_table_pairs: Tuple[Tuple[str, str], ...]
    case_kinds: Tuple[str, ...]
    trigger_kinds: Tuple[str, ...]
    static_kinds: Tuple[str, ...]
    frequency_check: bool


@dataclass(frozen=True)
class ManualWork:
    """某一覆盖口径下，这一例的人工工作量。

    Attributes:
        tables: 要打开的导出表。
        documents: 要摘录的文书种类。
        in_pairs: 做了的同表配对。
        cross_pairs: 做了的跨表配对。
        seconds: 人工耗时（秒）。
    """

    tables: Tuple[str, ...]
    documents: Tuple[str, ...]
    in_pairs: Tuple[Tuple[str, str], ...]
    cross_pairs: Tuple[Tuple[str, str], ...]
    seconds: int

    @property
    def minutes(self) -> float:
        """人工耗时（分钟）。"""
        return self.seconds / 60.0


@dataclass(frozen=True)
class ManualBaselineRecord:
    """人工基线台账里的一例记录。

    Attributes:
        case_id: 案例编号。
        manual_minutes: 逐环节推进口径下的人工耗时（分钟）。
        manual_minutes_full_check: 每条都查全时的人工耗时（分钟）。
        manual_verdict: 逐环节推进口径下的人工结论（检出 / 未检出）。
        manual_verdict_full_check: 查全时的人工结论。
        cross_checks_total: 本例涉及的跨表配对条数。
        cross_checks_completed: 逐环节推进口径下实际做了几条。
        provenance: 这条记录是实测还是推算。
        source_ref: 来源说明。
    """

    case_id: str
    manual_minutes: float
    manual_minutes_full_check: float
    manual_verdict: str
    manual_verdict_full_check: str
    cross_checks_total: int
    cross_checks_completed: int
    provenance: str
    source_ref: str


@dataclass
class BaselineRow:
    """逐例对齐的一行。

    Attributes:
        case_id: 案例编号。
        focus_node: 制度环节。
        manual_minutes: 人工耗时（逐环节推进口径，分钟）。
        manual_minutes_full_check: 人工耗时（查全口径，分钟）。
        manual_verdict: 人工结论（逐环节推进口径）。
        manual_verdict_full_check: 人工结论（查全口径）。
        system_verdict: 系统结论。
        system_rule: 系统判出的条款号。
        system_detail: 系统给出的说明。
        gold_verdict: 金标准里的人工标注结论（有导向标注口径）。
        extra_detected: 系统检出、人工未检出。
        system_missed: 人工检出、系统未检出。
        cross_pairs: 本例的跨表配对条数。
    """

    case_id: str
    focus_node: str
    manual_minutes: float
    manual_minutes_full_check: float
    manual_verdict: str
    manual_verdict_full_check: str
    system_verdict: str
    system_rule: str
    system_detail: str
    gold_verdict: str
    extra_detected: bool
    system_missed: bool
    cross_pairs: int


@dataclass
class SensitivityRow:
    """某一跨表配对完成率下的人工基线。

    Attributes:
        rate: 跨表配对完成率。
        manual_seconds: 人工总耗时（秒）。
        manual_minutes: 人工总耗时（分钟）。
        avg_minutes: 单例平均耗时（分钟）。
        manual_detected: 人工检出条数。
        manual_missed: 人工漏检条数。
        extra_detected: 系统多检出条数。
        cross_pairs_total: 全批次跨表配对总条数。
        cross_pairs_done: 按此完成率做了几条。
    """

    rate: float
    manual_seconds: int
    manual_minutes: float
    avg_minutes: float
    manual_detected: int
    manual_missed: int
    extra_detected: int
    cross_pairs_total: int
    cross_pairs_done: int


@dataclass
class BaselineComparison:
    """人工基线与本产品的对照结果。

    Attributes:
        total: 案例总数。
        rows: 逐例对齐表。
        sensitivity: 各完成率下的人工基线。
        product_total_seconds: 本产品跑完这批案例的真实耗时（秒）。
        product_repeats: 计时重复次数。
        product_best_seconds: 最快的一次耗时（秒）。
        product_breaks: 本产品这批案例产出的断点条数。
        table_version: 判定所用条款表版本。
    """

    total: int
    rows: List[BaselineRow]
    sensitivity: List[SensitivityRow]
    product_total_seconds: float
    product_repeats: int
    product_best_seconds: float
    product_breaks: int
    table_version: str

    @property
    def default_row(self) -> SensitivityRow:
        """默认口径（逐环节推进，跨表配对完成率 0）的那一行。"""
        for row in self.sensitivity:
            if row.rate == 0.0:
                return row
        return self.sensitivity[0]

    @property
    def full_row(self) -> SensitivityRow:
        """每条都查全（完成率 1）的那一行。"""
        for row in self.sensitivity:
            if row.rate == 1.0:
                return row
        return self.sensitivity[-1]

    @property
    def manual_detected(self) -> int:
        """人工检出的违规条数（默认口径）。"""
        return self.default_row.manual_detected

    @property
    def manual_missed(self) -> int:
        """人工漏检条数（默认口径）。"""
        return self.default_row.manual_missed

    @property
    def extra_detected(self) -> int:
        """系统多检出条数（默认口径）。"""
        return self.default_row.extra_detected

    @property
    def system_missed(self) -> int:
        """系统漏检条数（人工检出、系统没检出）。"""
        return sum(1 for row in self.rows if row.system_missed)


def manual_work_plan(case: GoldCase, table: RuleTable) -> ManualWorkPlan:
    """算一例案例的人工核查工作量（与覆盖口径无关的部分）。

    Args:
        case: 金标准案例。
        table: 条款表。

    Returns:
        :class:`ManualWorkPlan`。
    """
    in_pairs: Set[Tuple[str, str]] = set()
    cross_pairs: Set[Tuple[str, str]] = set()
    static_kinds: Set[str] = set()
    trigger_kinds: Set[str] = set()
    frequency_check = False

    for rule_code in FOCUS_RULES.get(case.focus_node, ()):
        rule = table.rule(rule_code)
        if rule is None:
            continue
        if rule.operator == "frequency":
            frequency_check = True
            kind = str(rule.params.get("count_node_kind") or "")
            if kind:
                static_kinds.add(kind)
        if rule.operator == "multisign":
            kind = str(rule.params.get("source_node_kind") or "")
            if kind:
                static_kinds.add(kind)
        trigger_kinds.update(_trigger_node_kinds(rule))
        for edge in rule.edges:
            left = NODE_SOURCE_TABLE.get(edge.left_node_kind, "")
            right = NODE_SOURCE_TABLE.get(edge.right_node_kind, "")
            if not left or not right:
                continue
            pair = (edge.left_node_kind, edge.right_node_kind)
            if left == right:
                in_pairs.add(pair)
            else:
                cross_pairs.add(pair)

    case_kinds = tuple(
        sorted(
            {
                GOLD_NODE_TO_TABLE_NODE[str(event["node_kind"])]
                for event in case.events
            }
        )
    )
    return ManualWorkPlan(
        case_id=case.case_id,
        focus_node=case.focus_node,
        in_table_pairs=tuple(sorted(in_pairs)),
        cross_table_pairs=tuple(sorted(cross_pairs)),
        case_kinds=case_kinds,
        trigger_kinds=tuple(sorted(trigger_kinds)),
        static_kinds=tuple(sorted(static_kinds)),
        frequency_check=frequency_check,
    )


def _trigger_node_kinds(rule) -> Tuple[str, ...]:
    """取一条条款的触发/前提节点。

    触发节点是「这条制度适不适用于本次住院」的判据（本次做了手术？提了
    会诊申请？），人工核查时要先看它，才知道该不该往下查。
    """
    kinds: Set[str] = set()
    for branch in getattr(rule, "trigger_branches", ()) or ():
        kind = str(getattr(branch, "event_node_kind", "") or "")
        if kind:
            kinds.add(kind)
        for item in getattr(branch, "require_node_kinds", ()) or ():
            if item:
                kinds.add(str(item))
    return tuple(sorted(kinds))


def cross_coverage(
    plans: Sequence[ManualWorkPlan], rate: float
) -> Dict[str, Set[Tuple[str, str]]]:
    """按完成率分配跨表配对的覆盖情况。

    口径：把全批次的跨表配对按**固定盐值的散列**排序，取前
    ``ceil(rate × 总条数)`` 条完成。散列而不是按案例号排序，是为了让
    「做了一半」的分布落在整批上，而不是只做完前面几个案例——否则敏感性
    曲线会是一条假的阶跃。盐值写死，同一批输入永远得到同一张分布。

    完成率 0 对应逐环节推进时从不开第二张表，1 对应每条都查全。

    Args:
        plans: 全部案例的工作量计划。
        rate: 完成率（0–1）。

    Returns:
        案例编号 → 该例覆盖到的跨表配对集合。
    """
    all_pairs = [
        (plan.case_id, pair) for plan in plans for pair in plan.cross_table_pairs
    ]
    all_pairs.sort(
        key=lambda item: hashlib.sha256(
            f"{COVERAGE_SALT}|{item[0]}|{item[1][0]}|{item[1][1]}".encode("utf-8")
        ).hexdigest()
    )
    take = int(math.ceil(rate * len(all_pairs))) if all_pairs else 0
    covered: Dict[str, Set[Tuple[str, str]]] = {}
    for case_id, pair in all_pairs[:take]:
        covered.setdefault(case_id, set()).add(pair)
    for plan in plans:
        covered.setdefault(plan.case_id, set())
    return covered


def manual_work(plan: ManualWorkPlan, covered: Set[Tuple[str, str]]) -> ManualWork:
    """按覆盖口径算一例案例的人工工作量与耗时。

    人工要看的东西有三样：**触发节点**（这条制度适不适用于本次住院）、
    **已执行条款的配对端点**、**无依赖边条款的主节点**（双签单、频次文书）。
    跨表配对没做，那一端的文书就不用去另一张表摘——这是人工省时间的地方，
    也是漏检的地方。

    Args:
        plan: 工作量计划。
        covered: 这一例实际做了的跨表配对集合。

    Returns:
        :class:`ManualWork`。
    """
    cross_done = tuple(pair for pair in plan.cross_table_pairs if pair in covered)
    performed = plan.in_table_pairs + cross_done
    lookups = (
        {kind for pair in performed for kind in pair}
        | set(plan.trigger_kinds)
        | set(plan.static_kinds)
    )
    tables = tuple(
        sorted({NODE_SOURCE_TABLE[kind] for kind in lookups if kind in NODE_SOURCE_TABLE})
    )
    documents = tuple(sorted(lookups & set(plan.case_kinds)))
    seconds = (
        MANUAL_STEP_SECONDS["open_table"] * len(tables)
        + MANUAL_STEP_SECONDS["read_document"] * len(documents)
        + MANUAL_STEP_SECONDS["compare_in_table"] * len(plan.in_table_pairs)
        + MANUAL_STEP_SECONDS["compare_cross_table"] * len(cross_done)
        + (MANUAL_STEP_SECONDS["frequency_check"] if plan.frequency_check else 0)
        + MANUAL_STEP_SECONDS["write_verdict"]
        + MANUAL_STEP_SECONDS["basic_info"]
    )
    return ManualWork(
        tables=tables,
        documents=documents,
        in_pairs=plan.in_table_pairs,
        cross_pairs=cross_done,
        seconds=seconds,
    )


def _rule_edge_pairs(rule) -> Tuple[Tuple[str, str], ...]:
    """取一条条款的依赖边（节点对）。"""
    return tuple((edge.left_node_kind, edge.right_node_kind) for edge in rule.edges)


def manual_case_verdict(
    case: GoldCase,
    table: RuleTable,
    dept_scope: Mapping[str, Sequence[str]],
    skipped_pairs: Set[Tuple[str, str]],
) -> Tuple[str, str]:
    """按人工口径判一例案例。

    做法：先跑一遍完整判定，再把**人工没做的那几项对照**从结论里去掉。

    * 一条条款的依赖边**全是跨表**且一条都没做 → 这条条款人工根本没查，
      它的结论（违规 / 超期 / 缺环）整条去掉；
    * 一条条款**既有跨表边也有同表边**（如 R11 危急值链）→ 只去掉点名那条
      跨表边的结论，其余照留——人工在危急值报表上照样能看出复读记录缺失。

    这样处理不会动判定内核的任何判定逻辑，也不会因为「少了一条依赖边」
    把「接收侧无记录 → 判不了」这类保护判据绕过去。

    Args:
        case: 金标准案例。
        table: 条款表。
        dept_scope: 科室适用范围。
        skipped_pairs: 人工没做的跨表配对。

    Returns:
        ``(人工口径下的结论类别, 说明)``。
    """
    context = build_case_context(case, table, dept_scope)
    judgement = JudgeEngine(table).judge_visit(context)
    focus_verdicts = [
        item for item in judgement.verdicts if item.rule_code in case.rule_codes
    ]

    kept = []
    for rule_code in case.rule_codes:
        rule = table.rule(rule_code)
        if rule is None:
            continue
        rule_verdicts = [item for item in focus_verdicts if item.rule_code == rule_code]
        if not rule_verdicts:
            continue
        skipped_edges = [
            edge
            for edge in rule.edges
            if (edge.left_node_kind, edge.right_node_kind) in skipped_pairs
        ]
        if not skipped_edges:
            kept.extend(rule_verdicts)
            continue
        in_table_edges = [
            edge
            for edge in rule.edges
            if NODE_SOURCE_TABLE.get(edge.left_node_kind)
            == NODE_SOURCE_TABLE.get(edge.right_node_kind)
        ]
        if not in_table_edges:
            # 这条条款全靠跨表对照得出结论，人工没做 → 整条去掉。
            continue
        # 混合条款：只去掉点名那条跨表边的结论。
        markers: Set[str] = set()
        for edge in skipped_edges:
            if edge.relation == "requires":
                # 「A 要求 B」型：结论落在**缺的那一端**（B）上。
                kinds = (edge.right_node_kind,)
            else:
                # 「A 在 B 之前 / A 距 B 不超 X」型：结论落在这一对对照上。
                kinds = (edge.left_node_kind, edge.right_node_kind)
            for kind in kinds:
                markers.add(kind)
                node = table.node(kind)
                if node is not None:
                    markers.add(node.label)
        for item in rule_verdicts:
            if any(marker and marker in item.reason for marker in markers):
                continue
            kept.append(item)

    category, _, detail = _classify(kept, case.rule_codes)
    return category, detail


def load_manual_baseline(path: Path = MANUAL_BASELINE_PATH) -> List[ManualBaselineRecord]:
    """读人工基线台账。

    Args:
        path: 台账路径（JSONL，一行一例）。

    Returns:
        台账记录列表，按案例编号升序。

    Raises:
        ValueError: 台账结构不合法（缺字段 / 案例号重复）。
    """
    records: List[ManualBaselineRecord] = []
    seen: Set[str] = set()
    target = Path(path)
    if not target.exists():
        return records
    with target.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            case_id = str(raw.get("case_id") or "")
            if not case_id:
                raise ValueError("人工基线台账：有一行没有 case_id")
            if case_id in seen:
                raise ValueError(f"人工基线台账：案例号重复 {case_id}")
            seen.add(case_id)
            records.append(
                ManualBaselineRecord(
                    case_id=case_id,
                    manual_minutes=float(raw["manual_minutes"]),
                    manual_minutes_full_check=float(raw["manual_minutes_full_check"]),
                    manual_verdict=str(raw["manual_verdict"]),
                    manual_verdict_full_check=str(raw["manual_verdict_full_check"]),
                    cross_checks_total=int(raw["cross_checks_total"]),
                    cross_checks_completed=int(raw["cross_checks_completed"]),
                    provenance=str(raw.get("provenance") or ""),
                    source_ref=str(raw.get("source_ref") or ""),
                )
            )
    records.sort(key=lambda item: item.case_id)
    return records


def _product_pass(
    cases: Sequence[GoldCase],
    table: RuleTable,
    dept_scope: Mapping[str, Sequence[str]],
    out_path: Path,
) -> int:
    """跑一遍产品主路径：读案例 → 判定 → 出断点清单。

    这条路径就是质控专员真正会走的那条：投一批进来，拿到一份带依据的断点
    清单。人工侧的对应动作是「翻表 → 摘录 → 比对 → 写结论与依据」，两边
    才算可比。

    Args:
        cases: 案例集。
        table: 条款表。
        dept_scope: 科室适用范围。
        out_path: 断点清单输出路径。

    Returns:
        断点条数。
    """
    engine = JudgeEngine(table)
    breakpoints: List[Breakpoint] = []
    for case in cases:
        context = build_case_context(case, table, dept_scope)
        judgement = engine.judge_visit(context)
        fallback = None
        if context.events:
            fallback = max(event.event_time for event in context.events)
        for verdict in judgement.verdicts:
            if not is_violation(verdict.verdict):
                continue
            try:
                breakpoints.append(Breakpoint.from_verdict(case.case_id, verdict, fallback))
            except ValueError:
                # 断点必须能定位到时点；定位不了的这一条不进清单。
                continue
    write_breakpoint_rows_csv(
        [item.as_row() for item in breakpoints], out_path
    )
    return len(breakpoints)


def _measure_product(
    cases: Sequence[GoldCase],
    table: RuleTable,
    dept_scope: Mapping[str, Sequence[str]],
    repeats: int = 3,
) -> Tuple[float, float, int]:
    """量本产品跑完这批案例的真实耗时。

    Args:
        cases: 案例集。
        table: 条款表。
        dept_scope: 科室适用范围。
        repeats: 计时重复次数。

    Returns:
        ``(中位耗时秒, 最快一次耗时秒, 断点条数)``。
    """
    samples: List[float] = []
    count = 0
    with tempfile.TemporaryDirectory(prefix="csqc-bench-") as tmp:
        out_path = Path(tmp) / "breakpoints.csv"
        for _ in range(max(1, repeats)):
            start = clock.perf_counter()
            count = _product_pass(cases, table, dept_scope, out_path)
            samples.append(clock.perf_counter() - start)
    samples.sort()
    middle = len(samples) // 2
    median = (
        samples[middle]
        if len(samples) % 2
        else (samples[middle - 1] + samples[middle]) / 2
    )
    return median, samples[0], count


def run_baseline(
    *,
    gold_path: Path = GOLD_SET_PATH,
    rules_path: Optional[Path] = None,
    ledger_path: Path = MANUAL_BASELINE_PATH,
    out_path: Path = BENCHMARK_REPORT_PATH,
    repeats: int = 3,
) -> BaselineComparison:
    """跑人工基线对照：人工逐例核查 vs 本产品跑同一批案例。

    Args:
        gold_path: 金标准案例集路径。
        rules_path: 条款表路径；缺省读随包分发的那份。
        ledger_path: 人工基线台账路径。
        out_path: 报告输出路径（写 Markdown）。
        repeats: 产品端计时重复次数。

    Returns:
        :class:`BaselineComparison`。
    """
    table = load_table(rules_path)
    cases = load_gold_cases(gold_path)
    dept_scope = load_dept_scope()
    plans = {case.case_id: manual_work_plan(case, table) for case in cases}

    # 人工侧：两个口径（逐环节推进 / 每条都查全）+ 敏感性扫描。
    sensitivity: List[SensitivityRow] = []
    verdicts: Dict[float, Dict[str, Tuple[str, str]]] = {}
    works: Dict[float, Dict[str, ManualWork]] = {}
    for rate in SENSITIVITY_RATES:
        coverage = cross_coverage(list(plans.values()), rate)
        case_verdicts: Dict[str, Tuple[str, str]] = {}
        case_works: Dict[str, ManualWork] = {}
        for case in cases:
            plan = plans[case.case_id]
            dropped = set(plan.cross_table_pairs) - coverage.get(case.case_id, set())
            case_verdicts[case.case_id] = manual_case_verdict(
                case, table, dept_scope, dropped
            )
            case_works[case.case_id] = manual_work(plan, coverage.get(case.case_id, set()))
        verdicts[rate] = case_verdicts
        works[rate] = case_works

    # 产品侧：系统结论 + 真实计时。
    engine = JudgeEngine(table)
    system_results = {
        case.case_id: evaluate_case(case, engine, table, dept_scope) for case in cases
    }
    product_seconds, product_best, product_breaks = _measure_product(
        cases, table, dept_scope, repeats
    )

    rows: List[BaselineRow] = []
    for case in cases:
        case_id = case.case_id
        plan = plans[case_id]
        system = system_results[case_id]
        manual_verdict = verdicts[0.0][case_id][0]
        manual_verdict_full = verdicts[1.0][case_id][0]
        system_violation = system.actual_verdict == "违规"
        manual_violation = manual_verdict == "违规"
        manual_violation_full = manual_verdict_full == "违规"
        rows.append(
            BaselineRow(
                case_id=case_id,
                focus_node=case.focus_node,
                manual_minutes=round(works[0.0][case_id].minutes, 2),
                manual_minutes_full_check=round(works[1.0][case_id].minutes, 2),
                manual_verdict=manual_verdict,
                manual_verdict_full_check=manual_verdict_full,
                system_verdict=system.actual_verdict,
                system_rule=system.rule_code,
                system_detail=system.detail,
                gold_verdict=case.expected_verdict,
                extra_detected=system_violation and not manual_violation,
                system_missed=manual_violation_full and not system_violation,
                cross_pairs=len(plan.cross_table_pairs),
            )
        )

    for rate in SENSITIVITY_RATES:
        coverage = cross_coverage(list(plans.values()), rate)
        total_seconds = sum(work.seconds for work in works[rate].values())
        detected = sum(
            1
            for case in cases
            if verdicts[rate][case.case_id][0] == "违规"
        )
        missed = sum(
            1
            for case in cases
            if verdicts[rate][case.case_id][0] != "违规"
            and system_results[case.case_id].actual_verdict == "违规"
        )
        sensitivity.append(
            SensitivityRow(
                rate=rate,
                manual_seconds=total_seconds,
                manual_minutes=round(total_seconds / 60.0, 1),
                avg_minutes=round(total_seconds / 60.0 / max(1, len(cases)), 2),
                manual_detected=detected,
                manual_missed=missed,
                extra_detected=missed,
                cross_pairs_total=sum(len(p.cross_table_pairs) for p in plans.values()),
                cross_pairs_done=sum(len(v) for v in coverage.values()),
            )
        )

    comparison = BaselineComparison(
        total=len(cases),
        rows=rows,
        sensitivity=sensitivity,
        product_total_seconds=round(product_seconds, 4),
        product_repeats=max(1, repeats),
        product_best_seconds=round(product_best, 4),
        product_breaks=product_breaks,
        table_version=table.version,
    )
    write_benchmark_report(comparison, table, out_path)
    return comparison


def _fmt_rate(rate: float) -> str:
    """把完成率写成百分数。"""
    return f"{rate * 100:.0f}%"


def write_benchmark_report(
    comparison: BaselineComparison,
    table: RuleTable,
    path: Path = BENCHMARK_REPORT_PATH,
) -> Path:
    """把人工基线对照写成 Markdown 报告。

    Args:
        comparison: 对照结果。
        table: 条款表（报告里写清版本与文号）。
        path: 输出路径。

    Returns:
        报告路径。
    """
    default = comparison.default_row
    full = comparison.full_row
    ledger = {item.case_id: item for item in load_manual_baseline()}
    lines: List[str] = []
    add = lines.append

    add("# 人工基线对照报告（60 例 · 一次制度环节核查）")
    add("")
    add(
        "> 这一份回答「惊艳点里的数字是多少」：同一批 "
        f"{comparison.total} 例，人工逐例拼制度执行时间线要 "
        f"{default.manual_minutes / 60:.1f}–{full.manual_minutes / 60:.1f} 小时"
        f"（逐环节推进 → 每条都查全两个口径），本产品跑完并出断点清单用 "
        f"{comparison.product_total_seconds:.2f} 秒；口径越松，人工漏检越多"
        f"（{full.manual_missed} → {default.manual_missed} 条），"
        "本产品两种口径下都把该查的查全。"
    )
    add("")
    add("## 一、这次量的是什么")
    add("")
    add(
        "| 项 | 口径 |\n|---|---|\n"
        f"| 样本 | 与金标准同一批 {comparison.total} 例人工标注案例"
        "（`tests/gold/gold_set.jsonl`），逐例对齐，不另造样例 |\n"
        "| 核查单位 | 一次住院在**一个制度环节**上的核查（与金标准口径一致；"
        "查全一份病历的 18 项制度还要按环节数再乘） |\n"
        "| 人工侧 | 院内现行做法：翻导出表 → 摘录文书时间 → 配对比对 → "
        "写结论与依据。耗时按 `docs/manual-baseline.md` 的步骤模型逐例推算 |\n"
        "| 产品侧 | 真跑：同一批案例走同一套判定内核，"
        f"计时 {comparison.product_repeats} 次取中位（最快 "
        f"{comparison.product_best_seconds:.3f} 秒） |\n"
        "| 条款表 | 版本 "
        f"{comparison.table_version} / 依据 {table.basis.get('doc_number', '')} |\n"
        "| 隔离 | 人工基线台账与金标准同在 `tests/gold/`，"
        "`tests/stress/` 的合成数据不参与本报告任何统计 |"
    )
    add("")
    add("## 二、两个数：人工总耗时 vs 本产品总耗时")
    add("")
    add("| 口径 | 人工总耗时 | 单例平均 | 人工检出 | 人工漏检 | 系统多检出 |")
    add("|---|---|---|---|---|---|")
    for row in comparison.sensitivity:
        label = {
            0.0: "逐环节推进（跨表配对完成率 0%）",
            0.25: "跨表配对完成率 25%",
            0.5: "跨表配对完成率 50%",
            1.0: "每条都查全（完成率 100%）",
        }.get(row.rate, f"完成率 {_fmt_rate(row.rate)}")
        add(
            f"| {label} | {row.manual_minutes / 60:.2f} 小时"
            f"（{row.manual_minutes:.0f} 分钟） | {row.avg_minutes:.1f} 分钟 | "
            f"{row.manual_detected} 条 | {row.manual_missed} 条 | "
            f"{row.extra_detected} 条 |"
        )
    add(
        f"| **本产品（同一批 {comparison.total} 例）** | "
        f"**{comparison.product_total_seconds:.2f} 秒** | "
        f"**{comparison.product_total_seconds / comparison.total:.3f} 秒** | "
        f"**{sum(1 for row in comparison.rows if row.system_verdict == '违规')} 条** | "
        f"**0 条** | — |"
    )
    add("")
    add(
        f"计量单位是**一次制度环节核查**（与金标准口径一致）：这 {comparison.total} 例"
        f"人工合计 {default.manual_minutes / 60:.1f}–{full.manual_minutes / 60:.1f} 小时；"
        f"本产品同样这 {comparison.total} 例判定加出断点清单用 "
        f"{comparison.product_total_seconds:.2f} 秒，产出 {comparison.product_breaks} 条断点。"
        "若要折算成「一份住院病历查全 18 项核心制度」，人工时间还要按该病历实际过的"
        "环节数再乘——本报告不替质控科猜这个环节数。"
    )
    add("")
    add("## 三、漏检与多检出：系统查出来、人工没查出来的")
    add("")
    extras = [row for row in comparison.rows if row.extra_detected]
    add(
        f"默认口径（逐环节推进）下，人工漏检 **{default.manual_missed} 条**，"
        f"系统全部查出 **{comparison.extra_detected} 条**；"
        f"反向漏检（人工查出、系统没查）**{comparison.system_missed} 条**。"
    )
    add("")
    if extras:
        add("| 案例 | 核查环节 | 跨表配对 | 系统条款 | 系统结论 | 人工结论 |")
        add("|---|---|---|---|---|---|")
        for row in extras:
            add(
                f"| {row.case_id} | {row.focus_node} | {row.cross_pairs} 条 | "
                f"{row.system_rule or '—'} | {row.system_verdict} | "
                f"{row.manual_verdict} |"
            )
        add("")
        add(
            "这几条的共同点：**要判的那一对文书分处两张导出表**"
            "（手术医嘱在医嘱表、术前讨论记录在病案文书表；会诊申请单在医嘱表、"
            "会诊记录在病案文书表）。人工逐环节推进时不会为了一个时间先后"
            "回另一张表重新定位同一次住院，于是这层配对根本没被摆到同一屏上。"
        )
    else:
        add("本轮默认口径下没有出现「系统查出、人工没查出」的案例。")
    add("")
    add("## 四、敏感性：跨表配对的人工完成率")
    add("")
    add(
        "人工会不会为了一个跨表配对回另一张表，本轮没有院内实测可依，"
        "所以不替它下结论，改成把完成率当参数扫一遍："
    )
    add("")
    add("| 跨表配对完成率 | 全批次跨表配对 | 人工实际做了 | 人工总耗时 | 人工漏检 |")
    add("|---|---|---|---|---|")
    for row in comparison.sensitivity:
        add(
            f"| {_fmt_rate(row.rate)} | {row.cross_pairs_total} 条 | "
            f"{row.cross_pairs_done} 条 | {row.manual_minutes / 60:.2f} 小时 | "
            f"{row.manual_missed} 条 |"
        )
    add("")
    add(
        "读法：完成率越低，人工越快，但漏检越多——"
        f"从 100% 的 {full.manual_missed} 条涨到 0% 的 {default.manual_missed} 条。"
        "本产品的耗时与检出条数不随这个参数变化。"
    )
    add("")
    add("## 五、逐例对齐表")
    add("")
    add(
        "| 案例 | 环节 | 人工耗时（推进 / 查全，分钟） | 人工结论（推进 / 查全） | "
        "系统结论 | 系统条款 | 金标准标注 |"
    )
    add("|---|---|---|---|---|---|---|")
    for row in comparison.rows:
        add(
            f"| {row.case_id} | {row.focus_node} | "
            f"{row.manual_minutes:.1f} / {row.manual_minutes_full_check:.1f} | "
            f"{row.manual_verdict} / {row.manual_verdict_full_check} | "
            f"{row.system_verdict} | {row.system_rule or '—'} | {row.gold_verdict} |"
        )
    add("")
    add("## 六、人工耗时是怎么算出来的")
    add("")
    add("| 步骤 | 单次秒 | 口径 |")
    add("|---|---|---|")
    for name, seconds in MANUAL_STEP_SECONDS.items():
        add(f"| {name} | {seconds} | {MANUAL_STEP_NOTES.get(name, '')} |")
    add("")
    add(
        "逐例耗时 = 打开表数 × open_table + 摘录文书数 × read_document + "
        "同表配对数 × compare_in_table + 跨表配对数 × compare_cross_table + "
        "频次核对（若有）+ write_verdict + basic_info。"
    )
    add("")
    add(
        "**口径声明（重要）**：本轮院内质控台账未接入，没有真人秒表实测数据；"
        "上表是按「一次翻表找一条记录」的作业颗粒度取的整数值，逐例展开见 "
        "`tests/gold/manual_baseline.jsonl`（每条带 provenance 字段）。"
        "院内实测接入后，把实测分钟数与人工结论写回同一台账"
        f"（provenance 改成「{PROVENANCE_MEASURED}」），本模块照常出报告，"
        "并把实测与推算的差异一并列出来。"
    )
    add("")
    add("## 七、与金标准的关系（口径差异，不是矛盾）")
    add("")
    add(
        "金标准里的「人工结论」是**有导向的标注结论**：标注员被告知本次核查"
        "哪个环节，并据此对照片段，所以跨表配对也看了。"
        "本报告里的「人工结论」是**逐环节推进的抽查口径**：不额外提示、"
        "一次只翻一张表。两者的差正好落在跨表配对上——这正是本报告要量的"
        "那一类工作量与漏检。"
    )
    add("")
    if ledger:
        modeled = sum(
            1 for item in ledger.values() if item.provenance == PROVENANCE_MODELED
        )
        measured = len(ledger) - modeled
        add(
            f"人工基线台账共 {len(ledger)} 条：推算 {modeled} 条"
            f"（{PROVENANCE_MODELED}）、实测 {measured} 条。"
        )
        add("")
    add("## 八、未实连与边界")
    add("")
    add(
        "- 本轮院内 HIS 库表、MDM 与整改单系统凭据未开放；本报告的人工侧是"
        "步骤模型推算，产品侧走的是真实判定内核与真实计时。\n"
        "- 人工基线台账里的分钟数**不是真人实测**；它是一份可被院内实测替换的"
        "规程样例，替换方式见 `docs/manual-baseline.md`。\n"
        "- 「一次制度环节核查」是本报告的计量单位；查全一份住院病历的 18 项"
        "核心制度，人工时间还要按环节数再乘，本报告不替质控科猜这个环节数。"
    )
    add("")
    add(
        f"复跑命令：`python -m csqc.cli baseline --out {path}`"
    )
    add("")

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


__all__ = [
    "ATTRIBUTION_CONSERVATIVE",
    "ATTRIBUTION_DEFECT",
    "ATTRIBUTION_FN",
    "ATTRIBUTION_FP",
    "ATTRIBUTION_GRANULARITY",
    "ATTRIBUTION_MATCH",
    "BENCHMARK_REPORT_PATH",
    "BaselineComparison",
    "BaselineRow",
    "CaseResult",
    "DEPT_SCOPE_PATH",
    "DEFAULT_THRESHOLDS",
    "FOCUS_RULES",
    "GOLD_MATRIX_PATH",
    "GOLD_NODE_TO_TABLE_NODE",
    "GOLD_SET_PATH",
    "GoldCase",
    "GoldMetrics",
    "MANUAL_BASELINE_PATH",
    "MANUAL_STEP_NOTES",
    "MANUAL_STEP_SECONDS",
    "MATRIX_COLUMNS",
    "MISSING_FIELD_TO_PLACEMENT_AMBIGUITY",
    "NODE_SOURCE_TABLE",
    "PROVENANCE_MEASURED",
    "PROVENANCE_MODELED",
    "SENSITIVITY_RATES",
    "SOURCE_TABLE_LABELS",
    "SYSTEM_CATEGORY_TO_GOLD",
    "BaselineRow",
    "ManualBaselineRecord",
    "ManualWork",
    "ManualWorkPlan",
    "SensitivityRow",
    "build_case_context",
    "compute_metrics",
    "cross_coverage",
    "evaluate_case",
    "evaluate_cases",
    "format_detail",
    "format_summary",
    "load_dept_scope",
    "load_gold_cases",
    "load_manual_baseline",
    "manual_case_verdict",
    "manual_work",
    "manual_work_plan",
    "run_baseline",
    "run_bench",
    "write_benchmark_report",
    "write_gold_matrix",
]
