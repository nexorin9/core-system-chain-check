"""规模与性能基线：把「够快」写成可回归的阈值。

这个模块回答的问题只有一个：**这套判定内核在医院真实数据量下跑不跑得动**。

它跑的是**产品真跑的那条主路径**——归位 → 建依赖图 → 判定 → 批次级共因
归并——输入取自合成住院数据集（``tests/stress/synth/``），产出与线上同构：
同样的 :class:`~csqc.models.VisitDocEvent` 内部结构，同样的
:class:`~csqc.judge.engine.JudgeEngine`，同样的
:func:`~csqc.judge.cluster.cluster_breakpoints`。

三条纪律：

* **阈值只写一份**——:class:`Thresholds` 是唯一真源，测试与
  ``docs/performance.md`` 都从这儿取数，改一处就够；
* **压力集不回答「判得对不对」**——这里的数字只回答「够不够快」；
  判得对不对由 ``tests/gold/`` 人工金标准对拍回答（见 ``csqc.bench``），
  两件事不混；
* **数字要能复现**——机器与口径写进 :attr:`ScaleReport.machine`，不藏在
  文档脚注里；换一台机器跑，差异有据可查。
"""

from __future__ import annotations

import csv
import platform
import resource
import sys
import time
import tracemalloc
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from ..graph.builder import build_visit_graph
from ..graph.placement import PlacementEngine, place_events
from ..ingest.base import place_event
from ..ingest.normalize import normalize_visit_no, parse_event_time
from ..judge.cluster import cluster_breakpoints
from ..judge.engine import JudgeEngine, build_contexts
from ..models import Breakpoint, VisitDocEvent
from ..rules.loader import load_index
from ..rules.schema import RuleTable
from ..rules.table import load_table

#: 合成数据集默认目录（相对项目根）。
SYNTH_DIR = Path("tests/stress/synth")

#: 院内上下文字段名（与条款表 ``context_fields`` 登记的一致）。
CONTEXT_FIELDS: Tuple[str, ...] = (
    "emergency_surgery_flag",
    "consult_urgency",
    "surgery_grade",
    "critical_patient_flag",
    "night_or_emergency",
)

#: 最坏情况住院的目标顶点数（产品承诺的上界）。
WORST_CASE_VERTICES = 120

#: 共因聚类基准的目标断点数（产品承诺的量级）。
CLUSTER_BENCH_BREAKPOINTS = 500


@dataclass(frozen=True)
class Thresholds:
    """性能阈值。

    三个数写死在这里，是「够快」的**唯一**定义处。测试直接读它们做断言，
    ``docs/performance.md`` 与命令行输出也引用它们——三处不许各写一份。

    Attributes:
        single_visit_ms: 单次住院（120 顶点 / 200 边）判定耗时上限，毫秒。
        cluster_seconds: 500 条断点的批次级共因聚类耗时上限，秒。
        full_batch_seconds: 300 住院全量判定耗时上限，秒。
    """

    single_visit_ms: float = 200.0
    cluster_seconds: float = 3.0
    full_batch_seconds: float = 60.0


DEFAULT_THRESHOLDS = Thresholds()

#: 单次住院阈值（模块级常量，便于 ``from ... import`` 直接引用）。
SINGLE_VISIT_MS = DEFAULT_THRESHOLDS.single_visit_ms

#: 批次共因聚类阈值（模块级常量）。
CLUSTER_SECONDS = DEFAULT_THRESHOLDS.cluster_seconds

#: 300 住院全量判定阈值（模块级常量）。
FULL_BATCH_SECONDS = DEFAULT_THRESHOLDS.full_batch_seconds


@dataclass(frozen=True)
class VisitTiming:
    """一次住院的判定耗时。

    Attributes:
        visit_no: 住院号。
        vertices: 依赖图顶点数（含住院根节点）。
        edges: 依赖图边数（实例级时序依赖边）。
        judge_ms: 判定耗时（归位 + 建图 + 判定），毫秒。
        breakpoints: 该次住院判出的断点数。
    """

    visit_no: str
    vertices: int
    edges: int
    judge_ms: float
    breakpoints: int


