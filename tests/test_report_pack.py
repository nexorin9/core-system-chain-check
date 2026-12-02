"""等级评审材料包导出验收。

这组测试守住四件事：

1. **包内文件齐全**——核查表、断点清单、条款表版本快照、判定回放、审计
   摘要、材料清单，一样不少，命名按「周次 + 出具科室」的院内习惯；
2. **每条断点在包内可回指**——条款版本、依据原文、证据文书与原文行号都
   能在包里找到，不是一句「有问题」；
3. **回放口径说清楚**——离线批次与常驻库是两种口径，材料里写明用的是
   哪一种，不把「可复现」说成「按当时留痕回放」；
4. **材料脱敏**——住院号按院内脱敏规则掩码，包内不出现患者姓名与身份证。
"""

from __future__ import annotations

import csv
import io
import json
import re
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from csqc.report.masking import MASK_KEEP_PREFIX
from csqc.report.pack import (
    AUDIT_SUMMARY_COLUMNS,
    DEFAULT_ISSUER,
    PACK_ROLES,
    REPLAY_MODE_RECHECK,
    REPLAY_MODE_RECORDED,
    REPLAY_MATCHED,
    build_review_pack,
    member_name,
    resolve_week_label,
    week_label_for,
)
from csqc.rules.table import load_table

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"

#: 身份证号形态（18 位，末位可能为 X）。
ID_CARD_RE = re.compile(r"\b\d{17}[\dXx]\b")

#: 材料包里必须有的文件角色。
REQUIRED_ROLES = (
    "manifest",
    "check_table",
    "breakpoints",
    "clause_snapshot",
    "replay",
    "audit",
)


@pytest.fixture(scope="module")
def table():
    return load_table()


