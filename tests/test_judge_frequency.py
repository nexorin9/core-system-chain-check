"""查房频次算子的验收。

五类必答用例逐条钉死：

1. **工作日缺 1 次** —— 差一次也要报出来，并说清是哪天、缺几次、当天记了哪几场；
2. **非工作日达标** —— 阈值随日历切换，不能一律按 2 次判；
3. **级别医师周次数不足** —— 要点名缺的是哪一级医师查房；
4. **补记不计入** —— 事后补写的查房不算当场那次，但当场那次照常计数；
5. **日历缺失拒判** —— 没有院内日历就拒判，不拿默认日历硬算。

外加几条边界：跨零点归入院日、日历未登记的节假日区间不判、日历有效期外
不判、住院期外的查房不计入、阈值口径不一致以条款表为准、同一份文书经两条
取数路径进来只算一次。
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
from typing import Any, List, Mapping, Optional, Sequence

from csqc.judge.context import build_visit_context
from csqc.judge.engine import JudgeEngine
from csqc.judge.frequency import (
    AMENDED_NOTE,
    load_calendar,
)
from csqc.judge.verdicts import VERDICT_COMPLIANT, VERDICT_REJECTED
from csqc.models import VisitDocEvent
from csqc.rules.schema import (
    DEFAULT_TABLE_PATH,
    load_raw_table,
    load_rule_table,
    validate,
)

TABLE = load_rule_table()
ENGINE = JudgeEngine(TABLE)

#: 产品随附的院内工作日历。
CALENDAR_PATH = DEFAULT_TABLE_PATH.parent / "calendar.yaml"
SHIPPED_CALENDAR = load_calendar(CALENDAR_PATH)


# —— 造数据 ——


def _event(
    doc_id: str,
    node_kind: str,
    when: str,
    *,
    staff: str = "S001",
    amend: bool = False,
    visit: str = "V001",
) -> VisitDocEvent:
    """造一条事件。"""
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code=staff,
        template_code="",
        amend_flag=amend,
        source_ref=f"batch:{doc_id}",
    )


def _ctx(
    events: Sequence[VisitDocEvent],
    *,
    context: Optional[Mapping[str, Any]] = None,
    visit: str = "V001",
):
    """造一次住院的判定上下文。"""
    return build_visit_context(
        visit,
        list(events),
        dept_code="0703",
        raw_context=dict(context or {}),
    )


def _rule(judgement, rule_code: str) -> List:
    """取某条款的全部结论。"""
    return [item for item in judgement.verdicts if item.rule_code == rule_code]


def _violations(judgement, rule_code: str) -> List:
    """取某条款的违规结论。"""
    return [
        item
        for item in _rule(judgement, rule_code)
        if item.verdict == "频次不足"
    ]


def _rejects(judgement, rule_code: str) -> List:
    """取某条款的拒判结论。"""
    return [
        item for item in _rule(judgement, rule_code) if item.verdict == VERDICT_REJECTED
    ]


def _compliant(judgement, rule_code: str) -> List:
    """取某条款的合规结论。"""
    return [
        item
        for item in _rule(judgement, rule_code)
        if item.verdict == VERDICT_COMPLIANT
    ]


def _engine_without_calendar() -> JudgeEngine:
    """造一个取不到院内日历的判定引擎。"""
    raw = load_raw_table(DEFAULT_TABLE_PATH)
    for rule in raw["rules"]:
        if rule["rule_code"] in ("R7", "R8"):
            rule["params"]["calendar_path"] = "rules/__no_such_calendar__.yaml"
    return JudgeEngine(validate(raw))


# —— ① 工作日缺 1 次 ——


def test_workday_missing_one_round_is_reported():
    """工作日只查了 1 次（要求 2 次）：报频次不足，并说清缺几次、缺哪天。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R7")
    assert violations, "工作日查房少 1 次没有判出频次不足"
    item = violations[0]
    assert item.node_kind == "ward_round"
    assert item.expected_time_field == "doc_time"
    assert "2026-11-23" in item.reason
    assert "缺 1 次" in item.reason
    assert "工作日" in item.reason
    assert item.doc_id == "DAY-2026-11-23", "频次结论按住院日定位，不指某一份文书"


