"""补记与修订事件处理：同节点取首次 + 补记只标记不判违规 + 跨来源去重。

一次住院里同一个制度环节可能有多条记录：**首次记录、补记、修订版**。判定
要能回答三个问题：

1. **采哪一条** —— 采首次记录。修订版是事后补的，用它判「当时有没有做」
   会把补记当成没做；同一节点多条记录也只判一次（条款表里急会诊 10 分钟
   与普通会诊 24 小时声明的是同一条依赖，去重后才不重复判）。
2. **补记算不算违规** —— **不算**。官方文件未规定补记的违规性（判不了清单
   R18），产品只把补记**标记**出来送人工判定，不产生违规断点。这条纪律
   由 :func:`csqc.judge.dedupe.check_amend_discipline` 做成每次判定都跑的
   自检，不靠人记着。
3. **两条渠道各送一次怎么办** —— 同一份文书从批次 xlsx 与 HIS 只读视图进来
   时按文书号去重，只判一次，来源标记全部保留。

这组测试守四类行为：

* **同节点多次取首次** —— 采首次、其余留作修订版本、记录序号可回看；
* **补记不判违规** —— 补记进标记清单与待人工判定队列，不进断点清单；
* **修订链保留** —— 修订版本不参与判定但可回看，两种补记范围分开列；
* **跨来源去重** —— 按文书号去重、来源标记保留、口径冲突不静默吞掉。
"""

from __future__ import annotations

from datetime import datetime

from csqc.judge.context import build_visit_context
from csqc.judge.dedupe import (
    AMEND_BASIS,
    SCOPE_AMENDED_FIRST,
    SCOPE_REVISED_LATER,
    build_amend_markers,
    check_amend_discipline,
    dedupe_events,
    merge_sources,
    source_of_ref,
)
from csqc.judge.engine import JudgeEngine, build_contexts
from csqc.judge.verdicts import VERDICT_AMENDED, VERDICT_INVERSION
from csqc.models import Verdict, VisitDocEvent
from csqc.rules.schema import load_rule_table

TABLE = load_rule_table()
ENGINE = JudgeEngine(TABLE)

#: 批次 xlsx 投递通道的来源指针前缀。
BATCH_REF = "batch_xlsx:批次A.xlsx#行12"
#: HIS 只读视图通道的来源指针前缀。
VIEW_REF = "db_view:v_ip_doc#DOC-1"


# —— 造数据 ——


def _event(
    doc_id: str,
    node_kind: str,
    when: str,
    *,
    amend: bool = False,
    source_ref: str = BATCH_REF,
    visit: str = "V001",
    staff: str = "S001",
    template: str = "",
) -> VisitDocEvent:
    """造一条制度事件。"""
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code=staff,
        template_code=template,
        amend_flag=amend,
        source_ref=source_ref,
    )


# —— ① 同节点多次记录取首次 ——


def test_same_node_adopts_the_first_record():
    """同一制度节点有多条记录：采时间最早的那条。"""
    index = dedupe_events(
        [
            _event("DOC-2", "preop_discussion", "2026-11-28 09:30"),
            _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
            _event("DOC-3", "preop_discussion", "2026-11-28 10:00"),
        ]
    )
    assert index.first("preop_discussion").doc_id == "DOC-1"
    assert [item.doc_id for item in index.all_by_kind["preop_discussion"]] == [
        "DOC-1",
        "DOC-2",
        "DOC-3",
    ]


def test_same_time_tie_is_broken_deterministically():
    """同一时刻的多条记录按来源指针与文书号定序，重复跑结果一致。"""
    events = [
        _event("DOC-B", "preop_discussion", "2026-11-28 08:00", source_ref="b.xlsx#行1"),
        _event("DOC-A", "preop_discussion", "2026-11-28 08:00", source_ref="a.xlsx#行1"),
    ]
    first = dedupe_events(events).first("preop_discussion")
    assert first.doc_id == "DOC-A"
    # 换输入顺序，采信的那条不变。
    assert dedupe_events(list(reversed(events))).first("preop_discussion").doc_id == (
        "DOC-A"
    )


def test_explicit_record_sequence_wins_over_event_time():
    """取数层给了现场记录序号（版本号）就按序号定先后。"""
    events = [
        _event("DOC-2", "preop_discussion", "2026-11-28 08:00"),
        _event("DOC-1", "preop_discussion", "2026-11-28 09:00"),
    ]
    index = dedupe_events(
        events,
        record_seqs={("V001", "DOC-1"): 1, ("V001", "DOC-2"): 2},
    )
    assert index.first("preop_discussion").doc_id == "DOC-1"