@dataclass(frozen=True)
class ScaleReport:
    """一次规模基准的完整结果。

    Attributes:
        dataset: 数据规模统计（住院 / 事件 / 各类视图行数等）。
        visits: 每次住院的耗时明细。
        total_seconds: 全量判定总耗时（秒）。
        avg_visit_ms: 单住院平均耗时（毫秒）。
        p95_visit_ms: 单住院 P95 耗时（毫秒）。
        max_visit_ms: 单住院最大耗时（毫秒）。
        worst_case: 最坏情况住院（120 顶点 / 200 边）的耗时明细。
        cluster_seconds: 批次级共因聚类耗时（秒）。
        cluster_breakpoints: 参与聚类的断点数。
        cluster_items: 归并出的整改项数。
        peak_python_mb: Python 堆峰值（tracemalloc，MB）。
        peak_rss_mb: 进程常驻内存峰值（MB）。
        machine: 机器与运行环境（用于复现对照）。
        thresholds: 本次对照的阈值。
    """

    dataset: Mapping[str, int]
    visits: Tuple[VisitTiming, ...]
    total_seconds: float
    avg_visit_ms: float
    p95_visit_ms: float
    max_visit_ms: float
    worst_case: VisitTiming
    cluster_seconds: float
    cluster_breakpoints: int
    cluster_items: int
    peak_python_mb: float
    peak_rss_mb: float
    machine: Mapping[str, str]
    thresholds: Thresholds = DEFAULT_THRESHOLDS

    def passes(self) -> Dict[str, bool]:
        """三条阈值逐条判定。

        Returns:
            阈值名 → 是否达标。
        """
        return {
            "single_visit": self.worst_case.judge_ms < self.thresholds.single_visit_ms,
            "cluster": self.cluster_seconds < self.thresholds.cluster_seconds,
            "full_batch": self.total_seconds < self.thresholds.full_batch_seconds,
        }

    def failures(self) -> List[str]:
        """未达标的阈值，写成人能直接照着排查的话。

        Returns:
            未达标说明列表；全达标时为空列表。
        """
        problems: List[str] = []
        if not self.passes()["single_visit"]:
            problems.append(
                f"单次住院 {self.worst_case.vertices} 顶点判定耗时 "
                f"{self.worst_case.judge_ms:.1f}ms，超过阈值 "
                f"{self.thresholds.single_visit_ms:.0f}ms"
            )
        if not self.passes()["cluster"]:
            problems.append(
                f"{self.cluster_breakpoints} 条断点的共因聚类耗时 "
                f"{self.cluster_seconds:.2f}s，超过阈值 "
                f"{self.thresholds.cluster_seconds:.0f}s"
            )
        if not self.passes()["full_batch"]:
            problems.append(
                f"{self.dataset.get('住院', 0)} 住院全量判定耗时 "
                f"{self.total_seconds:.2f}s，超过阈值 "
                f"{self.thresholds.full_batch_seconds:.0f}s"
            )
        return problems

    def as_rows(self) -> List[Tuple[str, str]]:
        """转成打印用的 ``(项目, 数值)`` 行。

        Returns:
            两列元组列表。
        """
        rows: List[Tuple[str, str]] = []
        rows.append(("数据规模", " / ".join(f"{k} {v}" for k, v in self.dataset.items())))
        rows.append(("住院数", str(self.dataset.get("住院", 0))))
        rows.append(("全量判定总耗时", f"{self.total_seconds:.2f} s"))
        rows.append(("单住院平均耗时", f"{self.avg_visit_ms:.1f} ms"))
        rows.append(("单住院 P95 耗时", f"{self.p95_visit_ms:.1f} ms"))
        rows.append(("单住院最大耗时", f"{self.max_visit_ms:.1f} ms"))
        rows.append(
            (
                "最坏情况住院",
                f"{self.worst_case.vertices} 顶点 / {self.worst_case.edges} 边 / "
                f"{self.worst_case.judge_ms:.1f} ms",
            )
        )
        rows.append(
            (
                "共因聚类",
                f"{self.cluster_breakpoints} 条断点 → {self.cluster_items} 条整改项 / "
                f"{self.cluster_seconds:.3f} s",
            )
        )
        rows.append(("Python 堆峰值", f"{self.peak_python_mb:.1f} MB"))
        rows.append(("进程内存峰值", f"{self.peak_rss_mb:.1f} MB"))
        rows.append(
            (
                "阈值判定",
                " / ".join(
                    f"{name} {'达标' if ok else '未达标'}"
                    for name, ok in self.passes().items()
                ),
            )
        )
        rows.append(("运行环境", self.machine.get("summary", "")))
        return rows