def test_workday_shortfall_carries_the_records_that_were_counted():
    """缺几次也得让人看到当天实际记了哪几场——每场可点回文书与时间。"""
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S001"),
            _event("DOC-7", "ward_round", "2026-11-23 16:00", staff="S002"),
            _event("DOC-8", "ward_round", "2026-11-23 20:00", staff="S003"),
        ],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R7"), "满 2 次就不该报频次不足"
    compliant = _compliant(judgement, "R7")
    assert compliant, "达标的住院日也要给一条合规结论"
    assert [ref.doc_id for ref in compliant[0].evidence] == ["DOC-6", "DOC-7", "DOC-8"]
    assert compliant[0].evidence[0].doc_time == datetime(2026, 11, 23, 9, 0)
    assert compliant[0].evidence[0].source_ref == "batch:DOC-6"


# —— ② 非工作日达标 ——


def test_non_workday_only_needs_one_round():
    """非工作日阈值是 1 次：查了 1 次即达标，不能按工作日的 2 次判。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-28 09:00")],
        context={"in_date": "2026-11-28", "out_date": "2026-11-28"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R7"), "非工作日查 1 次就达标"
    compliant = _compliant(judgement, "R7")
    assert compliant and "非工作日" in compliant[0].reason


def test_non_workday_missing_round_is_reported():
    """非工作日一次都没查，也要报出来（阈值 1 次）。"""
    ctx = _ctx(
        [],
        context={"in_date": "2026-11-28", "out_date": "2026-11-28"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R7")
    assert violations, "非工作日完全没查房没有报出来"
    assert "缺 1 次" in violations[0].reason


# —— ③ 级别医师周次数不足 ——


def test_senior_doctor_weekly_count_shortfall_names_the_level():
    """主任医师一周只查了 1 次：报频次不足，并点名缺的是哪一级医师查房。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S100")],
        context={
            "in_date": "2026-11-23",
            "out_date": "2026-11-23",
            "staff_levels": {"S100": "chief"},
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R8")
    assert violations, "主任医师周查房不足没有判出频次不足"
    item = violations[0]
    assert "主任医师" in item.reason, "要写明缺的是哪一级医师查房"
    assert "缺 1 次" in item.reason
    assert item.doc_id == "WEEK-2026-W48"
    assert [ref.doc_id for ref in item.evidence] == ["DOC-6"]
    assert item.evidence[0].staff_level == "chief"


def test_senior_doctor_weekly_count_meets_threshold():
    """主任医师一周查够 2 次即达标。"""
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S100"),
            _event("DOC-7", "ward_round", "2026-11-24 09:00", staff="S100"),
        ],
        context={
            "in_date": "2026-11-23",
            "out_date": "2026-11-24",
            "staff_levels": {"S100": "chief"},
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R8")
    compliant = _compliant(judgement, "R8")
    assert compliant and "主任医师" in compliant[0].reason


def test_staff_level_missing_is_rejected():
    """查得到查房记录、查不到医师级别：该子项拒判，并写明缺什么。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S100")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = _rejects(judgement, "R8")
    assert rejects, "医师级别缺失没有进拒判队列"
    assert "staff_level" in rejects[0].missing_fields
    assert "因缺少" in rejects[0].reason and "无法判定" in rejects[0].reason
    assert not _violations(judgement, "R8"), "级别不明时不能判频次不足"


def test_unbound_staff_is_rejected_not_counted_as_zero():
    """查房人工号在主数据里绑不上：拒判，不当成「该级别一次没查」。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S999")],
        context={
            "in_date": "2026-11-23",
            "out_date": "2026-11-23",
            "staff_levels": {"S100": "chief"},
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = _rejects(judgement, "R8")
    assert rejects and "staff_level" in rejects[0].missing_fields
    assert "S999" in rejects[0].reason
    assert not _violations(judgement, "R8")


def test_level_never_seen_in_this_visit_is_not_judged():
    """本次住院压根没有主治医师查房：不拿主治医师的阈值去套这个住院。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00", staff="S100")],
        context={
            "in_date": "2026-11-23",
            "out_date": "2026-11-23",
            "staff_levels": {"S100": "chief"},
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    reasons = " ".join(item.reason for item in _violations(judgement, "R8"))
    assert "主治医师" not in reasons
    assert any("主治医师" in note for note in judgement.notes)


# —— ④ 补记不计入 ——


def test_amended_round_does_not_produce_a_frequency_violation():
    """当天只有补记的查房：补记不计入达标，也不据此判频次不足。

    当天的查房次数有补记记录就不可靠（补记说明这一次记录交得迟，不能证明
    当场只查了这么多次），官方文件又未规定补记是否违规，所以**既不判达标
    也不判违规**，只标记出来送人工确认。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00", amend=True)],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R7"), "拿补记记录判了频次不足"
    markers = [item for item in judgement.amended if item.rule_code == "R7"]
    assert markers, "补记没有标记出来"
    assert "补记" in markers[0].reason
    assert any(ref.note == AMENDED_NOTE for ref in markers[0].evidence)
    assert [ref.doc_id for ref in markers[0].evidence] == ["DOC-6"]


def test_admission_day_is_not_judged_by_daily_frequency():
    """入院当日住院时长不足一天，不按整天要求判查房频次。"""
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
            _event("DOC-7", "ward_round", "2026-11-24 09:00"),
        ],
        context={"in_date": "2026-11-23", "out_date": "2026-11-24"},
    )
    judgement = ENGINE.judge_visit(ctx)

    judged = {item.doc_id for item in _violations(judgement, "R7")}
    assert judged == {"DAY-2026-11-24"}, f"入院当日也判了频次：{judged}"
    assert any("入院当日" in note for note in judgement.notes)


