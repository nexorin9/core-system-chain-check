"""判定结论词汇。

断点清单的 ``verdict`` 列取值集中在这里。集中定义的理由很实际：页面上要给
这几种结论配语义色（合规 / 断点 / 待判定 / 失败），如果各模块各写一个字符串，
迟早出现「倒挂」与「时序倒挂」两种写法，页面上就会多出一种颜色。

结论分三类，**互不混用**：

* **违规类**（:data:`VIOLATION_VERDICTS`）—— 制度没被执行或超时，进断点清单，
  等质控员逐条确认；
* **拒判类**（:data:`VERDICT_REJECTED`）—— 系统没判出来，进「待人工判定」队列。
  **拒判不是合规**：它表示「因缺少 X 无法判定」，与「判为不违规」是两回事，
  页面必须分开显示；
* **标记类**（:data:`VERDICT_AMENDED` / :data:`VERDICT_UNDECIDABLE` /
  :data:`VERDICT_COLLATERAL_MISSING`）—— 补记只标记不判违规；官方未给量化界的
  条款进「判不了」清单，页面标灰；连带缺环由上游根因带出，不单独开单。
"""

from __future__ import annotations

from typing import FrozenSet

#: 时序倒挂：左晚于右。
VERDICT_INVERSION = "倒挂"
#: 缺环：应当发生的制度环节没发生。
VERDICT_MISSING = "缺环"
#: 超期：超过了条款规定的时限。
VERDICT_OVERDUE = "超期"
#: 缺签：双人签署只签了一边，或同一人签了两次。
VERDICT_MISSING_SIGN = "缺签"
#: 频次不足：查房次数没达到条款阈值。
VERDICT_FREQUENCY = "频次不足"
#: 拒判：因缺少关键字段无法判定，进待人工判定队列。
VERDICT_REJECTED = "拒判"
#: 补记：只标记，不据此判违规。
VERDICT_AMENDED = "补记"
#: 合规：条款已执行。
VERDICT_COMPLIANT = "合规"
#: 判不了：官方未给量化界，产品不判，页面标灰。
VERDICT_UNDECIDABLE = "判不了"
#: 连带缺环：上游缺一环把这一环也带断了，**不单独开单**，随根因断点一起处置。
VERDICT_COLLATERAL_MISSING = "连带缺环"

#: 补记只标记不判违规的依据（判不了清单 R18）。
#:
#: 官方文件未规定补记的违规性，产品**只标记、不判违规**，但也不是「合规」——
#: 这一环究竟是当场做的还是事后补的，得由人看。
AMEND_BASIS = "官方文件未规定补记是否违规，本产品只标记不判违规，送人工判定"

#: 需要人工核对、进断点清单的结论。
VIOLATION_VERDICTS: FrozenSet[str] = frozenset(
    {
        VERDICT_INVERSION,
        VERDICT_MISSING,
        VERDICT_OVERDUE,
        VERDICT_MISSING_SIGN,
        VERDICT_FREQUENCY,
    }
)

#: 只标记、不进断点清单的结论。
MARKING_VERDICTS: FrozenSet[str] = frozenset(
    {
        VERDICT_REJECTED,
        VERDICT_AMENDED,
        VERDICT_UNDECIDABLE,
        VERDICT_COLLATERAL_MISSING,
    }
)


def is_violation(verdict: str) -> bool:
    """该结论是否需要人工核对（进断点清单）。"""
    return verdict in VIOLATION_VERDICTS


def is_rejection(verdict: str) -> bool:
    """该结论是否为「系统没判出来」。"""
    return verdict == VERDICT_REJECTED


def is_marking(verdict: str) -> bool:
    """该结论是否只标记、不判违规。"""
    return verdict in MARKING_VERDICTS
