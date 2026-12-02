"""人员双键绑定：MDM 人员主键 ↔ HIS 工号。

现场同一个人有两套编号：**主数据里的员工号**（MDM 人员主键）与
**HIS 里的工号**。文书事件上的 ``staff_code`` 可能是其中任意一套——

* 批次 xlsx 投递的表里写的是主数据员工号（质控科从主数据系统导的）；
* HIS 只读视图 ``v_ip_doc.staff_code`` 写的是 HIS 工号。

查房频次条款要判「级别医师每周至少查房一次」，就得知道这个人是不是级别
医师，也就是必须能把两套编号**绑到同一个人**。

**绑不上就不绑**：查不到、一对多、只有姓名相同——一律拒绝绑定并标黄
（相关判定转拒判，说明「因缺少 X 无法判定」），**绝不按姓名模糊匹配去猜**。
猜错的绑定会让「级别医师周次数」整条判错，而这种错在事后没人看得出来。

姓名只作展示与人工核对用，**不参与任何匹配**。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..models import NodeState, Verdict, VisitDocEvent

#: 绑定失败时写进判定的说明前缀（页面直接展示给质控员看）。
UNBOUND_REASON_PREFIX = "人员无法绑定"

#: 级别医师取值，与条款表 ``context_fields`` 里 ``staff_level`` 的取值一致。
STAFF_LEVELS: Tuple[str, ...] = ("chief", "vice_chief", "attending", "resident")


@dataclass(frozen=True)
class StaffRecord:
    """主数据里的一条人员记录。

    Attributes:
        staff_pk: MDM 人员主键（员工号）。
        his_code: HIS 工号；主数据里可能还没同步这一列，此时为空串。
        name: 姓名；**只作展示与人工核对，不参与匹配**。
        level: 医师级别，取值见 :data:`STAFF_LEVELS`。
        dept_code: 所属科室编码。
        active: 是否在职。
        effective_from: 生效日期（``YYYY-MM-DD``）。
    """

    staff_pk: str
    his_code: str
    name: str
    level: str
    dept_code: str
    active: bool = True
    effective_from: str = ""

    def as_dict(self) -> Dict[str, object]:
        """转成字典（落主数据快照与页面展示用）。"""
        return {
            "staff_pk": self.staff_pk,
            "his_code": self.his_code,
            "name": self.name,
            "level": self.level,
            "dept_code": self.dept_code,
            "active": self.active,
            "effective_from": self.effective_from,
        }


@dataclass(frozen=True)
class BoundStaff:
    """绑定成功后的一个人。

    Attributes:
        staff_pk: MDM 人员主键。
        his_code: HIS 工号。
        level: 医师级别。
        dept_code: 所属科室编码。
        matched_key: 本次是拿哪个键绑上的（主键或工号）。
    """

    staff_pk: str
    his_code: str
    level: str
    dept_code: str
    matched_key: str = ""

    @property
    def canonical_key(self) -> str:
        """规范键：优先 HIS 工号；没有工号时退回主键。"""
        return self.his_code or self.staff_pk


@dataclass(frozen=True)
class UnboundStaff:
    """一条绑不上人员的事件。

    Attributes:
        visit_no: 住院号。
        doc_id: 文书号 / 医嘱号。
        node_kind: 制度节点类型。
        key: 事件上带的键（主键或工号）。
        reason: 可读的绑定失败原因。
    """

    visit_no: str
    doc_id: str
    node_kind: str
    key: str
    reason: str

    def as_dict(self) -> Dict[str, str]:
        """转成字典（落审计与页面提示用）。"""
        return {
            "visit_no": self.visit_no,
            "doc_id": self.doc_id,
            "node_kind": self.node_kind,
            "key": self.key,
            "reason": self.reason,
        }


@dataclass
class BindingOutcome:
    """一次绑定的结果。

    Attributes:
        events: 绑定后的事件列表；``staff_code`` 已归一为 HIS 工号。
        unbound: 绑不上的事件清单（标黄用）。
        bound: 已绑定事件的键 → 人员。
    """

    events: List[VisitDocEvent] = field(default_factory=list)
    unbound: List[UnboundStaff] = field(default_factory=list)
    bound: Dict[str, BoundStaff] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """是否全部绑上（没有绑不上的事件）。"""
        return not self.unbound

    def level_of(self, key: str) -> Optional[str]:
        """按键取医师级别；绑不上返回 ``None``。"""
        person = self.bound.get(key)
        return person.level if person is not None else None


class StaffBindingTable:
    """人员双键绑定表。

    两套编号各建一张索引；**同一个键指向多个人时视为一对多，拒绝绑定**。

    Attributes:
        records: 全部人员记录。
    """

    def __init__(self, records: Iterable[StaffRecord]) -> None:
        """Args:
        records: 主数据里的人员记录。
        """
        self.records: List[StaffRecord] = list(records)
        self._by_pk: Dict[str, StaffRecord] = {}
        self._by_his_code: Dict[str, StaffRecord] = {}
        self._ambiguous: Dict[str, List[str]] = {}

        for record in self.records:
            if record.staff_pk:
                self._index(self._by_pk, record.staff_pk, record)
            if record.his_code:
                self._index(self._by_his_code, record.his_code, record)

    def _index(
        self,
        index: Dict[str, StaffRecord],
        key: str,
        record: StaffRecord,
    ) -> None:
        """往索引里放一条记录；撞键即记为歧义。"""
        existing = index.get(key)
        if existing is None:
            index[key] = record
            return
        if existing.staff_pk == record.staff_pk:
            return
        owners = self._ambiguous.setdefault(key, [existing.staff_pk])
        if record.staff_pk not in owners:
            owners.append(record.staff_pk)

    # —— 查询 ——

    def resolve(self, key: str) -> Optional[BoundStaff]:
        """按键取绑定结果。

        Args:
            key: 主键或 HIS 工号。

        Returns:
            :class:`BoundStaff`；查不到或一对多时返回 ``None``。
        """
        text = (key or "").strip()
        if not text:
            return None
        if text in self._ambiguous:
            return None
        record = self._by_pk.get(text) or self._by_his_code.get(text)
        if record is None:
            return None
        return BoundStaff(
            staff_pk=record.staff_pk,
            his_code=record.his_code,
            level=record.level,
            dept_code=record.dept_code,
            matched_key=text,
        )

    def level_of(self, key: str) -> Optional[str]:
        """按键取医师级别；绑不上返回 ``None``。"""
        person = self.resolve(key)
        return person.level if person is not None else None

    def dept_of(self, key: str) -> Optional[str]:
        """按键取所属科室编码；绑不上返回 ``None``。"""
        person = self.resolve(key)
        return person.dept_code if person is not None else None

    def ambiguous_keys(self) -> List[str]:
        """一对多的键清单（绑定时被拒绝的那部分）。"""
        return sorted(self._ambiguous)

    def explain_failure(self, key: str) -> str:
        """给出绑定失败的可读原因。"""
        text = (key or "").strip()
        if not text:
            return "事件未带工号"
        if text in self._ambiguous:
            owners = "、".join(self._ambiguous[text])
            return (
                f"{UNBOUND_REASON_PREFIX}：键 {text} 在主数据里对应多个人员记录"
                f"（{owners}），拒绝猜测"
            )
        return (
            f"{UNBOUND_REASON_PREFIX}：键 {text} 在主数据里查不到对应人员"
            "（HIS 工号与主数据员工号两套编号都对不上）"
        )


def bind_events(
    events: Sequence[VisitDocEvent],
    table: StaffBindingTable,
) -> BindingOutcome:
    """把事件上的人员键绑定到主数据人员。

    绑定成功的：``staff_code`` 归一为 **HIS 工号**（没有工号时退回主键），
    这样三条取数通道产出同一份事实时，逐字段可以直接相等。

    绑定失败的：**原样保留事件**（不丢），并记进 ``unbound`` 供标黄与转拒判。

    Args:
        events: 原始事件列表。
        table: 人员绑定表。

    Returns:
        :class:`BindingOutcome`。
    """
    outcome = BindingOutcome()
    for event in events:
        key = (event.staff_code or "").strip()
        if not key:
            # 事件没带工号（如批次清单里没有「书写人」列）：不是绑定失败，
            # 只是这条事实没有人员信息。
            outcome.events.append(event)
            continue

        person = table.resolve(key)
        if person is None:
            outcome.unbound.append(
                UnboundStaff(
                    visit_no=event.visit_no,
                    doc_id=event.doc_id,
                    node_kind=event.node_kind,
                    key=key,
                    reason=table.explain_failure(key),
                )
            )
            outcome.events.append(event)
            continue

        outcome.bound[event.doc_id] = person
        outcome.events.append(
            VisitDocEvent(
                visit_no=event.visit_no,
                doc_id=event.doc_id,
                node_kind=event.node_kind,
                event_time=event.event_time,
                staff_code=person.canonical_key,
                template_code=event.template_code,
                amend_flag=event.amend_flag,
                source_ref=event.source_ref,
            )
        )
    return outcome


def unbound_reject_verdicts(
    outcome: BindingOutcome,
    *,
    rule_code: str,
    rule_clause: str,
    node_kind: str = "",
) -> List[Verdict]:
    """把绑不上人员的事件转成**拒判**结论。

    人员绑不上就没法判「级别医师每周至少查房一次」——系统没判出来 ≠ 系统
    判为不违规，所以结论落 :data:`~csqc.models.NodeState.REJECTED`，并写清
    缺的是哪个键。

    Args:
        outcome: 绑定结果。
        rule_code: 条款号。
        rule_clause: 条款号全文。
        node_kind: 被判的制度节点类型；缺省取事件自己的节点类型。

    Returns:
        :class:`~csqc.models.Verdict` 列表（每个绑不上的事件一条）。
    """
    verdicts: List[Verdict] = []
    for item in outcome.unbound:
        verdicts.append(
            Verdict(
                rule_code=rule_code,
                rule_clause=rule_clause,
                node_kind=node_kind or item.node_kind,
                verdict=NodeState.REJECTED.value,
                basis_clause="",
                doc_id=item.doc_id,
                missing_fields=("staff_level",),
                reason=item.reason,
            )
        )
    return verdicts


__all__ = [
    "BoundStaff",
    "BindingOutcome",
    "STAFF_LEVELS",
    "StaffBindingTable",
    "StaffRecord",
    "UNBOUND_REASON_PREFIX",
    "UnboundStaff",
    "bind_events",
    "unbound_reject_verdicts",
]
