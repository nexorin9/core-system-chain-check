"""取数快照：上次成功取数的落盘与回退。

现场最怕的不是没数据，是**不知道数据没了还以为有**。因此每次成功取数都落
一份快照（事件 + 增量水位 + 取数时间），取数失败时回退到这份快照并标
``stale_since``：

    数据源 HIS 只读视图 自 09:12 起不可用，已按最后快照显示

快照落在 ``data/snapshots/<source>.json``（默认目录可用环境变量
``$CSQC_SNAPSHOT_DIR`` 覆盖）。``data/`` 已在 ``.gitignore`` 里，快照是运行时
数据，不进仓库。

**回退不推进水位**：失败期间没取到的数据，下次成功时仍会按原水位补齐，
不会因为一次故障就漏掉一段事件。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..models import VisitDocEvent

#: 快照目录的环境变量名。
SNAPSHOT_DIR_ENV = "CSQC_SNAPSHOT_DIR"

#: 默认快照目录（落在工作目录下的 ``data/`` 里，运行时数据）。
DEFAULT_SNAPSHOT_DIR = "data/snapshots"


@dataclass
class Snapshot:
    """一次成功取数的快照。

    Attributes:
        source: 取数源标识。
        events: 当时取到的全部事件。
        watermark: 各视图的增量水位（视图名 → 上次取到的最大时间）。
        fetched_at: 取数成功的时间。
        stale_since: 数据源从这一刻起不可用；取数成功时为空。
    """

    source: str
    events: List[VisitDocEvent] = field(default_factory=list)
    watermark: Dict[str, str] = field(default_factory=dict)
    fetched_at: datetime = field(default_factory=datetime.now)
    stale_since: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "source": self.source,
            "fetched_at": self.fetched_at.isoformat(timespec="seconds"),
            "stale_since": (
                self.stale_since.isoformat(timespec="seconds")
                if self.stale_since
                else None
            ),
            "watermark": dict(self.watermark),
            "events": [
                {
                    "visit_no": event.visit_no,
                    "doc_id": event.doc_id,
                    "node_kind": event.node_kind,
                    "event_time": event.event_time.isoformat(timespec="seconds"),
                    "staff_code": event.staff_code,
                    "template_code": event.template_code,
                    "amend_flag": event.amend_flag,
                    "source_ref": event.source_ref,
                }
                for event in self.events
            ],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Snapshot":
        """从字典还原快照。"""
        events = [
            VisitDocEvent(
                visit_no=str(item.get("visit_no", "")),
                doc_id=str(item.get("doc_id", "")),
                node_kind=str(item.get("node_kind", "")),
                event_time=datetime.fromisoformat(str(item["event_time"])),
                staff_code=str(item.get("staff_code", "")),
                template_code=str(item.get("template_code", "")),
                amend_flag=bool(item.get("amend_flag", False)),
                source_ref=str(item.get("source_ref", "")),
            )
            for item in data.get("events", [])
        ]
        stale_since = data.get("stale_since")
        return cls(
            source=str(data.get("source", "")),
            events=events,
            watermark={str(k): str(v) for k, v in (data.get("watermark") or {}).items()},
            fetched_at=datetime.fromisoformat(str(data["fetched_at"])),
            stale_since=datetime.fromisoformat(str(stale_since)) if stale_since else None,
        )


class SnapshotStore:
    """快照的落盘与读取。"""

    def __init__(self, root: Optional[Path] = None) -> None:
        """Args:
        root: 快照根目录；缺省取环境变量或默认目录。
        """
        if root is None:
            root = default_snapshot_dir()
        self.root = Path(root)

    def path_for(self, source: str) -> Path:
        """某个取数源的快照文件路径。"""
        return self.root / f"{source}.json"

    def load(self, source: str) -> Optional[Snapshot]:
        """读某个源的快照；没有或读坏了都返回 ``None``。

        快照读坏不应让服务起不来——回退不到快照就报 failed，页面照样能显示
        「数据源不可用」。
        """
        path = self.path_for(source)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            return Snapshot.from_dict(payload)
        except (KeyError, TypeError, ValueError):
            return None

    def save(self, snapshot: Snapshot) -> Path:
        """落盘一份快照，返回文件路径。"""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path_for(snapshot.source)
        payload = json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2)
        path.write_text(payload, encoding="utf-8")
        return path


def default_snapshot_dir() -> Path:
    """默认快照目录：``$CSQC_SNAPSHOT_DIR``，未设置时用 ``data/snapshots``。"""
    configured = os.environ.get(SNAPSHOT_DIR_ENV, "").strip()
    return Path(configured) if configured else Path(DEFAULT_SNAPSHOT_DIR)
