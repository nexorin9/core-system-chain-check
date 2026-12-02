"""本地库（SQLite）：表结构与最基础的读写。

本产品是**常驻服务**，判定结果、断点状态、审计事件与待重发队列都要留在
进程之外（进程重启不能丢），因此用一份本地 SQLite 承载。

设计取舍：

* **只读接入 HIS / EMR**——本库不与 HIS / EMR 同步任何一张表，只存
  「文书事件」与「判定结论」两类自有数据，以及出站写回的回执；
* **幂等靠唯一键**——``doc_events`` 按 ``(visit_no, node_kind, doc_id)`` 唯一，
  ``breakpoints`` 按 ``(visit_no, rule_code, doc_id, node_kind)`` 唯一，
  ``outbox`` 按 ``idempotency_key`` 唯一，重复投递不会产生第二条；
* **状态单列一张表**——``breakpoint_state`` 与 ``breakpoints`` 分开，
  断点的「事实」与「人工推进的状态」互不覆盖；
* **不存患者明文**——住院号按院内脱敏规则掩码后才入库，明细经院内权限调阅。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

#: 默认库文件名（落在工作目录下）。
DB_FILENAME = "csqc.db"

#: 建表语句。幂等：重复执行不会报错。
SCHEMA_SQL: str = """
CREATE TABLE IF NOT EXISTS visits (
    visit_no      TEXT PRIMARY KEY,
    dept_code     TEXT NOT NULL DEFAULT '',
    in_time       TEXT NOT NULL DEFAULT '',
    out_time      TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT '',
    batch_no      TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS doc_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    visit_no     TEXT NOT NULL,
    doc_id       TEXT NOT NULL,
    node_kind    TEXT NOT NULL,
    event_time   TEXT NOT NULL DEFAULT '',
    staff_code   TEXT NOT NULL DEFAULT '',
    template_code TEXT NOT NULL DEFAULT '',
    amend_flag   INTEGER NOT NULL DEFAULT 0,
    source_ref   TEXT NOT NULL DEFAULT '',
    ingested_at  TEXT NOT NULL DEFAULT '',
    UNIQUE (visit_no, node_kind, doc_id)
);

CREATE TABLE IF NOT EXISTS edges (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    visit_no         TEXT NOT NULL,
    from_kind        TEXT NOT NULL,
    relation         TEXT NOT NULL,
    to_kind          TEXT NOT NULL,
    left_time_field  TEXT NOT NULL DEFAULT '',
    right_time_field TEXT NOT NULL DEFAULT '',
    rule_code        TEXT NOT NULL DEFAULT '',
    UNIQUE (visit_no, from_kind, relation, to_kind, rule_code)
);

CREATE TABLE IF NOT EXISTS breakpoints (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    visit_no             TEXT NOT NULL,
    rule_code            TEXT NOT NULL,
    rule_clause          TEXT NOT NULL DEFAULT '',
    node_kind            TEXT NOT NULL DEFAULT '',
    doc_id               TEXT NOT NULL DEFAULT '',
    doc_time             TEXT NOT NULL DEFAULT '',
    expected_time_field  TEXT NOT NULL DEFAULT '',
    verdict              TEXT NOT NULL DEFAULT '',
    basis_clause         TEXT NOT NULL DEFAULT '',
    clause_version       TEXT NOT NULL DEFAULT '',
    detected_at          TEXT NOT NULL DEFAULT '',
    idempotency_key      TEXT NOT NULL DEFAULT '',
    UNIQUE (visit_no, rule_code, node_kind, doc_id)
);

CREATE TABLE IF NOT EXISTS breakpoint_state (
    visit_no   TEXT NOT NULL,
    rule_code  TEXT NOT NULL,
    node_kind  TEXT NOT NULL DEFAULT '',
    doc_id     TEXT NOT NULL DEFAULT '',
    state      TEXT NOT NULL DEFAULT 'detected',
    reason     TEXT NOT NULL DEFAULT '',
    receipt_no TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (visit_no, rule_code, node_kind, doc_id)
);

