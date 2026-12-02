"""启动自检：服务起之前先把「能不能起」说清楚。

院内部署最常见的事故不是「服务起不来」，而是**服务起来了，但少配了 HIS
凭据，页面上永远没有断点，没人发现**。所以本模块在服务启动之前把六件事
逐项过一遍：

============  ==========================================================
检查项        看什么
============  ==========================================================
配置          必填环境变量是否齐全（缺哪一项、在哪里填）
本地库        库文件能不能建 / 能不能写（建表与补列）
条款表        条款表能不能读、结构合不合法（版本与条款条数）
取数适配器    三条入站 + 一条出站能不能装配；批次投递目录在不在
运行目录      data / out / logs 可不可写
监听端口      端口有没有被别的进程占着
============  ==========================================================

任一项不通过，:func:`run_startup_checks` 就把「缺什么、怎么补」写清楚，
并让进程以**非零退出码**结束——systemd 的 ``ExecStartPre`` 会在服务真正
起来之前就把不完整的部署挡在门外，而不是等质控员发现页面上什么都没有。

**自检不联网**：只检查凭据是否配置、适配器能否装配，不去连 HIS / MDM。
对端临时不可达不是部署问题，不该拦住开机——那种情况由轮询的降级逻辑
按上次快照显示处理，页面顶部会写明「自 HH:MM 起不可用」。

凭据缺失有两种口径：

* **严格**（默认，部署用）：缺任何一项必填凭据即**不通过**，退出码非零；
* **宽松**（``--allow-partial``）：缺凭据降为**告警**，服务照常起来——
  对应「院内网里先把批次文件投递这条路跑通」的现场现实。
"""

from __future__ import annotations

import os
import socket
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from ..config import (
    DEFAULT_BATCH_DIR,
    DEFAULT_LISTEN_HOST,
    DEFAULT_LISTEN_PORT,
    DEFAULT_LOG_PATH,
    missing_env,
)
from ..db import connect, init_db, migrate_columns
from ..ingest.db_view import DbViewAdapter
from ..ingest.mdm_api import MdmApiAdapter
from ..issues.client import IssueConfigError, QcIssueClient
from ..rules.loader import load_index
from ..rules.schema import RuleTable, RuleTableError
from ..rules.table import load_table

#: 检查项状态：通过。
STATUS_OK = "ok"
#: 检查项状态：告警（不挡启动，但要知道）。
STATUS_WARN = "warn"
#: 检查项状态：不通过（挡启动）。
STATUS_FAIL = "fail"

#: 检查项名称：配置与凭据。
CHECK_CONFIG = "配置"
#: 检查项名称：本地库。
CHECK_DATABASE = "本地库"
#: 检查项名称：条款表。
CHECK_RULES = "条款表"
#: 检查项名称：取数适配器。
CHECK_ADAPTERS = "取数适配器"
#: 检查项名称：运行目录。
CHECK_LAYOUT = "运行目录"
#: 检查项名称：监听端口。
CHECK_PORT = "监听端口"

#: 状态 → 终端标记（对齐院里其它小工具的读法：过 / 警 / 差）。
_STATUS_MARKS: Dict[str, str] = {
    STATUS_OK: "通过",
    STATUS_WARN: "告警",
    STATUS_FAIL: "不通过",
}

#: 自检通过时的退出码。
EXIT_OK = 0
#: 自检不通过时的退出码。
EXIT_FAILED = 1


@dataclass(frozen=True)
class CheckItem:
    """一项检查的结果。

    Attributes:
        name: 检查项名称。
        status: 状态，取 :data:`STATUS_OK` / :data:`STATUS_WARN` /
            :data:`STATUS_FAIL` 之一。
        message: 一句话结论（终端与 systemd 日志里看的就是这句）。
        detail: 补充说明（怎么补、去看哪儿）。
    """

    name: str
    status: str
    message: str
    detail: str = ""

    @property
    def passed(self) -> bool:
        """是否通过（告警不算不通过，但也不算通过）。"""
        return self.status == STATUS_OK

    @property
    def failed(self) -> bool:
        """是否不通过。"""
        return self.status == STATUS_FAIL

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
        }


