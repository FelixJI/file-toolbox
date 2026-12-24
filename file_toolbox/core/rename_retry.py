"""本次桌面批次中尚未交付的行。保留原序号及已预览的日期等动态结果。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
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
                unchanged.append(path)
            else:
                previous = prior.pending[path] if prior else None
                # 暂时离线时的无效行没有新目标，仍须保留之前确认的计划。
                if previous is not None and row.state == PlanState.INVALID:
                    pending[path] = previous
                    continue
                pending[path] = PendingRename(
                    previous.index if previous else index,
                    row.target if row.state != PlanState.INVALID else None,
                    row.source_stat,
                )
        return cls(tuple(completed), tuple(unchanged), pending)

    def overlapping_sources(self, cancel_check: Callable[[], bool] | None) -> set[str]:
        """已完成的 A → B 可能正好补上缺失的 B，或让另一个入口读到成品。

        待补的两个入口若变成同一件也不能擅自选其中一个序号。
        """
        blocked: set[str] = set()

        def overlap(path: Path, first: Path) -> None:
            blocked.update((str(path), str(first)))

        sources = [*self.completed, *self.unchanged, *self.pending]
        for _ in unique_paths(sources, cancel_check, on_duplicate=overlap):
            pass
        return blocked
