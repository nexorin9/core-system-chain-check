"""命令行入口。

竖切路径（一条命令跑通「真实形态输入 → 带依据的判定 → 落盘产物」）：

.. code-block:: bash

    python -m csqc.cli judge --batch tests/samples/batch_sample.xlsx --out out/breakpoints.csv

``judge`` 子命令读批次清单、按条款表判定、把断点清单写到 ``--out``。

``rules`` 子命令打印条款表里每条可判定条款的条款号与依据文件路径，以及
「判不了」清单及其原因——质控科接手时先看这一屏。

``weekly`` 子命令导出《核心制度执行链核查表》——每周进等级评审与内部自查
材料的那份产物：

.. code-block:: bash

    python -m csqc.cli weekly --batch tests/samples/batch_sample.xlsx --out-dir out/
    python -m csqc.cli weekly --db data/csqc.db --out-dir out/

核查表把「系统没判出来」（待人工判定 / 判不了 / 本次不判）与「系统判为
不违规」分得开，住院号按院内脱敏规则掩码。

``pack`` 子命令把核查表连同**依据**打成一个 zip——等级评审材料包：

.. code-block:: bash

    python -m csqc.cli pack --batch tests/samples/batch_sample.xlsx --out-dir out/
    python -m csqc.cli pack --db data/csqc.db --out-dir out/

包里带齐核查表、断点清单、条款表版本快照、每条断点的判定回放与审计摘要，
按「周次 + 出具科室」命名；回放有两种口径（按当时留痕回放 / 同版重算核对），
材料清单里写明用的是哪一种。

``cluster`` 子命令把断点按**共因**归并成整改项——同一批次里 12 条同源断点
在这里是 1 行，质控员按这一行确认、按这一行开单：

.. code-block:: bash

    python -m csqc.cli cluster --batch tests/samples/cluster_batch.xlsx \\
        --out out/rectification-items.csv

``replay`` 子命令**回放**一次判定：按当时的条款表版本与当时的判定输入重跑，
逐条比对历史留痕。等级评审现场被问「你凭什么说它违规」，这一条命令就是答案：

.. code-block:: bash

    python -m csqc.cli replay --visit 123456 --version 2026.12.01 \\
        --db data/csqc.db

``bench`` 子命令**拿金标准对拍**：把人工标注的 60 例逐条跑一遍判定内核，
给出 precision / recall / 拒判率三个数与混淆矩阵、误判清单、拒判清单：

.. code-block:: bash

    python -m csqc.cli bench --out reports/gold-matrix.csv

``doctor`` 子命令是**启动自检**：信息科把服务拷到院内网机器上之后第一条跑
的就是它——配置、本地库、条款表、适配器、运行目录、监听端口逐项过一遍，
缺哪一项、在哪里补，一次说清：

.. code-block:: bash

    python -m csqc.cli doctor
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from .bench import run_baseline, run_bench
from .ingest.file_drop import BatchIntegrity, IngestStats, read_batch_xlsx
from .judge.cluster import cluster_stats
from .judge.inversion import judge_partial_order
from .models import VisitDocEvent
from .perf.scale import measure_scale
from .replay import REPLAY_MATCHED, ReplayError, replay_from_db
from .report.breakpoints_csv import write_breakpoints_csv, write_rectification_items_csv
from .report.pack import DEFAULT_ISSUER, build_review_pack
from .report.weekly import build_batch_judgement, export_weekly_check_table
from .rules.schema import OPERATOR_LABELS, TIME_FIELD_LABELS
from .rules.loader import load_index
from .rules.table import RuleTable, load_table


def _collect_events(
    batch_paths: Sequence[Path], table: RuleTable
) -> tuple:
    """读所有批次文件，合并事件与统计。"""
    events: List[VisitDocEvent] = []
    stats = IngestStats()
    integrity = BatchIntegrity()
    for path in batch_paths:
        result = read_batch_xlsx(path, table)
        events.extend(result.events)
        stats.files += 1
        stats.rows_read += result.stats.rows_read
        stats.dirty_rows += result.stats.dirty_rows
        stats.missing_time += result.stats.missing_time
        stats.unknown_event_types += result.stats.unknown_event_types
        stats.merged_fill_cells += result.stats.merged_fill_cells
        stats.trailing_empty_columns += result.stats.trailing_empty_columns
        stats.duplicate_events += result.stats.duplicate_events
        stats.skipped_rows.extend(result.stats.skipped_rows)
        integrity.missing_visits.extend(result.integrity.missing_visits)
        integrity.extra_visits.extend(result.integrity.extra_visits)
        integrity.duplicate_visits.extend(result.integrity.duplicate_visits)
        integrity.notes.extend(result.integrity.notes)
    return events, stats, integrity


def cmd_judge(args: argparse.Namespace) -> int:
    """执行一次批次判定。"""
    batch_paths = [Path(p) for p in args.batch]
    missing = [p for p in batch_paths if not p.exists()]
    if missing:
        print(
            "批次清单不存在：" + "、".join(str(p) for p in missing),
            file=sys.stderr,
        )
        return 2

    try:
        table = load_table(Path(args.rules) if args.rules else None)
    except (FileNotFoundError, ValueError) as error:
        print(f"条款表读取失败：{error}", file=sys.stderr)
        return 2

    try:
        events, stats, integrity = _collect_events(batch_paths, table)
    except (FileNotFoundError, ValueError) as error:
        print(f"批次清单读取失败：{error}", file=sys.stderr)
        return 2

    result = judge_partial_order(events, table)
    out_path = write_breakpoints_csv(result.breakpoints, Path(args.out))

    print(f"条款表版本      {table.version}")
    print(
        f"批次文件        {stats.files} 个 / 有效事件 {stats.rows_read} 条 / "
        f"脏行 {stats.dirty_rows} 行 / 非制度事件 {stats.unknown_event_types} 条"
    )
    print(
        f"脏数据处理      合并单元格补齐 {stats.merged_fill_cells} 格 / "
        f"尾随空列剔除 {stats.trailing_empty_columns} 列 / "
        f"时间缺失 {stats.missing_time} 条 / 重复事件 {stats.duplicate_events} 条"
    )
    print(
        f"判定结果        断点 {len(result.breakpoints)} 条 / 合规 {result.compliant} 例 / "
        f"未判定 {result.undecided_count} 例 / 补记标记 {result.amended_count} 例"
    )
    print(f"清单完整性      {integrity.summary()}")
    if not integrity.ok:
        print(
            "  注意：批次清单完整性核对不通过，缺号 / 多号 / 跨批次重复已列出，"
            "请质控科核对导出范围后再采信本批结论",
            file=sys.stderr,
        )
    for note in result.undecided:
        print(f"  未判定：{note}")
    for note in result.amended:
        print(f"  补记：{note}")
    for note in sorted(set(result.skipped_rules)):
        print(f"  本批不覆盖：{note}")
    print(f"产物            {out_path}（{len(result.breakpoints)} 行断点）")
    return 0


def _print_version_index(rules_path: Path | None) -> None:
    """打印条款表版本索引：有几版、各自什么时候生效、这一版改了什么。"""
    try:
        index = load_index(rules_path)
    except (FileNotFoundError, ValueError):
        return
    if index is None:
        return
    print(f"版本索引        当前版本 {index.current_version}（按事件发生时间选版本）")
    for version in index.versions:
        end = version.effective_to or "今"
        print(
            f"  {version.version:<12} {version.effective_from} → {end}"
            f"  {version.path.name}"
        )


def cmd_rules(args: argparse.Namespace) -> int:
    """打印条款表：每条可判定条款的条款号与依据文件路径，以及「判不了」清单。"""
    try:
        table = load_table(Path(args.rules) if args.rules else None)
    except (FileNotFoundError, ValueError) as error:
        print(f"条款表读取失败：{error}", file=sys.stderr)
        return 2

    print(f"条款表版本      {table.version}")
    _print_version_index(Path(args.rules) if args.rules else None)
    print(
        f"依据            {table.basis.get('title', '（未声明）')}"
        f"（{table.basis.get('doc_number', '文号未声明')}）"
    )
    print(f"依据文件        {table.basis.get('source_file', '（未声明）')}")
    print(f"可判定条款      {len(table.rules)} 条 / 判不了 {len(table.undecidable)} 条")

    print("\n可判定条款：")
    source_file = table.basis.get("source_file", "（未声明）")
    for rule in table.rules:
        operator_label = OPERATOR_LABELS.get(rule.operator, rule.operator)
        if rule.edges:
            chain = "；".join(
                f"{edge.left_node_kind} → {edge.right_node_kind}"
                f"（{edge.relation}）"
                for edge in rule.edges
            )
        else:
            chain = f"统计节点 {rule.params.get('count_node_kind') or rule.params.get('source_node_kind') or '（见参数）'}"
        print(f"  {rule.rule_code:<4} {rule.clause:<28} {operator_label:<8} {chain}")
        print(f"       标题：{rule.title}")
        print(f"       依据文件：{source_file}")
        print(f"       原文：{rule.clause_quote}")
        for edge in rule.edges:
            spec = edge.comparable_when
            print(
                f"       比对口径：{edge.left_node_kind} 用 "
                f"{edge.left_time_field}（{TIME_FIELD_LABELS.get(edge.left_time_field, edge.left_time_field)}）"
                f" 对 {edge.right_node_kind} 用 "
                f"{edge.right_time_field}（{TIME_FIELD_LABELS.get(edge.right_time_field, edge.right_time_field)}）"
                f"；锚定 {spec.anchor}"
                f"、{'同族' if spec.same_semantic_group else '可跨族'}"
                f"、{'要求到分钟' if spec.require_minute_precision else '不要求到分钟'}"
            )
            if spec.note:
                print(f"       可比性说明：{spec.note}")
        for branch in rule.trigger_branches:
            limit = (
                f"，本支时限 {branch.max_minutes} 分钟"
                if branch.max_minutes
                else ""
            )
            requires = (
                f"，需 {'、'.join(branch.require_node_kinds)} 记录"
                if branch.require_node_kinds
                else ""
            )
            print(f"       触发分支：{branch.describe()}{limit}{requires}")
        exempt = rule.params.get("exempt_when")
        if isinstance(exempt, dict) and exempt.get("field"):
            print(
                f"       豁免条件：{exempt['field']}"
                f"={exempt.get('equals', '为真')} 时本条不适用"
            )
        if rule.condition_group:
            siblings = table.rules_in_condition_group(rule.condition_group)
            print(
                f"       条件组：{rule.condition_group}"
                f"（同组 {'、'.join(siblings)} 共用该条件字段，缺一次整组只登记一条）"
            )

    if table.undecidable:
        print("\n判不了清单（官方未给量化界，产品只标记不判违规）：")
        for item in table.undecidable:
            print(f"  {item.rule_code:<4} {item.clause:<28} {item.title}")
            print(f"       依据文件：{source_file}")
            print(f"       原文：{item.clause_quote or '（全文无对应表述）'}")
            print(f"       原因：{item.reason}")
            print(f"       处理：{item.product_behavior}")
    return 0


def cmd_weekly(args: argparse.Namespace) -> int:
    """导出《核心制度执行链核查表》。

    核查表是每周进等级评审与内部自查材料的那份产物：断点逐条带条款号与
    证据文书，**系统没判出来**（待人工判定 / 判不了 / 本次不判）与**系统判为
    不违规**分得开，住院号按院内脱敏规则掩码。
    """
    batch_paths = [Path(p) for p in (args.batch or [])]
    missing = [path for path in batch_paths if not path.exists()]
    if missing:
        print(
            "批次清单不存在：" + "、".join(str(path) for path in missing),
            file=sys.stderr,
        )
        return 2

    db_path = Path(args.db) if args.db else None
    if bool(batch_paths) == bool(db_path):
        print(
            "核查表导出需要且只需要一个输入（二选一）：--batch（批次清单）"
            "或 --db（常驻服务库）",
            file=sys.stderr,
        )
        return 2

    if db_path is not None and not db_path.exists():
        print(f"常驻服务库不存在：{db_path}", file=sys.stderr)
        return 2

    try:
        table = load_table(Path(args.rules) if args.rules else None)
        index = load_index(Path(args.rules) if args.rules else None)
    except (FileNotFoundError, ValueError) as error:
        print(f"条款表读取失败：{error}", file=sys.stderr)
        return 2

    try:
        export = export_weekly_check_table(
            batch_paths=batch_paths,
            db_path=db_path,
            out_dir=Path(args.out_dir),
            table=table,
            index=index,
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"核查表导出失败：{error}", file=sys.stderr)
        return 2

    stats = export.stats
    print(f"条款表版本      {table.version}")
    print(
        f"依据            {table.basis.get('title', '（未声明）')}"
        f"（{table.basis.get('doc_number', '文号未声明')}）"
    )
    print(
        f"统计口径        住院 {stats.visits} 例 / 断点 {stats.breakpoints} 条 / "
        f"合规 {stats.compliant} 例 / 待人工判定 {stats.rejected} 条 / "
        f"判不了 {_count_text(stats.undecidable)} 条 / "
        f"补记标记 {_count_text(stats.amended)} 条 / "
        f"本次不判说明 {_count_text(stats.not_judged)} 条"
    )
    print("脱敏规则        住院号保留前 4 位，其余等长掩码；材料不含姓名与身份证")
    print(
        f"产物            {export.table_path}"
        f"（断点 {export.rows} 行 / 待人工判定 {export.pending} 行 / "
        f"补记与判不了 {export.markings} 行）"
    )
    print(f"                {export.breakpoints_path}（断点清单 {export.rows} 行）")
    return 0


def _count_text(value) -> str:
    """条数取值的显示形态；取不到写「未单列」。"""
    return "未单列" if value is None else str(value)


def cmd_pack(args: argparse.Namespace) -> int:
    """导出等级评审材料包。

    材料包 = 核查表 + 条款表版本快照 + 每条断点的判定回放 + 审计摘要，
    打成一个 zip，按「周次 + 出具科室」命名，直接交等级评审。
    """
    batch_paths = [Path(p) for p in (args.batch or [])]
    missing = [path for path in batch_paths if not path.exists()]
    if missing:
        print(
            "批次清单不存在：" + "、".join(str(path) for path in missing),
            file=sys.stderr,
        )
        return 2

    db_path = Path(args.db) if args.db else None
    if bool(batch_paths) == bool(db_path):
        print(
            "材料包导出需要且只需要一个输入（二选一）：--batch（批次清单）"
            "或 --db（常驻服务库）",
            file=sys.stderr,
        )
        return 2

    if db_path is not None and not db_path.exists():
        print(f"常驻服务库不存在：{db_path}", file=sys.stderr)
        return 2

    try:
        table = load_table(Path(args.rules) if args.rules else None)
        index = load_index(Path(args.rules) if args.rules else None)
    except (FileNotFoundError, ValueError) as error:
        print(f"条款表读取失败：{error}", file=sys.stderr)
        return 2

    try:
        pack = build_review_pack(
            batch_paths=batch_paths,
            db_path=db_path,
            out_dir=Path(args.out_dir),
            table=table,
            index=index,
            rules_path=Path(args.rules) if args.rules else None,
            week_label=args.week,
            issuer=args.issuer,
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"材料包导出失败：{error}", file=sys.stderr)
        return 2

    stats = pack.stats
    print(f"周次            {pack.week_label}")
    print(f"出具科室        {pack.issuer}")
    print(f"条款表版本      {'、'.join(pack.clause_versions) or '（无）'}")
    print(
        f"统计口径        住院 {stats.visits} 例 / 断点 {stats.breakpoints} 条 / "
        f"合规 {stats.compliant} 例 / 待人工判定 {stats.rejected} 条 / "
        f"判不了 {_count_text(stats.undecidable)} 条 / "
        f"补记标记 {_count_text(stats.amended)} 条"
    )
    print(
        "回放口径        "
        + pack.replay_mode
        + "（"
        + " / ".join(f"{key} {value} 条" for key, value in pack.replay_counts.items())
        + "）"
    )
    print(f"审计事件        {pack.audit_events} 条")
    print("脱敏规则        住院号保留前 4 位，其余等长掩码；材料不含姓名与身份证")
    print(f"材料包          {pack.pack_path}")
    for name in pack.members:
        print(f"                {name}")
    return 0


def cmd_cluster(args: argparse.Namespace) -> int:
    """按共因把断点归并成整改项。

    一批 60 份病历挑出 12 条同源断点，逐条开单就是 12 张几乎一样的整改单；
    共因归并把它们归成 1 条整改项，质控员按整改项确认、按整改项开单。

    .. code-block:: bash

        python -m csqc.cli cluster --batch tests/samples/cluster_batch.xlsx \\
            --out out/rectification-items.csv
    """
    batch_paths = [Path(p) for p in (args.batch or [])]
    missing = [path for path in batch_paths if not path.exists()]
    if missing:
        print(
            "批次清单不存在：" + "、".join(str(p) for p in missing),
            file=sys.stderr,
        )
        return 2

    try:
        table = load_table(Path(args.rules) if args.rules else None)
        index = load_index(Path(args.rules) if args.rules else None)
    except (FileNotFoundError, ValueError) as error:
        print(f"条款表读取失败：{error}", file=sys.stderr)
        return 2

    try:
        bundle = build_batch_judgement(batch_paths, table=table, index=index)
    except (FileNotFoundError, ValueError) as error:
        print(f"批次清单读取失败：{error}", file=sys.stderr)
        return 2

    judgement = bundle.judgement
    items = judgement.rectification_items
    stats = cluster_stats(items)
    out_path = write_rectification_items_csv(items, Path(args.out))

    print(f"条款表版本      {table.version}")
    print(
        f"批次文件        {len(bundle.files)} 个 / 住院 {len(judgement.visits)} 例 / "
        f"断点 {stats.breakpoints} 条"
    )
    print(
        f"整改项          {stats.items} 项（已归并 {stats.grouped_items} 项 / "
        f"保持逐条 {stats.single_items} 条断点）"
    )
    print(
        f"归并覆盖        {stats.grouped_breakpoints} 条断点归入 "
        f"{stats.grouped_items} 条整改项"
    )
    for reason in stats.ungrouped_reasons:
        print(f"  不归并：{reason}")
    for index, item in enumerate(items, start=1):
        representative = item.representative_breakpoint
        head = representative.rule_code if representative is not None else ""
        kind = item.kind_label or item.part(0)
        print(
            f"  整改项 {index}：{item.item_id} / {kind} / {item.part(1)} / "
            f"{item.part(2)} / {item.part(3)} / 断点 {item.size} 条 / 代表条款 {head}"
        )
    print(f"产物            {out_path}（{len(items)} 行整改项）")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """回放一次判定：按当时的条款表版本与当时的判定输入重跑，逐条比对。

    等级评审现场被问「你凭什么说它违规」，这一条命令就是答案：当时的条款
    原文、当时的文书、当时的归位，重跑一遍结论不变。

    .. code-block:: bash

        python -m csqc.cli replay --visit 123456 --version 2026.12.01 \\
            --db data/csqc.db
    """
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"常驻服务库不存在：{db_path}", file=sys.stderr)
        return 2

    try:
        result = replay_from_db(
            db_path,
            args.visit,
            args.version,
            rules_path=Path(args.rules) if args.rules else None,
        )
    except (ReplayError, FileNotFoundError, ValueError) as error:
        print(f"回放失败：{error}", file=sys.stderr)
        return 2

    print(f"住院号          {result.visit_no}")
    print(f"条款表版本      {result.table_version}")
    print(f"回放时点        {result.as_of or '（未记录判定时刻）'}")
    print(f"判定输入来源    {result.input_source}")
    if result.input_note:
        print(f"  说明          {result.input_note}")
    print(
        f"逐条比对        一致 {len(result.matched)} 条 / "
        f"不一致 {len(result.mismatched)} 条 / "
        f"仅历史有 {len(result.only_recorded)} 条 / "
        f"仅回放有 {len(result.only_replayed)} 条"
    )
    for item in result.items:
        if item.status == REPLAY_MATCHED:
            continue
        print(
            f"  {item.status}｜{item.rule_code or '（框架）'} / "
            f"{item.node_kind or '（无节点）'} / {item.doc_id or '（无文书）'}："
            f"{item.reason}"
        )
    print(f"结论            {'逐条一致，历史结论按当时的依据仍然站得住' if result.consistent else '存在不一致，请核对上面的条目'}")
    return 0 if result.consistent else 1


def cmd_bench(args: argparse.Namespace) -> int:
    """跑金标准对拍：给三个数（precision / recall / 拒判率）与混淆矩阵。

    这是「判得对」的正面回答：拿人工标注的 60 例逐条跑一遍判定内核，
    出混淆矩阵、误判清单、拒判清单与结论类别对照表，落到 ``--out``。

    .. code-block:: bash

        python -m csqc.cli bench --out reports/gold-matrix.csv

    门槛写在 spec.md：precision ≥ 0.90、recall ≥ 0.85、拒判率 ≥ 0.10。
    三项全达标退出码 0，未达标退出码 1（可直接挂在 CI 上守回归）。
    """
    try:
        results, metrics, report = run_bench(
            gold_path=Path(args.gold),
            rules_path=Path(args.rules) if args.rules else None,
            out_path=Path(args.out),
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"金标准对拍失败：{error}", file=sys.stderr)
        return 2

    print(f"案例总数        {metrics.total} 例")
    print(
        f"混淆矩阵        真阳性 {metrics.tp} / 假阳性 {metrics.fp} / "
        f"假阴性 {metrics.fn} / 真阴性 {metrics.tn}"
    )
    print(
        f"precision       {metrics.precision:.3f}"
        f"（门槛 ≥ {metrics.threshold.get('precision', 0):.2f}）"
    )
    print(
        f"recall          {metrics.recall:.3f}"
        f"（门槛 ≥ {metrics.threshold.get('recall', 0):.2f}）"
    )
    print(
        f"拒判率          {metrics.reject_rate:.3f}"
        f"（门槛 ≥ {metrics.threshold.get('reject_rate', 0):.2f}）"
    )
    print(f"结论类别一致率  {metrics.category_agreement:.3f}")
    print(
        f"待人工判定      人工期望拒判 {metrics.reject_expected} 例 / "
        f"系统确实拒判 {metrics.reject_hits} 例 / 漏转人工 "
        f"{metrics.reject_missed} 例"
    )
    print(f"报告            {report}")

    defects = metrics.defects()
    if defects:
        for item in defects:
            print(f"须修            {item}", file=sys.stderr)
    if metrics.failures():
        for item in metrics.failures():
            print(f"未达标          {item}", file=sys.stderr)
        return 1
    print("结论            三个数全部达标，可作为后续改动的判定质量基线")
    return 0


def cmd_baseline(args: argparse.Namespace) -> int:
    """跑人工基线对照：把惊艳点里的数字测出来。

    .. code-block:: bash

        python -m csqc.cli baseline --out reports/benchmark.md

    同一批 60 例：人工逐例拼制度执行时间线要多久、漏检几条；本产品跑完
    同一批要多久、查出几条。两个数都写进报告 ``reports/benchmark.md``。
    """
    try:
        comparison = run_baseline(
            gold_path=Path(args.gold),
            rules_path=Path(args.rules) if args.rules else None,
            out_path=Path(args.out),
            repeats=int(args.repeats),
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"人工基线对照跑失败：{error}", file=sys.stderr)
        return 2

    default = comparison.default_row
    full = comparison.full_row
    print(f"案例总数        {comparison.total} 例")
    print(
        f"人工总耗时      逐环节推进 {default.manual_minutes / 60:.2f} 小时 / "
        f"每条都查全 {full.manual_minutes / 60:.2f} 小时"
    )
    print(f"人工单例平均    {default.avg_minutes:.1f} – {full.avg_minutes:.1f} 分钟")
    print(f"本产品总耗时    {comparison.product_total_seconds:.3f} 秒（{comparison.total} 例）")
    print(
        f"人工漏检        逐环节推进 {default.manual_missed} 条 / "
        f"每条都查全 {full.manual_missed} 条"
    )
    print(f"系统多检出      {comparison.extra_detected} 条（逐环节推进口径）")
    print(f"系统漏检        {comparison.system_missed} 条")
    print(f"报告            {args.out}")
    return 0


def cmd_scale(args: argparse.Namespace) -> int:
    """跑规模与性能基线：量单住院耗时、批次共因聚类耗时与峰值内存。

    .. code-block:: bash

        python -m csqc.cli scale --out reports/scale-baseline.json

    三条阈值（单住院 120 顶点 < 200ms / 500 条断点聚类 < 3s / 300 住院全量
    < 60s）任一条不达标，退出码 1，可直接挂在 CI 上守回归。
    """
    try:
        table = load_table(Path(args.rules) if args.rules else None)
    except (FileNotFoundError, ValueError) as error:
        print(f"条款表读取失败：{error}", file=sys.stderr)
        return 2

    try:
        report = measure_scale(Path(args.synth_dir), table=table)
    except (FileNotFoundError, ValueError) as error:
        print(f"规模基线跑失败：{error}", file=sys.stderr)
        return 2

    for name, value in report.as_rows():
        print(f"{name:<16}{value}")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "dataset": dict(report.dataset),
                "total_seconds": report.total_seconds,
                "avg_visit_ms": report.avg_visit_ms,
                "p95_visit_ms": report.p95_visit_ms,
                "max_visit_ms": report.max_visit_ms,
                "worst_case": report.worst_case.__dict__,
                "cluster_seconds": report.cluster_seconds,
                "cluster_breakpoints": report.cluster_breakpoints,
                "cluster_items": report.cluster_items,
                "peak_python_mb": report.peak_python_mb,
                "peak_rss_mb": report.peak_rss_mb,
                "machine": dict(report.machine),
                "thresholds": report.thresholds.__dict__,
                "passes": report.passes(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"基线报告        {out_path}")

    problems = report.failures()
    if problems:
        for problem in problems:
            print(f"未达标          {problem}", file=sys.stderr)
        return 1
    print("结论            三条规模阈值全部达标")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """启动自检：把「能不能起」这件事说清楚。

    信息科把服务拷到院内网机器上之后，**第一条命令就跑这个**：配置齐不齐、
    库建没建起来、条款表读不读得动、端口有没有被占，一次说清。

    缺凭据时退出码为 1（部署口径：缺一不可）；``--allow-partial`` 时缺凭据
    只算告警，退出码仍为 0（对应「先把批次文件投递这条路跑通」的现场现实）。
    """
    from .service.startup import exit_code_for, run_startup_checks

    report = run_startup_checks(
        db_path=Path(args.db) if args.db else None,
        rules_path=Path(args.rules) if args.rules else None,
        batch_dir=Path(args.batch_dir) if args.batch_dir else None,
        host=args.host,
        port=args.port,
        require_credentials=not args.allow_partial,
    )
    print(report.render())
    return exit_code_for(report)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m csqc.cli",
        description="核心制度执行链核查系统：住院病历核心制度时序核查",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    judge = sub.add_parser("judge", help="读批次清单并判定，导出断点清单")
    judge.add_argument(
        "--batch",
        action="append",
        required=True,
        metavar="XLSX",
        help="批次清单 xlsx 路径，可重复传入多个",
    )
    judge.add_argument(
        "--out",
        default="out/breakpoints.csv",
        metavar="CSV",
        help="断点清单输出路径，默认 out/breakpoints.csv",
    )
    judge.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    judge.set_defaults(func=cmd_judge)

    weekly = sub.add_parser(
        "weekly", help="导出《核心制度执行链核查表》（周频材料）"
    )
    weekly.add_argument(
        "--batch",
        action="append",
        default=None,
        metavar="XLSX",
        help="批次清单 xlsx 路径，可重复传入多个；与 --db 二选一",
    )
    weekly.add_argument(
        "--db",
        default=None,
        metavar="SQLITE",
        help="常驻服务库路径；与 --batch 二选一",
    )
    weekly.add_argument(
        "--out-dir",
        default="out",
        metavar="DIR",
        help="输出目录，默认 out",
    )
    weekly.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    weekly.set_defaults(func=cmd_weekly)

    pack = sub.add_parser(
        "pack", help="导出等级评审材料包（核查表 + 条款版本 + 判定回放 + 审计摘要）"
    )
    pack.add_argument(
        "--batch",
        action="append",
        default=None,
        metavar="XLSX",
        help="批次清单 xlsx 路径，可重复传入多个；与 --db 二选一",
    )
    pack.add_argument(
        "--db",
        default=None,
        metavar="SQLITE",
        help="常驻服务库路径；与 --batch 二选一",
    )
    pack.add_argument(
        "--out-dir",
        default="out",
        metavar="DIR",
        help="输出目录，默认 out",
    )
    pack.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    pack.add_argument(
        "--week",
        default="",
        metavar="WEEK",
        help="周次标签（如 2026-W48）；缺省按批次文件名或导出时点推",
    )
    pack.add_argument(
        "--issuer",
        default=DEFAULT_ISSUER,
        metavar="DEPT",
        help=f"出具科室，默认 {DEFAULT_ISSUER}",
    )
    pack.set_defaults(func=cmd_pack)

    cluster = sub.add_parser(
        "cluster", help="按共因把断点归并成整改项（批次级视角）"
    )
    cluster.add_argument(
        "--batch",
        action="append",
        default=None,
        metavar="XLSX",
        help="批次清单 xlsx 路径，可重复传入多个",
    )
    cluster.add_argument(
        "--out",
        default="out/rectification-items.csv",
        metavar="CSV",
        help="整改项清单输出路径，默认 out/rectification-items.csv",
    )
    cluster.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    cluster.set_defaults(func=cmd_cluster)

    rules = sub.add_parser("rules", help="打印条款表：条款号、依据文件路径与判不了清单")
    rules.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    rules.set_defaults(func=cmd_rules)

    replay = sub.add_parser(
        "replay", help="回放一次判定：按当时的条款表版本与当时的输入重跑并逐条比对"
    )
    replay.add_argument(
        "--visit",
        required=True,
        metavar="VISIT_NO",
        help="住院号",
    )
    replay.add_argument(
        "--version",
        required=True,
        metavar="VERSION",
        help="条款表版本号，如 2026.12.01",
    )
    replay.add_argument(
        "--db",
        default="data/csqc.db",
        metavar="SQLITE",
        help="常驻服务库路径，默认 data/csqc.db",
    )
    replay.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    replay.set_defaults(func=cmd_replay)

    bench = sub.add_parser(
        "bench", help="金标准对拍：给 precision / recall / 拒判率与混淆矩阵"
    )
    bench.add_argument(
        "--gold",
        default="tests/gold/gold_set.jsonl",
        metavar="JSONL",
        help="金标准案例集路径，默认 tests/gold/gold_set.jsonl",
    )
    bench.add_argument(
        "--out",
        default="reports/gold-matrix.csv",
        metavar="CSV",
        help="对拍报告输出路径，默认 reports/gold-matrix.csv",
    )
    bench.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    bench.set_defaults(func=cmd_bench)

    baseline = sub.add_parser(
        "baseline", help="人工基线对照：人工逐例核查 vs 本产品跑同一批案例"
    )
    baseline.add_argument(
        "--gold",
        default="tests/gold/gold_set.jsonl",
        metavar="JSONL",
        help="金标准案例集路径，默认 tests/gold/gold_set.jsonl",
    )
    baseline.add_argument(
        "--out",
        default="reports/benchmark.md",
        metavar="MD",
        help="对照报告输出路径，默认 reports/benchmark.md",
    )
    baseline.add_argument(
        "--repeats",
        type=int,
        default=3,
        metavar="N",
        help="产品端计时重复次数（取中位），默认 3",
    )
    baseline.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    baseline.set_defaults(func=cmd_baseline)

    scale = sub.add_parser(
        "scale", help="规模与性能基线：单住院耗时、批次共因聚类耗时、峰值内存"
    )
    scale.add_argument(
        "--synth-dir",
        default="tests/stress/synth",
        metavar="DIR",
        help="合成住院数据集目录，默认 tests/stress/synth",
    )
    scale.add_argument(
        "--out",
        default="reports/scale-baseline.json",
        metavar="JSON",
        help="基线报告输出路径，默认 reports/scale-baseline.json",
    )
    scale.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认用随包分发的 core_systems.yaml",
    )
    scale.set_defaults(func=cmd_scale)

    doctor = sub.add_parser(
        "doctor",
        help="启动自检：配置 / 本地库 / 条款表 / 适配器 / 运行目录 / 端口",
    )
    doctor.add_argument(
        "--db",
        default=None,
        metavar="SQLITE",
        help="本地库路径，默认 $CSQC_DB_PATH 或 data/csqc.db",
    )
    doctor.add_argument(
        "--rules",
        default=None,
        metavar="YAML",
        help="条款表路径，默认 $CSQC_RULES_PATH 或随包分发的那份",
    )
    doctor.add_argument(
        "--batch-dir",
        default=None,
        metavar="DIR",
        help="批次投递目录，默认 $CSQC_BATCH_DIR 或 inbox/batch/",
    )
    doctor.add_argument(
        "--host",
        default=None,
        metavar="HOST",
        help="监听地址，默认 $CSQC_LISTEN_HOST 或 127.0.0.1",
    )
    doctor.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help="监听端口，默认 $CSQC_LISTEN_PORT 或 8765",
    )
    doctor.add_argument(
        "--allow-partial",
        action="store_true",
        help="把「凭据缺失」降为告警（只跑批次文件投递这一条路时用）",
    )
    doctor.set_defaults(func=cmd_doctor)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
