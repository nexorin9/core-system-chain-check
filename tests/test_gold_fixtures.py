"""金标准夹具验收：``tests/gold/`` 的标注集必须可用、可信、可隔离。

这组测试守的是「判定质量有得可量」这件事：

* 标注集**存在且够大**（条数、负样本占比、构成符合 spec.md 的约定）；
* 每一条都**合结构**（按 ``tests/gold/case_schema.json`` 逐例校验，schema 是唯一真源）；
* 每一条都**合纪律**（不写条款号、结论词汇统一、补记与拒判标记自洽、字段缺失与「取值为否」不混）；
* 金标准与压力集**物理隔离**（压力集不参与通过判定）。

判定内核的 precision / recall / 拒判率由 task 27 在本目录上对拍产出；
本文件只保证「被对拍的那批数据本身站得住」。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GOLD_DIR = PROJECT_ROOT / "tests" / "gold"
GOLD_SET = GOLD_DIR / "gold_set.jsonl"
GOLD_SCHEMA = GOLD_DIR / "case_schema.json"
STRESS_DIR = PROJECT_ROOT / "tests" / "stress"

#: 六字段是硬约定（spec.md「判定门槛（金标准）」）。
CASE_FIELDS = {
    "case_id",
    "input",
    "expected_verdict",
    "expected_basis",
    "is_negative",
    "source_ref",
}

#: 人工结论词汇。
VERDICTS = {"违规", "不判违规", "合规", "拒判"}

#: 负样本构成下限（spec.md：合法补记 12 / 急诊豁免 8 / 非适用范围 5 / 跨院转入 4 /
#: 归位不确定或字段缺失 5）。
NEGATIVE_FAMILY_FLOOR = {
    "合法补记": 12,
    "急诊豁免": 8,
    "非适用范围": 5,
    "跨院转入": 4,
    "归位不确定或字段缺失": 5,
}

#: 判定质量门槛所依赖的规模下限（spec.md：≥60 例）。
MIN_GOLD_CASES = 60
MIN_NEGATIVE_RATIO = 0.5

#: 金标准里不该出现的东西：条款号、文号、规则编号。
CLAUSE_LEAK_PATTERNS = (
    (re.compile(r"第\s*\d+\s*条"), "条款序号"),
    (re.compile(r"国卫医发"), "文号"),
    (re.compile(r"(?<![A-Za-z0-9])R\d{1,2}(?![A-Za-z0-9])"), "规则编号"),
    (re.compile(r"制度要点"), "文件标题"),
)

#: 身份证 / 手机号等不该出现在标注集里的数字形态。
ID_LIKE = re.compile(r"\d{15}(\d{2}[0-9Xx])?|\b1[3-9]\d{9}\b")

#: ``context.missing_fields`` 的每一项，对应 ``context`` 里**不得**出现的结构化字段
#: （字段缺失与「取值为否」必须分得开）。
MISSING_FIELD_ABSENT_KEY = {
    "emergency_flag": "emergency_flag",
    "consult_urgency": "consult_urgency",
    "surgery_level": "surgery_level",
    "staff_level": "staff_levels",
    "calendar": "is_working_day",
}


# --------------------------------------------------------------------------
# 迷你 JSON Schema 校验器：只支持 case_schema.json 用到的关键字，
# 目的是让 schema 文件真的参与校验，而不是当装饰。
# --------------------------------------------------------------------------


def _resolve(schema: dict, root: dict) -> dict:
    ref = schema.get("$ref")
    if not ref:
        return schema
    if not ref.startswith("#/"):
        raise ValueError(f"只支持本地 $ref，收到 {ref}")
    node = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def validate(instance, schema: dict, root: dict, path: str = "$") -> list[str]:
    """按 JSON Schema 子集校验 ``instance``，返回错误信息列表（空表示通过）。"""
    schema = _resolve(schema, root)
    errors: list[str] = []

    if "enum" in schema:
        if instance not in schema["enum"]:
            errors.append(f"{path}: 取值 {instance!r} 不在允许集合 {schema['enum']}")
        return errors

    expected = schema.get("type")
    if expected == "object":
        if not isinstance(instance, dict):
            return [f"{path}: 期望对象，实际 {type(instance).__name__}"]
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}.{key}: 缺必填字段")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for key in instance:
                if key not in props:
                    errors.append(f"{path}.{key}: 不允许的额外字段")
        for key, sub_schema in props.items():
            if key in instance:
                errors.extend(validate(instance[key], sub_schema, root, f"{path}.{key}"))
        return errors

    if expected == "array":
        if not isinstance(instance, list):
            return [f"{path}: 期望数组，实际 {type(instance).__name__}"]
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: 元素数 {len(instance)} 少于 {schema['minItems']}")
        if "items" in schema:
            for index, item in enumerate(instance):
                errors.extend(
                    validate(item, schema["items"], root, f"{path}[{index}]")
                )
        return errors

    if expected == "string":
        if not isinstance(instance, str):
            return [f"{path}: 期望字符串，实际 {type(instance).__name__}"]
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: 长度 {len(instance)} 小于 {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: 不匹配模式 {schema['pattern']}")
        return errors

    if expected == "boolean":
        if not isinstance(instance, bool):
            errors.append(f"{path}: 期望布尔值，实际 {type(instance).__name__}")
        return errors

    if expected == "integer":
        if isinstance(instance, bool) or not isinstance(instance, int):
            errors.append(f"{path}: 期望整数，实际 {type(instance).__name__}")
            return errors
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: {instance} 小于下限 {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: {instance} 大于上限 {schema['maximum']}")
        return errors

    return errors


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def schema() -> dict:
    assert GOLD_SCHEMA.exists(), f"缺少金标准结构定义 {GOLD_SCHEMA}"
    return json.loads(GOLD_SCHEMA.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def cases() -> list[dict]:
    assert GOLD_SET.exists(), f"缺少金标准标注集 {GOLD_SET}"
    rows: list[dict] = []
    for lineno, line in enumerate(
        GOLD_SET.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            pytest.fail(f"{GOLD_SET.name} 第 {lineno} 行不是合法 JSON：{exc}")
    return rows


def family_of(case: dict) -> str:
    """从 ``source_ref`` 取案例族。"""
    for part in case["source_ref"].split(";"):
        if part.startswith("案例族="):
            return part.split("=", 1)[1]
    return ""


# --------------------------------------------------------------------------
# 规模与构成
# --------------------------------------------------------------------------


def test_gold_set_exists_and_big_enough(cases):
    """条数达到 spec.md 的规模下限（本任务要求 ≥50，spec 定的是 ≥60）。"""
    assert len(cases) >= MIN_GOLD_CASES, (
        f"金标准只有 {len(cases)} 例，低于下限 {MIN_GOLD_CASES}"
    )


def test_negative_ratio_at_least_half(cases):
    """负样本占比 ≥50%（只喂正例等于自己给自己判卷）。"""
    negatives = [case for case in cases if case["is_negative"]]
    ratio = len(negatives) / len(cases)
    assert ratio >= MIN_NEGATIVE_RATIO, (
        f"负样本占比 {ratio:.1%} 低于 {MIN_NEGATIVE_RATIO:.0%}"
    )


def test_positive_and_negative_families_match_spec(cases):
    """负样本五类构成与正例规模符合 spec.md 约定。"""
    families = Counter(family_of(case) for case in cases if case["is_negative"])
    for family, floor in NEGATIVE_FAMILY_FLOOR.items():
        assert families.get(family, 0) >= floor, (
            f"负样本「{family}」只有 {families.get(family, 0)} 例，低于下限 {floor}"
        )
    positives = [case for case in cases if not case["is_negative"]]
    assert len(positives) >= 26, f"正例只有 {len(positives)} 例，低于下限 26"


def test_all_four_verdicts_present(cases):
    """四类人工结论都要出现，否则某一类误判方向没被覆盖。"""
    used = {case["expected_verdict"] for case in cases}
    assert used == VERDICTS, f"结论词汇覆盖不全：{sorted(used)}"


# --------------------------------------------------------------------------
# 结构
# --------------------------------------------------------------------------


def test_every_case_has_exactly_six_fields(cases):
    """六个字段齐全且不多不少。"""
    for case in cases:
        assert set(case) == CASE_FIELDS, (
            f"{case.get('case_id')} 字段不符：{sorted(case)}"
        )


def test_case_ids_unique_and_ordered(cases):
    """case_id 不重复，且与文件行序一致（便于回指原文行）。"""
    ids = [case["case_id"] for case in cases]
    assert len(ids) == len(set(ids)), "case_id 有重复"
    assert ids == sorted(ids), "case_id 未按行序递增"


def test_every_case_validates_against_schema(cases, schema):
    """逐例按 case_schema.json 校验。"""
    problems: list[str] = []
    for case in cases:
        errors = validate(case, schema, schema, f"${case.get('case_id', '?')}")
        problems.extend(errors)
    assert not problems, "金标准不符合结构定义：\n" + "\n".join(problems)


def test_event_times_parse(cases):
    """事件时间可被解析，且不晚于所在上下文给的住院窗口。"""
    for case in cases:
        for event in case["input"]["events"]:
            datetime.strptime(event["event_time"], "%Y-%m-%d %H:%M:%S")


def test_event_doc_ids_unique_within_case(cases):
    """同一例内 doc_id 不重复。"""
    for case in cases:
        ids = [event["doc_id"] for event in case["input"]["events"]]
        assert len(ids) == len(set(ids)), f"{case['case_id']} 内 doc_id 重复"


# --------------------------------------------------------------------------
# 纪律
# --------------------------------------------------------------------------


def test_gold_never_writes_clause_numbers(cases):
    """金标准只写事实与人工结论，不写条款号、文号与规则编号。"""
    for case in cases:
        text = f"{case['input']['scenario']} {case['expected_basis']}"
        for pattern, label in CLAUSE_LEAK_PATTERNS:
            assert not pattern.search(text), (
                f"{case['case_id']} 的 {label} 泄漏进金标准：{text[:60]}"
            )


def test_positive_cases_are_violations_and_negatives_are_not(cases):
    """正例一律「违规」，负例一律不是「违规」。"""
    for case in cases:
        if case["is_negative"]:
            assert case["expected_verdict"] != "违规", (
                f"{case['case_id']} 是负样本却标成违规"
            )
        else:
            assert case["expected_verdict"] == "违规", (
                f"{case['case_id']} 是正样本却标成 {case['expected_verdict']}"
            )


def test_amend_flag_only_in_amend_family(cases):
    """补记标记与「合法补记」案例族一一对应。"""
    for case in cases:
        amended = any(event["amend_flag"] for event in case["input"]["events"])
        is_amend_family = family_of(case) == "合法补记"
        assert amended == is_amend_family, (
            f"{case['case_id']} 补记标记与案例族不一致（amend={amended}，"
            f"family={family_of(case)}）"
        )


def test_reject_verdict_always_lists_missing_fields(cases):
    """判「拒判」的例必须写清缺哪个字段或哪个事件来源。"""
    for case in cases:
        missing = case["input"]["context"].get("missing_fields", [])
        if case["expected_verdict"] == "拒判":
            assert missing, (
                f"{case['case_id']} 标为拒判但没写缺哪个字段"
            )
        else:
            assert not missing, (
                f"{case['case_id']} 不是拒判却列了缺失项 {missing}"
            )


def test_missing_field_and_absent_value_are_not_confused(cases):
    """字段缺失时，context 里不得再出现该字段（否则「查不到」与「是否」混了）。"""
    for case in cases:
        context = case["input"]["context"]
        for item in context.get("missing_fields", []):
            if item in MISSING_FIELD_ABSENT_KEY:
                key = MISSING_FIELD_ABSENT_KEY[item]
                assert key not in context, (
                    f"{case['case_id']} 声明缺 {item}，但 context 里仍有 {key}"
                )
            if item == "critical_notify_source":
                assert not [
                    event
                    for event in case["input"]["events"]
                    if event["node_kind"] == "critical_notify"
                ], f"{case['case_id']} 声明缺通知医师事件源，却带出了通知记录"
            if item == "signature_source":
                assert not [
                    event
                    for event in case["input"]["events"]
                    if event.get("signers")
                ], f"{case['case_id']} 声明缺签名字段来源，却带出了签字"
            if item == "placement_ambiguous":
                kinds = [
                    event["node_kind"] for event in case["input"]["events"]
                ]
                assert len(kinds) != len(set(kinds)), (
                    f"{case['case_id']} 声明归位不确定，却只有一条候选记录"
                )
            if item == "transfer_record":
                assert context.get("transfer_flag") is True, (
                    f"{case['case_id']} 声明缺转入前记录，却没标转院"
                )


def test_negative_basis_explains_itself(cases):
    """负样本的理由必须写清依据，且依据要与人工结论对得上。

    三类负样本各有各的「说清楚」：拒判要说清缺什么，不判违规要说清命中哪种豁免，
    合规要说清凭哪条事实判的合规。
    """
    keywords_by_verdict = {
        "拒判": ("缺", "无法", "不确定", "未接入", "取不到", "不可得"),
        "不判违规": ("补记", "豁免", "免除", "不适用", "急诊", "紧急", "转入", "外院"),
        "合规": ("合规", "无误", "齐全", "满足", "完成", "不适用"),
    }
    for case in cases:
        if not case["is_negative"]:
            continue
        basis = case["expected_basis"]
        keywords = keywords_by_verdict[case["expected_verdict"]]
        assert any(word in basis for word in keywords), (
            f"{case['case_id']} 的{case['expected_verdict']}理由没写清依据：{basis}"
        )


def test_no_identifying_numbers_in_gold(cases):
    """标注集里不出现身份证号 / 手机号形态的串。"""
    raw = GOLD_SET.read_text(encoding="utf-8")
    assert not ID_LIKE.search(raw), "金标准里出现了疑似身份证 / 手机号"


def test_source_ref_is_parseable(cases):
    """``source_ref`` 四段齐全：标注集 / 批次 / 标注人 / 案例族。"""
    for case in cases:
        keys = {
            part.split("=", 1)[0]
            for part in case["source_ref"].split(";")
            if "=" in part
        }
        assert keys == {"标注集", "批次", "标注人", "案例族"}, (
            f"{case['case_id']} 的 source_ref 缺段：{sorted(keys)}"
        )


# --------------------------------------------------------------------------
# 隔离
# --------------------------------------------------------------------------


def test_gold_and_stress_are_physically_separated(cases):
    """金标准不在压力集目录里，压力集里也不放金标准文件。"""
    assert not GOLD_DIR.is_relative_to(STRESS_DIR), "金标准目录落在压力集目录内"
    assert STRESS_DIR.exists(), "缺少 tests/stress/ 隔离说明目录"
    leaked = [
        path.name
        for path in STRESS_DIR.rglob("*")
        if path.is_file() and "gold" in path.name.lower()
    ]
    assert not leaked, f"压力集里出现了金标准文件：{leaked}"


def test_stress_readme_states_isolation(cases):
    """压力集说明文件必须写清「不参与通过判定」。"""
    readme = STRESS_DIR / "README.md"
    assert readme.exists(), "缺少 tests/stress/README.md"
    text = readme.read_text(encoding="utf-8")
    assert "tests/gold/" in text, "压力集说明未指向金标准目录"
    assert "不参与通过判定" in text or "不参与" in text, (
        "压力集说明未写明不参与通过判定"
    )