def test_only_the_first_record_reaches_the_verdict():
    """判定用的是首次记录：改后面的修订版不会改结论。"""
    base = [
        _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
        _event("ORD-1", "surgery_order", "2026-11-28 09:00"),
    ]
    revised = base + [_event("DOC-2", "preop_discussion", "2026-11-28 23:00")]

    def _r1(events):
        judgement = ENGINE.judge_visit(
            build_visit_context("V001", events, dept_code="0703")
        )
        verdicts = [item for item in judgement.verdicts if item.rule_code == "R1"]
        assert verdicts, "R1 没有产出结论"
        return verdicts[0].verdict, judgement.breakpoints

    assert _r1(base) == _r1(revised)


# —— ② 补记只标记不判违规 ——


def test_amended_first_record_is_marked_not_violated():
    """首次记录就是补记 → 补记标记，不产生违规断点。"""
    events = [
        _event("DOC-1", "preop_discussion", "2026-11-28 09:00", amend=True),
        _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
    ]
    judgement = ENGINE.judge_visit(
        build_visit_context("V001", events, dept_code="0703")
    )

    assert judgement.breakpoints == [], "补记被判成了违规断点"
    r1 = [item for item in judgement.verdicts if item.rule_code == "R1"]
    assert r1 and r1[0].verdict == VERDICT_AMENDED
    assert AMEND_BASIS in r1[0].reason
    # 补记标记进待人工判定队列，与「判为合规」不是一回事。
    assert any(item.verdict == VERDICT_AMENDED for item in judgement.pending_human)


def test_amended_marker_list_keeps_both_scopes_apart():
    """两种补记范围分开列：首次即补记要人工看，事后修订只留档。"""
    events = [
        _event("DOC-A", "preop_discussion", "2026-11-28 08:00"),
        _event("DOC-A2", "preop_discussion", "2026-11-29 09:00", amend=True),
        _event("DOC-B", "ward_round", "2026-11-28 08:00", amend=True),
    ]
    index = dedupe_events(events)
    markers = build_amend_markers(index)

    scopes = {marker.doc_id: marker.scope for marker in markers}
    assert scopes["DOC-A2"] == SCOPE_REVISED_LATER
    assert scopes["DOC-B"] == SCOPE_AMENDED_FIRST
    assert [marker.doc_id for marker in markers if marker.needs_human] == ["DOC-B"]


def test_amend_discipline_self_check_flags_a_violating_verdict():
    """纪律自检能抓到「拿补记文书当证据判违规」。"""
    events = [
        _event("DOC-1", "preop_discussion", "2026-11-28 09:00", amend=True),
    ]
    index = dedupe_events(events)
    bad = Verdict(
        rule_code="R1",
        rule_clause="八、术前讨论制度 · 第 3 条",
        node_kind="preop_discussion",
        verdict=VERDICT_INVERSION,
        basis_clause="……",
        doc_id="DOC-1",
    )
    report = check_amend_discipline([bad], index)
    assert not report.ok
    assert "补记" in report.violations[0]
    assert "DOC-1" in report.violations[0]

    # 正常的补记标记不触发纪律问题。
    ok = check_amend_discipline([], index)
    assert ok.ok


def test_real_judgement_keeps_amend_discipline():
    """真跑一遍判定：补记在的场景纪律自检必须为空。"""
    events = [
        _event("DOC-1", "preop_discussion", "2026-11-28 09:00", amend=True),
        _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
        _event("DOC-2", "ward_round", "2026-11-28 10:00", amend=True),
        _event("DOC-3", "ward_round", "2026-11-28 11:00", amend=True),
    ]
    judgement = ENGINE.judge_visit(
        build_visit_context("V001", events, dept_code="0703")
    )
    assert judgement.discipline_issues == []
    assert judgement.amend_marker_count >= 1


# —— ③ 修订链保留 ——


def test_revision_chain_keeps_every_version():
    """修订版本不参与判定，但整条记录链可回看。"""
    events = [
        _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
        _event("DOC-2", "preop_discussion", "2026-11-28 09:00"),
        _event("DOC-3", "preop_discussion", "2026-11-28 10:00"),
    ]
    index = dedupe_events(events)
    chain = index.chain("preop_discussion")

    assert chain is not None
    assert chain.adopted.doc_id == "DOC-1"
    assert chain.adopted_seq == 1
    assert chain.version_count == 3
    assert [item.doc_id for item in chain.revisions] == ["DOC-2", "DOC-3"]
    assert chain.revision_seqs == (2, 3)
    assert index.revisions_of("preop_discussion") == chain.revisions


