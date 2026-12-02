"""判定内核。

全部判定走条款表 + 确定性图算子，不引入模型调用（ai_role = none）。

对外入口：

* :class:`~csqc.judge.engine.JudgeEngine` —— 判定内核（一次住院 / 一批住院）；
* :func:`~csqc.judge.context.build_visit_context` —— 装配一次住院的判定上下文；
* :func:`~csqc.judge.cluster.cluster_breakpoints` —— 批次级断点共因归并。

十一个确定性算子分两层：**条款算子**（按条款表 ``operator`` 字段分发：
inversion / missing / frequency / deadline / multisign / conditional）与
**框架算子**（每条条款都过一遍：scope / dedupe / timefield / exempt /
undecidable）。详见 :mod:`csqc.judge.engine` 的模块说明。
"""

from .cluster import (
    CommonCauseKey,
    RectificationItem,
    build_common_cause_graph,
    cluster_breakpoints,
    largest_connected_components,
)
from .conditional import OperatorOutcome, resolve_condition
from .context import Signer, VisitContext, build_visit_context, normalize_context
from .engine import (
    OPERATORS,
    BatchJudgement,
    JudgeEngine,
    VisitJudgement,
    build_contexts,
)
from .frequency import WorkCalendar, load_calendar
from .multisign import evaluate_multisign, resolve_role_key
from .reject import REJECT_REASONS, make_amended, make_reject
from .settings import JudgeSettings
from .timefield import (
    EdgeComparability,
    TimeFieldCheck,
    check_comparability,
    check_edge_comparability,
)
from .verdicts import (
    VIOLATION_VERDICTS,
    VERDICT_AMENDED,
    VERDICT_COMPLIANT,
    VERDICT_FREQUENCY,
    VERDICT_INVERSION,
    VERDICT_MISSING,
    VERDICT_MISSING_SIGN,
    VERDICT_OVERDUE,
    VERDICT_REJECTED,
    VERDICT_UNDECIDABLE,
)

__all__ = [
    "OPERATORS",
    "REJECT_REASONS",
    "VIOLATION_VERDICTS",
    "VERDICT_AMENDED",
    "VERDICT_COMPLIANT",
    "VERDICT_FREQUENCY",
    "VERDICT_INVERSION",
    "VERDICT_MISSING",
    "VERDICT_MISSING_SIGN",
    "VERDICT_OVERDUE",
    "VERDICT_REJECTED",
    "VERDICT_UNDECIDABLE",
    "BatchJudgement",
    "CommonCauseKey",
    "EdgeComparability",
    "JudgeEngine",
    "JudgeSettings",
    "OperatorOutcome",
    "RectificationItem",
    "Signer",
    "TimeFieldCheck",
    "VisitContext",
    "VisitJudgement",
    "WorkCalendar",
    "build_common_cause_graph",
    "build_contexts",
    "build_visit_context",
    "check_comparability",
    "check_edge_comparability",
    "cluster_breakpoints",
    "evaluate_multisign",
    "largest_connected_components",
    "load_calendar",
    "make_amended",
    "make_reject",
    "normalize_context",
    "resolve_condition",
    "resolve_role_key",
]
