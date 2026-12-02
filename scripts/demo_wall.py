#!/usr/bin/env python3
"""断点墙演示：把一批住院病历判完，直接起服务让浏览器看断点清单。

用法（从项目根目录跑）::

    .venv/bin/python scripts/demo_wall.py --port 8765

这条命令做三件事：

1. 读 ``tests/stress/synth/`` 里的**合成**住院数据集（300 住院 / 16000+
   条文书医嘱），按条款表真判一遍，断点落进本地库；
2. 起一个真的 FastAPI 服务（真 uvicorn、真 SQLite、真 HTTP）；
3. 浏览器打开 ``http://127.0.0.1:<port>/`` 就是断点墙主屏。

数据说明：合成数据是**脱敏的、不是真实院内数据**，住院号统一是
``<SYNTH_VISIT_xxxx>`` 占位。院内联调时把 ``inbox/batch/`` 里的真实批次
清单放进去即可，页面与接口不用改。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import uvicorn  # noqa: E402

from csqc.issues.client import QcIssueClient  # noqa: E402
from csqc.perf.scale import (  # noqa: E402
    load_synth_events,
    load_synth_visit_depts,
)
from csqc.rules.table import load_table  # noqa: E402
from csqc.service.app import create_app  # noqa: E402
from csqc.service.bus import EventBus  # noqa: E402
from csqc.service.worker import JudgeWorker  # noqa: E402

SYNTH_DIR = PROJECT_ROOT / "tests" / "stress" / "synth"


def build_worker(db_path: Path, *, with_batch_sample: bool = False) -> JudgeWorker:
    """建 worker 并把合成住院数据判一遍。

    Args:
        db_path: 本地库路径。
        with_batch_sample: 是否把真实形态的批次清单样例也投进去。批次文件
            投递那条路带**原文行号**（证据抽屉里「点回原文行」要用的就是
            它），合成数据集走的是只读视图那条路，没有行号。

    Returns:
        判完的 :class:`JudgeWorker`。
    """
    table = load_table(None)
    worker = JudgeWorker(db_path=db_path, table=table, bus=EventBus())
    # 每次启动都重判一遍：断点按四元组幂等 upsert，重复跑不会多出断点，
    # 但页面顶部的运行摘要（住院数 / 断点数 / 耗时）才是真的这一轮的数字。
    events, stats = load_synth_events(SYNTH_DIR, table)
    depts = load_synth_visit_depts(SYNTH_DIR)
    summary = worker.process_events(
        events,
        source="his_db_view",
        batch_no="B-DEMO",
        visit_depts=depts,
    )
    print(
        "已判定：住院 {visits} 个 / 断点 {breakpoints} 条 / "
        "拒判 {rejects} 例 / 补记 {amended} 例 / "
        "归不上位 {unplaced} 条".format(
            visits=summary.visits,
            breakpoints=summary.breakpoints,
            rejects=summary.rejects,
            amended=summary.amended,
            unplaced=stats.get("unplaced_docs", 0)
            + stats.get("unplaced_orders", 0),
        )
    )
    if with_batch_sample:
        _ingest_batch_sample(worker, table)
    worker.mark_source(
        "his_db_view",
        "ok",
        message="演示用合成数据（非真实院内数据）",
        last_success_at=summary.updated_at,
    )
    worker.mark_source(
        "batch_xlsx",
        "ok",
        message="演示环境未接入批次投递",
        last_success_at="",
    )
    worker.mark_source(
        "mdm_api",
        "unconfigured",
        message="演示环境未配置 MDM 凭据",
    )
    worker.mark_source(
        "qc_issue",
        "unconfigured",
        message="演示环境未配置整改单系统凭据",
    )
    return worker


def _ingest_batch_sample(worker: JudgeWorker, table) -> None:
    """把真实形态的批次清单样例投一遍（走文件投递那条取数适配层）。

    合成数据集走的是只读视图那条路，来源指针里没有**原文行号**；批次
    文件投递那条路有（``batch_sample.xlsx#行3``）。证据抽屉里「点回原文
    行」要用的正是行号，所以演示时两个来源都投一遍。

    Args:
        worker: 判定 worker。
        table: 条款表。
    """
    from csqc.ingest.file_drop import read_batch

    sample = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"
    if not sample.is_file():
        print("批次样例不存在，跳过：{}".format(sample))
        return
    result = read_batch(sample, table)
    summary = worker.process_events(
        result.events,
        source="batch_xlsx",
        batch_no="B-SAMPLE",
        visit_depts=result.visit_depts,
    )
    print(
        "批次样例已投：住院 {visits} 个 / 断点 {breakpoints} 条 / 脏行 {dirty} 行".format(
            visits=summary.visits,
            breakpoints=summary.breakpoints,
            dirty=result.stats.dirty_rows if hasattr(result, "stats") else 0,
        )
    )


def main() -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="断点墙演示服务")
    parser.add_argument("--port", type=int, default=8765, help="监听端口")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument(
        "--db",
        default="data/demo-csqc.db",
        help="本地库路径（已有数据则不重新判定）",
    )
    parser.add_argument(
        "--with-batch-sample",
        action="store_true",
        help="额外投一次真实形态的批次清单样例（带原文行号）",
    )
    args = parser.parse_args()

    db_path = PROJECT_ROOT / args.db
    db_path.parent.mkdir(parents=True, exist_ok=True)
    worker = build_worker(db_path, with_batch_sample=args.with_batch_sample)

    # 整改单出站：给了 $QC_ISSUE_BASE_URL / $QC_ISSUE_TOKEN 才装配。
    # 不给就退化为「只核查不外发」，页面上的「开整改单」会给出可读提示，
    # 而不是假装开出去了。
    issue_client = None
    base_url = os.environ.get("QC_ISSUE_BASE_URL", "").strip()
    token = os.environ.get("QC_ISSUE_TOKEN", "").strip()
    if base_url and token:
        issue_client = QcIssueClient(base_url, token)
        worker.mark_source(
            "qc_issue",
            "ok",
            message="演示用整改单替身（回环地址，非真实院内系统）",
        )
        print("整改单出站已装配：{}".format(base_url))

    app = create_app(worker=worker, issue_client=issue_client)
    print("断点墙演示已启动：http://{}:{}/".format(args.host, args.port))
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
