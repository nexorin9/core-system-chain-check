"""四角色协作闭环剧本的端到端验收。

这条测试把本产品**协作模型**从判定一路走到关单：

.. code-block:: text

    判定落库 → 质控岗确认 → 医务科开整改单（拿回执号）→ 科室标记整改中
    → 质控岗复核关闭 → 状态回流到页面与审计

验的是四件事：

1. **每一步的状态都对得上** —— 逐步断言断点状态，链走完落在「已关闭」；
2. **每一步都留痕** —— ``audit_log`` 里有判定 / 确认 / 写回 / 越权被拒
   四类事件，操作人写明是谁干的；「整改中」「已关闭」这两段由状态表逐条
   留痕（``updated_by`` / ``updated_at``），不占用审计事件类型；
3. **四条边界守得住** —— 未确认不外发、越权推进被拒（且状态不变）、
   已开单不可撤回、重复开单只出一张单（一个回执号、一次外发）；
4. **剧本可回放、可出材料** —— 同一套剧本能渲染成运行摘要，
   ``scripts/demo_workflow_e2e.py`` 跑一遍就把摘要写到磁盘上。

全程走**真 uvicorn + 真 HTTP**（不是 TestClient 内部打桩）：整改单系统
用本机回环上的真 ``http.server`` 替身（真 HTTP 栈 + 真 ``httpx`` 客户端），
只作测试数据层——院内凭据未开放，正式对接的字段规范与凭据位见
``docs/qc-issue-api.md``。
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Tuple

import httpx
import pytest

from csqc import db
from csqc.audit import (
    AUDIT_CONFIRMED,
    AUDIT_JUDGED,
    AUDIT_PERMISSION_DENIED,
    AUDIT_WRITTEN_BACK,
    fetch_audit,
)
from csqc.ingest.file_drop import read_batch
from csqc.issues.client import QcIssueClient
from csqc.rules.table import load_table
from csqc.service.app import create_app
from csqc.service.bus import EventBus
from csqc.service.worker import JudgeWorker
from csqc.workflow.scenario import (
    Target,
    render_workflow_report,
    run_workflow_scenario,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_BATCH = PROJECT_ROOT / "tests" / "samples" / "batch_sample.xlsx"
DEMO_SCRIPT = PROJECT_ROOT / "scripts" / "demo_workflow_e2e.py"

#: 剧本每一步之后断点该有的状态（顺序与剧本一致）。
EXPECTED_STATE_SEQUENCE = [
    "detected",   # 判定落库
    "detected",   # 边界：未确认就开整改单（被拒）
    "detected",   # 边界：只读岗想确认（被拒）
    "confirmed",  # 质控岗确认
    "confirmed",  # 边界：科室想开整改单（被拒）
    "issued",     # 医务科开整改单
    "issued",     # 幂等：重复开整改单
    "issued",     # 边界：已开单想撤回（被拒）
    "rectifying",  # 科室标记整改中
    "rectifying",  # 边界：科室想自己关单（被拒）
    "closed",     # 质控岗复核关闭
]


@pytest.fixture()
def table():
    """条款表。"""
    return load_table(None)


@pytest.fixture()
def judged(tmp_path, table):
    """判完一批样例的 worker 与断点定位键。"""
    batch = read_batch(SAMPLE_BATCH, table)
    bus = EventBus()
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=bus)
    summary = worker.process_events(
        batch.events,
        source="batch_xlsx",
        batch_no="BATCH-E2E",
        visit_depts=batch.visit_depts,
    )
    assert summary.breakpoints >= 1, "样例批次里应当至少判出一条断点"
    connection = db.init_db(tmp_path / "csqc.db")
    try:
        row = connection.execute(
            """
            SELECT visit_no, rule_code, node_kind, doc_id
              FROM breakpoints ORDER BY id LIMIT 1
            """
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    target = Target(
        visit_no=str(row["visit_no"]),
        rule_code=str(row["rule_code"]),
        node_kind=str(row["node_kind"]),
        doc_id=str(row["doc_id"]),
    )
    return worker, bus, target


@pytest.fixture()
def scenario_result(judged, qc_issue_server):
    """真起服务跑一遍剧本，返回 (结果, 替身, 库路径)。"""
    worker, bus, target = judged
    stub = qc_issue_server(receipt_prefix="QC-E2E-")
    client = QcIssueClient(stub.base_url, "e2e-token", sleep=lambda seconds: None)
    app = create_app(worker=worker, bus=bus, issue_client=client)
    server, port = _serve(app)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15.0) as http:
            result = run_workflow_scenario(
                http,
                target,
                outbound_counter=lambda: len(stub.requests),
            )
    finally:
        server.should_exit = True
        time.sleep(0.3)
    return result, stub, worker.db_path


def _serve(app) -> Tuple[Any, int]:
    """在随机端口真起一个 uvicorn 服务，返回 ``(server, port)``。"""
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn 未能按时启动"
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, port


# —— 主链 ——


def test_four_roles_walk_the_whole_chain(scenario_result):
    """四角色把一条断点从判定推到关闭，每一步状态都对得上。"""
    result, _stub, _db_path = scenario_result
    assert result.passed, "剧本存在未通过项：" + "；".join(result.failures)

    states = [step.state_after for step in result.steps]
    assert states == EXPECTED_STATE_SEQUENCE
    assert result.final_state == "closed"
    assert result.receipt_no.startswith("QC-E2E-")

    # 逐步核对动作与角色：谁在哪一段推的，一眼可查。
    actions = [(step.action, step.actor, step.status_code) for step in result.steps]
    assert ("确认断点", "质控员示例", 200) in actions
    assert ("开整改单", "医务科质量岗示例", 200) in actions
    assert ("标记整改中", "骨科主任示例", 200) in actions
    assert ("复核关闭", "质控员示例", 200) in actions


def test_every_transition_leaves_a_trace(scenario_result):
    """每一步都留痕：审计四类事件 + 状态表的操作人。"""
    result, _stub, db_path = scenario_result
    connection = db.init_db(db_path)
    try:
        events = fetch_audit(connection, visit_no=result.target.visit_no)
        types = [str(item["event_type"]) for item in events]
        assert AUDIT_JUDGED in types, "判定事件没落库"
        assert AUDIT_CONFIRMED in types, "确认事件没落库"
        assert AUDIT_WRITTEN_BACK in types, "写回事件没落库"
        assert types.count(AUDIT_PERMISSION_DENIED) == 3, (
            "三处越权各留一条 permission_denied，实际 "
            f"{types.count(AUDIT_PERMISSION_DENIED)} 条"
        )

        confirmed = [item for item in events if item["event_type"] == AUDIT_CONFIRMED]
        # 操作人记的是「身份头里的名字（角色）」——中文显示名只在报告里出现。
        assert confirmed and "qc-officer-01" in str(confirmed[0]["operator"])
        assert "质控岗" in str(confirmed[0]["operator"])

        written = [item for item in events if item["event_type"] == AUDIT_WRITTEN_BACK]
        assert written and result.receipt_no in str(written[0]["detail"])

        denied = [item for item in events if item["event_type"] == AUDIT_PERMISSION_DENIED]
        assert any("只读" in str(item["detail"]) for item in denied)
        assert any("科室" in str(item["detail"]) for item in denied)

        # 「整改中」「已关闭」两段由状态表逐条留痕，不占用审计事件类型。
        row = connection.execute(
            """
            SELECT state, receipt_no, updated_by FROM breakpoint_state
             WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
            """,
            (
                result.target.visit_no,
                result.target.rule_code,
                result.target.node_kind,
                result.target.doc_id,
            ),
        ).fetchone()
        assert row is not None
        assert str(row["state"]) == "closed"
        assert str(row["receipt_no"]) == result.receipt_no
        assert "qc-officer-01" in str(row["updated_by"])
        assert "质控岗" in str(row["updated_by"])
    finally:
        connection.close()


# —— 四条边界 ——


def test_boundary_unconfirmed_never_reaches_the_issue_system(scenario_result):
    """未确认就开整改单：409，且一个外发请求都不发，状态不变。"""
    result, stub, _db_path = scenario_result
    boundary = next(
        item for item in result.boundaries if item.key == "not_confirmed_no_issue"
    )
    assert boundary.passed, boundary.observed
    # 全程只真正外发过一次（医务科开单那一步）。
    assert len(stub.requests) == 1
    assert result.outbound_requests == 1


def test_boundary_role_violation_is_refused_without_touching_state(scenario_result):
    """越权推进：403，状态一个字节都不改。"""
    result, _stub, _db_path = scenario_result
    for key in ("viewer_cannot_confirm", "dept_cannot_issue", "dept_cannot_close"):
        boundary = next(item for item in result.boundaries if item.key == key)
        assert boundary.passed, f"{key}：{boundary.observed}"


def test_boundary_issued_cannot_be_withdrawn(scenario_result):
    """已开单不可撤回：409，状态停在「已开单」。"""
    result, _stub, _db_path = scenario_result
    boundary = next(
        item for item in result.boundaries if item.key == "issued_no_withdraw"
    )
    assert boundary.passed, boundary.observed
    step = result.step(8)
    assert step.expected_status == 409
    assert step.state_before == "issued" and step.state_after == "issued"


def test_boundary_repeat_issue_creates_one_issue_and_one_receipt(scenario_result):
    """幂等：重复开单只出一张单、一个回执号，不发第二次外发请求。"""
    result, stub, db_path = scenario_result
    boundary = next(
        item for item in result.boundaries if item.key == "idempotent_single_issue"
    )
    assert boundary.passed, boundary.observed
    assert len(stub.requests) == 1

    connection = db.init_db(db_path)
    try:
        rows = connection.execute(
            "SELECT receipt_no FROM issue_receipts WHERE visit_no = ? AND rule_code = ?",
            (result.target.visit_no, result.target.rule_code),
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 1, "回执台账里应当只有一张单"
    assert str(rows[0]["receipt_no"]) == result.receipt_no


# —— 材料 ——


def test_report_renders_the_whole_story(scenario_result):
    """运行摘要把步骤、边界、审计与回执都写清楚。"""
    result, _stub, _db_path = scenario_result
    report = render_workflow_report(
        result,
        environment="本机 uvicorn + 本机回环的整改单系统替身",
        clause_version="2026.12.01",
    )
    assert report.startswith("# ")
    for section in (
        "## 本次验证环境",
        "## 角色分工",
        "## 剧本步骤",
        "## 边界校验",
        "## 审计留痕",
        "## 回执台账",
        "## 结论",
    ):
        assert section in report, f"运行摘要缺少小节：{section}"
    assert "未确认不外发" in report
    assert "越权推进被拒" in report
    assert "已开单不可撤回" in report
    assert "重复开单只出一张单" in report
    assert result.receipt_no in report
    assert "全部按预期走通" in report


def test_demo_script_writes_the_summary_to_disk(tmp_path):
    """演示脚本一条命令跑通整条链，并把运行摘要写到磁盘。"""
    out = tmp_path / "workflow-e2e.md"
    completed = subprocess.run(
        [
            sys.executable,
            str(DEMO_SCRIPT),
            "--db",
            str(tmp_path / "demo.db"),
            "--out",
            str(out),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert out.exists(), "演示脚本没有产出运行摘要"
    text = out.read_text(encoding="utf-8")
    assert "## 剧本步骤" in text
    assert "## 边界校验" in text
    assert "全部按预期走通" in text
    assert "越权推进被拒" in text
