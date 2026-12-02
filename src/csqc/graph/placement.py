"""文书归位：把一条文书放到它该在的制度节点上。

归位不准是本产品误报漏报的主要来源，所以这里只有一条纪律：**不猜**。

归位按可信度从高到低走三步：

1. **模板码优先** —— 院内文书模板码（``PREOP_DISCUSS`` 之类）比中文类型名
   稳定，命中即归位；
2. **段落标题兜底** —— 没有模板码时，用文书里的段落标题（``术前讨论记录``）
   或导出表里的文书类型名去比对归位映射表登记的标题线索；先逐字相等，
   再退到「标题里含这个词」；
3. **都不唯一就拒判** —— 标题同时命中多个节点时，**不选一个**，而是把候选集
   原样交出去，标黄进「待人工判定」队列，让人来挑。

归位结果永远带**依据**：命中了哪条线索、对应哪条制度条款、为什么拒判。
页面回指时要看的就是这句话，所以它不能是空串。

**归位映射表**（``csqc/rules/placement_map.yaml``）由质控科自己维护：每条
线索都带条款号、匹配优先级与适用科室范围。归位引擎只读那张表，代码里
不写死任何一个文书类型名。

**科室范围剔除**的语义与参考实现（``torch_geometric/nn/pool/connect/``
的簇外节点过滤）一致：**范围外的节点一律剔出结论，并写明剔除原因**，
不能悄悄消失。范围有两个来源：

* 映射表条目自己声明的 ``applicable_depts``（质控科维护）；
* 院内主数据 ``/api/v1/dept`` 给出的科室适用制度清单（``dept_scope``）。

科室信息缺失时**不剔除**——判不了不等于不适用，宁可留给条款层的适用范围
判定去处理。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from ..rules.placement_map import (
    ALL_DEPTS,
    PRIORITY_DOC_TYPE_CONTAINS,
    PRIORITY_DOC_TYPE_EXACT,
    PRIORITY_TEMPLATE_CODE,
    PRIORITY_TITLE_CONTAINS,
    PRIORITY_TITLE_EXACT,
    PlacementMap,
    default_placement_map,
)
from ..rules.schema import RuleTable

#: 归位状态：已归位。
PLACED = "placed"
#: 归位状态：候选不唯一，**拒判**（标黄，人工挑）。
UNCERTAIN = "uncertain"
#: 归位状态：完全归不上（模板码与标题都没命中），**拒判**。
UNMATCHED = "unmatched"
#: 归位状态：命中的节点在本次住院的科室范围外，**剔除**（不算违规，
#: 也不算合规，只是这一环在本科室不适用）。
OUT_OF_SCOPE = "out_of_scope"

#: 归位依据的来源标记。
BY_TEMPLATE_CODE = "template_code"
BY_SECTION_TITLE = "section_title"
BY_DOC_TYPE = "doc_type"


@dataclass(frozen=True)
class PlacementResult:
    """一次归位的结果。

    Attributes:
        node_kind: 归到的制度节点类型；未归位时为空串。
        status: :data:`PLACED` / :data:`UNCERTAIN` / :data:`UNMATCHED` /
            :data:`OUT_OF_SCOPE`。
        matched_by: 归位依据来源，取 :data:`BY_TEMPLATE_CODE` /
            :data:`BY_SECTION_TITLE` / :data:`BY_DOC_TYPE`；未归位时为空串。
        basis: 人能读的归位依据，直接显示在页面上；**不归位时也要写清原因**。
        candidates: 候选制度节点类型集合。命中多个时这里是全部候选，
            供人工挑；已唯一归位时只含自己。
        rule_code: 命中线索对应的条款号；未命中时为空串。
        basis_clause: 命中线索对应的依据条款定位。
        priority: 命中的匹配优先级档位（数字小 = 先命中）。
        dropped_candidates: 因科室范围外被剔出的候选节点。
        scope_reason: 剔除原因（科室范围外时非空）。
    """

    node_kind: str
    status: str
    matched_by: str
    basis: str
    candidates: Tuple[str, ...] = ()
    rule_code: str = ""
    basis_clause: str = ""
    priority: int = 0
    dropped_candidates: Tuple[str, ...] = ()
    scope_reason: str = ""

    @property
    def is_placed(self) -> bool:
        """是否已唯一归位。"""
        return self.status == PLACED

    @property
    def is_rejected(self) -> bool:
        """是否被拒判（候选不唯一或完全归不上）。

        拒判**不是**合规：系统没判出来，须人工判。页面必须与判定结论分开显示。
        """
        return self.status in (UNCERTAIN, UNMATCHED)

    @property
    def is_out_of_scope(self) -> bool:
        """是否因科室范围外被剔除。

        剔除**不是**违规也不是合规：这一环制度在本科室不适用，剔出结论并
        写明原因即可，不进待人工判定队列。
        """
        return self.status == OUT_OF_SCOPE

    @property
    def candidate_labels(self) -> Tuple[str, ...]:
        """候选集的院内标签（给人看的节点名，不是英文键）。"""
        return tuple(self.candidates)


@dataclass
class PlacementEngine:
    """归位引擎。

    引擎由**归位映射表**驱动：模板码、标题线索、适用范围与条款出处都从
    映射表读，代码里不写死任何一个文书类型名。

    Attributes:
        table: 条款表（校验映射表登记的节点与条款号确实存在）。
        placement_map: 归位映射表；缺省用随包分发的那份。
        dept_scope: 院内主数据给出的科室适用制度清单，
            ``科室码（或科室名） → 制度节点清单``。缺省不按主数据剔除。
    """

    table: RuleTable
    placement_map: Optional[PlacementMap] = None
    dept_scope: Mapping[str, Sequence[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.placement_map is None:
            self.placement_map = default_placement_map(self.table)

    # —— 主入口 ——

    def place(
        self,
        *,
        template_code: str = "",
        doc_type: str = "",
        section_title: str = "",
        dept_code: str = "",
        dept_name: str = "",
    ) -> PlacementResult:
        """把一条文书归位到制度节点。

        Args:
            template_code: 院内文书模板码。
            doc_type: 导出表里的文书类型名。
            section_title: 文书正文的段落标题。
            dept_code: 本次住院所在科室编码。
            dept_name: 本次住院所在科室名称。

        Returns:
            :class:`PlacementResult`。归不上或候选不唯一时状态为拒判，
            **不猜**；科室范围外时状态为剔除，剔除原因写进依据。
        """
        code = (template_code or "").strip().upper()
        if code:
            entry = self.placement_map.template_codes.get(code)
            if entry is not None and self._node_registered(entry.node_kind):
                return self._resolve(
                    [entry],
                    matched_by=BY_TEMPLATE_CODE,
                    priority=PRIORITY_TEMPLATE_CODE,
                    clue=f"模板码 {template_code}",
                    dept_code=dept_code,
                    dept_name=dept_name,
                )

        title = (section_title or "").strip()
        if title:
            exact = self.placement_map.title_entry_by_exact(title)
            if exact is not None and self._node_registered(exact.node_kind):
                return self._resolve(
                    [exact],
                    matched_by=BY_SECTION_TITLE,
                    priority=PRIORITY_TITLE_EXACT,
                    clue=f"段落标题「{title}」",
                    dept_code=dept_code,
                    dept_name=dept_name,
                )
            fuzzy = self.placement_map.entries_by_contains(title)
            if fuzzy:
                return self._resolve(
                    fuzzy,
                    matched_by=BY_SECTION_TITLE,
                    priority=PRIORITY_TITLE_CONTAINS,
                    clue=f"段落标题「{title}」",
                    dept_code=dept_code,
                    dept_name=dept_name,
                )

        label = (doc_type or "").strip()
        if label:
            exact = self.placement_map.title_entry_by_exact(label)
            if exact is not None and self._node_registered(exact.node_kind):
                return self._resolve(
                    [exact],
                    matched_by=BY_DOC_TYPE,
                    priority=PRIORITY_DOC_TYPE_EXACT,
                    clue=f"文书类型「{label}」",
                    dept_code=dept_code,
                    dept_name=dept_name,
                )
            fuzzy = self.placement_map.entries_by_contains(label)
            if fuzzy:
                return self._resolve(
                    fuzzy,
                    matched_by=BY_DOC_TYPE,
                    priority=PRIORITY_DOC_TYPE_CONTAINS,
                    clue=f"文书类型「{label}」",
                    dept_code=dept_code,
                    dept_name=dept_name,
                )

        return PlacementResult(
            node_kind="",
            status=UNMATCHED,
            matched_by="",
            basis="模板码与文书类型都没命中登记的制度节点，归不上位，需人工指定",
            candidates=(),
        )

    def place_event(
        self,
        event,
        *,
        dept_code: str = "",
        dept_name: str = "",
    ) -> PlacementResult:
        """按事件归位。

        事件自带 ``node_kind`` 的（取数层已经归好的），采信它，但仍按科室
        范围剔除；没有的走三步归位。

        Args:
            event: 取数适配层产出的事件。
            dept_code: 本次住院所在科室编码。
            dept_name: 本次住院所在科室名称。
        """
        kind = (getattr(event, "node_kind", "") or "").strip()
        if kind and self._node_registered(kind):
            entry = self.placement_map.node_scope(kind)
            if entry is None:
                return PlacementResult(
                    node_kind=kind,
                    status=PLACED,
                    matched_by=BY_TEMPLATE_CODE,
                    basis=f"取数层已归位：{self._label(kind)}",
                    candidates=(kind,),
                )
            return self._resolve(
                [entry],
                matched_by=BY_TEMPLATE_CODE,
                priority=PRIORITY_TEMPLATE_CODE,
                clue=f"取数层已归位：{self._label(kind)}",
                dept_code=dept_code,
                dept_name=dept_name,
            )
        return self.place(
            template_code=getattr(event, "template_code", "") or "",
            dept_code=dept_code,
            dept_name=dept_name,
        )

    # —— 内部 ——

    def _resolve(
        self,
        entries: Sequence,
        *,
        matched_by: str,
        priority: int,
        clue: str,
        dept_code: str,
        dept_name: str,
    ) -> PlacementResult:
        """把候选线索落成一条归位结论。

        先按科室范围剔除簇外候选（语义对齐参考实现的簇外节点过滤），
        再看剩下几条：一条即归位，多条交候选集人工挑，一条不剩即剔除。
        """
        ordered = sorted(entries, key=lambda item: (item.priority, item.node_kind))
        kept: List = []
        dropped: List = []
        reasons: List[str] = []
        for entry in ordered:
            reason = self._scope_reason(entry, dept_code, dept_name)
            if reason:
                dropped.append(entry)
                reasons.append(f"{self._label(entry.node_kind)}（{reason}）")
            else:
                kept.append(entry)

        dropped_kinds = tuple(item.node_kind for item in dropped)
        scope_note = (
            f"；已剔除科室范围外的候选：{'、'.join(reasons)}" if reasons else ""
        )

        if not kept:
            return PlacementResult(
                node_kind="",
                status=OUT_OF_SCOPE,
                matched_by=matched_by,
                basis=(
                    f"{clue} 命中的制度环节在本次住院的科室范围外，已剔除："
                    f"{'、'.join(reasons)}"
                ),
                candidates=(),
                priority=priority,
                dropped_candidates=dropped_kinds,
                scope_reason="；".join(reasons),
            )

        if len(kept) > 1:
            labels = "、".join(self._label(item.node_kind) for item in kept)
            return PlacementResult(
                node_kind="",
                status=UNCERTAIN,
                matched_by=matched_by,
                basis=(
                    f"{clue}同时命中 {labels}，"
                    f"归位不确定，需人工指定，不自动归位{scope_note}"
                ),
                candidates=tuple(item.node_kind for item in kept),
                priority=priority,
                dropped_candidates=dropped_kinds,
                scope_reason="；".join(reasons),
            )

        entry = kept[0]
        return PlacementResult(
            node_kind=entry.node_kind,
            status=PLACED,
            matched_by=matched_by,
            basis=(
                f"{clue} 归到{self._label(entry.node_kind)}，"
                f"依据条款 {entry.rule_code} {entry.basis_clause}{scope_note}"
            ),
            candidates=(entry.node_kind,),
            rule_code=entry.rule_code,
            basis_clause=entry.basis_clause,
            priority=priority,
            dropped_candidates=dropped_kinds,
            scope_reason="；".join(reasons),
        )

    def _scope_reason(
        self,
        entry,
        dept_code: str,
        dept_name: str,
    ) -> str:
        """科室范围判定的剔除原因；空串表示适用。

        适用范围是**制度环节**的属性（同一环节的模板码与标题线索共享一份
        适用范围，由映射表的结构校验保证一致），不是某条线索的属性。

        两个来源都查：映射表里该制度环节声明的 ``applicable_depts``，以及
        院内主数据给出的科室适用制度清单。任一来源说不适用即剔除。
        """
        label = self._label(entry.node_kind)
        dept = (dept_code or dept_name or "").strip()

        scope_entry = self.placement_map.node_scope(entry.node_kind)
        allowed_depts = scope_entry.applicable_depts if scope_entry else (ALL_DEPTS,)
        if allowed_depts and ALL_DEPTS not in allowed_depts:
            if not dept:
                # 没有科室信息就判不了适用性：不剔除，交给条款层的适用范围判定。
                return ""
            if not self._dept_in(allowed_depts, dept_code, dept_name):
                scope = "、".join(allowed_depts)
                return (
                    f"科室 {dept} 不在{label}的适用科室范围（{scope}）内"
                )

        scope = self._dept_scope_of(dept_code, dept_name)
        if scope and entry.node_kind not in scope:
            allowed = "、".join(self._label(kind) for kind in scope)
            return f"科室 {dept} 的适用制度清单里没有{label}（该科室适用：{allowed}）"

        return ""

    def _dept_in(
        self,
        allowed: Sequence[str],
        dept_code: str,
        dept_name: str,
    ) -> bool:
        """科室是否落在允许清单里。

        清单里可以写科室码，也可以写科室名，两种都认；大小写与首尾空格不计。
        """
        wanted = {
            value.strip().lower()
            for value in (dept_code, dept_name)
            if value and value.strip()
        }
        if not wanted:
            return False
        return any(
            str(item).strip().lower() in wanted for item in allowed
        )

    def _dept_scope_of(
        self,
        dept_code: str,
        dept_name: str,
    ) -> Tuple[str, ...]:
        """取主数据给的科室适用制度清单；没有则空元组。"""
        if not self.dept_scope:
            return ()
        for key in (dept_code, dept_name):
            if not key:
                continue
            scope = self.dept_scope.get(key) or self.dept_scope.get(key.strip())
            if scope:
                return tuple(str(item) for item in scope)
        return ()

    def _node_registered(self, node_kind: str) -> bool:
        """节点是否在条款表里登记过。"""
        return bool(node_kind) and self.table.node(node_kind) is not None

    def _label(self, node_kind: str) -> str:
        """节点的院内标签。"""
        node = self.table.node(node_kind)
        return node.label if node is not None else node_kind


def place_events(
    events: Sequence,
    table: RuleTable,
    *,
    engine: Optional[PlacementEngine] = None,
    visit_depts: Optional[Mapping[str, str]] = None,
) -> Dict[str, PlacementResult]:
    """给一批事件做归位，返回 ``doc_id → 归位结果``。

    Args:
        events: 取数适配层产出的事件序列。
        table: 条款表。
        engine: 复用同一个归位引擎（批量归位时省重复建索引）。
        visit_depts: 住院号 → 科室编码（或科室名）。给了才按科室范围剔除。

    Returns:
        字典：文书号 → :class:`PlacementResult`。
    """
    if engine is None:
        engine = PlacementEngine(table=table)
    depts = dict(visit_depts or {})
    return {
        event.doc_id: engine.place_event(
            event,
            dept_code=depts.get(event.visit_no, ""),
        )
        for event in events
    }
