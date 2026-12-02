#!/usr/bin/env python3
"""跑一遍失败与降级演练，出一份可交底的报告。

演练台（:mod:`csqc.drills`）会真起一套服务，逐个打断通道：HIS 只读视图的
列被改名、主数据接口 401、批次清单列被改名、投递目录不可读、整改单系统
429 / 5xx、整改单令牌失效；最后做一遍恢复演练。每个场景都核对五件事：
保留上次成功快照、页面顶部标陈旧起点、该源标记不可用、其他源不受影响、
判定结论未被静默改写。

用法：

.. code-block:: bash

    python scripts/run_failure_drills.py --out reports/failure-drills.md
    python scripts/run_failure_drills.py --only mdm_unauthorized --verbose
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from csqc.drills import (  # noqa: E402 - 需先补上 src 路径
    FAILURE_CLASSES,
    DrillOutcome,
    run_all,
    run_scenario,
    scenario_ids,
    write_report,
)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(description="跑失败与降级演练并出报告")
    parser.add_argument(
        "--out",
        default="reports/failure-drills.md",
        help="报告落点，默认 reports/failure-drills.md",
    )
    parser.add_argument(
        "--only",
        default="",
        help="只跑某一个场景（可选值见下方报错提示）",
    )
    parser.add_argument(
        "--keep-workdir",
        action="store_true",
        help="保留演练工作目录（排查用）",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="逐条打印核对项",
    )
    return parser


def _print_outcome(outcome: DrillOutcome, verbose: bool) -> None:
    """把一个场景的结果打到终端。"""
    mark = "通过" if outcome.passed else "未通过"
    print(f"[{mark}] {outcome.title}（{outcome.failure_class}，{outcome.duration_ms} ms）")
    for check in outcome.checks:
        if verbose or not check.passed:
            flag = "[通过]" if check.passed else "[未通过]"
            print(f"    {flag} {check.name}：{check.detail}")


def main() -> int:
    """命令行入口。"""
    args = build_parser().parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="csqc-drills-"))
    try:
        if args.only:
            if args.only not in scenario_ids():
                print(
                    f"没有这个场景：{args.only}；可选 {', '.join(scenario_ids())}",
                    file=sys.stderr,
                )
                return 2
            outcomes = [run_scenario(args.only, workdir=workdir)]
        else:
            outcomes = run_all(workdir=workdir)

        for outcome in outcomes:
            _print_outcome(outcome, args.verbose)

        report = write_report(outcomes, Path(args.out))
        passed = sum(1 for item in outcomes if item.passed)
        print("")
        print(
            f"场景 {len(outcomes)} 个，通过 {passed} 个，未通过 {len(outcomes) - passed} 个"
        )
        print(f"报告已写到 {report}")
        print(f"失败类别覆盖：{'、'.join(FAILURE_CLASSES)}")
        return 0 if passed == len(outcomes) else 1
    finally:
        if args.keep_workdir:
            print(f"演练工作目录保留在 {workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
