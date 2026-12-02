"""批次级共因聚类：共因键体系 + 归并成整改项 + 代表断点。

一批 60 份病历挑出 12 条同源断点，逐条开单就是 12 张几乎一样的整改单，
医务科要逐张销项。这组测试守四类行为：

* **12 例同缺环归并成 1 条整改项** —— 同科室、同书写人、同班次、同制度类型
  的 12 条断点归成 1 条整改项，簇内断点全集与可回指文书号都在；
* **簇外断点不并入** —— 科室、书写人、时段、制度类型任一段不同，就**不**
  并进同一个整改项；
* **共因键缺失不归并** —— 键缺一段（科室没登记 / 书写人取不到 / 时段取不到）
  时保持逐条，并把缺哪一段写进说明，不硬凑一个「同因」；
* **代表断点** —— 簇内**最早发生**且条款最严的那条，同一整改项重跑得到
  同一个标识。

另有一条**对照测试**：连通分量的划分与参考实现
（``transforms/largest_connected_components.py``）逐分量相等。
"""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import pytest

from csqc.judge.cluster import (
    KEY_PART_LABELS,
    VERDICT_SEVERITY,
    WINDOW_DAY,
    build_common_cause_graph,
    cluster_breakpoints,
    cluster_stats,
    common_cause_key,
    day_window,
    largest_connected_components,
    shift_window,
)
from csqc.judge.verdicts import VERDICT_INVERSION, VERDICT_MISSING
from csqc.models import Breakpoint

#: 项目根目录。
PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: 责任科室（样例里 12 例同属一个科）。
DEPT = "心血管内科"
#: 书写人（12 例同一人写的）。
STAFF = "S-1024"


def _breakpoint(
    visit_no: str,
    doc_id: str,
    when: str,
    *,
    node_kind: str = "consult_opinion_treatment",
    rule_code: str = "R6",
    verdict: str = VERDICT_MISSING,
) -> Breakpoint:
    """造一条断点。"""
    return Breakpoint(
        visit_no=visit_no,
        rule_code=rule_code,
        rule_clause="三、会诊制度 · 第 4 条",
        node_kind=node_kind,
        doc_id=doc_id,
        doc_time=datetime.strptime(when, "%Y-%m-%d %H:%M:%S"),
        expected_time_field="doc_time",
        verdict=verdict,
        basis_clause="会诊意见的处置情况应当在病程中记录。",
    )


def _same_cause_batch(count: int = 12):
    """造 ``count`` 条同源断点：同科室、同书写人、同班次、同制度类型。"""
    breakpoints = []
    staff_by_doc = {}
    dept_by_visit = {}
    for index in range(1, count + 1):
        visit_no = f"202688{index:02d}"
        doc_id = f"CZ-{index:04d}"
        breakpoints.append(
            _breakpoint(visit_no, doc_id, "2026-11-23 09:20:00")
        )
        staff_by_doc[doc_id] = STAFF
        dept_by_visit[visit_no] = DEPT
    return breakpoints, staff_by_doc, dept_by_visit


# —— 12 例同缺环归并成 1 条整改项 ——


def test_twelve_same_cause_breakpoints_merge_into_one_item():
    """12 例同缺环归并成 1 条整改项。"""
    breakpoints, staff_by_doc, dept_by_visit = _same_cause_batch(12)

    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
    )

    assert len(items) == 1, "12 条同源断点应归并成 1 条整改项"
    item = items[0]
    assert item.size == 12
    assert item.is_grouped is True
    assert len(item.breakpoints) == 12, "簇内断点全集应给出"
    assert len(item.doc_ids) == 12, "可回指的文书号应逐条给出"
    assert item.doc_ids[0] == "CZ-0001" and item.doc_ids[-1] == "CZ-0012"
    assert len(item.visit_nos) == 12, "涉及的住院号应逐条给出"
    assert item.ungrouped_reason == "", "键完整时不该有不归并说明"


def test_common_cause_key_has_four_parts():
    """共因键四段：制度类型 / 责任科室 / 书写人或责任班组 / 时段窗口。"""
    breakpoints, staff_by_doc, dept_by_visit = _same_cause_batch(1)
    key = common_cause_key(
        breakpoints[0],
        dept_code=dept_by_visit["20268801"],
        staff_code=staff_by_doc["CZ-0001"],
    )

    assert len(key.parts) == len(KEY_PART_LABELS) == 4
    assert key.parts == (
        "consult_opinion_treatment",
        "心血管内科",
        "S-1024",
        "2026-11-23 白班",
    )
    assert key.is_complete is True
    assert key.missing_label() == ""


