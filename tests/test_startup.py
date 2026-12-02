"""启动自检与部署单元的验收测试。

这一组测试守的是**部署事故**：服务起来了但少配了凭据，页面上永远没有断点，
没人发现。启动自检必须在服务起来之前就把这件事说清楚。

覆盖六件事：

* **凭据缺失** → 自检不通过，并逐个点名缺哪一项（用临时环境变量构造）；
* **凭据齐全** → 自检通过；
* **宽松口径**（``--allow-partial``）→ 凭据缺失降为告警，退出码仍为 0；
* **条款表** —— 不存在 / 结构不合法都要点名；
* **本地库与监听端口** —— 建不起来、端口被占，都要挡住启动；
* **部署单元** —— systemd 与 launchd 两份单元文件与启动包装脚本存在、
  内容对得上（引用环境变量文件、跑启动自检、用 SIGTERM 停机）。
"""

from __future__ import annotations

import plistlib
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from csqc.service.startup import (
    CHECK_ADAPTERS,
    CHECK_CONFIG,
    CHECK_DATABASE,
    CHECK_PORT,
    CHECK_RULES,
    EXIT_FAILED,
    EXIT_OK,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_WARN,
    exit_code_for,
    run_startup_checks,
)

PROJECT_DIR = Path(__file__).resolve().parent.parent
DEPLOY_DIR = PROJECT_DIR / "deploy"

#: 一份「配置齐全」的临时环境变量（值只在测试里出现，不指向真实系统）。
FULL_ENV = {
    "HIS_DB_DSN": "oracle+oracledb://readonly_qc@his-db.intra:1521/HISPROD",
    "HIS_DB_USER": "readonly_qc",
    "HIS_DB_PASSWORD": "测试口令",
    "MDM_BASE_URL": "http://mdm.intra/api",
    "MDM_TOKEN": "测试令牌",
    "QC_ISSUE_BASE_URL": "http://qc-issue.intra",
    "QC_ISSUE_TOKEN": "测试令牌",
}


