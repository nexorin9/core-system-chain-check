"""合成压力集的验收测试。

本文件守三件事：

1. **规模够大**：住院 / 文书事件 / 医嘱 / 危急值四类产物达到压力集需要的量级；
2. **样本够真**：四类时序问题样本每类 ≥40 例，缺字段样本占比 ≥15%，
   真实形态的脏点（多表头、合并单元格、尾随空列、脏行、日期为文本、
   住院号补零与科学计数法、GB18030 生僻字）都掺进去了；
3. **隔离没破**：``tests/stress/`` 的产物不参与通过判定，
   ``tests/gold/`` 的条数与哈希不受合成数据集任务影响。

同 seed 重跑必须**逐字节一致**（哈希清单可复核），因此这些断言不依赖
「跑一次就算过」。
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
SYNTH_DIR = PROJECT_ROOT / "tests" / "stress" / "synth"
GOLD_DIR = PROJECT_ROOT / "tests" / "gold"
PROVENANCE_DOC = PROJECT_ROOT / "docs" / "data-provenance.md"

#: 压力集产物清单（缺一即视为生成器没落全）。
EXPECTED_FILES = (
    "visits.csv",
    "doc_events.csv",
    "orders.csv",
    "critical_results.csv",
    "labels.csv",
    "context_gaps.csv",
    "batch_export.xlsx",
    "batch_export_gb18030.csv",
    "MANIFEST.sha256",
)

#: 四类必检的时序问题样本（任务口径：每类 ≥40 例）。
REQUIRED_INVERSION_TYPES = (
    "preop_after_order",
    "consult_over_24h",
    "critical_missing_recheck",
    "ward_round_insufficient",
)

#: 规模下限。
MIN_VISITS = 300
MIN_DOCS = 12000
MIN_ORDERS = 4000
MIN_CRITICALS = 600
MIN_INVERSION_PER_TYPE = 40
MIN_GAP_RATIO = 0.15

#: 住院号占位形态。
VISIT_ID_RE = re.compile(r"^<SYNTH_VISIT_(\d+)>$")

#: 身份证号形态（18 位，含 X 结尾）。
ID_CARD_RE = re.compile(r"\b\d{17}[\dXx]\b")

#: 裸数字住院号（合成数据里不该出现的形态）。
PLAIN_VISIT_RE = re.compile(r"^\d{6,}$")


def _load_script(module_name: str):
    """按路径加载 scripts/ 下的模块（脚本不是安装包，不能直接 import）。"""
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(
        module_name, SCRIPTS_DIR / f"{module_name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _read_csv(path: Path) -> List[Dict[str, str]]:
    """读一份 UTF-8 CSV（首行表头）。"""
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _sha256(path: Path) -> str:
    """文件的 sha256。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def synth_core():
    """合成数据集生成核心模块。"""
    return _load_script("synth_core")


@pytest.fixture(scope="module")
def visits() -> List[Dict[str, str]]:
    """住院根实体。"""
    return _read_csv(SYNTH_DIR / "visits.csv")


@pytest.fixture(scope="module")
def doc_events() -> List[Dict[str, str]]:
    """文书事件。"""
    return _read_csv(SYNTH_DIR / "doc_events.csv")


@pytest.fixture(scope="module")
def orders() -> List[Dict[str, str]]:
    """医嘱。"""
    return _read_csv(SYNTH_DIR / "orders.csv")


@pytest.fixture(scope="module")
def criticals() -> List[Dict[str, str]]:
    """危急值结果。"""
    return _read_csv(SYNTH_DIR / "critical_results.csv")


@pytest.fixture(scope="module")
def labels() -> List[Dict[str, str]]:
    """时序问题样本标签。"""
    return _read_csv(SYNTH_DIR / "labels.csv")


@pytest.fixture(scope="module")
def gaps() -> List[Dict[str, str]]:
    """上下文字段缺失清单。"""
    return _read_csv(SYNTH_DIR / "context_gaps.csv")


# —— 产物齐全 ——


def test_all_expected_products_exist():
    """生成器必须把全套产物落齐（含哈希清单）。"""
    missing = [name for name in EXPECTED_FILES if not (SYNTH_DIR / name).exists()]
    assert not missing, f"合成数据集缺少产物：{missing}；先跑 scripts/gen_dataset.py"


