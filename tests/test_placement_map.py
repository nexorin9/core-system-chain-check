"""归位映射表的验收。

这组测试守四件事：

1. **模板码命中** —— 模板码命中最可信，命中即归位，且优先于标题；
2. **段落标题兜底** —— 模板码缺时用标题（先逐字、后包含）兜底；
3. **歧义拒判带候选集** —— 标题同时命中多个节点时**不猜**，交候选集人工挑；
4. **科室范围外剔除** —— 科室不在该制度环节的适用范围内时剔出结论，
   并写明剔除原因（语义对齐参考实现的簇外节点过滤）。

另外守两张表的一致性：归位映射表与条款表互不打架，取数层的内置模板码表
与映射表共有部分逐条一致。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from csqc.graph.placement import (
    OUT_OF_SCOPE,
    PLACED,
    UNCERTAIN,
    UNMATCHED,
    PlacementEngine,
    place_events,
)
from csqc.ingest.base import CANONICAL_TEMPLATE_CODE, TEMPLATE_CODE_NODE_MAP
from csqc.rules.placement_map import (
    DEFAULT_PLACEMENT_MAP_PATH,
    PlacementMap,
    PlacementMapError,
    default_placement_map,
    load_placement_map,
    validate,
)
from csqc.rules.table import load_table

TABLE = load_table()
MAP = default_placement_map(TABLE)


def _engine(**kwargs: Any) -> PlacementEngine:
    """造一个归位引擎。"""
    return PlacementEngine(table=TABLE, **kwargs)


def _shipped_raw() -> Dict[str, Any]:
    """读随包分发的映射表原始结构。"""
    return yaml.safe_load(DEFAULT_PLACEMENT_MAP_PATH.read_text(encoding="utf-8"))


# —— 模板码命中 ——


def test_模板码命中_归到制度节点并带条款出处():
    """模板码命中即归位，依据里带条款号与条款定位。"""
    engine = _engine()

    result = engine.place(template_code="PREOP_DISCUSS")

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.matched_by == "template_code"
    assert result.rule_code == "R1"
    assert result.basis_clause == "八、术前讨论制度 · 第 3 条"
    assert "模板码" in result.basis
    assert "R1" in result.basis
    assert "八、术前讨论制度 · 第 3 条" in result.basis


def test_模板码优先于段落标题_标题含糊也不受影响():
    """模板码命中就不再看标题，哪怕标题同时命中多个节点。"""
    engine = _engine()

    result = engine.place(
        template_code="PREOP_DISCUSS",
        section_title="术前讨论及查房记录",
    )

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.candidates == ("preop_discussion",)


def test_未登记的模板码不乱归_继续走标题兜底():
    """模板码表里没有的码不猜，退回标题兜底。"""
    engine = _engine()

    result = engine.place(
        template_code="NOT_A_REAL_CODE",
        section_title="交接班记录",
    )

    assert result.status == PLACED
    assert result.node_kind == "handover_record"
    assert result.matched_by == "section_title"


# —— 段落标题兜底 ——


def test_段落标题逐字命中():
    """标题与登记的标题线索逐字相等时归位。"""
    engine = _engine()

    result = engine.place(section_title="术前讨论记录")

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.matched_by == "section_title"
    assert "术前讨论记录" in result.basis


def test_段落标题包含命中_关键词兜底():
    """标题里含登记的关键词时也归位（现场导出表常带前后缀）。"""
    engine = _engine()

    result = engine.place(section_title="急诊术前讨论记录")

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.matched_by == "section_title"


def test_文书类型名兜底():
    """导出表里的「文书类型」列也能归位。"""
    engine = _engine()

    result = engine.place(doc_type="交接班记录")

    assert result.status == PLACED
    assert result.node_kind == "handover_record"
    assert result.matched_by == "doc_type"


# —— 歧义拒判 ——


def test_歧义拒判_交出候选集不替人挑():
    """标题同时命中多个节点 → 拒判并交出候选集。"""
    engine = _engine()

    result = engine.place(section_title="术前讨论及查房记录")

    assert result.status == UNCERTAIN
    assert result.is_rejected is True
    assert result.node_kind == ""
    assert "preop_discussion" in result.candidates
    assert "ward_round" in result.candidates
    assert len(result.candidates) >= 2
    assert "归位不确定" in result.basis
    assert "术前讨论记录" in result.basis
    assert "查房记录" in result.basis


def test_歧义候选集顺序确定():
    """同一输入两次归位，候选集顺序一致（按优先级再按节点键）。"""
    engine = _engine()

    first = engine.place(section_title="术前讨论及查房记录")
    second = _engine().place(section_title="术前讨论及查房记录")

    assert first.candidates == second.candidates


# —— 科室范围外剔除 ——


def _map_with_scope(node_kind: str, depts: Any) -> PlacementMap:
    """造一份把某个制度环节限定到指定科室的映射表。

    这正是质控科改表时的动作：改 ``applicable_depts``，别的什么都不用动。
    同一个制度环节的模板码条目与标题条目都要改——适用范围是**制度环节**的
    属性，改漏了结构校验会指名道姓地报出来。
    """
    raw = _shipped_raw()
    for entry in raw["section_titles"]:
        if entry["node_kind"] == node_kind:
            entry["applicable_depts"] = depts
    for entry in raw["template_codes"]:
        if entry["node_kind"] == node_kind:
            entry["applicable_depts"] = depts
    return validate(raw, TABLE)


def test_科室范围外_该制度环节被剔出并写明原因():
    """科室不在适用范围内 → 剔除，写明原因，不进结论。"""
    engine = PlacementEngine(
        table=TABLE,
        placement_map=_map_with_scope("preop_discussion", ["0703"]),
    )

    result = engine.place(template_code="PREOP_DISCUSS", dept_code="0701")

    assert result.status == OUT_OF_SCOPE
    assert result.is_out_of_scope is True
    assert result.is_rejected is False, "剔除不是拒判，也不是违规"
    assert result.node_kind == ""
    assert result.candidates == ()
    assert result.scope_reason, "剔除必须写明原因"
    assert "0701" in result.scope_reason
    assert "术前讨论记录" in result.scope_reason
    assert "已剔除" in result.basis


def test_科室在适用范围内_照常归位():
    """科室在清单里就不剔除。"""
    engine = PlacementEngine(
        table=TABLE,
        placement_map=_map_with_scope("preop_discussion", ["0703", "0701"]),
    )

    result = engine.place(template_code="PREOP_DISCUSS", dept_code="0701")

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.scope_reason == ""


def test_没有科室信息_不剔除_判不了不等于不适用():
    """查不到科室时宁可不剔除，交给条款层的适用范围判定。"""
    engine = PlacementEngine(
        table=TABLE,
        placement_map=_map_with_scope("preop_discussion", ["0703"]),
    )

    result = engine.place(template_code="PREOP_DISCUSS")

    assert result.status == PLACED
    assert result.node_kind == "preop_discussion"
    assert result.scope_reason == ""


def test_按科室名匹配_科室码与科室名都认():
    """适用科室清单里写科室名也能匹配上。"""
    engine = PlacementEngine(
        table=TABLE,
        placement_map=_map_with_scope("preop_discussion", ["骨科"]),
    )

    inside = engine.place(template_code="PREOP_DISCUSS", dept_name="骨科")
    outside = engine.place(template_code="PREOP_DISCUSS", dept_name="普外科")

    assert inside.status == PLACED
    assert outside.status == OUT_OF_SCOPE
    assert "骨科" in outside.scope_reason


def test_主数据科室范围_范围外的制度环节剔出():
    """院内主数据给的科室适用制度清单同样管剔除。"""
    engine = _engine(dept_scope={"GK": ["ward_round"]})

    result = engine.place(template_code="PREOP_DISCUSS", dept_code="GK")

    assert result.status == OUT_OF_SCOPE
    assert "GK" in result.scope_reason
    assert "术前讨论记录" in result.scope_reason


def test_簇外候选先剔后判_歧义变唯一():
    """范围外的候选先剔掉，剩下的唯一就不算歧义了。

    这条语义与参考实现的簇外节点过滤一致：范围外的节点不参与结论，
    但要留下剔除记录。
    """
    engine = PlacementEngine(
        table=TABLE,
        placement_map=_map_with_scope("preop_discussion", ["0703"]),
    )

    result = engine.place(section_title="术前讨论及查房记录", dept_code="0701")

    assert result.status == PLACED, "剔除歧义候选后应唯一归位"
    assert result.node_kind == "ward_round"
    assert result.dropped_candidates == ("preop_discussion",)
    assert result.scope_reason
    assert "已剔除" in result.basis


def test_全部候选都在范围外_整条剔除():
    """候选全被剔掉时状态是剔除，不是拒判。"""
    engine = PlacementEngine(
        table=TABLE,
        placement_map=_map_with_scope(
            "preop_discussion", ["0703"]
        ),
        dept_scope={},
    )
    raw = _shipped_raw()
    for entry in raw["section_titles"]:
        if entry["node_kind"] in ("preop_discussion", "ward_round"):
            entry["applicable_depts"] = ["0703"]
    for entry in raw["template_codes"]:
        if entry["node_kind"] in ("preop_discussion", "ward_round"):
            entry["applicable_depts"] = ["0703"]
    strict = validate(raw, TABLE)
    engine = PlacementEngine(table=TABLE, placement_map=strict)

    result = engine.place(section_title="术前讨论及查房记录", dept_code="0701")

    assert result.status == OUT_OF_SCOPE
    assert result.node_kind == ""
    assert set(result.dropped_candidates) == {"preop_discussion", "ward_round"}
    assert result.scope_reason


# —— 依据不许是空串 ——


@pytest.mark.parametrize(
    "kwargs",
    [
        {"template_code": "PREOP_DISCUSS"},
        {"template_code": "PREOP_DISCUSS", "dept_code": "0701"},
        {"section_title": "术前讨论记录"},
        {"section_title": "术前讨论及查房记录"},
        {"doc_type": "交接班记录"},
        {"doc_type": "某份说不清是什么的单子"},
    ],
)
def test_每条归位结果都带依据(kwargs):
    """归位依据不能是空串——页面要拿它回指。"""
    result = _engine().place(**kwargs)

    assert result.basis.strip(), "归位依据不能为空"
    assert result.scope_reason == "" or result.scope_reason.strip()


def test_归位四态的依据各说各的话():
    """四种状态各自的依据说法固定，页面据此上屏。"""
    engine = _engine()

    placed = engine.place(template_code="PREOP_DISCUSS")
    uncertain = engine.place(section_title="术前讨论及查房记录")
    unmatched = engine.place(doc_type="某份说不清是什么的单子")

    assert placed.status == PLACED and "依据条款" in placed.basis
    assert uncertain.status == UNCERTAIN and "归位不确定" in uncertain.basis
    assert unmatched.status == UNMATCHED and "归不上位" in unmatched.basis


# —— 两张表的一致性 ——


def test_映射表覆盖条款表的每一个制度节点():
    """条款表登记的每个制度节点，映射表里都要有归位线索。"""
    for node_kind, node in TABLE.nodes.items():
        assert node_kind in MAP.by_node, f"{node_kind} 在映射表里没有归位条目"
        assert MAP.by_node[node_kind].rule_code
        assert MAP.by_node[node_kind].basis_clause


def test_映射表登记的节点与条款号都在条款表里():
    """映射表不能指向没登记的节点或不存在的条款号。"""
    rule_codes = {rule.rule_code for rule in TABLE.rules}
    rule_codes |= {item.rule_code for item in TABLE.undecidable}

    for code, entry in MAP.template_codes.items():
        assert entry.node_kind in TABLE.nodes, f"{code} 指向未登记节点"
        assert entry.rule_code in rule_codes, f"{code} 的条款号不在条款表里"

    for entry in MAP.section_titles:
        assert entry.node_kind in TABLE.nodes
        assert entry.rule_code in rule_codes
        assert entry.basis_clause


def test_映射表不丢条款表登记的标准别名():
    """条款表节点的标准类型名与同义别名，映射表里必须都还能命中。"""
    for node_kind, node in TABLE.nodes.items():
        entry = MAP.by_node[node_kind]
        clues = set(entry.exact)
        assert node.label in clues, f"{node_kind} 丢了标准类型名"
        for alias in node.doc_type_aliases:
            assert alias in clues, f"{node_kind} 丢了同义别名 {alias}"


def test_取数层内置模板码表与映射表一致():
    """内置兜底表里的每一条，在映射表里都有一致的一条。"""
    for code, node_kind in TEMPLATE_CODE_NODE_MAP.items():
        entry = MAP.template_codes.get(code)
        assert entry is not None, f"映射表少了模板码 {code}"
        assert entry.node_kind == node_kind, f"模板码 {code} 的制度节点不一致"


def test_规范模板码在共有节点上一致():
    """跨通道比较用的规范模板码，两边算出来的必须一样。"""
    canonical = MAP.canonical_template_codes()
    for node_kind, code in CANONICAL_TEMPLATE_CODE.items():
        assert canonical.get(node_kind) == code, f"{node_kind} 的规范模板码不一致"


# —— 结构校验拦人 ——


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda raw: raw.pop("version"), "version"),
        (lambda raw: raw.pop("basis"), "basis"),
        (lambda raw: raw.pop("template_codes"), "template_codes"),
        (lambda raw: raw.pop("section_titles"), "section_titles"),
        (
            lambda raw: raw["template_codes"].append(
                dict(raw["template_codes"][0])
            ),
            "重复",
        ),
        (
            lambda raw: raw["section_titles"][0].update({"node_kind": "不存在的节点"}),
            "未登记的制度节点",
        ),
        (
            lambda raw: raw["section_titles"][0].update({"rule_code": "R99"}),
            "不在条款表里",
        ),
        (
            lambda raw: raw["section_titles"][0].update({"exact": []}),
            "至少登记一条",
        ),
        (
            lambda raw: raw["section_titles"][1].update(
                {"exact": raw["section_titles"][0]["exact"]}
            ),
            "重复",
        ),
        (
            lambda raw: raw["section_titles"][0].update({"applicable_depts": 123}),
            "applicable_depts",
        ),
        (
            lambda raw: raw["section_titles"][0].update({"priority": "高"}),
            "priority",
        ),
        (
            lambda raw: raw["section_titles"][0].update({"basis_clause": ""}),
            "basis_clause",
        ),
        (
            lambda raw: raw["template_codes"][0].update(
                {"applicable_depts": ["0703"]}
            ),
            "适用范围",
        ),
    ],
)
def test_结构校验拦人并指出出错字段(mutate, expected):
    """改坏了的映射表必须报错，并说清是哪一条的哪个字段。"""
    raw = _shipped_raw()
    mutate(raw)

    with pytest.raises(PlacementMapError) as excinfo:
        validate(raw, TABLE)

    joined = "\n".join(excinfo.value.issues)
    assert expected in joined, joined
    assert excinfo.value.issues, "必须逐条给出可读错误"


def test_映射表文件不存在时报得清楚():
    """路径写错要说清是哪个文件。"""
    with pytest.raises(FileNotFoundError) as excinfo:
        load_placement_map(Path("/tmp/不存在的映射表.yaml"))

    assert "映射表" in str(excinfo.value)


def test_环境变量可指向质控科自己的映射表(tmp_path, monkeypatch):
    """质控科把自己的表放在共享盘上时，用环境变量指过去。"""
    raw = _shipped_raw()
    raw["version"] = "2026.12.02"
    path = tmp_path / "placement_map.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    monkeypatch.setenv("CSQC_PLACEMENT_MAP_PATH", str(path))

    loaded = default_placement_map(TABLE)
    assert loaded.version == "2026.12.02"
    assert loaded is default_placement_map(TABLE), "同一路径应复用缓存"


# —— 端到端：真实形态批次清单走一遍归位 ——


def test_真实批次清单_每条文书都有依据():
    """真样本走一遍归位，每条都带得住依据。"""
    from csqc.ingest.file_drop import read_batch

    project_root = Path(__file__).resolve().parent.parent
    result = read_batch(project_root / "tests" / "samples" / "batch_sample.xlsx", TABLE)

    placements = place_events(result.events, TABLE, visit_depts=result.visit_depts)

    assert placements
    for doc_id, placement in placements.items():
        assert placement.basis.strip(), f"{doc_id} 的归位依据是空串"

    by_doc = {event.doc_id: event for event in result.events}
    preop = [
        placement
        for doc_id, placement in placements.items()
        if by_doc[doc_id].node_kind == "preop_discussion"
    ]
    assert preop, "样本里应当有术前讨论记录"
    assert all(item.node_kind == "preop_discussion" for item in preop)
    assert all(item.rule_code == "R1" for item in preop)


def test_住院科室随批次带进来_范围外的文书不参与判定():
    """批次清单里的抽查科室要真正管到归位上（不是只挂着没用）。"""
    from csqc.ingest.file_drop import read_batch

    project_root = Path(__file__).resolve().parent.parent
    result = read_batch(project_root / "tests" / "samples" / "batch_sample.xlsx", TABLE)
    strict = _map_with_scope("preop_discussion", ["0703"])

    placements = place_events(
        result.events,
        TABLE,
        engine=PlacementEngine(table=TABLE, placement_map=strict),
        visit_depts=result.visit_depts,
    )

    by_doc = {event.doc_id: event for event in result.events}
    dropped = [
        placement
        for doc_id, placement in placements.items()
        if by_doc[doc_id].node_kind == "preop_discussion"
        and placement.status == OUT_OF_SCOPE
    ]
    assert dropped, "科室不在范围内的术前讨论文书应被剔出"
    assert all("已剔除" in item.basis for item in dropped)
    assert all(item.scope_reason for item in dropped)