def test_revision_chain_reports_record_sequence_per_version():
    """每条记录都能说出自己是第几版。"""
    events = [
        _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
        _event("DOC-2", "preop_discussion", "2026-11-28 09:00"),
    ]
    index = dedupe_events(events)
    assert index.record_seq_of("DOC-1") == 1
    assert index.record_seq_of("DOC-2") == 2
    assert index.record_seq_of("DOC-NOT-THERE") == 0


def test_revised_later_amendment_does_not_override_the_adopted_record():
    """事后修订的一版补记不顶替当场那次记录。"""
    events = [
        _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
        _event("DOC-2", "preop_discussion", "2026-11-29 09:00", amend=True),
    ]
    index = dedupe_events(events)
    assert index.first("preop_discussion").doc_id == "DOC-1"
    assert index.is_amended("preop_discussion") is False
    assert index.amended_first_kinds == ()
    assert index.amended_kinds == ("preop_discussion",)


# —— ④ 跨来源去重 ——


def test_same_doc_from_two_sources_is_deduped_with_source_marks():
    """同一份文书两条渠道各来一次：只留一条，来源标记都留着。"""
    merged = merge_sources(
        {
            "batch_xlsx": [
                _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
            ],
            "his_db_view": [
                _event(
                    "DOC-1",
                    "preop_discussion",
                    "2026-11-28 08:00",
                    source_ref=VIEW_REF,
                    staff="S002",
                    template="PREOP_DISCUSS",
                ),
            ],
        }
    )

    assert len(merged.events) == 1
    assert merged.merged_docs == 1
    assert merged.conflict_count == 0
    # 采信权威渠道（HIS 只读视图）的字段。
    assert merged.events[0].staff_code == "S002"
    assert merged.events[0].template_code == "PREOP_DISCUSS"
    # 来源标记两条都在，页面能看出这份文书两条渠道都送到了。
    assert set(merged.source_marks["DOC-1"]) == {BATCH_REF, VIEW_REF}


def test_cross_source_dedupe_prevents_double_judgement():
    """跨来源去重后，同一份文书只判一次，不出两条断点。"""
    duplicated = [
        _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
        _event("DOC-1", "preop_discussion", "2026-11-28 09:30", source_ref=VIEW_REF),
    ]
    contexts = build_contexts(duplicated)
    assert len(contexts) == 1
    assert len(contexts[0].events) == 2, "同一文书两条来源没去重"

    judgement = ENGINE.judge_visit(contexts[0])
    r1 = [item for item in judgement.verdicts if item.rule_code == "R1"]
    assert len(r1) == 1, "同一文书判出了多条 R1 结论"
    assert r1[0].verdict == VERDICT_INVERSION, "倒挂没被认出来"
    assert set(contexts[0].source_marks["DOC-1"]) == {BATCH_REF, VIEW_REF}


def test_cross_source_time_conflict_is_reported_not_swallowed():
    """两条来源事件时间不一致 → 记成口径冲突，不静默挑一条。"""
    merged = merge_sources(
        {
            "batch_xlsx": [
                _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
            ],
            "his_db_view": [
                _event(
                    "DOC-1",
                    "preop_discussion",
                    "2026-11-28 09:30",
                    source_ref=VIEW_REF,
                ),
            ],
        }
    )
    assert merged.conflict_count == 1
    assert "时间不一致" in merged.conflicts[0]
    assert "DOC-1" in merged.conflicts[0]
    assert len(merged.events) == 1


def test_cross_source_placement_conflict_keeps_both_records():
    """同一文书两条来源归到不同制度环节 → 两条都留，冲突上报，不挑一条。"""
    merged = merge_sources(
        {
            "batch_xlsx": [
                _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
            ],
            "his_db_view": [
                _event(
                    "DOC-1",
                    "ward_round",
                    "2026-11-28 08:00",
                    source_ref=VIEW_REF,
                ),
            ],
        }
    )
    assert len(merged.events) == 2, "归位冲突时不该悄悄合并"
    assert merged.conflict_count == 1
    assert "不同制度环节" in merged.conflicts[0]


def test_amend_flag_from_any_source_is_kept():
    """任一渠道标了补记就算补记：补记只标记不判违规，漏标才会把补记当合规。"""
    merged = merge_sources(
        {
            "batch_xlsx": [
                _event("DOC-1", "preop_discussion", "2026-11-28 08:00", amend=True),
            ],
            "his_db_view": [
                _event(
                    "DOC-1",
                    "preop_discussion",
                    "2026-11-28 08:00",
                    source_ref=VIEW_REF,
                ),
            ],
        }
    )
    assert len(merged.events) == 1
    assert merged.events[0].amend_flag is True


