"""端到端验收脚本（``scripts/verify.sh``）的验收。

这组测试守住三件事：

1. **脚本真的能跑通**——不是「写得像能跑」，是真起服务、真投批次、真 curl、
   真导出核查表，退出码 0；
2. **README 与脚本说的是同一件事**——脚本头里那段标注了「与 README 逐字一致」
   的命令清单，逐行出现在 README「快速开始」小节里；两边对不上，红。
3. **替身与正式对接分得清**——脚本输出里必须有「替身验证 / 正式对接」两栏，
   哪一段在替身上验的、哪一段要指到院内真系统才生效，一眼看得见；不许把
   替身写成正式对接。

验收脚本本身也归在这条纪律里：替身只出现在**验证层**（``scripts/``），产品
代码与正式对接路径不因它而变。
"""

from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "scripts" / "verify.sh"
STANDIN = PROJECT_ROOT / "scripts" / "stand_in_qc_issue.py"
README = PROJECT_ROOT / "README.md"
EXAMPLES = PROJECT_ROOT / "docs" / "examples.md"

#: 脚本头里命令清单的起止标记。
BEGIN_MARK = "# BEGIN README-COMMANDS"
END_MARK = "# END README-COMMANDS"


def _free_port() -> int:
    """找一个当前空闲的端口。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _canonical_commands() -> list[str]:
    """取出脚本头里那段「与 README 逐字一致」的命令清单。"""
    text = _script_text()
    assert BEGIN_MARK in text, "脚本头里少了 BEGIN README-COMMANDS 标记"
    assert END_MARK in text, "脚本头里少了 END README-COMMANDS 标记"
    block = text.split(BEGIN_MARK, 1)[1].split(END_MARK, 1)[0]
    commands = []
    for raw in block.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        if line:
            commands.append(line)
    return commands


def _readme_quickstart() -> str:
    """README「快速开始」小节的正文。"""
    text = README.read_text(encoding="utf-8")
    start = text.index("## 快速开始")
    end = text.index("## 命令 / API / 配置说明")
    return text[start:end]


# --------------------------------------------------------------------------- 脚本本身


def test_verify_script_exists_and_is_executable():
    """脚本在、能执行、用 bash。"""
    assert SCRIPT.is_file(), "缺少 scripts/verify.sh"
    assert os.access(SCRIPT, os.X_OK), "scripts/verify.sh 没有可执行位"
    text = _script_text()
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text, "脚本应当开启严格模式"


def test_verify_script_has_eight_steps():
    """八个步骤一个不少，每步都打印结果。"""
    text = _script_text()
    assert text.count("step_begin ") == 8, "应当是八步"
    assert "step_ok" in text and "step_fail" in text
    assert "验收通过" in text and "验收未通过" in text


def test_verify_script_covers_the_whole_chain():
    """安装 → 测试 → 起服务 → 投批次 → curl → 确认开单 → 导出报告，一条不缺。"""
    text = _script_text()
    for needle in (
        "python3 -m venv",
        "pip install",
        "pytest",
        "csqc.service",
        "csqc.cli weekly",
        "batch_sample.xlsx",
        "/api/breaks",
        "/api/breaks/confirm",
        "/api/breaks/issue",
    ):
        assert needle in text, f"脚本里没有 {needle}"


def test_verify_script_prints_two_column_table():
    """输出里必须有「替身验证 / 正式对接」两栏。"""
    text = _script_text()
    assert "替身验证" in text
    assert "正式对接" in text
    assert "验收对照表" in text
    for channel in ("批次清单投递", "HIS/EMR 只读视图", "医务科整改单系统"):
        assert channel in text, f"对照表少了 {channel} 这一行"


def test_verify_script_defaults_match_canonical_commands():
    """脚本默认路径与命令清单里写的一致（否则 README 说的不是脚本跑的那条路）。"""
    text = _script_text()
    assert 'RUN_DIR="${CSQC_VERIFY_RUN_DIR:-data/verify}"' in text
    assert 'PORT="${CSQC_VERIFY_PORT:-8765}"' in text
    assert 'DB_PATH="${RUN_DIR}/csqc.db"' in text
    assert 'BATCH_DIR="${RUN_DIR}/batch"' in text
    assert 'OUT_DIR="out/verify"' in text
    commands = _canonical_commands()
    assert any("--port 8765 --db data/verify/csqc.db" in line for line in commands)
    assert any("--out-dir out/verify/" in line for line in commands)


def test_stand_in_server_is_documented_as_verification_layer():
    """替身脚本必须写明自己只作验证层。"""
    text = STANDIN.read_text(encoding="utf-8")
    assert "只作验证层" in text
    assert "不是产品的正式对接" in text
    assert "QC_ISSUE_BASE_URL" in text and "QC_ISSUE_TOKEN" in text


# --------------------------------------------------------------------------- README 一致性


def test_readme_quickstart_matches_script_commands():
    """README「快速开始」里逐行出现脚本的那份命令清单。"""
    quickstart = _readme_quickstart()
    commands = _canonical_commands()
    assert len(commands) >= 7, "命令清单不该这么短"
    for command in commands:
        assert command in quickstart, f"README「快速开始」少了这条命令：{command}"


def test_readme_mentions_verify_script():
    """README 要告诉用户有这条一键验收命令。"""
    quickstart = _readme_quickstart()
    assert "scripts/verify.sh" in quickstart


def test_examples_doc_carries_script_output():
    """脚本输出片段落在 docs/examples.md，README 的输出样例指向它。"""
    assert EXAMPLES.is_file(), "缺少 docs/examples.md"
    text = EXAMPLES.read_text(encoding="utf-8")
    assert "替身验证" in text and "正式对接" in text
    assert "断点" in text
    readme = README.read_text(encoding="utf-8")
    assert "docs/examples.md" in readme, "README 的输出样例小节应指向 docs/examples.md"


# --------------------------------------------------------------------------- 真跑一遍


@pytest.mark.skipif(
    not (PROJECT_ROOT / ".venv" / "bin" / "python").exists(),
    reason="需要已建好的虚拟环境才能跑端到端验收",
)
def test_verify_script_runs_end_to_end(tmp_path):
    """真跑一遍：起服务 → 投批次 → curl → 确认开单 → 导出核查表，退出码 0。

    这里用 ``--skip-tests --skip-install``：测试由 pytest 自己跑，安装由
    上游步骤负责——本用例要验的是**链路**，不是重复跑一遍测试套件。
    """
    port = _free_port()
    run_dir = tmp_path / "verify"
    result = subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--skip-tests",
            "--skip-install",
            "--port",
            str(port),
            "--run-dir",
            str(run_dir),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "验收通过" in output
    assert "批次已自动入链判定" in output
    assert "整改单已开出，回执号" in output
    assert "核查表已导出" in output
    assert "验收对照表" in output
    assert "正式对接" in output
    table = PROJECT_ROOT / "out" / "verify" / "weekly-check-table.xlsx"
    assert table.exists(), "核查表没落盘"


@pytest.mark.skipif(
    not (PROJECT_ROOT / ".venv" / "bin" / "python").exists(),
    reason="需要已建好的虚拟环境才能跑端到端验收",
)
def test_verify_script_is_rerunnable_with_the_same_run_dir(tmp_path):
    """同一个运行目录连跑两遍都要过。

    上一轮跑批留下的「已开单」状态会让下一轮的确认动作撞 409
    （整改单已开出，不允许撤回）——脚本必须自己把运行状态重置干净，
    否则 README 里「可重复执行」那句话是假的。
    """
    run_dir = tmp_path / "verify"
    for attempt in (1, 2):
        result = subprocess.run(
            [
                "bash",
                str(SCRIPT),
                "--skip-tests",
                "--skip-install",
                "--port",
                str(_free_port()),
                "--run-dir",
                str(run_dir),
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=300,
        )
        output = result.stdout + result.stderr
        assert result.returncode == 0, f"第 {attempt} 轮验收未通过：\n{output}"
        assert "验收通过" in output
        assert "批次已自动入链判定" in output
        assert "整改单已开出，回执号" in output
        assert "运行状态已重置" in output, "脚本应当先把运行状态重置干净再开跑"
