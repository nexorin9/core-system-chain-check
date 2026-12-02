"""豁免判定。

条款里有些情形是**明文豁免**的：急诊抢救手术可以不做术前讨论；危急值在
夜间或紧急情况下可单人双次核对。

豁免有三种状态，缺一不可：

* **命中** —— 标志取到了且等于声明值，条款本次不适用，不产生任何违规结论；
* **未命中** —— 标志取到了但值不等，按条款正常判定；
* **标志缺了** —— 标志本身没取到。此时既不能判违规（可能命中豁免），也不能
  判合规（可能没命中），只能**拒判**，并写明「因缺少 X 无法判定」。

第三种最容易被忽略，也最容易造成误伤：把「没取到标志」当成「没豁免」，
急诊手术就会凭空多出一条术前讨论缺环。

**例外（条款显式声明时）**：豁免条件里写 ``on_missing: not_exempt`` 的条款，
标志缺了**不降级成拒判**，按「没豁免」正常判定。用来治「标志取不到 → 本条
整条判不了」：术前讨论与手术医嘱的先后（R1）就属于这一类——急诊手术医嘱
先开是抢救流程的常态，但漏掉真正的时序倒挂更伤，所以标志取不到时照常判，
误伤由质控员逐条确认挡（断点不等于整改单）。豁免条款本身有明文豁免的
（如术前讨论缺环 R2）仍走拒判。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from ..rules.schema import RuleSpec
from .context import VisitContext

#: 条款没有声明豁免条件。
EXEMPT_NOT_APPLICABLE = "not_applicable"
#: 命中豁免。
EXEMPT_EXEMPT = "exempt"
#: 豁免标志没取到，无法判定。
EXEMPT_UNKNOWN = "unknown"
#: 标志取到了但不等于声明值。
EXEMPT_NOT_EXEMPT = "not_exempt"


@dataclass(frozen=True)
class ExemptionResult:
    """豁免判定结果。

    Attributes:
        status: 四种状态之一。
        field: 豁免标志的字段名；状态为 ``unknown`` 时用于生成拒判原因。
        reason: 人能读的理由。
    """

    status: str
    field: str = ""
    reason: str = ""


def _exempt_spec(rule: RuleSpec) -> Optional[Mapping[str, Any]]:
    """取条款声明的豁免条件。"""
    spec = rule.params.get("exempt_when")
    if isinstance(spec, Mapping) and spec.get("field"):
        return spec
    return None


def check_exemption(rule: RuleSpec, ctx: VisitContext) -> ExemptionResult:
    """判定本次住院是否命中条款的豁免条件。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。

    Returns:
        :class:`ExemptionResult`。
    """
    spec = _exempt_spec(rule)
    if spec is None:
        return ExemptionResult(
            status=EXEMPT_NOT_APPLICABLE,
            reason=f"{rule.rule_code}：条款未声明豁免条件",
        )

    field = str(spec.get("field"))
    expected = spec.get("equals")

    if not ctx.has_context(field):
        if str(spec.get("on_missing") or "").strip() == "not_exempt":
            return ExemptionResult(
                status=EXEMPT_NOT_EXEMPT,
                field=field,
                reason=(
                    f"{rule.rule_code}：豁免标志 {field} 没取到；本条按"
                    "「没命中豁免」正常判定（条款已声明标志缺失不降级）"
                ),
            )
        return ExemptionResult(
            status=EXEMPT_UNKNOWN,
            field=field,
            reason=(
                f"{rule.rule_code}：豁免标志 {field} 没取到，"
                "无法判断本次是否命中豁免，本次不判"
            ),
        )

    value = ctx.context(field)
    if expected is None:
        hit = bool(value) and value not in ("false", "0", "no")
    else:
        hit = str(value) == str(expected)

    if hit:
        return ExemptionResult(
            status=EXEMPT_EXEMPT,
            field=field,
            reason=(
                f"{rule.rule_code}：命中豁免（{field}={value}），"
                "按条款明文豁免，本次不判违规"
            ),
        )

    return ExemptionResult(
        status=EXEMPT_NOT_EXEMPT,
        field=field,
        reason=f"{rule.rule_code}：未命中豁免（{field}={value}），按条款正常判定",
    )