# ---------------------------------------------------------------------------
# 数据集装载
# ---------------------------------------------------------------------------


def _read_csv(path: Path) -> List[Dict[str, str]]:
    """读一个 CSV 成字典列表（UTF-8，带 BOM 也认）。"""
    if not path.exists():
        raise FileNotFoundError(f"合成数据集缺文件：{path}")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_synth_visit_context(synth_dir: Path = SYNTH_DIR) -> Dict[str, Dict[str, str]]:
    """读住院维度表，返回 ``住院号 → 院内上下文字段``。

    除了条款表登记的五个上下文字段，还带上住院起止日期（``in_date`` /
    ``out_date``）——查房频次条款（R7 / R8）按住院日切窗，没有住院日就判不了，
    少了这两个字段，频次算子会整条走拒判分支，量出来的耗时就不是真实工作量。

    Args:
        synth_dir: 合成数据集目录。

    Returns:
        住院号 → 上下文字典（键为 :data:`CONTEXT_FIELDS` 里的字段名，
        外加 ``in_date`` / ``out_date``）。
    """
    contexts: Dict[str, Dict[str, str]] = {}
    for row in _read_csv(Path(synth_dir) / "visits.csv"):
        visit_no = normalize_visit_no(row.get("visit_no", ""))
        if not visit_no:
            continue
        context = {
            field_name: str(row.get(field_name, "") or "").strip()
            for field_name in CONTEXT_FIELDS
        }
        in_time = parse_event_time(row.get("in_time", ""))
        out_time = parse_event_time(row.get("out_time", ""))
        context["in_date"] = in_time.strftime("%Y-%m-%d") if in_time else ""
        context["out_date"] = out_time.strftime("%Y-%m-%d") if out_time else ""
        contexts[visit_no] = context
    return contexts


def load_synth_visit_depts(synth_dir: Path = SYNTH_DIR) -> Dict[str, str]:
    """读住院维度表，返回 ``住院号 → 科室``。"""
    depts: Dict[str, str] = {}
    for row in _read_csv(Path(synth_dir) / "visits.csv"):
        visit_no = normalize_visit_no(row.get("visit_no", ""))
        if visit_no:
            depts[visit_no] = str(row.get("dept_code", "") or "").strip()
    return depts