@pytest.fixture(scope="module")
def pack(table, tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("pack")
    return build_review_pack(
        batch_paths=[SAMPLE],
        out_dir=out_dir,
        table=table,
        exported_at=datetime(2026, 12, 1, 9, 30, 0),
    )


@pytest.fixture(scope="module")
def members(pack):
    """包内文件名 → 成员内容。"""
    with zipfile.ZipFile(pack.pack_path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _role_members(members, role):
    """按角色取出包内文件名。"""
    prefix = next(item[1] for item in PACK_ROLES if item[0] == role)
    return sorted(name for name in members if name.startswith(prefix))


def _snapshot_version(name: str) -> str:
    """从条款表快照文件名里取出版本号。

    文件名形如 ``03_条款表版本快照_2026.12.01_2026-W49_质控科.yaml``。
    """
    parts = name.split("_")
    return parts[2] if len(parts) > 2 else ""


def _csv_rows(text: str):
    return list(csv.reader(io.StringIO(text)))


# --------------------------------------------------------------------------- 包内文件


def test_pack_is_a_zip_named_by_week_and_issuer(pack):
    """材料包是 zip，文件名带周次与出具科室。"""
    assert pack.pack_path.exists()
    assert zipfile.is_zipfile(pack.pack_path)
    assert pack.week_label in pack.pack_path.name
    assert DEFAULT_ISSUER in pack.pack_path.name


def test_pack_contains_every_required_file(members):
    """六类文件一样不少。"""
    for role in REQUIRED_ROLES:
        assert _role_members(members, role), f"材料包缺少 {role} 文件"


def test_member_names_follow_the_hospital_convention(pack, members):
    """文件名 = 序号 + 产物名 + 周次 + 出具科室。"""
    for name in members:
        assert name.startswith(("00_", "01_", "02_", "03_", "04_", "05_"))
        assert pack.week_label in name
        assert pack.issuer in name
    for role in REQUIRED_ROLES:
        expected = member_name(role, pack.week_label, pack.issuer)
        if role == "clause_snapshot":
            # 条款表快照文件名带版本号，其余按固定名。
            assert _role_members(members, role)
            continue
        assert expected in members, f"材料包缺少 {expected}"


def test_week_label_prefers_batch_name_then_export_time():
    """周次：显式指定 > 批次文件名 > 导出时点。"""
    assert resolve_week_label([], datetime(2026, 12, 1), "2026-W40") == "2026-W40"
    assert (
        resolve_week_label([Path("B2026-W48-01.xlsx")], datetime(2026, 12, 1), "")
        == "2026-W48"
    )
    assert resolve_week_label([], datetime(2026, 12, 1), "") == "2026-W49"
    assert week_label_for(datetime(2026, 1, 5)) == "2026-W02"


# --------------------------------------------------------------------------- 条款表版本快照


def test_clause_snapshot_is_a_byte_identical_copy_of_that_version(pack, members):
    """条款表快照逐字复制当时那一版，不重新序列化。"""
    from csqc.rules.loader import load_index

    index = load_index()
    assert index is not None
    names = _role_members(members, "clause_snapshot")
    assert names, "材料包应带条款表版本快照"
    for name in names:
        version = _snapshot_version(name)
        source = next(
            item.path for item in index.versions if item.version == version
        )
        assert members[name] == source.read_bytes(), f"{name} 与源文件不一致"


def test_clause_snapshot_declares_the_used_version(pack, members):
    """快照带的版本号与核查表上标的条款表版本对得上。"""
    names = _role_members(members, "clause_snapshot")
    versions = {_snapshot_version(name) for name in names}
    assert set(pack.clause_versions) <= versions
    assert pack.clause_versions, "材料包应记录用到的条款表版本"


# --------------------------------------------------------------------------- 判定回放


def test_replay_entry_exists_for_every_breakpoint(pack, members):
    """每条断点在回放记录里都有一条，且能对上号。"""
    name = member_name("replay", pack.week_label, pack.issuer)
    payload = json.loads(members[name].decode("utf-8"))

    breakpoints = _csv_rows(
        members[member_name("breakpoints", pack.week_label, pack.issuer)].decode("utf-8")
    )
    header = breakpoints[0]
    index = {column: position for position, column in enumerate(header)}
    rows = breakpoints[1:]
    assert rows, "样例批次至少应有一条断点"

    entries = payload["条目"]
    assert len(entries) == len(rows) == pack.breakpoints
    keyed = {
        (
            entry["住院号（已脱敏）"],
            entry["条款号"],
            entry["证据文书ID"],
        ): entry
        for entry in entries
    }
    for row in rows:
        key = (row[index["visit_no"]], row[index["rule_code"]], row[index["doc_id"]])
        assert key in keyed, f"断点 {key} 在回放记录里没有对应条目"


def test_replay_entry_points_back_to_clause_version_and_evidence(pack, members):
    """每条断点都能回指到条款版本、依据原文与证据文书。"""
    name = member_name("replay", pack.week_label, pack.issuer)
    payload = json.loads(members[name].decode("utf-8"))

    for entry in payload["条目"]:
        assert entry["条款表版本"], "条目必须写明用的哪一版条款表"
        assert entry["依据条款原文"], "条目必须带依据条款原文"
        assert entry["证据文书ID"], "条目必须带证据文书号"
        assert entry["回放状态"], "条目必须带回放状态"
        assert entry["回放说明"], "条目必须写回放说明"
        assert entry["证据"], "条目必须带证据清单"
        first = entry["证据"][0]
        assert first["文书号"], "证据条目必须有文书号"
        assert first["原文行号"], "证据条目必须能点回原文行号"


def test_batch_mode_labels_its_replay_honestly(pack, members):
    """离线批次口径写明是「同版重算核对」，不冒充「按当时留痕回放」。"""
    name = member_name("replay", pack.week_label, pack.issuer)
    payload = json.loads(members[name].decode("utf-8"))
    assert payload["回放方式"] == REPLAY_MODE_RECHECK
    assert "不等同于" in payload["回放口径"]
    assert pack.replay_mode == REPLAY_MODE_RECHECK
    assert pack.replay_counts.get(REPLAY_MATCHED, 0) == pack.breakpoints


def test_manifest_states_the_replay_mode_and_the_statistics(pack, members):
    """材料清单写明回放口径与统计口径。"""
    name = member_name("manifest", pack.week_label, pack.issuer)
    text = members[name].decode("utf-8")
    assert REPLAY_MODE_RECHECK in text
    assert "回放口径" in text
    assert "统计口径" in text
    assert "脱敏" in text
    assert pack.week_label in text
    assert pack.issuer in text
    # 包内每个文件都要在清单里列出来（含清单自己）。
    for member in members:
        assert member in text, f"材料清单没有列出 {member}"


def test_db_mode_replays_against_recorded_history(table, tmp_path):
    """常驻库口径：按当时留痕回放，审计摘要带真实事件。"""
    from csqc.service.worker import JudgeWorker

    db_path = tmp_path / "csqc.db"
    worker = JudgeWorker(db_path=db_path, table=table)
    worker.process_events(
        _sample_events(), source="batch_xlsx", batch_no="B2026-W48-01"
    )

    pack = build_review_pack(db_path=db_path, out_dir=tmp_path / "out", table=table)
    assert pack.replay_mode == REPLAY_MODE_RECORDED
    assert pack.audit_events >= 1

    with zipfile.ZipFile(pack.pack_path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    payload = json.loads(
        members[member_name("replay", pack.week_label, pack.issuer)].decode("utf-8")
    )
    assert payload["回放方式"] == REPLAY_MODE_RECORDED
    assert payload["条目"], "回放记录里应有条目"
    entry = payload["条目"][0]
    assert entry["判定留痕"], "常驻库口径应带判定留痕（快照号 / 结论哈希）"
    assert entry["判定留痕"]["快照号"]
    assert entry["判定留痕"]["结论哈希"]

    audit = _csv_rows(
        members[member_name("audit", pack.week_label, pack.issuer)].decode("utf-8")
    )
    assert audit[0] == list(AUDIT_SUMMARY_COLUMNS)
    assert len(audit) - 1 == pack.audit_events >= 1
    assert audit[1][3], "审计摘要要写清事件类型"


def test_batch_mode_audit_summary_is_header_only_and_says_so(pack, members):
    """离线批次没有审计留痕，摘要表只留表头并在清单里说明。"""
    audit = _csv_rows(
        members[member_name("audit", pack.week_label, pack.issuer)].decode("utf-8")
    )
    assert audit == [list(AUDIT_SUMMARY_COLUMNS)]
    manifest = members[member_name("manifest", pack.week_label, pack.issuer)].decode(
        "utf-8"
    )
    assert "审计留痕只在常驻服务库中记录" in manifest


# --------------------------------------------------------------------------- 脱敏


def test_pack_masks_visit_numbers(pack, members):
    """包内住院号一律掩码。"""
    from csqc.ingest.file_drop import read_batch_xlsx

    raw_visits = {
        event.visit_no for event in read_batch_xlsx(SAMPLE, load_table()).events
    }
    assert raw_visits
    blob = b"\n".join(members.values()).decode("utf-8", errors="ignore")

    # 材料里出现的住院号是**有断点的那几次住院**；合规住院不进断点清单，
    # 材料上根本不出现它的住院号。
    breakpoints = _csv_rows(
        members[member_name("breakpoints", pack.week_label, pack.issuer)].decode("utf-8")
    )
    listed = {row[0] for row in breakpoints[1:]}
    assert listed, "样例批次至少应有一条断点"

    for visit_no in raw_visits:
        assert visit_no not in blob, f"材料里出现了未脱敏的住院号 {visit_no}"
    for masked in listed:
        assert masked in blob
        assert masked.count("*") == len(masked) - MASK_KEEP_PREFIX


def test_pack_carries_no_patient_name_or_id_card(table, tmp_path):
    """源表带姓名与身份证，材料包一个都不许有。"""
    batch = _write_batch_with_phi(tmp_path / "phi_batch.xlsx")
    pack = build_review_pack(
        batch_paths=[batch], out_dir=tmp_path / "out", table=table
    )
    with zipfile.ZipFile(pack.pack_path) as archive:
        blob = b"\n".join(archive.read(name) for name in archive.namelist()).decode(
            "utf-8", errors="ignore"
        )
    assert "张三" not in blob and "李四" not in blob
    assert "110101199003074512" not in blob
    assert not ID_CARD_RE.search(blob), "材料包里不应出现身份证号形态的数字"
    assert "123456" not in blob, "住院号应已脱敏"


def test_pack_never_writes_patient_identifiers_to_disk(table, tmp_path):
    """材料包落在磁盘上的文件同样不含患者信息。"""
    batch = _write_batch_with_phi(tmp_path / "phi_batch.xlsx")
    out_dir = tmp_path / "out"
    pack = build_review_pack(batch_paths=[batch], out_dir=out_dir, table=table)
    assert pack.pack_path.exists()
    for path in out_dir.rglob("*"):
        if not path.is_file() or path.suffix == ".zip":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert "张三" not in text and "110101199003074512" not in text


# --------------------------------------------------------------------------- 边界


def test_empty_batch_produces_a_pack_without_crashing(table, tmp_path):
    """空批次（只有表头）也出得了包。"""
    empty = tmp_path / "empty.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
            "批次号", "住院号", "抽查科室", "抽查日期", "抽查备注",
            "事件类型", "文书时间", "医嘱时间", "事件ID", "记录性质",
        ]
    )
    workbook.save(empty)
    workbook.close()

    pack = build_review_pack(
        batch_paths=[empty], out_dir=tmp_path / "out", table=table
    )
    assert pack.breakpoints == 0
    with zipfile.ZipFile(pack.pack_path) as archive:
        names = archive.namelist()
    for role in REQUIRED_ROLES:
        assert _role_members(dict.fromkeys(names), role)


def test_pack_requires_exactly_one_input(table, tmp_path):
    """两个输入都没给、或都给了，都要报错而不是猜。"""
    with pytest.raises(ValueError):
        build_review_pack(out_dir=tmp_path, table=table)
    with pytest.raises(ValueError):
        build_review_pack(
            batch_paths=[SAMPLE], db_path=tmp_path / "csqc.db", table=table
        )


def test_cli_pack_command_runs(tmp_path):
    """一条命令出材料包。"""
    out_dir = tmp_path / "out"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "pack",
            "--batch",
            str(SAMPLE),
            "--out-dir",
            str(out_dir),
            "--week",
            "2026-W48",
            "--issuer",
            "质控科",
        ],
        cwd=str(PROJECT_ROOT),
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "材料包" in result.stdout
    assert "脱敏" in result.stdout
    assert "回放口径" in result.stdout
    packs = list(out_dir.glob("*.zip"))
    assert len(packs) == 1
    assert "2026-W48" in packs[0].name
    assert "质控科" in packs[0].name


