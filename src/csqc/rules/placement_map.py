"""归位映射表的结构校验与读取。

归位映射表（``placement_map.yaml``）是质控科自己维护的那份「文书 → 制度
节点」对照。它回答的是本产品最容易出错的一步：**这份文书属于哪一环制度**。
归位不准，误报漏报都从这儿来，所以这张表独立于条款表，由业务人员直接改。

本模块把 YAML 读成结构化对象并做结构校验，校验失败给的是「哪一条的哪个字段
不对」的可读错误，而不是一句 ``invalid yaml``——这张表是业务人员要自己维护
的文件，报错必须能直接看懂并改对。

与条款表（:mod:`csqc.rules.schema`）的关系：

* **条款表**说「术前讨论必须在手术医嘱之前」（依赖、阈值、适用范围）；
* **归位表**说「术前讨论记录这份文书归到术前讨论这一环」（怎么认出它）。

两张表分开维护，改一张不影响另一张。归位表里的 ``rule_code`` 与
``basis_clause`` 只是**出处标注**，让人知道这条归位线索对应哪条制度条款，
不参与判定。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

#: 归位映射表默认位置（随包分发）。
DEFAULT_PLACEMENT_MAP_PATH = Path(__file__).resolve().parent / "placement_map.yaml"

#: 全院适用。
ALL_DEPTS = "*"

#: 匹配优先级档位。数字小 = 先命中。
#:
#: 档位是**匹配方式**决定的，条目自己声明的 ``priority`` 只在同档内排序
#: （例如同一档里哪条线索先看）。
PRIORITY_TEMPLATE_CODE = 10
PRIORITY_TITLE_EXACT = 20
PRIORITY_TITLE_CONTAINS = 30
PRIORITY_DOC_TYPE_EXACT = 40
PRIORITY_DOC_TYPE_CONTAINS = 50


class PlacementMapError(ValueError):
    """归位映射表结构不合法。

    Attributes:
        issues: 逐条的可读错误列表，每条指明出错的字段路径。
    """

    def __init__(self, issues: Sequence[str]) -> None:
        self.issues: List[str] = list(issues)
        detail = "\n".join(f"  · {issue}" for issue in self.issues)
        super().__init__(f"归位映射表结构不合法（{len(self.issues)} 处）：\n{detail}")


@dataclass(frozen=True)
class PlacementEntry:
    """一条归位线索。

    Attributes:
        node_kind: 归到的制度节点类型。
        rule_code: 对应的条款号（出处标注，不参与判定）。
        basis_clause: 依据条款定位，写进归位依据里。
        priority: 同档内的匹配优先级（小者优先）。
        applicable_depts: 适用科室范围；``("*",)`` 表示全院。
        exact: 逐字相等的标题线索。
        contains: 标题里包含即算的关键词线索；缺省与 ``exact`` 相同。
    """

    node_kind: str
    rule_code: str
    basis_clause: str
    priority: int = 10
    applicable_depts: Tuple[str, ...] = (ALL_DEPTS,)
    exact: Tuple[str, ...] = ()
    contains: Tuple[str, ...] = ()

    @property
    def is_all_depts(self) -> bool:
        """是否全院适用。"""
        return not self.applicable_depts or ALL_DEPTS in self.applicable_depts

    @property
    def basis_text(self) -> str:
        """写进归位依据里的条款标注。"""
        return f"{self.rule_code}（{self.basis_clause}）"


@dataclass(frozen=True)
class TemplateCodeEntry:
    """一条模板码线索。

    Attributes:
        template_code: 院内文书模板码。
        node_kind: 归到的制度节点类型。
        rule_code: 对应的条款号。
        basis_clause: 依据条款定位。
        priority: 同档内的匹配优先级。
        applicable_depts: 适用科室范围；``("*",)`` 表示全院。
    """

    template_code: str
    node_kind: str
    rule_code: str
    basis_clause: str
    priority: int = 10
    applicable_depts: Tuple[str, ...] = (ALL_DEPTS,)

    @property
    def is_all_depts(self) -> bool:
        """是否全院适用。"""
        return not self.applicable_depts or ALL_DEPTS in self.applicable_depts

    @property
    def basis_text(self) -> str:
        """写进归位依据里的条款标注。"""
        return f"{self.rule_code}（{self.basis_clause}）"


@dataclass(frozen=True)
class PlacementMap:
    """一份归位映射表。"""

    version: str
    basis: Mapping[str, str]
    template_codes: Mapping[str, TemplateCodeEntry]
    section_titles: Tuple[PlacementEntry, ...] = ()
    #: 制度节点 → 该节点的代表条目（取登记顺序上的第一条），归位时用它取
    #: 适用范围与条款出处。
    by_node: Mapping[str, PlacementEntry] = field(default_factory=dict)

    def title_entry_by_exact(self, title: str) -> Optional[PlacementEntry]:
        """按逐字相等的标题线索取条目。"""
        for entry in self.section_titles:
            if title in entry.exact:
                return entry
        return None

    def entries_by_contains(self, title: str) -> List[PlacementEntry]:
        """按「标题含这个词」取全部候选条目。

        刻意返回**全部**候选而不是第一个：标题含糊时宁可不归位，
        也不能归到错的那一环。
        """
        hits: List[PlacementEntry] = []
        for entry in self.section_titles:
            for keyword in entry.contains:
                if keyword and keyword in title:
                    hits.append(entry)
                    break
        return hits

    def node_scope(self, node_kind: str) -> Optional[PlacementEntry]:
        """取某制度节点的适用范围条目。"""
        return self.by_node.get(node_kind)

    def canonical_template_codes(self) -> Dict[str, str]:
        """制度节点 → 规范模板码（登记顺序上的第一个，确定性）。

        三条取数通道给同一份事实时模板码写法不同，比较时归一到节点的
        **规范模板码**，比的才是「这份文书属于哪个制度节点」。
        """
        mapping: Dict[str, str] = {}
        for code, entry in self.template_codes.items():
            mapping.setdefault(entry.node_kind, code)
        return mapping


def _require_str(
    raw: Mapping[str, Any],
    key: str,
    path: str,
    issues: List[str],
) -> str:
    """取一个必填的非空字符串字段；缺失或为空时记错误并返回空串。"""
    value = raw.get(key)
    if value is None:
        issues.append(f"{path}.{key}：缺少必填字段")
        return ""
    text = str(value).strip()
    if not text:
        issues.append(f"{path}.{key}：不能为空")
        return ""
    return text


def _require_int(
    raw: Mapping[str, Any],
    key: str,
    path: str,
    issues: List[str],
    default: int,
) -> int:
    """取一个整数字段；缺失时用默认值，写错时报错。"""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        issues.append(f"{path}.{key}：必须是整数，实际为 {value!r}")
        return default
    return value


def _parse_depts(raw: Any, path: str, issues: List[str]) -> Tuple[str, ...]:
    """解析适用科室范围。

    ``"*"`` 或字符串表示全院；列表表示科室码 / 科室名清单。
    """
    if raw is None:
        return (ALL_DEPTS,)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            issues.append(f"{path}.applicable_depts：不能为空串")
            return (ALL_DEPTS,)
        return (text,)
    if isinstance(raw, (list, tuple)):
        items = tuple(str(item).strip() for item in raw if str(item).strip())
        if not items:
            issues.append(f"{path}.applicable_depts：科室清单不能为空")
            return (ALL_DEPTS,)
        return items
    issues.append(f"{path}.applicable_depts：必须是字符串或列表，实际为 {raw!r}")
    return (ALL_DEPTS,)


def _parse_str_list(raw: Any, path: str, issues: List[str]) -> Tuple[str, ...]:
    """解析一个字符串列表字段。"""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        issues.append(f"{path}：必须是列表")
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _parse_template_codes(
    raw: Any,
    issues: List[str],
) -> Dict[str, TemplateCodeEntry]:
    """解析 ``template_codes`` 段。"""
    entries: Dict[str, TemplateCodeEntry] = {}
    if not isinstance(raw, (list, tuple)) or not raw:
        issues.append("template_codes：必须是非空的模板码列表")
        return entries

    for index, item in enumerate(raw):
        path = f"template_codes[{index}]"
        if not isinstance(item, Mapping):
            issues.append(f"{path}：条目声明必须是映射")
            continue
        code = _require_str(item, "template_code", path, issues).upper()
        node_kind = _require_str(item, "node_kind", path, issues)
        rule_code = _require_str(item, "rule_code", path, issues)
        basis_clause = _require_str(item, "basis_clause", path, issues)
        priority = _require_int(item, "priority", path, issues, 10)
        depts = _parse_depts(item.get("applicable_depts"), path, issues)
        if not code:
            continue
        if code in entries:
            issues.append(
                f"{path}.template_code：模板码 {code!r} 重复登记，"
                "同一个模板码只能对应一个制度节点"
            )
            continue
        entries[code] = TemplateCodeEntry(
            template_code=code,
            node_kind=node_kind,
            rule_code=rule_code,
            basis_clause=basis_clause,
            priority=priority,
            applicable_depts=depts,
        )
    return entries


def _parse_section_titles(raw: Any, issues: List[str]) -> Tuple[PlacementEntry, ...]:
    """解析 ``section_titles`` 段。"""
    if not isinstance(raw, (list, tuple)) or not raw:
        issues.append("section_titles：必须是非空的标题线索列表")
        return ()

    entries: List[PlacementEntry] = []
    seen_exact: Dict[str, str] = {}
    for index, item in enumerate(raw):
        path = f"section_titles[{index}]"
        if not isinstance(item, Mapping):
            issues.append(f"{path}：条目声明必须是映射")
            continue
        node_kind = _require_str(item, "node_kind", path, issues)
        rule_code = _require_str(item, "rule_code", path, issues)
        basis_clause = _require_str(item, "basis_clause", path, issues)
        priority = _require_int(item, "priority", path, issues, 10)
        depts = _parse_depts(item.get("applicable_depts"), path, issues)
        exact = _parse_str_list(item.get("exact"), f"{path}.exact", issues)
        if not exact:
            issues.append(f"{path}.exact：必须至少登记一条逐字命中的标题线索")
        contains = _parse_str_list(item.get("contains"), f"{path}.contains", issues)

        for word in exact:
            if word in seen_exact:
                issues.append(
                    f"{path}.exact：标题线索 {word!r} 与 {seen_exact[word]} 重复，"
                    "逐字命中必须唯一，否则归位无法判定"
                )
            else:
                seen_exact[word] = path

        entries.append(
            PlacementEntry(
                node_kind=node_kind,
                rule_code=rule_code,
                basis_clause=basis_clause,
                priority=priority,
                applicable_depts=depts,
                exact=exact,
                # contains 缺省与 exact 相同：同一批线索既逐字命中也包含命中。
                contains=contains or exact,
            )
        )
    return tuple(entries)


def validate(
    raw: Any,
    table: Optional[Any] = None,
) -> PlacementMap:
    """校验归位映射表的原始结构并返回结构化对象。

    Args:
        raw: YAML 读出来的原始数据。
        table: 条款表；给定时额外校验节点与条款号是否已登记。

    Returns:
        :class:`PlacementMap`。

    Raises:
        PlacementMapError: 结构不合法，``issues`` 里逐条说明出错字段。
    """
    issues: List[str] = []

    if not isinstance(raw, Mapping):
        raise PlacementMapError(["根节点：必须是映射"])

    version = _require_str(raw, "version", "根节点", issues)

    basis_raw = raw.get("basis")
    basis: Dict[str, str] = {}
    if not isinstance(basis_raw, Mapping) or not basis_raw:
        issues.append("basis：必须是非空的依据声明映射")
    else:
        for key in ("title", "doc_number", "source_file"):
            value = _require_str(basis_raw, key, "basis", issues)
            if value:
                basis[key] = value
        for key, value in basis_raw.items():
            if str(key) not in basis:
                basis[str(key)] = str(value)

    template_codes = _parse_template_codes(raw.get("template_codes"), issues)
    section_titles = _parse_section_titles(raw.get("section_titles"), issues)

    # —— 与条款表对齐 ——
    if table is not None:
        rule_codes = {rule.rule_code for rule in table.rules}
        rule_codes |= {item.rule_code for item in table.undecidable}
        for code, entry in template_codes.items():
            if entry.node_kind and table.node(entry.node_kind) is None:
                issues.append(
                    f"template_codes[{code}].node_kind："
                    f"指向未登记的制度节点 {entry.node_kind!r}"
                )
            if entry.rule_code and entry.rule_code not in rule_codes:
                issues.append(
                    f"template_codes[{code}].rule_code："
                    f"条款号 {entry.rule_code!r} 不在条款表里"
                )
        for index, entry in enumerate(section_titles):
            path = f"section_titles[{index}]"
            if entry.node_kind and table.node(entry.node_kind) is None:
                issues.append(
                    f"{path}.node_kind：指向未登记的制度节点 {entry.node_kind!r}"
                )
            if entry.rule_code and entry.rule_code not in rule_codes:
                issues.append(
                    f"{path}.rule_code：条款号 {entry.rule_code!r} 不在条款表里"
                )

    by_node: Dict[str, PlacementEntry] = {}
    for entry in section_titles:
        by_node.setdefault(entry.node_kind, entry)

    # —— 适用范围的一致性 ——
    # 适用范围是**制度环节**的属性：同一环节的模板码线索与标题线索必须声明
    # 同一份适用科室范围，否则剔除判定会因命中哪条线索而不同。
    scope_by_node: Dict[str, Tuple[str, ...]] = {}
    scope_where: Dict[str, str] = {}

    def _note_scope(node_kind: str, depts: Tuple[str, ...], where: str) -> None:
        known = scope_by_node.get(node_kind)
        if known is None:
            scope_by_node[node_kind] = depts
            scope_where[node_kind] = where
            return
        if known != depts:
            issues.append(
                f"{where}.applicable_depts：与 {scope_where[node_kind]} 声明的"
                f"适用范围（{'、'.join(known)}）不一致，同一制度环节只能有一份"
                "适用科室范围"
            )

    for code, entry in template_codes.items():
        _note_scope(entry.node_kind, entry.applicable_depts, f"template_codes[{code}]")
    for index, entry in enumerate(section_titles):
        _note_scope(entry.node_kind, entry.applicable_depts, f"section_titles[{index}]")

    if issues:
        raise PlacementMapError(issues)

    return PlacementMap(
        version=version,
        basis=basis,
        template_codes=template_codes,
        section_titles=section_titles,
        by_node=by_node,
    )


def load_placement_map(
    path: Optional[Path] = None,
    table: Optional[Any] = None,
) -> PlacementMap:
    """读取并校验归位映射表。

    Args:
        path: 映射表 YAML 路径，缺省用随包的分发文件。
        table: 条款表；给定时额外校验节点与条款号。

    Returns:
        :class:`PlacementMap`。

    Raises:
        FileNotFoundError: 文件不存在。
        PlacementMapError: 结构不合法。
    """
    map_path = Path(path) if path else DEFAULT_PLACEMENT_MAP_PATH
    if not map_path.exists():
        raise FileNotFoundError(f"归位映射表不存在：{map_path}")
    raw = yaml.safe_load(map_path.read_text(encoding="utf-8")) or {}
    return validate(raw, table)


#: 进程内缓存的映射表（读一次即可，文件由业务人员在批次之间维护）。
_CACHED: Dict[str, PlacementMap] = {}

#: 环境变量：归位映射表路径。留空则用随包分发的那份。
PLACEMENT_MAP_ENV = "CSQC_PLACEMENT_MAP_PATH"


def default_placement_map(table: Optional[Any] = None) -> PlacementMap:
    """取归位映射表（读一次即缓存）。

    默认取随包分发的那份；设了环境变量 :data:`PLACEMENT_MAP_ENV` 就取那份
    ——质控科想把自己的表放在共享盘上时用得上。

    Args:
        table: 条款表；给定时额外校验节点与条款号。缓存按「路径 + 是否带
            条款表」分开存，避免先用不带校验的版本缓存住。

    Returns:
        :class:`PlacementMap`。
    """
    path_text = os.environ.get(PLACEMENT_MAP_ENV, "").strip()
    path = Path(path_text) if path_text else None
    key = f"{path or 'packaged'}|{'checked' if table is not None else 'plain'}"
    if key not in _CACHED:
        _CACHED[key] = load_placement_map(path, table=table)
    return _CACHED[key]
