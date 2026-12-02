"""依赖边时间口径与可比性算子。

这条算子守的是**误判**。「术前讨论记录时间晚于手术医嘱开立时间」这类断点，
最容易因时间口径混用被造出来：拿文书补录时间去比医嘱开立时间、拿接收时间去
比报出时间、拿只写了日期的记录去比同一天内的先后。口径造成的假倒挂比漏判
更难解释——质控员拿着一条「违规」去问科室，科室一看时间就不对，整批核查的
可信度都没了。

所以口径可比性是判定的**前置条件**：口径不可比就拒判，不硬比。

这组测试守四件事：

1. **条款表显式声明** —— 每条依赖边都写明两侧用哪个时间字段，以及可比性
   条件（锚定方式 / 语义族 / 精度要求）；
2. **口径可比 → 正常判** —— 该倒挂就倒挂，不误伤；
3. **口径不可比 → 拒判** —— 字段缺失、来源口径与条款不一致、两侧锚在同一份
   文书上、跨语义族、精度不足，一律拒判并写明差在哪；
4. **补记只标记不判违规** —— 补记进待人工判定队列，不进断点清单。

拒判文案是硬约束：说明里必须出现「因缺少 X 无法判定」或「时间口径不可比」，
页面直接显示，质控员才知道该补哪个字段。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from csqc.judge.context import build_visit_context
from csqc.judge.engine import JudgeEngine
from csqc.judge.reject import REJECT_REASONS
from csqc.judge.timefield import (
    check_comparability,
    check_edge_comparability,
    group_label,
    semantic_group_of,
    time_field_label,
)
from csqc.judge.verdicts import (
    VERDICT_AMENDED,
    VERDICT_COMPLIANT,
    VERDICT_INVERSION,
    VERDICT_REJECTED,
)
from csqc.models import VisitDocEvent
from csqc.rules.schema import (
    ANCHOR_DISTINCT,
    ANCHORS,
    SEMANTIC_GROUPS,
    TIME_FIELDS,
    ComparableWhen,
    DependencyEdge,
    load_rule_table,
)

TABLE = load_rule_table()
ENGINE = JudgeEngine(TABLE)


# —— 造数据 ——


def _event(
    doc_id: str,
    node_kind: str,
    when: Any,
    *,
    staff: str = "S001",
    amend: bool = False,
    visit: str = "V001",
) -> VisitDocEvent:
    """造一条事件。

    ``when`` 传 ``"2026-11-23"`` 表示只到日期（时刻 00:00）；传一段解析不了的
    文本表示这条记录的时间没取到。
    """
    if isinstance(when, str):
        parsed: Any = None
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(when, fmt)
                break
            except ValueError:
                continue
        when = parsed if parsed is not None else when
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=when,
        staff_code=staff,
        template_code="",
        amend_flag=amend,
        source_ref=f"batch:{doc_id}",
    )


def _ctx(
    events: Sequence[VisitDocEvent],
    *,
    context: Optional[Mapping[str, Any]] = None,
    time_fields: Optional[Mapping[str, str]] = None,
    visit: str = "V001",
):
    """造一次住院的判定上下文。"""
    return build_visit_context(
        visit,
        list(events),
        dept_code="0703",
        raw_context=dict(context or {}),
        event_time_fields=dict(time_fields or {}),
    )


def _rule_verdicts(judgement, rule_code: str):
    """取某条款的全部结论。"""
    return [item for item in judgement.verdicts if item.rule_code == rule_code]


def _violations(judgement, rule_code: str):
    """取某条款的违规结论。"""
    from csqc.judge.verdicts import VIOLATION_VERDICTS

    return [
        item
        for item in _rule_verdicts(judgement, rule_code)
        if item.verdict in VIOLATION_VERDICTS
    ]


# —— ① 条款表显式声明 ——


def test_every_edge_declares_both_time_fields():
    """每条依赖边都写明两侧用哪个时间字段。"""
    total = 0
    for rule in TABLE.rules:
        for edge in rule.edges:
            total += 1
            assert edge.left_time_field in TIME_FIELDS, (
                f"{rule.rule_code} 左侧时间口径 {edge.left_time_field!r} 不在白名单内"
            )
            assert edge.right_time_field in TIME_FIELDS, (
                f"{rule.rule_code} 右侧时间口径 {edge.right_time_field!r} 不在白名单内"
            )
    assert total == 13, f"依赖边条数变了：{total}（期望 13）"


def test_ordering_edges_are_anchored_on_distinct_events():
    """比先后的边要求两侧落在两个不同事件上。"""
    ordering = [
        (rule.rule_code, edge)
        for rule in TABLE.rules
        for edge in rule.edges
        if edge.relation in ("precedes", "within")
    ]
    assert ordering
    for rule_code, edge in ordering:
        assert edge.comparable_when.anchor == ANCHOR_DISTINCT, (
            f"{rule_code} 的锚定方式不是 {ANCHOR_DISTINCT}"
        )


def test_every_edge_declares_comparable_when():
    """每条依赖边都声明可比性条件，且写清了为什么。"""
    for rule in TABLE.rules:
        for edge in rule.edges:
            spec = edge.comparable_when
            assert spec.anchor in ANCHORS, (
                f"{rule.rule_code} 的锚定方式 {spec.anchor!r} 不合法"
            )
            assert isinstance(spec.same_semantic_group, bool)
            assert isinstance(spec.require_minute_precision, bool)
            assert spec.note.strip(), (
                f"{rule.rule_code} 的可比性条件没写理由，质控科看不懂"
            )


def test_same_semantic_group_edges_really_are_same_group():
    """声明同族的边，两侧语义族确实相同。"""
    checked = 0
    for rule in TABLE.rules:
        for edge in rule.edges:
            if not edge.comparable_when.same_semantic_group:
                continue
            checked += 1
            assert edge.left_semantic_group == edge.right_semantic_group, (
                f"{rule.rule_code} 声明同族但两侧族不同："
                f"{edge.left_semantic_group} 对 {edge.right_semantic_group}"
            )
    assert checked >= 7, f"声明同族的边太少：{checked}"


def test_ordering_edges_require_minute_precision():
    """做先后比较的边要求到分钟，否则同一天内分不出先后。"""
    ordering = {
        (rule.rule_code, edge.left_node_kind, edge.right_node_kind)
        for rule in TABLE.rules
        for edge in rule.edges
        if edge.relation in ("precedes", "within")
    }
    minute = {
        (rule.rule_code, edge.left_node_kind, edge.right_node_kind)
        for rule in TABLE.rules
        for edge in rule.edges
        if edge.comparable_when.require_minute_precision
    }
    assert ordering, "条款表里没有先后比较类的依赖边"
    assert ordering <= minute, (
        f"这些边在比先后却没要求到分钟：{sorted(ordering - minute)}"
    )


# —— ② 口径可比 → 正常判 ——


def test_comparable_time_fields_are_judged_as_inversion():
    """口径可比时该倒挂就倒挂。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    violations = _violations(judgement, "R1")
    assert violations, "口径可比却没判出倒挂"
    assert violations[0].verdict == VERDICT_INVERSION
    assert violations[0].doc_id == "DOC-1"
    assert violations[0].expected_time_field == "doc_time"
    assert not [
        item
        for item in judgement.rejects
        if item.rule_code == "R1"
    ], "口径可比却进了拒判队列"