def test_single_day_stay_still_judged_by_daily_frequency():
    """住院期只有一天时没有「更长的住院期」可参照，仍按当天要求判。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R7")
    assert violations, "单日住院的查房频次没有被判"
    assert "缺 1 次" in violations[0].reason


def test_amended_round_alone_does_not_make_the_day_compliant():
    """补记凑够次数也不能判达标：官方没规定补记是否违规，只标记请人确认。"""
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
            _event("DOC-7", "ward_round", "2026-11-23 16:00", amend=True),
        ],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R7"), "补记凑够次数不该判违规"
    assert not _compliant(judgement, "R7"), "补记凑够次数也不能判达标"
    marked = [
        item
        for item in _rule(judgement, "R7")
        if item.verdict == "补记"
    ]
    assert marked, "靠补记凑够次数的当天应进补记标记队列，请人工确认"
    assert "补记" in marked[0].reason


def test_on_time_round_still_counts_when_an_amended_version_also_exists():
    """当场记过一次、事后又补一版：当场那次照常计数，补记不顶替也不加数。"""
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
            _event("DOC-7", "ward_round", "2026-11-23 20:00", amend=True),
        ],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R7"), "靠补记补上的场次不判违规"
    marked = [item for item in _rule(judgement, "R7") if item.verdict == "补记"]
    assert marked, "当场记录 + 补记的当天应进补记标记队列"
    assert "当场记录 1 次" in marked[0].reason
    assert "另有 1 条补记记录" in marked[0].reason
    counted = [ref for ref in marked[0].evidence if ref.note != AMENDED_NOTE]
    assert [ref.doc_id for ref in counted] == ["DOC-6"]


def test_same_document_from_two_sources_is_counted_once():
    """同一份查房文书经两条取数路径进来只算一次。"""
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
        ],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R7")
    assert violations and "当场查房记录 1 次" in violations[0].reason


# —— ⑤ 日历缺失拒判 ——


def test_missing_calendar_is_rejected_not_guessed():
    """取不到院内日历：该子项拒判并写明缺日历，不拿默认日历硬算。"""
    engine = _engine_without_calendar()
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-23 09:00")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = engine.judge_visit(ctx)

    rejects = _rejects(judgement, "R7")
    assert rejects, "日历缺失没有进拒判队列"
    assert "calendar" in rejects[0].missing_fields
    assert "因缺少" in rejects[0].reason and "无法判定" in rejects[0].reason
    assert not _violations(judgement, "R7"), "日历缺失时不能判频次不足"


def test_calendar_file_is_shipped_and_loadable():
    """产品随附院内工作日历：能加载、有版本、有覆盖度声明。"""
    assert CALENDAR_PATH.exists(), "院内工作日历文件缺失"
    assert SHIPPED_CALENDAR.version
    assert SHIPPED_CALENDAR.workdays == frozenset({0, 1, 2, 3, 4})
    assert SHIPPED_CALENDAR.frequency_thresholds == {"workday": 2, "non_workday": 1}
    assert SHIPPED_CALENDAR.staff_level_weekly_thresholds == {"chief": 2, "attending": 3}
    assert SHIPPED_CALENDAR.coverage.status == "partial"
    assert SHIPPED_CALENDAR.coverage.pending_periods


def test_calendar_thresholds_match_the_rule_table():
    """日历口径与条款表口径必须一致：不一致时判定以条款表为准并留下说明。"""
    raw = load_raw_table(DEFAULT_TABLE_PATH)
    day_rule = next(item for item in raw["rules"] if item["rule_code"] == "R7")
    week_rule = next(item for item in raw["rules"] if item["rule_code"] == "R8")
    assert day_rule["params"]["thresholds"] == SHIPPED_CALENDAR.frequency_thresholds
    assert (
        week_rule["params"]["staff_level_thresholds"]
        == SHIPPED_CALENDAR.staff_level_weekly_thresholds
    )


def test_threshold_discrepancy_falls_back_to_the_rule_table():
    """日历口径与条款表不一致：按条款表判，并说明不一致。"""
    calendar = dataclasses.replace(
        SHIPPED_CALENDAR,
        frequency_thresholds={"workday": 9, "non_workday": 9},
    )
    engine = JudgeEngine(TABLE, calendar=calendar)
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
            _event("DOC-7", "ward_round", "2026-11-23 16:00"),
        ],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = engine.judge_visit(ctx)

    assert not _violations(judgement, "R7"), "应以条款表的 2 次为准"
    assert any("不一致" in note and "条款表" in note for note in judgement.notes)


# —— 日历覆盖度边界 ——


def test_unregistered_holiday_window_is_not_judged():
    """落在尚未登记的法定节假日区间：那几天不判，不拿不完整的日历硬算。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-02-18 09:00")],
        context={"in_date": "2026-02-18", "out_date": "2026-02-18"},
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = _rejects(judgement, "R7")
    assert rejects, "未登记的节假日区间没有进拒判队列"
    assert "calendar" in rejects[0].missing_fields
    assert "待院历补录" in rejects[0].reason
    assert not _violations(judgement, "R7")


