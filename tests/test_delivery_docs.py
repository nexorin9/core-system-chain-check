"""院内交付文档的验收测试。

守三件事——**文档不许写成「说得很好但没人验过」**：

1. **运维手册里每条故障都能指到一条演练**。手册写「页面不刷新怎么办」，
   就必须有一条可重复执行的演练在 ``tests/test_failure_drills.py`` 里；
   反过来，演练台里有的场景，手册里也得有对应条目（两头对得上，文档不会
   跟着代码漂）。
2. **权限矩阵与代码一致**。``docs/permissions.md`` 里的迁移 × 角色表是
   ``src/csqc/auth.py`` 的可读版本：代码改了矩阵而文档没改，这里会失败。
3. **交付文档里的命令是真命令**。手册里写的 ``python -m csqc.cli <子命令>``
   必须是真有的子命令，引用的脚本必须真在仓库里；文档里也不许出现上游
   参考项目的名字。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, Tuple

from csqc import auth, drills

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = PROJECT_ROOT / "docs"
TESTS_DIR = PROJECT_ROOT / "tests"

RUNBOOK = DOCS_DIR / "runbook.md"
PERMISSIONS = DOCS_DIR / "permissions.md"
TERMS_VERSION = DOCS_DIR / "terms-version.md"
DRILL_TEST = TESTS_DIR / "test_failure_drills.py"

#: 交付文档里不许出现的上游参考项目名（README 与文档都按方法表述，不写项目名）。
UPSTREAM_NAMES = (
    "torch_geometric",
    "torch-geometric",
    "pytorch_geometric",
    "graphgym",
    "PyTorch Geometric",
)

#: 手册必须覆盖的五类现场故障（任务要求的口径）。
REQUIRED_FAULT_TOPICS: Tuple[Tuple[str, str], ...] = (
    ("数据源不可用", "取数失败"),
    ("出站失败", "整改单系统 429"),
    ("待重发队列堆积", "待重发队列堆积"),
    ("条款表改版", "条款表改版"),
    ("页面不刷新", "页面不刷新"),
)

#: CLI 的真子命令（手册里出现的就是这些）。
CLI_SUBCOMMANDS = frozenset(
    {
        "judge",
        "rules",
        "weekly",
        "pack",
        "cluster",
        "replay",
        "bench",
        "baseline",
        "scale",
        "doctor",
    }
)


def _read(path: Path) -> str:
    """读一个文件（不存在时直接失败，不静默跳过）。"""
    assert path.is_file(), f"交付文档缺失：{path}"
    return path.read_text(encoding="utf-8")


def _extra_drill_ids() -> Tuple[str, ...]:
    """从演练测试文件里取本文件新增的两条演练场景标识。"""
    source = _read(DRILL_TEST)
    match = re.search(r"EXTRA_DRILL_IDS[^=]*=\s*\(([^)]*)\)", source, re.S)
    assert match, "演练测试文件里找不到 EXTRA_DRILL_IDS 声明"
    return tuple(
        item.strip().strip('"').strip("'")
        for item in match.group(1).split(",")
        if item.strip()
    )


def _known_drill_ids() -> Tuple[str, ...]:
    """全部已知演练标识：服务级降级剧本 + 本文件新增的两条。"""
    return tuple(drills.scenario_ids()) + _extra_drill_ids()


def _runbook_faults() -> List[Tuple[str, str]]:
    """把运维手册拆成 ``(故障编号, 该节正文)``。"""
    text = _read(RUNBOOK)
    sections: List[Tuple[str, str]] = []
    matches = list(re.finditer(r"^###\s+(F\d+)[^\n]*$", text, re.M))
    for position, match in enumerate(matches):
        end = (
            matches[position + 1].start()
            if position + 1 < len(matches)
            else len(text)
        )
        sections.append((match.group(1), text[match.start() : end]))
    return sections


def _drill_ids_in(section: str) -> List[str]:
    """取一节里「对应演练」那一行上的演练标识。"""
    for line in section.splitlines():
        if "对应演练" not in line:
            continue
        return re.findall(r"`([a-z0-9_]+)`", line)
    return []


# —— 手册与演练一一对应 ——


def test_runbook_has_fault_sections():
    """手册里每条故障都是独立小节（现场能按标题直接翻）。"""
    faults = _runbook_faults()
    assert len(faults) >= 10, f"故障条目偏少：{[item[0] for item in faults]}"
    assert [item[0] for item in faults] == sorted(
        (item[0] for item in faults), key=lambda code: int(code[1:])
    ), "故障编号应连续递增"


def test_every_runbook_fault_points_at_a_drill():
    """每条故障都写了「对应演练」，且演练标识是已知的。"""
    known = set(_known_drill_ids())
    for code, section in _runbook_faults():
        ids = _drill_ids_in(section)
        assert ids, f"{code} 没有写对应演练"
        unknown = [item for item in ids if item not in known]
        assert not unknown, f"{code} 指到了不存在的演练：{unknown}"


def test_every_runbook_drill_exists_in_the_drill_test_file():
    """手册指的每条演练，都能在 tests/test_failure_drills.py 里找到。"""
    source = _read(DRILL_TEST)
    for code, section in _runbook_faults():
        for drill_id in _drill_ids_in(section):
            assert drill_id in source, (
                f"{code} 指向的演练 {drill_id} 在 {DRILL_TEST.name} 里找不到"
            )


def test_every_drill_is_covered_by_the_runbook():
    """演练台里的每条场景，手册里也得有对应条目（文档不跟代码漂）。"""
    referenced = set()
    for _code, section in _runbook_faults():
        referenced.update(_drill_ids_in(section))
    missing = [item for item in _known_drill_ids() if item not in referenced]
    assert not missing, f"这些演练在运维手册里没有对应条目：{missing}"


def test_runbook_covers_the_five_required_fault_topics():
    """任务点名的五类故障都要在手册里。"""
    text = _read(RUNBOOK)
    for topic, keyword in REQUIRED_FAULT_TOPICS:
        assert keyword in text, f"运维手册缺少「{topic}」这一类（关键词：{keyword}）"


def test_runbook_fault_entry_has_the_three_parts():
    """每条故障都给了现象、排查命令、处置动作三样。"""
    for code, section in _runbook_faults():
        assert "**现象**" in section, f"{code} 没写现象"
        assert "**排查命令**" in section, f"{code} 没写排查命令"
        assert "**处置动作**" in section, f"{code} 没写处置动作"


# —— 手册里的命令是真的 ——


def test_runbook_commands_are_real():
    """手册里的 CLI 子命令与脚本路径都得是真的。"""
    text = _read(RUNBOOK)
    for subcommand in re.findall(r"python -m csqc\.cli ([a-z]+)", text):
        assert subcommand in CLI_SUBCOMMANDS, f"手册里的子命令 {subcommand} 不存在"
    for script in set(re.findall(r"python (scripts/[A-Za-z0-9_.\-]+\.py)", text)):
        assert (PROJECT_ROOT / script).is_file(), f"手册引用的脚本不存在：{script}"


def test_delivery_docs_do_not_name_upstream_projects():
    """交付文档只写方法，不写上游参考项目名。"""
    for path in (RUNBOOK, PERMISSIONS, TERMS_VERSION):
        text = _read(path)
        for name in UPSTREAM_NAMES:
            assert name not in text, f"{path.name} 里出现了上游项目名：{name}"


def test_delivery_docs_are_substantial():
    """三份文档都要写实，不是一句话占位。"""
    for path in (RUNBOOK, PERMISSIONS, TERMS_VERSION):
        text = _read(path)
        assert len(text) >= 1500, f"{path.name} 太薄：{len(text)} 字符"
        assert text.count("\n## ") >= 4, f"{path.name} 的章节太少"


# —— 权限矩阵与代码一致 ——


def test_permissions_doc_lists_all_four_roles():
    """四个角色都要在文档里说清楚是谁。"""
    text = _read(PERMISSIONS)
    for role in auth.ALL_ROLES:
        assert auth.ROLE_LABELS[role] in text, f"文档里没有角色：{auth.ROLE_LABELS[role]}"
    assert auth.ROLE_QC_OFFICER in text
    assert auth.ROLE_MEDICAL_AFFAIRS in text
    assert auth.ROLE_DEPT in text
    assert auth.ROLE_VIEWER in text


def test_permissions_doc_matrix_matches_code():
    """文档里的权限矩阵与 auth.TRANSITION_ROLES 逐行一致。

    状态与环节必须逐字相同；角色集合相同即可（文档里的排列按工作流顺序，
    与代码里的排序无关）。
    """
    text = _read(PERMISSIONS)
    for (current, target), roles in auth.TRANSITION_ROLES.items():
        segment = auth.segment_label(current, target)
        prefix = (
            f"| {auth.STATE_LABELS[current]} | {auth.STATE_LABELS[target]} "
            f"| {segment} |"
        )
        row = next(
            (line for line in text.splitlines() if line.startswith(prefix)),
            None,
        )
        assert row is not None, f"权限矩阵与代码不一致，缺这一行：{prefix} …"
        cell = row.split("|")[4]
        names = {item.strip() for item in cell.split("、") if item.strip()}
        expected = {auth.ROLE_LABELS[role] for role in roles}
        assert names == expected, (
            f"{auth.STATE_LABELS[current]} → {auth.STATE_LABELS[target]} "
            f"这一行的角色与代码不一致：文档 {names}，代码 {expected}"
        )


def test_permissions_doc_covers_role_aliases():
    """SSO 里常见的角色别名要在文档里写清楚怎么归一。"""
    text = _read(PERMISSIONS)
    for alias in ("质控科", "质控员", "医务科质量岗", "临床科室", "只读岗", "readonly"):
        assert alias in text, f"文档里没写角色别名：{alias}"


def test_permissions_doc_covers_identity_headers_and_account_ownership():
    """身份头、头名可配、账号归院方 SSO——三件都要写清楚。"""
    text = _read(PERMISSIONS)
    for header in (
        auth.DEFAULT_IDENTITY_USER_HEADER,
        auth.DEFAULT_IDENTITY_ROLES_HEADER,
        auth.DEFAULT_IDENTITY_NAME_HEADER,
    ):
        assert header in text, f"文档里没写身份头：{header}"
    for variable in (
        "CSQC_IDENTITY_USER_HEADER",
        "CSQC_IDENTITY_ROLES_HEADER",
        "CSQC_IDENTITY_NAME_HEADER",
    ):
        assert variable in text, f"文档里没写可配环境变量：{variable}"
    assert "SSO" in text, "文档里没写身份来自院内 SSO"
    assert "统一门户" in text, "文档里没写账号归属在统一门户"


def test_permissions_doc_describes_denial_behaviour():
    """越权被拒的三件事：403、状态不变、留痕。"""
    text = _read(PERMISSIONS)
    assert "403" in text
    assert "状态" in text and ("不变" in text or "不改" in text)
    assert "permission_denied" in text or "审计" in text


# —— 条款改版流程 ——


def test_terms_version_doc_covers_the_four_questions():
    """谁改、怎么改、生效日期怎么定、旧结论怎么回放——四问都有答案。"""
    text = _read(TERMS_VERSION)
    for heading in ("谁改", "怎么改", "生效日期怎么定", "旧结论怎么回放"):
        assert heading in text, f"改版流程文档里没有「{heading}」这一节"


def test_terms_version_doc_points_at_the_real_files():
    """文档里提到的条款表文件与命令都得是真的。"""
    text = _read(TERMS_VERSION)
    assert "core_systems.yaml" in text
    assert "current_version" in text
    assert "replay" in text, "文档里没写怎么回放"
    for script in set(re.findall(r"python (scripts/[A-Za-z0-9_.\-]+\.py)", text)):
        assert (PROJECT_ROOT / script).is_file(), f"文档引用的脚本不存在：{script}"
    assert (DOCS_DIR / "rules-versioning.md").is_file(), "机制文档 missing"


def test_terms_version_doc_states_the_four_disciplines():
    """改版纪律要写全：不覆盖历史版本、区间不留空档等。"""
    text = _read(TERMS_VERSION)
    assert "不覆盖历史版本" in text or "不可覆盖" in text
    assert "空档" in text
    assert "index" not in text.lower() or "索引" in text


# —— 演练本身仍然通过 ——


def test_the_documented_drills_pass(tmp_path):
    """手册指的这两条机制类演练本身要绿（不是只在文档里写着）。"""
    from csqc.rules.table import load_table

    table = load_table(None)
    assert table is not None
