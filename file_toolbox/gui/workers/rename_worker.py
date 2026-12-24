"""重命名冻结预览/实际写入；核心继续负责原子重验和成功历史。"""

import stat
import sys
from collections.abc import Mapping
from copy import deepcopy
from os import stat_result
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.file_utils import resolved_input, unique_paths
from file_toolbox.common.path_map import PathMap
from file_toolbox.common.source_labels import source_labels
from file_toolbox.core.batch_rename import FileRenameService
from file_toolbox.core.rename_execution import PlanEntry, PlanState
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
    ) -> None:
        super().__init__(parent)
        self.svc = svc
        self.files = list(files)
        self.sources = self.files
        self.operations = deepcopy(operations)
        self.metadata = PathMap(metadata.items())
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
        groups: dict[str, list[Path]] = {}
        for path, entry in plan.items():
            if self._cancel_check():
                return False
            if entry.source_stat is None or not stat.S_ISREG(entry.source_stat.st_mode):
                return True
            groups.setdefault((entry.disk_source or path).name, []).append(path)
        folders: dict[str, str] = {}
        for group in groups.values():
            if len(group) < 2:
                continue
            seen: set[str] = set()
            for path in group:
                if self._cancel_check():
                    return False
                parent = path.parent
                key = str(parent)
                if key not in folders:
                    try:
                        folders[key] = resolved_input(parent)
                    except OSError:
                        return True
                folder = folders[key]
                if folder in seen:
                    return True
                seen.add(folder)
        return False

    def run(self) -> None:
        try:
            valid, message = self.svc.validate_operations(self.operations)
            if not valid:
                self.failed.emit(message)
                return
            plan = self.svc.plan_operations(self.files, self.operations, self._cancel_check)
            # 已恢复的来源可能出现在不同输入行。只在合并后重排，确保编号没有空位。
            if self._may_overlap(plan):
                self.sources = list(unique_paths(self.files, self._cancel_check))
                if self._cancel_check():
                    return
                if len(self.sources) != len(self.files):
                    plan = self.svc.plan_operations(
                        self.sources, self.operations, self._cancel_check
                    )
            if self._cancel_check():
                return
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
