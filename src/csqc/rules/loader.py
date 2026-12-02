"""条款表版本索引与按事件时间选版本。

条款表是**会改版**的：质控科 2026 年 12 月修订了一次口径，2027 年可能再改。
产品必须回答两个问题：

1. **这次住院该按哪一版判？** —— 按**事件发生时间**选，不按「现在」。
   2026 年 11 月那次住院，永远按当时在用的那一版判；改版之后重跑，结论不变。
2. **当时那版长什么样？** —— 每条结论都记下所用的版本号与条款原文快照，
   回放时按那版算，历史结论不被新版本污染。

选版本的粒度是**条款锚定的那条记录**：一条条款判的是某一份文书（或某一次
查房），那份记录发生在什么时间，就按那个时间落在哪一版来判。因此一次住院
跨版本切换时，不同条款可以落在不同版本上——术前讨论在 12 月 14 日写的，
查房在 12 月 16 日补的，前者按第 1 版、后者按第 2 版。

找不到适用版本时**不硬判**：进待人工判定队列，写明「事件时间 X 没有适用
版本的条款表」，让人补齐而不是让系统按旧版蒙混过去。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Optional, Sequence, Tuple

import yaml

from .schema import (
    DEFAULT_TABLE_PATH,
    RuleSpec,
    RuleTable,
    RuleTableError,
    TableIndexEntry,
    is_table_index,
    load_rule_table,
    read_table_index,
)


@dataclass(frozen=True)
class TableVersion:
    """一个已装载的条款表版本。

    Attributes:
        version: 版本号（如 ``2026.12.01``）。
        path: 版本文件路径。
        effective_from: 生效日（含）。
        effective_to: 失效日（含）；``None`` 表示仍在生效。
        table: 该版本的条款表。
    """

    version: str
    path: Path
    effective_from: str
    effective_to: Optional[str]
    table: RuleTable

    def covers(self, moment: datetime) -> bool:
        """某个时刻是否落在这个版本的有效区间内。"""
        return self._window().covers(moment.date())

    def _window(self) -> TableIndexEntry:
        return TableIndexEntry(
            version=self.version,
            file=self.path.name,
            effective_from=self.effective_from,
            effective_to=self.effective_to,
        )

    def describe(self) -> str:
        """一行说明，写进页面与拒判理由。"""
        end = self.effective_to or "今"
        return f"条款表 {self.version} 版（{self.effective_from} → {end}）"


class RuleTableIndex:
    """条款表版本索引。

    索引是**唯一**的版本真源：版本号、版本文件、生效区间都在里面。产品
    只读它，不在代码里写死版本号。
    """

    def __init__(
        self,
        versions: Sequence[TableVersion],
        current_version: str,
        index_path: Path,
    ) -> None:
        self._versions = tuple(versions)
        self._current_version = current_version
        self._index_path = Path(index_path)

    # —— 装载 ——

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "RuleTableIndex":
        """装载版本索引与其登记的全部版本。

        Args:
            path: 索引文件路径；缺省用随包分发的那份。

        Returns:
            :class:`RuleTableIndex`。

        Raises:
            FileNotFoundError: 索引或某个版本文件不存在。
            RuleTableError: 索引结构不合法，或版本文件结构不合法。
        """
        index_path = Path(path) if path else DEFAULT_TABLE_PATH
        current, entries = read_table_index(index_path)

        versions = []
        for entry in entries:
            version_path = index_path.parent / entry.file
            table = load_rule_table(version_path)
            if table.version != entry.version:
                raise RuleTableError(
                    [
                        f"{entry.file}：文件里的版本号 {table.version!r} 与索引登记的 "
                        f"{entry.version!r} 不一致"
                    ]
                )
            versions.append(
                TableVersion(
                    version=entry.version,
                    path=version_path,
                    effective_from=entry.effective_from,
                    effective_to=entry.effective_to,
                    table=table,
                )
            )
        return cls(versions, current, index_path)

    # —— 读 ——

    @property
    def index_path(self) -> Path:
        """索引文件路径。"""
        return self._index_path

    @property
    def versions(self) -> Tuple[TableVersion, ...]:
        """全部已登记的版本（按索引里的顺序）。"""
        return self._versions

    @property
    def current_version(self) -> str:
        """当前在用的版本号（索引里的 ``current_version``）。"""
        return self._current_version

    @property
    def current(self) -> TableVersion:
        """当前在用的版本。

        Raises:
            RuleTableError: 索引里没有登记当前版本。
        """
        for item in self._versions:
            if item.version == self._current_version:
                return item
        raise RuleTableError(
            [f"条款表版本索引里没有当前版本 {self._current_version!r}"]
        )

    def version_for(self, moment: Optional[datetime]) -> Optional[TableVersion]:
        """按事件发生时间选版本。

        Args:
            moment: 事件发生时间；``None`` 表示没有时间依据（如批次清单里
                一条时间都没有的文书），此时按当前版本。

        Returns:
            覆盖该时刻的版本；**没有任何版本覆盖时返回 ``None``**——
            调用方据此拒判，不按旧版蒙混过去。
        """
        if moment is None:
            return self.current
        for item in self._versions:
            if item.covers(moment):
                return item
        return None

    def table_for(self, moment: Optional[datetime]) -> Optional[RuleTable]:
        """按事件发生时间取条款表；没有适用版本时返回 ``None``。"""
        version = self.version_for(moment)
        return version.table if version is not None else None

    def rule_for(
        self, moment: Optional[datetime], rule_code: str
    ) -> Optional[RuleSpec]:
        """按事件发生时间取某一条条款的声明。

        Args:
            moment: 事件发生时间。
            rule_code: 条款号。

        Returns:
            该版本里的条款声明；该版本没有这条条款时返回 ``None``。
        """
        version = self.version_for(moment)
        if version is None:
            return None
        return version.table.rule(rule_code)

    def window_text(self) -> str:
        """把各版本的生效区间拼成一行，写进拒判理由与页面说明。"""
        parts = []
        for item in self._versions:
            end = item.effective_to or "今"
            parts.append(f"{item.version}（{item.effective_from} → {end}）")
        return "；".join(parts)

    def describe(self) -> str:
        """一行说明：当前版本与全部版本区间。"""
        return f"当前版本 {self.current_version}；已登记版本 {self.window_text()}"


def load_index(path: Optional[Path] = None) -> Optional[RuleTableIndex]:
    """装载版本索引；文件不是索引时返回 ``None``。

    单表模式（质控科只维护一份条款表）也要能跑：这时按单表判，不做版本
    选择，结论上的版本号就是那一份的版本号。
    """
    index_path = Path(path) if path else DEFAULT_TABLE_PATH
    if not index_path.exists():
        return None
    raw = yaml.safe_load(index_path.read_text(encoding="utf-8")) or {}
    if not is_table_index(raw):
        return None
    return RuleTableIndex.load(index_path)


def no_version_reason(index: RuleTableIndex, moment: datetime) -> str:
    """拼「找不到适用版本」的拒判说明。

    Args:
        index: 版本索引。
        moment: 事件发生时间。

    Returns:
        可直接上屏的说明串，写明事件时间与现有版本区间。
    """
    day = moment.date().isoformat()
    return (
        f"事件时间 {day} 没有适用版本的条款表"
        f"（现有版本区间：{index.window_text()}），"
        "请质控科确认该时段用哪一版条款表"
    )


def rule_effective_now(
    rule: RuleSpec,
    moment: Optional[datetime],
) -> bool:
    """一条条款在某个时刻是否已生效。

    Args:
        rule: 条款声明。
        moment: 事件发生时间；``None`` 时按已生效处理。

    Returns:
        生效返回 ``True``；未生效或已失效返回 ``False``。
    """
    if moment is None:
        return True
    day: date = moment.date()
    if rule.effective_from and day < date.fromisoformat(rule.effective_from):
        return False
    if rule.effective_to and day > date.fromisoformat(rule.effective_to):
        return False
    return True