def test_comparable_in_order_is_compliant():
    """顺序正确时判合规，不产出断点。"""
    ctx = _ctx(
        [
            _event("DOC-1", "preop_discussion", "2026-11-28 08:00"),
            _event("ORD-1", "surgery_order", "2026-11-28 09:30"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R1")
    assert any(
        item.verdict == VERDICT_COMPLIANT
        for item in _rule_verdicts(judgement, "R1")
    )


# —— ③ 口径不可比 → 拒判 ——


def test_source_declared_field_mismatch_is_rejected_not_inversion():
    """来源声明的口径与条款要求不一致 → 拒判，不硬比。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        ],
        time_fields={"DOC-1": "discussion_time"},
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R1"), "口径不可比却判了倒挂"
    verdicts = _rule_verdicts(judgement, "R1")
    assert verdicts and verdicts[0].verdict == VERDICT_REJECTED
    assert "时间口径不可比" in verdicts[0].reason
    assert not any(item.rule_code == "R1" for item in judgement.breakpoints)


def test_cross_semantic_group_is_rejected():
    """条款要求两侧同族，实际跨族 → 拒判。

    这一条在条款表里被结构校验挡住了（声明与字段对不上时条款表加载就报错），
    所以这里直接构造一条边来验证算子本身的行为。
    """
    edge = DependencyEdge(
        left_node_kind="preop_discussion",
        relation="precedes",
        right_node_kind="surgery_order",
        left_time_field="doc_time",
        right_time_field="order_time",
        comparable_when=ComparableWhen(same_semantic_group=True),
    )
    left = _event("DOC-1", "preop_discussion", "2026-11-28 09:30")
    right = _event("ORD-1", "surgery_order", "2026-11-28 08:00")

    check = check_edge_comparability(_ctx([left, right]), edge, left, right, TABLE)

    assert not check.comparable
    assert "时间口径不可比" in check.reason
    assert group_label("written") in check.reason
    assert group_label("ordered") in check.reason
    assert check.side == "pair"


def test_both_sides_anchored_on_same_document_is_rejected():
    """两侧锚定在同一份文书上 → 拒判，不是两个事件的先后。"""
    edge = next(
        edge
        for rule in TABLE.rules
        for edge in rule.edges
        if rule.rule_code == "R1"
    )
    left = _event("DOC-1", "preop_discussion", "2026-11-28 09:30")
    right = _event("DOC-1", "surgery_order", "2026-11-28 08:00")

    check = check_edge_comparability(_ctx([left, right]), edge, left, right, TABLE)

    assert not check.comparable
    assert "时间口径不可比" in check.reason
    assert "DOC-1" in check.reason


def test_date_only_record_cannot_support_ordering():
    """只有日期的记录比不了同一天内的先后 → 拒判。"""
    ctx = _ctx(
        [
            _event("DOC-15", "rescue_event", "2026-11-23 10:00"),
            _event("DOC-16", "rescue_record", "2026-11-23"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _rule_verdicts(judgement, "R14")
    assert verdicts, "R14 没有产出结论"
    assert verdicts[0].verdict == VERDICT_REJECTED, (
        f"精度不足却判成了 {verdicts[0].verdict}"
    )
    assert "时间精度不足" in verdicts[0].reason
    assert not _violations(judgement, "R14")
    assert not any(item.rule_code == "R14" for item in judgement.breakpoints)


def test_missing_event_time_is_rejected_with_field_name():
    """事件时间取不到 → 拒判并写明缺哪个字段。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "不是时间"),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    verdicts = _rule_verdicts(judgement, "R1")
    assert verdicts, "R1 没有产出结论"
    assert verdicts[0].verdict == VERDICT_REJECTED, (
        f"缺时间却判成了 {verdicts[0].verdict}"
    )
    assert "因缺少" in verdicts[0].reason
    assert "无法判定" in verdicts[0].reason
    assert verdicts[0].missing_fields, "拒判没写明缺哪个字段"
    assert "术前讨论记录" in verdicts[0].missing_fields[0], (
        f"缺字段说明没写清是哪个环节：{verdicts[0].missing_fields}"
    )
    assert not _violations(judgement, "R1")


def test_single_side_check_names_the_offending_side():
    """单侧检查能说清是哪一侧、哪个口径对不上。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
        ],
        time_fields={"ORD-1": "doc_time"},
    )
    edge = next(
        edge for rule in TABLE.rules for edge in rule.edges if rule.rule_code == "R1"
    )
    left = ctx.first("preop_discussion")
    right = ctx.first("surgery_order")

    check = check_edge_comparability(ctx, edge, left, right, TABLE)

    assert not check.comparable
    assert check.side == "right"
    assert "order_time" in check.reason
    assert "doc_time" in check.reason


def test_reject_reason_text_is_shown_to_the_user():
    """拒判说明必须含「因缺少 X 无法判定」或「时间口径不可比」。"""
    cases = [
        _ctx(
            [
                _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
                _event("DOC-1", "preop_discussion", "不是时间"),
            ]
        ),
        _ctx(
            [
                _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
                _event("DOC-1", "preop_discussion", "2026-11-28 09:30"),
            ],
            time_fields={"DOC-1": "discussion_time"},
        ),
    ]
    for ctx in cases:
        judgement = ENGINE.judge_visit(ctx)
        assert judgement.rejects, "这一例没有产出拒判"
        for item in judgement.rejects:
            assert ("因缺少" in item.reason and "无法判定" in item.reason) or (
                "时间口径不可比" in item.reason
            ), f"拒判说明没写清：{item.reason}"


# —— ④ 补记只标记不判违规 ——


def test_amended_edge_is_marked_not_judged():
    """依赖边一侧是补记 → 标记「补记」，不判倒挂。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30", amend=True),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert not _violations(judgement, "R1"), "补记被判成了倒挂"
    verdicts = _rule_verdicts(judgement, "R1")
    assert verdicts and verdicts[0].verdict == VERDICT_AMENDED
    assert not any(item.rule_code == "R1" for item in judgement.breakpoints)


def test_amended_mark_goes_to_pending_human_queue():
    """补记标记进待人工判定队列（与拒判同列、不同类）。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30", amend=True),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    assert judgement.amended, "补记没进补记标记清单"
    assert any(item.verdict == VERDICT_AMENDED for item in judgement.pending_human), (
        "补记没进待人工判定队列"
    )
    # 补记不是拒判：R1 这一条只出补记标记，不出拒判，两类在页面上分开显示。
    assert not [
        item for item in judgement.rejects if item.rule_code == "R1"
    ], "补记既被标记又被拒判了"
    assert judgement.pending_human_count == len(judgement.rejects) + len(
        judgement.amended
    )


def test_amended_mark_carries_reason_key():
    """补记标记带得清的原因键，能归因到「补记记录」。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30", amend=True),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    marked = [item for item in judgement.amended if item.rule_code == "R1"]
    assert marked
    assert "amended_record" in marked[0].missing_fields
    assert "amended_record" in REJECT_REASONS
    assert "补记" in marked[0].reason
    assert "不判违规" in marked[0].reason


def test_amended_first_record_is_marked_once_per_node():
    """首次记录就是补记的环节 → 标一次补记，且不重复。"""
    ctx = _ctx(
        [
            _event("ORD-1", "surgery_order", "2026-11-28 08:00"),
            _event("DOC-1", "preop_discussion", "2026-11-28 09:30", amend=True),
        ]
    )
    judgement = ENGINE.judge_visit(ctx)

    node_marks = [
        item
        for item in judgement.amended
        if item.node_kind == "preop_discussion" and not item.rule_code
    ]
    assert len(node_marks) == 1, f"补记标记重复了 {len(node_marks)} 次"


# —— 辅助函数的取值口径 ——


def test_semantic_group_and_labels_are_stable():
    """语义族与标签是固定词汇表，不临时造词。"""
    assert semantic_group_of("doc_time") == "written"
    assert semantic_group_of("order_time") == "ordered"
    assert semantic_group_of("report_time") == "reported"
    assert semantic_group_of("receive_time") == "received"
    assert semantic_group_of("handle_time") == "handled"
    assert semantic_group_of("event_time") == "occurred"
    assert semantic_group_of("不存在的字段") == ""

    assert group_label("written") == "文书记录时刻"
    assert time_field_label("order_time") == "医嘱开立时间"

    # 每个白名单字段都要归到一个语义族，否则条款表声明的族无从校验。
    for field in TIME_FIELDS:
        assert field in SEMANTIC_GROUPS, f"{field} 没有归入语义族"


def test_single_side_check_passes_for_matching_field():
    """单侧检查在口径一致时放行。"""
    ctx = _ctx([_event("DOC-1", "preop_discussion", "2026-11-28 09:30")])
    event = ctx.first("preop_discussion")

    check = check_comparability(ctx, event, "preop_discussion", "doc_time", TABLE)

    assert check.comparable
    assert check.reason == "时间口径可比"