@dataclass
class StartupReport:
    """一次启动自检的完整结果。

    Attributes:
        items: 逐项检查结果。
    """

    items: List[CheckItem] = field(default_factory=list)

    def add(
        self,
        name: str,
        status: str,
        message: str,
        detail: str = "",
    ) -> CheckItem:
        """记一项检查结果并返回它。

        Args:
            name: 检查项名称。
            status: 状态。
            message: 一句话结论。
            detail: 补充说明。

        Returns:
            记下的 :class:`CheckItem`。
        """
        item = CheckItem(name=name, status=status, message=message, detail=detail)
        self.items.append(item)
        return item

    @property
    def failures(self) -> List[CheckItem]:
        """不通过的检查项。"""
        return [item for item in self.items if item.failed]

    @property
    def warnings(self) -> List[CheckItem]:
        """告警的检查项。"""
        return [item for item in self.items if item.status == STATUS_WARN]

    @property
    def passed_count(self) -> int:
        """通过的检查项数。"""
        return sum(1 for item in self.items if item.passed)

    @property
    def ok(self) -> bool:
        """整体是否通过（没有不通过项即通过，告警不影响）。"""
        return not self.failures

    def as_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "ok": self.ok,
            "passed": self.passed_count,
            "warned": len(self.warnings),
            "failed": len(self.failures),
            "items": [item.as_dict() for item in self.items],
        }

    def render(self) -> str:
        """渲染成给人看的多行文本（终端与 systemd 日志通用）。"""
        lines = [
            f"启动自检：共 {len(self.items)} 项，"
            f"通过 {self.passed_count} 项，"
            f"告警 {len(self.warnings)} 项，"
            f"不通过 {len(self.failures)} 项"
        ]
        for item in self.items:
            mark = _STATUS_MARKS.get(item.status, item.status)
            lines.append(f"  [{mark}] {item.name}｜{item.message}")
            if item.detail:
                lines.append(f"         {item.detail}")
        if self.ok:
            lines.append("结论：启动自检通过，可以起服务。")
        else:
            names = "、".join(item.name for item in self.failures)
            lines.append(
                f"结论：启动自检不通过（{names}）。"
                "请按上面「不通过」项处理后重试；"
                "处理完可再跑一次 python -m csqc.service --check 复查。"
            )
        return "\n".join(lines)


def _get(env: Mapping[str, str], name: str, default: str = "") -> str:
    """读一个环境变量并去掉首尾空白。"""
    return str(env.get(name, "") or "").strip()


def _resolve_db_path(env: Mapping[str, str], db_path: Optional[Path]) -> Path:
    """本地库路径：显式传入优先，其次 ``$CSQC_DB_PATH``，再落到默认值。"""
    if db_path is not None:
        return Path(db_path)
    return Path(_get(env, "CSQC_DB_PATH") or "data/csqc.db")


def _check_config(
    report: StartupReport,
    env: Mapping[str, str],
    *,
    require_credentials: bool,
) -> None:
    """配置检查：必填环境变量是否齐全。"""
    missing = missing_env(env)
    if not missing:
        report.add(
            CHECK_CONFIG,
            STATUS_OK,
            "必填环境变量齐全（HIS 只读视图 / 院内主数据 / 整改单系统）",
        )
        return

    detail = "、".join(missing)
    where = (
        "环境变量文件（systemd：/etc/csqc/csqc.env；"
        "launchd：deploy/run-csqc.sh 引用同一个文件）"
    )
    if require_credentials:
        report.add(
            CHECK_CONFIG,
            STATUS_FAIL,
            f"缺少 {len(missing)} 项必填环境变量：{detail}",
            f"请在{where}里补齐后重试；凭据只从环境变量读，不写进代码。",
        )
    else:
        report.add(
            CHECK_CONFIG,
            STATUS_WARN,
            f"未配置 {len(missing)} 项凭据：{detail}",
            f"这些通道本轮不参与；批次文件投递这条路不依赖凭据，服务仍可起。"
            f"补齐位置：{where}。",
        )


def _check_database(
    report: StartupReport,
    db_path: Path,
) -> Optional[Any]:
    """本地库检查：建库建表 + 补列。

    先在旧库上补列、再建表，是为了能报出「这次升级补了哪几列」——
    现场升级时这条信息比「库在不在」更值钱。

    Returns:
        建好的连接（调用方负责关）；失败返回 ``None``。
    """
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        probe = connect(db_path)
        try:
            migrated = migrate_columns(probe)
        finally:
            probe.close()
        connection = init_db(db_path)
    except (OSError, sqlite3.Error) as error:
        report.add(
            CHECK_DATABASE,
            STATUS_FAIL,
            f"本地库不可用：{db_path}（{error}）",
            "确认目录可写、磁盘有空间；库路径由 $CSQC_DB_PATH 指定。",
        )
        return None

    tables = int(
        connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
        ).fetchone()[0]
    )
    detail = f"共 {tables} 张表"
    if migrated:
        detail += f"，本次补列 {len(migrated)} 项"
    report.add(
        CHECK_DATABASE,
        STATUS_OK,
        f"本地库就绪：{db_path}（{detail}）",
    )
    return connection


