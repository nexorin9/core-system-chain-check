"""规模基线：把「够快」写成可回归的阈值。

这个文件跑的是**压力集**（``tests/stress/synth/`` 合成住院数据），不是
人工标注的金标准。它只回答一件事：**判定内核在医院真实数据量下跑不跑得动**。

纪律（与 ``tests/stress/README.md`` 一致）：

* 压力集**不参与通过判定**——这里的数字不能拿去说「判得对不对」，
  判得对不对由 ``tests/gold/`` + ``csqc.bench`` 的混淆矩阵回答；
* 阈值**只写一份**——写在 :mod:`csqc.perf.scale` 里，本文件与
  ``docs/performance.md`` 都从那里取，文档与代码不许各写一份数字；
* 数字**要能复现**——机器与口径写进基线报告，换机器时差异有据可查。

三条阈值：

==========================  ==========================  ====================
阈值                        上限                        覆盖范围
==========================  ==========================  ====================
单住院 120 顶点判定         200 ms                      归位 + 建图 + 判定
500 条断点批次共因聚类      3 s                         批次级归并
300 住院全量判定            60 s                        整批判定 + 聚类
==========================  ==========================  ====================
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict

import pytest

from csqc.perf.scale import (
    CLUSTER_BENCH_BREAKPOINTS,
    DEFAULT_THRESHOLDS,
    SYNTH_DIR,
    WORST_CASE_VERTICES,
    ScaleReport,
    measure_scale,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PERF_DOC = PROJECT_ROOT / "docs" / "performance.md"


@pytest.fixture(scope="module")
def gold_hashes() -> Dict[str, str]:
    """跑基准**之前**记下人工金标准各文件的哈希。"""
    import hashlib

    gold_dir = PROJECT_ROOT / "tests" / "gold"
    files = sorted(gold_dir.glob("*"))
    assert files, "金标准目录为空，隔离断言失去意义"
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files
    }


@pytest.fixture(scope="module")
def report(gold_hashes: Dict[str, str]) -> ScaleReport:
    """跑一次规模基准，整个模块共用这一份结果。

    跑一次约 8 秒（300 住院全量判定两遍：计时一遍、量峰值内存一遍），
    逐个测试各跑一遍会把套件拖慢十倍，所以这里只跑一次。

    依赖 :func:`gold_hashes` 是为了让它**先**跑：夹具按依赖顺序实例化，
    这样金标准的哈希取在基准跑之前，隔离断言才有意义。
    """
    return measure_scale(SYNTH_DIR)


# ---------------------------------------------------------------------------
# 数据规模
# ---------------------------------------------------------------------------


def test_dataset_reaches_promised_scale(report: ScaleReport) -> None:
    """基准跑的是承诺的那个数据规模，不是随手捏的几行。"""
    assert report.dataset["住院"] == 300, "住院数应与合成数据集一致"
    assert report.dataset["事件"] >= 12000, "事件量应不少于 12000 条"
    assert report.dataset["文书行"] >= 12000
    assert report.dataset["医嘱行"] >= 4000
    assert report.dataset["危急值行"] >= 600
    assert report.dataset["断点"] > 0, "这一批必须真判出断点，否则量的是空转"


def test_every_visit_was_judged(report: ScaleReport) -> None:
    """每次住院都进了判定，漏一次就说明规模没跑满。"""
    assert len(report.visits) == report.dataset["住院"]
    assert all(item.vertices >= 2 for item in report.visits)
    assert all(item.judge_ms > 0 for item in report.visits)


# ---------------------------------------------------------------------------
# 三条阈值
# ---------------------------------------------------------------------------


def test_single_visit_120_vertices_judges_under_threshold(report: ScaleReport) -> None:
    """单次住院 120 顶点 / 200 边的判定耗时 < 200ms。

    先断言这次住院**确实**有 120 个顶点与至少 200 条边——顶点不够，阈值就是
    空话，测了也白测。
    """
    worst = report.worst_case
    assert worst.vertices >= WORST_CASE_VERTICES, (
        f"最坏情况住院只有 {worst.vertices} 个顶点，"
        f"达不到承诺的 {WORST_CASE_VERTICES} 顶点，阈值无效"
    )
    assert worst.edges >= 200, (
        f"最坏情况住院只有 {worst.edges} 条边，达不到承诺的 200 边，阈值无效"
    )
    assert worst.judge_ms < DEFAULT_THRESHOLDS.single_visit_ms, (
        f"单住院判定耗时 {worst.judge_ms:.1f}ms，"
        f"超过阈值 {DEFAULT_THRESHOLDS.single_visit_ms:.0f}ms"
    )


def test_cluster_500_breakpoints_under_threshold(report: ScaleReport) -> None:
    """500 条断点的批次级共因聚类耗时 < 3s，且真归并出了整改项。"""
    assert report.cluster_breakpoints >= CLUSTER_BENCH_BREAKPOINTS, (
        f"参与聚类的断点只有 {report.cluster_breakpoints} 条，"
        f"达不到承诺的 {CLUSTER_BENCH_BREAKPOINTS} 条，阈值无效"
    )
    assert report.cluster_items > 0, "共因聚类没有归并出任何整改项"
    assert report.cluster_seconds < DEFAULT_THRESHOLDS.cluster_seconds, (
        f"{report.cluster_breakpoints} 条断点的共因聚类耗时 "
        f"{report.cluster_seconds:.3f}s，"
        f"超过阈值 {DEFAULT_THRESHOLDS.cluster_seconds:.0f}s"
    )


def test_full_batch_300_visits_under_threshold(report: ScaleReport) -> None:
    """300 住院全量判定耗时 < 60s。"""
    assert report.total_seconds < DEFAULT_THRESHOLDS.full_batch_seconds, (
        f"{report.dataset['住院']} 住院全量判定耗时 {report.total_seconds:.2f}s，"
        f"超过阈值 {DEFAULT_THRESHOLDS.full_batch_seconds:.0f}s"
    )


# ---------------------------------------------------------------------------
# 峰值内存
# ---------------------------------------------------------------------------


def test_peak_memory_is_recorded(report: ScaleReport) -> None:
    """峰值内存要量出来、写进报告，不能只有耗时没有内存。"""
    assert report.peak_python_mb > 0, "Python 堆峰值应为正数"
    assert report.peak_rss_mb > 0, "进程内存峰值应为正数"
    assert report.peak_python_mb < 512, (
        f"Python 堆峰值 {report.peak_python_mb:.1f}MB 明显偏大，"
        "查一下是不是有对象没释放"
    )


def test_machine_info_is_recorded(report: ScaleReport) -> None:
    """运行环境写进报告，换机器复现时对照得上。"""
    assert report.machine.get("platform")
    assert report.machine.get("python")
    assert "summary" in report.machine


# ---------------------------------------------------------------------------
# 阈值单一真源与文档同步
# ---------------------------------------------------------------------------


def test_thresholds_come_from_one_place() -> None:
    """阈值只在 ``csqc.perf.scale`` 定义一次，别处不许另写一份。"""
    from csqc import perf

    assert perf.SINGLE_VISIT_MS == DEFAULT_THRESHOLDS.single_visit_ms
    assert perf.CLUSTER_SECONDS == DEFAULT_THRESHOLDS.cluster_seconds
    assert perf.FULL_BATCH_SECONDS == DEFAULT_THRESHOLDS.full_batch_seconds


def test_performance_doc_matches_thresholds() -> None:
    """``docs/performance.md`` 里的阈值数字必须与代码一致。"""
    assert PERF_DOC.exists(), "性能基线文档不存在"
    text = PERF_DOC.read_text(encoding="utf-8")

    thresholds = DEFAULT_THRESHOLDS
    for label, value in (
        ("单住院", thresholds.single_visit_ms),
        ("聚类", thresholds.cluster_seconds),
        ("全量", thresholds.full_batch_seconds),
    ):
        assert f"{value:g}" in text, f"性能文档里找不到 {label} 阈值 {value:g}"

    assert str(CLUSTER_BENCH_BREAKPOINTS) in text, "性能文档里没写聚类基准的断点数"
    assert str(WORST_CASE_VERTICES) in text, "性能文档里没写最坏情况的顶点数"


def test_performance_doc_records_measured_numbers() -> None:
    """文档里要有实测数字，不是只写阈值。"""
    text = PERF_DOC.read_text(encoding="utf-8")
    assert re.search(r"\d+\.\d+\s*(?:s\b|秒)", text), "性能文档里没有实测耗时数字"
    assert "MB" in text, "性能文档里没有实测峰值内存"
    assert "python -m csqc.cli scale" in text, "性能文档里没写复现命令"


# ---------------------------------------------------------------------------
# 隔离纪律
# ---------------------------------------------------------------------------


def test_scale_test_does_not_touch_gold_set() -> None:
    """压力集产物不得被判定质量结论引用。

    禁用词在这里拼出来（而不是直接写死），免得本文件自己把禁用词写进去，
    断言就永远过不了——那是自证，不是检查。
    """
    source = Path(__file__).read_text(encoding="utf-8")
    forbidden = [
        "gold_" + "set.jsonl",
        "from csqc." + "bench",
        "run_" + "bench",
    ]
    for word in forbidden:
        assert word not in source, f"规模测试引用了金标准侧的东西：{word}"


def test_gold_set_is_untouched_by_scale_run(gold_hashes: Dict[str, str]) -> None:
    """跑完规模基准，人工金标准一个字节都不能变。"""
    import hashlib

    gold_dir = PROJECT_ROOT / "tests" / "gold"
    after = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(gold_dir.glob("*"))
    }
    assert gold_hashes == after, "规模基准改动到了 tests/gold/ 下的文件"


def test_scale_module_never_writes_files() -> None:
    """规模基准模块只读不写，不许顺手往别处落文件。"""
    source = (
        PROJECT_ROOT / "src" / "csqc" / "perf" / "scale.py"
    ).read_text(encoding="utf-8")
    for forbidden in ("write_text", "write_bytes", "mkdir(", 'open("w', "open('w"):
        assert forbidden not in source, f"规模基准模块不该写文件，却出现了 {forbidden}"
