"""判定引擎的运行期设置。

有些东西不属于条款表、也不属于某一次住院，但影响判定结果：**院内工作日历**
就是一个——它既不是条款，也不是某个住院的属性，却是查房频次能不能判的前提。

把它单独放在设置里，缺省值是「没有日历」。没有日历时查房频次不判，
进「待人工判定」队列并写明「因缺少 院内工作日历 无法判定」，而不是拿
「周一到周五都算工作日」的默认日历硬算——那种硬算在法定节假日会直接产生
假断点。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .frequency import WorkCalendar


@dataclass(frozen=True)
class JudgeSettings:
    """判定引擎的运行期设置。

    Attributes:
        calendar: 院内工作日历；``None`` 表示没取到。
    """

    calendar: Optional[WorkCalendar] = None
