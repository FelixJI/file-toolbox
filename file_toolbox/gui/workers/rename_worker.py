"""重命名冻结预览/实际写入；核心继续负责原子重验和成功历史。"""

import stat
import sys
from collections.abc import Mapping
from copy import deepcopy
from os import stat_result
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.file_utils import unique_paths
from file_toolbox.common.path_map import PathMap
from file_toolbox.common.source_labels import source_labels
from file_toolbox.core.batch_rename import FileRenameService
from file_toolbox.core.rename_execution import PlanEntry, PlanState, conflicting_paths
from file_toolbox.core.rename_retry import RenameRemainder
from file_toolbox.gui.workers.file_scan_worker import ScannedFile

_PREVIEW_STATES = {
    PlanState.READY: "可重命名",
    PlanState.NOOP: "无变化",
    PlanState.INVALID: "名称无效",
    PlanState.CONFLICT: "重名冲突",
}


class RenamePreviewWorker(QThread):
    preview_ok = Signal(object, object)
    failed = Signal(str)

    def __init__(
        self,
        svc: FileRenameService,
        files: list[Path],
        operations: list[dict[str, object]],
        metadata: Mapping[Path, ScannedFile],
        parent: QWidget,
        remainder: RenameRemainder | None = None,
        *,
        reselect: set[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.svc = svc
        self.files = list(files)
        self.sources = self.files
        self.operations = deepcopy(operations)
        self.metadata = PathMap(metadata.items())
        self._reselect = set(reselect or ())
        self.remainder = remainder
        self.changed: list[Path] = []
        self.cancellation_observed = False

    def cancel(self) -> None:
        self.requestInterruption()

    def _cancel_check(self) -> bool:
        self.cancellation_observed = self.isInterruptionRequested()
        return self.cancellation_observed

    def _may_overlap(self, plan: Mapping[Path, PlanEntry]) -> bool:
        """普通文件按本次预览的磁盘名比较。同名时每个目录只核实一次。"""
        if len(self.files) < 2:
            return False
        if len(plan) != len(self.files) or sys.platform == "darwin":
            return True
        names: list[Path] = []
        for path, entry in plan.items():
            if self._cancel_check():
                return False
            if entry.source_stat is None or not stat.S_ISREG(entry.source_stat.st_mode):
                return True
            names.append(entry.disk_source or path)
        # 这里只筛出可能重叠的来源，最终仍由导入层核实，避免合并合法的独立文件。
        # 来源目录刚刚断开时，宽松解析会把缺失的入口当成另一个独立目录。
        return bool(conflicting_paths(names, self._cancel_check, require_existing_parent=True))

    def _plan(self) -> PathMap[PlanEntry] | None:
        if self.remainder is not None:
            return self.svc.plan_operations(
                self.files,
                self.operations,
                self._cancel_check,
                remainder=self.remainder,
                unresolved=self._reselect,
            )
        # 常规预览复用首次读取。无法对应到撤销记录的行须先排除，不能再用旧名查询新件。
        initial = None
        if not self._reselect:
            initial = self.svc.plan_operations(self.files, self.operations, self._cancel_check)
            if not self._may_overlap(initial):
                return initial

        unresolved = set(self._reselect)
        available = (p for p in self.files if str(p) not in self._reselect)
        self.sources = list(
            unique_paths(
                available, self._cancel_check, follow_file_links=False, unresolved=unresolved
            )
        )
        if self._cancel_check():
            return None
        if self._reselect:
            # 真正的重复项只留首份，待重选的原行仍占自己的位置。
            kept = self._reselect.union(str(path) for path in self.sources)
            self.sources = list({str(p): p for p in self.files if str(p) in kept}.values())
        elif (
            initial is not None
            and len(self.sources) == len(self.files)
            and all(
                (entry.source_stat is None) == (str(path) in unresolved)
                for path, entry in initial.items()
            )
        ):
            return initial
        plan = self.svc.plan_operations(
            self.sources, self.operations, self._cancel_check, unresolved=unresolved
        )
        return plan

    def run(self) -> None:
        try:
            valid, message = self.svc.validate_operations(self.operations)
            if not valid:
                self.failed.emit(message)
                return
            plan = self._plan()
            if plan is None or self._cancel_check():
                return
            for path in plan:
                if str(path) in self._reselect:
                    plan[path] = PlanEntry(
                        path, PlanState.INVALID, "撤销时入口无法核实，请移除后重新选择"
                    )
            labels = source_labels(entry.disk_source or path for path, entry in plan.items())
            rows: list[tuple[list[str], None]] = []
            for path, entry in plan.items():
                if self._cancel_check():
                    return
                info = entry.source_stat
                if info is not None and stat.S_ISREG(info.st_mode):
                    cached = ScannedFile.from_stat(path, info)
                    self.metadata[path] = cached
                else:
                    cached = self.metadata.get(path, ScannedFile(path, "未知", "未知"))
                status = _PREVIEW_STATES[entry.state]
                if entry.detail:
                    status += f"（{entry.detail}）"
                if (
                    self.remainder is not None
                    and entry.state == PlanState.READY
                    and self.remainder.pending[path].source_changed(info)
                ):
                    status = "来源已变化，请核对"
                    self.changed.append(path)
                rows.append(
                    (
                        [
                            labels[entry.disk_source or path],
                            entry.target.name,
                            cached.size,
                            cached.modified,
                            status,
                        ],
                        None,
                    )
                )
            if not self._cancel_check():
                self.preview_ok.emit(plan, rows)
        except Exception as exc:
            self.failed.emit(str(exc))


class RenameExecuteWorker(QThread):
    execute_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        svc: FileRenameService,
        mapping: Mapping[Path, Path],
        parent: QWidget,
        *,
        preview_stats: Mapping[Path, stat_result] | None = None,
    ) -> None:
        super().__init__(parent)
        self.svc = svc
        self.mapping = PathMap(mapping.items())
        self._preview_stats = PathMap(preview_stats.items() if preview_stats else ())

    def cancel(self) -> None:
        self.requestInterruption()

    def run(self) -> None:
        try:
            result = self.svc.execute_rename_result(
                self.mapping, self.isInterruptionRequested, preview_stats=self._preview_stats
            )
            self.execute_ok.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))
