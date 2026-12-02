#!/usr/bin/env python
"""演示缺环可达性与连锁缺环归因。

一条命令跑通：批次清单 → 归位 → 判定 → 缺环归因 → 归因台账。

    .venv/bin/python scripts/demo_missing_chain.py

看的是**同一件事的两面**：手工核查看到的是三条互不相干的断点，系统把它们
归成一条根因 + 两条连带缺环，质控员按最小项开一张单。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from csqc.graph.placement import place_events  # noqa: E402
from csqc.ingest.file_drop import read_batch_xlsx  # noqa: E402
from csqc.judge.context import build_visit_context  # noqa: E402
from csqc.judge.engine import JudgeEngine, build_contexts  # noqa: E402
from csqc.judge.verdicts import VERDICT_MISSING  # noqa: E402
from csqc.models import VisitDocEvent  # noqa: E402
from csqc.report.breakpoints_csv import write_missing_chain_csv  # noqa: E402
from csqc.rules.table import load_table  # noqa: E402

SAMPLE = ROOT / "tests" / "samples" / "batch_sample.xlsx"
OUT = ROOT / "out" / "missing-chains.csv"


def _event(doc_id: str, node_kind: str, when: str, visit: str):
    """造一条事件（演示场景用占位住院号，不含任何真实标识）。"""
    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code="<EXAMPLE_STAFF>",
        template_code="",
        amend_flag=False,
        source_ref=f"demo:{doc_id}",
    )


def _print_attribution(visits) -> None:
    """打印各次住院的缺环归因。"""
    for visit in visits:
        roots = [
            item for item in visit.verdicts if item.verdict == VERDICT_MISSING
        ]
        if not roots and not visit.collateral:
            continue
        print(f"住院 {visit.visit_no}")
        for root in roots:
            evidence = root.chain_evidence
            print(f"  根因  {root.rule_code} {root.node_kind} —— {root.reason}")
            if evidence is None:
                continue
            print(f"        缺环路径：{' → '.join(evidence.missing_path)}")
            print(f"        {evidence.minimal_action}")
        for item in visit.collateral:
            print(f"  连带  {item.rule_code} {item.node_kind} —— {item.reason}")
        print()


def main() -> int:
    """跑一遍缺环归因并落台账。"""
    table = load_table()
    engine = JudgeEngine(table)

    # —— 一、真实形态批次：质控专员投进来的导出表 ——
    result = read_batch_xlsx(SAMPLE, table)
    placements = place_events(result.events, table)
    placements_by_visit = {}
    for event in result.events:
        placements_by_visit.setdefault(event.visit_no, {})[event.doc_id] = placements.get(
            event.doc_id
        )

    contexts = build_contexts(result.events, placements=placements_by_visit)
    judgement = engine.judge_batch(contexts)

    print("=== 真实批次（tests/samples/batch_sample.xlsx）===")
    print(f"条款表版本    {table.version}")
    print(f"批次事件      {len(result.events)} 条 / {len(contexts)} 次住院")
    print(f"断点          {len(judgement.breakpoints)} 条")
    print()
    _print_attribution(judgement.visits)

    # —— 二、演示场景：缺一环牵连出后面几环 ——
    # 住院做了手术，但术前讨论、知情同意书、手术医嘱三份文书都没进病历。
    # 手工核查会记成三条断点、开三张整改单；系统归成一条根因 + 两条连带缺环。
    demo_visit = "<EXAMPLE_VISIT_1>"
    demo_ctx = build_visit_context(
        demo_visit,
        [_event("<EXAMPLE_DOC_1>", "surgery_record", "2026-11-28 14:00", demo_visit)],
        dept_code="0703",
        raw_context={"emergency_flag": False},
    )
    demo_judgement = engine.judge_visit(demo_ctx)

    print("=== 演示场景：住院做了手术，术前讨论与知情同意书都没记 ===")
    _print_attribution([demo_judgement])

    breakpoints = list(judgement.breakpoints) + list(demo_judgement.breakpoints)
    out_path = write_missing_chain_csv(breakpoints, OUT)
    print(f"归因台账      {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
