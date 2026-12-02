"""金标准对拍回归：把判定质量门槛固化成断言。

这是「判得对」这件事的**回归闸门**。金标准对拍每轮跑一次，三个数
（precision / recall / 拒判率）不达标，后面的功能任务一律不算做完——
界面做得再漂亮，判错了也是错的。

门槛来自 spec.md「判定门槛（金标准）」一节：

* precision ≥ 0.90 —— 系统判为违规的案例里，人工也认为该判违规的比例；
* recall ≥ 0.85 —— 人工认为该判违规的案例里，系统确实判出来的比例；
* 拒判率 ≥ 0.10 —— 系统给出「因缺少 X 无法判定」的案例占比。**低**说明在
  瞎猜，**高**说明该判的没敢判；单看一个数会被另一种作弊方式刷过去。

另外两条纪律也在这里守住：

* **不漏转人工** —— 人工标了「拒判」（这条要人来判）的案例，系统必须也
  进待人工判定队列。系统给了别的结论还把案例悄悄放过，是本产品最严重的
  缺陷类型：人工要挑的东西，系统没让挑。
* **对拍要有牙** —— 用一份被改坏的条款表跑同一批案例，三个数必须掉下门槛。
  否则「三个数全达标」可能只是对拍本身没在判。
"""

from __future__ import annotations

import ast
import csv
import subprocess
import sys
from pathlib import Path

import pytest

from csqc.bench import (
    ATTRIBUTION_DEFECT,
    DEFAULT_THRESHOLDS,
    DEPT_SCOPE_PATH,
    GOLD_SET_PATH,
    MATRIX_COLUMNS,
    SYSTEM_CATEGORY_TO_GOLD,
    compute_metrics,
    evaluate_cases,
    format_detail,
    format_summary,
    load_dept_scope,
    load_gold_cases,
    run_bench,
)
from csqc.judge.engine import JudgeEngine
from csqc.rules.table import load_table

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "gold_set.jsonl"
RULES_INDEX = PROJECT_ROOT / "src" / "csqc" / "rules" / "core_systems.yaml"


@pytest.fixture(scope="module")
def bench_result():
    """跑一遍金标准对拍（模块级，只跑一次）。"""
    return run_bench(gold_path=GOLD_PATH, out_path=PROJECT_ROOT / "reports" / "gold-matrix.csv")


@pytest.fixture(scope="module")
def metrics(bench_result):
    """对拍出来的三个数与混淆矩阵。"""
    return bench_result[1]


# —— 门槛固化 ——


def test_thresholds_match_spec():
    """门槛值与 spec.md 一致，不许在代码里偷偷放宽。"""
    assert DEFAULT_THRESHOLDS["precision"] == 0.90
    assert DEFAULT_THRESHOLDS["recall"] == 0.85
    assert DEFAULT_THRESHOLDS["reject_rate"] == 0.10


def test_gold_set_is_the_manual_annotation_set():
    """对拍读的是人工标注的金标准，不是合成压力集。"""
    assert GOLD_PATH.exists()
    assert "tests/gold" in str(GOLD_PATH).replace("\\", "/")
    cases = load_gold_cases(GOLD_PATH)
    assert len(cases) >= 50
    negatives = [item for item in cases if item.is_negative]
    assert len(negatives) / len(cases) >= 0.50, "负样本占比不足 50%，对拍会自证"


def test_bench_reads_no_stress_dataset():
    """对拍不许读压力集——合成数据只做规模与鲁棒性验证。

    只看**代码里的路径字面量**：文档与报告里提到「压力集不参与统计」是说明，
    不算数；真正要盯的是有没有一条路径指向 tests/stress。
    """
    source = (PROJECT_ROOT / "src" / "csqc" / "bench.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    path_literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "/" in node.value
        and not any("一" <= char <= "鿿" for char in node.value)
    ]
    assert not [item for item in path_literals if "stress" in item], (
        "对拍代码里出现了指向压力集的路径"
    )
    assert not [item for item in path_literals if "synth" in item]
    assert "gold" in str(GOLD_SET_PATH)
    assert "gold" in str(DEPT_SCOPE_PATH) or "samples" in str(DEPT_SCOPE_PATH)


# —— 三个数 ——


def test_precision_meets_threshold(metrics):
    """precision：系统判违规的案例里，人工也认为该判违规的比例 ≥ 0.90。"""
    assert metrics.precision >= DEFAULT_THRESHOLDS["precision"], (
        f"precision {metrics.precision:.3f} 低于门槛 "
        f"{DEFAULT_THRESHOLDS['precision']:.2f}"
    )


def test_recall_meets_threshold(metrics):
    """recall：人工认为该判违规的案例里，系统判出来的比例 ≥ 0.85。"""
    assert metrics.recall >= DEFAULT_THRESHOLDS["recall"], (
        f"recall {metrics.recall:.3f} 低于门槛 {DEFAULT_THRESHOLDS['recall']:.2f}"
    )


def test_reject_rate_meets_threshold(metrics):
    """拒判率 ≥ 0.10：判不了的说清楚，别硬判。"""
    assert metrics.reject_rate >= DEFAULT_THRESHOLDS["reject_rate"], (
        f"拒判率 {metrics.reject_rate:.3f} 低于门槛 "
        f"{DEFAULT_THRESHOLDS['reject_rate']:.2f}"
    )


def test_all_thresholds_pass_together(metrics):
    """三个数一起过门槛（failures() 为空）。"""
    assert metrics.failures() == [], "；".join(metrics.failures())
    assert metrics.passed


def test_confusion_matrix_is_consistent(metrics):
    """混淆矩阵四格之和等于案例总数。"""
    assert metrics.tp + metrics.fp + metrics.fn + metrics.tn == metrics.total
    assert metrics.total >= 50