def load_synth_events(
    synth_dir: Path = SYNTH_DIR,
    table: Optional[RuleTable] = None,
) -> Tuple[List[VisitDocEvent], Dict[str, int]]:
    """把合成数据集读成产品内部结构。

    走的是**HIS 只读视图那条路**（``v_ip_doc`` / ``v_ip_order`` /
    ``v_lab_critical_result``），不是批次投递那条路——同一批数据从视图取，
    事件来源指针也按视图写，跨来源去重逻辑走的是线上同一段代码。

    Args:
        synth_dir: 合成数据集目录。
        table: 条款表；缺省按默认路径读。

    Returns:
        ``(事件列表, 规模统计)``。统计里带各视图的行数与归不上位的条数——
        归不上位不是「丢掉」，是要报出来的数。
    """
    synth_dir = Path(synth_dir)
    if table is None:
        table = load_table()

    events: List[VisitDocEvent] = []
    stats: Dict[str, int] = {
        "doc_rows": 0,
        "order_rows": 0,
        "critical_rows": 0,
        "unplaced_docs": 0,
        "unplaced_orders": 0,
        "missing_time": 0,
    }

    # —— v_ip_doc ——
    for row in _read_csv(synth_dir / "doc_events.csv"):
        stats["doc_rows"] += 1
        doc_id = str(row.get("doc_id", "") or "").strip()
        visit_no = normalize_visit_no(row.get("visit_no", ""))
        moment = parse_event_time(row.get("doc_time", ""))
        if not doc_id or not visit_no or moment is None:
            stats["missing_time"] += 1
            continue
        node_kind, _basis = place_event(
            table,
            template_code=str(row.get("template_code", "") or ""),
            doc_type=str(row.get("doc_type", "") or ""),
        )
        if node_kind is None:
            stats["unplaced_docs"] += 1
            continue
        events.append(
            VisitDocEvent(
                visit_no=visit_no,
                doc_id=doc_id,
                node_kind=node_kind,
                event_time=moment,
                staff_code=str(row.get("staff_code", "") or "").strip(),
                template_code=str(row.get("template_code", "") or "").strip(),
                amend_flag=str(row.get("amend_flag", "") or "").strip() in ("1", "true"),
                source_ref=f"db_view:v_ip_doc#{doc_id}",
            )
        )

    # —— v_ip_order ——
    for row in _read_csv(synth_dir / "orders.csv"):
        stats["order_rows"] += 1
        order_no = str(row.get("order_no", "") or "").strip()
        visit_no = normalize_visit_no(row.get("visit_no", ""))
        moment = parse_event_time(row.get("order_time", ""))
        if not order_no or not visit_no or moment is None:
            stats["missing_time"] += 1
            continue
        node_kind, _basis = place_event(table, doc_type=str(row.get("order_type", "") or ""))
        if node_kind is None:
            stats["unplaced_orders"] += 1
            continue
        events.append(
            VisitDocEvent(
                visit_no=visit_no,
                doc_id=order_no,
                node_kind=node_kind,
                event_time=moment,
                staff_code=str(row.get("surgeon_code", "") or "").strip(),
                template_code="",
                amend_flag=False,
                source_ref=f"db_view:v_ip_order#{order_no}",
            )
        )

    # —— v_lab_critical_result（一行拆三条事件：报出 / 接收 / 处置）——
    for row in _read_csv(synth_dir / "critical_results.csv"):
        stats["critical_rows"] += 1
        lab_id = str(row.get("lab_result_id", "") or "").strip()
        visit_no = normalize_visit_no(row.get("visit_no", ""))
        if not lab_id or not visit_no:
            stats["missing_time"] += 1
            continue
        for suffix, node_kind, column, staff in (
            ("report", "critical_value_report", "report_time", "check_staff"),
            ("receive", "critical_value_receive", "receive_time", "receive_staff"),
            ("handle", "critical_value_handle", "handle_time", ""),
        ):
            moment = parse_event_time(row.get(column, ""))
            if moment is None:
                stats["missing_time"] += 1
                continue
            events.append(
                VisitDocEvent(
                    visit_no=visit_no,
                    doc_id=f"{lab_id}-{suffix}",
                    node_kind=node_kind,
                    event_time=moment,
                    staff_code=str(row.get(staff, "") or "").strip(),
                    template_code="",
                    amend_flag=False,
                    source_ref=f"db_view:v_lab_critical_result#{lab_id}#{suffix}",
                )
            )

    stats["events"] = len(events)
    stats["visits"] = len({event.visit_no for event in events})
    return events, stats


# ---------------------------------------------------------------------------
# 判定主路径
# ---------------------------------------------------------------------------