def _free_port() -> int:
    """找一个当下没人占的端口（借了再放掉）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _check(tmp_path, env, **kwargs):
    """跑一次自检，路径全部落到临时目录（不碰仓库里的运行期数据）。"""
    params = {
        "env": env,
        "db_path": tmp_path / "data" / "csqc.db",
        "batch_dir": tmp_path / "inbox" / "batch",
        "log_path": tmp_path / "logs" / "csqc.log",
        "out_dir": tmp_path / "out",
        "host": "127.0.0.1",
        "port": _free_port(),
    }
    params.update(kwargs)
    return run_startup_checks(**params)


def _item(report, name):
    """从报告里取某一项检查结果。"""
    matched = [item for item in report.items if item.name == name]
    assert matched, f"报告里没有「{name}」这一项：{[i.name for i in report.items]}"
    return matched[0]


# —— 凭据 ——


def test_missing_credentials_fail_the_check_and_name_every_missing_var(tmp_path):
    """缺凭据：自检不通过，并逐个点名缺哪一项。"""
    env = dict(FULL_ENV)
    del env["HIS_DB_PASSWORD"]
    del env["MDM_TOKEN"]

    report = _check(tmp_path, env)

    assert report.ok is False
    config = _item(report, CHECK_CONFIG)
    assert config.status == STATUS_FAIL
    assert "HIS_DB_PASSWORD" in config.message
    assert "MDM_TOKEN" in config.message
    # 已经配好的不该被点名。
    assert "HIS_DB_USER" not in config.message
    assert "MDM_BASE_URL" not in config.message
    # 要说清去哪里补。
    assert "csqc.env" in config.detail
    assert exit_code_for(report) == EXIT_FAILED


def test_all_credentials_missing_names_every_variable(tmp_path):
    """一项凭据都没配：七项全部点名。"""
    report = _check(tmp_path, {})

    config = _item(report, CHECK_CONFIG)
    assert config.status == STATUS_FAIL
    for name in (
        "HIS_DB_DSN",
        "HIS_DB_USER",
        "HIS_DB_PASSWORD",
        "MDM_BASE_URL",
        "MDM_TOKEN",
        "QC_ISSUE_BASE_URL",
        "QC_ISSUE_TOKEN",
    ):
        assert name in config.message


def test_complete_credentials_pass_the_check(tmp_path):
    """配置齐全：六项检查全过。"""
    report = _check(tmp_path, dict(FULL_ENV))

    assert report.ok is True
    assert report.failures == []
    assert exit_code_for(report) == EXIT_OK
    assert _item(report, CHECK_CONFIG).status == STATUS_OK
    assert _item(report, CHECK_DATABASE).status == STATUS_OK
    assert _item(report, CHECK_RULES).status == STATUS_OK
    assert _item(report, CHECK_ADAPTERS).status == STATUS_OK


def test_allow_partial_downgrades_missing_credentials_to_warning(tmp_path):
    """宽松口径：凭据缺失只算告警，服务仍可只跑批次投递这一条路。"""
    report = _check(tmp_path, {}, require_credentials=False)

    assert report.ok is True
    config = _item(report, CHECK_CONFIG)
    assert config.status == STATUS_WARN
    assert "HIS_DB_DSN" in config.message
    assert exit_code_for(report) == EXIT_OK


def test_unconfigured_channels_are_named_but_not_blocking(tmp_path):
    """未配置的通道逐个点名，并说清「本轮不参与」。"""
    env = dict(FULL_ENV)
    del env["MDM_TOKEN"]

    report = _check(tmp_path, env)

    adapters = _item(report, CHECK_ADAPTERS)
    assert adapters.status == STATUS_WARN
    assert "MDM_TOKEN" in adapters.message
    assert "HIS 只读视图" in adapters.message
    assert "整改单出站" in adapters.message
    # 配置项本身缺 MDM_TOKEN，这一条仍然是不通过。
    assert _item(report, CHECK_CONFIG).status == STATUS_FAIL


# —— 条款表 ——


def test_missing_rules_file_fails_and_names_the_path(tmp_path):
    """条款表不在位：不通过并点名路径。"""
    missing = tmp_path / "no-such-table.yaml"

    report = _check(tmp_path, dict(FULL_ENV), rules_path=missing)

    rules = _item(report, CHECK_RULES)
    assert rules.status == STATUS_FAIL
    assert str(missing) in rules.message
    assert report.ok is False


def test_broken_rules_file_fails_and_points_at_the_field(tmp_path):
    """条款表结构不合法：不通过并指出出错字段。"""
    broken = tmp_path / "broken.yaml"
    broken.write_text(
        "version: '2026.12.01'\n"
        "basis:\n"
        "  file: x.html\n"
        "nodes: {}\n"
        "rules:\n"
        "  - rule_code: R1\n",
        encoding="utf-8",
    )

    report = _check(tmp_path, dict(FULL_ENV), rules_path=broken)

    rules = _item(report, CHECK_RULES)
    assert rules.status == STATUS_FAIL
    assert "条款表结构不合法" in rules.message
    # 校验器给的字段路径要透出来。
    assert "rules[0]" in rules.detail


# —— 本地库与端口 ——


def test_unwritable_database_directory_fails(tmp_path):
    """本地库建不起来：不通过并点名路径。"""
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    blocked.chmod(0o500)

    try:
        report = _check(tmp_path, dict(FULL_ENV), db_path=blocked / "csqc.db")
    finally:
        blocked.chmod(0o700)

    database = _item(report, CHECK_DATABASE)
    assert database.status == STATUS_FAIL
    assert "本地库不可用" in database.message
    assert report.ok is False


def test_occupied_port_fails_and_names_the_port(tmp_path):
    """端口被别的进程占着：不通过并点名端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = int(sock.getsockname()[1])

        report = _check(tmp_path, dict(FULL_ENV), port=port)

    port_item = _item(report, CHECK_PORT)
    assert port_item.status == STATUS_FAIL
    assert str(port) in port_item.message
    assert report.ok is False


