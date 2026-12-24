"""文件扫描及元数据分批交付；没有 QWidget/模型跨线程写入。"""

import logging
import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from os import stat_result
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.file_utils import (
    DuplicateInputs,
    InputPaths,
    format_file_size,
    is_pdf_staging_dir,
    resolved_entry,
    resolved_input,
    unique_paths,
)
from file_toolbox.common.source_labels import source_labels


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
            modified = datetime.fromtimestamp(info.st_mtime).isoformat(sep=" ", timespec="seconds")
        except (OverflowError, ValueError, OSError) as exc:
            modified = "未知"
            error = f"修改时间不可用: {exc}"
        return cls(path, format_file_size(info.st_size), modified, error)


@dataclass(frozen=True)
class RejoinedSources:
    """在当前列表中仍匹配原批次时，才可用复核后的首选来源替换它。"""

    original: list[Path]
    kept: list[Path]
    example: tuple[Path, Path]

    def notice(self) -> str:
        duplicate, first = self.example
        labels = source_labels(self.example)
        count = len(self.original) - len(self.kept)
        detail = f"保留 {labels[first]}，忽略 {labels[duplicate]}"
        if count > 1:
            detail = "例如" + detail
        return f"跳过 {count} 个重复输入（{detail}）"


class SourceWorker(QThread):
    """合表、文档转换和 PDF 排序在读取前再核对跨批次恢复的别名。"""

    def __init__(self, files: list[Path], parent: QWidget | None) -> None:
        super().__init__(parent)
        self._files = list(files)
        self._unresolved: set[str] = set()
        self.rejoined: RejoinedSources | None = None

    def _recheck_sources(self, cancel_check: Callable[[], bool] | None = None) -> None:
        if len(self._files) < 2:
            return
        duplicates = DuplicateInputs()
        kept = list(
            unique_paths(
                self._files,
                cancel_check,
                on_duplicate=duplicates.record,
                unresolved=self._unresolved,
            )
        )
        example = next(iter(duplicates), None)
        if example is not None and not (cancel_check and cancel_check()):
            self.rejoined = RejoinedSources(self._files, kept, example)
            self._files = kept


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
        self.follow_file_links = True
        self.recheck_existing = False
        self.rejoined: RejoinedSources | None = None
        self.expand_folders = False
        self.cancel_requested = False
        self.cancellation_observed = False
        self.scanned_count = 0
        self.error_count = 0
        self.last_error = ""

    def cancel(self) -> None:
        self.cancel_requested = True
        self.requestInterruption()

    def _stopping(self) -> bool:
        self.cancellation_observed = self.cancel_requested or self.isInterruptionRequested()
        return self.cancellation_observed

    def _report_error(self, message: str) -> None:
        self.error_count += 1
        self.last_error = message

    def _candidates(self) -> Iterator[Path]:
        if self.expand_folders:
            # 拖入的文件和文件夹可混排。所有磁盘访问留在线程内，单个目录失败后继续。
            for path in self.paths:
                if self._stopping():
                    return
                try:
                    is_folder = path.is_dir()
                    if self._stopping():
                        return
                    if is_folder:
                        yield from path.iterdir()
                    else:
                        yield path
                except OSError as exc:
                    self._report_error(f"{path}: {exc}")
        elif self.folder is None:
            yield from self.paths
        elif not self.recursive:
            yield from self.folder.iterdir()
        else:
            # rglob 会忽略不可读的子目录。保留其余文件，同时告诉用户有遗漏。
            for directory, subdirs, files in self.folder.walk(on_error=self._directory_error):
                if self._stopping():
                    return
                # 剪枝还可避免扫描期间另一批提交成品、移除暂存目录引发的误报。
                subdirs[:] = [name for name in subdirs if not is_pdf_staging_dir(name)]
                for name in files:
                    yield directory / name

    def _directory_error(self, error: OSError) -> None:
        self._report_error(str(error))

    def _key(self, path: Path) -> str | None:
        if not self.resolved or not self.deduplicate:
            return os.path.normcase(path)
        try:
            return (
                resolved_input(path)
                if self.follow_file_links
                else resolved_entry(path, self._stopping)
            )
        except OSError as exc:
            self._report_error(f"{path}: {exc}")
            return None

    def _read_file(self, path: Path) -> ScannedFile | None:
        require_file = self.check_files or self.folder is not None or self.expand_folders
        if not require_file and not self.metadata:
            return ScannedFile(path)
        try:
            info = path.stat()
        except OSError as exc:
            self._report_error(f"{path}: {exc}")
            return None if require_file else ScannedFile(path, error=str(exc))
        if require_file and not stat.S_ISREG(info.st_mode):
            return None
        item = ScannedFile.from_stat(path, info)
        if item.error:
            self._report_error(f"{path}: {item.error}")
        return item

    def _deliver(self, batch: list[ScannedFile]) -> None:
        self.scanned_count += len(batch)
        self.batch.emit(self.generation, batch)

    def run(self) -> None:
        pending: list[ScannedFile] = []
        try:
            seen = InputPaths(self._stopping)
            kept: list[Path] = []
            example: tuple[Path, Path] | None = None
            for path in self.existing if self.deduplicate else ():
                if self._stopping():
                    return
                key = self._key(path)
                if self._stopping():
                    return
                first = seen.remember(path, key)
                if self.recheck_existing:
                    if first is None:
                        kept.append(path)
                    elif example is None:
                        example = path, first
            if self._stopping():
                return
            if example:
                self.rejoined = RejoinedSources(self.existing, kept, example)
            candidates = self._candidates()
            while not self._stopping():
                candidate = next(candidates, None)
                if candidate is None or self._stopping():
                    break
                path = candidate
                if not self.supported(path) or self._stopping():
                    continue
                key = self._key(path)
                if self._stopping():
                    break
                if key is None:
                    # 改名和替换接受手选的失效路径，保留该行和错误，便于定位原件。
                    if (
                        self.check_files
                        or self.folder is not None
                        or self.expand_folders
                        or not self.metadata
                    ):
                        continue
                    item: ScannedFile | None = ScannedFile(path, error=self.last_error)
                elif seen.remember_duplicate(path, key) or self._stopping():
                    continue
                else:
                    item = self._read_file(path)
                if self._stopping():
                    break
                if item is None:
                    continue
                if self.deduplicate and seen.remember(path, key) is not None:
                    continue
                if self._stopping():
                    break
                pending.append(item)
                if len(pending) == 64:
                    self._deliver(pending)
                    pending = []
        except OSError as exc:
            self._directory_error(exc)
        except Exception as exc:
            logging.getLogger(__name__).exception("扫描文件时发生异常")
            self._report_error(str(exc))
        finally:
            # 枚举中断时仍交付已读取的文件，用户主动取消时则丢弃尚未交付的一批。
            if pending and not self._stopping():
                self._deliver(pending)
            if self.error_count:
                self.failed.emit(self.generation, self.last_error)