def build_bench_contexts(
    events: Sequence[VisitDocEvent],
    table: RuleTable,
    *,
    raw_contexts: Optional[Mapping[str, Mapping[str, str]]] = None,
    visit_depts: Optional[Mapping[str, str]] = None,
):
    """把事件组装成判定上下文（与常驻服务同一条路）。

    Args:
        events: 事件序列。
        table: 条款表。
        raw_contexts: 住院号 → 院内上下文字段。
        visit_depts: 住院号 → 科室。

    Returns:
        判定上下文列表（按住院号排序）。
    """
    engine = PlacementEngine(table=table)
    placements = place_events(
        events, table, engine=engine, visit_depts=visit_depts or {}
    )
    placements_by_visit: Dict[str, Dict[str, object]] = {}
    for event in events:
        placements_by_visit.setdefault(event.visit_no, {})[event.doc_id] = placements.get(
            event.doc_id
        )
    return build_contexts(
        events,
        dept_codes=visit_depts or {},
        raw_contexts=raw_contexts or {},
        placements=placements_by_visit,
    )


def _graph_size(table: RuleTable, context) -> Tuple[int, int]:
    """量一张住院依赖图的顶点数与边数。"""
    graph = build_visit_graph(table, context.events, visit_no=context.visit_no)
    return graph.num_nodes, graph.num_edges


def _worst_case_visit(
    events: Sequence[VisitDocEvent],
    table: RuleTable,
    *,
    target_vertices: int = WORST_CASE_VERTICES,
) -> List[VisitDocEvent]:
    """造一次**顶点数达到承诺上界**的住院。

    做法：取事件最多的那次住院作底稿，按它自己的事件**重复铺满**到
    ``target_vertices`` 个顶点。复制件保留真实的时间、书写人与制度节点
    类型，只换文书号（保证同一次住院内文书号唯一）——所以所有事件都落在
    同一次住院的住院期内，查房频次这类按住院日切窗的条款仍然做满工。

    这不是伪造数据，是把真实住院的事件**复制到承诺的规模上界**再量一次
    判定耗时；量的是「够不够快」，与「合不合规」无关。

    Args:
        events: 全部事件。
        table: 条款表。
        target_vertices: 目标顶点数（含住院根节点，故事件数取 ``目标 - 1``）。

    Returns:
        拼出来的那次住院的事件列表。
    """
    by_visit: Dict[str, List[VisitDocEvent]] = {}
    for event in events:
        by_visit.setdefault(event.visit_no, []).append(event)
    if not by_visit:
        return []

    host_no = max(by_visit, key=lambda key: len(by_visit[key]))
    host = list(by_visit[host_no])
    need = target_vertices - 1 - len(host)
    if need <= 0:
        return host

    index = 0
    while need > 0:
        origin = host[index % len(host)]
        host.append(
            VisitDocEvent(
                visit_no=host_no,
                doc_id=f"SCALE-{len(host) + 1:05d}",
                node_kind=origin.node_kind,
                event_time=origin.event_time,
                staff_code=origin.staff_code,
                template_code=origin.template_code,
                amend_flag=origin.amend_flag,
                source_ref=origin.source_ref,
            )
        )
        need -= 1
        index += 1
    return host


