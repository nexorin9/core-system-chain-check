#!/usr/bin/env python3
"""制度链图演示：把合成住院判一遍，直接起服务看一次住院的制度执行链。

用法（从项目根目录跑）::

    .venv/bin/python scripts/demo_chain.py --port 8765
    # 然后浏览器打开 http://127.0.0.1:8765/?chain=<SYNTH_VISIT_xxxx>

这条命令做三件事：

1. 读 ``tests/stress/synth/`` 里的**合成**住院数据集（300 住院 / 16000+
   条文书医嘱），按条款表真判一遍，断点落进本地库；
2. 起一个真的 FastAPI 服务（真 uvicorn、真 SQLite、真 HTTP）；
3. 打印一个「节点最多」的住院号，直接拼成链图页面的链接。

数据说明：合成数据是**脱敏的、不是真实院内数据**，住院号统一是
``<SYNTH_VISIT_xxxx>`` 占位。院内联调时把 ``inbox/batch/`` 里的真实批次
清单放进去即可，页面与接口不用改。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import uvicorn  # noqa: E402

from csqc.perf.scale import (  # noqa: E402
    load_synth_events,
    load_synth_visit_depts,
)
from csqc.rules.table import load_table  # noqa: E402
from csqc.service.app import create_app  # noqa: E402
from csqc.service.bus import EventBus  # noqa: E402
from csqc.service.worker import JudgeWorker  # noqa: E402

SYNTH_DIR = PROJECT_ROOT / "tests" / "stress" / "synth"


def build_worker(db_path: Path) -> JudgeWorker:
    """建 worker 并把合成住院数据判一遍。

    Args:
        db_path: 本地库路径。

    Returns:
        判完的 :class:`JudgeWorker`。
    """
    table = load_table(None)
    worker = JudgeWorker(db_path=db_path, table=table, bus=EventBus())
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
        "拒判 {rejects} 例 / 补记 {amended} 例".format(
            visits=summary.visits,
            breakpoints=summary.breakpoints,
            rejects=summary.rejects,
            amended=summary.amended,
        )
    )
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


def busiest_visit(worker: JudgeWorker) -> str:
    """找一个制度节点最多的住院——链图上最有看头的那一例。"""
    best = ""
    best_size = -1
    for visit in worker.list_visits():
        payload = worker.list_chain(visit["visit_no"])
        size = payload["counts"]["nodes"]
        if size > best_size:
            best_size = size
            best = visit["visit_no"]
    return best


def main() -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="制度链图演示服务")
    parser.add_argument("--port", type=int, default=8765, help="监听端口")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument(
        "--db",
        default="data/demo-chain-csqc.db",
        help="本地库路径（已有数据则不重新判定）",
    )
    args = parser.parse_args()

    db_path = PROJECT_ROOT / args.db
    db_path.parent.mkdir(parents=True, exist_ok=True)
    worker = build_worker(db_path)
    visit_no = busiest_visit(worker)
    payload = worker.list_chain(visit_no)
    counts = payload["counts"]
    print(
        "链图样例住院 {visit}：节点 {nodes} 个 / 依赖边 {edges} 条 / "
        "倒挂 {inverted} 处 / 未发生 {missing} 处".format(
            visit=visit_no,
            nodes=counts["nodes"],
            edges=counts["edges"],
            inverted=counts["inverted"],
            missing=counts["missing"],
        )
    )
    app = create_app(worker=worker)
    print("制度链图演示已启动：http://{host}:{port}/?chain={visit}".format(
        host=args.host, port=args.port, visit=visit_no
    ))
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