def test_check_creates_missing_runtime_directories(tmp_path):
    """自检把缺的运行目录建出来（服务起来后不用再手工 mkdir）。"""
    db_path = tmp_path / "data" / "csqc.db"
    batch_dir = tmp_path / "inbox" / "batch"

    _check(tmp_path, dict(FULL_ENV), db_path=db_path, batch_dir=batch_dir)

    assert db_path.parent.is_dir()
    assert batch_dir.is_dir()
    assert (tmp_path / "out").is_dir()
    assert (tmp_path / "logs").is_dir()
    assert db_path.is_file()


# —— 报告渲染 ——


def test_report_render_lists_every_check_and_states_the_conclusion(tmp_path):
    """报告文本：逐项一行 + 一句结论，终端与 systemd 日志看的就是它。"""
    env = dict(FULL_ENV)
    del env["QC_ISSUE_TOKEN"]

    text = _check(tmp_path, env).render()

    assert "启动自检" in text
    for name in (
        CHECK_CONFIG,
        CHECK_DATABASE,
        CHECK_RULES,
        CHECK_ADAPTERS,
        "运行目录",
        CHECK_PORT,
    ):
        assert name in text
    assert "结论：启动自检不通过" in text
    assert "QC_ISSUE_TOKEN" in text


def test_report_as_dict_is_json_serializable(tmp_path):
    """报告转字典后可 JSON 序列化（给运维脚本用）。"""
    import json

    payload = _check(tmp_path, dict(FULL_ENV)).as_dict()

    assert payload["ok"] is True
    assert payload["failed"] == 0
    assert len(payload["items"]) == 6
    assert json.dumps(payload, ensure_ascii=False)


# —— 命令行入口 ——


def test_service_check_command_exits_non_zero_and_names_missing_vars(
    tmp_path, capsys, monkeypatch
):
    """``python -m csqc.service --check``：缺凭据 → 退出码非零 + 点名缺失项。"""
    from csqc.service.__main__ import main

    for key, value in FULL_ENV.items():
        if key == "MDM_TOKEN":
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)

    code = main(
        [
            "--check",
            "--db",
            str(tmp_path / "data" / "csqc.db"),
            "--batch-dir",
            str(tmp_path / "inbox" / "batch"),
            "--port",
            str(_free_port()),
        ]
    )

    out = capsys.readouterr().out
    assert code == EXIT_FAILED
    assert "MDM_TOKEN" in out
    assert "启动自检不通过" in out


def test_service_check_command_passes_with_complete_env(tmp_path, capsys, monkeypatch):
    """配置齐全时 ``--check`` 退出码为 0。"""
    from csqc.service.__main__ import main

    for key, value in FULL_ENV.items():
        monkeypatch.setenv(key, value)

    code = main(
        [
            "--check",
            "--db",
            str(tmp_path / "data" / "csqc.db"),
            "--batch-dir",
            str(tmp_path / "inbox" / "batch"),
            "--port",
            str(_free_port()),
        ]
    )

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "启动自检通过" in out


def test_cli_doctor_command_exits_non_zero_when_credentials_missing(
    tmp_path, capsys, monkeypatch
):
    """``python -m csqc.cli doctor``：缺凭据 → 退出码非零 + 点名缺失项。"""
    from csqc.cli import main as cli_main

    for key in FULL_ENV:
        monkeypatch.delenv(key, raising=False)

    code = cli_main(
        [
            "doctor",
            "--db",
            str(tmp_path / "data" / "csqc.db"),
            "--batch-dir",
            str(tmp_path / "inbox" / "batch"),
            "--port",
            str(_free_port()),
        ]
    )

    out = capsys.readouterr().out
    assert code == EXIT_FAILED
    assert "HIS_DB_DSN" in out