CREATE TABLE IF NOT EXISTS outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload         TEXT NOT NULL DEFAULT '{}',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'pending',
    created_at      TEXT NOT NULL DEFAULT '',
    next_retry_at   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS audit_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type     TEXT NOT NULL,
    visit_no       TEXT NOT NULL DEFAULT '',
    rule_code      TEXT NOT NULL DEFAULT '',
    operator       TEXT NOT NULL DEFAULT '',
    detail         TEXT NOT NULL DEFAULT '',
    clause_version TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no    TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT '',
    stats       TEXT NOT NULL DEFAULT '{}',
    started_at  TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT ''
);

-- 条款文本快照：同内容同快照 id，换版本另起一条。
CREATE TABLE IF NOT EXISTS clause_snapshots (
    snapshot_id       TEXT PRIMARY KEY,
    rule_code         TEXT NOT NULL DEFAULT '',
    rule_clause       TEXT NOT NULL DEFAULT '',
    clause_quote      TEXT NOT NULL DEFAULT '',
    table_version     TEXT NOT NULL DEFAULT '',
    operator          TEXT NOT NULL DEFAULT '',
    params_json       TEXT NOT NULL DEFAULT '{}',
    left_time_field   TEXT NOT NULL DEFAULT '',
    right_time_field  TEXT NOT NULL DEFAULT '',
    basis_title       TEXT NOT NULL DEFAULT '',
    basis_doc_number  TEXT NOT NULL DEFAULT '',
    basis_source_file TEXT NOT NULL DEFAULT '',
    edges_json        TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL DEFAULT ''
);

-- 判定留痕：键含条款表版本，旧版本结论不被新版本覆盖。
CREATE TABLE IF NOT EXISTS judgement_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    visit_no      TEXT NOT NULL,
    rule_code     TEXT NOT NULL DEFAULT '',
    node_kind     TEXT NOT NULL DEFAULT '',
    doc_id        TEXT NOT NULL DEFAULT '',
    verdict       TEXT NOT NULL DEFAULT '',
    basis_clause  TEXT NOT NULL DEFAULT '',
    table_version TEXT NOT NULL DEFAULT '',
    snapshot_id   TEXT NOT NULL DEFAULT '',
    decision_hash TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    operator      TEXT NOT NULL DEFAULT '',
    params_json   TEXT NOT NULL DEFAULT '{}',
    edges_json    TEXT NOT NULL DEFAULT '[]',
    decided_at    TEXT NOT NULL DEFAULT '',
    UNIQUE (visit_no, rule_code, node_kind, doc_id, table_version)
);

-- 判定输入快照：一次判定当时用到的全部输入（事件 + 归位 + 院内上下文 +
-- 签名），回放时按它重跑当时的判定。键含版本与判定时刻，同一次住院改版
-- 后重判会另起一条，旧输入不被覆盖。
CREATE TABLE IF NOT EXISTS judgement_inputs (
    visit_no      TEXT NOT NULL,
    table_version TEXT NOT NULL,
    decided_at    TEXT NOT NULL DEFAULT '',
    input_json    TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (visit_no, table_version, decided_at)
);

-- 证据三元组：(文书, 制度节点, 关系)。落盘按这个键幂等去重。
-- adopted / mask_reason 记的是边的掩码分类：采信还是剔除、剔除的原因。
CREATE TABLE IF NOT EXISTS evidence_triplets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    visit_no     TEXT NOT NULL,
    doc_id       TEXT NOT NULL,
    node_kind    TEXT NOT NULL,
    relation     TEXT NOT NULL,
    event_time   TEXT NOT NULL DEFAULT '',
    source_ref   TEXT NOT NULL DEFAULT '',
    line_no      INTEGER,
    paragraph_no INTEGER,
    snapshot_id  TEXT NOT NULL DEFAULT '',
    amend_flag   INTEGER NOT NULL DEFAULT 0,
    mask_reason  TEXT NOT NULL DEFAULT '采信',
    mask_detail  TEXT NOT NULL DEFAULT '',
    adopted      INTEGER NOT NULL DEFAULT 1,
    UNIQUE (visit_no, doc_id, node_kind, relation)
);

