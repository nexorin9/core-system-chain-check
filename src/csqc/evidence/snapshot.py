"""条款依据快照与判定留痕。

判定必须**可解释、可回放**：结论一旦生成，就要能说清当时依据的是哪一版
条款表的哪一条原文、走的哪个算子、参数是什么、采信了哪些文书。

留三样东西：

* **条款快照**（:class:`ClauseSnapshot`）—— 条款号、条款定位、原文摘录、
  条款表版本号、算子名与参数、依赖边两侧的时间字段、依据文件与文号。
  快照按内容哈希取 id：同样的条款内容永远得到同一个快照 id。
* **判定快照**（:class:`JudgementSnapshot`）—— 一次判定的结论、依据串、
  条款表版本、条款快照 id、算子名与参数、依赖边两侧的时间字段、采信的
  证据三元组、以及一个**结论哈希**。结论哈希覆盖结论与证据，因此同一次
  住院、同一版条款重跑，哈希逐字相同。
* **判定留痕表** —— 落 SQLite，键 ``(住院, 条款, 节点, 文书, 版本)``，
  重跑只更新不新增；换版本另起一条，旧版本的结论仍按旧版本回放。

依赖边两侧的时间字段**逐条边**留：一条条款可能声明多条依赖边（倒挂那条、
时限那条各用各的口径），只留第一条的口径，回放时就说不出「当时比的是
哪两个时刻」。因此条款快照里存的是整张依赖边表（``edges_json``）。

版本切换的处理是这一层的关键：制度条款会改版，改版后**旧结论不能被新版本
污染**——2026 年 11 月判的那次查房频次不足，依据的是当时那版条款，回放时
仍然按当时那版算。因此快照里存的是**条款文本本身**，不是条款号。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..models import Verdict
from ..rules.schema import RuleSpec, RuleTable
from .indexer import EvidenceIndex, EvidenceTriplet, LineRef

#: 结论哈希的输入字段（顺序固定，便于逐字比对与复现）。
_HASH_FIELDS: Tuple[str, ...] = (
    "visit_no",
    "rule_code",
    "node_kind",
    "doc_id",
    "verdict",
    "basis_clause",
    "table_version",
    "snapshot_id",
)


def _canonical(payload: Any) -> str:
    """把任意结构转成**稳定**的 JSON 文本。

    键排序、不转义中文、不留多余空白——同样的内容永远得到同样的字符串，
    哈希才有意义。
    """
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    """文本的 sha256 十六进制摘要。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    """当前时间，统一 ``YYYY-MM-DD HH:MM:SS`` 形态。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class ClauseSnapshot:
    """一条条款在某一版条款表下的**文本快照**。

    Attributes:
        snapshot_id: 内容哈希（同内容同 id，跨版本不同 id）。
        rule_code: 条款号。
        rule_clause: 条款定位（章节 · 条次）。
        clause_quote: 原文摘录。
        table_version: 条款表版本号。
        operator: 判定算子名。
        params_json: 算子参数的稳定 JSON。
        left_time_field / right_time_field: **第一条**依赖边两侧的时间字段口径。
        edges_json: 全部依赖边的稳定 JSON，逐条边带两侧时间字段。
        basis_title / basis_doc_number / basis_source_file: 依据文件与文号。
        created_at: 快照落库时间。
    """

    snapshot_id: str
    rule_code: str
    rule_clause: str
    clause_quote: str
    table_version: str
    operator: str
    params_json: str
    left_time_field: str
    right_time_field: str
    basis_title: str
    basis_doc_number: str
    basis_source_file: str
    created_at: str
    edges_json: str = ""

    @property
    def params(self) -> Dict[str, Any]:
        """算子参数（从稳定 JSON 解回来）。"""
        try:
            loaded = json.loads(self.params_json or "{}")
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}

    @property
    def edges(self) -> List[Dict[str, str]]:
        """全部依赖边（逐条带两侧时间字段）。

        形如 ``{"from_kind": …, "relation": …, "to_kind": …,
        "left_time_field": …, "right_time_field": …}``。
        """
        try:
            loaded = json.loads(self.edges_json or "[]")
        except json.JSONDecodeError:
            return []
        return [dict(item) for item in loaded if isinstance(item, Mapping)]


@dataclass(frozen=True)
class JudgementSnapshot:
    """一次判定的留痕。

    Attributes:
        visit_no: 住院号。
        rule_code: 条款号；框架算子产生的结论（拒判 / 补记 / 判不了）为空串。
        node_kind: 被判的制度节点。
        doc_id: 采信的文书号。
        verdict: 结论取值。
        basis_clause: 依据串（条款号 + 原文摘录）。
        table_version: 判定时所用的条款表版本。
        snapshot_id: 关联的条款快照 id。
        decision_hash: 结论哈希，覆盖结论与证据。
        evidence_json: 采信证据三元组的稳定 JSON。
        operator: 判定算子名。
        params_json: 算子参数的稳定 JSON（与条款快照一致，留一份在留痕行里，
            导出材料时不必再关联条款快照表）。
        edges_json: 全部依赖边的稳定 JSON（逐条边带两侧时间字段）。
        decided_at: 判定时间。
    """

    visit_no: str
    rule_code: str
    node_kind: str
    doc_id: str
    verdict: str
    basis_clause: str
    table_version: str
    snapshot_id: str
    decision_hash: str
    evidence_json: str
    operator: str
    decided_at: str
    params_json: str = ""
    edges_json: str = ""

    @property
    def evidence(self) -> List[EvidenceTriplet]:
        """采信的证据三元组。"""
        try:
            loaded = json.loads(self.evidence_json or "[]")
        except json.JSONDecodeError:
            return []
        items: List[EvidenceTriplet] = []
        for raw in loaded:
            if not isinstance(raw, Mapping):
                continue
            items.append(EvidenceTriplet.from_row(raw))
        return items

    @property
    def params(self) -> Dict[str, Any]:
        """算子参数（从稳定 JSON 解回来）。"""
        try:
            loaded = json.loads(self.params_json or "{}")
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}

    @property
    def edges(self) -> List[Dict[str, str]]:
        """全部依赖边（逐条带两侧时间字段）。"""
        try:
            loaded = json.loads(self.edges_json or "[]")
        except json.JSONDecodeError:
            return []
        return [dict(item) for item in loaded if isinstance(item, Mapping)]


def _edge_rows(rule: Optional[RuleSpec]) -> List[Dict[str, str]]:
    """条款声明的依赖边 → 稳定 JSON 可序列化的行。

    每条边带两侧的时间字段口径：回放时要说得出「当时比的是哪两个时刻」，
    只留第一条边不够。
    """
    if rule is None:
        return []
    rows: List[Dict[str, str]] = []
    for edge in rule.edges:
        rows.append(
            {
                "from_kind": edge.left_node_kind,
                "relation": edge.relation,
                "to_kind": edge.right_node_kind,
                "left_time_field": edge.left_time_field,
                "right_time_field": edge.right_time_field,
            }
        )
    return rows


def make_clause_snapshot(
    rule: Optional[RuleSpec],
    table: RuleTable,
    *,
    rule_code: str = "",
    rule_clause: str = "",
    clause_quote: str = "",
    operator: str = "",
    created_at: Optional[str] = None,
) -> ClauseSnapshot:
    """按条款表生成条款文本快照。

    Args:
        rule: 条款声明；框架算子产生的结论没有条款声明时传 ``None``。
        table: 条款表（取版本号与依据声明）。
        rule_code: 无条款声明时的条款号。
        rule_clause: 无条款声明时的条款定位。
        clause_quote: 无条款声明时的原文摘录。
        operator: 无条款声明时的算子名。
        created_at: 快照时间；缺省取当前时间。

    Returns:
        :class:`ClauseSnapshot`。快照 id 是内容的哈希：同样的内容永远得到
        同一个 id，条款改一个字 id 就变。
    """
    if rule is not None:
        code = rule.rule_code
        clause = rule.clause
        quote = rule.clause_quote
        op = rule.operator
        params: Mapping[str, Any] = rule.params
        left_time = rule.left_time_field
        right_time = rule.right_time_field
    else:
        code = rule_code
        clause = rule_clause
        quote = clause_quote
        op = operator
        params = {}
        left_time = ""
        right_time = ""

    params_json = _canonical(dict(params))
    edges_json = _canonical(_edge_rows(rule))
    payload = {
        "rule_code": code,
        "rule_clause": clause,
        "clause_quote": quote,
        "table_version": table.version,
        "operator": op,
        "params": params_json,
        "left_time_field": left_time,
        "right_time_field": right_time,
        "edges": edges_json,
        "basis": dict(table.basis),
    }
    snapshot_id = _sha256(_canonical(payload))

    return ClauseSnapshot(
        snapshot_id=snapshot_id,
        rule_code=code,
        rule_clause=clause,
        clause_quote=quote,
        table_version=table.version,
        operator=op,
        params_json=params_json,
        left_time_field=left_time,
        right_time_field=right_time,
        basis_title=str(table.basis.get("title", "")),
        basis_doc_number=str(table.basis.get("doc_number", "")),
        basis_source_file=str(table.basis.get("source_file", "")),
        created_at=created_at or _now(),
        edges_json=edges_json,
    )


def make_judgement_snapshot(
    visit_no: str,
    verdict: Verdict,
    clause_snapshot: ClauseSnapshot,
    evidence: Sequence[EvidenceTriplet] = (),
    *,
    operator: str = "",
    decided_at: Optional[str] = None,
) -> JudgementSnapshot:
    """按一条判定结论生成判定留痕。

    Args:
        visit_no: 住院号。
        verdict: 判定结论。
        clause_snapshot: 该结论对应的条款快照。
        evidence: 采信的证据三元组。
        operator: 判定算子名；缺省取条款快照里的算子。
        decided_at: 判定时间；缺省取当前时间。

    Returns:
        :class:`JudgementSnapshot`。结论哈希覆盖结论与证据，因此同一次住院、
        同一版条款重跑，哈希逐字相同。
    """
    ordered = sorted(
        evidence,
        key=lambda item: (item.node_kind, item.doc_id, item.relation),
    )
    evidence_json = _canonical([item.to_row() for item in ordered])

    payload = {
        "visit_no": visit_no,
        "rule_code": verdict.rule_code,
        "node_kind": verdict.node_kind,
        "doc_id": verdict.doc_id,
        "verdict": verdict.verdict,
        "basis_clause": verdict.basis_clause,
        "table_version": clause_snapshot.table_version,
        "snapshot_id": clause_snapshot.snapshot_id,
        "evidence": evidence_json,
    }
    decision_hash = _sha256(_canonical(payload))

    return JudgementSnapshot(
        visit_no=visit_no,
        rule_code=verdict.rule_code,
        node_kind=verdict.node_kind,
        doc_id=verdict.doc_id,
        verdict=verdict.verdict,
        basis_clause=verdict.basis_clause,
        table_version=clause_snapshot.table_version,
        snapshot_id=clause_snapshot.snapshot_id,
        decision_hash=decision_hash,
        evidence_json=evidence_json,
        operator=operator or clause_snapshot.operator,
        decided_at=decided_at or _now(),
        params_json=clause_snapshot.params_json,
        edges_json=clause_snapshot.edges_json,
    )


class SnapshotStore:
    """条款快照与判定留痕的持久化。

    落 SQLite：``clause_snapshots`` 存条款文本快照，``judgement_snapshots``
    存判定留痕，``evidence_triplets`` 存采信的证据三元组。
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @property
    def connection(self) -> sqlite3.Connection:
        """底层库连接（调用方要在同一事务里写别的表时用）。"""
        return self._connection

    # —— 写 ——

    def store_clause(self, snapshot: ClauseSnapshot) -> bool:
        """落条款快照。

        Returns:
            True 表示新写入；False 表示此前已落过同一份（内容哈希相同）。
        """
        cursor = self._connection.execute(
            """
            INSERT OR IGNORE INTO clause_snapshots (
                snapshot_id, rule_code, rule_clause, clause_quote,
                table_version, operator, params_json,
                left_time_field, right_time_field,
                basis_title, basis_doc_number, basis_source_file,
                edges_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot.snapshot_id,
                snapshot.rule_code,
                snapshot.rule_clause,
                snapshot.clause_quote,
                snapshot.table_version,
                snapshot.operator,
                snapshot.params_json,
                snapshot.left_time_field,
                snapshot.right_time_field,
                snapshot.basis_title,
                snapshot.basis_doc_number,
                snapshot.basis_source_file,
                snapshot.edges_json,
                snapshot.created_at,
            ),
        )
        return cursor.rowcount > 0

    def store_judgement(self, record: JudgementSnapshot) -> bool:
        """落判定留痕。

        同一住院、同一条款、同一节点、同一文书、同一版本只落一条：重跑
        不会产生第二条，旧结论也不会被覆盖。
        """
        cursor = self._connection.execute(
            """
            INSERT OR IGNORE INTO judgement_snapshots (
                visit_no, rule_code, node_kind, doc_id, verdict, basis_clause,
                table_version, snapshot_id, decision_hash, evidence_json,
                operator, params_json, edges_json, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.visit_no,
                record.rule_code,
                record.node_kind,
                record.doc_id,
                record.verdict,
                record.basis_clause,
                record.table_version,
                record.snapshot_id,
                record.decision_hash,
                record.evidence_json,
                record.operator,
                record.params_json,
                record.edges_json,
                record.decided_at,
            ),
        )
        return cursor.rowcount > 0

    def upsert_judgement(self, record: JudgementSnapshot) -> str:
        """落判定留痕，并回报**落法**。

        三种落法：

        * ``inserted`` —— 此前没有这条留痕（新结论）；
        * ``unchanged`` —— 此前落过且**结论哈希逐字相同**：一个字段都不改，
          留痕行连 ``decided_at`` 都保持原样。这是增量判定「未受影响的结论
          保持原哈希」的落点——不写，就是没动过；
        * ``updated`` —— 此前落过但结论哈希变了（结论确实变了）：**改写这一
          行**，不新增行。留痕表一行只留一个「当时怎么判的」，改版重判不
          该把旧结论堆成两条。

        Args:
            record: 判定留痕。

        Returns:
            ``inserted`` / ``unchanged`` / ``updated``。
        """
        row = self._connection.execute(
            """
            SELECT decision_hash FROM judgement_snapshots
            WHERE visit_no = ? AND rule_code = ? AND node_kind = ?
              AND doc_id = ? AND table_version = ?
            """,
            (
                record.visit_no,
                record.rule_code,
                record.node_kind,
                record.doc_id,
                record.table_version,
            ),
        ).fetchone()
        if row is None:
            self.store_judgement(record)
            return "inserted"
        if str(row["decision_hash"]) == record.decision_hash:
            return "unchanged"
        self._connection.execute(
            """
            UPDATE judgement_snapshots SET
                verdict = ?, basis_clause = ?, snapshot_id = ?,
                decision_hash = ?, evidence_json = ?, operator = ?,
                params_json = ?, edges_json = ?, decided_at = ?
            WHERE visit_no = ? AND rule_code = ? AND node_kind = ?
              AND doc_id = ? AND table_version = ?
            """,
            (
                record.verdict,
                record.basis_clause,
                record.snapshot_id,
                record.decision_hash,
                record.evidence_json,
                record.operator,
                record.params_json,
                record.edges_json,
                record.decided_at,
                record.visit_no,
                record.rule_code,
                record.node_kind,
                record.doc_id,
                record.table_version,
            ),
        )
        return "updated"

    def store_evidence(
        self,
        visit_no: str,
        triplets: Sequence[EvidenceTriplet],
    ) -> int:
        """落采信的证据三元组（同一住院内按文书 + 节点 + 关系幂等）。

        Returns:
            新写入的条数。
        """
        written = 0
        for item in triplets:
            cursor = self._connection.execute(
                """
                INSERT OR IGNORE INTO evidence_triplets (
                    visit_no, doc_id, node_kind, relation,
                    event_time, source_ref, line_no, paragraph_no,
                    snapshot_id, amend_flag, mask_reason, mask_detail, adopted
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    visit_no,
                    item.doc_id,
                    item.node_kind,
                    item.relation,
                    item.event_time,
                    item.source_ref,
                    item.line_no,
                    item.paragraph_no,
                    item.snapshot_id,
                    1 if item.amend_flag else 0,
                    "采信",
                    "",
                ),
            )
            written += cursor.rowcount if cursor.rowcount > 0 else 0
        return written

    def store_evidence_index(
        self,
        visit_no: str,
        index: EvidenceIndex,
    ) -> int:
        """落一整份证据索引（连掩码分类一起落）。

        落盘按边的稳定键 ``(文书, 制度节点, 关系)`` 幂等：同一次住院重复
        落盘不会多出第二条。被剔除的边**也落**——剔除原因要能回看，
        否则「为什么这条没进结论」就没人答得上。

        Args:
            visit_no: 住院号。
            index: 证据索引。

        Returns:
            新写入的条数。
        """
        written = 0
        for row in index.to_rows():
            cursor = self._connection.execute(
                """
                INSERT OR IGNORE INTO evidence_triplets (
                    visit_no, doc_id, node_kind, relation,
                    event_time, source_ref, line_no, paragraph_no,
                    snapshot_id, amend_flag, mask_reason, mask_detail, adopted
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    visit_no,
                    row["doc_id"],
                    row["node_kind"],
                    row["relation"],
                    row["event_time"],
                    row["source_ref"],
                    row["line_no"],
                    row["paragraph_no"],
                    row["snapshot_id"],
                    row["amend_flag"],
                    row["mask_reason"],
                    row["mask_detail"],
                    row["adopted"],
                ),
            )
            written += cursor.rowcount if cursor.rowcount > 0 else 0
        return written

    # —— 读 ——

    def clause(self, snapshot_id: str) -> Optional[ClauseSnapshot]:
        """按快照 id 取条款快照。"""
        row = self._connection.execute(
            "SELECT * FROM clause_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if row is None:
            return None
        return ClauseSnapshot(
            snapshot_id=str(row["snapshot_id"]),
            rule_code=str(row["rule_code"]),
            rule_clause=str(row["rule_clause"]),
            clause_quote=str(row["clause_quote"]),
            table_version=str(row["table_version"]),
            operator=str(row["operator"]),
            params_json=str(row["params_json"]),
            left_time_field=str(row["left_time_field"]),
            right_time_field=str(row["right_time_field"]),
            basis_title=str(row["basis_title"]),
            basis_doc_number=str(row["basis_doc_number"]),
            basis_source_file=str(row["basis_source_file"]),
            created_at=str(row["created_at"]),
            edges_json=str(row["edges_json"]),
        )

    def judgements(
        self,
        visit_no: Optional[str] = None,
        table_version: Optional[str] = None,
    ) -> List[JudgementSnapshot]:
        """取判定留痕，可按住院号与条款表版本过滤。

        排序固定为住院号、条款号、节点、文书，页面上「这条住院当时怎么判的」
        列表因此是稳定的。
        """
        clauses: List[str] = []
        params: List[Any] = []
        if visit_no is not None:
            clauses.append("visit_no = ?")
            params.append(visit_no)
        if table_version is not None:
            clauses.append("table_version = ?")
            params.append(table_version)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._connection.execute(
            f"""
            SELECT * FROM judgement_snapshots {where}
            ORDER BY visit_no, rule_code, node_kind, doc_id, table_version
            """,
            params,
        ).fetchall()
        return [
            JudgementSnapshot(
                visit_no=str(row["visit_no"]),
                rule_code=str(row["rule_code"]),
                node_kind=str(row["node_kind"]),
                doc_id=str(row["doc_id"]),
                verdict=str(row["verdict"]),
                basis_clause=str(row["basis_clause"]),
                table_version=str(row["table_version"]),
                snapshot_id=str(row["snapshot_id"]),
                decision_hash=str(row["decision_hash"]),
                evidence_json=str(row["evidence_json"]),
                operator=str(row["operator"]),
                decided_at=str(row["decided_at"]),
                params_json=str(row["params_json"]),
                edges_json=str(row["edges_json"]),
            )
            for row in rows
        ]

    def replay(
        self, visit_no: str, table_version: str
    ) -> List[JudgementSnapshot]:
        """按当时的条款表版本回放某次住院的判定结论。

        换版本后旧结论仍按旧版本取得到——旧结论不被新版本污染。
        """
        return self.judgements(visit_no=visit_no, table_version=table_version)

    def versions(self, visit_no: str) -> List[str]:
        """列出某次住院留下过结论的条款表版本（升序）。"""
        rows = self._connection.execute(
            """
            SELECT DISTINCT table_version FROM judgement_snapshots
            WHERE visit_no = ? ORDER BY table_version
            """,
            (visit_no,),
        ).fetchall()
        return [str(row["table_version"]) for row in rows]

    def evidence(self, visit_no: str) -> List[EvidenceTriplet]:
        """取某次住院落下的证据三元组。"""
        return [
            EvidenceTriplet.from_row(row)
            for row in self.evidence_rows(visit_no)
        ]

    def evidence_rows(self, visit_no: str) -> List[Dict[str, Any]]:
        """取某次住院落下的证据行（含掩码分类）。

        按**落盘顺序**返回（``id`` 递增）——落盘顺序就是证据产生的顺序，
        服务重启后重建的索引与重启前逐字相同。
        """
        rows = self._connection.execute(
            """
            SELECT doc_id, node_kind, relation, event_time, source_ref,
                   line_no, paragraph_no, snapshot_id, amend_flag,
                   mask_reason, mask_detail, adopted
            FROM evidence_triplets WHERE visit_no = ?
            ORDER BY id
            """,
            (visit_no,),
        ).fetchall()
        return [dict(row) for row in rows]

    def evidence_index(self, visit_no: str) -> EvidenceIndex:
        """取某次住院落下的证据索引（连掩码分类一起取回）。

        服务重启后重建的索引与重启前逐字相同——掩码是落盘的，不是内存里的
        临时状态。
        """
        rows = self.evidence_rows(visit_no)
        line_refs = {
            str(row["doc_id"]): LineRef.from_row(row)
            for row in rows
        }
        return EvidenceIndex.from_rows(rows, line_refs=line_refs)

    def attach_snapshot(
        self,
        visit_no: str,
        snapshot_id: str,
        evidence: Sequence[EvidenceTriplet],
    ) -> int:
        """把条款快照 id 写回已落库的证据行。

        证据行先由索引落盘（带掩码分类），判定留痕落下来之后才知道这条证据
        当时依据的是哪一版条款原文——这时把快照 id 补写回去，页面回指就能
        直接点开「当时那版的原文」。

        只补写**采信**的证据行；被剔除的边不参与判定，不挂条款快照。

        Args:
            visit_no: 住院号。
            snapshot_id: 条款快照 id。
            evidence: 该次结论采信的证据三元组。

        Returns:
            补写了多少行。
        """
        if not snapshot_id:
            return 0
        written = 0
        for item in evidence:
            cursor = self._connection.execute(
                """
                UPDATE evidence_triplets SET snapshot_id = ?
                WHERE visit_no = ? AND doc_id = ? AND node_kind = ?
                  AND relation = ? AND adopted = 1
                """,
                (
                    snapshot_id,
                    visit_no,
                    item.doc_id,
                    item.node_kind,
                    item.relation,
                ),
            )
            written += cursor.rowcount if cursor.rowcount > 0 else 0
        return written


def record_judgement(
    store: SnapshotStore,
    visit_no: str,
    verdict: Verdict,
    table: RuleTable,
    *,
    rule: Optional[RuleSpec] = None,
    evidence: Sequence[EvidenceTriplet] = (),
    operator: str = "",
    decided_at: Optional[str] = None,
    version_table: Optional[RuleTable] = None,
) -> JudgementSnapshot:
    """记一条判定：落条款快照 + 落判定留痕 + 落证据三元组。

    这是判定内核与证据层之间的唯一入口——业务代码不直接写这三张表。

    Args:
        store: 快照存储。
        visit_no: 住院号。
        verdict: 判定结论。
        table: 条款表（一般是当前版本）。
        rule: 该结论对应的条款声明；框架算子的结论没有条款声明时传 ``None``。
        evidence: 采信的证据三元组。
        operator: 判定算子名。
        decided_at: 判定时间。
        version_table: **判定时实际所用的那一版**条款表。条款表按事件时间选
            版本时，同一次住院的不同结论可能不是同一版；给了它，条款快照
            就落当时那版的原文与版本号——旧结论回放时按旧版算，不被新版污染。

    Returns:
        落库的 :class:`JudgementSnapshot`。
    """
    snapshot_table = version_table or table
    snapshot_rule = rule
    if version_table is not None and rule is None:
        snapshot_rule = version_table.rule(verdict.rule_code)
    if snapshot_rule is None and verdict.rule_code:
        # 这一版里没有这条条款（新版撤回 / 旧版才有）：条款声明取不到，
        # 但条款号与依据串仍要留——「当时按哪一条判的」不能因为条款改版
        # 就丢了。原文留的是当时的依据串，不再冒充条款表里的原文。
        clause_snapshot = make_clause_snapshot(
            None,
            snapshot_table,
            rule_code=verdict.rule_code,
            rule_clause=verdict.rule_clause,
            clause_quote=verdict.basis_clause,
            operator=operator,
            created_at=decided_at,
        )
    else:
        clause_snapshot = make_clause_snapshot(
            snapshot_rule, snapshot_table, created_at=decided_at
        )
    store.store_clause(clause_snapshot)
    record = make_judgement_snapshot(
        visit_no,
        verdict,
        clause_snapshot,
        evidence,
        operator=operator,
        decided_at=decided_at,
    )
    store.store_judgement(record)
    store.store_evidence(visit_no, evidence)
    # 条款快照 id 回写到证据行：这条证据当时依据的是哪一版原文，页面上要能
    # 直接点开。
    store.attach_snapshot(visit_no, clause_snapshot.snapshot_id, evidence)
    return record
