"""拒判队列：系统没判出来的那部分。

拒判是**特性不是缺陷**。七类判不了分支（急诊豁免标志 / 会诊紧急度 / 院内
日历或医师级别 / 危急值通知医师事件源 / 手术分级 / 归位不确定 / 字段缺失）
一律进「待人工判定」队列，页面上写明**因缺少 X 无法判定**，与「判为不违规」
分开显示。

三条纪律：

* 拒判**不产生**断点——它进的是另一条队列，不会混进整改单；
* 每条拒判都带**缺哪个字段**，让人知道「补一个字段就能判」，把拒判变成
  可推进的工单而不是死路；
* 拒判原因用**固定词汇表**（:data:`REJECT_REASONS`），不临时造词，否则
  页面上会出现「因缺少急诊豁免标志」与「因缺少急诊标志」两种说法。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping, Optional, Sequence

from ..models import EvidenceRef, Verdict
from .verdicts import AMEND_BASIS, VERDICT_AMENDED, VERDICT_REJECTED, is_violation


@dataclass(frozen=True)
class RejectReason:
    """一类拒判原因。

    Attributes:
        key: 原因键（与金标准案例集的 ``missing_field`` 词汇一致）。
        label: 院内口语标签，页面上直接显示。
    """

    key: str
    label: str


#: 拒判原因词汇表。
#:
#: 键与质控科金标准案例集（``tests/gold/case_schema.json``）里的
#: ``missing_field`` 枚举对齐，两边对得上，拒判原因才能自动归因。
REJECT_REASONS: Mapping[str, RejectReason] = {
    "emergency_flag": RejectReason("emergency_flag", "急诊手术豁免标志"),
    "consult_urgency": RejectReason("consult_urgency", "会诊紧急度"),
    "surgery_level": RejectReason("surgery_level", "手术分级"),
    "critical_notify_source": RejectReason(
        "critical_notify_source", "危急值通知医师事件源"
    ),
    "staff_level": RejectReason("staff_level", "医师级别"),
    "critical_patient_flag": RejectReason("critical_patient_flag", "急危重患者标志"),
    "night_or_emergency": RejectReason("night_or_emergency", "夜间或紧急情形标志"),
    "calendar": RejectReason("calendar", "院内工作日历"),
    "placement_ambiguous": RejectReason("placement_ambiguous", "归位不确定"),
    "signature_source": RejectReason("signature_source", "签名字段来源"),
    "signature_staff_code": RejectReason("signature_staff_code", "签字人工号"),
    "signature_time": RejectReason("signature_time", "签字时间"),
    "transfer_record": RejectReason("transfer_record", "跨院转入记录"),
    "clinical_side_record": RejectReason(
        "clinical_side_record", "危急值接收侧记录"
    ),
    "missing_field": RejectReason("missing_field", "字段缺失"),
    "amended_record": RejectReason("amended_record", "补记记录"),
    "record_time_check": RejectReason("record_time_check", "可核对的记录时间"),
    "clause_table_version": RejectReason(
        "clause_table_version", "适用版本的条款表"
    ),
}

#: 现场字段名 → 拒判原因键。
#:
#: 条款表里的上下文字段名（``emergency_surgery_flag`` / ``surgery_grade``）
#: 与金标准案例集里的缺失字段名（``emergency_flag`` / ``surgery_level``）
#: 不同，判定的缺口要能对上金标准的口径，所以这里做一次别名归一。
REJECT_REASON_ALIASES: Mapping[str, str] = {
    "emergency_surgery_flag": "emergency_flag",
    "surgery_grade": "surgery_level",
    "work_calendar": "calendar",
    "physician_level": "staff_level",
}


def canonical_reason_key(key: str) -> str:
    """把拒判原因键归一到词汇表口径。"""
    if key in REJECT_REASONS:
        return key
    return REJECT_REASON_ALIASES.get(key, key)

#: 事件源不可用的制度节点类型 → 拒判原因键。
#:
#: 「取不到」与「这次没发生」是两回事：危急值通知医师事件源未接入院内系统，
#: 是**取数问题**，判成缺环会把数据缺口算到科室头上。
SOURCE_REJECT_BY_NODE_KIND: Mapping[str, str] = {
    "critical_value_notify": "critical_notify_source",
}


def reason_label(key: str) -> str:
    """取拒判原因的院内口语标签；未登记的键原样返回。"""
    canonical = canonical_reason_key(key)
    reason = REJECT_REASONS.get(canonical)
    return reason.label if reason is not None else canonical


def format_reason(missing_fields: Sequence[str], detail: str = "") -> str:
    """拼出可直接上屏的拒判说明。

    Args:
        missing_fields: 缺失字段的原因键列表。
        detail: 补充说明（可选）。

    Returns:
        形如「因缺少 急诊手术豁免标志 无法判定」的说明串。
    """
    labels = "、".join(reason_label(key) for key in missing_fields) or "关键字段"
    text = f"因缺少 {labels} 无法判定"
    if detail:
        text = f"{text}（{detail}）"
    return text


def make_reject(
    *,
    rule_code: str,
    rule_clause: str,
    basis_clause: str,
    node_kind: str = "",
    missing_fields: Sequence[str] = (),
    detail: str = "",
    doc_id: str = "",
    doc_time: Optional[datetime] = None,
    expected_time_field: str = "",
) -> Verdict:
    """造一条拒判结论。

    Args:
        rule_code: 条款号；与具体条款无关的拒判（如归位不确定）留空。
        rule_clause: 条款定位。
        basis_clause: 条款依据串。
        node_kind: 相关制度节点类型。
        missing_fields: 缺失字段的原因键列表。
        detail: 补充说明。
        doc_id: 相关文书号。
        doc_time: 相关文书时间。
        expected_time_field: 期望比对的时间口径。

    Returns:
        :class:`~csqc.models.Verdict`，结论为「拒判」。
    """
    return Verdict(
        rule_code=rule_code,
        rule_clause=rule_clause,
        node_kind=node_kind,
        verdict=VERDICT_REJECTED,
        basis_clause=basis_clause,
        doc_id=doc_id,
        doc_time=doc_time,
        expected_time_field=expected_time_field,
        missing_fields=tuple(
            canonical_reason_key(key) for key in missing_fields
        ),
        reason=format_reason(missing_fields, detail),
    )


def make_amended(
    *,
    rule_code: str = "",
    rule_clause: str = "",
    basis_clause: str = "",
    node_kind: str = "",
    doc_id: str = "",
    doc_time: Optional[datetime] = None,
    expected_time_field: str = "",
    detail: str = "",
    evidence: Sequence[EvidenceRef] = (),
) -> Verdict:
    """造一条**补记标记**结论。

    补记是判不了清单 R18 的一项：官方文件未规定补记是否违规，所以产品
    **只标记、不判违规**。但它也不是「合规」——这一环究竟是当场做了还是
    事后补的，得由人看。

    因此补记标记走**待人工判定队列**（:attr:`~csqc.judge.engine.VisitJudgement.pending_human`），
    与拒判同列、不同类：拒判是「因缺少 X 无法判定」，补记是「这一环是补记，
    官方没给判违规的界」。两者都进人工队列，都不进断点清单。

    Args:
        rule_code: 条款号；框架算子产生的标记留空。
        rule_clause: 条款定位。
        basis_clause: 条款依据串。
        node_kind: 相关制度节点类型。
        doc_id: 相关文书号。
        doc_time: 相关文书时间。
        expected_time_field: 该环节比对用的时间口径。
        detail: 补充说明（写清是依赖边的哪一侧、还是整个环节）。
        evidence: 可回指的证据条目。

    Returns:
        :class:`~csqc.models.Verdict`，结论为「补记」。
    """
    reason = f"该制度环节为补记记录，{AMEND_BASIS}"
    if detail:
        reason = f"{reason}（{detail}）"
    return Verdict(
        rule_code=rule_code,
        rule_clause=rule_clause,
        node_kind=node_kind,
        verdict=VERDICT_AMENDED,
        basis_clause=basis_clause,
        doc_id=doc_id,
        doc_time=doc_time,
        expected_time_field=expected_time_field,
        missing_fields=("amended_record",),
        reason=reason,
        evidence=tuple(evidence),
    )


def downgrade_to_reject(
    verdict: Verdict,
    missing_fields: Iterable[str],
    detail: str = "",
) -> Verdict:
    """把一条违规结论降级成拒判。

    场景：条款声明了豁免条件，但**豁免标志这个字段本身没取到**。此时既不能
    判违规（可能命中豁免），也不能判合规（可能没命中），只能拒判。

    Args:
        verdict: 原结论。
        missing_fields: 缺失字段的原因键列表。
        detail: 补充说明。

    Returns:
        拒判结论；原结论非违规时原样返回。
    """
    if not is_violation(verdict.verdict):
        # 合规 / 补记 / 已拒判的结论不需要降级。
        return verdict
    return Verdict(
        rule_code=verdict.rule_code,
        rule_clause=verdict.rule_clause,
        node_kind=verdict.node_kind,
        verdict=VERDICT_REJECTED,
        basis_clause=verdict.basis_clause,
        doc_id=verdict.doc_id,
        doc_time=verdict.doc_time,
        expected_time_field=verdict.expected_time_field,
        missing_fields=tuple(
            canonical_reason_key(key) for key in missing_fields
        ),
        reason=format_reason(missing_fields, detail),
    )