-- 整改单回执台账：幂等键 → 回执号。不重复建单的本地闸门。
CREATE TABLE IF NOT EXISTS issue_receipts (
    idempotency_key TEXT PRIMARY KEY,
    visit_no    TEXT NOT NULL DEFAULT '',
    rule_code   TEXT NOT NULL DEFAULT '',
    receipt_no  TEXT NOT NULL DEFAULT '',
    payload     TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_doc_events_visit ON doc_events (visit_no);
CREATE INDEX IF NOT EXISTS idx_doc_events_kind ON doc_events (visit_no, node_kind);
CREATE INDEX IF NOT EXISTS idx_edges_visit ON edges (visit_no);
CREATE INDEX IF NOT EXISTS idx_breakpoints_visit ON breakpoints (visit_no);
CREATE INDEX IF NOT EXISTS idx_breakpoints_rule ON breakpoints (rule_code);
CREATE INDEX IF NOT EXISTS idx_state_visit ON breakpoint_state (visit_no);
CREATE INDEX IF NOT EXISTS idx_audit_visit ON audit_log (visit_no);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox (status);
CREATE INDEX IF NOT EXISTS idx_issue_receipts_visit ON issue_receipts (visit_no);
CREATE INDEX IF NOT EXISTS idx_snapshot_visit ON judgement_snapshots (visit_no, table_version);
CREATE INDEX IF NOT EXISTS idx_evidence_visit ON evidence_triplets (visit_no);
"""

#: 旧版本库文件缺的列 → 列定义。
#:
#: 建表语句是 ``CREATE TABLE IF NOT EXISTS``，改了它不会让已经存在的旧库
#: 长出新列；现场升级时旧库还在用，补列由 :func:`migrate_columns` 做。
COLUMN_MIGRATIONS: Dict[str, Dict[str, str]] = {
    "evidence_triplets": {
        "paragraph_no": "INTEGER",
        "snapshot_id": "TEXT NOT NULL DEFAULT ''",
        "amend_flag": "INTEGER NOT NULL DEFAULT 0",
        "mask_reason": "TEXT NOT NULL DEFAULT '采信'",
        "mask_detail": "TEXT NOT NULL DEFAULT ''",
    },
    "clause_snapshots": {
        "edges_json": "TEXT NOT NULL DEFAULT '[]'",
    },
    "judgement_snapshots": {
        "params_json": "TEXT NOT NULL DEFAULT '{}'",
        "edges_json": "TEXT NOT NULL DEFAULT '[]'",
    },
    "breakpoints": {
        "idempotency_key": "TEXT NOT NULL DEFAULT ''",
    },
}


def _now() -> str:
    """当前时间，统一 ``YYYY-MM-DD HH:MM:SS`` 形态。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect(db_path: Path) -> sqlite3.Connection:
    """打开一份库连接（不建表）。

    Args:
        db_path: 库文件路径。

    Returns:
        :class:`sqlite3.Connection`，行工厂设为按列名取值。
    """
    path = Path(db_path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    _ensure_wal(connection)
    return connection


def _ensure_wal(connection: sqlite3.Connection) -> None:
    """把库切到 WAL 模式（WAL 是**库文件的持久属性**，只需设一次）。

    每次连接都无条件执行 ``PRAGMA journal_mode = WAL`` 会在并发连接时偶发
    SQLITE_BUSY——另一个连接正持着写锁时，切模式拿不到独占锁，直接报
    「database is locked」。常驻服务每次判定、每次轮询、每个 HTTP 请求都要
    开一份连接，这条报错会随机打断服务。

    所以先读当前模式：已经是 ``wal`` 就什么都不做；真要切换时撞上 busy
    也不致命——WAL 只让并发读更顺，不是数据正确性的前提。
    """
    try:
        row = connection.execute("PRAGMA journal_mode").fetchone()
        mode = str(row[0]).strip().lower() if row else ""
        if mode == "wal":
            return
        connection.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        # 切不动就算了：连接照常用，功能不受影响（只是并发读没那么顺）。
        return


def init_db(db_path: Path) -> sqlite3.Connection:
    """建库建表并返回连接。

    建表语句幂等：常驻服务每次启动都调一次即可。旧版本留下的库文件不会
    自动长出新列，:func:`migrate_columns` 负责补齐。
    """
    connection = connect(db_path)
    connection.executescript(SCHEMA_SQL)
    migrate_columns(connection)
    connection.commit()
    return connection


def migrate_columns(connection: sqlite3.Connection) -> List[str]:
    """给旧库补齐新加的列。

    建表语句是 ``CREATE TABLE IF NOT EXISTS``——已经存在的旧库文件不会因为
    改了建表语句而长出新列。现场升级时旧库还在用，补列必须在这里做，
    否则新代码写进去的证据行会报「no such column」。

    Args:
        connection: 已建表的连接。

    Returns:
        补了哪些列（形如 ``evidence_triplets.paragraph_no``）；没补时为空列表。
    """
    added: List[str] = []
    for table, columns in COLUMN_MIGRATIONS.items():
        existing = {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table})")
        }
        if not existing:
            continue
        for name, definition in columns.items():
            if name in existing:
                continue
            connection.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
            )
            added.append(f"{table}.{name}")
    return added


