"""证据链：三元组索引、条款依据快照。

这一层回答等级评审现场最常被追问的那句话——**「你凭什么说它违规」**。

答案必须能被逐条回放：哪份文书、哪条制度节点、哪一条款、哪一版条款表、
当时用的哪个算子。证据链就把这五样固定下来：

* :mod:`csqc.evidence.indexer` —— 三元组索引，回答「哪份文书、哪个节点、
  什么关系」，把同一节点的多次记录收敛成一条可采信证据，并给每条边打上
  掩码（采信 / 簇外制度 / 被补记版本 / 未归位），页面上只展开采信文书；
* :mod:`csqc.evidence.snapshot` —— 条款依据快照，回答「依据哪一版条款表的
  哪一条原文」，旧版本结论不被新版本污染。
"""

from __future__ import annotations

from .indexer import (
    EvidenceIndex,
    EvidenceIndexer,
    EvidenceTriplet,
    LineRef,
    MaskedEdge,
    MaskReason,
    TripletLike,
    build_evidence_index,
    index_visit_events,
    ordered_set,
    parse_line_no,
    parse_paragraph_no,
)

__all__ = [
    "EvidenceIndex",
    "EvidenceIndexer",
    "EvidenceTriplet",
    "LineRef",
    "MaskedEdge",
    "MaskReason",
    "TripletLike",
    "build_evidence_index",
    "index_visit_events",
    "ordered_set",
    "parse_line_no",
    "parse_paragraph_no",
]
