"""运行配置：凭据与运行参数一律从环境变量读。

现场部署时，配置来自 systemd / launchd 引用的环境变量文件；本地开发时
从 ``.env`` 读。**代码与测试都不硬编码凭据**：缺失时启动即报错，并列出
缺哪一项，而不是带着空密码连上去再报一堆看不懂的错。

凭据来源分两类：

* **必须显式提供**（缺一不可）：HIS 只读视图账号、MDM 令牌、整改单令牌
  与两个对端地址——猜错地址会往错主机发数据；
* **有默认值**（可覆盖）：批次投递目录、监听地址与端口、条款表路径、
  日志路径。

脱敏：:meth:`Config.redacted` 给日志与页面摘要用，密钥只显示是否已配置。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

#: 必须显式提供的环境变量。缺失时启动报错并列出缺哪一项。
REQUIRED_ENV: Sequence[str] = (
    "HIS_DB_DSN",
    "HIS_DB_USER",
    "HIS_DB_PASSWORD",
    "MDM_BASE_URL",
    "MDM_TOKEN",
    "QC_ISSUE_BASE_URL",
    "QC_ISSUE_TOKEN",
)

#: 有默认值的运行参数。
DEFAULT_BATCH_DIR = "inbox/batch/"
DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 8765
DEFAULT_LOG_PATH = "logs/csqc.log"

#: 视为密钥、输出时脱敏的环境变量。
SECRET_ENV: Sequence[str] = ("HIS_DB_PASSWORD", "MDM_TOKEN", "QC_ISSUE_TOKEN")


class ConfigError(ValueError):
    """配置不完整。

    Attributes:
        missing: 缺失或为空的环境变量名。
    """

    def __init__(self, missing: Sequence[str]) -> None:
        self.missing: List[str] = list(missing)
        detail = "、".join(self.missing)
        super().__init__(
            f"配置不完整，缺少 {len(self.missing)} 项环境变量：{detail}。"
            "请按 .env.example 填写（院内部署时写入 systemd / launchd 引用的环境变量文件）。"
        )


@dataclass(frozen=True)
class Config:
    """一份完整配置。"""

    his_db_dsn: str
    his_db_user: str
    his_db_password: str
    mdm_base_url: str
    mdm_token: str
    qc_issue_base_url: str
    qc_issue_token: str
    batch_dir: Path
    listen_host: str
    listen_port: int
    rules_path: Optional[Path]
    log_path: Path

    def redacted(self) -> Dict[str, str]:
        """给出可安全写日志 / 展示的配置摘要，密钥只显示是否已配置。"""
        return {
            "HIS_DB_DSN": self.his_db_dsn,
            "HIS_DB_USER": self.his_db_user,
            "HIS_DB_PASSWORD": "***" if self.his_db_password else "",
            "MDM_BASE_URL": self.mdm_base_url,
            "MDM_TOKEN": "***" if self.mdm_token else "",
            "QC_ISSUE_BASE_URL": self.qc_issue_base_url,
            "QC_ISSUE_TOKEN": "***" if self.qc_issue_token else "",
            "CSQC_BATCH_DIR": str(self.batch_dir),
            "CSQC_LISTEN_HOST": self.listen_host,
            "CSQC_LISTEN_PORT": str(self.listen_port),
            "CSQC_RULES_PATH": str(self.rules_path) if self.rules_path else "（随包分发）",
            "CSQC_LOG_PATH": str(self.log_path),
        }


def missing_env(env: Mapping[str, str]) -> List[str]:
    """列出缺失或为空串的必填环境变量。"""
    return [
        name
        for name in REQUIRED_ENV
        if not str(env.get(name, "")).strip()
    ]


def load_config(env: Optional[Mapping[str, str]] = None) -> Config:
    """从环境变量装配配置。

    Args:
        env: 环境变量映射，缺省用 :data:`os.environ`。测试用它注入临时变量。

    Returns:
        :class:`Config`。

    Raises:
        ConfigError: 必填变量缺失或为空；``missing`` 列出缺哪几项。
    """
    source: Mapping[str, str] = env if env is not None else os.environ

    missing = missing_env(source)
    if missing:
        raise ConfigError(missing)

    def get(name: str) -> str:
        return str(source.get(name, "")).strip()

    port_text = get("CSQC_LISTEN_PORT") or str(DEFAULT_LISTEN_PORT)
    try:
        listen_port = int(port_text)
    except ValueError as error:
        raise ConfigError(["CSQC_LISTEN_PORT"]) from error

    rules_text = get("CSQC_RULES_PATH")
    return Config(
        his_db_dsn=get("HIS_DB_DSN"),
        his_db_user=get("HIS_DB_USER"),
        his_db_password=get("HIS_DB_PASSWORD"),
        mdm_base_url=get("MDM_BASE_URL"),
        mdm_token=get("MDM_TOKEN"),
        qc_issue_base_url=get("QC_ISSUE_BASE_URL"),
        qc_issue_token=get("QC_ISSUE_TOKEN"),
        batch_dir=Path(get("CSQC_BATCH_DIR") or DEFAULT_BATCH_DIR),
        listen_host=get("CSQC_LISTEN_HOST") or DEFAULT_LISTEN_HOST,
        listen_port=listen_port,
        rules_path=Path(rules_text) if rules_text else None,
        log_path=Path(get("CSQC_LOG_PATH") or DEFAULT_LOG_PATH),
    )


def parse_env_file(path: Path) -> Dict[str, str]:
    """读一个 ``.env`` 风格的键值文件。

    只认 ``KEY=VALUE``，``#`` 开头是注释；值可以带引号，引号会被去掉。

    Args:
        path: ``.env`` 文件路径。

    Returns:
        键值映射；文件不存在时返回空映射。
    """
    env_path = Path(path)
    if not env_path.exists():
        return {}

    parsed: Dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        parsed[key] = value
    return parsed


def load_dotenv(path: Path, env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """把 ``.env`` 里的值补进环境变量，**已存在的键不覆盖**。

    Args:
        path: ``.env`` 文件路径。
        env: 目标环境；缺省用 :data:`os.environ`。

    Returns:
        实际补进去的键值。
    """
    target: Dict[str, str] = env if env is not None else os.environ  # type: ignore[assignment]
    applied: Dict[str, str] = {}
    for key, value in parse_env_file(path).items():
        if key not in target:
            target[key] = value
            applied[key] = value
    return applied