def _check_rules(
    report: StartupReport,
    rules_path: Optional[Path],
) -> Optional[RuleTable]:
    """条款表检查：能不能读、结构合不合法。"""
    try:
        table = load_table(rules_path)
    except FileNotFoundError:
        shown = str(rules_path) if rules_path else "随包分发的条款表"
        report.add(
            CHECK_RULES,
            STATUS_FAIL,
            f"条款表不存在：{shown}",
            "路径由 $CSQC_RULES_PATH 指定；确认文件在位后重试。",
        )
        return None
    except RuleTableError as error:
        shown = str(rules_path) if rules_path else "随包分发的条款表"
        report.add(
            CHECK_RULES,
            STATUS_FAIL,
            f"条款表结构不合法：{shown}",
            str(error),
        )
        return None

    index = load_index(rules_path)
    detail = f"版本 {table.version}｜可判定 {len(table.rules)} 条｜判不了 {len(table.undecidable)} 条"
    if index is not None:
        detail += f"｜{index.describe()}"
    report.add(CHECK_RULES, STATUS_OK, f"条款表就绪：{detail}")
    return table


def _check_adapters(
    report: StartupReport,
    env: Mapping[str, str],
    *,
    table: Optional[RuleTable],
    batch_dir: Path,
) -> None:
    """取数适配器检查：四条通道能不能装配。

    只装配**不连接**：适配器的构造过程不发任何请求，连接是取数时才发生
    的。对端临时不可达由轮询降级处理，不该在这里把服务挡在门外。
    """
    if table is None:
        report.add(
            CHECK_ADAPTERS,
            STATUS_FAIL,
            "条款表未就绪，取数适配器无法装配",
            "先修好条款表那一项再重试。",
        )
        return

    ready: List[str] = []
    unconfigured: List[str] = []

    his_missing = [
        name
        for name in ("HIS_DB_DSN", "HIS_DB_USER", "HIS_DB_PASSWORD")
        if not _get(env, name)
    ]
    if his_missing:
        unconfigured.append(f"HIS 只读视图（缺 {'、'.join(his_missing)}）")
    else:
        try:
            DbViewAdapter(
                _get(env, "HIS_DB_DSN"),
                _get(env, "HIS_DB_USER"),
                _get(env, "HIS_DB_PASSWORD"),
                table,
            )
            ready.append("HIS 只读视图")
        except Exception as error:  # noqa: BLE001 - 自检要把装配失败报出来
            report.add(
                CHECK_ADAPTERS,
                STATUS_FAIL,
                f"HIS 只读视图适配器装配失败：{error}",
                "检查 $HIS_DB_DSN 的写法与本机 Oracle 客户端。",
            )
            return

    mdm_missing = [
        name for name in ("MDM_BASE_URL", "MDM_TOKEN") if not _get(env, name)
    ]
    if mdm_missing:
        unconfigured.append(f"院内主数据（缺 {'、'.join(mdm_missing)}）")
    else:
        try:
            MdmApiAdapter(_get(env, "MDM_BASE_URL"), _get(env, "MDM_TOKEN"))
            ready.append("院内主数据")
        except Exception as error:  # noqa: BLE001
            report.add(
                CHECK_ADAPTERS,
                STATUS_FAIL,
                f"院内主数据适配器装配失败：{error}",
                "检查 $MDM_BASE_URL 的写法。",
            )
            return

    try:
        QcIssueClient.from_env(env=env)
        ready.append("整改单出站")
    except IssueConfigError:
        unconfigured.append("整改单出站（缺 QC_ISSUE_BASE_URL、QC_ISSUE_TOKEN）")
    except Exception as error:  # noqa: BLE001
        report.add(
            CHECK_ADAPTERS,
            STATUS_FAIL,
            f"整改单出站客户端装配失败：{error}",
            "检查 $QC_ISSUE_BASE_URL 与 $QC_ISSUE_TOKEN。",
        )
        return

    # —— 批次投递目录：不存在就建，建不出来才是不通过 ——
    try:
        batch_dir.mkdir(parents=True, exist_ok=True)
        ready.append("批次投递")
    except OSError as error:
        report.add(
            CHECK_ADAPTERS,
            STATUS_FAIL,
            f"批次投递目录不可用：{batch_dir}（{error}）",
            "目录由 $CSQC_BATCH_DIR 指定；确认可写。",
        )
        return

    message = f"已装配 {len(ready)} 条通道：" + "、".join(ready)
    detail = ""
    if unconfigured:
        message += f"；未配置 {len(unconfigured)} 条：" + "、".join(unconfigured)
        detail = "未配置的通道本轮不参与：服务照常起，页面摘要条上会点名缺哪个变量。"
    report.add(CHECK_ADAPTERS, STATUS_OK if not unconfigured else STATUS_WARN, message, detail)