def _cluster_bench(
    breakpoints: Sequence[Breakpoint],
    contexts: Sequence,
    table: RuleTable,
    *,
    target: int = CLUSTER_BENCH_BREAKPOINTS,
) -> Tuple[float, int, int]:
    """量批次级共因聚类的耗时。

    真实一批（300 住院）只判出百来条断点，离「500 条」还差得远。为了把
    聚类压到承诺的量级上量，**按真实断点的共因身份复制**到 ``target`` 条：
    复制件保留原来的制度节点、科室、书写人与发生时刻（也就是保留共因键），
    只换住院号与文书号，并同步登记书写人与科室映射——这样复制出来的断点
    与原件**会归并成同一条整改项**，量到的是聚类算法在真实共因密度下的耗时，
    而不是 500 条各自分开的平凡情形。

    底稿只取**共因键完整**的断点（书写人 / 责任班组查得到）：查房频次这类
    断点挂在「某一天」上而不是某份文书上，本身就没有单一书写人，共因键缺
    段，按设计是不归并的——拿它们当底稿量出来的仍是平凡情形。

    Args:
        breakpoints: 真实断点。
        contexts: 判定上下文（提供书写人 / 科室 / 班组）。
        table: 条款表（节点中文名）。
        target: 目标断点数。

    Returns:
        ``(耗时秒, 参与聚类的断点数, 归并出的整改项数)``。
    """
    items = list(breakpoints)
    if not items:
        return 0.0, 0, 0

    staff_by_visit_doc: Dict[Tuple[str, str], str] = {}
    dept_by_visit: Dict[str, str] = {}
    team_by_visit: Dict[str, str] = {}
    for context in contexts:
        dept_by_visit[context.visit_no] = context.dept_code
        team_by_visit[context.visit_no] = context.context_values.get("team_code", "")
        for event in context.events:
            if event.staff_code:
                staff_by_visit_doc.setdefault(
                    (context.visit_no, event.doc_id), event.staff_code
                )

    mergeable = [
        item
        for item in items
        if staff_by_visit_doc.get((item.visit_no, item.doc_id))
        or team_by_visit.get(item.visit_no)
    ]
    base = mergeable or items

    if len(items) < target:
        extended = list(items)
        index = 0
        while len(extended) < target:
            origin = base[index % len(base)]
            round_no = index // len(base) + 1
            clone = replace(
                origin,
                visit_no=f"{origin.visit_no}-S{round_no}",
                doc_id=f"{origin.doc_id}-S{round_no}",
            )
            staff_by_visit_doc[(clone.visit_no, clone.doc_id)] = staff_by_visit_doc.get(
                (origin.visit_no, origin.doc_id), ""
            )
            dept_by_visit.setdefault(clone.visit_no, dept_by_visit.get(origin.visit_no, ""))
            extended.append(clone)
            index += 1
        items = extended

    node_labels = {kind: node.label for kind, node in table.nodes.items()}
    started = time.perf_counter()
    rectification = cluster_breakpoints(
        items,
        staff_by_visit_doc=staff_by_visit_doc,
        dept_by_visit=dept_by_visit,
        team_by_visit=team_by_visit,
        node_labels=node_labels,
    )
    elapsed = time.perf_counter() - started
    return elapsed, len(items), len(rectification)


def _machine_info() -> Dict[str, str]:
    """机器与运行环境信息（写进报告，便于换机器时对照）。"""
    info = {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor() or "（未提供）",
        "python": sys.version.split()[0],
    }
    info["summary"] = (
        f"{info['platform']} / {info['machine']} / Python {info['python']}"
    )
    return info


def _peak_rss_mb() -> float:
    """进程常驻内存峰值（MB）。

    macOS 上 ``ru_maxrss`` 单位是字节，Linux 上是 KB，这里按平台折算。
    """
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return raw / (1024 * 1024)
    return raw / 1024


