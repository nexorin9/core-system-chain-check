"""查房频次算子。

条款给的是**计数阈值**：工作日每天至少查房 2 次，非工作日每天至少查房 1 次；
三级医师中最高级别的医师每周至少查房 2 次，中间级别每周至少 3 次
（国卫医发〔2018〕8 号 二、三级查房制度 · 第 4 条）。

频次判定与其它算子有三处不同，必须说清楚：

1. **查房记录一天可能有多条** —— 「同节点取首次」的去重纪律管的是
   *一次住院只有一回* 的制度环节（术前讨论、手术记录）；查房是**重复发生**
   的环节，计数必须用全部记录，不能用去重后的首次记录。本算子按
   ``doc_id`` 去重（同一份文书经两条取数路径进来只算一次），保留全部轮次；
2. **补记不计入频次** —— 事后补写的查房记录不算当场那次查房；但如果本来就有
   当场记录、事后又补了一版，则当场那次照常计数；
3. **跨零点归入院日** —— 夜班查房常在零点之后才落笔，凌晨 1 点记的那次查房
   仍是**前一个住院日**的查房，不能算到第二天头上；早于入院时刻的，归入院日。

频次判定还有一处纪律：**日历不全就不判**。院内工作日历由质控科按院历维护，
法定假期的放假与调休安排没登记齐之前，那几天一律**拒判**并写明缺什么，
不拿「周一到周五都算工作日」的默认日历硬算——那种硬算在春节期间会直接
造出一批假断点。

**结论要能核对**：频次不足指不出「哪一份文书写错了」，只能指出「哪一天、
缺几次、当天已经记了哪几场、缺的是哪一级医师查房」。因此每条结论都带
:attr:`~csqc.models.Verdict.evidence`，逐条列出文书号、文书时间、书写人、
医师级别与来源指针，页面上一键点回原文行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

import yaml

from ..models import EvidenceRef, Verdict
from ..rules.schema import RuleSpec
from .conditional import OperatorOutcome
from .context import VisitContext, staff_level_label
from .reject import make_amended, make_reject
from .verdicts import VERDICT_FREQUENCY

#: 住院日锚点前缀：频次结论指不出单一文书，用「哪一天 / 哪一周」定位。
DAY_ANCHOR = "DAY-"
#: 住院周锚点前缀。
WEEK_ANCHOR = "WEEK-"

#: 补记记录的证据备注。
AMENDED_NOTE = "补记，不计入频次"


@dataclass(frozen=True)
class PendingPeriod:
    """尚未登记的法定节假日区间。

    Attributes:
        start: 区间起始日。
        end: 区间结束日（含）。
        label: 院内可读的区间名称，写进拒判说明。
    """

    start: date
    end: date
    label: str

    def contains(self, day: date) -> bool:
        """该日是否落在本区间内。"""
        return self.start <= day <= self.end


@dataclass(frozen=True)
class CalendarCoverage:
    """日历覆盖度。

    Attributes:
        status: ``full`` 表示日历已维护齐；``partial`` 表示还有未登记区间。
        pending_periods: 尚未登记的节假日区间。
    """

    status: str = "full"
    pending_periods: Tuple[PendingPeriod, ...] = ()

    def pending_for(self, day: date) -> Optional[PendingPeriod]:
        """取该日落在哪个未登记区间；不在任何区间内返回 ``None``。"""
        for period in self.pending_periods:
            if period.contains(day):
                return period
        return None


@dataclass(frozen=True)
class WorkCalendar:
    """院内工作日历。

    Attributes:
        workdays: 常规工作日的星期编号（周一为 0）。
        holidays: 法定节假日与院方规定的休息日。
        makeup_workdays: 调休上班日（周末但要上班）。
        day_boundary_hour: 跨零点归属小时：查房记录时间早于该小时时归入
            前一个住院日。
        valid_from / valid_until: 日历有效期；超出有效期的日期不判。
        coverage: 覆盖度声明（未登记的节假日区间）。
        frequency_thresholds: 院内日历口径的每日查房次数阈值（核对用）。
        staff_level_weekly_thresholds: 级别医师每周查房次数阈值（核对用）。
        version: 日历版本号。
    """

    workdays: FrozenSet[int] = frozenset({0, 1, 2, 3, 4})
    holidays: FrozenSet[date] = frozenset()
    makeup_workdays: FrozenSet[date] = frozenset()
    day_boundary_hour: int = 6
    valid_from: Optional[date] = None
    valid_until: Optional[date] = None
    coverage: CalendarCoverage = CalendarCoverage()
    frequency_thresholds: Mapping[str, int] = field(default_factory=dict)
    staff_level_weekly_thresholds: Mapping[str, int] = field(default_factory=dict)
    version: str = ""

    def is_workday(self, day: date) -> bool:
        """该日期是否是工作日。"""
        if day in self.holidays:
            return False
        if day in self.makeup_workdays:
            return True
        return day.weekday() in self.workdays

    def covers(self, day: date) -> bool:
        """该日期是否在日历有效期内。"""
        if self.valid_from is not None and day < self.valid_from:
            return False
        if self.valid_until is not None and day > self.valid_until:
            return False
        return True

    def pending_for(self, day: date) -> Optional[PendingPeriod]:
        """该日是否落在尚未登记的节假日区间。"""
        return self.coverage.pending_for(day)


def _parse_date(value: object, field_name: str) -> date:
    """把文本转成日期；不合法时给可读错误。

    Args:
        value: 待解析的值。
        field_name: 字段名（写进错误信息）。

    Returns:
        :class:`datetime.date`。

    Raises:
        ValueError: 值不是 ``YYYY-MM-DD`` 形态的日期。
    """
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"工作日历的 {field_name} 必须是 YYYY-MM-DD 形态的日期，"
            f"实际读到 {value!r}"
        ) from error


def _parse_dates(raw: object, field_name: str) -> FrozenSet[date]:
    """把日期列表转成日期集合。"""
    if raw is None:
        return frozenset()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"工作日历的 {field_name} 必须是列表")
    return frozenset(_parse_date(item, field_name) for item in raw)


def _parse_int_map(raw: object, field_name: str) -> Dict[str, int]:
    """把「键: 整数」映射解析成字典。"""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"工作日历的 {field_name} 必须是映射")
    result: Dict[str, int] = {}
    for key, value in raw.items():
        try:
            number = int(value)
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"工作日历的 {field_name}.{key} 必须是整数，实际读到 {value!r}"
            ) from error
        if number < 0:
            raise ValueError(
                f"工作日历的 {field_name}.{key} 不能为负数，实际读到 {number}"
            )
        result[str(key)] = number
    return result


def _parse_coverage(raw: object) -> CalendarCoverage:
    """解析覆盖度声明。"""
    if raw is None:
        return CalendarCoverage()
    if not isinstance(raw, Mapping):
        raise ValueError("工作日历的 coverage 必须是映射")
    status = str(raw.get("status") or "full")
    if status not in ("full", "partial"):
        raise ValueError(
            f"工作日历的 coverage.status 只能是 full 或 partial，实际读到 {status!r}"
        )
    periods: List[PendingPeriod] = []
    for item in raw.get("pending_periods") or []:
        if not isinstance(item, Mapping):
            raise ValueError("工作日历的 coverage.pending_periods 每项必须是映射")
        start = _parse_date(item.get("start"), "coverage.pending_periods.start")
        end = _parse_date(item.get("end"), "coverage.pending_periods.end")
        if end < start:
            raise ValueError(
                f"工作日历的未登记区间 {start} ~ {end} 结束日早于起始日"
            )
        periods.append(
            PendingPeriod(
                start=start,
                end=end,
                label=str(item.get("label") or "未登记节假日区间"),
            )
        )
    return CalendarCoverage(status=status, pending_periods=tuple(periods))


def load_calendar(path: Path) -> WorkCalendar:
    """读取院内工作日历。

    Args:
        path: 日历 YAML 路径。

    Returns:
        :class:`WorkCalendar`。

    Raises:
        FileNotFoundError: 文件不存在。
        ValueError: 文件结构不合法。
    """
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, Mapping):
        raise ValueError("工作日历文件必须是映射")

    workdays_raw = raw.get("workdays")
    if workdays_raw is None:
        workdays = frozenset({0, 1, 2, 3, 4})
    else:
        if not isinstance(workdays_raw, (list, tuple)):
            raise ValueError("工作日历的 workdays 必须是列表")
        workdays = frozenset(int(item) for item in workdays_raw)
        for item in workdays:
            if not 0 <= item <= 6:
                raise ValueError(
                    f"工作日历的 workdays 只能是 0–6（周一为 0），实际读到 {item}"
                )

    boundary = raw.get("day_boundary_hour", 6)
    try:
        boundary_hour = int(boundary)
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"工作日历的 day_boundary_hour 必须是 0–23 的整数，实际读到 {boundary!r}"
        ) from error
    if not 0 <= boundary_hour <= 23:
        raise ValueError(
            f"工作日历的 day_boundary_hour 必须是 0–23 的整数，实际读到 {boundary_hour}"
        )

    valid_from = (
        _parse_date(raw["valid_from"], "valid_from") if raw.get("valid_from") else None
    )
    valid_until = (
        _parse_date(raw["valid_until"], "valid_until")
        if raw.get("valid_until")
        else None
    )
    if valid_from and valid_until and valid_until < valid_from:
        raise ValueError(
            f"工作日历的有效期 {valid_from} ~ {valid_until} 结束日早于起始日"
        )

    return WorkCalendar(
        workdays=workdays,
        holidays=_parse_dates(raw.get("holidays"), "holidays"),
        makeup_workdays=_parse_dates(raw.get("makeup_workdays"), "makeup_workdays"),
        day_boundary_hour=boundary_hour,
        valid_from=valid_from,
        valid_until=valid_until,
        coverage=_parse_coverage(raw.get("coverage")),
        frequency_thresholds=_parse_int_map(
            raw.get("frequency_thresholds"), "frequency_thresholds"
        ),
        staff_level_weekly_thresholds=_parse_int_map(
            raw.get("staff_level_weekly_thresholds"),
            "staff_level_weekly_thresholds",
        ),
        version=str(raw.get("version") or ""),
    )


# —— 住院日切窗 ——


def _stay_days(ctx: VisitContext) -> List[date]:
    """住院期间的每一天。

    住院日缺失时返回空列表——频次按住院日切窗，没有住院日就判不了。
    """
    if ctx.in_date is None:
        return []
    end = ctx.out_date or ctx.in_date
    if end < ctx.in_date:
        end = ctx.in_date
    days: List[date] = []
    cursor = ctx.in_date
    while cursor <= end:
        days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _attribute_day(
    ctx: VisitContext,
    event,
    boundary_hour: int,
) -> date:
    """查房记录归属的住院日。

    跨零点归属：记录时间早于 ``boundary_hour`` 的，归入**前一个住院日**
    （凌晨 1 点记的查房是头一天夜班的查房）；再早于入院时刻的，归入院日。

    Args:
        ctx: 判定上下文。
        event: 查房记录。
        boundary_hour: 跨零点归属小时。

    Returns:
        归属的住院日。
    """
    day = event.event_time.date()
    if event.event_time.hour < boundary_hour:
        day -= timedelta(days=1)
    if ctx.in_date is not None and day < ctx.in_date:
        day = ctx.in_date
    return day


@dataclass
class _Rounds:
    """一次住院的查房记录切窗结果。

    Attributes:
        counted: 计入频次的查房，键为归属住院日。
        amended: 补记记录（不计入频次），键为归属住院日。
        outside: 落在住院期之外的查房记录。
    """

    counted: Dict[date, List] = field(default_factory=dict)
    amended: Dict[date, List] = field(default_factory=dict)
    outside: List = field(default_factory=list)


def _rounds_by_day(
    ctx: VisitContext,
    count_kind: str,
    boundary_hour: int,
) -> _Rounds:
    """把查房记录按归属住院日切窗。

    同一份文书经两条取数路径进来只算一次（按 ``doc_id`` 去重）；同一文书既有
    当场记录又有补记版本时，当场记录照常计数，补记只留档不计数。
    """
    unique: Dict[str, object] = {}
    for event in ctx.events_of(count_kind):
        existing = unique.get(event.doc_id)
        if existing is None:
            unique[event.doc_id] = event
            continue
        # 已有当场记录就不再让补记顶替它。
        if existing.amend_flag and not event.amend_flag:
            unique[event.doc_id] = event

    result = _Rounds()
    stay_start = ctx.in_date
    stay_end = ctx.out_date or ctx.in_date

    for event in unique.values():
        day = _attribute_day(ctx, event, boundary_hour)
        if stay_start is not None and not (
            stay_start <= day <= (stay_end or stay_start)
        ):
            result.outside.append(event)
            continue
        bucket = result.amended if event.amend_flag else result.counted
        bucket.setdefault(day, []).append(event)

    for bucket in (result.counted, result.amended):
        for events in bucket.values():
            events.sort(key=lambda item: (item.event_time, item.doc_id))

    return result


def _evidence_of(ctx: VisitContext, events: Sequence, note: str = "") -> Tuple[EvidenceRef, ...]:
    """把查房记录转成可回指的证据条目。"""
    items: List[EvidenceRef] = []
    for event in events:
        items.append(
            EvidenceRef(
                doc_id=event.doc_id,
                doc_time=event.event_time,
                staff_code=event.staff_code,
                staff_level=ctx.staff_level_of(event.staff_code) or "",
                source_ref=event.source_ref,
                note=note,
            )
        )
    return tuple(items)


#: 计数结论的三种状态。
COUNT_COMPLIANT = "compliant"
#: 场次够，但靠的是补记：只标记，不判违规，也不算达标。
COUNT_AMENDED = "amended"
#: 场次确实不够：判频次不足。
COUNT_SHORT = "short"


@dataclass(frozen=True)
class _Count:
    """一次切窗的计数结果。

    Attributes:
        status: 三种状态之一。
        actual: 当场记录的次数（补记不计入）。
        amended: 补记记录的条数。
        threshold: 该窗口要求的次数。
        missing: 真正缺的次数（按「确实发生过的查房」算）。
    """

    status: str
    actual: int
    amended: int
    threshold: int
    missing: int


def _count_rounds(actual: int, amended: int, threshold: int) -> _Count:
    """按「补记只标记不判违规」的纪律判一次计数。

    纪律三条：

    * **当场记录够** → 达标；
    * **窗口里有补记记录** → 当天的查房次数**不可靠**：补记说明这一次记录
      交得迟，不能证明当场只查了这么多次。官方文件未规定补记是否违规
      （判不了清单 R18），所以**既不判达标也不判违规**，只标记出来请人确认
      ——不能拿补记充数判合规，也不能拿补记凑出一张假断点；
    * **没有任何补记、当场记录也不够** → 场次确实不足，判频次不足。
    """
    if actual >= threshold:
        return _Count(COUNT_COMPLIANT, actual, amended, threshold, 0)
    if amended > 0:
        return _Count(COUNT_AMENDED, actual, amended, threshold, threshold - actual - amended)
    return _Count(COUNT_SHORT, actual, amended, threshold, threshold - actual - amended)



def _is_workday(
    ctx: VisitContext,
    calendar: Optional[WorkCalendar],
    day: date,
    single_day_stay: bool,
) -> Optional[bool]:
    """判断某天是否工作日；判不出来时返回 ``None``。

    住院上下文里的「是否工作日」标志只对**单日住院**有效：一次住院跨了
    周末，一个标志说明不了三天分别是工作日还是休息日——那种情况一律按院内
    日历逐日判定。
    """
    if single_day_stay and ctx.is_working_day is not None:
        return ctx.is_working_day
    if calendar is None:
        return None
    return calendar.is_workday(day)


def _calendar_gap(calendar: Optional[WorkCalendar], day: date) -> Optional[str]:
    """该日是否落在日历没覆盖的地方；覆盖不了时给一句可读说明。"""
    if calendar is None:
        return "院内工作日历没取到，无法切分工作日与非工作日"
    if not calendar.covers(day):
        return (
            f"院内工作日历只维护到 {calendar.valid_until or '未标注'}，"
            f"{day:%Y-%m-%d} 这天没有日历口径，需先按院历补录"
        )
    period = calendar.pending_for(day)
    if period is not None:
        return (
            f"{day:%Y-%m-%d} 落在尚未登记的法定节假日区间"
            f"（{period.label}），需先按院历补录后再判"
        )
    return None


def _resolve_thresholds(
    rule: RuleSpec,
    calendar: Optional[WorkCalendar],
) -> Tuple[Dict[str, int], str]:
    """取每日查房次数阈值。

    条款表是判定口径的真源；院内日历里的同名阈值只作核对：两边不一致时
    仍按条款表判，并把差异写进说明，不静默按日历算。

    Returns:
        ``(阈值, 差异说明)``；说明为空表示两边一致或只有一边有值。
    """
    rule_thresholds = {
        str(key): int(value)
        for key, value in (rule.params.get("thresholds") or {}).items()
    }
    calendar_thresholds = dict(calendar.frequency_thresholds or {}) if calendar else {}
    note = ""
    if rule_thresholds and calendar_thresholds and rule_thresholds != calendar_thresholds:
        note = (
            f"{rule.rule_code}：条款表阈值 {rule_thresholds} 与院内日历口径 "
            f"{calendar_thresholds} 不一致，判定以条款表为准"
        )
    if rule_thresholds:
        return rule_thresholds, note
    return calendar_thresholds, note


def _resolve_staff_thresholds(
    rule: RuleSpec,
    calendar: Optional[WorkCalendar],
) -> Tuple[Dict[str, int], str]:
    """取级别医师每周查房次数阈值（口径同 :func:`_resolve_thresholds`）。"""
    rule_thresholds = {
        str(key): int(value)
        for key, value in (rule.params.get("staff_level_thresholds") or {}).items()
    }
    calendar_thresholds = (
        dict(calendar.staff_level_weekly_thresholds or {}) if calendar else {}
    )
    note = ""
    if rule_thresholds and calendar_thresholds and rule_thresholds != calendar_thresholds:
        note = (
            f"{rule.rule_code}：条款表周次数阈值 {rule_thresholds} 与院内日历口径 "
            f"{calendar_thresholds} 不一致，判定以条款表为准"
        )
    if rule_thresholds:
        return rule_thresholds, note
    return calendar_thresholds, note


def _resolve_calendar(
    rule: RuleSpec,
    ctx: VisitContext,
    calendar: Optional[WorkCalendar],
) -> Optional[WorkCalendar]:
    """取工作日历：显式传入的优先，其次按条款声明的路径读。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。
        calendar: 显式传入的日历。

    Returns:
        日历；取不到时返回 ``None``。
    """
    if calendar is not None:
        return calendar
    calendar_path = rule.params.get("calendar_path")
    if not calendar_path:
        return None
    path = Path(calendar_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent.parent / path
    try:
        return load_calendar(path)
    except (FileNotFoundError, ValueError):
        return None


def _day_window(
    rule: RuleSpec,
    ctx: VisitContext,
    calendar: Optional[WorkCalendar],
) -> OperatorOutcome:
    """按住院日逐日切窗计数。"""
    outcome = OperatorOutcome()
    count_kind = str(rule.params.get("count_node_kind") or "")

    thresholds, threshold_note = _resolve_thresholds(rule, calendar)
    if threshold_note:
        outcome.note(threshold_note)
    if not thresholds:
        outcome.note(f"{rule.rule_code}：条款未声明查房频次阈值，本次不判")
        return outcome

    days = _stay_days(ctx)
    if not days:
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=count_kind,
                missing_fields=("missing_field",),
                detail="缺入院日期，切不出住院日窗口",
                expected_time_field="doc_time",
            )
        )
        return outcome

    boundary_hour = calendar.day_boundary_hour if calendar else 6
    rounds = _rounds_by_day(ctx, count_kind, boundary_hour)
    for event in rounds.outside:
        outcome.note(
            f"{rule.rule_code}：查房记录 {event.doc_id}"
            f"（{event.event_time:%Y-%m-%d %H:%M}）不在住院期内，未计入频次"
        )

    single_day_stay = len(days) == 1

    for day in days:
        # 入院当日不按整天要求判查房频次：病人是当天入院的，住院时长不足
        # 一天，拿「每天至少 2 次」的整天要求去量它，就是拿制度凑断点。
        # 住院期**只有一天**时除外——那一天的住院期就是全部，没有更长的
        # 住院期可参照，仍按当天要求判。
        if not single_day_stay and day == days[0]:
            outcome.note(
                f"{rule.rule_code}：{day:%Y-%m-%d} 是入院当日，住院时长不足一天，"
                "不按整天要求判查房频次，本次不判"
            )
            continue

        gap = _calendar_gap(calendar, day)
        if gap is not None:
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=count_kind,
                    missing_fields=("calendar",),
                    detail=gap,
                    doc_id=f"{DAY_ANCHOR}{day:%Y-%m-%d}",
                    doc_time=datetime.combine(day, datetime.min.time()),
                    expected_time_field="doc_time",
                )
            )
            continue

        workday = _is_workday(ctx, calendar, day, single_day_stay)
        if workday is None:
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=count_kind,
                    missing_fields=("calendar",),
                    detail="院内工作日历没取到，无法切分工作日与非工作日",
                    expected_time_field="doc_time",
                )
            )
            continue

        threshold = int(thresholds.get("workday" if workday else "non_workday") or 0)
        counted = rounds.counted.get(day, [])
        amended = rounds.amended.get(day, [])
        result = _count_rounds(len(counted), len(amended), threshold)
        evidence = _evidence_of(ctx, counted) + _evidence_of(ctx, amended, AMENDED_NOTE)
        day_label = f"{day:%Y-%m-%d} 是{'工作日' if workday else '非工作日'}"

        if result.status == COUNT_COMPLIANT:
            outcome.add_compliant(
                rule,
                node_kind=count_kind,
                doc_id=counted[0].doc_id if counted else "",
                doc_time=(
                    counted[0].event_time
                    if counted
                    else datetime.combine(day, datetime.min.time())
                ),
                expected_time_field="doc_time",
                note=(
                    f"{rule.rule_code}：{day_label}，"
                    f"查房 {result.actual} 次，达到要求的 {threshold} 次"
                ),
                evidence=evidence,
            )
            continue

        if result.status == COUNT_AMENDED:
            outcome.add(
                make_amended(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=count_kind,
                    doc_id=f"{DAY_ANCHOR}{day:%Y-%m-%d}",
                    doc_time=datetime.combine(day, datetime.min.time()),
                    expected_time_field="doc_time",
                    detail=(
                        f"{day_label}，条款要求 {threshold} 次，当场记录 {result.actual} 次、"
                        f"另有 {result.amended} 条补记记录；补记只标记不判违规，"
                        "是否达标请人工确认"
                    ),
                    evidence=evidence,
                )
            )
            continue

        amended_hint = (
            f"（另有 {result.amended} 条补记记录，补记不计入频次）"
            if result.amended
            else ""
        )
        outcome.add(
            Verdict(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                node_kind=count_kind,
                verdict=VERDICT_FREQUENCY,
                basis_clause=rule.basis_clause,
                doc_id=f"{DAY_ANCHOR}{day:%Y-%m-%d}",
                doc_time=datetime.combine(day, datetime.min.time()),
                expected_time_field="doc_time",
                reason=(
                    f"{rule.rule_code}：{day_label}，"
                    f"当场查房记录 {result.actual} 次，低于要求的 {threshold} 次，"
                    f"缺 {result.missing} 次{amended_hint}"
                ),
                evidence=evidence,
            )
        )

    return outcome


def _week_key(day: date) -> Tuple[int, int]:
    """住院日所属的 ISO 周（年, 周号）。"""
    iso = day.isocalendar()
    return (iso[0], iso[1])


def _stay_weeks(ctx: VisitContext) -> List[Tuple[int, int]]:
    """住院期间涉及的每一周（ISO 周）。"""
    days = _stay_days(ctx)
    if not days:
        return []
    keys: List[Tuple[int, int]] = []
    for day in days:
        key = _week_key(day)
        if key not in keys:
            keys.append(key)
    return sorted(keys)


def _week_window(
    rule: RuleSpec,
    ctx: VisitContext,
    calendar: Optional[WorkCalendar],
) -> OperatorOutcome:
    """按级别医师周次数计数。"""
    outcome = OperatorOutcome()
    count_kind = str(rule.params.get("count_node_kind") or "")

    thresholds, threshold_note = _resolve_staff_thresholds(rule, calendar)
    if threshold_note:
        outcome.note(threshold_note)
    if not thresholds:
        outcome.note(f"{rule.rule_code}：条款未声明级别医师周次数阈值，本次不判")
        return outcome

    boundary_hour = calendar.day_boundary_hour if calendar else 6
    rounds = _rounds_by_day(ctx, count_kind, boundary_hour)
    for event in rounds.outside:
        outcome.note(
            f"{rule.rule_code}：查房记录 {event.doc_id}"
            f"（{event.event_time:%Y-%m-%d %H:%M}）不在住院期内，未计入周次数"
        )

    counted_rounds: List = []
    for day, events in sorted(rounds.counted.items()):
        counted_rounds.extend(events)

    amended_rounds: List = []
    for day, events in sorted(rounds.amended.items()):
        amended_rounds.extend(events)

    # 本次住院压根没有查房记录：级别医师周次数无从谈起，本次不判。
    # 「一次都没查」由每日频次条款（R7）去报，这一条不重复报。
    if not counted_rounds and not amended_rounds:
        outcome.note(f"{rule.rule_code}：本次住院没有 {count_kind} 记录，本次不判")
        return outcome

    weeks = _stay_weeks(ctx)
    if not weeks:
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=count_kind,
                missing_fields=("missing_field",),
                detail="缺入院日期，切不出住院周窗口",
                expected_time_field="doc_time",
            )
        )
        return outcome

    if not ctx.staff_levels:
        outcome.add(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                node_kind=count_kind,
                missing_fields=("staff_level",),
                detail="主数据没有医师级别，无法判断哪几场查房算级别医师查房",
                expected_time_field="doc_time",
            )
        )
        return outcome

    #: 只判**本次住院里出现过**的级别：花名册上压根没有主任医师查房的病房，
    #: 不拿别人的条款去套；出现了却不够次数，才是频次不足。
    seen_levels: Set[str] = set()
    for event in counted_rounds + amended_rounds:
        level = ctx.staff_level_of(event.staff_code)
        if level:
            seen_levels.add(level)

    for level in sorted(thresholds):
        if level not in seen_levels:
            outcome.note(
                f"{rule.rule_code}：本次住院没有 {staff_level_label(level)}的查房记录，"
                "该级别的周次数本次不判"
            )

    for year, week in weeks:
        week_rounds = [
            event
            for event in counted_rounds
            if _week_key(_attribute_day(ctx, event, boundary_hour)) == (year, week)
        ]
        week_amended = [
            event
            for event in amended_rounds
            if _week_key(_attribute_day(ctx, event, boundary_hour)) == (year, week)
        ]
        if not week_rounds and not week_amended:
            outcome.note(
                f"{rule.rule_code}：{year} 年第 {week} 周本次住院没有查房记录，"
                "该周不判级别医师周次数"
            )
            continue

        unknown = sorted(
            {
                event.staff_code
                for event in week_rounds + week_amended
                if not ctx.staff_level_of(event.staff_code)
            }
        )
        if unknown:
            outcome.add(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=count_kind,
                    missing_fields=("staff_level",),
                    detail=(
                        f"{year} 年第 {week} 周有 {len(unknown)} 场查房查不到医师级别"
                        f"（工号 {'、'.join(unknown)}），需先在主数据里绑定人员"
                    ),
                    doc_id=f"{WEEK_ANCHOR}{year}-W{week:02d}",
                    doc_time=datetime.combine(
                        date.fromisocalendar(year, week, 1), datetime.min.time()
                    ),
                    expected_time_field="doc_time",
                )
            )
            continue

        by_level: Dict[str, List] = {}
        amended_by_level: Dict[str, List] = {}
        for event in week_rounds:
            level = ctx.staff_level_of(event.staff_code) or ""
            by_level.setdefault(level, []).append(event)
        for event in week_amended:
            level = ctx.staff_level_of(event.staff_code) or ""
            amended_by_level.setdefault(level, []).append(event)

        # 住院没有覆盖整周时，周次数只能按住院期内的实际次数判，可能低估缺次：
        # 说清楚，别让质控员以为这就是全周的账。
        week_start_day = date.fromisocalendar(year, week, 1)
        week_end_day = week_start_day + timedelta(days=6)
        if ctx.in_date and ctx.out_date and (
            ctx.in_date > week_start_day or ctx.out_date < week_end_day
        ):
            outcome.note(
                f"{rule.rule_code}：{year} 年第 {week} 周本次住院只覆盖部分日期，"
                "周次数按住院期内的实际次数判定，可能低估缺次，请人工复核"
            )

        for level, threshold in sorted(thresholds.items()):
            if level not in seen_levels:
                continue
            level_name = staff_level_label(level)
            anchor = f"{WEEK_ANCHOR}{year}-W{week:02d}"
            week_start = datetime.combine(
                date.fromisocalendar(year, week, 1), datetime.min.time()
            )
            level_rounds = by_level.get(level, [])
            level_amended = amended_by_level.get(level, [])
            result = _count_rounds(len(level_rounds), len(level_amended), threshold)
            evidence = _evidence_of(ctx, level_rounds) + _evidence_of(
                ctx, level_amended, AMENDED_NOTE
            )

            if result.status == COUNT_COMPLIANT:
                outcome.add_compliant(
                    rule,
                    node_kind=count_kind,
                    doc_id=level_rounds[0].doc_id if level_rounds else "",
                    doc_time=(
                        level_rounds[0].event_time if level_rounds else week_start
                    ),
                    expected_time_field="doc_time",
                    note=(
                        f"{rule.rule_code}：{year} 年第 {week} 周 {level_name}查房 "
                        f"{result.actual} 次，达到要求的 {threshold} 次"
                    ),
                    evidence=evidence,
                )
                continue

            if result.status == COUNT_AMENDED:
                outcome.add(
                    make_amended(
                        rule_code=rule.rule_code,
                        rule_clause=rule.clause,
                        basis_clause=rule.basis_clause,
                        node_kind=count_kind,
                        doc_id=anchor,
                        doc_time=week_start,
                        expected_time_field="doc_time",
                        detail=(
                            f"{year} 年第 {week} 周条款要求 {threshold} 次，"
                            f"当场记录 {result.actual} 次、另有 {result.amended} 条补记记录；"
                            "补记只标记不判违规，是否达标请人工确认"
                        ),
                        evidence=evidence,
                    )
                )
                continue

            amended_hint = (
                f"（另有 {result.amended} 条补记记录，补记不计入频次）"
                if result.amended
                else ""
            )
            outcome.add(
                Verdict(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    node_kind=count_kind,
                    verdict=VERDICT_FREQUENCY,
                    basis_clause=rule.basis_clause,
                    doc_id=anchor,
                    doc_time=week_start,
                    expected_time_field="doc_time",
                    reason=(
                        f"{rule.rule_code}：{year} 年第 {week} 周 {level_name}查房 "
                        f"{result.actual} 次，低于要求的 {threshold} 次，"
                        f"缺 {result.missing} 次{amended_hint}"
                    ),
                    evidence=evidence,
                )
            )

    return outcome


def evaluate_frequency(
    rule: RuleSpec,
    ctx: VisitContext,
    table=None,
    settings=None,
) -> OperatorOutcome:
    """查房频次判定。

    Args:
        rule: 条款声明。
        ctx: 判定上下文。
        table: 条款表（本算子用不到，保留以统一算子签名）。
        settings: 判定引擎设置；工作日历从 ``settings.calendar`` 取，
            缺省再按条款声明的路径读取。

    Returns:
        :class:`OperatorOutcome`。
    """
    calendar = getattr(settings, "calendar", None) if settings else None
    window = str(rule.params.get("window") or "")
    if window == "day":
        return _day_window(rule, ctx, _resolve_calendar(rule, ctx, calendar))
    if window == "week":
        return _week_window(rule, ctx, _resolve_calendar(rule, ctx, calendar))

    outcome = OperatorOutcome()
    outcome.note(f"{rule.rule_code}：未声明切窗口径（{window}），本次不判")
    return outcome
