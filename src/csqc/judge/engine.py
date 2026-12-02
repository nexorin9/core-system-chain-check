"""判定内核框架。

判定全部走**条款表 + 确定性算子**，不引入任何模型调用（``ai_role = none``）：
引入模型会打断「依据可逐条回放」这条证据链——等级评审现场被追问「你凭什么说
它违规」时，答案必须是一条条款、一个算子、一份文书号，而不是一段生成文本。

十一个确定性算子，分两层：

**条款算子**（按条款表的 ``operator`` 字段分发）——

============  ==========================================
算子          判什么
============  ==========================================
``inversion`` 时序倒挂（偏序逆序）
``missing``   缺环可达性
``frequency`` 查房频次计数
``deadline``  时限阈值
``multisign`` 双人签署
``conditional`` 条件触发链
============  ==========================================

**框架算子**（每条条款都要过一遍）——

============  ==========================================
算子          判什么
============  ==========================================
``scope``     科室适用范围屏蔽
``dedupe``    同节点多次记录取首次
``timefield`` 时间口径可比性
``exempt``    豁免判定
``undecidable`` 「判不了」条款标记
============  ==========================================

一条条款的处理顺序是固定的：

1. **适用范围** —— 不在适用范围就不判，写明「不适用」；
2. **触发条件** —— 条件不成立不判；条件字段缺了，**拒判**；
3. **豁免条件** —— 命中豁免不判；豁免标志缺了，本会判违规的结论降级成**拒判**；
4. **条款算子** —— 产出违规 / 合规 / 补记标记；
5. **拒判队列** —— 缺字段的结论进「待人工判定」队列，写明「因缺少 X 无法判定」。

每一步「不判」都留下说明，不静默吞掉：质控员看到的是「这条为什么没结论」，
而不是一条空白。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..models import Breakpoint, Verdict
from ..rules.loader import RuleTableIndex, no_version_reason, rule_effective_now
from ..rules.schema import RuleTable
from .cluster import RectificationItem, cluster_breakpoints
from .conditional import (
    CONDITION_APPLIES,
    CONDITION_UNKNOWN,
    OperatorOutcome,
    evaluate_conditional,
    resolve_trigger,
)
from .context import Signer, VisitContext, build_visit_context
from .deadline import evaluate_deadline
from .dedupe import (
    AmendMarker,
    build_amend_markers,
    check_amend_discipline,
    merge_sources,
    source_of_ref,
)
from .exempt import EXEMPT_EXEMPT, EXEMPT_UNKNOWN, check_exemption
from .frequency import WorkCalendar, evaluate_frequency
from .inversion import evaluate_inversion
from .missing import attribute_missing_chains, evaluate_missing
from .multisign import evaluate_multisign
from .reject import downgrade_to_reject, make_amended, make_reject
from .scope import check_dept_scope, check_scope
from .settings import JudgeSettings
from .verdicts import (
    VERDICT_AMENDED,
    VERDICT_COLLATERAL_MISSING,
    VERDICT_REJECTED,
    VERDICT_UNDECIDABLE,
    is_violation,
)

#: 条款算子注册表：条款表的 ``operator`` 字段 → 算子实现。
OPERATORS: Mapping[str, Callable[..., OperatorOutcome]] = {
    "inversion": evaluate_inversion,
    "missing": evaluate_missing,
    "frequency": evaluate_frequency,
    "deadline": evaluate_deadline,
    "multisign": evaluate_multisign,
    "conditional": evaluate_conditional,
}


def _stamp(verdict: Verdict, version: str) -> Verdict:
    """给一条结论盖上「判定时所用的条款表版本」。

    版本为空串时原样返回——没走版本索引的旧数据不硬填一个版本号。
    """
    if not version or verdict.table_version == version:
        return verdict
    return replace(verdict, table_version=version)


def rule_node_kinds(rule) -> Tuple[str, ...]:
    """一条条款牵涉到的全部制度节点类型。

    依赖边两端、按次 / 按人判的主节点、条件触发的节点都算。

    这个口径有两处用：判定内核判「这条条款涉及的环节里有没有归位不确定
    的」，增量判定判「这次事件变更波及哪些条款」（见
    :mod:`csqc.judge.incremental`）。两处必须同口径——否则增量会说「这条
    条款没受影响」，判定内核却发现它变了。

    Args:
        rule: 条款声明。

    Returns:
        制度节点类型（按条款里出现的顺序）；没有则空元组。
    """
    kinds: List[str] = []

    def _add(value: object) -> None:
        text = str(value or "").strip()
        if text and text not in kinds:
            kinds.append(text)

    for edge in getattr(rule, "edges", ()) or ():
        _add(getattr(edge, "left_node_kind", ""))
        _add(getattr(edge, "right_node_kind", ""))

    params = getattr(rule, "params", {}) or {}
    _add(params.get("count_node_kind"))
    _add(params.get("source_node_kind"))
    sign_before = params.get("sign_before")
    if isinstance(sign_before, Mapping):
        _add(sign_before.get("node_kind"))

    trigger = params.get("trigger_when")
    if isinstance(trigger, Mapping):
        for branch in trigger.get("any_of", ()) or ():
            if not isinstance(branch, Mapping):
                continue
            _add(branch.get("event_node_kind"))
            for node_kind in branch.get("require_node_kinds", ()) or ():
                _add(node_kind)

    for branch in getattr(rule, "trigger_branches", ()) or ():
        _add(getattr(branch, "event_node_kind", ""))
        for node_kind in getattr(branch, "require_node_kinds", ()) or ():
            _add(node_kind)

    return tuple(kinds)


@dataclass
class VisitJudgement:
    """一次住院的判定结果。

    Attributes:
        visit_no: 住院号。
        verdicts: 全部结论（违规 / 拒判 / 补记标记 / 判不了）。
        notes: 「本次不判」的说明（不适用、缺一侧记录等），不静默吞掉。
        compliant: 判定为合规的条数。
        amend_markers: 补记标记清单（首次即补记 / 事后修订），只标记不判违规。
        discipline_issues: 「补记不判违规」纪律自检发现的问题；正常为空。
        merge_conflicts: 跨来源去重时发现的口径冲突。
    """

    visit_no: str
    verdicts: List[Verdict] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    compliant: int = 0
    amend_markers: List[AmendMarker] = field(default_factory=list)
    discipline_issues: List[str] = field(default_factory=list)
    merge_conflicts: List[str] = field(default_factory=list)

    # —— 分类视图 ——

    @property
    def breakpoints(self) -> List[Breakpoint]:
        """进断点清单的条目（只含需要人工核对的违规结论）。"""
        items: List[Breakpoint] = []
        for verdict in self.verdicts:
            if not is_violation(verdict.verdict):
                continue
            try:
                items.append(Breakpoint.from_verdict(self.visit_no, verdict))
            except ValueError:
                # 断点必须能定位到时点；定位不了的结论不硬塞进清单，
                # 但它仍然留在 verdicts 里，不会被丢掉。
                continue
        return items

    @property
    def rejects(self) -> List[Verdict]:
        """待人工判定队列（系统没判出来）。"""
        return [item for item in self.verdicts if item.verdict == VERDICT_REJECTED]

    @property
    def amended(self) -> List[Verdict]:
        """补记标记清单（只标记，不判违规）。"""
        return [item for item in self.verdicts if item.verdict == VERDICT_AMENDED]

    @property
    def pending_human(self) -> List[Verdict]:
        """待人工判定队列：系统没判出来的全部条目。

        两类都进这里，但**不同类**、分开显示：

        * **拒判** —— 因缺少某个字段无法判定（写明缺哪个）；
        * **补记标记** —— 这一环是补记，官方文件未规定补记是否违规，
          只标记不判违规（判不了清单 R18）。

        两者都不是「判为不违规」，都不进断点清单。
        """
        return self.rejects + self.amended

    @property
    def pending_human_count(self) -> int:
        """待人工判定条数（拒判 + 补记标记）。"""
        return len(self.pending_human)

    @property
    def collateral(self) -> List[Verdict]:
        """连带缺环标记：上游缺一环把这一环也带断了。

        与拒判、补记标记**不同类**：系统判出来了，只是这一环不是独立问题，
        随根因断点一并处置，不单独开单。
        """
        return [
            item for item in self.verdicts if item.verdict == VERDICT_COLLATERAL_MISSING
        ]

    @property
    def undecidable(self) -> List[Verdict]:
        """「判不了」清单（官方未给量化界，页面标灰）。"""
        return [item for item in self.verdicts if item.verdict == VERDICT_UNDECIDABLE]

    @property
    def reject_count(self) -> int:
        return len(self.rejects)

    @property
    def amend_marker_count(self) -> int:
        """补记标记条数（首次即补记 + 事后修订）。"""
        return len(self.amend_markers)

    @property
    def revised_markers(self) -> List[AmendMarker]:
        """事后修订的补记标记（当场那次已采信，只留档提醒）。"""
        return [item for item in self.amend_markers if not item.needs_human]


@dataclass
class BatchJudgement:
    """一批住院的判定结果。

    Attributes:
        visits: 每次住院的判定结果。
        rectification_items: 批次级整改项（断点按共因键归并后的结果）。
            同源断点归成一条整改项，质控员按整改项确认、按整改项开单。
    """

    visits: List[VisitJudgement] = field(default_factory=list)
    rectification_items: List[RectificationItem] = field(default_factory=list)

    @property
    def breakpoints(self) -> List[Breakpoint]:
        """整批的断点清单。"""
        items: List[Breakpoint] = []
        for judgement in self.visits:
            items.extend(judgement.breakpoints)
        return items

    @property
    def rejects(self) -> List[Verdict]:
        """整批的待人工判定队列。"""
        items: List[Verdict] = []
        for judgement in self.visits:
            items.extend(judgement.rejects)
        return items

    @property
    def amended(self) -> List[Verdict]:
        """整批的补记标记清单。"""
        items: List[Verdict] = []
        for judgement in self.visits:
            items.extend(judgement.amended)
        return items

    @property
    def undecidable(self) -> List[Verdict]:
        """整批的「判不了」清单。"""
        items: List[Verdict] = []
        for judgement in self.visits:
            items.extend(judgement.undecidable)
        return items

    @property
    def notes(self) -> List[str]:
        """整批的「本次不判」说明。"""
        items: List[str] = []
        for judgement in self.visits:
            items.extend(judgement.notes)
        return items

    @property
    def collateral(self) -> List[Verdict]:
        """整批的连带缺环标记。"""
        items: List[Verdict] = []
        for judgement in self.visits:
            items.extend(judgement.collateral)
        return items

    @property
    def collateral_count(self) -> int:
        """整批连带缺环条数。"""
        return len(self.collateral)

    @property
    def compliant(self) -> int:
        """整批判为合规的条数。"""
        return sum(judgement.compliant for judgement in self.visits)

    @property
    def reject_count(self) -> int:
        """整批待人工判定的条数。"""
        return len(self.rejects)

    @property
    def pending_human(self) -> List[Verdict]:
        """整批的待人工判定队列（拒判 + 补记标记）。"""
        items: List[Verdict] = []
        for judgement in self.visits:
            items.extend(judgement.pending_human)
        return items

    @property
    def pending_human_count(self) -> int:
        """整批待人工判定的条数（拒判 + 补记标记）。"""
        return len(self.pending_human)

    @property
    def amend_markers(self) -> List[AmendMarker]:
        """整批补记标记清单。"""
        items: List[AmendMarker] = []
        for judgement in self.visits:
            items.extend(judgement.amend_markers)
        return items

    @property
    def discipline_issues(self) -> List[str]:
        """整批的纪律问题（「补记不判违规」被破坏时非空）。"""
        items: List[str] = []
        for judgement in self.visits:
            items.extend(judgement.discipline_issues)
        return items

    @property
    def merge_conflicts(self) -> List[str]:
        """整批跨来源去重发现的口径冲突。"""
        items: List[str] = []
        for judgement in self.visits:
            items.extend(judgement.merge_conflicts)
        return items

    @property
    def grouped_breakpoints(self) -> int:
        """被归并进整改项的断点条数（簇内 >1 条的部分）。"""
        return sum(
            item.size for item in self.rectification_items if item.is_grouped
        )


class JudgeEngine:
    """判定内核。

    Attributes:
        table: 条款表（规则真源）。
        settings: 运行期设置（工作日历等）。
        index: 条款表**版本索引**。给了它，判定就按**事件发生时间**选版本：
            条款锚定的那条记录发生在哪一版的时间区间，就按哪一版的条款判；
            同一次住院跨版本切换时，不同条款可以落在不同版本上。找不到适用
            版本时该条款进待人工判定队列，不按旧版蒙混过去。
    """

    def __init__(
        self,
        table: RuleTable,
        *,
        calendar: Optional[WorkCalendar] = None,
        index: Optional[RuleTableIndex] = None,
    ):
        self.table = table
        self.index = index
        self.settings = JudgeSettings(calendar=calendar)

    # —— 主入口 ——

    def judge_visit(self, ctx: VisitContext) -> VisitJudgement:
        """判定一次住院。

        Args:
            ctx: 判定上下文。

        Returns:
            :class:`VisitJudgement`。
        """
        judgement = VisitJudgement(visit_no=ctx.visit_no)
        judgement.merge_conflicts = list(ctx.merge_conflicts)
        # 条件组：共用同一个条件字段的条款（如急/普通会诊时限），
        # 条件字段缺失时整组只登记一条待人工判定记录。
        emitted_groups: Set[str] = set()
        visit_version = self._visit_version(ctx)

        self._judge_placement(ctx, judgement, visit_version)
        self._judge_amended(ctx, judgement, visit_version)
        self._judge_undecidable(judgement, visit_version)

        for rule_code in self._rule_codes():
            self._judge_rule(rule_code, ctx, judgement, emitted_groups)

        self._attribute_chains(ctx, judgement)
        self._check_amend_discipline(ctx, judgement)

        return judgement

    # —— 版本选择 ——

    def _rule_codes(self) -> List[str]:
        """要判的条款号清单。

        有版本索引时取**各版本的并集**——某一版新增或撤回的条款也要参与，
        否则「这一版没有这条条款」就没人看得见了。
        """
        if self.index is None:
            return [rule.rule_code for rule in self.table.rules]
        codes: List[str] = []
        for version in self.index.versions:
            for rule in version.table.rules:
                if rule.rule_code not in codes:
                    codes.append(rule.rule_code)
        return codes

    def _visit_version(self, ctx: VisitContext) -> str:
        """本次住院用的条款表版本号（框架算子的结论挂这个版本）。"""
        if self.index is None:
            return self.table.version
        version = self.index.version_for(self._earliest_time(ctx))
        return version.version if version is not None else ""

    @staticmethod
    def _earliest_time(ctx: VisitContext) -> Optional[datetime]:
        """本次住院最早一条事件的时间。

        只认真正的 datetime——现场数据里「时间取不到」会留空串或脏值，
        那些事件不参与选版本（它们本来就进拒判队列）。
        """
        times = [
            event.event_time
            for event in ctx.events
            if isinstance(event.event_time, datetime)
        ]
        return min(times) if times else None

    def _anchor_time(self, rule_code: str, ctx: VisitContext) -> Optional[datetime]:
        """一条条款**锚定**的那条记录的时间。

        锚定口径：条款判的是哪一份记录，就按那份记录的时间选版本。

        * 有依赖边的条款（倒挂 / 缺环 / 时限 / 条件触发链）→ 依赖边**左侧**
          那条记录（触发方）的时间；
        * 频次、双签这类按次 / 按人判的条款 → 该条款主节点（``count_node_kind``
          / ``source_node_kind``）首次记录的时间；
        * 都取不到 → 本次住院最早一条事件的时间；一条事件都没有 → 空串
          （按当前版本判）。
        """
        rule = self._rule_decl(rule_code)
        if rule is None:
            return self._earliest_time(ctx)

        if rule.edges:
            event = ctx.first(rule.edges[0].left_node_kind)
            if event is not None and isinstance(event.event_time, datetime):
                return event.event_time

        for key in ("count_node_kind", "source_node_kind"):
            kind = str(rule.params.get(key, "") or "").strip()
            if not kind:
                continue
            event = ctx.first(kind)
            if event is not None and isinstance(event.event_time, datetime):
                return event.event_time

        return self._earliest_time(ctx)

    def _rule_decl(self, rule_code: str):
        """取条款声明：优先当前版本，没有则在各版本里找第一条同名条款。"""
        rule = self.table.rule(rule_code)
        if rule is not None:
            return rule
        if self.index is None:
            return None
        for version in self.index.versions:
            found = version.table.rule(rule_code)
            if found is not None:
                return found
        return None

    def judge_batch(
        self,
        contexts: Sequence[VisitContext],
    ) -> BatchJudgement:
        """判定一批住院。

        判定完顺便做一次**批次级共因归并**：同源断点归成一条整改项，
        质控员按整改项确认、按整改项开单，不是一批 12 张一模一样的单。

        Args:
            contexts: 各次住院的判定上下文。

        Returns:
            :class:`BatchJudgement`。
        """
        judgement = BatchJudgement(
            visits=[self.judge_visit(ctx) for ctx in contexts]
        )
        judgement.rectification_items = self.cluster_breakpoints(
            judgement.breakpoints, contexts
        )
        return judgement

    def cluster_breakpoints(
        self,
        breakpoints: Sequence[Breakpoint],
        contexts: Sequence[VisitContext],
    ) -> List[RectificationItem]:
        """把整批断点按共因归并成整改项。

        Args:
            breakpoints: 整批断点。
            contexts: 各次住院的判定上下文（提供科室、书写人与责任班组）。

        Returns:
            :class:`RectificationItem` 列表。
        """
        staff_by_visit_doc, dept_by_visit, team_by_visit = _cluster_inputs(contexts)
        node_labels = {
            node_kind: node.label for node_kind, node in self.table.nodes.items()
        }
        return cluster_breakpoints(
            breakpoints,
            staff_by_visit_doc=staff_by_visit_doc,
            dept_by_visit=dept_by_visit,
            team_by_visit=team_by_visit,
            node_labels=node_labels,
        )

    # —— 框架算子 ——

    def _attribute_chains(
        self,
        ctx: VisitContext,
        judgement: VisitJudgement,
    ) -> None:
        """缺环结论的连锁归因。

        放在全部条款判完之后做，有两个原因：

        * 豁免标志没取到的缺环结论，此时已被降级成**拒判**——那种情况可能
          压根没缺，不该牵连出连带缺环；
        * 下游环节若自己已被判成独立违规（它的触发方在场），它就不是连带
          缺环，仍按独立违规处置。
        """
        updated, collateral = attribute_missing_chains(
            ctx, self.table, judgement.verdicts
        )
        judgement.verdicts = updated
        judgement.verdicts.extend(collateral)

    def _judge_placement(
        self,
        ctx: VisitContext,
        judgement: VisitJudgement,
        version: str = "",
    ) -> None:
        """归位不确定 → 拒判。

        归位不准是本产品误报漏报的主要来源。文书归不上位或候选不唯一时，
        宁可不判，让人来挑——绝不猜一个节点然后照着判。
        """
        for doc_id, placement in sorted(ctx.placements.items()):
            if not placement.is_rejected:
                continue
            judgement.verdicts.append(
                _stamp(
                    make_reject(
                        rule_code="",
                        rule_clause="",
                        basis_clause="",
                        node_kind="",
                        missing_fields=("placement_ambiguous",),
                        detail=placement.basis,
                        doc_id=doc_id,
                    ),
                    version,
                )
            )

    def _judge_amended(
        self,
        ctx: VisitContext,
        judgement: VisitJudgement,
        version: str = "",
    ) -> None:
        """首次记录就是补记的环节 → 补记标记。

        「当场做了、事后又修订」不算补记标记；「这一环全靠事后补录」才算。
        """
        for node_kind in ctx.dedup.amended_first_kinds:
            first = ctx.dedup.first(node_kind)
            if first is None:
                continue
            judgement.verdicts.append(
                _stamp(
                    make_amended(
                        node_kind=node_kind,
                        doc_id=first.doc_id,
                        doc_time=first.event_time,
                        detail="该制度环节的首次记录就是补记",
                    ),
                    version,
                )
            )

        # 补记标记清单：两种范围分开列——「首次即补记」要人工看，
        # 「事后修订」只留档（当场那次记录已采信）。
        judgement.amend_markers = list(build_amend_markers(ctx.dedup))
        for marker in judgement.amend_markers:
            if marker.needs_human:
                continue
            judgement.notes.append(marker.reason)

    def _check_amend_discipline(
        self,
        ctx: VisitContext,
        judgement: VisitJudgement,
    ) -> None:
        """自检「补记只标记不判违规」。

        官方文件未规定补记的违规性（判不了清单 R18），因此产品只允许把补记
        **标记**出来送人工判定，不允许拿补记文书当证据判违规。这里把这条
        纪律做成每次判定都跑一遍的自检——真出问题要改代码，不能改数据。
        """
        report = check_amend_discipline(judgement.verdicts, ctx.dedup)
        judgement.discipline_issues = list(report.violations)

    def _judge_undecidable(self, judgement: VisitJudgement, version: str = "") -> None:
        """「判不了」条款登记成标灰条目。

        官方文件没给量化界的三条（R16 首诊负责量化界 / R17「及时」记入病历 /
        R18 补记是否违规）不写成硬规则，页面上标灰并显示原文，让质控员知道
        「这一条系统判不了，但原文在这儿」。
        """
        for spec in self.table.undecidable:
            judgement.verdicts.append(
                _stamp(
                    Verdict(
                        rule_code=spec.rule_code,
                        rule_clause=spec.clause,
                        node_kind="",
                        verdict=VERDICT_UNDECIDABLE,
                        basis_clause=spec.clause_quote or spec.reason,
                        reason=spec.product_behavior,
                    ),
                    version,
                )
            )

    # —— 条款判定 ——

    def _judge_rule(
        self,
        rule_code: str,
        ctx: VisitContext,
        judgement: VisitJudgement,
        emitted_groups: Optional[Set[str]] = None,
    ) -> None:
        """按固定顺序判一条条款。

        先按**条款锚定的那条记录的时间**选版本：选中版本之后，这条条款用
        **那一版**的声明与参数判，结论上记的也是那一版的版本号。找不到适用
        版本时进待人工判定队列，写明版本原因，不按旧版蒙混过去。
        """
        rule, version, note = self._resolve_rule(rule_code, ctx)
        if note:
            judgement.notes.append(note)
            return
        if rule is None:
            return
        if version is None and self.index is not None:
            # 事件时间没有适用版本的条款表 —— 拒判，不判违规也不判合规。
            anchor = self._anchor_time(rule_code, ctx)
            detail = (
                no_version_reason(self.index, anchor)
                if self.index is not None and anchor is not None
                else "该条款找不到适用版本的条款表"
            )
            judgement.verdicts.append(
                make_reject(
                    rule_code=rule_code,
                    rule_clause=rule.clause if rule is not None else "",
                    basis_clause=rule.basis_clause if rule is not None else "",
                    missing_fields=("clause_table_version",),
                    detail=detail,
                )
            )
            return

        scope_result = check_scope(rule, ctx)
        if not scope_result.applicable:
            judgement.notes.append(scope_result.reason)
            return

        dept_scope_result = check_dept_scope(rule, ctx)
        if not dept_scope_result.applicable:
            judgement.notes.append(dept_scope_result.reason)
            return

        condition = resolve_trigger(rule, ctx)
        if condition.status == CONDITION_UNKNOWN:
            group = rule.condition_group
            if group and emitted_groups is not None and group in emitted_groups:
                siblings = self.table.rules_in_condition_group(group)
                judgement.notes.append(
                    f"{rule.rule_code}：与 {'、'.join(siblings)} 共用同一个条件字段，"
                    "本组已登记一条待人工判定记录，本次不重复登记"
                )
                return
            if group and emitted_groups is not None:
                emitted_groups.add(group)
            detail = condition.reason
            siblings = self.table.rules_in_condition_group(rule.condition_group)
            if len(siblings) > 1:
                detail = (
                    f"{detail}（同组条款 {'、'.join(siblings)} 共用该条件字段，"
                    "缺一次即整组无法判定）"
                )
            judgement.verdicts.append(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    missing_fields=condition.missing_fields,
                    detail=detail,
                )
            )
            return
        if condition.status != CONDITION_APPLIES:
            if self._transfer_reject(rule, ctx, condition, judgement, emitted_groups):
                return
            judgement.notes.append(f"{rule.rule_code}：{condition.reason}")
            return

        exemption = check_exemption(rule, ctx)
        if exemption.status == EXEMPT_EXEMPT:
            judgement.notes.append(exemption.reason)
            return

        ambiguous = self._ambiguous_nodes_for_rule(rule, ctx)
        if ambiguous:
            # 归位不确定的环节不自动采信：候选文书无法唯一确定时，
            # 「这一环做没做」「哪一份算数」都定不下来，只能交人工挑。
            labels = "、".join(self._label(item) for item in ambiguous)
            judgement.verdicts.append(
                make_reject(
                    rule_code=rule.rule_code,
                    rule_clause=rule.clause,
                    basis_clause=rule.basis_clause,
                    node_kind=ambiguous[0],
                    missing_fields=("placement_ambiguous",),
                    detail=(
                        f"归位不确定，需人工指定，不自动采信候选文书："
                        f"{labels} 本次住院有多份候选文书，"
                        f"无法确定哪一份对应本次事件，本条不判"
                    ),
                )
            )
            return

        operator = OPERATORS.get(rule.operator)
        if operator is None:
            judgement.notes.append(
                f"{rule.rule_code}：算子 {rule.operator} 未实现，本次不判"
            )
            return

        outcome = operator(
            rule,
            ctx,
            version.table if version is not None else self.table,
            self.settings,
        )

        if exemption.status == EXEMPT_UNKNOWN:
            # 豁免标志没取到：本来会判违规的结论降级成拒判（可能命中豁免）。
            outcome.verdicts = [
                downgrade_to_reject(item, (exemption.field,), exemption.reason)
                for item in outcome.verdicts
            ]

        version_label = version.version if version is not None else ""
        judgement.verdicts.extend(
            _stamp(item, version_label) for item in outcome.verdicts
        )
        judgement.notes.extend(outcome.notes)
        judgement.compliant += outcome.compliant

    def _ambiguous_nodes_for_rule(self, rule, ctx: VisitContext) -> Tuple[str, ...]:
        """这条条款涉及的、**归位不确定**的制度节点。

        归位不确定 = 候选文书无法唯一确定（取数层声明，见
        ``csqc.judge.context.AMBIGUOUS_NODES_FIELD``）。这类环节的证据
        不可信：不自动采信任何一份候选文书，条款进待人工判定。

        Args:
            rule: 条款声明。
            ctx: 判定上下文。

        Returns:
            归位不确定的节点类型（按条款里出现的顺序）；没有则空元组。
        """
        if not ctx.ambiguous_nodes:
            return ()
        touched = self._rule_node_kinds(rule)
        return tuple(
            node_kind for node_kind in touched if node_kind in ctx.ambiguous_nodes
        )

    @staticmethod
    def _rule_node_kinds(rule) -> Tuple[str, ...]:
        """一条条款牵涉到的全部制度节点类型（见 :func:`rule_node_kinds`）。"""
        return rule_node_kinds(rule)

    def _label(self, node_kind: str) -> str:
        """制度节点的院内标签（页面上给人看，不是英文键）。"""
        node = self.table.node(node_kind)
        return node.label if node is not None else node_kind

    def _transfer_reject(
        self,
        rule,
        ctx: VisitContext,
        condition,
        judgement: VisitJudgement,
        emitted_groups: Optional[Set[str]] = None,
    ) -> bool:
        """跨院转入且转入记录取不到 → 把「本次不适用」改成「判不了」。

        本次住院是跨院转入、转入记录又没取到时，「这个环节在本院一条记录都
        没有」不能直接判「本次不适用」——转入前可能已经发生过了（比如术前
        讨论在外院做的、会诊在外院发的）。查不到记录 ≠ 没做，只能判不了，
        交人工核对。

        Returns:
            是否已登记拒判（是则本条不再按「不适用」处理）。
        """
        if not condition.event_missing:
            return False
        if not rule.params.get("transfer_sensitive"):
            return False
        if not ctx.transfer_flag or ctx.transfer_record_status != "missing":
            return False

        group = rule.condition_group
        if group and emitted_groups is not None:
            if group in emitted_groups:
                siblings = self.table.rules_in_condition_group(group)
                judgement.notes.append(
                    f"{rule.rule_code}：与 {'、'.join(siblings)} 共用同一个条件字段，"
                    "本组已登记一条待人工判定记录，本次不重复登记"
                )
                return True
            emitted_groups.add(group)

        judgement.verdicts.append(
            make_reject(
                rule_code=rule.rule_code,
                rule_clause=rule.clause,
                basis_clause=rule.basis_clause,
                missing_fields=("transfer_record",),
                detail=(
                    "本次住院是跨院转入，转入记录没取到：该环节可能在转入前"
                    "就发生过了，本院查不到记录不等于没做，请人工核对"
                ),
            )
        )
        return True

    def _resolve_rule(self, rule_code: str, ctx: VisitContext):
        """按锚定时间选版本，并取出该版本里的这条条款。

        Args:
            rule_code: 条款号。
            ctx: 判定上下文。

        Returns:
            ``(条款声明, 版本, 说明)``。几种情形：

            * 找到适用版本 → ``(该版本的条款声明, 版本, "")``；
            * 没有适用版本 → ``(条款声明, None, "")``，调用方据此拒判；
            * 这一版没有这条条款 / 这条条款当时还没生效 → ``(None, 版本, 说明)``，
              调用方把说明记进「本次不判」，不静默吞掉。
        """
        anchor = self._anchor_time(rule_code, ctx)
        if self.index is None:
            return self.table.rule(rule_code), None, ""

        version = self.index.version_for(anchor)
        if version is None:
            return self._rule_decl(rule_code), None, ""

        rule = version.table.rule(rule_code)
        if rule is None:
            # 这一版没有这条条款 —— 可能是新版撤回，也可能是旧版才有。
            declaring = self._declaring_version(rule_code)
            if declaring == version.version:
                return None, None, ""
            return (
                None,
                version,
                f"{rule_code}：{version.version} 版条款表没有这一条"
                f"（该条款在 {declaring} 版），本次不判",
            )
        if not rule_effective_now(rule, anchor):
            return (
                None,
                version,
                f"{rule_code}：该条款在 {anchor:%Y-%m-%d} 尚未生效"
                f"（生效 {rule.effective_from}），本次不判",
            )
        return rule, version, ""

    def _declaring_version(self, rule_code: str) -> str:
        """这条条款在哪个版本里声明着（用于说明「哪一版才有这条」）。"""
        if self.index is None:
            return self.table.version
        for version in self.index.versions:
            if version.table.rule(rule_code) is not None:
                return version.version
        return self.table.version


def build_contexts(
    events: Sequence,
    *,
    dept_codes: Optional[Mapping[str, str]] = None,
    raw_contexts: Optional[Mapping[str, Mapping[str, object]]] = None,
    placements: Optional[Mapping[str, Mapping[str, object]]] = None,
    signers: Optional[Mapping[str, Sequence[Signer]]] = None,
    signature_sources: Optional[Mapping[str, Mapping[str, str]]] = None,
    event_time_fields: Optional[Mapping[str, str]] = None,
    unavailable_sources: Optional[Mapping[str, Sequence[str]]] = None,
) -> List[VisitContext]:
    """把一批事件按住院号组装成判定上下文。

    同一份文书从批次 xlsx 与 HIS 只读视图两条路径进来时，这里先做**跨来源
    去重**（按文书号），只留一条记录参与判定，来源标记全部保留——同一份
    病历被两条渠道各送一次，不该判出两条断点。

    Args:
        events: 三条取数适配层产出的一致内部结构。
        dept_codes: 住院号 → 科室码。
        raw_contexts: 住院号 → 原始院内上下文字段。
        placements: 住院号 → {文书号: 归位结果}。
        signers: 住院号 → {文书号: 签名列表}。
        signature_sources: 住院号 → {文书号: 签名来源状态}。
        event_time_fields: 住院号 → {文书号: 时间口径字段名}。
        unavailable_sources: 住院号 → 事件源不可用的制度节点类型。

    Returns:
        按住院号排序的上下文列表。
    """
    grouped: Dict[str, List] = {}
    for event in events:
        grouped.setdefault(event.visit_no, []).append(event)

    dept_codes = dept_codes or {}
    raw_contexts = raw_contexts or {}
    placements = placements or {}
    signers = signers or {}
    signature_sources = signature_sources or {}
    event_time_fields = event_time_fields or {}
    unavailable_sources = unavailable_sources or {}

    contexts: List[VisitContext] = []
    for visit_no, visit_events in sorted(grouped.items()):
        merged = _merge_visit_events(visit_events)
        context = build_visit_context(
            visit_no,
            merged.events,
            dept_code=dept_codes.get(visit_no, ""),
            raw_context=raw_contexts.get(visit_no),
            placements=placements.get(visit_no),
            signers=signers.get(visit_no),
            signature_sources=signature_sources.get(visit_no),
            event_time_fields=event_time_fields.get(visit_no),
            unavailable_sources=unavailable_sources.get(visit_no, ()),
            source_marks=merged.source_marks,
            merge_conflicts=merged.conflicts,
        )
        contexts.append(context)
    return contexts


def _merge_visit_events(events: Sequence):
    """按来源分组后做跨来源去重。

    来源从事件自己的来源指针判断（``batch_xlsx:…`` / ``db_view:…`` /
    ``mdm_api:…``），这样调用方不必额外维护「这条事件来自哪条渠道」。
    """
    by_source: Dict[str, List] = {}
    for event in events:
        by_source.setdefault(source_of_ref(event.source_ref), []).append(event)
    return merge_sources(by_source)


def _cluster_inputs(contexts: Sequence[VisitContext]):
    """取共因归并要用的三张映射。

    * **书写人**取自事件自带的人工号，按「（住院号, 文书号）」两键存——文书号
      在不同住院间可能撞号，只按文书号存会串号；
    * **责任科室**取住院所在科室；
    * **责任班组**是书写人取不到时的兜底，来自院内上下文字段。

    Args:
        contexts: 各次住院的判定上下文。

    Returns:
        ``(staff_by_visit_doc, dept_by_visit, team_by_visit)``。
    """
    staff_by_visit_doc: Dict[Tuple[str, str], str] = {}
    dept_by_visit: Dict[str, str] = {}
    team_by_visit: Dict[str, str] = {}

    for ctx in contexts:
        dept_by_visit[ctx.visit_no] = ctx.dept_code
        team_by_visit[ctx.visit_no] = ctx.context_values.get("team_code", "")
        for event in ctx.events:
            if not event.staff_code:
                continue
            staff_by_visit_doc.setdefault((ctx.visit_no, event.doc_id), event.staff_code)

    return staff_by_visit_doc, dept_by_visit, team_by_visit
