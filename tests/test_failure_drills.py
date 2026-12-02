"""失败与降级演练的验收测试。

守两件事：

1. **六类失败各有一条可重复演练**：视图列改名 / MDM 401 / 批次文件列改名 /
   批次目录不可读 / 出站 429 与 5xx / 出站凭据失效，外加一条恢复演练。
   每条演练都要过现场最关心的五件事——保留上次成功快照、页面顶部标陈旧
   起点、该源标记不可用、其他源不受影响、判定结论未被静默改写。
2. **机制类故障也有可重复的剧本**：条款表改版（`clause_table_version_switched`）
   与页面不刷新（`page_stream_reconnect`）这两条不在服务级降级剧本里——前者
   的对象是**条款表版本**，后者断的是页面自己的长连接——但它们同样是现场会
   遇到的故障，因此在这里各留一条可重复执行的演练。

3. **演练查出来的坑不会再退回去**：本轮演练暴露了三处「静默降级」或
   「陈旧标记不解除」的问题，修完要有回归断言守着：

   * 投递目录读不到却报「本轮无新清单」（等于告诉现场一切正常）；
   * 批次清单列被改名时异常直接抛给调用方，没人接；
   * 源恢复了，页面上的「自 HH:MM 起不可用」还挂着；
   * 陈旧状态下失败原因被吞掉，现场不知道该找谁。

演练台里的「院内库 / 主数据 / 整改单系统」是本机替身（真 ``http.server``
+ 真 ``httpx``，走真实网络路径），只作测试数据层；正式对接仍是 HIS 只读
视图、MDM GET 与整改单系统 POST，凭据走环境变量。
"""

from __future__ import annotations

import os
import shutil
import stat
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from csqc.drills import (
    CLASS_RECOVERY,
    EXPECTATIONS,
    FAILURE_CLASSES,
    DrillOutcome,
    run_all,
    run_scenario,
    scenario_ids,
    write_report,
)
from csqc.ingest.base import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_STALE,
    source_status_message,
)
from csqc.ingest.file_drop import BatchFileAdapter
from csqc.rules.table import load_table
from csqc.service.worker import SOURCE_STALE, JudgeWorker

#: 五条通用核对项（每个失败场景都要过）。
COMMON_CHECKS = tuple(name for name, _detail in EXPECTATIONS)

#: 本文件内新增的两条演练场景标识。
#:
#: 这两条不在 ``src/csqc/drills.py`` 的服务级降级剧本里：前者的对象是
#: **条款表版本**（改版与回放，不是把某个通道打断），后者断的是页面自己的
#: 长连接（不是数据源）。但它们同样是现场会遇到的故障，因此在这里各留一条
#: 可重复执行的剧本——运维手册（``docs/runbook.md``）里每条故障都要能指到
#: 一条演练。
EXTRA_DRILL_IDS: Tuple[str, ...] = (
    "clause_table_version_switched",
    "page_stream_reconnect",
)

#: 批次样例（真实形态）。
SAMPLE_BATCH = Path(__file__).resolve().parent / "samples" / "batch_sample.xlsx"
#: 第二份批次样例：换一批住院，用来做「断线期间产生新断点」。
SECOND_BATCH = Path(__file__).resolve().parent / "samples" / "cluster_batch.xlsx"


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory):
    """跑一遍全部演练场景（模块级跑一次，报告与断言共用）。"""
    workdir = tmp_path_factory.mktemp("failure-drills")
    return run_all(workdir=workdir)


@pytest.fixture()
def table():
    """条款表。"""
    return load_table(None)


# —— 六类失败场景 ——


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
def test_each_failure_class_has_a_passing_drill(outcomes, failure_class):
    """六类失败每类至少一条演练，且全部核对项通过。"""
    matched = [item for item in outcomes if item.failure_class == failure_class]
    assert matched, f"没有覆盖失败类别：{failure_class}"
    for outcome in matched:
        failed = [check.name for check in outcome.checks if not check.passed]
        assert not failed, (
            f"{outcome.scenario_id} 的核对项未通过：{failed}"
        )