def test_date_outside_calendar_validity_is_not_judged():
    """超出日历有效期的日期：不判，等院历更新。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2027-01-05 09:00")],
        context={"in_date": "2027-01-05", "out_date": "2027-01-05"},
    )
    judgement = ENGINE.judge_visit(ctx)

    rejects = _rejects(judgement, "R7")
    assert rejects and "calendar" in rejects[0].missing_fields
    assert not _violations(judgement, "R7")


def test_round_across_midnight_belongs_to_the_previous_stay_day():
    """凌晨 1 点记的查房归前一个住院日，不算成第二天的一次。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-28 01:00")],
        context={"in_date": "2026-11-27", "out_date": "2026-11-27"},
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R7")
    assert violations, "跨零点的查房应计入前一个住院日，那天仍少于 2 次"
    assert violations[0].doc_id == "DAY-2026-11-27"
    assert not any("不在住院期内" in note for note in judgement.notes)


def test_round_after_discharge_is_not_counted():
    """出院之后的查房记录不计入住院期频次，且要留下说明。"""
    ctx = _ctx(
        [_event("DOC-6", "ward_round", "2026-11-25 09:00")],
        context={"in_date": "2026-11-23", "out_date": "2026-11-23"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert any("不在住院期内" in note for note in judgement.notes)
    violations = _violations(judgement, "R7")
    assert violations and "当场查房记录 0 次" in violations[0].reason


def test_missing_admission_date_is_rejected():
    """缺入院日期切不出住院日窗口：拒判，不静默当成合规。"""
    ctx = _ctx([_event("DOC-6", "ward_round", "2026-11-23 09:00")])
    judgement = ENGINE.judge_visit(ctx)

    rejects = _rejects(judgement, "R7")
    assert rejects and "missing_field" in rejects[0].missing_fields
    assert not _violations(judgement, "R7")


def test_working_day_flag_only_applies_to_a_single_day_stay():
    """「是否工作日」标志只对单日住院有效；跨日住院按院内日历逐日判。"""
    ctx = _ctx(
        [
            _event("DOC-6", "ward_round", "2026-11-23 09:00"),
            _event("DOC-7", "ward_round", "2026-11-24 09:00"),
        ],
        context={
            "in_date": "2026-11-22",
            "out_date": "2026-11-24",
            "is_working_day": False,
        },
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R7")
    # 11-23 是周一、11-24 是周二，都是工作日：每天都要 2 次。
    # （11-22 是入院当日，按住院时长不足一天不判，所以不在里面。）
    assert {item.doc_id for item in violations} == {
        "DAY-2026-11-23",
        "DAY-2026-11-24",
    }
