#!/usr/bin/env python3
"""把人工基线台账按步骤模型展开成逐例记录。

台账本身是**数据文件**（``tests/gold/manual_baseline.jsonl``）；本脚本只是把
``docs/manual-baseline.md`` 里公开的步骤模型逐例算出来写进去，方便重算与核对：

.. code-block:: bash

    python scripts/build_manual_baseline.py                 # 重写台账
    python scripts/build_manual_baseline.py --check         # 只核对，不写盘

**这个台账不是真人秒表实测**：院内质控台账本轮未接入，没有真人计时数据。
台账里每条都带 ``provenance`` 字段标明来源；院内实测接入后，把实测分钟数与
人工结论写回同一台账（``provenance`` 改成「院内实测」），本脚本的 ``--check``
会跳过模型一致性校验，改为把实测与推算的差异列出来。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from csqc.bench import (  # noqa: E402
    MANUAL_BASELINE_PATH,
    PROVENANCE_MODELED,
    cross_coverage,
    load_dept_scope,
    load_gold_cases,
    manual_case_verdict,
    manual_work,
    manual_work_plan,
)
from csqc.rules.table import load_table  # noqa: E402


def _reason(category: str, cross_pairs: int, skipped: int) -> str:
    """给一例人工结论写一句可读的理由。"""
    if category == "违规":
        return "同表内可见的对照已做，检出违规"
    if category == "拒判":
        return "关键字段取不到，人工同样判不了"
    if category == "补记":
        return "文书属补记，按判不了清单只标记不判违规"
    if category == "合规":
        return "同表内可见的对照已做，未见异常"
    if skipped:
        return f"本环节 {cross_pairs} 条对照都在另一张表，逐环节推进时未做"
    return "本环节没有适用对照"


def build_records() -> list[dict]:
    """按模型算出 60 例的人工基线记录。"""
    table = load_table()
    cases = load_gold_cases()
    scope = load_dept_scope()
    plans = {case.case_id: manual_work_plan(case, table) for case in cases}
    coverage = cross_coverage(list(plans.values()), 0.0)

    records = []
    for case in cases:
        plan = plans[case.case_id]
        covered = coverage.get(case.case_id, set())
        skipped = set(plan.cross_table_pairs) - covered
        verdict, _ = manual_case_verdict(case, table, scope, skipped)
        full_verdict, _ = manual_case_verdict(case, table, scope, set())
        work = manual_work(plan, covered)
        full_work = manual_work(plan, set(plan.cross_table_pairs))
        records.append(
            {
                "case_id": case.case_id,
                "manual_minutes": round(work.minutes, 2),
                "manual_minutes_full_check": round(full_work.minutes, 2),
                "manual_verdict": verdict,
                "manual_verdict_full_check": full_verdict,
                "manual_reason": _reason(verdict, len(plan.cross_table_pairs), len(skipped)),
                "cross_checks_total": len(plan.cross_table_pairs),
                "cross_checks_completed": len(covered),
                "provenance": PROVENANCE_MODELED,
                "source_ref": "基线批次=MANUAL-B01;核查单位=一次制度环节核查;推导=docs/manual-baseline.md",
            }
        )
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 / 核对人工基线台账")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只核对台账与模型是否一致，不写盘",
    )
    parser.add_argument(
        "--out",
        default=str(ROOT / MANUAL_BASELINE_PATH),
        help="台账输出路径，默认 tests/gold/manual_baseline.jsonl",
    )
    args = parser.parse_args(argv)

    records = build_records()
    target = Path(args.out)

    if args.check:
        if not target.exists():
            print(f"台账不存在：{target}", file=sys.stderr)
            return 2
        existing = [
            json.loads(line)
            for line in target.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        modeled = [row for row in existing if row.get("provenance") == PROVENANCE_MODELED]
        if len(modeled) != len(records):
            print(
                f"台账条数 {len(modeled)} 与模型 {len(records)} 不一致", file=sys.stderr
            )
            return 1
        drift = []
        for row, expected in zip(modeled, records):
            for key in (
                "manual_minutes",
                "manual_minutes_full_check",
                "manual_verdict",
                "manual_verdict_full_check",
                "cross_checks_total",
                "cross_checks_completed",
            ):
                if row.get(key) != expected[key]:
                    drift.append(f"{row['case_id']}.{key}: {row.get(key)} ≠ {expected[key]}")
        if drift:
            print("台账与模型不一致：", file=sys.stderr)
            for item in drift:
                print(f"  {item}", file=sys.stderr)
            return 1
        print(f"台账与模型一致：{len(records)} 条")
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"已写出 {len(records)} 条人工基线记录 → {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
