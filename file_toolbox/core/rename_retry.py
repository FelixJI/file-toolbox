"""本次桌面批次中尚未交付的行。保留原序号及已预览的日期等动态结果。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from os import stat_result
from pathlib import Path

from file_toolbox.common.file_utils import unique_paths, verify_file_version
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.rename_execution import PlanEntry, PlanState, RenameResult


@dataclass(frozen=True)
class PendingRename:
    index: int
    target: Path | None
    source_stat: stat_result | None

    def source_changed(self, current: stat_result | None) -> bool:
        if current is None:
            return False
        if self.source_stat is None:
            return True
        try:
            verify_file_version(self.source_stat, current)
        except OSError:
            return True
        return False


@dataclass(frozen=True)
class RenameRemainder:
    completed: tuple[Path, ...]
    unchanged: tuple[Path, ...]
    pending: Mapping[Path, PendingRename]

    def finish_unchanged(self, plan: Mapping[Path, PlanEntry]) -> "RenameRemainder":
        """恢复后已经符合规则的行不必等一次写入才能结清。"""
        same = tuple(path for path, row in plan.items() if row.state == PlanState.NOOP)
        if not same:
            return self
        pending = PathMap(self.pending.items())
        for path in same:
            del pending[path]
        return replace(self, pending=pending, unchanged=self.unchanged + same)

    @classmethod
    def after_attempt(
        cls,
        plan: Mapping[Path, PlanEntry],
        outcome: RenameResult,
        prior: "RenameRemainder | None" = None,
    ) -> "RenameRemainder":
        completed = list(prior.completed) if prior else []
        unchanged = list(prior.unchanged) if prior else []
        pending = PathMap[PendingRename]()
        for index, (path, row) in enumerate(plan.items()):
            if path in outcome.successful:
                completed.append(outcome.successful[path])
            elif row.state == PlanState.NOOP:
                if prior is None or path in prior.pending:
                    unchanged.append(path)
            else:
                previous = prior.pending[path] if prior else None
                # 本次确认只适用于就绪项。其他行即使重新可读，也不能借此确认换件。
                if previous is not None and row.state != PlanState.READY:
                    if previous.target is None and row.state == PlanState.CONFLICT:
                        previous = replace(previous, target=row.target)
                    pending[path] = previous
                    continue
                pending[path] = PendingRename(
                    previous.index if previous else index,
                    row.target if row.state != PlanState.INVALID else None,
                    row.source_stat,
                )
        return cls(tuple(completed), tuple(unchanged), pending)

    def overlapping_sources(
        self, cancel_check: Callable[[], bool] | None, unresolved: set[str] | None
    ) -> set[str]:
        """已完成的 A → B 可能正好补上缺失的 B，或让另一个入口读到成品。

        待补的两个入口若变成同一件也不能擅自选其中一个序号。
        """
        blocked: set[str] = set()

        def overlap(path: Path, first: Path) -> None:
            blocked.update((str(path), str(first)))

        # 撤销时已要求重选的行继续保留原位，不读取旧位置，也不占用其他行的来源。
        sources = [*self.completed, *self.unchanged, *self.pending]
        active = (path for path in sources if not unresolved or str(path) not in unresolved)
        for _ in unique_paths(active, cancel_check, on_duplicate=overlap, follow_file_links=False):
            pass
        return blocked
