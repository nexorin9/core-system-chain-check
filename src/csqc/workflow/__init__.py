"""协作闭环剧本：四角色在同一条链上推进的可回放剧本。

本包只放一件事：把「质控岗判定 → 医务科确认 → 科室整改 → 质控科复核关闭」
这条协作链写成**可回放、可断言、可出材料**的剧本。

* :mod:`csqc.workflow.scenario` —— 剧本本身（走真 HTTP 接口）、每一步的
  留痕，以及三条边界的校验结果；配合 ``scripts/demo_workflow_e2e.py``
  可以产出一份《协作闭环剧本运行摘要》。

其余各模块（状态机、权限矩阵、整改单闭环、审计）都在 ``csqc`` 顶层，
这里不再复述。
"""

from __future__ import annotations

from .scenario import (
    Actor,
    Boundary,
    ScenarioResult,
    ScenarioStep,
    Target,
    run_workflow_scenario,
)

__all__ = [
    "Actor",
    "Boundary",
    "ScenarioResult",
    "ScenarioStep",
    "Target",
    "run_workflow_scenario",
]