def test_summary_lines_carry_the_three_numbers(metrics):
    """终端摘要行里三个数、类别一致率与漏转人工都要在。"""
    summary = format_summary(metrics)
    detail = format_detail(metrics)
    assert "precision" in summary and "recall" in summary and "拒判率" in summary
    assert "结论类别一致率" in detail
    assert "漏转人工" in detail


# —— 不漏转人工 ——


def test_no_misjudgement(metrics):
    """本轮不得出现假阳性或假阴性。"""
    assert metrics.fp == 0, f"假阳性 {metrics.fp} 例"
    assert metrics.fn == 0, f"假阴性 {metrics.fn} 例"


def test_no_missed_human_review(metrics):
    """人工标了拒判的案例，系统必须也进待人工判定队列。"""
    assert metrics.reject_expected > 0, "金标准里应当有拒判类负样本"
    assert metrics.reject_missed == 0, (
        f"漏转人工 {metrics.reject_missed} 例：人工要人判，系统没让挑"
    )
    assert metrics.reject_hits == metrics.reject_expected
    assert metrics.defects() == []


def test_no_defect_attribution(bench_result):
    """没有任何一例被归因为「系统缺陷·漏转人工」。"""
    results = bench_result[0]
    defects = [
        item.case.case_id
        for item in results
        if item.attribution == ATTRIBUTION_DEFECT
    ]
    assert not defects, f"以下案例被判为系统缺陷：{defects}"


def test_ambiguous_placement_case_is_rejected_not_guessed(bench_result):
    """归位不确定的案例进待人工判定，不被判成合规，也不被判成违规。

    现场场景：同一住院里两份候选文书都像术前讨论记录，无法确定哪一份对应
    本次手术。系统**不许猜**：既不判它缺环，也不拿最早那份去判倒挂。
    """
    results = bench_result[0]
    case = next(item for item in results if item.case.case_id == "GOLD-056")
    assert case.actual_verdict == "拒判"
    assert case.category_matched
    assert "归位不确定" in (case.detail or "")
    assert "需人工指定" in (case.detail or "")


# —— 报告产物 ——


def test_report_has_all_sections(bench_result):
    """对拍报告要有混淆矩阵、误判清单、拒判清单、条款聚合与口径说明。"""
    report = bench_result[2]
    assert report.exists()
    with report.open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == list(MATRIX_COLUMNS)
    sections = {row[0] for row in rows[1:]}
    for section in (
        "汇总指标",
        "混淆矩阵",
        "误判清单",
        "拒判清单",
        "条款聚合",
        "结论类别对照",
        "类别差异清单",
        "口径说明",
    ):
        assert section in sections, f"报告缺少「{section}」分区"


def test_report_states_three_numbers(bench_result):
    """报告里写明三个数与门槛结论。"""
    report = bench_result[2]
    text = report.read_text(encoding="utf-8")
    assert "precision" in text
    assert "recall" in text
    assert "拒判率" in text
    assert "漏转人工" in text


def test_report_is_deterministic(bench_result, tmp_path):
    """同一次对拍重跑，报告逐字节相同。"""
    out = tmp_path / "gold-matrix.csv"
    run_bench(gold_path=GOLD_PATH, out_path=out)
    assert out.read_bytes() == bench_result[2].read_bytes()


def test_category_mapping_is_explicit():
    """系统结论到金标准口径的映射是登记在册的，不临时造词。"""
    assert SYSTEM_CATEGORY_TO_GOLD["违规"] == "违规"
    assert SYSTEM_CATEGORY_TO_GOLD["补记"] == "不判违规"
    assert SYSTEM_CATEGORY_TO_GOLD["拒判"] == "拒判"
    assert SYSTEM_CATEGORY_TO_GOLD["合规"] == "合规"
    assert SYSTEM_CATEGORY_TO_GOLD["无结论"] == "本次不适用"


# —— 对拍要有牙（负对照）——


def test_tampered_rule_table_degrades_metrics(tmp_path):
    """把一条条款改坏（限定到不存在的科室），三个数必须掉下门槛。

    这条断言是对拍本身的**负对照**：如果改坏规则后指标照样满分，说明
    对拍根本没在判，这个「三个数」就不能当证据用。
    """
    source = (PROJECT_ROOT / "src" / "csqc" / "rules" / "core_systems.v1.yaml").read_text(
        encoding="utf-8"
    )
    tampered = source.replace(
        "applicable_depts: \"*\"", "applicable_depts: \"9999-不存在的科室\"", 1
    )
    assert tampered != source, "条款表结构变了，负对照需要跟着改"

    path = tmp_path / "tampered.yaml"
    path.write_text(tampered, encoding="utf-8")

    table = load_table(path)
    engine = JudgeEngine(table)
    cases = load_gold_cases(GOLD_PATH)
    degraded = compute_metrics(
        evaluate_cases(cases, engine, table, load_dept_scope())
    )
    assert degraded.recall < DEFAULT_THRESHOLDS["recall"], (
        "改坏条款后 recall 仍达标，说明对拍没有在判"
    )
    assert degraded.failures(), "改坏条款后三个数应当报未达标"


def test_cli_bench_command_reports_the_three_numbers(tmp_path):
    """命令行一条命令就能复现三个数，退出码 0。"""
    out = tmp_path / "gold-matrix.csv"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "bench",
            "--gold",
            str(GOLD_PATH),
            "--out",
            str(out),
        ],
        cwd=PROJECT_ROOT,
        env={"PYTHONPATH": str(PROJECT_ROOT / "src"), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert "precision" in completed.stdout
    assert "recall" in completed.stdout
    assert "拒判率" in completed.stdout
    assert out.exists()
