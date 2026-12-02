"""条款表结构校验的验收。

这组测试守三件事：

1. **条款表本身合规**——R1–R15 可判定、R16–R18 判不了，字段齐全、依赖边指向
   已登记节点、时间字段在可比白名单内；
2. **依据可溯源**——每条条款的原文摘录都能在官方原文里逐字找到，文号与
   依据文件路径与语料元数据一致；
3. **校验器真的会拦人**——把条款表改坏时，报错必须指出**哪个字段**不对，
   而不是一句 ``invalid yaml``。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from csqc.rules.schema import (
    OPERATOR_LABELS,
    RELATIONS,
    TIME_FIELDS,
    RuleTableError,
    load_raw_table,
    load_rule_table,
    validate,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TABLE_PATH = PROJECT_ROOT / "src" / "csqc" / "rules" / "core_systems.yaml"


def _repo_root() -> Path:
    """向上找到带 ``domain/corpus/records`` 的仓库根。"""
    for parent in Path(__file__).resolve().parents:
        if (parent / "domain" / "corpus" / "records").is_dir():
            return parent
    raise AssertionError("找不到 domain/corpus/records 目录，语料溯源无法校验")


def _raw_table() -> Dict[str, Any]:
    """条款表的原始 YAML 数据。"""
    return load_raw_table(TABLE_PATH)


def _strip_spaces(text: str) -> str:
    """去掉全部空白，便于跨行比对原文摘录。"""
    return "".join(text.split())


@pytest.fixture(scope="module")
def table():
    return load_rule_table(TABLE_PATH)


# —— 条款表本身合规 ——


def test_table_loads_with_expected_shape(table):
    assert table.version, "条款表必须有版本号"
    assert table.basis.get("doc_number"), "必须声明依据文号"
    assert table.basis.get("source_file"), "必须声明依据文件路径"
    assert len(table.rules) == 15, "R1–R15 共 15 条可判定规则"
    assert len(table.undecidable) == 3, "R16–R18 共 3 条判不了条目"


def test_rule_codes_are_complete_and_unique(table):
    codes = [rule.rule_code for rule in table.rules]
    assert codes == [f"R{index}" for index in range(1, 16)], "条款号应是 R1–R15 连续无缺"
    undecidable_codes = [item.rule_code for item in table.undecidable]
    assert undecidable_codes == ["R16", "R17", "R18"]
    assert not set(codes) & set(undecidable_codes), "同一条款不能既可判定又判不了"


def test_every_rule_declares_clause_quote_and_basis(table):
    for rule in table.rules:
        assert rule.title, f"{rule.rule_code} 缺标题"
        assert rule.clause, f"{rule.rule_code} 缺条款定位"
        assert rule.clause_quote, f"{rule.rule_code} 缺原文摘录"
        assert rule.basis_clause.startswith(rule.clause)
        assert rule.operator in OPERATOR_LABELS, f"{rule.rule_code} 算子不在白名单内"


def test_every_rule_declares_scope_and_effective_date(table):
    for rule in table.rules:
        assert rule.applicable_depts, f"{rule.rule_code} 缺适用范围"
        assert rule.effective_from, f"{rule.rule_code} 缺生效日期"
        assert rule.effective_from >= "2018-11-01", f"{rule.rule_code} 生效日期早于文件发布"
        assert rule.effective_to is None or rule.effective_to > rule.effective_from


def test_dependencies_point_to_registered_nodes(table):
    for rule in table.rules:
        for edge in rule.edges:
            assert edge.left_node_kind in table.nodes, (
                f"{rule.rule_code} 的依赖边左端 {edge.left_node_kind} 未登记"
            )
            assert edge.right_node_kind in table.nodes, (
                f"{rule.rule_code} 的依赖边右端 {edge.right_node_kind} 未登记"
            )
            assert edge.relation in RELATIONS
            assert edge.left_time_field in TIME_FIELDS
            assert edge.right_time_field in TIME_FIELDS


def test_node_labels_are_unique(table):
    labels = [node.label for node in table.nodes.values()]
    assert len(labels) == len(set(labels)), "归位表按标签取节点，标签必须唯一"
    for node in table.nodes.values():
        assert node.label, f"节点 {node.node_kind} 缺标签"
        assert node.time_field in TIME_FIELDS, f"节点 {node.node_kind} 时间字段不可比"


def test_operators_have_their_required_parameters(table):
    for rule in table.rules:
        params = rule.params
        if rule.operator == "frequency":
            assert params.get("window"), f"{rule.rule_code} 频次算子缺切窗口径"
            assert params.get("count_node_kind") in table.nodes
            assert params.get("thresholds") or params.get("staff_level_thresholds")
        elif rule.operator == "deadline":
            assert isinstance(params.get("max_minutes"), int)
            assert params["max_minutes"] > 0
        elif rule.operator == "multisign":
            assert len(params.get("roles", [])) >= 2, "双签至少两个角色"
            assert params.get("source_node_kind") in table.nodes
        elif rule.operator == "conditional":
            branches = params.get("trigger_when", {}).get("any_of", [])
            assert branches, f"{rule.rule_code} 条件触发链缺触发条件"
            for branch in branches:
                _assert_branch_registered(table, rule.rule_code, branch)


def _assert_branch_registered(table, rule_code, branch):
    """条件分支要么用已登记的上下文字段触发，要么用已登记的制度节点事件触发。"""
    has_field = bool(branch.get("field"))
    has_event = bool(branch.get("event_node_kind"))
    assert has_field != has_event, (
        f"{rule_code} 的条件分支必须且只能声明 field 与 event_node_kind 之一"
    )
    if has_field:
        assert table.context_field(branch["field"]) is not None, (
            f"{rule_code} 的条件字段 {branch['field']} 未登记"
        )
    else:
        assert branch["event_node_kind"] in table.nodes, (
            f"{rule_code} 的事件触发节点 {branch['event_node_kind']} 未登记"
        )


def test_trigger_fields_are_registered_context_fields(table):
    """触发 / 豁免字段必须在 context_fields 里登记，否则字段缺失时说不出缺什么。"""
    known = {item.field for item in table.context_fields}
    for rule in table.rules:
        params = rule.params
        exempt = params.get("exempt_when")
        if exempt:
            assert exempt["field"] in known, f"{rule.rule_code} 豁免字段未登记"
        trigger = params.get("trigger_when")
        if isinstance(trigger, dict) and "field" in trigger and "any_of" not in trigger:
            assert trigger["field"] in known, f"{rule.rule_code} 触发字段未登记"
        for branch in (trigger or {}).get("any_of", []) if isinstance(trigger, dict) else []:
            if branch.get("field"):
                assert branch["field"] in known
            else:
                assert branch.get("event_node_kind") in table.nodes


def test_inversion_rules_keep_the_legacy_operator_alias(table):
    """历史代码用 ``partial_order`` 取偏序规则，别名必须仍然认。"""
    assert len(table.rules_by_operator("partial_order")) == len(
        table.rules_by_operator("inversion")
    )
    assert table.rules_by_operator("partial_order")


# —— 依据可溯源 ——


def test_clause_quotes_are_verbatim_in_the_official_text(table):
    """每条原文摘录都要能在官方原文里逐字找到——抄错条款号或抄错原文，测试即红。"""
    repo_root = _repo_root()
    source = repo_root / table.basis["source_file"]
    assert source.exists(), f"依据文件不存在：{source}"
    text_path = source.with_suffix(".txt")
    assert text_path.exists(), f"缺原文纯文本副本：{text_path}"
    corpus = _strip_spaces(text_path.read_text(encoding="utf-8"))

    checked = 0
    for rule in table.rules:
        quote = _strip_spaces(rule.clause_quote)
        assert quote, f"{rule.rule_code} 原文摘录为空"
        assert quote in corpus, f"{rule.rule_code} 的原文摘录在官方原文中找不到"
        checked += 1
    for item in table.undecidable:
        if not item.clause_quote:
            continue
        quote = _strip_spaces(item.clause_quote)
        assert quote in corpus, f"{item.rule_code} 的原文摘录在官方原文中找不到"
        checked += 1
    assert checked == 17, "R1–R15 与 R16/R17 的原文摘录都要逐字命中"


def test_doc_number_matches_corpus_metadata(table):
    """条款表声明的文号要与语料元数据一致，不能手抄错。"""
    repo_root = _repo_root()
    meta_path = repo_root / table.basis["source_file"].replace(
        ".html", ".meta.json"
    )
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert table.basis["doc_number"] == meta["doc_no"]
    assert table.basis["corpus_id"] == meta["id"]
    assert table.basis["source_file"] == meta["file"]


def test_undecidable_entries_explain_why_and_how(table):
    """判不了的条目必须写清「为什么不可判定」与「产品怎么处理」。"""
    for item in table.undecidable:
        assert item.reason, f"{item.rule_code} 没写不可判定的原因"
        assert item.product_behavior, f"{item.rule_code} 没写产品的处理方式"
        assert item.clause, f"{item.rule_code} 没写条款定位"


# —— 校验器真的会拦人 ——


def _expect_issue(raw: Dict[str, Any], keyword: str) -> str:
    """断言校验失败，且错误信息里含指定关键词。"""
    with pytest.raises(RuleTableError) as excinfo:
        validate(raw)
    joined = "\n".join(excinfo.value.issues)
    assert keyword in joined, f"错误信息里没有 {keyword!r}：\n{joined}"
    return joined


def test_missing_required_field_is_reported_with_its_path():
    raw = _raw_table()
    del raw["rules"][0]["clause_quote"]
    joined = _expect_issue(raw, "rules[0].clause_quote")
    assert "缺少必填字段" in joined


def test_unknown_node_in_dependency_is_reported():
    raw = _raw_table()
    raw["rules"][0]["edges"][0]["right_node_kind"] = "no_such_node"
    _expect_issue(raw, "指向未登记的制度节点")


def test_incomparable_time_field_is_reported():
    raw = _raw_table()
    raw["rules"][0]["edges"][0]["left_time_field"] = "created_at"
    _expect_issue(raw, "left_time_field")


def test_unknown_comparable_when_anchor_is_reported():
    raw = _raw_table()
    raw["rules"][0]["edges"][0]["comparable_when"]["anchor"] = "随便什么"
    _expect_issue(raw, "comparable_when.anchor")


def test_non_boolean_same_semantic_group_is_reported():
    raw = _raw_table()
    raw["rules"][0]["edges"][0]["comparable_when"]["same_semantic_group"] = "是"
    _expect_issue(raw, "comparable_when.same_semantic_group")


def test_non_boolean_require_minute_precision_is_reported():
    raw = _raw_table()
    raw["rules"][0]["edges"][0]["comparable_when"]["require_minute_precision"] = "是"
    _expect_issue(raw, "comparable_when.require_minute_precision")


def test_same_semantic_group_contradicting_the_fields_is_reported():
    """声明两侧同族、但字段跨族 —— 声明与字段对不上，条款表加载就该报错。"""
    raw = _raw_table()
    edge = raw["rules"][0]["edges"][0]
    edge["left_time_field"] = "doc_time"
    edge["right_time_field"] = "order_time"
    edge["comparable_when"]["same_semantic_group"] = True
    _expect_issue(raw, "same_semantic_group")


def test_every_edge_in_the_shipped_table_declares_comparable_when():
    """随包分发的条款表里，每条依赖边都写明了可比性条件与理由。"""
    raw = _raw_table()
    edges = [edge for rule in raw["rules"] for edge in rule.get("edges", [])]
    assert edges, "条款表里没有依赖边"
    for edge in edges:
        spec = edge.get("comparable_when")
        assert isinstance(spec, dict), "依赖边没声明 comparable_when"
        assert spec.get("anchor") in ("distinct", "same")
        assert isinstance(spec.get("same_semantic_group"), bool)
        assert isinstance(spec.get("require_minute_precision"), bool)
        assert str(spec.get("note", "")).strip(), "可比性条件没写理由"


def test_duplicate_rule_code_is_reported():
    raw = _raw_table()
    raw["rules"][1]["rule_code"] = raw["rules"][0]["rule_code"]
    _expect_issue(raw, "重复")


def test_bad_effective_range_is_reported():
    raw = _raw_table()
    raw["rules"][0]["effective_to"] = "2018-01-01"
    _expect_issue(raw, "必须晚于 effective_from")


def test_bad_date_format_is_reported():
    raw = _raw_table()
    raw["rules"][0]["effective_from"] = "2018/11/01"
    _expect_issue(raw, "YYYY-MM-DD")


def test_missing_threshold_is_reported():
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R7":
            del rule["params"]["thresholds"]
    _expect_issue(raw, "params.thresholds")


def test_missing_deadline_threshold_is_reported():
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R4":
            # R4 是条件触发链：时限既可能写在条款级，也可能写在分支级，
            # 两处都删掉就该报「这一支的超时标准没写」。
            del rule["params"]["max_minutes"]
            for branch in rule["params"]["trigger_when"]["any_of"]:
                del branch["max_minutes"]
    _expect_issue(raw, "max_minutes")


def test_unregistered_trigger_field_is_reported():
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R4":
            rule["params"]["trigger_when"]["any_of"][0]["field"] = "no_such_field"
    _expect_issue(raw, "未在 context_fields 中登记")


def test_multisign_with_single_role_is_reported():
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R12":
            rule["params"]["roles"] = ["handover_staff"]
    _expect_issue(raw, "至少 2 个签署角色")


def test_multisign_alias_pointing_to_undeclared_role_is_reported():
    """角色别名指向本条款没声明的角色 → 报错（这条别名永远用不上）。"""
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R12":
            rule["params"]["role_aliases"]["代班"] = "no_such_role"
    joined = _expect_issue(raw, "role_aliases")
    assert "不在本条款声明的角色里" in joined


def test_multisign_sign_before_with_unknown_node_is_reported():
    """「报出前」声明指向未登记的制度节点 → 报错。"""
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R10":
            rule["params"]["sign_before"]["node_kind"] = "no_such_node"
    _expect_issue(raw, "sign_before.node_kind")


def test_multisign_sign_before_with_incomparable_time_field_is_reported():
    """「报出前」声明的时间口径不在可比白名单内 → 报错。"""
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R10":
            rule["params"]["sign_before"]["time_field"] = "created_at"
    joined = _expect_issue(raw, "sign_before.time_field")
    assert "report_time" in joined, "错误信息里应列出可比口径白名单"


def test_unknown_operator_is_reported():
    raw = _raw_table()
    raw["rules"][0]["operator"] = "magic"
    _expect_issue(raw, "operator")


def test_duplicate_node_label_is_reported():
    raw = _raw_table()
    raw["nodes"]["surgery_order"]["label"] = raw["nodes"]["preop_discussion"]["label"]
    _expect_issue(raw, "重复")


def test_rule_also_listed_as_undecidable_is_reported():
    raw = _raw_table()
    raw["undecidable"][0]["rule_code"] = raw["rules"][0]["rule_code"]
    _expect_issue(raw, "既可判定又不可判定")


def test_missing_table_file_raises_readable_error(tmp_path):
    with pytest.raises(FileNotFoundError) as excinfo:
        load_rule_table(tmp_path / "nope.yaml")
    assert "条款表不存在" in str(excinfo.value)


def test_copy_of_shipped_table_still_validates():
    """改动前的原始副本也要能过校验——防止校验器只在坏数据上工作。"""
    raw = copy.deepcopy(_raw_table())
    assert validate(raw).version


# —— 条件触发链的分支声明：校验器也要拦人 ——


def _branch_of(raw: Dict[str, Any], rule_code: str, index: int = 0) -> Dict[str, Any]:
    """取条款表里某条条款的第 index 个触发分支。"""
    for rule in raw["rules"]:
        if rule["rule_code"] == rule_code:
            return rule["params"]["trigger_when"]["any_of"][index]
    raise AssertionError(f"条款表里没有 {rule_code}")


def test_branch_without_branch_id_is_reported():
    raw = _raw_table()
    del _branch_of(raw, "R13")["branch_id"]
    _expect_issue(raw, "branch_id")


def test_duplicate_branch_id_is_reported():
    raw = _raw_table()
    branch = _branch_of(raw, "R13", 1)
    branch["branch_id"] = _branch_of(raw, "R13", 0)["branch_id"]
    _expect_issue(raw, "分支标识")


def test_branch_with_both_field_and_event_node_is_reported():
    raw = _raw_table()
    branch = _branch_of(raw, "R4")
    branch["event_node_kind"] = "consult_request"
    _expect_issue(raw, "必须且只能声明一个")


def test_branch_without_field_or_event_node_is_reported():
    raw = _raw_table()
    branch = _branch_of(raw, "R4")
    del branch["field"]
    _expect_issue(raw, "field")


def test_branch_with_unregistered_event_node_is_reported():
    raw = _raw_table()
    branch = _branch_of(raw, "R14")
    branch["event_node_kind"] = "no_such_node"
    _expect_issue(raw, "event_node_kind")


def test_branch_with_non_positive_threshold_is_reported():
    raw = _raw_table()
    _branch_of(raw, "R4")["max_minutes"] = 0
    _expect_issue(raw, "max_minutes")


def test_branch_threshold_can_be_declared_on_the_branch():
    """阈值写在分支上就合法——急 10 分钟 / 普通 1440 分钟就是这么分的。"""
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R4":
            del rule["params"]["max_minutes"]
    validate(raw)


def test_branch_without_threshold_on_a_time_window_is_reported():
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R4":
            del rule["params"]["max_minutes"]
            del rule["params"]["trigger_when"]["any_of"][0]["max_minutes"]
    _expect_issue(raw, "max_minutes")


def test_branch_require_node_kinds_must_be_registered():
    raw = _raw_table()
    _branch_of(raw, "R13")["require_node_kinds"] = ["no_such_node"]
    _expect_issue(raw, "require_node_kinds")


def test_condition_group_must_be_a_non_empty_string():
    raw = _raw_table()
    for rule in raw["rules"]:
        if rule["rule_code"] == "R4":
            rule["params"]["condition_group"] = "  "
    _expect_issue(raw, "condition_group")