def measure_scale(
    synth_dir: Path = SYNTH_DIR,
    *,
    table: Optional[RuleTable] = None,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> ScaleReport:
    """跑一次规模基准，出一份可回归的结果。

    Args:
        synth_dir: 合成数据集目录。
        table: 条款表；缺省按默认路径读。
        thresholds: 阈值。

    Returns:
        :class:`ScaleReport`。
    """
    synth_dir = Path(synth_dir)
    if table is None:
        table = load_table()

    events, stats = load_synth_events(synth_dir, table)
    raw_contexts = load_synth_visit_context(synth_dir)
    visit_depts = load_synth_visit_depts(synth_dir)
    contexts = build_bench_contexts(
        events, table, raw_contexts=raw_contexts, visit_depts=visit_depts
    )

    index = load_index()
    engine = JudgeEngine(table, index=index)

    # —— 全量判定（含归位与建图，计时覆盖真跑的那条路）——
    # 计时**不**在 tracemalloc 下做：tracemalloc 会给每次内存分配加锁，
    # 实测让整批判定慢了约 3 倍，量出来的数就不是线上真实耗时了。
    # 峰值内存另跑一遍量，两件事分开测、分开报。
    started = time.perf_counter()
    batch = engine.judge_batch(contexts)
    total_seconds = time.perf_counter() - started

    tracemalloc.start()
    engine.judge_batch(contexts)
    _current, peak_python = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # —— 每次住院的耗时明细 ——
    timings: List[VisitTiming] = []
    for context, judgement in zip(contexts, batch.visits):
        vertices, edges = _graph_size(table, context)
        visit_started = time.perf_counter()
        engine.judge_visit(context)
        judge_ms = (time.perf_counter() - visit_started) * 1000
        timings.append(
            VisitTiming(
                visit_no=context.visit_no,
                vertices=vertices,
                edges=edges,
                judge_ms=judge_ms,
                breakpoints=len(judgement.breakpoints),
            )
        )

    # —— 最坏情况：120 顶点的住院 ——
    worst_events = _worst_case_visit(events, table)
    worst_visit_no = _worst_visit_no(worst_events)
    worst_contexts = build_bench_contexts(
        worst_events,
        table,
        raw_contexts={worst_visit_no: raw_contexts.get(worst_visit_no, {})},
        visit_depts={worst_visit_no: visit_depts.get(worst_visit_no, "")},
    )
    worst_context = worst_contexts[0]
    worst_vertices, worst_edges = _graph_size(table, worst_context)
    worst_started = time.perf_counter()
    engine.judge_visit(worst_context)
    worst_ms = (time.perf_counter() - worst_started) * 1000
    worst_case = VisitTiming(
        visit_no=worst_context.visit_no,
        vertices=worst_vertices,
        edges=worst_edges,
        judge_ms=worst_ms,
        breakpoints=0,
    )

    # —— 批次级共因聚类 ——
    cluster_seconds, cluster_count, cluster_items = _cluster_bench(
        batch.breakpoints, contexts, table
    )

    durations = sorted(item.judge_ms for item in timings)
    p95_index = min(len(durations) - 1, int(round(0.95 * (len(durations) - 1))))
    dataset = {
        "住院": stats.get("visits", 0),
        "事件": stats.get("events", 0),
        "文书行": stats.get("doc_rows", 0),
        "医嘱行": stats.get("order_rows", 0),
        "危急值行": stats.get("critical_rows", 0),
        "归不上位文书": stats.get("unplaced_docs", 0),
        "归不上位医嘱": stats.get("unplaced_orders", 0),
        "断点": len(batch.breakpoints),
        "待人工判定": batch.reject_count,
    }

    return ScaleReport(
        dataset=dataset,
        visits=tuple(timings),
        total_seconds=total_seconds,
        avg_visit_ms=(sum(durations) / len(durations)) if durations else 0.0,
        p95_visit_ms=durations[p95_index] if durations else 0.0,
        max_visit_ms=durations[-1] if durations else 0.0,
        worst_case=worst_case,
        cluster_seconds=cluster_seconds,
        cluster_breakpoints=cluster_count,
        cluster_items=cluster_items,
        peak_python_mb=peak_python / (1024 * 1024),
        peak_rss_mb=_peak_rss_mb(),
        machine=_machine_info(),
        thresholds=thresholds,
    )


def _worst_visit_no(events: Sequence[VisitDocEvent]) -> str:
    """取拼出来的最坏情况住院的住院号。"""
    return events[0].visit_no if events else ""


__all__ = [
    "CLUSTER_BENCH_BREAKPOINTS",
    "CLUSTER_SECONDS",
    "CONTEXT_FIELDS",
    "DEFAULT_THRESHOLDS",
    "FULL_BATCH_SECONDS",
    "SINGLE_VISIT_MS",
    "SYNTH_DIR",
    "ScaleReport",
    "Thresholds",
    "VisitTiming",
    "WORST_CASE_VERTICES",
    "build_bench_contexts",
    "load_synth_events",
    "load_synth_visit_context",
    "load_synth_visit_depts",
    "measure_scale",
]