def test_rectification_item_id_is_stable_across_runs():
    """同一条整改项重跑得到同一个标识（推单幂等位）。"""
    breakpoints, staff_by_doc, dept_by_visit = _same_cause_batch(12)

    first = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
    )
    second = cluster_breakpoints(
        list(reversed(breakpoints)),
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
    )

    assert first[0].item_id == second[0].item_id
    assert first[0].item_id.startswith("RC-")


# —— 簇外断点不并入 ——


@pytest.mark.parametrize(
    "variant,reason",
    [
        ("dept", "责任科室不同"),
        ("staff", "书写人不同"),
        ("shift", "时段窗口不同"),
        ("kind", "制度类型不同"),
    ],
)
def test_outlier_breakpoint_is_not_merged(variant, reason):
    """簇外断点不并入：任一段不同就不归并。"""
    breakpoints, staff_by_doc, dept_by_visit = _same_cause_batch(3)
    if variant == "dept":
        dept_by_visit["20268803"] = "骨科"
    elif variant == "staff":
        staff_by_doc["CZ-0003"] = "S-9999"
    elif variant == "shift":
        breakpoints[2] = _breakpoint("20268803", "CZ-0003", "2026-11-23 21:40:00")
    else:
        breakpoints[2] = _breakpoint(
            "20268803",
            "CZ-0003",
            "2026-11-23 09:20:00",
            node_kind="critical_value_handle",
            rule_code="R11",
        )

    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
    )

    assert len(items) == 2, f"{reason}的断点应自成一档"
    sizes = sorted(item.size for item in items)
    assert sizes == [1, 2]
    assert sum(item.size for item in items) == 3, "断点一条都不能丢"


def test_same_staff_different_shift_stays_in_two_items():
    """同一书写人、同一科室，但白班与夜班是两件事，不并。"""
    breakpoints = [
        _breakpoint("20268801", "CZ-0001", "2026-11-23 09:20:00"),
        _breakpoint("20268802", "CZ-0002", "2026-11-23 09:50:00"),
        _breakpoint("20268803", "CZ-0003", "2026-11-23 21:40:00"),
    ]
    staff_by_doc = {item.doc_id: STAFF for item in breakpoints}
    dept_by_visit = {item.visit_no: DEPT for item in breakpoints}

    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
    )

    assert len(items) == 2
    assert sorted(item.size for item in items) == [1, 2]
    windows = {item.part(3) for item in items}
    assert windows == {"2026-11-23 白班", "2026-11-23 夜班"}


# —— 共因键缺失不归并 ——


def test_missing_common_cause_key_keeps_breakpoints_separate():
    """共因键缺失不归并：保持逐条，并写明缺哪一段。"""
    breakpoints = [
        _breakpoint("20268801", "CZ-0001", "2026-11-23 09:20:00"),
        _breakpoint("20268802", "CZ-0002", "2026-11-23 09:50:00"),
    ]
    staff_by_doc = {item.doc_id: STAFF for item in breakpoints}
    # 科室没登记：键缺「责任科室」一段
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit={},
    )

    assert len(items) == 2, "键不全时必须保持逐条"
    assert all(item.size == 1 for item in items)
    assert all(item.is_grouped is False for item in items)
    for item in items:
        assert "责任科室" in item.ungrouped_reason
        assert "保持逐条不归并" in item.ungrouped_reason
        assert not item.key.is_complete


def test_missing_staff_code_keeps_breakpoints_separate():
    """书写人取不到时键不全，保持逐条。"""
    breakpoints = [
        _breakpoint("20268801", "CZ-0001", "2026-11-23 09:20:00"),
        _breakpoint("20268802", "CZ-0002", "2026-11-23 09:50:00"),
    ]
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc={},
        dept_by_visit={item.visit_no: DEPT for item in breakpoints},
    )

    assert len(items) == 2
    assert all("书写人或责任班组" in item.ungrouped_reason for item in items)


def test_team_code_is_the_fallback_of_staff_code():
    """书写人取不到时退到责任班组，责任班组能取到照样归并。"""
    breakpoints = [
        _breakpoint("20268801", "CZ-0001", "2026-11-23 09:20:00"),
        _breakpoint("20268802", "CZ-0002", "2026-11-23 09:50:00"),
    ]
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc={},
        dept_by_visit={item.visit_no: DEPT for item in breakpoints},
        team_by_visit={item.visit_no: "心内科一组" for item in breakpoints},
    )

    assert len(items) == 1
    assert items[0].size == 2
    assert items[0].part(2) == "心内科一组"


def test_window_policy_none_keeps_breakpoints_separate():
    """不切窗时时段窗口恒缺，键不全，逐条不归并。"""
    breakpoints = [
        _breakpoint("20268801", "CZ-0001", "2026-11-23 09:20:00"),
        _breakpoint("20268802", "CZ-0002", "2026-11-23 09:50:00"),
    ]
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc={item.doc_id: STAFF for item in breakpoints},
        dept_by_visit={item.visit_no: DEPT for item in breakpoints},
        window="none",
    )

    assert len(items) == 2
    assert all("时段窗口" in item.ungrouped_reason for item in items)


