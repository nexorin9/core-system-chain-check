"""人工基线对照的测试。

这个测试守三件事：

1. **台账是真的** —— `tests/gold/manual_baseline.jsonl` 的每一行都能按
   `docs/manual-baseline.md` 公开的步骤模型复算出来，改了模型不改台账，
   或者改了台账不改模型，都会被这里拦下；
2. **报告里的数与实现对得上** —— `reports/benchmark.md` 里的两个数
   （人工总耗时、本产品总耗时）与漏检差异，重新算一遍必须一致，
   防止报告与代码各说各话；
3. **人工基线没有偷偷变强** —— 系统漏检必须为 0（人工查出的问题系统不能
   漏），人工漏检必须全部落在跨表配对上（不是随便漏的）。

台账与金标准同在 `tests/gold/`，`tests/stress/` 的合成数据不参与本测试
的任何统计（压力集与金标准严格隔离）。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from csqc.bench import (
    COVERAGE_SALT,
    MANUAL_STEP_SECONDS,
    NODE_SOURCE_TABLE,
    PROVENANCE_MODELED,
    SENSITIVITY_RATES,
    cross_coverage,
    load_dept_scope,
    load_gold_cases,
    load_manual_baseline,
    manual_case_verdict,
    manual_work,
    manual_work_plan,
    run_baseline,
)
from csqc.rules.table import load_table

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def comparison(tmp_path_factory):
    """跑一遍人工基线对照（报告写到临时目录，不动仓库里的那份）。"""
    out = tmp_path_factory.mktemp("bench") / "benchmark.md"
    return run_baseline(out_path=out, repeats=1)


def test_台账条数与金标准案例一一对应():
    cases = load_gold_cases()
    ledger = load_manual_baseline()
    assert len(cases) == 60
    assert len(ledger) == 60
    assert [item.case_id for item in ledger] == [case.case_id for case in cases]


def test_台账每行字段齐全且来源写明():
    ledger = load_manual_baseline()
    for item in ledger:
        assert item.manual_minutes > 0
        assert item.manual_minutes_full_check >= item.manual_minutes
        assert item.manual_verdict
        assert item.manual_verdict_full_check
        assert item.cross_checks_total >= 0
        assert item.provenance, "台账每行必须写明来源（实测还是推算）"
        assert item.source_ref
    assert all(item.provenance == PROVENANCE_MODELED for item in ledger), (
        "本轮人工基线台账应当全部标注为按步骤模型推算；"
        "接入院内实测后这一条会失败，届时应改成按 provenance 分组校验"
    )


def test_台账与步骤模型逐例一致():
    """台账里的分钟数与结论都能按公开的步骤模型复算出来。"""
    table = load_table()
    cases = load_gold_cases()
    scope = load_dept_scope()
    plans = {case.case_id: manual_work_plan(case, table) for case in cases}
    coverage = cross_coverage(list(plans.values()), 0.0)
    ledger = {item.case_id: item for item in load_manual_baseline()}

    for case in cases:
        plan = plans[case.case_id]
        covered = coverage.get(case.case_id, set())
        skipped = set(plan.cross_table_pairs) - covered
        work = manual_work(plan, covered)
        full_work = manual_work(plan, set(plan.cross_table_pairs))
        verdict, _ = manual_case_verdict(case, table, scope, skipped)
        full_verdict, _ = manual_case_verdict(case, table, scope, set())

        row = ledger[case.case_id]
        assert row.manual_minutes == pytest.approx(work.minutes, abs=0.01), case.case_id
        assert row.manual_minutes_full_check == pytest.approx(
            full_work.minutes, abs=0.01
        ), case.case_id
        assert row.manual_verdict == verdict, case.case_id
        assert row.manual_verdict_full_check == full_verdict, case.case_id
        assert row.cross_checks_total == len(plan.cross_table_pairs), case.case_id
        assert row.cross_checks_completed == len(covered), case.case_id


def test_步骤成本与文档口径一一对应():
    """步骤成本表里的每一步都要在手册里写清口径。"""
    manual = (ROOT / "docs" / "manual-baseline.md").read_text(encoding="utf-8")
    for name, seconds in MANUAL_STEP_SECONDS.items():
        assert name in manual, f"步骤 {name} 没写进 docs/manual-baseline.md"
        assert str(seconds) in manual, f"步骤 {name} 的秒数没写进手册"
    assert len(MANUAL_STEP_SECONDS) >= 6


def test_跨表配对只在两端分处两张表时才算():
    """跨表配对的判定必须落在制度节点 → 导出表的映射上，不许拍脑袋。"""
    table = load_table()
    cases = load_gold_cases()
    cross_seen = 0
    for case in cases:
        plan = manual_work_plan(case, table)
        for left, right in plan.cross_table_pairs:
            cross_seen += 1
            assert NODE_SOURCE_TABLE[left] != NODE_SOURCE_TABLE[right], (
                f"{case.case_id}：{left} 与 {right} 同表，不该算跨表"
            )
    assert cross_seen > 0, "样本里应当存在跨表配对，否则这个基线量不到东西"


def test_人工漏检全部落在跨表配对上(tmp_path):
    """人工漏检的每一条，都要能说清「差在哪一次跨表对照」。"""
    table = load_table()
    cases = {case.case_id: case for case in load_gold_cases()}
    plans = {case_id: manual_work_plan(case, table) for case_id, case in cases.items()}

    comparison = run_baseline(out_path=tmp_path / "benchmark.md", repeats=1)
    for row in comparison.rows:
        if not row.extra_detected:
            continue
        plan = plans[row.case_id]
        assert plan.cross_table_pairs, (
            f"{row.case_id}：系统查出、人工没查出来，但这例没有跨表配对"
        )
        assert row.system_rule, f"{row.case_id}：多检出必须写明依据哪条条款"


def test_系统不能漏掉人工查得出的问题(tmp_path):
    comparison = run_baseline(out_path=tmp_path / "benchmark.md", repeats=1)
    assert comparison.system_missed == 0, (
        "人工查得出的问题系统不能漏——这是本产品的底线"
    )


def test_每条都查全时人工与系统结论一致(tmp_path):
    """完成率 100% 时，人工结论与系统结论必须逐例一致（除口径措辞）。"""
    comparison = run_baseline(out_path=tmp_path / "benchmark.md", repeats=1)
    for row in comparison.rows:
        manual_hit = row.manual_verdict_full_check == "违规"
        system_hit = row.system_verdict == "违规"
        assert manual_hit == system_hit, (
            f"{row.case_id}：查全口径下人工（{row.manual_verdict_full_check}）"
            f"与系统（{row.system_verdict}）结论不一致"
        )


def test_敏感性随完成率单调(tmp_path):
    """完成率越低，漏检越多；越低，人工越快。"""
    comparison = run_baseline(out_path=tmp_path / "benchmark.md", repeats=1)
    rows = comparison.sensitivity
    assert [row.rate for row in rows] == list(SENSITIVITY_RATES)
    missed = [row.manual_missed for row in rows]
    minutes = [row.manual_minutes for row in rows]
    assert missed == sorted(missed, reverse=True), f"漏检条数应随完成率单调不增：{missed}"
    assert minutes == sorted(minutes), f"人工耗时应随完成率单调不减：{minutes}"
    assert rows[0].manual_missed > rows[-1].manual_missed, (
        "完全跳过跨表配对时，人工必须漏掉一些跨表配对才能查出的问题"
    )


def test_覆盖分布是确定的():
    """同一批输入，两次跑出来的覆盖分布必须一模一样。"""
    table = load_table()
    plans = [manual_work_plan(case, table) for case in load_gold_cases()]
    first = cross_coverage(plans, 0.5)
    second = cross_coverage(plans, 0.5)
    assert first == second
    assert COVERAGE_SALT == "csqc-manual-baseline-v1"


def test_产品端耗时与断点条数为正(tmp_path):
    comparison = run_baseline(out_path=tmp_path / "benchmark.md", repeats=1)
    assert comparison.product_total_seconds > 0
    assert comparison.product_breaks > 0
    assert comparison.total == 60


def test_报告给出两个数与漏检差异():
    """报告里必须写清人工总耗时、本产品总耗时与漏检差异。"""
    report = (ROOT / "reports" / "benchmark.md").read_text(encoding="utf-8")
    assert "人工总耗时" in report
    assert "本产品总耗时" in report
    assert re.search(r"\d+\.\d+ 小时", report), "缺人工总耗时这个数"
    assert re.search(r"\*\*\d+\.\d+ 秒\*\*", report), "缺本产品总耗时这个数"
    assert "人工漏检" in report and "系统多检出" in report
    assert "漏检" in report and "多检出" in report
    # 口径声明不能省：人工侧是推算出来的，不是秒表实测
    assert "非秒表实测" in report
    assert "docs/manual-baseline.md" in report


def test_报告里的两个数与重算一致(tmp_path):
    """报告里的数必须能被重新算出来，防止报告与代码各说各话。"""
    comparison = run_baseline(out_path=tmp_path / "benchmark.md", repeats=1)
    report = (ROOT / "reports" / "benchmark.md").read_text(encoding="utf-8")
    default = comparison.default_row
    full = comparison.full_row

    manual_hours = f"{default.manual_minutes / 60:.2f} 小时"
    assert manual_hours in report, "报告里的人工总耗时与重算不一致"
    full_hours = f"{full.manual_minutes / 60:.2f} 小时"
    assert full_hours in report, "报告里的查全口径耗时与重算不一致"
    assert f"{default.manual_missed} 条" in report
    assert f"{full.manual_missed} 条" in report


def test_台账不含患者身份信息():
    """人工基线台账不得混入患者身份信息。"""
    text = (ROOT / "tests" / "gold" / "manual_baseline.jsonl").read_text(
        encoding="utf-8"
    )
    assert not re.search(r"\d{17}[\dXx]", text), "台账里出现了身份证形态的串"
    for row in text.splitlines():
        if not row.strip():
            continue
        payload = json.loads(row)
        assert set(payload) == {
            "case_id",
            "manual_minutes",
            "manual_minutes_full_check",
            "manual_verdict",
            "manual_verdict_full_check",
            "manual_reason",
            "cross_checks_total",
            "cross_checks_completed",
            "provenance",
            "source_ref",
        }


def test_台账生成脚本可复算且一致():
    """生成脚本的 --check 必须过：台账与模型没有漂移。"""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_manual_baseline.py"), "--check"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "台账与模型一致" in result.stdout


def test_命令行能跑出报告():
    """一条命令跑通：人工基线对照。"""
    out = ROOT / "reports" / "benchmark.cli-test.md"
    env = {"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "baseline",
            "--out",
            str(out),
            "--repeats",
            "1",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "人工总耗时" in result.stdout
    assert "本产品总耗时" in result.stdout
    assert out.exists()
    out.unlink()