@contextmanager
def session(db_path: Path) -> Iterator[sqlite3.Connection]:
    """开一个事务上下文；正常退出提交，异常回滚。"""
    connection = init_db(db_path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def upsert_visit(
    connection: sqlite3.Connection,
    visit_no: str,
    dept_code: str = "",
    in_time: str = "",
    out_time: str = "",
    status: str = "",
    batch_no: str = "",
) -> None:
    """登记或更新一次住院。

    住院是制度执行链的根实体，先把根立住，后面文书事件与断点才有归属。
    """
    connection.execute(
        """
        INSERT INTO visits (visit_no, dept_code, in_time, out_time, status,
                            batch_no, first_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(visit_no) DO UPDATE SET
            dept_code  = CASE WHEN excluded.dept_code  != '' THEN excluded.dept_code  ELSE visits.dept_code  END,
            in_time    = CASE WHEN excluded.in_time    != '' THEN excluded.in_time    ELSE visits.in_time    END,
            out_time   = CASE WHEN excluded.out_time   != '' THEN excluded.out_time   ELSE visits.out_time   END,
            status     = CASE WHEN excluded.status     != '' THEN excluded.status     ELSE visits.status     END,
            batch_no   = CASE WHEN excluded.batch_no   != '' THEN excluded.batch_no   ELSE visits.batch_no   END
        """,
        (visit_no, dept_code, in_time, out_time, status, batch_no, _now()),
    )


def insert_doc_events(
    connection: sqlite3.Connection,
    events: Iterable[Mapping[str, Any]],
) -> int:
    """写入文书事件，按 ``(visit_no, node_kind, doc_id)`` 幂等去重。

    Returns:
        实际新写入的条数（已存在的重复事件不计）。
    """
    written = 0
    for event in events:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO doc_events (
                visit_no, doc_id, node_kind, event_time, staff_code,
                template_code, amend_flag, source_ref, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(event.get("visit_no", "")),
                str(event.get("doc_id", "")),
                str(event.get("node_kind", "")),
                str(event.get("event_time", "")),
                str(event.get("staff_code", "")),
                str(event.get("template_code", "")),
                1 if event.get("amend_flag") else 0,
                str(event.get("source_ref", "")),
                _now(),
            ),
        )
        written += cursor.rowcount if cursor.rowcount > 0 else 0
    return written