@pytest.mark.parametrize("scenario_id", scenario_ids())
def test_scenario_covers_the_five_common_expectations(outcomes, scenario_id):
    """每个场景都逐条核对五件现场最关心的事。"""
    outcome = next(item for item in outcomes if item.scenario_id == scenario_id)
    names = {check.name for check in outcome.checks}
    missing = [name for name in COMMON_CHECKS if name not in names]
    assert not missing, f"{scenario_id} 少核对了：{missing}"


def test_all_scenarios_pass(outcomes):
    """八个场景全部通过（一条不过都不算演练成功）。"""
    failed = [
        f"{item.scenario_id}: "
        + ", ".join(check.name for check in item.checks if not check.passed)
        for item in outcomes
        if not item.passed
    ]
    assert not failed, "未通过的演练：" + "；".join(failed)


def test_scenario_ids_cover_six_failure_classes_plus_recovery(outcomes):
    """场景登记表覆盖六类失败 + 一条恢复演练。"""
    covered = {item.failure_class for item in outcomes}
    for failure_class in FAILURE_CLASSES:
        assert failure_class in covered
    assert CLASS_RECOVERY in covered


def test_unknown_scenario_id_is_rejected():
    """场景 id 写错时点名可选值，不静默跳过。"""
    with pytest.raises(KeyError) as excinfo:
        run_scenario("没有这个场景")
    assert "可选" in str(excinfo.value)


# —— 各场景的关键证据（逐条断言，不只看「通过」） ——


def _outcome(outcomes, scenario_id: str) -> DrillOutcome:
    """按 id 取一个场景的结果。"""
    return next(item for item in outcomes if item.scenario_id == scenario_id)


def test_view_column_renamed_keeps_snapshot_and_marks_stale(outcomes):
    """视图列被改名：保留上次快照、标陈旧、点名 ORA-00904。"""
    outcome = _outcome(outcomes, "his_view_column_renamed")
    checks = {check.name: check for check in outcome.checks}

    assert checks["保留上次成功快照"].passed
    assert "ORA-00904" in outcome.evidence["摘要条"]
    assert outcome.evidence["视图源状态"] == STATUS_STALE
    assert "已按最后快照显示" in outcome.evidence["摘要条"]


def test_mdm_401_marks_stale_and_names_the_token_variable(outcomes):
    """主数据 401：标陈旧、点名 MDM_TOKEN。"""
    outcome = _outcome(outcomes, "mdm_unauthorized")
    assert outcome.evidence["主数据源状态"] == STATUS_STALE
    assert "401" in outcome.evidence["摘要条"]
    assert "MDM_TOKEN" in outcome.evidence["摘要条"]


def test_batch_column_renamed_is_failed_not_silently_ok(outcomes):
    """批次清单列被改名：该源标不可用，提示指向导出模板。"""
    outcome = _outcome(outcomes, "batch_column_renamed")
    assert outcome.evidence["批次源状态"] in (STATUS_FAILED, STATUS_STALE)
    assert "列名被改名" in outcome.evidence["摘要条"]
    assert outcome.evidence["适配器状态"] == STATUS_FAILED


def test_batch_dir_unreadable_is_failed_with_permission_hint(outcomes):
    """投递目录不可读：标不可用并给出权限排查方向。"""
    outcome = _outcome(outcomes, "batch_dir_unreadable")
    assert outcome.evidence["批次源状态"] in (STATUS_FAILED, STATUS_STALE)
    assert "不可读" in outcome.evidence["摘要条"]
    assert "权限" in outcome.evidence["摘要条"]


def test_outbound_throttle_retries_then_queues(outcomes):
    """出站 429：退避重试 4 次后进待重发队列，状态不推进。"""
    outcome = _outcome(outcomes, "qc_issue_rate_limited")
    assert outcome.evidence["错误码"] == "rate_limited"
    assert outcome.evidence["尝试次数"] == 4
    assert outcome.evidence["可重试"] is True
    assert outcome.evidence["本地状态"] == "confirmed"
    assert outcome.evidence["待重发条数"] == 1
    assert "待重发" in outcome.evidence["页面提示"]


def test_outbound_server_error_retries_then_queues(outcomes):
    """出站 5xx：同样退避重试后进待重发队列。"""
    outcome = _outcome(outcomes, "qc_issue_server_error")
    assert outcome.evidence["错误码"] == "service_unavailable"
    assert outcome.evidence["尝试次数"] == 4
    assert outcome.evidence["待重发条数"] == 1