def test_cli_pack_rejects_two_inputs(tmp_path):
    """同时给批次与库要报错，不是二选一之外的第三种行为。"""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "csqc.cli",
            "pack",
            "--batch",
            str(SAMPLE),
            "--db",
            str(tmp_path / "csqc.db"),
            "--out-dir",
            str(tmp_path / "out"),
        ],
        cwd=str(PROJECT_ROOT),
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "二选一" in result.stderr


# --------------------------------------------------------------------------- 夹具


def _write_batch_with_phi(path: Path) -> Path:
    """造一份带「患者姓名 / 身份证号」两列的批次清单。

    现场导出表常带这两列；产品内部结构本来就不收它们，导出材料更不能带。
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
            "批次号", "住院号", "抽查科室", "事件类型", "文书时间", "医嘱时间",
            "事件ID", "患者姓名", "身份证号",
        ]
    )
    sheet.append(
        [
            "B2026-W48-01", "0000123456", "骨科", "术前讨论记录",
            "2026-11-28 09:30:00", None, "DOC-0001", "张三", "110101199003074512",
        ]
    )
    sheet.append(
        [
            None, "0000123456", None, "手术医嘱", None, "2026-11-28 08:00:00",
            "ORD-0001", "张三", "110101199003074512",
        ]
    )
    sheet.append(
        [
            None, "567004", "心脏外科", "术前讨论记录", "2026-11-23 20:00:00",
            None, "DOC-0005", "李四", "310101198807156612",
        ]
    )
    sheet.append(
        [
            None, "567004", None, "手术医嘱", None, "2026-11-23 15:00:00",
            "ORD-0006", "李四", "310101198807156612",
        ]
    )
    workbook.save(path)
    workbook.close()
    return path


def _sample_events():
    """两条会判出倒挂的住院事件。"""
    from csqc.models import VisitDocEvent

    def event(visit_no, doc_id, node_kind, hour, minute=0):
        return VisitDocEvent(
            visit_no=visit_no,
            doc_id=doc_id,
            node_kind=node_kind,
            event_time=datetime(2026, 11, 28, hour, minute),
            staff_code="S001",
            template_code="",
            amend_flag=False,
            source_ref=f"batch_xlsx:sample.xlsx#行{hour}",
        )

    return [
        event("123456", "DOC-0001", "preop_discussion", 9, 30),
        event("123456", "ORD-0001", "surgery_order", 8, 0),
        event("567004", "DOC-0005", "preop_discussion", 20, 0),
        event("567004", "ORD-0006", "surgery_order", 15, 0),
    ]
