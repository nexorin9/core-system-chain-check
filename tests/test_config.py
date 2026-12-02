"""运行配置（环境变量）的验收。

这组测试守三件事：

1. **缺配置要早失败**——必填变量缺任何一项，启动即报错并列出**缺哪几项**，
   而不是带着空密码去连生产库；
2. **凭据不硬编码**——代码与测试里不出现任何真值；``.env.example`` 列出全部
   变量与默认值；
3. **可脱敏**——写日志、显示运行摘要时密钥只显示「已配置」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from csqc.config import (
    DEFAULT_BATCH_DIR,
    DEFAULT_LISTEN_HOST,
    DEFAULT_LISTEN_PORT,
    DEFAULT_LOG_PATH,
    REQUIRED_ENV,
    SECRET_ENV,
    ConfigError,
    load_config,
    load_dotenv,
    missing_env,
    parse_env_file,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = PROJECT_ROOT / ".env.example"

#: 测试用凭据。刻意用一眼假的值：真值出现在代码里就是泄露。
FAKE = {
    "HIS_DB_DSN": "oracle+oracledb://qc_reader@his-test.invalid:1521/TESTHIS",
    "HIS_DB_USER": "qc_reader",
    "HIS_DB_PASSWORD": "test-only-not-a-real-secret",
    "MDM_BASE_URL": "http://mdm-test.invalid/api",
    "MDM_TOKEN": "test-only-mdm-token",
    "QC_ISSUE_BASE_URL": "http://qc-issue-test.invalid",
    "QC_ISSUE_TOKEN": "test-only-issue-token",
}


@pytest.fixture
def env() -> dict:
    return dict(FAKE)


# —— 缺配置要早失败 ——


def test_missing_required_env_is_reported_by_name():
    with pytest.raises(ConfigError) as excinfo:
        load_config({})
    assert set(excinfo.value.missing) == set(REQUIRED_ENV)
    for name in REQUIRED_ENV:
        assert name in str(excinfo.value), f"报错信息里要点名 {name}"


def test_blank_value_counts_as_missing(env):
    env["HIS_DB_PASSWORD"] = "   "
    with pytest.raises(ConfigError) as excinfo:
        load_config(env)
    assert excinfo.value.missing == ["HIS_DB_PASSWORD"]


def test_only_the_missing_one_is_listed(env):
    del env["MDM_TOKEN"]
    with pytest.raises(ConfigError) as excinfo:
        load_config(env)
    assert excinfo.value.missing == ["MDM_TOKEN"]


def test_missing_env_helper_matches_error(env):
    del env["QC_ISSUE_TOKEN"]
    assert missing_env(env) == ["QC_ISSUE_TOKEN"]


def test_full_env_loads_all_fields(env):
    config = load_config(env)
    assert config.his_db_dsn == FAKE["HIS_DB_DSN"]
    assert config.his_db_user == FAKE["HIS_DB_USER"]
    assert config.his_db_password == FAKE["HIS_DB_PASSWORD"]
    assert config.mdm_base_url == FAKE["MDM_BASE_URL"]
    assert config.mdm_token == FAKE["MDM_TOKEN"]
    assert config.qc_issue_base_url == FAKE["QC_ISSUE_BASE_URL"]
    assert config.qc_issue_token == FAKE["QC_ISSUE_TOKEN"]


def test_runtime_defaults_are_applied(env):
    config = load_config(env)
    assert config.batch_dir == Path(DEFAULT_BATCH_DIR)
    assert config.listen_host == DEFAULT_LISTEN_HOST
    assert config.listen_port == DEFAULT_LISTEN_PORT
    assert config.log_path == Path(DEFAULT_LOG_PATH)
    assert config.rules_path is None, "留空表示用随包分发的条款表"


def test_runtime_params_can_be_overridden(env):
    env["CSQC_BATCH_DIR"] = "/srv/csqc/inbox/"
    env["CSQC_LISTEN_HOST"] = "0.0.0.0"
    env["CSQC_LISTEN_PORT"] = "9100"
    env["CSQC_RULES_PATH"] = "/srv/csqc/rules/core_systems.yaml"
    env["CSQC_LOG_PATH"] = "/var/log/csqc/csqc.log"
    config = load_config(env)
    assert config.batch_dir == Path("/srv/csqc/inbox")
    assert config.listen_host == "0.0.0.0"
    assert config.listen_port == 9100
    assert config.rules_path == Path("/srv/csqc/rules/core_systems.yaml")
    assert config.log_path == Path("/var/log/csqc/csqc.log")


def test_bad_port_is_reported(env):
    env["CSQC_LISTEN_PORT"] = "not-a-port"
    with pytest.raises(ConfigError) as excinfo:
        load_config(env)
    assert "CSQC_LISTEN_PORT" in excinfo.value.missing


# —— 凭据不硬编码 ——


def test_env_example_lists_every_variable():
    """``.env.example`` 必须列出全部变量，且必填项一个不落。"""
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    for name in REQUIRED_ENV:
        assert f"{name}=" in text, f".env.example 漏了 {name}"
    for name in ("CSQC_BATCH_DIR", "CSQC_LISTEN_HOST", "CSQC_LISTEN_PORT",
                 "CSQC_RULES_PATH", "CSQC_LOG_PATH"):
        assert f"{name}=" in text, f".env.example 漏了 {name}"


def test_env_example_has_no_real_secret():
    """样例文件里的凭据位必须留空，不能带真值。"""
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    for name in SECRET_ENV:
        for line in text.splitlines():
            if line.startswith(f"{name}="):
                assert line.split("=", 1)[1].strip() == "", f"{name} 在样例里带了值"


def test_source_code_contains_no_baked_secret():
    """代码里不得出现任何真值凭据：测试用的假口令也不该出现在生产代码里。"""
    src = PROJECT_ROOT / "src"
    for path in src.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for name in SECRET_ENV:
            assert f"{name}=" not in text, f"{path.name} 里疑似硬编码 {name}"


def test_config_reads_env_instead_of_literal_values():
    """配置字段必须来自环境变量：改一个环境变量，配置值就跟着变。"""
    env = dict(FAKE)
    env["QC_ISSUE_BASE_URL"] = "http://other.invalid"
    config = load_config(env)
    assert config.qc_issue_base_url == "http://other.invalid"


# —— 可脱敏 ——


def test_redacted_masks_secrets_and_keeps_endpoints(env):
    summary = load_config(env).redacted()
    assert summary["HIS_DB_PASSWORD"] == "***"
    assert summary["MDM_TOKEN"] == "***"
    assert summary["QC_ISSUE_TOKEN"] == "***"
    assert summary["HIS_DB_DSN"] == FAKE["HIS_DB_DSN"]
    assert summary["QC_ISSUE_BASE_URL"] == FAKE["QC_ISSUE_BASE_URL"]
    for name in SECRET_ENV:
        assert FAKE[name] not in summary.values(), f"{name} 没有被脱敏"


# —— .env 解析 ——


def test_parse_env_file_handles_comments_quotes_and_blanks(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "\n".join(
            [
                "# 注释行",
                "",
                "PLAIN=value",
                'QUOTED="quoted value"',
                "SINGLE='single value'",
                "EMPTY=",
                "NO_EQUALS_SIGN",
            ]
        ),
        encoding="utf-8",
    )
    parsed = parse_env_file(path)
    assert parsed["PLAIN"] == "value"
    assert parsed["QUOTED"] == "quoted value"
    assert parsed["SINGLE"] == "single value"
    assert parsed["EMPTY"] == ""
    assert "NO_EQUALS_SIGN" not in parsed


def test_parse_env_file_on_missing_path_returns_empty(tmp_path):
    assert parse_env_file(tmp_path / "nope.env") == {}


def test_load_dotenv_does_not_override_existing(env):
    path = PROJECT_ROOT / ".env.example"
    target = dict(env)
    target["HIS_DB_USER"] = "already-set"
    applied = load_dotenv(path, target)
    assert target["HIS_DB_USER"] == "already-set", "已存在的环境变量不能被 .env 覆盖"
    assert applied, ".env 里应有可补进去的变量"
    assert "HIS_DB_USER" not in applied
    assert "CSQC_LISTEN_PORT" in applied, "样例里的运行参数应被补进去"


def test_load_dotenv_fills_missing_values(tmp_path):
    """缺的那一项由 .env 补上后，配置就能装配出来。"""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"HIS_DB_DSN={FAKE['HIS_DB_DSN']}",
                f"HIS_DB_USER={FAKE['HIS_DB_USER']}",
                f"HIS_DB_PASSWORD={FAKE['HIS_DB_PASSWORD']}",
                f"MDM_BASE_URL={FAKE['MDM_BASE_URL']}",
                f"MDM_TOKEN={FAKE['MDM_TOKEN']}",
                f"QC_ISSUE_BASE_URL={FAKE['QC_ISSUE_BASE_URL']}",
                f"QC_ISSUE_TOKEN={FAKE['QC_ISSUE_TOKEN']}",
            ]
        ),
        encoding="utf-8",
    )
    target: dict = {}
    applied = load_dotenv(env_file, target)
    assert applied["MDM_TOKEN"] == FAKE["MDM_TOKEN"]
    config = load_config(target)
    assert config.mdm_token == FAKE["MDM_TOKEN"]


def test_load_dotenv_fills_missing_values_but_empty_stays_missing(env):
    """样例里的空位补进去仍是空串，仍然算缺——空密码不能当已配置。"""
    del env["MDM_TOKEN"]
    target = dict(env)
    load_dotenv(PROJECT_ROOT / ".env.example", target)
    assert target["MDM_TOKEN"] == "", "样例里 MDM_TOKEN 是空位，补进去也应是空串"
    with pytest.raises(ConfigError) as excinfo:
        load_config(target)
    assert excinfo.value.missing == ["MDM_TOKEN"]