def insert_edges(
    connection: sqlite3.Connection,
    edges: Iterable[Mapping[str, Any]],
) -> int:
    """写入依赖边，按五元组幂等去重。"""
    written = 0
    for edge in edges:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO edges (
                visit_no, from_kind, relation, to_kind,
                left_time_field, right_time_field, rule_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(edge.get("visit_no", "")),
                str(edge.get("from_kind", "")),
                str(edge.get("relation", "")),
                str(edge.get("to_kind", "")),
                str(edge.get("left_time_field", "")),
                str(edge.get("right_time_field", "")),
                str(edge.get("rule_code", "")),
            ),
        )
        written += cursor.rowcount if cursor.rowcount > 0 else 0
    return written


#: 断点行的字段（登记与更新共用一套列序）。
_BREAKPOINT_FIELDS: Tuple[str, ...] = (
    "rule_clause",
    "node_kind",
    "doc_id",
    "doc_time",
    "expected_time_field",
    "verdict",
    "basis_clause",
    "clause_version",
    "idempotency_key",
)


def upsert_breakpoint(
    connection: sqlite3.Connection,
    row: Mapping[str, Any],
) -> str:
    """登记或更新一条断点，并回报**落法**。

    三种落法：

    * ``inserted`` —— 此前没有这条断点（新断点）；
    * ``unchanged`` —— 此前落过且逐字段相同：**一个字段都不改**，连
      ``detected_at`` 都保持原样。重复投递同一条事件时走的就是这条路径——
      不产生第二条断点，也不改写既有那一条；
    * ``updated`` —— 此前落过但内容变了（例如补记到了新文书、证据变了）：
      **改写这一行**，不新增行。断点清单里一条问题只能有一行，质控员确认过
      的那一条不能因为重算又冒出来一条。

    幂等键（``idempotency_key`` = 住院号 + 条款号 + 证据哈希）参与比较：
    证据变了 → 幂等键变 → 这条算另一个结论，页面上要看得出来。

    Args:
        connection: 库连接。
        row: 断点行，键见 :data:`_BREAKPOINT_FIELDS` 加上 ``visit_no`` 与
            ``rule_code``。

    Returns:
        ``inserted`` / ``unchanged`` / ``updated``。
    """
    visit_no = str(row.get("visit_no", ""))
    rule_code = str(row.get("rule_code", ""))
    node_kind = str(row.get("node_kind", ""))
    doc_id = str(row.get("doc_id", ""))

    existing = connection.execute(
        """
        SELECT rule_clause, node_kind, doc_id, doc_time,
               expected_time_field, verdict, basis_clause,
               clause_version, idempotency_key
          FROM breakpoints
         WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
        """,
        (visit_no, rule_code, node_kind, doc_id),
    ).fetchone()
    if existing is None:
        connection.execute(
            """
            INSERT INTO breakpoints (
                visit_no, rule_code, rule_clause, node_kind, doc_id, doc_time,
                expected_time_field, verdict, basis_clause, clause_version,
                detected_at, idempotency_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                visit_no,
                rule_code,
                str(row.get("rule_clause", "")),
                node_kind,
                doc_id,
                str(row.get("doc_time", "")),
                str(row.get("expected_time_field", "")),
                str(row.get("verdict", "")),
                str(row.get("basis_clause", "")),
                str(row.get("clause_version", "")),
                _now(),
                str(row.get("idempotency_key", "")),
            ),
        )
        return "inserted"

    if all(
        str(existing[name]) == str(row.get(name, ""))
        for name in _BREAKPOINT_FIELDS
    ):
        return "unchanged"

    connection.execute(
        """
        UPDATE breakpoints SET
            rule_clause = ?, doc_time = ?, expected_time_field = ?,
            verdict = ?, basis_clause = ?, clause_version = ?,
            idempotency_key = ?
         WHERE visit_no = ? AND rule_code = ? AND node_kind = ? AND doc_id = ?
        """,
        (
            str(row.get("rule_clause", "")),
            str(row.get("doc_time", "")),
            str(row.get("expected_time_field", "")),
            str(row.get("verdict", "")),
            str(row.get("basis_clause", "")),
            str(row.get("clause_version", "")),
            str(row.get("idempotency_key", "")),
            visit_no,
            rule_code,
            node_kind,
            doc_id,
        ),
    )
    return "updated"


def fetch_breakpoints(
    connection: sqlite3.Connection,
    visit_no: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """取断点行；给住院号时只取该次住院的。"""
    if visit_no is None:
        rows = connection.execute(
            "SELECT * FROM breakpoints ORDER BY visit_no, rule_code, node_kind, doc_id"
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM breakpoints WHERE visit_no = ? "
            "ORDER BY rule_code, node_kind, doc_id",
            (visit_no,),
        ).fetchall()
    return [dict(row) for row in rows]


def upsert_judgement_input(
    connection: sqlite3.Connection,
    visit_no: str,
    table_version: str,
    decided_at: str,
    input_json: str,
) -> bool:
    """落一份**判定输入快照**：一次判定当时用到的全部输入。

    键是 ``(住院, 版本, 判定时刻)``。同一时刻重复落同一份输入是幂等的；
    改版后重判会另起一条（旧输入不被覆盖），历史结论因此永远能按当时的
    输入回放。

    Returns:
        True 表示新写入；False 表示此前已落过同一份。
    """
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO judgement_inputs (
            visit_no, table_version, decided_at, input_json
        ) VALUES (?, ?, ?, ?)
        """,
        (visit_no, table_version, decided_at, input_json),
    )
    return cursor.rowcount > 0


