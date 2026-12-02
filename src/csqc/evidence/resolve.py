"""结论与证据的解析：把一条判定结论挂到条款快照与采信证据上。

判定留痕的**结论哈希**覆盖采信的证据，因此「同一次住院、同一版条款重跑，
哈希逐字相同」这条纪律要求：算证据的算法只有**一份**。本模块就是那一份。

两条判定路径都走它：

* **判定 worker**（全量重算，一批住院全判一遍）；
* **增量判定**（只重判受影响的住院与链路，见 :mod:`csqc.judge.incremental`）。

两条路径算出的结论哈希因此**逐字可比**。这不是洁癖：增量重算要能说清
「哪些结论没变」，前提是它算出来的哈希与全量重算算出来的是同一个东西；
否则「其实没变的结论」会被算成变了，页面上的「未受影响」就成了空话。

解析两件事：

* **条款声明** —— 按结论上记的版本号取那一版的条款表与条款声明。结论要能
  指回「当时依据的是哪一版原文」；
* **采信证据** —— 只认三件事同时成立的证据：结论确实指名了这份文书、证据
  索引里确实采信了这条边、这条边确实属于**这条条款声明的依赖边**。
"""

from __future__ import annotations

from typing import Dict, List, Mapping, Optional, Set, Tuple

from ..judge.verdicts import (
    VERDICT_AMENDED,
    VERDICT_COLLATERAL_MISSING,
    VERDICT_REJECTED,
    VERDICT_UNDECIDABLE,
)
from ..models import Verdict
from ..rules.loader import RuleTableIndex
from ..rules.schema import RuleSpec, RuleTable
from .indexer import EvidenceIndex, EvidenceTriplet

#: 框架算子的结论 → 算子名。
#:
#: 条款算子（倒挂 / 缺环 / 频次 / 时限 / 双签 / 条件触发）的算子名记在条款
#: 声明上，随条款快照一起留；框架算子的结论没有条款声明可依，这里按结论
#: 类型补上算子名——留痕里写「哪一步没判出来」，而不是一个空字段。
FRAMEWORK_OPERATORS: Mapping[str, str] = {
    VERDICT_REJECTED: "reject",
    VERDICT_AMENDED: "amended",
    VERDICT_UNDECIDABLE: "undecidable",
    VERDICT_COLLATERAL_MISSING: "missing",
}


class EvidenceResolver:
    """把判定结论解析成「条款声明 + 采信证据三元组」。

    Attributes:
        table: 条款表（规则真源）。
        index: 条款表版本索引；给了它就按结论上记的版本号取那一版条款表。
    """

    def __init__(
        self,
        table: RuleTable,
        *,
        index: Optional[RuleTableIndex] = None,
    ) -> None:
        """Args:
        table: 条款表。
        index: 条款表版本索引；缺省单表模式。
        """
        self.table = table
        self.index = index
        self._unique_pairs_cache: Optional[Set[Tuple[str, str]]] = None

    # —— 条款声明 ——

    def rule_for(self, verdict: Verdict) -> Tuple[Optional[RuleSpec], RuleTable]:
        """取这条结论当时依据的条款声明与那一版条款表。

        按结论上记的版本号找那一版的条款表与条款声明；这一版里没有这条
        条款（新版撤回 / 旧版才有）时，退到**声明它的那一版**取原文，但版本
        仍记判定时用的那一版——回放要按当时那版对账。

        Args:
            verdict: 判定结论。

        Returns:
            ``(条款声明, 那一版条款表)``。框架算子的结论没有条款声明，
            条款声明为 ``None``。
        """
        version_table = self.table
        if self.index is not None and verdict.table_version:
            for version in self.index.versions:
                if version.version == verdict.table_version:
                    version_table = version.table
                    break

        rule = None
        if verdict.rule_code:
            rule = version_table.rule(verdict.rule_code)
            if rule is None and self.index is not None:
                for version in self.index.versions:
                    found = version.table.rule(verdict.rule_code)
                    if found is not None:
                        rule = found
                        break
        return rule, version_table

    # —— 采信证据 ——

    def evidence_for(
        self,
        verdict: Verdict,
        index: EvidenceIndex,
        rule: Optional[RuleSpec],
    ) -> List[EvidenceTriplet]:
        """这条结论采信的证据三元组。

        只认三件事同时成立的证据：结论确实指名了这份文书、证据索引里确实
        采信了这条边、这条边确实属于**这条条款声明的依赖边**。

        最后一条最要紧：一个「（制度节点, 关系）」可能同时参与好几条条款
        （术前讨论的 ``precedes`` 既在 R1 的倒挂依赖里，也在 R3 的依赖里）。
        这种边挂哪一版的条款快照都不唯一，就不挂——留空并在留痕里说清，
        不硬填一个看着像真的快照 id。

        Args:
            verdict: 判定结论。
            index: 该次住院的证据索引。
            rule: 该结论对应的条款声明。

        Returns:
            采信的证据三元组列表。
        """
        doc_ids = {
            ref.doc_id for ref in getattr(verdict, "evidence", ()) if ref.doc_id
        }
        if verdict.doc_id:
            doc_ids.add(verdict.doc_id)
        if not doc_ids:
            return []

        pairs = set()
        if rule is not None:
            for edge in rule.edges:
                pairs.add((edge.left_node_kind, edge.relation))
                pairs.add((edge.right_node_kind, edge.relation))

        unique_pairs = self.unique_edge_pairs()
        result: List[EvidenceTriplet] = []
        for edge in index.adopted_edges:
            triplet = edge.triplet
            if triplet.doc_id not in doc_ids:
                continue
            pair = (triplet.node_kind, triplet.relation)
            if pairs and pair not in pairs:
                continue
            if pair not in unique_pairs:
                # 这条边同时参与多条条款，条款快照 id 不唯一 —— 不挂。
                continue
            result.append(triplet)
        return result

    def unique_edge_pairs(self) -> Set[Tuple[str, str]]:
        """只被**唯一一条条款**声明过的「（制度节点, 关系）」。

        只有这样的边才能唯一地挂上一条款快照 id；被多条条款共享的边
        （急 / 普通会诊时限共用 ``within``、R1 与 R3 共用术前讨论的
        ``precedes``）不挂——宁可留空，不挂一个看着像真的快照 id。
        """
        if self._unique_pairs_cache is None:
            owners: Dict[Tuple[str, str], Set[str]] = {}
            for rule in self.table.rules:
                for edge in rule.edges:
                    for pair in (
                        (edge.left_node_kind, edge.relation),
                        (edge.right_node_kind, edge.relation),
                    ):
                        owners.setdefault(pair, set()).add(rule.rule_code)
            self._unique_pairs_cache = {
                pair for pair, codes in owners.items() if len(codes) == 1
            }
        return self._unique_pairs_cache

    # —— 算子名 ——

    @staticmethod
    def operator_of(verdict: Verdict) -> str:
        """这条结论走的算子名。

        结论本身不记算子（算子记在条款声明上），但框架算子的结论没有条款
        声明可依——这类结论把算子名记在留痕上，页面上才说得出「这是哪一步
        没判出来」。
        """
        return FRAMEWORK_OPERATORS.get(verdict.verdict, "")


__all__ = ["EvidenceResolver", "FRAMEWORK_OPERATORS"]
