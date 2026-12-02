"""双签与多人签署算子。

条款判的是**两个不同的人签了字**，不是「有一条签字记录」：

* 交接班专册要交班人与接班人**共同签字**（值班和交接班制度 · 第 8 条）；
* 危急值报出前要**双人核对并签字**（危急值报告制度 · 第 3 条）。

七条纪律：

1. **逐份文书判，不按住院汇总判** —— 交接班一班一次、危急值一次报出一份核对
   记录，两份文书各签各的。把一次住院里所有交接班记录的签字凑在一起数，
   会把「这一班只有交班人签、下一班只有接班人签」当成双签齐全——这是**假
   阴性**，比误报更难发现，因为页面上看不出问题。
2. **同一人签两次不算双签** —— 一个工号占了两边角色，说明是一个人签了两次，
   按缺签处理，并把工号与两个角色点名写进结论。
3. **签名字段来源缺失就拒判** —— 文书上根本没有签名信息（取数没取到），
   既不能判「没签」也不能判「签了」，进待人工判定队列，并写明**缺哪个角色
   的确认**（「无法确认 接班人 是否签字」）。
4. **签名来源取到了但一份签名都没有，就是没签** —— 取数层明确声明该文书的
   签名字段已取到（``signature_sources``），此时零签名判缺签；没声明时按
   「取不到」处理，拒判——不拿数据问题去问责科室。
5. **角色名按白名单归一** —— 现场导出表里写「接班」「接班医师」都指接班人，
   别名写在条款表 ``params.role_aliases`` 里，代码不写死；认不出来的角色
   不猜，只在说明里报一句「另有 N 个签字角色未在条款中登记」。
6. **签字人工号为空就不判** —— 有签名行却没有工号，无法确认是不是两个人，
   拒判（缺 签字人工号），既不判缺签也不判合规。
7. **「报出前」这类时序要求，条款表声明了才判** —— R10 要求双人核对签字
   在危急值报告发出**之前**完成。签名时间不在最小数据格式内，取到了就比、
   取不到就在说明里写明本项本次不判（条款可用 ``require_sign_time`` 改成
   缺时间即拒判）。

每条缺签 / 倒挂结论都带 **evidence**：已有签字的 ``doc_id`` 与签字时间、
签字人工号，页面上一键回指文书行；结论正文写清**缺哪个角色的签字**。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..models import EvidenceRef, Verdict
from ..rules.schema import RuleSpec
from .conditional import OperatorOutcome
from .context import Signer, VisitContext
from .reject import make_amended, make_reject
from .timefield import node_label, resolve_event_time
from .verdicts import VERDICT_INVERSION, VERDICT_MISSING_SIGN

#: 签名来源已取到（取数层明确声明）。
SIGNATURE_SOURCE_OK = "ok"
#: 签名来源没取到。
SIGNATURE_SOURCE_MISSING = "missing"


@dataclass(frozen=True)
class SignBefore:
    """「签字必须在某件事之前完成」这类时序要求。

    条款表 ``params.sign_before`` 声明它；代码不写死哪条条款有这种要求。

    Attributes:
        node_kind: 参照制度节点类型（如危急值报告）。
        time_field: 参照侧时间口径字段名。
        label: 参照侧的院内口语标签，写进说明。
        require_sign_time: 签字时间取不到时是否拒判。为假时只跳过这一项，
            并在说明里写明本项本次不判。
    """

    node_kind: str
    time_field: str
    label: str = ""
    require_sign_time: bool = False


@dataclass(frozen=True)
class MatchedSignature:
    """一条归位到条款角色上的签名。

    Attributes:
        role: 条款表口径的角色键。
        staff_code: 签字人工号。
        sign_time: 签字时刻；取数层没给时为空。
        doc_id: 签名所在文书号。
        source_ref: 来源指针（回指原始文件与行号）。
    """

    role: str
    staff_code: str
    sign_time: Optional[datetime]
    doc_id: str
    source_ref: str = ""


def _role_labels(rule: RuleSpec) -> Mapping[str, str]:
    """取条款声明的角色 → 院内口语标签映射。"""
    labels = rule.params.get("role_labels")
    return labels if isinstance(labels, Mapping) else {}


def _role_label(rule: RuleSpec, role: str) -> str:
    """取单个角色的院内口语标签；条款没登记就用角色键本身。"""
    return str(_role_labels(rule).get(role, role))


def _role_aliases(rule: RuleSpec) -> Mapping[str, str]:
    """取条款声明的现场角色名 → 角色键别名表。"""
    aliases = rule.params.get("role_aliases")
    return aliases if isinstance(aliases, Mapping) else {}


def _role_keys(rule: RuleSpec) -> Tuple[str, ...]:
    """取条款声明的签署角色键。"""
    roles = rule.params.get("roles") or ()
    return tuple(str(item) for item in roles)


def resolve_role_key(
    text: str,
    role_keys: Sequence[str],
    labels: Mapping[str, str],
    aliases: Mapping[str, str],
) -> str:
    """把现场签名角色名归一到条款表角色键。

    归一只走**白名单**：角色键本身、条款表登记的院内口语标签、条款表登记的
    别名表，三处都认不出来的，返回空串（不猜）。

    Args:
        text: 现场签名角色名。
        role_keys: 条款声明的角色键。
        labels: 角色键 → 院内口语标签。
        aliases: 现场角色名 → 角色键。

    Returns:
        角色键；认不出来时为空串。
    """
    name = (text or "").strip()
    if not name:
        return ""
    if name in role_keys:
        return name
    for key in role_keys:
        if str(labels.get(key, "")) == name:
            return key
    mapped = str(aliases.get(name, "")).strip()
    return mapped if mapped in role_keys else ""


def _sign_before(rule: RuleSpec) -> Optional[SignBefore]:
    """取条款声明的「签字必须在某件事之前完成」要求。"""
    spec = rule.params.get("sign_before")
    if not isinstance(spec, Mapping):
        return None
    node_kind = str(spec.get("node_kind") or "").strip()
    time_field = str(spec.get("time_field") or "").strip()
    if not node_kind or not time_field:
        return None
    return SignBefore(
        node_kind=node_kind,
        time_field=time_field,
        label=str(spec.get("label") or "").strip(),
        require_sign_time=bool(spec.get("require_sign_time", False)),
    )


def _match_signatures(
    signers: Sequence[Signer],
    role_keys: Sequence[str],
    labels: Mapping[str, str],
    aliases: Mapping[str, str],
) -> Tuple[Dict[str, List[MatchedSignature]], int]:
    """把文书上的签名归位到条款角色上。

    Args:
        signers: 该文书上的全部签名。
        role_keys: 条款声明的角色键。
        labels: 角色键 → 院内口语标签。
        aliases: 现场角色名 → 角色键。

    Returns:
        ``(角色键 → 签名列表, 认不出来的角色个数)``。
    """
    matched: Dict[str, List[MatchedSignature]] = {}
    unknown = 0
    for signer in signers:
        role = resolve_role_key(signer.role, role_keys, labels, aliases)
        if not role:
            unknown += 1
            continue
        matched.setdefault(role, []).append(
            MatchedSignature(
                role=role,
                staff_code=(signer.staff_code or "").strip(),
                sign_time=signer.sign_time,
                doc_id=signer.doc_id,
                source_ref=signer.source_ref,
            )
        )
    return matched, unknown


def _distinct_assignment(staff_by_role: Mapping[str, Set[str]]) -> bool:
    """能否给每个角色各派一个**互不相同**的签署人。

    角色数很小（两三个），回溯足够。派不出来就说明缺人或同一人签了两次。
    """
    roles = sorted(staff_by_role)
    used: Set[str] = set()

    def assign(index: int) -> bool:
        if index == len(roles):
            return True
        for staff_code in sorted(staff_by_role[roles[index]]):
            if staff_code in used:
                continue
            used.add(staff_code)
            if assign(index + 1):
                return True
            used.discard(staff_code)
        return False

    return assign(0)


def _conflicting_staff(
    staff_by_role: Mapping[str, Set[str]],
) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    """找出同时占了多个角色的工号。

    Returns:
        ``(工号, 它占的角色列表)`` 列表；派不出互不相同的人时非空。
    """
    seen: Dict[str, List[str]] = {}
    for role in sorted(staff_by_role):
        for staff_code in sorted(staff_by_role[role]):
            seen.setdefault(staff_code, []).append(role)
    return tuple(
        (staff_code, tuple(roles))
        for staff_code, roles in sorted(seen.items())
        if len(roles) > 1
    )


def _evidence_of(
    matched: Mapping[str, List[MatchedSignature]],
    labels: Mapping[str, str],
    fallback_time: Optional[datetime] = None,
    fallback_doc: str = "",
    fallback_source: str = "",
) -> Tuple[EvidenceRef, ...]:
    """把已有签字做成可回指的证据条目。

    缺签结论也要带证据：质控员要看到**谁签了、什么时候签的**，才知道这条
    断点该怎么跟科室说，而不是只看到一句「缺接班人签字」。
    """
    items: List[EvidenceRef] = []
    for role in sorted(matched):
        label = str(labels.get(role, role))
        for item in matched[role]:
            items.append(
                EvidenceRef(
                    doc_id=item.doc_id or fallback_doc,
                    doc_time=item.sign_time or fallback_time,
                    staff_code=item.staff_code,
                    source_ref=item.source_ref or fallback_source,
                    note=f"{label} 已签字",
                )
            )
    return tuple(items)


def _signed_text(
    matched: Mapping[str, List[MatchedSignature]],
    labels: Mapping[str, str],
) -> str:
    """把已有签字拼成一句可上屏的话。"""
    parts = []
    for role in sorted(matched):
        label = str(labels.get(role, role))
        for item in matched[role]:
            when = (
                f"{item.sign_time:%Y-%m-%d %H:%M}"
                if item.sign_time is not None
                else "签字时间未取到"
            )
            parts.append(f"{label}（工号 {item.staff_code or '未取到'}，{when}）")
    return "；".join(parts)


def _missing_role_text(rule: RuleSpec, roles: Sequence[str]) -> str:
    """把缺失角色拼成院内口语。"""
    labels = _role_labels(rule)
    return "、".join(str(labels.get(role, role)) for role in roles)


def evaluate_multisign(
    rule: RuleSpec,
    ctx: VisitContext,
    table=None,
    settings=None,
) -> OperatorOutcome:
    """双人签署判定。

    按**文书**逐份判：一份交接班记录一份核对记录，各签各的。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。
        table: 条款表（取参照节点的院内口语标签）。
        settings: 运行期设置（本算子用不到，保留以统一算子签名）。

    Returns:
        :class:`OperatorOutcome`。
    """
    outcome = OperatorOutcome()

    source_kind = str(rule.params.get("source_node_kind") or "")
    role_keys = _role_keys(rule)
    if not source_kind or not role_keys:
        outcome.note(
            f"{rule.rule_code}：条款未声明双签要素（文书类型或签署角色），本次不判"
        )
        return outcome

    events = ctx.events_of(source_kind)
    if not events:
        outcome.note(
            f"{rule.rule_code}：本次住院没有 {source_kind} 记录，条款本次不适用"
        )
        return outcome

    labels = _role_labels(rule)
    aliases = _role_aliases(rule)
    anchor = _sign_before(rule)

    for event in sorted(events, key=lambda item: (item.event_time, item.doc_id)):
        _judge_document(
            rule,
            ctx,
            event,
            role_keys,
            labels,
            aliases,
            anchor,
            table,
            outcome,
        )

    return outcome


def _judge_document(
    rule: RuleSpec,
    ctx: VisitContext,
    event,
    role_keys: Sequence[str],
    labels: Mapping[str, str],
    aliases: Mapping[str, str],
    anchor: Optional[SignBefore],
    table,
    outcome: OperatorOutcome,
) -> None:
    """判一份双签文书。"""
    doc_id = event.doc_id
    signers = ctx.signers_of(doc_id)
    status = ctx.signature_status_of(doc_id)
    role_text = _missing_role_text(rule, role_keys)

    # 补记：只标记，不判违规（判不了清单 R18：官方未规定补记是否违规）。
    if event.amend_flag:
        outcome.add(
            make_amended(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=event.node_kind,
                doc_id=doc_id,
                doc_time=event.event_time,
                expected_time_field="sign_time",
                detail=f"{rule.rule_code}：该双签文书为补记记录",
            )
        )
        return

    # 签名来源显式声明没取到：拒判，不判违规。
    if status == SIGNATURE_SOURCE_MISSING:
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=event.node_kind,
                missing_fields=("signature_source",),
                detail=(
                    f"该文书（{doc_id}）的签名字段来源未接入，"
                    f"无法确认 {role_text} 是否签字"
                ),
                doc_id=doc_id,
                doc_time=event.event_time,
                expected_time_field="sign_time",
            )
        )
        return

    matched, unknown = _match_signatures(signers, role_keys, labels, aliases)
    if unknown:
        outcome.note(
            f"{rule.rule_code}：{doc_id} 上有 {unknown} 个签字角色未在条款中登记，已忽略"
        )

    # 一条签名都没有：来源取到了就是没签；来源未知就拒判。
    if not matched:
        if status == SIGNATURE_SOURCE_OK:
            outcome.add(
                Verdict(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    node_kind=event.node_kind,
                    verdict=VERDICT_MISSING_SIGN,
                    basis_clause=rule.basis_clause,
                    doc_id=doc_id,
                    doc_time=event.event_time,
                    expected_time_field="sign_time",
                    reason=(
                        f"{rule.rule_code}：{doc_id} 签名字段已取到，"
                        f"但 {role_text} 一个都没签（需各角色分别签字）"
                    ),
                )
            )
            return
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=event.node_kind,
                missing_fields=("signature_source",),
                detail=(
                    f"该文书（{doc_id}）上没有签名信息，"
                    f"无法确认 {role_text} 是否签字"
                ),
                doc_id=doc_id,
                doc_time=event.event_time,
                expected_time_field="sign_time",
            )
        )
        return

    # 有签名行但没有工号：无法确认是不是两个人，拒判。
    unidentified = [
        item
        for items in matched.values()
        for item in items
        if not item.staff_code
    ]
    if unidentified:
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=event.node_kind,
                missing_fields=("signature_staff_code",),
                detail=(
                    f"该文书（{doc_id}）上有 {len(unidentified)} 条签名没有工号，"
                    "无法确认是否为两个人分别签字"
                ),
                doc_id=doc_id,
                doc_time=event.event_time,
                expected_time_field="sign_time",
            )
        )
        return

    evidence = _evidence_of(matched, labels, event.event_time, doc_id, event.source_ref)
    signed_text = _signed_text(matched, labels)

    # 角色没签齐。
    missing_roles = [role for role in role_keys if role not in matched]
    if missing_roles:
        outcome.add(
            Verdict(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                node_kind=event.node_kind,
                verdict=VERDICT_MISSING_SIGN,
                basis_clause=rule.basis_clause,
                doc_id=doc_id,
                doc_time=event.event_time,
                expected_time_field="sign_time",
                reason=(
                    f"{rule.rule_code}：{doc_id} 缺少 "
                    f"{_missing_role_text(rule, missing_roles)} 的签字"
                    + (f"（已有 {signed_text}）" if signed_text else "")
                ),
                evidence=evidence,
            )
        )
        return

    # 角色齐了，但可能是同一个人签了两次。
    staff_by_role = {
        role: {item.staff_code for item in items if item.staff_code}
        for role, items in matched.items()
    }
    if not _distinct_assignment(staff_by_role):
        conflicts = _conflicting_staff(staff_by_role)
        if conflicts:
            detail = "；".join(
                f"工号 {staff_code} 同时签了 "
                + "、".join(str(labels.get(role, role)) for role in roles)
                for staff_code, roles in conflicts
            )
        else:
            detail = "各角色签字无法由互不相同的人员分别承担"
        outcome.add(
            Verdict(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                node_kind=event.node_kind,
                verdict=VERDICT_MISSING_SIGN,
                basis_clause=rule.basis_clause,
                doc_id=doc_id,
                doc_time=event.event_time,
                expected_time_field="sign_time",
                reason=(
                    f"{rule.rule_code}：{doc_id} 的 {role_text} 签字来自同一个工号，"
                    f"同一人签两次不算双签（{detail}）"
                ),
                evidence=evidence,
            )
        )
        return

    # 双签齐全；再看条款是否另有「报出前」这类时序要求。
    blocked = False
    if anchor is not None:
        blocked = _judge_sign_before(
            rule, ctx, event, matched, labels, anchor, table, outcome
        )

    if blocked:
        # 这一项判出了违规或拒判，这份文书就不能再算「核查通过」。
        return

    outcome.add_compliant(
        rule,
        node_kind=event.node_kind,
        doc_id=doc_id,
        doc_time=event.event_time,
        expected_time_field="sign_time",
        note=(
            f"{rule.rule_code}：{doc_id} 各角色签字齐全且签署人互不相同"
            + (f"（{signed_text}）" if signed_text else "")
        ),
        evidence=evidence,
    )


def _judge_sign_before(
    rule: RuleSpec,
    ctx: VisitContext,
    event,
    matched: Mapping[str, List[MatchedSignature]],
    labels: Mapping[str, str],
    anchor: SignBefore,
    table,
    outcome: OperatorOutcome,
) -> bool:
    """判「签字必须在某件事之前完成」这一项。

    双签齐了不代表「报出前就完成了」：危急值报告已经发出去了，核对签字
    才补上，双签齐全但没赶上报出前，这一条仍然是不合格的。

    Returns:
        本项是否判出了违规或拒判（是则这份文书不能算核查通过）。
    """
    anchor_events = ctx.events_of(anchor.node_kind)
    if not anchor_events:
        outcome.note(
            f"{rule.rule_code}：本次住院没有 {anchor.node_kind} 记录，"
            f"「{anchor.label or anchor.node_kind}」这一项本次不判"
        )
        return False

    anchor_event = anchor_events[0]
    anchor_time = resolve_event_time(anchor_event)
    if anchor_time is None:
        outcome.note(
            f"{rule.rule_code}：{anchor.label or anchor.node_kind} 的时间取不到，"
            "这一项本次不判"
        )
        return False

    latest: Optional[datetime] = None
    without_time: List[str] = []
    for role in sorted(matched):
        for item in matched[role]:
            if item.sign_time is None:
                without_time.append(str(labels.get(role, role)))
                continue
            if latest is None or item.sign_time > latest:
                latest = item.sign_time

    if without_time:
        if anchor.require_sign_time:
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=event.node_kind,
                    missing_fields=("signature_time",),
                    detail=(
                        f"该文书（{event.doc_id}）上 {'、'.join(without_time)} 的"
                        f"签字时间取不到，无法判断是否在{anchor.label or anchor.node_kind}"
                        "之前完成核对"
                    ),
                    doc_id=event.doc_id,
                    doc_time=event.event_time,
                    expected_time_field="sign_time",
                )
            )
            return True
        outcome.note(
            f"{rule.rule_code}：{event.doc_id} 上 {'、'.join(without_time)} 的"
            "签字时间未取到，「报出前」这一项本次不判"
        )
        return False

    if latest is None:
        outcome.note(
            f"{rule.rule_code}：{event.doc_id} 上没有可比的签字时间，"
            "这一项本次不判"
        )
        return False

    if latest > anchor_time:
        anchor_label = anchor.label or node_label(table, anchor.node_kind)
        outcome.add(
            Verdict(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                node_kind=event.node_kind,
                verdict=VERDICT_INVERSION,
                basis_clause=rule.basis_clause,
                doc_id=event.doc_id,
                doc_time=event.event_time,
                expected_time_field="sign_time",
                reason=(
                    f"{rule.rule_code}：{event.doc_id} 的签字时间 "
                    f"{latest:%Y-%m-%d %H:%M} 晚于{anchor_label} "
                    f"{anchor_time:%Y-%m-%d %H:%M}，未在该环节之前完成核对"
                ),
                evidence=_evidence_of(
                    matched, labels, event.event_time, event.doc_id, event.source_ref
                )
                + (
                    EvidenceRef(
                        doc_id=anchor_event.doc_id,
                        doc_time=anchor_time,
                        staff_code=anchor_event.staff_code,
                        source_ref=anchor_event.source_ref,
                        note=anchor_label,
                    ),
                ),
            )
        )
        return True

    return False