def test_manifest_matches_files_on_disk():
    """哈希清单必须与磁盘上的产物逐个对上（产物没被手改过）。"""
    lines = [
        line
        for line in (SYNTH_DIR / "MANIFEST.sha256")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert lines, "哈希清单是空的"
    listed = {}
    for line in lines:
        digest, _, name = line.partition("  ")
        listed[name] = digest
    assert set(listed) == set(EXPECTED_FILES) - {"MANIFEST.sha256"}
    for name, digest in listed.items():
        assert _sha256(SYNTH_DIR / name) == digest, f"{name} 与哈希清单不一致"


# —— 规模 ——


def test_visit_count_meets_scale(visits):
    """住院例数达到压力集规模。"""
    assert len(visits) >= MIN_VISITS, f"住院只有 {len(visits)} 例，下限 {MIN_VISITS}"


def test_doc_event_count_meets_scale(doc_events):
    """文书事件条数达到压力集规模。"""
    assert len(doc_events) >= MIN_DOCS, f"文书事件只有 {len(doc_events)} 条，下限 {MIN_DOCS}"


def test_order_count_meets_scale(orders):
    """医嘱条数达到压力集规模。"""
    assert len(orders) >= MIN_ORDERS, f"医嘱只有 {len(orders)} 条，下限 {MIN_ORDERS}"


def test_critical_count_meets_scale(criticals):
    """危急值条数达到压力集规模。"""
    assert len(criticals) >= MIN_CRITICALS, f"危急值只有 {len(criticals)} 条，下限 {MIN_CRITICALS}"


# —— 样本构成 ——


def test_four_inversion_types_each_have_enough_samples(labels):
    """四类时序问题样本每类 ≥40 例。"""
    counts = Counter(label["inversion_type"] for label in labels)
    for inversion_type in REQUIRED_INVERSION_TYPES:
        assert counts.get(inversion_type, 0) >= MIN_INVERSION_PER_TYPE, (
            f"{inversion_type} 只有 {counts.get(inversion_type, 0)} 例，"
            f"下限 {MIN_INVERSION_PER_TYPE}"
        )


def test_inversion_labels_carry_rule_code_and_detail(labels):
    """每条标签都要带条款号与可核对的说明（否则只是编号）。"""
    assert labels, "标签清单是空的"
    for label in labels:
        assert label["rule_code"], f"标签缺条款号：{label}"
        assert label["detail"], f"标签缺说明：{label}"
        assert VISIT_ID_RE.match(label["visit_no"]), label


def test_missing_field_ratio_meets_floor(visits, gaps):
    """缺字段样本占比 ≥15%（口径：至少缺一个上下文字段的住院数 / 总住院数）。"""
    assert gaps, "缺字段清单是空的"
    gap_visits = {gap["visit_no"] for gap in gaps}
    ratio = len(gap_visits) / len(visits)
    assert ratio >= MIN_GAP_RATIO, (
        f"缺字段住院占比 {ratio:.1%}（{len(gap_visits)}/{len(visits)}），"
        f"下限 {MIN_GAP_RATIO:.0%}"
    )


def test_gap_fields_cover_the_four_required_context_fields(gaps):
    """四类必检缺字段都要有样本：急诊豁免 / 会诊紧急度 / 手术分级 / 通知事件源。"""
    fields = {gap["field"] for gap in gaps}
    for required in (
        "emergency_surgery_flag",
        "consult_urgency",
        "surgery_grade",
        "critical_notify_source",
    ):
        assert required in fields, f"缺字段样本里没有 {required}"


def test_missing_context_is_actually_blank_in_visits(visits):
    """缺字段必须表现为「值就是空的」，不能是别的值（否则会被当成取值为否）。"""
    blanks = 0
    for visit in visits:
        for field in (
            "emergency_surgery_flag",
            "consult_urgency",
            "surgery_grade",
        ):
            if visit.get(field, "") == "":
                blanks += 1
    assert blanks > 0, "visits.csv 里没有空的上下文字段，缺字段样本没落到位"


def test_critical_notify_source_gap_shows_up_as_empty_staff(doc_events):
    """危急值通知事件源缺失要表现为通知文书工号为空。"""
    notify_rows = [
        row for row in doc_events if row["template_code"] == "CRITICAL_NOTIFY"
    ]
    assert notify_rows, "没有危急值通知文书"
    empty_staff = [row for row in notify_rows if row["staff_code"] == ""]
    assert empty_staff, "危急值通知文书里没有工号为空的样本（事件源缺失没落到位）"


# —— 可复现 ——


def test_same_seed_reproduces_identical_products(tmp_path):
    """同 seed 重跑必须逐字节一致（哈希清单全等）。"""
    out_dir = tmp_path / "synth"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "gen_dataset.py"),
            "--visits",
            "300",
            "--seed",
            "42",
            "--out",
            str(out_dir),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"生成器退出码 {result.returncode}：{result.stderr}"
    produced = (out_dir / "MANIFEST.sha256").read_text(encoding="utf-8")
    committed = (SYNTH_DIR / "MANIFEST.sha256").read_text(encoding="utf-8")
    assert produced == committed, "同 seed 重跑的哈希清单与仓库内产物不一致"