# —— 时段窗口 ——


def test_shift_window_spans_midnight_into_previous_night():
    """夜班跨零点：凌晨那段归前一日 20:00 起的夜班，不另起一窗。"""
    night = datetime(2026, 11, 23, 21, 30)
    after_midnight = datetime(2026, 11, 24, 2, 10)

    assert shift_window(night) == "2026-11-23 夜班"
    assert shift_window(after_midnight) == "2026-11-23 夜班", (
        "凌晨 2 点仍属前一日 20:00 起的夜班"
    )


def test_day_window_is_calendar_day():
    """按日历日切窗时，跨零点分属两天。"""
    assert day_window(datetime(2026, 11, 24, 2, 10)) == "2026-11-24"
    assert shift_window(datetime(2026, 11, 24, 2, 10)) == "2026-11-23 夜班"


def test_window_policy_day_merges_same_day_across_shifts():
    """切法换成日历日时，同日白班与夜班并作一条。"""
    breakpoints = [
        _breakpoint("20268801", "CZ-0001", "2026-11-23 09:20:00"),
        _breakpoint("20268802", "CZ-0002", "2026-11-23 21:40:00"),
    ]
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc={item.doc_id: STAFF for item in breakpoints},
        dept_by_visit={item.visit_no: DEPT for item in breakpoints},
        window=WINDOW_DAY,
    )

    assert len(items) == 1
    assert items[0].part(3) == "2026-11-23"


# —— 代表断点 ——


def test_representative_is_the_earliest_breakpoint():
    """代表断点取簇内最早发生的那条。"""
    breakpoints = [
        _breakpoint("20268801", "CZ-0001", "2026-11-23 10:00:00"),
        _breakpoint("20268802", "CZ-0002", "2026-11-23 09:20:00"),
        _breakpoint("20268803", "CZ-0003", "2026-11-23 11:00:00"),
    ]
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc={item.doc_id: STAFF for item in breakpoints},
        dept_by_visit={item.visit_no: DEPT for item in breakpoints},
    )

    assert len(items) == 1
    assert items[0].representative_breakpoint.doc_id == "CZ-0002"


def test_representative_prefers_the_strictest_clause_on_same_moment():
    """同一时刻的断点取条款最严的那条（缺环 > 时序倒挂 > 超期）。"""
    breakpoints = [
        _breakpoint(
            "20268801", "CZ-0001", "2026-11-23 09:20:00", verdict=VERDICT_INVERSION
        ),
        _breakpoint(
            "20268802", "CZ-0002", "2026-11-23 09:20:00", verdict=VERDICT_MISSING
        ),
    ]
    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc={item.doc_id: STAFF for item in breakpoints},
        dept_by_visit={item.visit_no: DEPT for item in breakpoints},
    )

    assert len(items) == 1
    assert VERDICT_SEVERITY[VERDICT_MISSING] > VERDICT_SEVERITY[VERDICT_INVERSION]
    assert items[0].representative_breakpoint.verdict == VERDICT_MISSING


# —— 与参考实现对照 ——


def test_components_match_reference_implementation():
    """连通分量划分与参考实现逐分量相等。

    参考实现用 ``scipy.sparse.csgraph.connected_components`` 取弱连通分量，
    再取规模最大的 k 个；本实现用 networkx，算法一致、库不同。生产依赖里
    不装 scipy，所以对照测试只在装了开发依赖时跑。
    """
    torch = pytest.importorskip("torch", reason="对照测试需要开发依赖 torch")
    pyg_transforms = pytest.importorskip(
        "torch_geometric.transforms",
        reason="对照测试需要开发依赖 torch-geometric",
    )
    pyg_data = pytest.importorskip(
        "torch_geometric.data", reason="对照测试需要开发依赖 torch-geometric"
    )
    scipy_sparse = pytest.importorskip(
        "scipy.sparse", reason="对照测试需要 scipy（参考实现内部使用）"
    )
    scipy_csgraph = pytest.importorskip(
        "scipy.sparse.csgraph", reason="对照测试需要 scipy（参考实现内部使用）"
    )
    import numpy as np

    breakpoints, staff_by_doc, dept_by_visit = _same_cause_batch(12)
    # 另加两个不同簇：不同科室、不同书写人。
    for index, (visit, dept, staff) in enumerate(
        [("20268890", "骨科", "S-2001"), ("20268891", "普外科", "S-2002")], start=1
    ):
        breakpoints.append(
            _breakpoint(visit, f"CZ-9{index:03d}", "2026-11-23 09:20:00")
        )
        staff_by_doc[f"CZ-9{index:03d}"] = staff
        dept_by_visit[visit] = dept

    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
    )
    keys = [
        common_cause_key(
            item,
            dept_code=dept_by_visit.get(item.visit_no, ""),
            staff_code=staff_by_doc.get(item.doc_id, ""),
        )
        for item in breakpoints
    ]
    graph = build_common_cause_graph(keys)

    edges = sorted(graph.edges())
    edge_index = torch.tensor(
        [[left for left, _ in edges], [right for _, right in edges]],
        dtype=torch.long,
    )
    data = pyg_transforms.LargestConnectedComponents(num_components=2)(
        pyg_data.Data(edge_index=edge_index, num_nodes=len(keys))
    )

    rows = [left for left, _ in edges]
    cols = [right for _, right in edges]
    adjacency = scipy_sparse.coo_matrix(
        (np.ones(len(rows)), (rows, cols)), shape=(len(keys), len(keys))
    )
    _, labels = scipy_csgraph.connected_components(adjacency, directed=False)
    reference_parts = {
        frozenset(np.where(labels == label)[0].tolist())
        for label in range(labels.max() + 1)
    }

    my_parts = {
        frozenset(members) for members in largest_connected_components(graph, None)
    }
    assert reference_parts == my_parts, "连通分量划分与参考实现不一致"

    # 参考实现保留的顶点数 = 规模最大的两个分量之和（12 + 1）
    assert data.num_nodes == 13
    assert sorted(item.size for item in items) == [1, 1, 12]


