"""``python -m csqc.service`` 入口：装配常驻服务并起 HTTP 服务。

.. code-block:: bash

    python -m csqc.service                       # 127.0.0.1:8765
    python -m csqc.service --port 9000
    python -m csqc.service --check              # 只跑启动自检，不起服务

装配顺序：

1. 读环境变量（``.env`` 可选，凭据只从环境变量来）；
2. 读条款表（规则真源）；
3. 建判定 worker 与事件总线；
4. 按凭据**逐源**装配取数适配器——**没配的源不装配**，登记成「未配置」并在
   摘要条上点名缺哪个环境变量，服务照常起来：批次文件投递这条路不依赖任何
   凭据，院内网里先把这条路跑通是常态；
5. 起批次监听与只读源轮询；
6. 起 HTTP 服务（只读端点 + 一条 SSE 连接 + 主屏静态资源）。

停机：收到 SIGTERM / SIGINT 后按「停轮询 → 断 SSE → 等在途判定 → 落盘」
的顺序收尾（见 :mod:`csqc.service.shutdown`）。
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path
from typing import List, Optional

from ..config import (
    DEFAULT_LISTEN_HOST,
    DEFAULT_LISTEN_PORT,
    load_dotenv,
)
from ..ingest.db_view import SOURCE as DB_VIEW_SOURCE
from ..ingest.db_view import DbViewAdapter
from ..ingest.mdm_api import SOURCE as MDM_SOURCE
from ..ingest.mdm_api import MdmApiAdapter
from ..ingest.snapshot import SnapshotStore
from ..issues.client import IssueConfigError, QcIssueClient
from ..obs import EVENT_SERVICE_START, StructuredLogger
from ..rules.loader import load_index
from ..rules.table import load_table
from .app import create_app
from .bus import EventBus
from .poller import SourcePoller
from .runtime import ServiceRuntime
from .shutdown import install_signal_handlers
from .startup import exit_code_for, run_startup_checks
from .watcher import BatchWatcher
from .worker import SOURCE_UNCONFIGURED, JudgeWorker

#: 默认批次投递目录。
DEFAULT_BATCH_DIR = "inbox/batch/"

#: 默认本地库路径。
DEFAULT_DB_PATH = "data/csqc.db"

#: 默认轮询 / 扫描间隔（秒）。
DEFAULT_POLL_INTERVAL = 30.0
DEFAULT_WATCH_INTERVAL = 5.0

#: uvicorn 优雅停机的上限（秒）：SSE 长连接收不掉时到点强制断开。
GRACEFUL_SHUTDOWN_TIMEOUT = 15.0


def build_runtime(
    *,
    env: Optional[dict] = None,
    batch_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
    rules_path: Optional[Path] = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    watch_interval: float = DEFAULT_WATCH_INTERVAL,
    logger: Optional[StructuredLogger] = None,
) -> ServiceRuntime:
    """按环境变量装配整套常驻服务。

    Args:
        env: 环境变量映射；缺省用 :data:`os.environ`。
        batch_dir: 批次投递目录；缺省取 ``$CSQC_BATCH_DIR``。
        db_path: 本地库路径；缺省取 ``$CSQC_DB_PATH``。
        rules_path: 条款表路径；缺省取 ``$CSQC_RULES_PATH``。
        poll_interval: 只读源轮询间隔（秒）。
        watch_interval: 批次目录扫描间隔（秒）。
        logger: 结构化日志器；缺省按 ``$CSQC_LOG_PATH`` 装配一个。

    Returns:
        :class:`ServiceRuntime`。

    Raises:
        FileNotFoundError: 条款表不存在。
    """
    source = env if env is not None else os.environ

    def get(name: str) -> str:
        return str(source.get(name, "") or "").strip()

    table = load_table(rules_path)
    # 条款表按版本维护：给了版本索引就按**事件发生时间**选版本判，
    # 没有索引（质控科只维护一份条款表）就走单表模式。
    index = load_index(rules_path)
    bus = EventBus()

    resolved_db = Path(
        db_path
        or get("CSQC_DB_PATH")
        or DEFAULT_DB_PATH
    )
    obs_logger = logger if logger is not None else StructuredLogger.from_env(source)
    worker = JudgeWorker(
        db_path=resolved_db,
        table=table,
        bus=bus,
        index=index,
        logger=obs_logger,
    )

    resolved_batch = Path(
        batch_dir
        or get("CSQC_BATCH_DIR")
        or DEFAULT_BATCH_DIR
    )
    watcher = BatchWatcher(
        directory=resolved_batch,
        table=table,
        worker=worker,
        interval=watch_interval,
    )

    snapshot_root = Path(get("CSQC_SNAPSHOT_DIR") or "data/snapshots")
    store = SnapshotStore(snapshot_root)

    pollers: List[SourcePoller] = []

    # —— HIS / EMR 只读视图 ——
    his_dsn = get("HIS_DB_DSN")
    his_user = get("HIS_DB_USER")
    his_password = get("HIS_DB_PASSWORD")
    his_missing = [
        name
        for name, value in (
            ("HIS_DB_DSN", his_dsn),
            ("HIS_DB_USER", his_user),
            ("HIS_DB_PASSWORD", his_password),
        )
        if not value
    ]
    if his_missing:
        worker.mark_source(
            DB_VIEW_SOURCE,
            SOURCE_UNCONFIGURED,
            "未配置 HIS 只读视图凭据（"
            + "、".join(his_missing)
            + "），该数据源本轮不轮询",
        )
    else:
        pollers.append(
            SourcePoller(
                adapter=DbViewAdapter(
                    his_dsn, his_user, his_password, table, store=store
                ),
                worker=worker,
                interval=poll_interval,
            )
        )

    # —— 院内主数据 MDM ——
    mdm_base = get("MDM_BASE_URL")
    mdm_token = get("MDM_TOKEN")
    mdm_missing = [
        name
        for name, value in (
            ("MDM_BASE_URL", mdm_base),
            ("MDM_TOKEN", mdm_token),
        )
        if not value
    ]
    if mdm_missing:
        worker.mark_source(
            MDM_SOURCE,
            SOURCE_UNCONFIGURED,
            "未配置院内主数据凭据（"
            + "、".join(mdm_missing)
            + "），该数据源本轮不轮询",
        )
    else:
        pollers.append(
            SourcePoller(
                adapter=MdmApiAdapter(mdm_base, mdm_token, store=store),
                worker=worker,
                interval=poll_interval,
            )
        )

    # —— 批次文件投递 ——
    worker.mark_source(
        "batch_xlsx",
        "ok",
        f"数据源 batch_xlsx 待命：投递目录 {resolved_batch}",
    )

    # —— 医务科整改单系统（出站）——
    issue_client: Optional[QcIssueClient] = None
    try:
        issue_client = QcIssueClient.from_env(env=source)
    except IssueConfigError:
        worker.mark_source(
            "qc_issue",
            SOURCE_UNCONFIGURED,
            "未配置整改单系统凭据（QC_ISSUE_BASE_URL、QC_ISSUE_TOKEN），"
            "本轮只做核查，不外发整改单",
        )

    runtime = ServiceRuntime(
        worker=worker,
        bus=bus,
        watcher=watcher,
        pollers=pollers,
        app=None,
        state_path=Path(get("CSQC_STATE_PATH") or "data/runtime-state.json"),
    )
    runtime.app = create_app(
        worker=worker,
        bus=bus,
        issue_client=issue_client,
        on_startup=runtime.start,
        on_shutdown=runtime.shutdown,
        shutdown_event=runtime.shutdown_event,
    )
    return runtime


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m csqc.service",
        description="核心制度执行链核查系统：常驻服务与实时页面",
    )
    parser.add_argument(
        "--host",
        default=None,
        help=f"监听地址（默认 {DEFAULT_LISTEN_HOST}，只给本机与院内网访问）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"监听端口（默认 {DEFAULT_LISTEN_PORT}）",
    )
    parser.add_argument(
        "--batch-dir",
        default=None,
        help="批次投递目录（默认 $CSQC_BATCH_DIR 或 inbox/batch/）",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"本地库路径（默认 $CSQC_DB_PATH 或 {DEFAULT_DB_PATH}）",
    )
    parser.add_argument(
        "--rules",
        default=None,
        help="条款表路径（默认 $CSQC_RULES_PATH 或随包分发的那份）",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help=f"只读源轮询间隔秒数（默认 {DEFAULT_POLL_INTERVAL}）",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=None,
        help=f"批次目录扫描间隔秒数（默认 {DEFAULT_WATCH_INTERVAL}）",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="环境变量文件路径（默认 ./.env；不存在不报错）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只跑启动自检并退出（不起服务）：配置 / 本地库 / 条款表 / "
        "适配器 / 运行目录 / 监听端口逐项过一遍，不通过即以非零退出码结束",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="自检时把「凭据缺失」降为告警（只跑批次文件投递这一条路时用）",
    )
    return parser


def run_check(args: argparse.Namespace) -> int:
    """跑启动自检并返回退出码。

    Args:
        args: 命令行参数。

    Returns:
        自检通过返回 ``0``；不通过返回 ``1``。
    """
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


def main(argv: Optional[List[str]] = None) -> int:
    """起服务。"""
    args = build_parser().parse_args(argv)

    env_file = Path(args.env_file or ".env")
    if env_file.is_file():
        applied = load_dotenv(env_file)
        if applied:
            print(f"已从 {env_file} 载入 {len(applied)} 项环境变量")

    if args.check:
        return run_check(args)

    try:
        runtime = build_runtime(
            batch_dir=Path(args.batch_dir) if args.batch_dir else None,
            db_path=Path(args.db) if args.db else None,
            rules_path=Path(args.rules) if args.rules else None,
            poll_interval=(
                args.poll_interval
                if args.poll_interval is not None
                else DEFAULT_POLL_INTERVAL
            ),
            watch_interval=(
                args.watch_interval
                if args.watch_interval is not None
                else DEFAULT_WATCH_INTERVAL
            ),
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"服务启动失败：{error}", file=sys.stderr)
        return 2

    host = args.host or str(os.environ.get("CSQC_LISTEN_HOST", "")) or DEFAULT_LISTEN_HOST
    port = args.port or int(os.environ.get("CSQC_LISTEN_PORT", "") or DEFAULT_LISTEN_PORT)

    print(f"核心制度执行链核查服务已启动：http://{host}:{port}/")
    print(f"条款表版本 {runtime.worker.table.version}｜本地库 {runtime.worker.db_path}")
    if runtime.worker.index is not None:
        print(
            "条款表版本索引 "
            f"{runtime.worker.index.describe()}（按事件发生时间选版本）"
        )
    print(
        "批次投递目录："
        f"{runtime.watcher.directory}（放入 xlsx 即自动核查）"
    )
    for health in runtime.worker.sources():
        print(f"  数据源 {health.source}：{health.status}｜{health.message}")

    # 结构化日志：服务起来这一刻也留一条，方便事后对着时间线查。
    logger = runtime.worker.logger
    if logger is not None:
        logger.event(
            EVENT_SERVICE_START,
            result="ok",
            host=host,
            port=port,
            db_path=str(runtime.worker.db_path),
            clause_version=runtime.worker.table.version,
            batch_dir=str(runtime.watcher.directory),
            sources=len(runtime.worker.sources()),
        )

    import uvicorn

    config = uvicorn.Config(
        runtime.app,
        host=host,
        port=port,
        log_level="info",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )
    server = uvicorn.Server(config)

    def _on_signal(signum: int, _frame) -> None:
        """收到 SIGTERM / SIGINT：先让服务停手收尾，再让 uvicorn 退出。"""
        try:
            name = signal.Signals(signum).name
        except ValueError:  # pragma: no cover - 理论上到不了这里
            name = f"信号 {signum}"
        if runtime.shutdown_event.is_set():
            print(f"再次收到 {name}：不等了，强制退出")
            server.force_exit = True
            return
        print(
            f"收到 {name}：开始停机收尾（停轮询 → 断推送 → 等在途判定 → 落盘）",
            flush=True,
        )
        runtime.request_shutdown(reason=f"收到 {name}")
        server.should_exit = True

    if not install_signal_handlers(server, _on_signal):
        print(
            "提示：当前进程不在主线程，SIGTERM 交由 uvicorn 默认处理；"
            "停机收尾仍会在服务退出时执行。"
        )

    try:
        server.run()
    except KeyboardInterrupt:
        print("\n已停止")
    report = runtime.shutdown(reason="服务进程结束")
    print(report.render(), flush=True)
    if logger is not None:
        logger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