def test_different_seed_produces_different_products(tmp_path):
    """换 seed 必须换产物（否则「一致」只是常量没变）。"""
    out_dir = tmp_path / "synth"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "gen_dataset.py"),
            "--visits",
            "300",
            "--seed",
            "7",
            "--out",
            str(out_dir),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    produced = (out_dir / "MANIFEST.sha256").read_text(encoding="utf-8")
    committed = (SYNTH_DIR / "MANIFEST.sha256").read_text(encoding="utf-8")
    assert produced != committed, "换 seed 后产物完全一样，随机源没起作用"


# —— 真实形态的脏点 ——


def test_batch_export_has_real_world_dirty_shapes():
    """批次投递样例要带齐现场那些脏点。"""
    from openpyxl import load_workbook

    workbook = load_workbook(SYNTH_DIR / "batch_export.xlsx", data_only=True)
    sheet = workbook.active
    rows = [tuple(row) for row in sheet.iter_rows(values_only=True)]
    merged = list(sheet.merged_cells.ranges)

    # 多表头：横幅行 + 分组表头行 + 真表头行
    assert "抽查批次明细表" in str(rows[0][0]), "第一行不是标题横幅"
    assert any("批次信息" in str(cell) for cell in rows[1]), "第二行不是分组表头"
    assert "批次号" in rows[2] and "事件类型" in rows[2], "第三行不是真表头"

    # 合并单元格：批次号纵向合并 + 抽查科室按住院合并
    vertical = [
        rng
        for rng in merged
        if rng.min_row != rng.max_row and rng.min_col == rng.max_col
    ]
    assert len(vertical) >= 2, "缺少纵向合并单元格（批次号 / 抽查科室）"

    # 尾随空列：最后一列有内容，但再往右还有带边框的空列
    width = max((len([c for c in row if c is not None]) for row in rows), default=0)
    assert sheet.max_column > width, "没有尾随空列"

    # 脏行：整行为空 / 缺住院号 / 缺事件类型
    blank_rows = [row for row in rows[3:] if all(cell in (None, "") for cell in row)]
    assert len(blank_rows) >= 1, "没有整行为空的脏行"

    # 日期为文本（不是 datetime 对象）
    date_cells = [
        row[3] for row in rows[3:] if row[3] not in (None, "") and isinstance(row[3], str)
    ]
    assert date_cells, "抽查日期没有以文本形态写出"

    # 住院号脏形态：补零与科学计数法
    visit_cells = {
        str(row[1]) for row in rows[3:] if row[1] not in (None, "")
    }
    assert any("E+" in cell for cell in visit_cells), "没有科学计数法形态的住院号"
    assert any(
        len(cell.rsplit("_", 1)[-1].rstrip(">")) > 4 for cell in visit_cells
    ), "没有补零形态的住院号"
    workbook.close()


def test_gb18030_csv_keeps_rare_characters():
    """GB18030 CSV 里的生僻字要能原样解码回来（按 UTF-8 解会炸）。"""
    raw = (SYNTH_DIR / "batch_export_gb18030.csv").read_bytes()
    text = raw.decode("gb18030")
    for char in "㿝㐂䶮":
        assert char in text, f"生僻字 {char} 丢失"


def test_batch_export_is_readable_by_the_delivery_adapter():
    """产物必须能被投递适配层真读出来（脏行计数、合并补齐都要生效）。"""
    from csqc.ingest.file_drop import read_batch_csv, read_batch_xlsx
    from csqc.rules.table import load_table

    table = load_table()
    result = read_batch_xlsx(SYNTH_DIR / "batch_export.xlsx", table)
    assert result.events, "批次 xlsx 没读出任何事件"
    assert result.stats.dirty_rows > 0, "脏行没有被计数"
    assert result.stats.merged_fill_cells > 0, "合并单元格没有向下补齐"
    assert result.stats.trailing_empty_columns > 0, "尾随空列没有被剔除"
    assert result.integrity.ok, f"完整性核对不通过：{result.integrity.summary()}"

    csv_result = read_batch_csv(SYNTH_DIR / "batch_export_gb18030.csv", table)
    assert csv_result.events, "GB18030 CSV 没读出任何事件"


