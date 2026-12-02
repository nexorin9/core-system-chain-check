#!/usr/bin/env python3
"""生成合成住院病历数据集（压力集）。

用法：

.. code-block:: bash

    python scripts/gen_dataset.py --visits 300 --seed 42 --out tests/stress/synth/

同 seed 产出**逐字节一致**的产物，哈希记在 ``MANIFEST.sha256``；脚本可重复
执行，覆盖已有产物。

产物只进 ``tests/stress/``，**不参与通过判定**：判定质量只认
``tests/gold/`` 的人工标注集。生成数据不含患者姓名、身份证与真实住院号，
住院号一律是 ``<SYNTH_VISIT_xxxx>`` 占位。
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Tuple

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

_SRC = _HERE.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from synth_core import (  # noqa: E402
    CONTEXT_GAP_FIELDS,
    INVERSION_TYPES,
    build_dataset,
)
from synth_writers import (  # noqa: E402
    write_batch_csv,
    write_batch_xlsx,
    write_critical_csv,
    write_doc_events_csv,
    write_gaps_csv,
    write_labels_csv,
    write_manifest,
    write_orders_csv,
    write_visits_csv,
)

from csqc.rules.table import load_table  # noqa: E402

#: 验收下限（与 tests/test_synth_dataset.py 的断言口径一致）。
MIN_VISITS = 300
MIN_DOCS = 12000
MIN_ORDERS = 4000
MIN_CRITICALS = 600
MIN_INVERSION_PER_TYPE = 40
MIN_GAP_RATIO = 0.15


def _check(name: str, actual: int, minimum: int) -> bool:
    """打印一条验收结论，返回是否达标。"""
    ok = actual >= minimum
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}：{actual}（下限 {minimum}）")
    return ok


def _check_ratio(name: str, actual: float, minimum: float) -> bool:
    """打印一条比例验收结论，返回是否达标。"""
    ok = actual >= minimum
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}：{actual:.1%}（下限 {minimum:.0%}）")
    return ok


def generate(
    out_dir: Path,
    visits: int,
    seed: int,
    table=None,
) -> Tuple[Dict[str, int], List[str]]:
    """生成全套产物并写哈希清单。

    Args:
        out_dir: 产物目录。
        visits: 住院例数。
        seed: 随机种子。
        table: 条款表（缺省读随包的分发文件）。

    Returns:
        ``(统计摘要, 未达标的验收项)``。
    """
    table = table if table is not None else load_table()
    dataset = build_dataset(visits, seed, table)

    out_dir.mkdir(parents=True, exist_ok=True)
    write_visits_csv(out_dir / "visits.csv", dataset.visits)
    write_doc_events_csv(out_dir / "doc_events.csv", dataset.docs)
    write_orders_csv(out_dir / "orders.csv", dataset.orders)
    write_critical_csv(out_dir / "critical_results.csv", dataset.criticals)
    write_labels_csv(out_dir / "labels.csv", dataset.labels)
    write_gaps_csv(out_dir / "context_gaps.csv", dataset.gaps)
    write_batch_xlsx(out_dir / "batch_export.xlsx", dataset)
    write_batch_csv(out_dir / "batch_export_gb18030.csv", dataset)
    write_manifest(out_dir)

    counts = dataset.counts()
    label_counts = Counter(label.inversion_type for label in dataset.labels)
    gap_visits = {gap.visit_no for gap in dataset.gaps}
    gap_ratio = len(gap_visits) / max(1, counts["visits"])

    failures: List[str] = []
    print(f"合成数据集已生成：{out_dir}")
    print(f"  参数：--visits {visits} --seed {seed}")
    print("产物统计：")
    print(
        f"  住院 {counts['visits']} · 文书事件 {counts['docs']} · 医嘱 {counts['orders']}"
        f" · 危急值 {counts['criticals']} · 标签 {counts['labels']} · 缺字段 {counts['gaps']}"
    )
    print("时序问题样本（每类下限 40）：")
    for inversion_type in INVERSION_TYPES:
        actual = label_counts.get(inversion_type, 0)
        if not _check(inversion_type, actual, MIN_INVERSION_PER_TYPE):
            failures.append(f"{inversion_type}={actual} < {MIN_INVERSION_PER_TYPE}")
    print("规模与缺字段验收：")
    if not _check("住院例数", counts["visits"], MIN_VISITS):
        failures.append("visits")
    if not _check("文书事件", counts["docs"], MIN_DOCS):
        failures.append("docs")
    if not _check("医嘱", counts["orders"], MIN_ORDERS):
        failures.append("orders")
    if not _check("危急值", counts["criticals"], MIN_CRITICALS):
        failures.append("criticals")
    if not _check_ratio(
        f"缺字段住院占比（{len(gap_visits)} 个住院）", gap_ratio, MIN_GAP_RATIO
    ):
        failures.append("gap_ratio")
    print(f"  缺字段口径：{', '.join(CONTEXT_GAP_FIELDS)}")
    print(f"哈希清单：{out_dir / 'MANIFEST.sha256'}")
    return counts, failures


def main(argv: List[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="生成合成住院病历数据集")
    parser.add_argument("--visits", type=int, default=300, help="住院例数，默认 300")
    parser.add_argument("--seed", type=int, default=42, help="随机种子，默认 42")
    parser.add_argument(
        "--out",
        default="tests/stress/synth/",
        help="产物目录，默认 tests/stress/synth/",
    )
    args = parser.parse_args(argv)

    _counts, failures = generate(
        Path(args.out), visits=args.visits, seed=args.seed
    )
    if failures:
        print("合成数据集未达验收下限：" + "、".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