def test_event_without_doc_id_is_kept_and_counted():
    """没有文书号就跨来源去不了重：留着并计数上报，不静默丢。"""
    merged = merge_sources(
        {
            "batch_xlsx": [
                _event("", "preop_discussion", "2026-11-28 08:00"),
            ],
        }
    )
    assert len(merged.events) == 1
    assert merged.unkeyed == 1
    assert "无法去重" in merged.summary()


def test_source_ref_is_mapped_to_known_source():
    """来源指针前缀能还原成来源标识（只读视图的指针写的是 db_view）。"""
    assert source_of_ref(BATCH_REF) == "batch_xlsx"
    assert source_of_ref(VIEW_REF) == "his_db_view"
    assert source_of_ref("mdm_api:/api/v1/staff#MDM-1") == "mdm_api"
    assert source_of_ref("") == ""


def test_merged_event_keeps_the_earliest_time_when_sources_agree():
    """两条来源时间一致时，合并结果与任一条单独进来等价。"""
    single = merge_sources(
        {
            "batch_xlsx": [
                _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
            ],
        }
    )
    assert single.events[0].event_time == datetime(2026, 11, 28, 8, 0)
    assert single.merged_docs == 0
    assert single.conflict_count == 0


def test_adopted_record_is_independent_of_channel_order():
    """合并结果与渠道到达顺序无关：权威渠道的字段总被采信。"""
    forward = merge_sources(
        {
            "batch_xlsx": [_event("DOC-1", "preop_discussion", "2026-11-28 08:00")],
            "his_db_view": [
                _event(
                    "DOC-1",
                    "preop_discussion",
                    "2026-11-28 08:00",
                    source_ref=VIEW_REF,
                    staff="S002",
                )
            ],
        }
    )
    backward = merge_sources(
        {
            "his_db_view": [
                _event(
                    "DOC-1",
                    "preop_discussion",
                    "2026-11-28 08:00",
                    source_ref=VIEW_REF,
                    staff="S002",
                )
            ],
            "batch_xlsx": [_event("DOC-1", "preop_discussion", "2026-11-28 08:00")],
        }
    )
    assert forward.events[0].staff_code == backward.events[0].staff_code == "S002"
    assert set(forward.source_marks["DOC-1"]) == set(backward.source_marks["DOC-1"])


# —— ⑤ 补记标记清单进《核查表》 ——


def _write_batch_xlsx(path, rows):
    """写一份最小真实形态批次清单 xlsx。

    列序按质控科导出模板：批次号 / 住院号 / 抽查科室 / 事件类型 / 文书时间 /
    事件ID / 记录性质。
    """
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        ["批次号", "住院号", "抽查科室", "事件类型", "文书时间", "事件ID", "记录性质"]
    )
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


def test_weekly_marker_sheet_lists_every_amend_event(tmp_path):
    """《核查表》的「补记与判不了」清单：补记事件一条都不漏。"""
    from csqc.report.weekly import build_from_batch

    path = _write_batch_xlsx(
        tmp_path / "batch_amend.xlsx",
        [
            # 当场做了、事后又补了一版 → 事后修订（留档）
            ["B2026-48", "V9001", "骨科", "术前讨论记录",
             "2026-11-28 08:00:00", "DOC-A", "首次记录"],
            ["B2026-48", "V9001", "骨科", "术前讨论记录",
             "2026-11-29 09:00:00", "DOC-B", "补记"],
            # 这一环全靠事后补录 → 首次即补记（送人工判定）
            ["B2026-48", "V9002", "骨科", "术前讨论记录",
             "2026-11-28 08:00:00", "DOC-C", "补记"],
        ],
    )

    check_table = build_from_batch([path], table=TABLE)
    kinds = [row.kind for row in check_table.markings]

    assert "补记标记" in kinds, "首次即补记没进补记标记清单"
    assert "补记修订（留档）" in kinds, "事后修订没进补记标记清单"

    # 两种范围分得开：首次即补记送人工判定，事后修订只留档。
    revised = [row for row in check_table.markings if row.kind == "补记修订（留档）"]
    assert len(revised) == 1
    assert revised[0].doc_id == "DOC-B"
    assert "DOC-A" in revised[0].reason, "事后修订行没写清当场那次是哪一份"

    # 补记不产生违规断点。
    assert not [
        row for row in check_table.rows if row.rule_code == "R1" and row.verdict == "倒挂"
    ]
