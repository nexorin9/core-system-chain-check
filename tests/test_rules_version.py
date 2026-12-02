"""条款表版本化与按事件时间选版本的验收。

这组测试守三件事：

1. **按事件时间选版本**——条款锚定的那条记录发生在哪一版的时间区间，就按
   哪一版的条款判；同一次住院跨版本切换时，不同条款可以落在不同版本上；
2. **旧结论不被新版本污染**——指针翻到新版本后，历史事件的结论不变，快照
   仍按当时那版回放；
3. **找不到适用版本就拒判**——不按旧版蒙混过去，说明里写清版本原因。

版本文件与索引：``src/csqc/rules/core_systems.yaml``（索引）、
``core_systems.v1.yaml``（2026.12.01 版）、``core_systems.v2.yaml``
（2026.12.15 版）。两版的可见差异只有一处：R8 级别医师每周查房次数——
第 2 版把副主任医师按官方「中间级别的医师每周至少查房3次」纳入计数。
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence

import pytest

from csqc.db import init_db
from csqc.evidence.indexer import EvidenceTriplet
from csqc.evidence.snapshot import SnapshotStore, record_judgement
from csqc.judge.context import Signer, build_visit_context
from csqc.judge.engine import JudgeEngine
from csqc.judge.verdicts import is_violation
from csqc.models import VisitDocEvent
from csqc.rules.loader import (
    RuleTableIndex,
    load_index,
    no_version_reason,
    rule_effective_now,
)
from csqc.rules.schema import (
    DEFAULT_TABLE_PATH,
    RuleTableError,
    load_raw_table,
    load_rule_table,
    read_table_index,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RULES_DIR = DEFAULT_TABLE_PATH.parent

#: 第 1 版生效期内的一个时刻（术前讨论晚于手术医嘱）。
V1_WHEN = "2026-11-28 09:30"
#: 第 2 版生效期内的一个时刻。
V2_WHEN = "2026-12-16 09:30"

INDEX = RuleTableIndex.load()
V1 = INDEX.versions[0]
V2 = INDEX.versions[1]


# —— 造数据 ——


def _event(
    doc_id: str,
    node_kind: str,
    when: str,
    *,
    staff: str = "S001",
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
        amend_flag=False,
        source_ref=f"batch:{doc_id}",
    )


def _ctx(
    events: Sequence[VisitDocEvent],
    *,
    context: Optional[Mapping[str, Any]] = None,
    signers: Optional[Mapping[str, Sequence[Signer]]] = None,
    visit: str = "V001",
    in_date: str = "",
    out_date: str = "",
):
    """造一次住院的判定上下文。

    ``in_date`` / ``out_date`` 是住院起止日期——查房频次按住院日切窗，没有
    入院日期就切不出窗口，那条条款只能拒判。
    """
    raw = dict(context or {})
    if in_date:
        raw["in_date"] = in_date
    if out_date:
        raw["out_date"] = out_date
    return build_visit_context(
        visit,
        list(events),
        dept_code="0703",
        raw_context=raw,
        signers={key: list(value) for key, value in (signers or {}).items()},
    )


def _engine(index: Optional[RuleTableIndex] = None) -> JudgeEngine:
    """造一个判定引擎（带版本索引或不带）。"""
    table = index.current.table if index is not None else load_rule_table()
    return JudgeEngine(table, index=index)


def _verdicts(judgement, rule_code: str) -> List:
    """取某条款的全部结论。"""
    return [item for item in judgement.verdicts if item.rule_code == rule_code]


def _violations(judgement, rule_code: str) -> List:
    """取某条款的违规结论（倒挂 / 缺环 / 超期 / 缺签 / 频次不足）。"""
    return [
        item
        for item in _verdicts(judgement, rule_code)
        if is_violation(item.verdict)
    ]


def _inversion_events(when: str, visit: str = "V001") -> List[VisitDocEvent]:
    """术前讨论晚于手术医嘱的一组事件（判 R1 倒挂）。"""
    day = when.split(" ")[0]
    return [
        _event("ORD-1", "surgery_order", f"{day} 08:00", visit=visit),
        _event("DOC-1", "preop_discussion", when, visit=visit),
    ]


def _ward_round_events(when: str, staff: str = "S200") -> List[VisitDocEvent]:
    """同一周里由副主任医师写的两次查房记录。

    两次要落在**不同日子**——同一天的多次记录按去重口径只留首次，计数时
    只算一场。
    """
    day = datetime.strptime(when, "%Y-%m-%d %H:%M")
    return [
        _event(
            f"WR-{index}",
            "ward_round",
            (day + timedelta(days=index - 1)).replace(hour=9).strftime(
                "%Y-%m-%d %H:%M"
            ),
            staff=staff,
        )
        for index in (1, 2)
    ]


# —— 版本索引本身 ——


def test_index_registers_two_versions_with_windows():
    assert INDEX.current_version == V1.version
    assert [item.version for item in INDEX.versions] == ["2026.12.01", "2026.12.15"]
    assert V1.effective_from == "2018-11-01"
    assert V1.effective_to == "2026-12-14"
    assert V2.effective_from == "2026-12-15"
    assert V2.effective_to is None
    assert V1.table.version == "2026.12.01"
    assert V2.table.version == "2026.12.15"


def test_every_rule_declares_effective_from_and_to():
    """每条规则都带生效区间，且落在该版本的有效区间内。"""
    for version in INDEX.versions:
        for rule in version.table.rules:
            assert rule.effective_from, f"{version.version} {rule.rule_code} 缺 effective_from"
            assert rule.effective_to is not None or version.effective_to is None
            if rule.effective_to:
                assert rule.effective_to == version.effective_to, (
                    f"{version.version} {rule.rule_code} 的条款区间与版本区间不一致"
                )
                assert rule.effective_from == version.effective_from


def test_index_and_version_files_agree_on_version_number():
    current, entries = read_table_index(DEFAULT_TABLE_PATH)
    assert current == "2026.12.01"
    assert [entry.version for entry in entries] == [
        version.version for version in INDEX.versions
    ]


def test_single_table_file_still_loads_without_index():
    """单表模式：条款表文件不是索引时照常能读，版本索引返回 None。"""
    table = load_rule_table(V1.path)
    assert table.version == "2026.12.01"
    assert load_index(V1.path) is None


def test_index_rejects_unknown_current_version(tmp_path):
    """指针指向没登记的版本 → 报错并列出已登记版本。"""
    index_file = tmp_path / "core_systems.yaml"
    index_file.write_text(
        "current_version: \"2099.01.01\"\n"
        "versions:\n"
        "  - version: \"2026.12.01\"\n"
        "    file: core_systems.v1.yaml\n"
        "    effective_from: \"2018-11-01\"\n"
        "    effective_to: \"2026-12-14\"\n",
        encoding="utf-8",
    )
    with pytest.raises(RuleTableError) as excinfo:
        read_table_index(index_file)
    assert "current_version" in str(excinfo.value)
    assert "2026.12.01" in str(excinfo.value)


def test_index_rejects_duplicate_version_number(tmp_path):
    index_file = tmp_path / "core_systems.yaml"
    index_file.write_text(
        "current_version: \"2026.12.01\"\n"
        "versions:\n"
        "  - version: \"2026.12.01\"\n"
        "    file: core_systems.v1.yaml\n"
        "    effective_from: \"2018-11-01\"\n"
        "    effective_to: \"2026-12-14\"\n"
        "  - version: \"2026.12.01\"\n"
        "    file: core_systems.v1.yaml\n"
        "    effective_from: \"2026-12-15\"\n"
        "    effective_to: null\n",
        encoding="utf-8",
    )
    with pytest.raises(RuleTableError) as excinfo:
        read_table_index(index_file)
    assert "重复" in str(excinfo.value)


def test_index_rejects_missing_version_file(tmp_path):
    index_file = tmp_path / "core_systems.yaml"
    index_file.write_text(
        "current_version: \"2026.12.01\"\n"
        "versions:\n"
        "  - version: \"2026.12.01\"\n"
        "    file: core_systems.v1.yaml\n"
        "    effective_from: \"2018-11-01\"\n"
        "    effective_to: \"2026-12-14\"\n",
        encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError) as excinfo:
        RuleTableIndex.load(index_file)
    assert "不存在" in str(excinfo.value)
    assert "core_systems.v1.yaml" in str(excinfo.value)


def test_index_rejects_version_number_mismatch(tmp_path):
    """版本文件里的版本号与索引登记的不一致 → 报错，不含糊过去。"""
    index_file = tmp_path / "core_systems.yaml"
    index_file.write_text(
        "current_version: \"2026.12.99\"\n"
        "versions:\n"
        "  - version: \"2026.12.99\"\n"
        "    file: core_systems.v1.yaml\n"
        "    effective_from: \"2018-11-01\"\n"
        "    effective_to: \"2026-12-14\"\n",
        encoding="utf-8",
    )
    shutil.copy(V1.path, tmp_path / "core_systems.v1.yaml")
    with pytest.raises(RuleTableError) as excinfo:
        RuleTableIndex.load(index_file)
    assert "不一致" in str(excinfo.value)


def test_load_raw_table_reads_the_requested_version():
    assert load_raw_table(DEFAULT_TABLE_PATH, "2026.12.15")["version"] == "2026.12.15"
    assert load_raw_table(DEFAULT_TABLE_PATH, "2026.12.01")["version"] == "2026.12.01"
    with pytest.raises(RuleTableError) as excinfo:
        load_raw_table(DEFAULT_TABLE_PATH, "1999.01.01")
    assert "没有版本" in str(excinfo.value)


# —— 按事件时间选版本 ——


def test_event_before_the_new_version_uses_the_old_version():
    """事件落在第 1 版生效期内 → 按第 1 版判，结论记第 1 版。"""
    engine = _engine(INDEX)
    judgement = engine.judge_visit(_ctx(_inversion_events(V1_WHEN)))

    violations = _violations(judgement, "R1")
    assert violations, "R1 应判出时序倒挂"
    assert violations[0].table_version == "2026.12.01"


def test_event_after_the_new_version_takes_effect_uses_the_new_version():
    """事件落在第 2 版生效期内 → 按第 2 版判，结论记第 2 版。"""
    engine = _engine(INDEX)
    judgement = engine.judge_visit(_ctx(_inversion_events(V2_WHEN)))

    violations = _violations(judgement, "R1")
    assert violations, "R1 应判出时序倒挂"
    assert violations[0].table_version == "2026.12.15"


def test_version_choice_changes_the_verdict_of_the_same_rule():
    """同一条款、同样事实，两版结论不同：第 2 版把副主任医师纳入周次数计数。

    第 1 版 R8 只声明了主任（每周 2 次）与主治（每周 3 次）的阈值，副主任
    医师查房不在计数口径里；第 2 版按官方「中间级别的医师每周至少查房 3
    次」把副主任医师纳入，2 次即判频次不足。
    """
    context = {"staff_levels": {"S200": "vice_chief"}}

    old = _engine(INDEX).judge_visit(
        _ctx(
            _ward_round_events("2026-11-24 09:00"),
            context=context,
            in_date="2026-11-23",
            out_date="2026-11-29",
        )
    )
    new = _engine(INDEX).judge_visit(
        _ctx(
            _ward_round_events("2026-12-15 09:00"),
            context=context,
            in_date="2026-12-14",
            out_date="2026-12-20",
        )
    )

    assert not _violations(old, "R8"), "第 1 版不该判副主任医师频次不足"
    short = [
        item
        for item in _violations(new, "R8")
        if "频次" in item.reason or "查房" in item.reason
    ]
    assert short, "第 2 版应判副主任医师每周查房不足"
    assert short[0].table_version == "2026.12.15"


def test_one_visit_can_span_two_versions():
    """一次住院跨版本切换时，不同条款按各自锚定的记录落在不同版本上。"""
    events = _inversion_events("2026-12-14 09:30") + _ward_round_events(
        "2026-12-16 09:00"
    )
    context = {"staff_levels": {"S200": "vice_chief"}}

    judgement = _engine(INDEX).judge_visit(
        _ctx(
            events,
            context=context,
            in_date="2026-12-14",
            out_date="2026-12-20",
        )
    )

    r1 = _violations(judgement, "R1")
    r8 = _violations(judgement, "R8")
    assert r1 and r8, "两条条款都应各自判出问题"
    assert r1[0].table_version == "2026.12.01", "12-14 的术前讨论按第 1 版判"
    assert r8[0].table_version == "2026.12.15", "12-16 的查房按第 2 版判"
    assert len({r1[0].table_version, r8[0].table_version}) == 2


def test_event_before_any_version_is_rejected_with_version_reason():
    """事件时间早于第一版生效日 → 拒判并写明版本原因，不按旧版蒙混。"""
    engine = _engine(INDEX)
    judgement = engine.judge_visit(_ctx(_inversion_events("2018-01-05 09:30")))

    rejects = judgement.rejects
    assert rejects, "没有适用版本时应进待人工判定队列"
    assert not judgement.breakpoints, "没有适用版本时不得产出断点"
    for item in rejects:
        assert "clause_table_version" in item.missing_fields
        assert "没有适用版本的条款表" in item.reason
        assert "2018-01-05" in item.reason


def test_single_table_mode_keeps_old_behaviour():
    """不带版本索引时按单表判，结论不硬填版本号。"""
    engine = _engine(None)
    judgement = engine.judge_visit(_ctx(_inversion_events(V2_WHEN)))

    violations = _violations(judgement, "R1")
    assert violations, "R1 应判出时序倒挂"
    assert violations[0].table_version == ""


def test_version_for_returns_none_outside_every_window():
    assert INDEX.version_for(datetime(2018, 1, 5, 9, 0)) is None
    assert INDEX.version_for(datetime(2026, 12, 14, 23, 59)).version == "2026.12.01"
    assert INDEX.version_for(datetime(2026, 12, 15, 0, 0)).version == "2026.12.15"


def test_no_version_reason_names_the_windows():
    text = no_version_reason(INDEX, datetime(2018, 1, 5, 9, 0))
    assert "2018-01-05" in text
    assert "2026.12.01" in text and "2026.12.15" in text


def test_rule_effective_now_respects_the_rule_window():
    rule = V1.table.rule("R1")
    assert rule_effective_now(rule, datetime(2026, 11, 28, 9, 30))
    assert not rule_effective_now(rule, datetime(2018, 1, 5, 9, 30))
    assert not rule_effective_now(rule, datetime(2026, 12, 20, 9, 30))


# —— 旧结论不被新版本污染 ——


def _index_with_current(tmp_path: Path, current: str) -> RuleTableIndex:
    """造一个只把指针翻到指定版本、版本文件仍指向原目录的索引。"""
    index_file = tmp_path / "core_systems.yaml"
    index_file.write_text(
        f"current_version: \"{current}\"\n"
        "versions:\n"
        "  - version: \"2026.12.01\"\n"
        "    file: core_systems.v1.yaml\n"
        "    effective_from: \"2018-11-01\"\n"
        "    effective_to: \"2026-12-14\"\n"
        "  - version: \"2026.12.15\"\n"
        "    file: core_systems.v2.yaml\n"
        "    effective_from: \"2026-12-15\"\n"
        "    effective_to: null\n",
        encoding="utf-8",
    )
    shutil.copy(V1.path, tmp_path / "core_systems.v1.yaml")
    shutil.copy(V2.path, tmp_path / "core_systems.v2.yaml")
    return RuleTableIndex.load(index_file)


def test_switching_the_pointer_does_not_change_history(tmp_path):
    """指针翻到第 2 版后，11 月那次住院仍按第 1 版判，结论逐字不变。"""
    before = _engine(INDEX).judge_visit(_ctx(_inversion_events(V1_WHEN)))
    after = _engine(_index_with_current(tmp_path, "2026.12.15")).judge_visit(
        _ctx(_inversion_events(V1_WHEN))
    )

    assert _violations(before, "R1")[0].table_version == "2026.12.01"
    assert _violations(after, "R1")[0].table_version == "2026.12.01"
    assert _violations(after, "R1")[0].basis_clause == _violations(before, "R1")[0].basis_clause


def test_judgement_snapshot_keeps_the_version_it_was_judged_with(tmp_path):
    """判定留痕写的是**当时那版**：旧结论可按旧版回放，不被新版覆盖。"""
    connection = init_db(tmp_path / "csqc.db")
    store = SnapshotStore(connection)
    engine = _engine(INDEX)
    judgement = engine.judge_visit(_ctx(_inversion_events(V1_WHEN)))
    violation = _violations(judgement, "R1")[0]

    record = record_judgement(
        store,
        "V001",
        violation,
        V2.table,
        rule=V2.table.rule("R1"),
        version_table=V1.table,
        evidence=(
            EvidenceTriplet(
                doc_id="DOC-1",
                node_kind="preop_discussion",
                relation="precedes",
                event_time=V1_WHEN,
                source_ref="batch:DOC-1",
            ),
        ),
    )

    assert record.table_version == "2026.12.01"
    assert store.versions("V001") == ["2026.12.01"]

    # 指针翻到第 2 版后再判同一次住院：留痕仍是第 1 版，不新增第 2 版。
    engine2 = _engine(_index_with_current(tmp_path, "2026.12.15"))
    judgement2 = engine2.judge_visit(_ctx(_inversion_events(V1_WHEN)))
    violation2 = _violations(judgement2, "R1")[0]
    record2 = record_judgement(
        store,
        "V001",
        violation2,
        V2.table,
        rule=V2.table.rule("R1"),
        version_table=V1.table,
        evidence=(
            EvidenceTriplet(
                doc_id="DOC-1",
                node_kind="preop_discussion",
                relation="precedes",
                event_time=V1_WHEN,
                source_ref="batch:DOC-1",
            ),
        ),
    )

    assert record2.table_version == "2026.12.01"
    assert record2.decision_hash == record.decision_hash, "同版重跑结论哈希应逐字相同"
    assert store.versions("V001") == ["2026.12.01"], "不该冒出第 2 版的留痕"


def test_breakpoint_carries_the_clause_version():
    """断点带上判定时所用的条款表版本，核查表按行显示。"""
    engine = _engine(INDEX)
    judgement = engine.judge_visit(_ctx(_inversion_events(V2_WHEN)))

    breakpoints = judgement.breakpoints
    assert breakpoints, "应有断点"
    assert breakpoints[0].clause_version == "2026.12.15"


def test_table_version_is_recorded_on_every_verdict():
    """每条结论都带版本号，页面上能看出这条是按哪一版判的。"""
    engine = _engine(INDEX)
    judgement = engine.judge_visit(_ctx(_inversion_events(V1_WHEN)))

    stamped = [item for item in judgement.verdicts if item.table_version]
    assert stamped, "结论上没带版本号"
    assert {item.table_version for item in stamped} == {"2026.12.01"}