def test_dirty_visit_forms_canonicalize_to_the_same_visit(synth_core):
    """补零与科学计数法两种脏写法要归一到同一个住院号。"""
    canonical = synth_core.canonical_visit_no("<SYNTH_VISIT_1234>")
    assert canonical == "<SYNTH_VISIT_1234>"
    assert (
        synth_core.canonical_visit_no(synth_core.zero_padded_form(1234)) == canonical
    )
    assert (
        synth_core.canonical_visit_no(synth_core.scientific_form(1234)) == canonical
    )


# —— 脱敏 ——


def test_no_patient_identifiers_anywhere():
    """产物里不得出现身份证号形态的数字，也不得出现裸数字住院号。"""
    for path in sorted(SYNTH_DIR.glob("*.csv")):
        text = path.read_text(encoding="utf-8", errors="replace")
        assert not ID_CARD_RE.search(text), f"{path.name} 里有身份证号形态的数字"
    for visit in _read_csv(SYNTH_DIR / "visits.csv"):
        assert VISIT_ID_RE.match(visit["visit_no"]), visit
        assert not PLAIN_VISIT_RE.match(visit["visit_no"]), visit


def test_gb18030_csv_contains_no_patient_identifiers():
    """GB18030 文件同样要过脱敏检查。"""
    text = (SYNTH_DIR / "batch_export_gb18030.csv").read_bytes().decode("gb18030")
    assert not ID_CARD_RE.search(text), "GB18030 文件里有身份证号形态的数字"


# —— 来源登记 ——


def test_provenance_doc_records_sources_and_licenses():
    """数据来源与许可证必须登记成文（断网时也要有）。"""
    assert PROVENANCE_DOC.exists(), "缺少 docs/data-provenance.md"
    text = PROVENANCE_DOC.read_text(encoding="utf-8")
    for section in ("本地合成数据集", "公开数据集来源登记", "断网降级说明", "隔离纪律"):
        assert section in text, f"来源登记缺少「{section}」"
    assert "许可证" in text, "来源登记没有写许可证"
    assert "Synthea" in text, "来源登记没有写公开数据集候选"


def test_provenance_script_works_offline(tmp_path):
    """离线也要产出来源登记文件（内网装不上这个脚本时文档仍然要有）。"""
    out_doc = tmp_path / "data-provenance.md"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "fetch_public_dataset.py"),
            "--offline",
            "--out",
            str(out_doc),
            "--synth-dir",
            str(SYNTH_DIR),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"离线运行失败：{result.stderr}"
    assert out_doc.exists(), "离线运行没有产出文档"
    text = out_doc.read_text(encoding="utf-8")
    assert "公开数据集来源登记" in text
    assert "离线模式" in text


# —— 隔离 ——


def test_generator_does_not_touch_gold_fixtures(tmp_path):
    """跑一遍生成器，``tests/gold/`` 的条数与哈希必须一字不变。"""
    gold_files = sorted(GOLD_DIR.glob("*"))
    before = {path.name: _sha256(path) for path in gold_files if path.is_file()}
    before_lines = len(
        (GOLD_DIR / "gold_set.jsonl").read_text(encoding="utf-8").splitlines()
    )

    out_dir = tmp_path / "synth"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "gen_dataset.py"),
            "--visits",
            "300",
            "--seed",
            "42",
            "--out",
            str(out_dir),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    after = {path.name: _sha256(path) for path in gold_files if path.is_file()}
    assert after == before, "生成器动过 tests/gold/ 下的文件"
    after_lines = len(
        (GOLD_DIR / "gold_set.jsonl").read_text(encoding="utf-8").splitlines()
    )
    assert after_lines == before_lines, "金标准条数被生成器改了"


def test_gold_fixtures_do_not_reference_stress_products():
    """金标准夹具不得引用压力集产物（否则就自证循环了）。"""
    gold_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(GOLD_DIR.glob("*"))
        if path.is_file()
    )
    assert "SYNTH_VISIT" not in gold_text, "金标准里出现了合成数据占位"
    assert "stress/synth" not in gold_text, "金标准里引用了压力集产物路径"

    gold_test = (PROJECT_ROOT / "tests" / "test_gold_fixtures.py").read_text(
        encoding="utf-8"
    )
    assert "gen_dataset" not in gold_test, "金标准对拍测试引用了生成器"
    assert "synth_core" not in gold_test, "金标准对拍测试引用了生成器核心模块"
    assert "stress/synth" not in gold_test, "金标准对拍测试引用了压力集产物"


def test_stress_readme_states_the_isolation_rule():
    """压力集说明必须写清「不参与通过判定」。"""
    readme = (PROJECT_ROOT / "tests" / "stress" / "README.md").read_text(
        encoding="utf-8"
    )
    assert "不参与通过判定" in readme
    assert "tests/gold/" in readme