def test_cli_doctor_allow_partial_exits_zero(tmp_path, capsys, monkeypatch):
    """``--allow-partial``：凭据缺失只算告警，退出码 0。"""
    from csqc.cli import main as cli_main

    for key in FULL_ENV:
        monkeypatch.delenv(key, raising=False)

    code = cli_main(
        [
            "doctor",
            "--allow-partial",
            "--db",
            str(tmp_path / "data" / "csqc.db"),
            "--batch-dir",
            str(tmp_path / "inbox" / "batch"),
            "--port",
            str(_free_port()),
        ]
    )

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "[告警]" in out


# —— 部署单元文件 ——


def test_systemd_unit_references_env_file_runs_check_and_stops_with_sigterm():
    """systemd 单元：引用环境变量文件、起前跑自检、停机用 SIGTERM。"""
    text = (DEPLOY_DIR / "csqc.service").read_text(encoding="utf-8")

    assert "EnvironmentFile=/etc/csqc/csqc.env" in text
    assert "ExecStartPre=" in text
    assert "--check" in text
    assert "ExecStart=" in text
    assert "-m csqc.service" in text
    assert "KillSignal=SIGTERM" in text
    assert "TimeoutStopSec=" in text
    assert "Restart=on-failure" in text
    assert "WorkingDirectory=/opt/csqc" in text
    # 单元里不写明文口令。
    assert "HIS_DB_PASSWORD=" not in text
    assert "QC_ISSUE_TOKEN=" not in text


def test_launchd_plist_is_valid_and_points_at_the_wrapper():
    """launchd 作业：plist 能被解析，指到启动包装脚本且开机自启。"""
    raw = (DEPLOY_DIR / "com.csqc.plist").read_bytes()
    payload = plistlib.loads(raw)

    assert payload["Label"] == "com.csqc.service"
    assert payload["ProgramArguments"][-1].endswith("deploy/run-csqc.sh")
    assert payload["RunAtLoad"] is True
    assert payload["KeepAlive"]["SuccessfulExit"] is False
    assert payload["StandardOutPath"].endswith("logs/service.log")
    # plist 里不放凭据。
    assert "HIS_DB_PASSWORD" not in raw.decode("utf-8")


def test_launchd_wrapper_is_valid_shell_and_execs_the_service():
    """启动包装脚本：语法合法、读环境变量文件、最后 exec 服务。"""
    script = DEPLOY_DIR / "run-csqc.sh"
    text = script.read_text(encoding="utf-8")

    result = subprocess.run(
        ["sh", "-n", str(script)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert ". \"$CSQC_ENV_FILE\"" in text
    assert "exec " in text
    assert "-m csqc.service" in text
    assert "set -a" in text


def test_env_example_lists_every_required_variable():
    """环境变量文件模板：七项必填变量一个不少。"""
    text = (DEPLOY_DIR / "csqc.env.example").read_text(encoding="utf-8")

    for name in (
        "HIS_DB_DSN",
        "HIS_DB_USER",
        "HIS_DB_PASSWORD",
        "MDM_BASE_URL",
        "MDM_TOKEN",
        "QC_ISSUE_BASE_URL",
        "QC_ISSUE_TOKEN",
    ):
        assert f"{name}=" in text
    # 模板里不留真口令。
    assert "HIS_DB_PASSWORD=\n" in text


def test_deploy_docs_exist_and_cover_install_and_rollback():
    """部署文档：离线安装步骤与回滚方式都在。"""
    text = (PROJECT_DIR / "docs" / "deploy.md").read_text(encoding="utf-8")

    assert "venv" in text
    assert "systemctl" in text
    assert "launchctl" in text
    assert "回滚" in text
    assert "/etc/csqc/csqc.env" in text


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
