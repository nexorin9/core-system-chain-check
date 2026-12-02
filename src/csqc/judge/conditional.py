"""条件触发链算子。

有些制度环节是**条件成立才适用**：急会诊 10 分钟、普通会诊 24 小时；四级手术
与急危重患者必须床旁交班；急诊抢救手术免术前讨论。

条件有两种表达，判定语义相反：

* **触发条件**（``trigger_when``）—— 条件成立，条款**才适用**。条件不成立，
  本次不判；条件字段**缺了**，则整条子链**拒判**（既不判违规也不判合规）。
* **豁免条件**（``exempt_when``）—— 条件成立，条款**不适用**。条件字段缺了
  同样拒判。这一侧在 :mod:`csqc.judge.exempt` 里实现。

条件还有两种**来源**：

* **字段触发** —— 院内上下文字段（会诊紧急度、手术分级、急危重标志）；
* **事件触发** —— 本次住院**出现了某个制度环节**（发生了抢救、做了会诊）。
  事件驱动，不依赖任何院内主数据字段。

**条件触发链**的形状是「一条条款 + 若干分支」：每个分支声明什么条件成立、
成立后判哪条子链、这一支的阈值是多少。会诊时限就是典型——急与普通是两条
分支，阈值分别是 10 分钟与 24 小时，判的是同一条「会诊申请 → 会诊记录」
子链。缺了会诊紧急度这一字段，**整条链拒判**（而不是只拒判其中一支），
因为缺的正是「该按哪一支判」这个前提。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ..models import EvidenceRef, Verdict
from ..rules.schema import RuleSpec, TriggerBranch
from .context import VisitContext
from .verdicts import VERDICT_COMPLIANT

#: 条件成立，条款适用。
CONDITION_APPLIES = "applies"
#: 条件不成立，条款本次不适用。
CONDITION_NOT_APPLIES = "not_applies"
#: 条件字段缺了，无法判断是否成立。
CONDITION_UNKNOWN = "unknown"


@dataclass(frozen=True)
class ConditionResult:
    """条件判定结果。

    Attributes:
        status: 三种状态之一。
        reason: 人能读的理由。
        missing_fields: 条件字段缺了哪些；状态为 ``unknown`` 时非空。
        matched: 命中的分支描述。
    """

    status: str
    reason: str = ""
    missing_fields: Tuple[str, ...] = ()
    matched: str = ""


@dataclass
class OperatorOutcome:
    """算子产出。

    Attributes:
        verdicts: 判定结论（违规 / 拒判 / 补记标记）。
        notes: 「本次不判」的说明——不适用、不在适用范围、缺一侧记录等。
            这些**不是**结论，但必须上报，不静默吞掉。
        compliant: 判定为合规的条数。
    """

    verdicts: List[Verdict] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    compliant: int = 0

    def add(self, verdict: Verdict) -> None:
        """追加一条结论。"""
        self.verdicts.append(verdict)

    def note(self, text: str) -> None:
        """追加一条说明。"""
        self.notes.append(text)

    def merge(self, other: "OperatorOutcome") -> None:
        """并入另一个算子的产出。"""
        self.verdicts.extend(other.verdicts)
        self.notes.extend(other.notes)
        self.compliant += other.compliant

    def add_compliant(
        self,
        rule,
        *,
        node_kind: str = "",
        doc_id: str = "",
        doc_time=None,
        expected_time_field: str = "",
        note: str = "",
        evidence: Sequence[EvidenceRef] = (),
    ) -> None:
        """追加一条「合规」结论。

        合规也是一条结论：页面上质控员要看到「这条查过了、过了」，而不是
        一片空白。只进统计不进断点清单。
        """
        self.compliant += 1
        self.verdicts.append(
            Verdict(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                node_kind=node_kind,
                verdict=VERDICT_COMPLIANT,
                basis_clause=rule.basis_clause,
                doc_id=doc_id,
                doc_time=doc_time,
                expected_time_field=expected_time_field,
                reason=note or f"{rule.rule_code}：核查通过",
                evidence=tuple(evidence),
            )
        )


@dataclass
class TriggerResolution:
    """一条条款的触发条件解析结果。

    Attributes:
        status: 三种状态之一（适用 / 不适用 / 缺字段判不了）。
        matched: 命中的分支；同一子链的多个分支只判一次。
        missing_fields: 条件字段缺了哪些。
        details: 逐分支的说明（不带条款号前缀，便于拼进一行理由）。
        event_missing: 触发条件**因为事件没发生**而不成立（不是字段说不成立）。
            跨院转入且转入记录取不到时，这一支不能直接判「本次不适用」——
            转入前可能已经发生过了，要判「判不了」。
    """

    status: str
    matched: List[TriggerBranch] = field(default_factory=list)
    missing_fields: List[str] = field(default_factory=list)
    details: List[str] = field(default_factory=list)
    event_missing: bool = False

    @property
    def reason(self) -> str:
        """一行理由，直接上屏。"""
        if self.status == CONDITION_APPLIES:
            labels = "、".join(branch.label for branch in self.matched)
            return f"触发条件成立（{labels}），条款适用"
        if self.status == CONDITION_UNKNOWN:
            fields = "、".join(self.missing_fields)
            return (
                f"触发条件的字段 {fields} 没取到，无法判断条款是否适用，本次不判"
            )
        if self.details:
            return (
                "触发条件不成立，条款本次不适用（"
                + "；".join(self.details)
                + "）"
            )
        return "触发条件不成立，条款本次不适用"

    def notes_for(self, rule_code: str) -> List[str]:
        """逐分支的说明，带上条款号前缀，可直接进「本次不判」清单。"""
        return [f"{rule_code}：{detail}" for detail in self.details]


def _branch_fields(spec: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """展开条件声明的分支列表（兼容只有单个 field 的旧写法）。"""
    branches = spec.get("any_of")
    if isinstance(branches, (list, tuple)) and branches:
        return [item for item in branches if isinstance(item, Mapping)]
    return [spec]


def _branch_specs(rule: RuleSpec) -> Tuple[TriggerBranch, ...]:
    """取条款声明的条件分支。

    条款表里已解析好的分支优先（:attr:`RuleSpec.trigger_branches`）；条款表
    没解析出来时退回按原始声明读一遍，保证老条款表也能跑。
    """
    if rule.trigger_branches:
        return rule.trigger_branches

    spec = rule.params.get("trigger_when")
    if not isinstance(spec, Mapping):
        return ()

    branches: List[TriggerBranch] = []
    for index, item in enumerate(_branch_fields(spec)):
        field = str(item.get("field") or "").strip()
        event_node_kind = str(item.get("event_node_kind") or "").strip()
        if not field and not event_node_kind:
            continue
        equals_raw = item.get("equals")
        max_minutes = item.get("max_minutes")
        branches.append(
            TriggerBranch(
                branch_id=str(item.get("branch_id") or f"{rule.rule_code}_{index}"),
                label=str(item.get("label") or "").strip() or f"分支 {index + 1}",
                field=field,
                equals=None if equals_raw is None else str(equals_raw),
                event_node_kind=event_node_kind,
                max_minutes=(
                    int(max_minutes)
                    if isinstance(max_minutes, int) and not isinstance(max_minutes, bool)
                    else None
                ),
                require_node_kinds=tuple(
                    str(kind) for kind in (item.get("require_node_kinds") or ())
                ),
            )
        )
    return tuple(branches)


def _field_matches(branch: TriggerBranch, ctx: VisitContext) -> Optional[bool]:
    """字段触发分支的匹配结果。

    Returns:
        ``True`` 命中、``False`` 不命中、``None`` 字段缺失。
    """
    value = ctx.context(branch.field)
    if value is None or value == "":
        return None
    if branch.equals is None:
        return bool(value) and value not in ("false", "0", "no")
    return str(value) == str(branch.equals)


def resolve_trigger(rule: RuleSpec, ctx: VisitContext) -> TriggerResolution:
    """解析一条条款的触发条件。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。

    Returns:
        :class:`TriggerResolution`。
    """
    branches = _branch_specs(rule)
    if not branches:
        return TriggerResolution(
            status=CONDITION_APPLIES,
            details=[f"{rule.rule_code}：条款未声明触发条件，默认适用"],
        )

    matched: List[TriggerBranch] = []
    missing: List[str] = []
    details: List[str] = []
    event_missing = False

    for branch in branches:
        # ① 这一支要求住院里出现某些环节。缺了就说明这一支压根不可能成立，
        #    连条件字段都不必问——这是「不适用」，不是「字段缺失」：
        #    一次没做过会诊的住院，不该因为「会诊紧急度没取到」进待人工判定。
        absent = [
            kind for kind in branch.require_node_kinds if not ctx.has(kind)
        ]
        if absent:
            event_missing = True
            details.append(
                f"{branch.label} 需要 {'、'.join(absent)} 记录，"
                "本次住院没有，该分支不适用"
            )
            continue

        # ② 事件触发：本次住院出现了这个环节即触发。
        if branch.is_event_trigger:
            if not ctx.has(branch.event_node_kind):
                event_missing = True
                details.append(
                    f"{branch.label} 未触发"
                    f"（本次住院没有 {branch.event_node_kind} 记录）"
                )
                continue
            matched.append(branch)
            continue

        # ③ 字段触发：字段缺了不能断定「没触发」，那个缺的分支正好可能成立，
        #    所以整条子链拒判。
        outcome = _field_matches(branch, ctx)
        if outcome is None:
            missing.append(branch.field)
            details.append(f"{branch.label} 的条件字段 {branch.field} 没取到")
            continue
        if not outcome:
            details.append(
                f"{branch.label} 未触发"
                f"（{branch.field}={ctx.context(branch.field)}）"
            )
            continue

        matched.append(branch)

    if matched:
        return TriggerResolution(
            status=CONDITION_APPLIES, matched=matched, details=details
        )
    if missing:
        return TriggerResolution(
            status=CONDITION_UNKNOWN,
            missing_fields=missing,
            details=details,
            event_missing=event_missing,
        )
    return TriggerResolution(
        status=CONDITION_NOT_APPLIES,
        details=details,
        event_missing=event_missing,
    )


def resolve_condition(
    spec: Optional[Mapping[str, Any]],
    ctx: VisitContext,
) -> ConditionResult:
    """判定条款的触发条件是否成立（旧接口，保留给既有调用方）。

    Args:
        spec: 条件声明（``None`` 表示条款没有触发条件）。
        ctx: 判定上下文。

    Returns:
        :class:`ConditionResult`。
    """
    if not spec:
        return ConditionResult(
            status=CONDITION_APPLIES,
            reason="条款未声明触发条件，默认适用",
        )

    branches = _branch_fields(spec)
    missing: List[str] = []
    for branch in branches:
        field_name = str(branch.get("field") or "")
        if not field_name:
            continue
        expected = branch.get("equals")
        if not ctx.has_context(field_name):
            missing.append(field_name)
            continue
        value = ctx.context(field_name)
        hit = (
            bool(value) and value not in ("false", "0", "no")
            if expected is None
            else str(value) == str(expected)
        )
        if hit:
            return ConditionResult(
                status=CONDITION_APPLIES,
                reason=f"触发条件成立（{field_name}={value}），条款适用",
                matched=f"{field_name}={value}",
            )

    if missing:
        return ConditionResult(
            status=CONDITION_UNKNOWN,
            reason=(
                "触发条件的字段 "
                + "、".join(missing)
                + " 没取到，无法判断条款是否适用，本次不判"
            ),
            missing_fields=tuple(missing),
        )

    return ConditionResult(
        status=CONDITION_NOT_APPLIES,
        reason="触发条件不成立，条款本次不适用",
    )


def _subchain_key(rule: RuleSpec, branch: TriggerBranch) -> Tuple[Any, ...]:
    """子链标识：同一条子链的多个分支只判一次。

    四级手术与急危重患者都指向「交接班记录 → 床旁交班记录」这条子链，两个
    分支同时成立时只判一次，不产出两遍同样的结论。
    """
    return tuple(edge.as_tuple() for edge in rule.edges)


def _judge_branch(
    rule: RuleSpec,
    branch: TriggerBranch,
    ctx: VisitContext,
    table,
    settings,
) -> OperatorOutcome:
    """在一条子链内逐环判定。

    子链里的环按关系分派给对应算子：``within`` 走时限算子、``requires`` 走
    缺环算子、``precedes`` 走倒挂算子。分支自带的 ``max_minutes`` 覆盖条款
    级阈值（急会诊 10 分钟 / 普通会诊 24 小时就是靠这一条区分的）。
    """
    from .deadline import evaluate_deadline
    from .inversion import evaluate_inversion
    from .missing import evaluate_missing

    outcome = OperatorOutcome()
    if not rule.edges:
        outcome.note(f"{rule.rule_code}：条款未声明依赖边，本次不判")
        return outcome

    params = dict(rule.params)
    if branch.max_minutes:
        params["max_minutes"] = branch.max_minutes

    groups = {
        "within": [edge for edge in rule.edges if edge.relation == "within"],
        "requires": [edge for edge in rule.edges if edge.relation == "requires"],
        "precedes": [edge for edge in rule.edges if edge.relation == "precedes"],
    }

    evaluators = {
        "within": evaluate_deadline,
        "requires": evaluate_missing,
        "precedes": evaluate_inversion,
    }

    for relation, edges in groups.items():
        if not edges:
            continue
        sub_rule = replace(rule, edges=tuple(edges), params=params)
        outcome.merge(evaluators[relation](sub_rule, ctx, table, settings))

    return outcome


def evaluate_conditional(
    rule: RuleSpec,
    ctx: VisitContext,
    table=None,
    settings=None,
) -> OperatorOutcome:
    """条件触发链算子。

    条件成立时，在触发的子链内逐环判定：依赖边左侧（触发方）已发生、右侧
    （应发生方）没发生 → 缺环；时限环按分支阈值算差值。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。
        table: 条款表（取节点规范时间语义）。
        settings: 判定引擎设置。

    Returns:
        :class:`OperatorOutcome`。
    """
    from .reject import make_reject

    outcome = OperatorOutcome()
    resolution = resolve_trigger(rule, ctx)

    for text in resolution.notes_for(rule.rule_code):
        outcome.note(text)

    if resolution.status == CONDITION_UNKNOWN:
        # 条件字段缺了 → 整条子链拒判，并写明缺哪个字段。
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                missing_fields=resolution.missing_fields,
                detail=resolution.reason,
            )
        )
        return outcome

    if resolution.status != CONDITION_APPLIES:
        outcome.note(f"{rule.rule_code}：{resolution.reason}")
        return outcome

    judged: set = set()
    for branch in resolution.matched:
        key = _subchain_key(rule, branch)
        if key in judged:
            outcome.note(
                f"{rule.rule_code}：分支「{branch.label}」与前一分支指向同一条子链，"
                "本条已判，不重复登记"
            )
            continue
        judged.add(key)
        outcome.merge(_judge_branch(rule, branch, ctx, table, settings))

    return outcome


def resolve_trigger_fields(spec: Optional[Mapping[str, Any]]) -> Sequence[str]:
    """取条件声明涉及的字段名（用于把缺字段归到拒判原因）。"""
    if not spec:
        return ()
    return tuple(
        str(branch.get("field"))
        for branch in _branch_fields(spec)
        if branch.get("field")
    )