def fetch_judgement_input(
    connection: sqlite3.Connection,
    visit_no: str,
    table_version: str,
    at_or_before: str = "",
) -> Optional[Dict[str, Any]]:
    """取判定输入快照。

    Args:
        connection: 库连接。
        visit_no: 住院号。
        table_version: 条款表版本。
        at_or_before: 只取判定时刻不晚于该值的最新一份；空串表示取最新一份。

    Returns:
        ``{"decided_at": …, "input_json": …}``；没有则返回 ``None``。
    """
    if at_or_before:
        row = connection.execute(
            """
            SELECT decided_at, input_json FROM judgement_inputs
            WHERE visit_no = ? AND table_version = ? AND decided_at <= ?
            ORDER BY decided_at DESC LIMIT 1
            """,
            (visit_no, table_version, at_or_before),
        ).fetchone()
    else:
        row = connection.execute(
            """
            SELECT decided_at, input_json FROM judgement_inputs
            WHERE visit_no = ? AND table_version = ?
            ORDER BY decided_at DESC LIMIT 1
            """,
            (visit_no, table_version),
        ).fetchone()
    if row is None:
        return None
    return {"decided_at": str(row["decided_at"]), "input_json": str(row["input_json"])}


def record_run(
    connection: sqlite3.Connection,
    batch_no: str,
    source: str,
    status: str,
    stats: Optional[Mapping[str, Any]] = None,
    started_at: str = "",
    finished_at: str = "",
) -> int:
    """登记一次运行（批次判定、取数跑批等），供运行摘要与材料包回溯。"""
    cursor = connection.execute(
        """
        INSERT INTO runs (batch_no, source, status, stats, started_at, finished_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            batch_no,
            source,
            status,
            json.dumps(dict(stats or {}), ensure_ascii=False, sort_keys=True),
            started_at,
            finished_at,
        ),
    )
    return int(cursor.lastrowid or 0)


def fetch_visits(connection: sqlite3.Connection) -> List[Dict[str, Any]]:
    """取全部住院登记（按住院号排序）。"""
    rows = connection.execute(
        "SELECT * FROM visits ORDER BY visit_no"
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_doc_events(
    connection: sqlite3.Connection,
    visit_no: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """取文书事件；给住院号时只取该次住院。"""
    if visit_no is None:
        rows = connection.execute(
            "SELECT * FROM doc_events ORDER BY visit_no, node_kind, event_time"
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM doc_events WHERE visit_no = ? "
            "ORDER BY node_kind, event_time",
            (visit_no,),
        ).fetchall()
    return [dict(row) for row in rows]


def table_names(connection: sqlite3.Connection) -> List[str]:
    """列出库里的表名（自检与运维排障用）。"""
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    return [str(row["name"]) for row in rows]