def _check_layout(
    report: StartupReport,
    env: Mapping[str, str],
    db_path: Path,
    out_dir: Path,
) -> None:
    """运行目录检查：data / out / logs 可不可写。"""
    log_path = Path(_get(env, "CSQC_LOG_PATH") or DEFAULT_LOG_PATH)
    targets = [db_path.parent, out_dir, log_path.parent]

    bad: List[str] = []
    for target in targets:
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            bad.append(f"{target}（{error}）")
            continue
        if not os.access(str(target), os.W_OK):
            bad.append(f"{target}（目录不可写）")

    if bad:
        report.add(
            CHECK_LAYOUT,
            STATUS_FAIL,
            f"运行目录不可用：{'、'.join(bad)}",
            "确认目录属主与权限；库路径由 $CSQC_DB_PATH、日志路径由 "
            "$CSQC_LOG_PATH 指定。",
        )
        return
    report.add(
        CHECK_LAYOUT,
        STATUS_OK,
        "运行目录均可写：" + "、".join(str(item) for item in targets),
    )


def _check_port(
    report: StartupReport,
    host: str,
    port: int,
) -> None:
    """监听端口检查：这个端口现在能不能占下。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, int(port)))
    except OSError as error:
        report.add(
            CHECK_PORT,
            STATUS_FAIL,
            f"监听端口不可用：{host}:{port}（{error}）",
            "端口由 $CSQC_LISTEN_PORT 指定；换端口或先停掉占着它的旧进程。",
        )
        return
    report.add(CHECK_PORT, STATUS_OK, f"监听端口可用：{host}:{port}")


def run_startup_checks(
    *,
    env: Optional[Mapping[str, str]] = None,
    db_path: Optional[Path] = None,
    rules_path: Optional[Path] = None,
    batch_dir: Optional[Path] = None,
    log_path: Optional[Path] = None,
    out_dir: Optional[Path] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    require_credentials: bool = True,
) -> StartupReport:
    """跑一遍启动自检。

    Args:
        env: 环境变量映射；缺省用 :data:`os.environ`。
        db_path: 本地库路径；缺省取 ``$CSQC_DB_PATH``。
        rules_path: 条款表路径；缺省取 ``$CSQC_RULES_PATH``。
        batch_dir: 批次投递目录；缺省取 ``$CSQC_BATCH_DIR``。
        log_path: 日志路径；缺省取 ``$CSQC_LOG_PATH``。
        out_dir: 产物目录；缺省取 ``out``。
        host: 监听地址；缺省取 ``$CSQC_LISTEN_HOST``。
        port: 监听端口；缺省取 ``$CSQC_LISTEN_PORT``。
        require_credentials: 凭据缺失算不算不通过。默认 ``True``（部署口径）；
            ``False`` 时降为告警，服务仍可只跑批次文件投递这一条路。

    Returns:
        :class:`StartupReport`。
    """
    source: Mapping[str, str] = env if env is not None else os.environ

    resolved_db = _resolve_db_path(source, db_path)
    resolved_batch = Path(
        batch_dir
        or _get(source, "CSQC_BATCH_DIR")
        or DEFAULT_BATCH_DIR
    )
    resolved_log = Path(log_path or _get(source, "CSQC_LOG_PATH") or DEFAULT_LOG_PATH)
    resolved_out = Path(out_dir or _get(source, "CSQC_OUT_DIR") or "out")
    resolved_host = host or _get(source, "CSQC_LISTEN_HOST") or DEFAULT_LISTEN_HOST
    resolved_port = int(port or _get(source, "CSQC_LISTEN_PORT") or DEFAULT_LISTEN_PORT)

    report = StartupReport()
    _check_config(report, source, require_credentials=require_credentials)

    connection = _check_database(report, resolved_db)
    table = _check_rules(report, rules_path)
    _check_adapters(
        report,
        source,
        table=table,
        batch_dir=resolved_batch,
    )
    _check_layout(
        report,
        {**source, "CSQC_LOG_PATH": str(resolved_log)},
        resolved_db,
        resolved_out,
    )
    _check_port(report, resolved_host, resolved_port)

    if connection is not None:
        connection.close()
    return report


def exit_code_for(report: StartupReport) -> int:
    """自检报告 → 退出码。

    Args:
        report: 自检报告。

    Returns:
        :data:`EXIT_OK` 或 :data:`EXIT_FAILED`。
    """
    return EXIT_OK if report.ok else EXIT_FAILED


__all__ = [
    "CHECK_ADAPTERS",
    "CHECK_CONFIG",
    "CHECK_DATABASE",
    "CHECK_LAYOUT",
    "CHECK_PORT",
    "CHECK_RULES",
    "EXIT_FAILED",
    "EXIT_OK",
    "STATUS_FAIL",
    "STATUS_OK",
    "STATUS_WARN",
    "CheckItem",
    "StartupReport",
    "exit_code_for",
    "run_startup_checks",
]