def test_outbound_credential_failure_is_not_queued(outcomes):
    """出站凭据失效：永久错误不进待重发队列，一次即止并点名信息科。"""
    outcome = _outcome(outcomes, "qc_issue_credential_expired")
    assert outcome.evidence["错误码"] == "permission_denied"
    assert outcome.evidence["尝试次数"] == 1
    assert outcome.evidence["可重试"] is False
    assert outcome.evidence["待重发条数"] == 0
    assert "信息科" in outcome.evidence["页面提示"]


def test_recovery_clears_stale_and_catches_up_without_duplicate_issue(outcomes):
    """恢复演练：陈旧标记解除、增量补齐、期间产生的判定不重复建单。"""
    outcome = _outcome(outcomes, "recovery_after_outage")
    checks = {check.name: check for check in outcome.checks}

    assert checks["恢复后陈旧标记解除"].passed
    assert checks["恢复后增量补齐"].passed
    assert checks["期间产生的判定不重复建单"].passed
    assert outcome.evidence["恢复后状态"] == STATUS_OK
    assert outcome.evidence["外发请求数"] == "1 → 1"


def test_report_can_be_written(outcomes, tmp_path):
    """演练报告能写出来，六类失败与恢复演练都在报告里。"""
    report = write_report(outcomes, tmp_path / "failure-drills.md")
    text = report.read_text(encoding="utf-8")
    assert report.exists()
    assert "# 失败与降级演练报告" in text
    for failure_class in FAILURE_CLASSES:
        assert failure_class in text
    assert "恢复演练" in text
    assert f"场景数：{len(outcomes)}" in text


# —— 演练查出来的坑：回归断言 ——


def test_stale_sentence_keeps_the_failure_reason():
    """陈旧状态下失败原因要跟在后面（现场要知道找谁）。"""
    text = source_status_message(
        "his_db_view",
        STATUS_STALE,
        stale_since_text="14:32",
        reason="视图 v_ip_doc 的列被改名或不存在，请核对院内视图规范（ORA-00904）",
    )
    assert text == (
        "数据源 his_db_view 自 14:32 起不可用，已按最后快照显示"
        "｜视图 v_ip_doc 的列被改名或不存在，请核对院内视图规范（ORA-00904）"
    )


def test_stale_sentence_does_not_repeat_itself():
    """调用方已经写了同一句时不重复拼一遍（逐字一致的老规矩不变）。"""
    sentence = source_status_message(
        "his_db_view", STATUS_STALE, stale_since_text="14:32"
    )
    again = source_status_message(
        "his_db_view",
        STATUS_STALE,
        stale_since_text="14:32",
        reason=sentence,
    )
    assert again == sentence
    assert again.count("已按最后快照显示") == 1


def test_recovered_source_clears_stale_marker(tmp_path):
    """源恢复后陈旧起点要清掉（源都好了，页面还挂着「不可用」是骗人）。"""
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=load_table(None))
    worker.mark_source("his_db_view", "ok", "数据源 his_db_view 正常")
    worker.mark_source("his_db_view", SOURCE_STALE, stale_since="14:32")
    assert worker.sources()[-1].stale_since == "14:32"

    worker.mark_source("his_db_view", "ok", "数据源 his_db_view 正常")
    health = worker.sources()[-1]
    assert health.status == STATUS_OK
    assert health.stale_since == ""


def test_batch_adapter_degrades_renamed_column_instead_of_raising(table, tmp_path):
    """批次清单列被改名：适配器降级成取数失败，不把异常抛出去。"""
    from openpyxl import Workbook

    delivery = tmp_path / "batch"
    delivery.mkdir()
    path = delivery / "renamed.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    for index, name in enumerate(
        ["批次号", "病案号", "抽查科室", "事件类型", "文书时间"], start=1
    ):
        sheet.cell(row=1, column=index, value=name)
    workbook.save(path)

    adapter = BatchFileAdapter(delivery, table)
    result = adapter.fetch()
    assert result.status == STATUS_FAILED
    assert result.is_failed
    assert any("列名被改名" in error for error in result.errors)