# —— 统计口径 ——


def test_cluster_stats_reports_merge_coverage():
    """统计口径分得清「已归并」与「保持逐条」。"""
    breakpoints, staff_by_doc, dept_by_visit = _same_cause_batch(12)
    # 书写人取不到 → 共因键缺一段 → 保持逐条
    staff_by_doc.pop("CZ-0012")

    items = cluster_breakpoints(
        breakpoints,
        staff_by_doc=staff_by_doc,
        dept_by_visit=dept_by_visit,
    )
    stats = cluster_stats(items)

    assert stats.breakpoints == 12
    assert stats.items == 2
    assert stats.grouped_items == 1
    assert stats.grouped_breakpoints == 11
    assert stats.single_items == 1
    assert stats.ungrouped_reasons, "键不全的原因要能上报"


# —— 端到端：真实批次清单 → 整改项 → 落盘 ——


def test_batch_sample_twelve_visits_merge_into_one_rectification_item():
    """真实形态批次清单：12 例同源缺环 → 1 条整改项 → CSV 落盘。"""
    from csqc.report.breakpoints_csv import (
        RECTIFICATION_COLUMNS,
        write_rectification_items_csv,
    )
    from csqc.report.weekly import build_batch_judgement

    sample = PROJECT_ROOT / "tests" / "samples" / "cluster_batch.xlsx"
    assert sample.exists(), "共因聚类样例批次清单缺失"

    bundle = build_batch_judgement([sample])
    judgement = bundle.judgement
    items = judgement.rectification_items

    assert len(judgement.visits) == 12
    assert len(judgement.breakpoints) == 12
    assert len(items) == 1, "12 例同源断点应归并成 1 条整改项"
    item = items[0]
    assert item.size == 12
    assert item.part(0) == "consult_opinion_treatment"
    assert item.part(1) == "心血管内科"
    assert item.part(2) == "S-1024"
    assert item.part(3) == "2026-11-23 白班"
    assert item.kind_label == "会诊意见处置记录"
    assert len(item.doc_ids) == 12

    out_path = write_rectification_items_csv(items, Path("/tmp/csqc-cluster-test.csv"))
    with out_path.open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == RECTIFICATION_COLUMNS
    assert len(rows) == 2, "1 条整改项 = 1 行"
    row = dict(zip(rows[0], rows[1]))
    assert row["断点条数"] == "12"
    assert row["归并状态"] == "已归并"
    assert row["代表条款号"] == "R6"
    assert "会诊意见处置记录" in row["制度类型"]
    assert row["责任科室"] == "心血管内科"
    # 住院号按院内脱敏规则掩码
    assert "20268801" not in row["住院号（已脱敏）"]


def test_cli_cluster_command_writes_rectification_items(tmp_path):
    """命令行：一条命令读批次清单、出整改项清单。"""
    import subprocess
    import sys

    sample = PROJECT_ROOT / "tests" / "samples" / "cluster_batch.xlsx"
    out_path = tmp_path / "rectification-items.csv"
    env = {
        "PYTHONPATH": str(PROJECT_ROOT / "src"),
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "cluster",
            "--batch",
            str(sample),
            "--out",
            str(out_path),
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert "整改项          1 项" in completed.stdout
    assert "归并覆盖        12 条断点归入 1 条整改项" in completed.stdout
    assert out_path.exists()
    with out_path.open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) == 2
