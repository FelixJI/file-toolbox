"""文件扫描及元数据分批交付；没有 QWidget/模型跨线程写入。"""

import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from os import stat_result
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.file_utils import format_datetime, format_file_size


@dataclass(frozen=True)
class ScannedFile:
    path: Path
    size: str = ""
    modified: str = ""
    error: str = ""

    @classmethod
    def from_stat(cls, path: Path, info: stat_result) -> "ScannedFile":
        error = ""
        try:
            modified = format_datetime(datetime.fromtimestamp(info.st_mtime))
        except (OverflowError, ValueError, OSError) as exc:
            modified = "未知"
            error = f"修改时间不可用: {exc}"
        return cls(path, format_file_size(info.st_size), modified, error)


class FileScanWorker(QThread):
    batch = Signal(int, object)
    failed = Signal(int, str)

    def __init__(
        self,
        generation: int,
        paths: list[Path],
        folder: Path | None,
        recursive: bool,
        supported: Callable[[Path], bool],
        existing: list[Path],
        resolved: bool,
        check_files: bool,
        metadata: bool,
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.generation = generation
        self.paths = list(paths)
        self.folder = folder
        self.recursive = recursive
        self.supported = supported
        self.existing = list(existing)
        self.resolved = resolved
        self.check_files = check_files
        self.metadata = metadata
        self.deduplicate = True
        self.cancel_requested = False
        self.cancellation_observed = False
        self.scanned_count = 0
        self.error_count = 0
        self.last_error = ""

    def cancel(self) -> None:
        self.cancel_requested = True
        self.requestInterruption()

    def _stopping(self) -> bool:
        self.cancellation_observed = self.isInterruptionRequested()
        return self.cancellation_observed

    def _report_error(self, message: str) -> None:
        self.error_count += 1
        self.last_error = message
        self.failed.emit(self.generation, message)

    def run(self) -> None:
        pending: list[ScannedFile] = []
        try:
            seen = set()
            for path in self.existing if self.deduplicate else ():
                if self._stopping():
                    return
                seen.add(path.resolve() if self.resolved else path)
            candidates = (
                (self.folder.rglob("*") if self.recursive else self.folder.iterdir())
                if self.folder
                else iter(self.paths)
            )
            for path in candidates:
                if self._stopping():
                    break
                if not self.supported(path):
                    continue
                try:
                    key = path.resolve() if self.resolved else path
                    if self.deduplicate and key in seen:
                        continue
                    info = path.stat() if self.check_files or self.metadata or self.folder else None
                    if (
                        (self.check_files or self.folder)
                        and info
                        and not stat.S_ISREG(info.st_mode)
                    ):
                        continue
                    item = ScannedFile.from_stat(path, info) if info else ScannedFile(path)
                    if item.error:
                        self._report_error(f"{path}: {item.error}")
                except OSError as exc:
                    self._report_error(f"{path}: {exc}")
                    if self.check_files or self.folder:
                        continue
                    item = ScannedFile(path, error=str(exc))
                if self._stopping():
                    break
                seen.add(key)
                self.scanned_count += 1
                pending.append(item)
                if len(pending) == 64:
                    self.batch.emit(self.generation, pending)
                    pending = []
            if pending and not self._stopping():
                self.batch.emit(self.generation, pending)
        except Exception as exc:
            self._report_error(str(exc))
