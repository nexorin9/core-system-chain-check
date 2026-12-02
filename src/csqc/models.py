"""内部数据模型。

本模块只定义四种结构与两套状态词汇：

* :class:`VisitDocEvent` —— 一条制度事件（文书 / 医嘱 / 危急值）；
* :class:`EdgeType` —— 依赖边的类型三元组（制度链的「边」）；
* :class:`Verdict` —— 一条判定结论（合规 / 倒挂 / 缺环 / 拒判 / 补记标记）；
* :class:`Breakpoint` —— 一条待人工核对的断点（进断点清单与页面）。

以及两套状态词汇：

* :class:`NodeState` —— **制度节点**状态：未发生 / 已发生 / 补记 / 倒挂 / 拒判；
* :class:`BreakpointState` —— **断点**状态：detected → confirmed → issued →
  rectifying → closed，另有 rejected。

三种取数形态（批次 xlsx 文件投递 / HIS 只读视图 / MDM 主数据接口）都产出同一套
:class:`VisitDocEvent`，因此后续的判定内核不需要知道事件是从哪条路进来的。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import List, Mapping, Optional, Tuple

#: 断点清单（CSV / 页面表格）的固定列顺序，判定期与出定期共用。
BREAKPOINT_COLUMNS: Tuple[str, ...] = (
    "visit_no",
    "rule_code",
    "rule_clause",
    "node_kind",
    "doc_id",
    "doc_time",
    "expected_time_field",
    "verdict",
    "basis_clause",
)


class NodeState(str, Enum):
    """制度节点状态。

    「拒判」与「已发生 / 倒挂」是**并列**的第五种状态，不是第三种的子类：
    系统没判出来 ≠ 系统判为不违规。两者在断点清单与页面上必须分开显示。
    """

    NOT_HAPPENED = "未发生"
    HAPPENED = "已发生"
    AMENDED = "补记"
    INVERTED = "倒挂"
    REJECTED = "拒判"

    @classmethod
    def values(cls) -> List[str]:
        """返回全部状态取值（页面下拉与测试断言用）。"""
        return [item.value for item in cls]


class BreakpointState(str, Enum):
    """断点状态机。

    状态**只由人推进**，数据不自动推进：服务可以算出断点，但不能替质控员
    确认，更不能替质控员关单。
    """

    DETECTED = "detected"
    CONFIRMED = "confirmed"
    ISSUED = "issued"
    RECTIFYING = "rectifying"
    CLOSED = "closed"
    REJECTED = "rejected"

    @classmethod
    def values(cls) -> List[str]:
        """返回全部状态取值（页面筛选与测试断言用）。"""
        return [item.value for item in cls]


#: 断点状态的中文标签（页面、错误消息、权限矩阵说明都用这一份）。
STATE_LABELS: Mapping[str, str] = {
    BreakpointState.DETECTED.value: "待确认",
    BreakpointState.CONFIRMED.value: "已确认",
    BreakpointState.ISSUED.value: "已开单",
    BreakpointState.RECTIFYING.value: "整改中",
    BreakpointState.CLOSED.value: "已关闭",
    BreakpointState.REJECTED.value: "已驳回",
}


class Relation:
    """依赖边的关系名。

    条款表 YAML 里直接写这些字符串；它们是「边类型三元组」的中间项。
    """

    #: 偏序：左必须在右之前（左晚于右即倒挂）。
    PRECEDES = "precedes"
    #: 依赖：右必须存在（缺右即缺环）。
    REQUIRES = "requires"
    #: 时限：右须在左之后的阈值窗口内出现。
    WITHIN = "within"
    #: 双签：同一份文书上须有两个不同人员签署。
    SIGNED_BY = "signed_by"


@dataclass(frozen=True)
class VisitDocEvent:
    """一次住院下的一条文书 / 医嘱事件。

    字段集合是三条取数适配层的统一契约，任何新增字段都必须同步三条适配层，
    否则三路一致性测试会失败。

    Attributes:
        visit_no: 住院号（已去补零、去科学计数法）。
        doc_id: 文书号或医嘱号，同一次住院内唯一。
        node_kind: 制度节点类型，如 ``preop_discussion`` / ``surgery_order``。
        event_time: 事件发生时间，语义由条款表声明的 ``time_field`` 决定。
        staff_code: 书写人 / 开立人工号；批次清单不带此列时为空串。
        template_code: 文书模板码；批次清单不带此列时为空串。
        amend_flag: 是否为补记 / 修订记录；补记只标记，不据此判违规。
        source_ref: 事件来源指针，可回指到原始文件与行号。
    """

    visit_no: str
    doc_id: str
    node_kind: str
    event_time: datetime
    staff_code: str
    template_code: str
    amend_flag: bool
    source_ref: str


@dataclass(frozen=True)
class EdgeType:
    """依赖边的类型三元组。

    一次住院的制度执行链是**异构图**：顶点是制度事件，边是条款声明的
    「谁必须在谁之前 / 谁要求谁存在」。边的类型用三元组表达：

    * ``from_kind`` —— 起点制度节点；
    * ``relation`` —— 关系（偏序 ``precedes`` / 依赖 ``requires`` /
      时限 ``within`` / 双签 ``signed_by``）；
    * ``to_kind`` —— 终点制度节点。

    三元组不是平铺的三条独立边：查房链、手术链、会诊链、危急值链分桶存，
    互不串扰。

    Attributes:
        from_kind: 起点制度节点类型。
        relation: 关系名，见 :class:`Relation`。
        to_kind: 终点制度节点类型。
    """

    from_kind: str
    relation: str
    to_kind: str

    def as_tuple(self) -> Tuple[str, str, str]:
        """转成可哈希三元组，用于建图时的边去重与分桶计数。"""
        return (self.from_kind, self.relation, self.to_kind)


@dataclass(frozen=True)
class EvidenceRef:
    """一条可回指的证据。

    有些结论**没有单一文书可指**：查房频次不足，指不出「哪一份文书写错了」，
    只能指出「哪一天、缺了几次、那天已经记了哪几场」。这类结论要能核对，
    就得把当天（或当周）实际记到的查房逐条带上——文书号、文书时间、书写人、
    医师级别、来源指针，页面上一键点回原文行。

    Attributes:
        doc_id: 文书号（回指原文行用）。
        doc_time: 文书时间。
        staff_code: 书写人 / 查房人工号。
        staff_level: 医师级别（来自院内主数据）；查房频次判定靠它区分
            「级别医师查房」。
        source_ref: 来源指针（回指原始文件与行号）。
        note: 补充说明，例如「补记，不计入频次」。
    """

    doc_id: str = ""
    doc_time: Optional[datetime] = None
    staff_code: str = ""
    staff_level: str = ""
    source_ref: str = ""
    note: str = ""


@dataclass(frozen=True)
class ChainEvidence:
    """缺环归因证据：一个根因断点牵连出的连锁缺环路径。

    「住院手术必须有术前讨论，术前讨论之后又要有知情同意」——缺掉术前讨论，
    知情同意这一环也就跟着断了。这条路径要能让质控员看懂**少了几环**、
    **先补哪一环**，所以它挂在根因断点上，而不是拆成几条互不相干的断点。

    Attributes:
        root_node_kind: 根因节点类型（链条上第一个缺失的环节）。
        root_label: 根因节点的院内标签，如「术前讨论记录」。
        missing_path: 依次缺失的节点类型，根因在前。
        collateral_node_kinds: 由根因连带带出的下游缺失节点。
        minimal_action: 可独立成立的最小整改项说明（人工确认时按它开单）。
        rule_codes: 链条各环的条款号，按链序排列。
    """

    root_node_kind: str
    root_label: str
    missing_path: Tuple[str, ...] = ()
    collateral_node_kinds: Tuple[str, ...] = ()
    minimal_action: str = ""
    rule_codes: Tuple[str, ...] = ()

    @property
    def is_chain(self) -> bool:
        """是否牵连出下游缺环（单环缺失时为假）。"""
        return bool(self.collateral_node_kinds)


@dataclass(frozen=True)
class Verdict:
    """一条判定结论。

    判定内核的每个算子产出 :class:`Verdict`；只有结论是「倒挂 / 缺环」这类
    需要人工核对的才转成 :class:`Breakpoint` 进清单。

    Attributes:
        rule_code: 条款号，如 ``R1``。
        rule_clause: 条款号全文，如「八、术前讨论制度 · 第 3 条」。
        node_kind: 被判的制度节点类型。
        verdict: 结论取值，取 :class:`NodeState` 的取值之一。
        basis_clause: 依据串（条款号 + 原文摘录），写进断点清单。
        doc_id: 作为判定依据的文书号；无单一依据时为空串。
        doc_time: 作为判定依据的事件时间。
        expected_time_field: 该结论期望比对的时间字段名。
        missing_fields: 拒判时缺哪个字段；非拒判时为空元组。
        reason: 拒判 / 补记标记的说明，直接显示在页面上。
        evidence: 可回指的证据条目；「指不出单一文书」的结论（频次不足）
            靠它把当天实际记到的查房逐条带出来。
        chain_evidence: 缺环归因证据；缺环结论牵连出下游几环时非空。
        table_version: 判定时所用的条款表版本；按事件时间选版本时，同一次
            住院的不同条款可能落在不同版本上。留空表示未记录版本（框架算子
            的结论，或未走版本索引的旧数据）。
    """

    rule_code: str
    rule_clause: str
    node_kind: str
    verdict: str
    basis_clause: str
    doc_id: str = ""
    doc_time: Optional[datetime] = None
    expected_time_field: str = ""
    missing_fields: Tuple[str, ...] = ()
    reason: str = ""
    evidence: Tuple[EvidenceRef, ...] = ()
    chain_evidence: Optional[ChainEvidence] = None
    table_version: str = ""

    @property
    def is_rejected(self) -> bool:
        """是否为「拒判」——系统没判出来，须人工判。"""
        return self.verdict == NodeState.REJECTED.value

    @property
    def is_amended(self) -> bool:
        """是否为「补记」——只标记，不判违规。"""
        return self.verdict == NodeState.AMENDED.value


@dataclass(frozen=True)
class Breakpoint:
    """一条待人工核对的断点。

    每条断点都必须能回答三个问题：哪个住院、哪条制度、依据哪一条款。
    """

    visit_no: str
    rule_code: str
    rule_clause: str
    node_kind: str
    doc_id: str
    doc_time: datetime
    expected_time_field: str
    verdict: str
    basis_clause: str
    chain_evidence: Optional[ChainEvidence] = None
    clause_version: str = ""

    def as_row(self) -> List[str]:
        """转成断点清单的一行（列序见 :data:`BREAKPOINT_COLUMNS`）。"""
        return [
            self.visit_no,
            self.rule_code,
            self.rule_clause,
            self.node_kind,
            self.doc_id,
            self.doc_time.strftime("%Y-%m-%d %H:%M:%S"),
            self.expected_time_field,
            self.verdict,
            self.basis_clause,
        ]

    @classmethod
    def from_verdict(
        cls,
        visit_no: str,
        verdict: Verdict,
        fallback_time: Optional[datetime] = None,
    ) -> "Breakpoint":
        """从一条判定结论生成断点。

        Args:
            visit_no: 住院号。
            verdict: 判定结论。
            fallback_time: 结论未带证据时间时用的兜底时间。

        Raises:
            ValueError: 结论既没带证据时间也没给兜底时间（断点必须能定位到时点）。
        """
        doc_time = verdict.doc_time or fallback_time
        if doc_time is None:
            raise ValueError(
                f"断点 {verdict.rule_code} 缺少证据时间，无法定位到具体时点"
            )
        return cls(
            visit_no=visit_no,
            rule_code=verdict.rule_code,
            rule_clause=verdict.rule_clause,
            node_kind=verdict.node_kind,
            doc_id=verdict.doc_id,
            doc_time=doc_time,
            expected_time_field=verdict.expected_time_field,
            verdict=verdict.verdict,
            basis_clause=verdict.basis_clause,
            chain_evidence=verdict.chain_evidence,
            clause_version=verdict.table_version,
        )