def test_watcher_marks_source_failed_when_directory_unreadable(tmp_path, table):
    """投递目录读不到：源标成不可用，不能一边读不到一边说「一切正常」。"""
    from csqc.service.watcher import BatchWatcher

    if hasattr(os, "getuid") and os.getuid() == 0:
        pytest.skip("以 root 运行，目录权限读不到的场景无法复现")

    delivery = tmp_path / "batch"
    delivery.mkdir()
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table)
    watcher = BatchWatcher(directory=delivery, table=table, worker=worker, interval=1.0)

    delivery.chmod(0o000)
    try:
        assert watcher.run_once() is None
        health = worker.sources()[-1]
        assert health.source == "batch_xlsx"
        assert health.status == "failed"
        assert "不可读" in health.message
        assert "权限" in health.message
    finally:
        delivery.chmod(stat.S_IRWXU)


def test_watcher_scan_separates_unreadable_from_empty(tmp_path, table):
    """「目录读不到」与「没有新清单」必须是两回事。"""
    from csqc.service.watcher import BatchWatcher

    delivery = tmp_path / "batch"
    delivery.mkdir()
    watcher = BatchWatcher(
        directory=delivery, table=table, worker=JudgeWorker(
            db_path=tmp_path / "csqc.db", table=table
        ),
        interval=1.0,
    )
    scan = watcher.scan()
    assert scan.error == ""
    assert scan.pending == []

    if hasattr(os, "getuid") and os.getuid() == 0:
        pytest.skip("以 root 运行，目录权限读不到的场景无法复现")
    delivery.chmod(0o000)
    try:
        blocked = watcher.scan()
        assert blocked.error
        assert "不可读" in blocked.error
    finally:
        delivery.chmod(stat.S_IRWXU)


# —— 机制类故障：条款表改版 / 页面不刷新 ——


def _index_with_current(tmp_path: Path, current: str):
    """造一个只把指针翻到指定版本的索引（版本文件仍用随包那两份）。"""
    from csqc.rules.loader import RuleTableIndex

    index = RuleTableIndex.load()
    lines = [f'current_version: "{current}"', "versions:"]
    for item in index.versions:
        lines.append(f'  - version: "{item.version}"')
        lines.append(f'    file: "{item.path.name}"')
        lines.append(f'    effective_from: "{item.effective_from}"')
        lines.append(f'    effective_to: {item.effective_to or "null"}')
    index_file = tmp_path / "core_systems.yaml"
    index_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for item in index.versions:
        shutil.copy(item.path, tmp_path / item.path.name)
    return RuleTableIndex.load(index_file)


def _version_event(doc_id: str, node_kind: str, when: str, visit: str = "V001"):
    """造一条事件（改版演练用）。"""
    from csqc.models import VisitDocEvent

    return VisitDocEvent(
        visit_no=visit,
        doc_id=doc_id,
        node_kind=node_kind,
        event_time=datetime.strptime(when, "%Y-%m-%d %H:%M"),
        staff_code="S001",
        template_code="",
        amend_flag=False,
        source_ref=f"batch:{doc_id}",
    )


def test_clause_table_version_switched_drill(tmp_path):
    """演练 `clause_table_version_switched`：条款表改版后的四种表现。

    现场怕的是改版之后**旧结论被新口径冲掉**——等级评审现场指着一条 11 月的
    断点问「你凭什么说它违规」，答不上版本就答不上依据。这条演练盯四件事：

    1. 指针翻到新版后，旧事件仍按旧版判，结论与依据逐字不变；
    2. 改版后新发生的事件按新版判；
    3. 旧结论按当时那版留痕、可回放，库里不冒出第二版；
    4. 早于任何版本生效日的事件进待人工判定队列，不按旧版蒙混。
    """
    from csqc.db import init_db
    from csqc.evidence.indexer import EvidenceTriplet
    from csqc.evidence.snapshot import SnapshotStore, record_judgement
    from csqc.judge.context import build_visit_context
    from csqc.judge.engine import JudgeEngine
    from csqc.judge.verdicts import is_violation
    from csqc.rules.loader import RuleTableIndex

    index = RuleTableIndex.load()
    v1 = index.versions[0]
    v2 = index.versions[1]

    def _events(when: str):
        day = when.split(" ")[0]
        return [
            _version_event("ORD-1", "surgery_order", f"{day} 08:00"),
            _version_event("DOC-1", "preop_discussion", when),
        ]

    def _judge(table_index, when: str):
        engine = JudgeEngine(table_index.current.table, index=table_index)
        context = build_visit_context("V001", _events(when), dept_code="0703")
        return engine.judge_visit(context)

    def _r1(judgement):
        return [
            item
            for item in judgement.verdicts
            if item.rule_code == "R1" and is_violation(item.verdict)
        ]

    # 1) 改版前：11 月那次住院按第 1 版判。
    before = _judge(index, "2026-11-28 09:30")
    assert _r1(before), "术前讨论晚于手术医嘱应判 R1 倒挂"
    assert _r1(before)[0].table_version == v1.version

    # 2) 指针翻到第 2 版：同一次住院的结论一字不改。
    switched = _index_with_current(tmp_path, v2.version)
    after = _judge(switched, "2026-11-28 09:30")
    assert _r1(after), "改版后同一事实仍应判出倒挂"
    assert _r1(after)[0].table_version == v1.version, "旧结论被新版本污染了"
    assert _r1(after)[0].basis_clause == _r1(before)[0].basis_clause

    # 3) 改版后新发生的事件：按第 2 版判。
    newer = _judge(switched, "2026-12-16 09:30")
    assert _r1(newer), "新版生效期内的事件仍应判出倒挂"
    assert _r1(newer)[0].table_version == v2.version

    # 4) 旧结论按当时那版留痕：库里只有第 1 版。
    connection = init_db(tmp_path / "csqc.db")
    store = SnapshotStore(connection)
    violation = _r1(before)[0]
    record = record_judgement(
        store,
        "V001",
        violation,
        v2.table,
        rule=v2.table.rule("R1"),
        version_table=v1.table,
        evidence=(
            EvidenceTriplet(
                doc_id="DOC-1",
                node_kind="preop_discussion",
                relation="precedes",
                event_time="2026-11-28 09:30",
                source_ref="batch:DOC-1",
            ),
        ),
    )
    assert record.table_version == v1.version
    assert store.versions("V001") == [v1.version]

    # 5) 早于任何版本生效日的事件：拒判，不产出断点。
    early = _judge(index, "2018-01-05 09:30")
    assert early.rejects, "没有适用版本时应进待人工判定队列"
    assert not early.breakpoints, "没有适用版本时不得产出断点"
    assert any("没有适用版本的条款表" in item.reason for item in early.rejects)


def _serve_app(app) -> Tuple[Any, int]:
    """在随机端口真起一个 uvicorn 服务，返回 (server, port)。"""
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn 未能按时启动"
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, port


def _sse_frames(lines: Iterator[str]) -> Iterator[Dict[str, Any]]:
    """把 SSE 行流解析成 ``{"id", "event", "data"}`` 帧（心跳注释跳过）。"""
    frame_id = ""
    event = ""
    data: List[str] = []
    for line in lines:
        if line == "":
            if event:
                yield {"id": frame_id, "event": event, "data": "".join(data)}
            frame_id, event, data = "", "", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "id":
            frame_id = value
        elif field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if event:
        yield {"id": frame_id, "event": event, "data": "".join(data)}


def _read_frames(lines: Iterator[str], *, count: int = 0, timeout: float = 15.0):
    """读 SSE 帧：读满 ``count`` 帧或读超时为止（超时不算失败）。"""
    import httpx

    frames: List[Dict[str, Any]] = []
    deadline = time.time() + timeout
    try:
        for frame in _sse_frames(lines):
            frames.append(frame)
            if count and len(frames) >= count:
                break
            if time.time() > deadline:
                break
    except httpx.ReadTimeout:
        pass
    return frames


def _stream_timeout(seconds: float = 10.0):
    """SSE 连接的读写超时（长连接必须有读超时）。"""
    import httpx

    return httpx.Timeout(seconds, connect=5.0, read=seconds, write=5.0, pool=5.0)


def test_page_stream_reconnect_drill(tmp_path, table):
    """演练 `page_stream_reconnect`：页面不刷新时断线期间的事件要补回来。

    现场的表现是「浏览器开着不动，批次的断点没出来」。这条演练走真 uvicorn
    + 真 HTTP 复现它：连上 → 记下游标 → 断开 → 断线期间服务端判出新的断点
    → 带着游标重连 → 那一条必须原样补到，且不重复、不倒序。
    """
    import httpx

    from csqc.ingest.file_drop import read_batch
    from csqc.service.app import create_app
    from csqc.service.bus import EventBus

    bus = EventBus()
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=bus)
    app = create_app(worker=worker, bus=bus)
    server, port = _serve_app(app)
    base_url = f"http://127.0.0.1:{port}"
    try:
        # 先判完第一批，让服务端有事件历史（游标才不是 0）。
        first = read_batch(SAMPLE_BATCH, table).events
        worker.process_events(first, source="batch_xlsx", batch_no="B-FIRST")

        # 第一次连接：拿到 hello 帧与当前游标。
        with httpx.stream(
            "GET", f"{base_url}/api/stream", timeout=_stream_timeout()
        ) as response:
            assert response.status_code == 200
            frames = _read_frames(response.iter_lines(), count=1)
        assert frames and frames[0]["event"] == "hello"
        cursor = int(frames[0]["id"])
        assert cursor > 0, "服务端应已有事件历史"

        # 断开期间：第二批批次入链，判出新断点并推送。
        second = read_batch(SECOND_BATCH, table).events
        summary = worker.process_events(second, source="batch_xlsx", batch_no="B-SECOND")
        assert summary.new_breakpoints > 0, "第二批应判出新断点"
        assert bus.latest_seq() > cursor, "断线期间确实产生了新事件"

        # 带着游标重连：服务端把断线期间那几条补回来。
        with httpx.stream(
            "GET",
            f"{base_url}/api/stream?cursor={cursor}",
            timeout=_stream_timeout(),
        ) as response:
            assert response.status_code == 200
            replayed = [
                frame
                for frame in _read_frames(response.iter_lines(), timeout=15)
                if frame["event"] != "hello"
            ]
        assert replayed, "重连后没有补拉到任何事件"
        seqs = [int(frame["id"]) for frame in replayed]
        assert all(seq > cursor for seq in seqs), "补拉的事件序号必须都大于断线前的游标"
        assert seqs == sorted(seqs), "补拉的事件按序号升序"
        assert len(set(seqs)) == len(seqs), "补拉的事件不重复"
        assert "breakpoints" in {frame["event"] for frame in replayed}, (
            "断线期间判出的新断点没补回来"
        )

        # 补回来的与服务端现在的一致：页面刷新前后看到的断点条数相同。
        with httpx.Client(timeout=20) as client:
            listed = client.get(f"{base_url}/api/breaks").json()
        assert listed["total"] >= summary.new_breakpoints
    finally:
        server.should_exit = True
        time.sleep(0.3)


def test_page_stream_resync_when_cursor_too_old(tmp_path, table):
    """游标太老补不全时，服务端要明说「整屏重取」，不能悄悄少给几条。"""
    import httpx

    from csqc.service.app import create_app
    from csqc.service.bus import EventBus

    # 历史只留 1 条：中间那几条补不回来。
    bus = EventBus(history=1)
    worker = JudgeWorker(db_path=tmp_path / "csqc.db", table=table, bus=bus)
    app = create_app(worker=worker, bus=bus)
    server, port = _serve_app(app)
    base_url = f"http://127.0.0.1:{port}"
    try:
        for index in range(3):
            bus.publish("breakpoints", {"count": index})

        with httpx.stream(
            "GET",
            f"{base_url}/api/stream?cursor=1",
            timeout=_stream_timeout(),
        ) as response:
            assert response.status_code == 200
            frames = _read_frames(response.iter_lines(), timeout=8)
        kinds = [frame["event"] for frame in frames]
        assert "resync" in kinds, f"游标太老时没有给出整屏重取提示：{kinds}"
        payload = json.loads(
            next(frame["data"] for frame in frames if frame["event"] == "resync")
        )
        assert "整屏重取" in payload["reason"]
    finally:
        server.should_exit = True
        time.sleep(0.3)
