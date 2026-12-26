"""批量文档内容替换核心逻辑:协调 Word/Excel/文本处理,预览-执行两段式,自动备份。"""

import contextlib
import gc
import shutil
import threading
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from os import stat_result
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, ClassVar

from file_toolbox.common.base_operation import BaseOperationService
from file_toolbox.common.file_utils import (
    format_file_size,
    resolved_input,
    verify_file_version,
)
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.op_schema import regex_replacement_error, validate_params
from file_toolbox.common.operation_errors import preserve_history_result
from file_toolbox.common.path_map import PathMap
from file_toolbox.common.paths import get_backup_dir
from file_toolbox.core.batch_replace.file_converter import FileConverterService
from file_toolbox.core.batch_replace.handlers.excel_handler import ExcelHandler
from file_toolbox.core.batch_replace.handlers.text_handler import TextHandler
from file_toolbox.core.batch_replace.handlers.word_handler import WordHandler
from file_toolbox.core.batch_replace.selection import SourceSelection
from file_toolbox.core.batch_replace.types import (
    EXCEL_FORMATS,
    OFFICE_FORMATS,
    REPLACE_PARAM_RULES,
    TEXT_FORMATS,
    WORD_FORMATS,
    PreviewVersion,
    ReplaceOperationType,
    ReplacePreview,
    count_text_matches,
)
from file_toolbox.core.output_file import commit_numbered_output


class ContentReplaceService(BaseOperationService, LoggableMixin):
    """内容替换服务"""

    SUPPORTED_FORMATS: ClassVar[set[str]] = set(OFFICE_FORMATS | TEXT_FORMATS)

    def __init__(self, history_store: JsonHistoryStore | None = None) -> None:
        self._history_store = history_store
        self.converter = FileConverterService()
        self._lock = threading.Lock()
        # 初始化各类型处理器
        self._word_handler = WordHandler()
        self._excel_handler = ExcelHandler()
        self._text_handler = TextHandler()
        # 初始化备份目录
        self._backup_dir = get_backup_dir()

    def get_operation_types(self) -> list[str]:
        """获取支持的操作类型列表"""
        return [t.value for t in ReplaceOperationType]

    def _validate_params(self, operation: dict[str, Any], index: int) -> tuple[bool, str]:
        """验证操作参数(委托给共享的声明式规则表)。"""
        return validate_params(operation, index, REPLACE_PARAM_RULES)

    def is_supported_file(self, file_path: Path) -> bool:
        """检查文件是否为支持的格式"""
        return file_path.suffix.lower() in self.SUPPORTED_FORMATS

    def is_file_locked(self, file_path: Path) -> tuple[bool, str]:
        """检查文件是否被占用/锁定"""
        if file_path.name.startswith("~$") or file_path.suffix.lower() == ".tmp":
            return True, "临时文件，跳过处理"

        try:
            with open(file_path, "r+b"):
                pass
            return False, ""
        except FileNotFoundError:
            return True, "文件不存在"
        except PermissionError:
            return True, "文件被占用或无写入权限"
        except Exception as e:
            return True, f"无法访问: {e!s}"

    def _source_error(self, path: Path) -> str:
        if not self.is_supported_file(path):
            return "不支持的格式"
        locked, reason = self.is_file_locked(path)
        return (reason or "无法写入文件") if locked else ""

    @contextlib.contextmanager
    def _operation(self) -> Iterator[None]:
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("服务仍在运行，不能重入或释放资源")
        try:
            yield
        finally:
            self._lock.release()

    def _rules_error(self, files: list[Path], operations: list[dict[str, Any]]) -> str:
        valid, message = self.validate_operations(operations)
        if not valid:
            return message
        # Word 使用自身的通配符替换语法；只有 Python 正则目标才检查反向引用。
        if any(p.suffix.lower() not in WORD_FORMATS for p in files):
            return regex_replacement_error(operations)
        return ""

    def preview_replace(
        self,
        files: list[Path],
        operations: list[dict[str, Any]],
        cancel_check: Callable[[], bool] | None = None,
    ) -> PathMap[ReplacePreview]:
        """逐个预览，失败与无匹配分开报告。预览不修改源文件。"""
        with self._operation():
            error = self._rules_error(files, operations) if operations else ""
            result = PathMap[ReplacePreview]()
            office = False
            try:
                # 读正文之前先确定整批来源，避免预览前一项时补回的入口重复计数。
                observed = SourceSelection(None, cancel_check)
                for path, issue in observed.select(files):
                    if cancel_check and cancel_check():
                        break
                    if issue and not error and observed.selected(path) is None:
                        issue = self._source_error(path) or issue
                    result[path] = self._preview_file(path, operations, error or issue, observed)
                    office |= result[path]["estimated"]
            finally:
                if office:
                    gc.collect()
                self.converter.cleanup_temp_files()
            return result

    def _preview_file(
        self, path: Path, operations: list[dict[str, Any]], error: str, observed: SourceSelection
    ) -> ReplacePreview:
        row = ReplacePreview(
            match_count=0,
            status="",
            needs_conversion=False,
            file_size="未知",
            failed=True,
            estimated=path.suffix.lower() in OFFICE_FORMATS,
            unchanged=False,
        )
        if selected := observed.selected(path):
            row["source_stat"] = selected
        try:
            if error:
                row["status"] = f"❌ {error}"
                return row
            error = self._source_error(path)
            try:
                info = path.stat()
                verify_file_version(observed.expected(path), info, "选定后文件已变化，请重新预览")
                row["file_size"] = format_file_size(info.st_size)
            except OSError:
                if not error:
                    raise
            if error:
                row["status"] = f"❌ {error}"
                return row
            source = path
            # Excel 可直接只读打开旧表；另存临时 xlsx 可能丢失原表的写保留。
            if path.suffix.lower() != ".xls" and self.converter.is_conversion_needed(path):
                row["needs_conversion"] = True
                success, source, error = self.converter.auto_convert_if_needed(path)
                if not success:
                    row["status"] = f"❌ {error}"
                    return row
                row["converted_path"] = source
            if row["estimated"]:
                count = self._count_matches(source, operations)
            else:
                count, changed = self._text_handler.preview_file(source, operations, info.st_nlink)
                row["unchanged"] = count > 0 and not changed
            row["source_stat"] = info
            row["match_count"] = count
            row["status"] = (
                "内容不变" if row["unchanged"] else "✓ 准备就绪" if count else "ℹ️ 无匹配"
            )
            row["failed"] = False
        except Exception as exc:
            row["status"] = f"❌ 错误: {exc}"
        return row

    def execute_replace(
        self,
        files: list[Path],
        operations: list[dict[str, Any]],
        keep_new_format: bool = False,
        progress_callback: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        keep_backup: bool = True,
        *,
        preview_stats: Mapping[Path, PreviewVersion] | None = None,
        on_upgraded: Callable[[Mapping[Path, Path]], None] | None = None,
        on_prepared: Callable[[list[Path]], None] | None = None,
    ) -> tuple[int, int, list[str]]:
        """只处理每个输入一次，返回成功文件数、替换次数和逐项错误。"""
        with self._operation():
            try:
                return self._execute_replace(
                    files,
                    operations,
                    keep_new_format,
                    progress_callback,
                    cancel_check,
                    keep_backup,
                    preview_stats=preview_stats,
                    on_upgraded=on_upgraded,
                    on_prepared=on_prepared,
                )
            finally:
                self.converter.cleanup_temp_files()

    def _execute_replace(
        self,
        files: list[Path],
        operations: list[dict[str, Any]],
        keep_new_format: bool = False,
        progress_callback: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        keep_backup: bool = True,
        *,
        preview_stats: Mapping[Path, PreviewVersion] | None = None,
        on_upgraded: Callable[[Mapping[Path, Path]], None] | None = None,
        on_prepared: Callable[[list[Path]], None] | None = None,
    ) -> tuple[int, int, list[str]]:
        if not files:
            return 0, 0, ["文件列表为空"]

        if not operations:
            return 0, 0, ["操作列表为空"]

        error_msg = self._rules_error(files, operations)
        if error_msg:
            return 0, 0, [error_msg]

        observed = SourceSelection(preview_stats, cancel_check)
        success_count = 0
        total_replacements = 0
        errors: list[str] = []

        def is_cancelled() -> bool:
            return bool(cancel_check and cancel_check())

        def late_lookup(path: Path) -> str:
            # 两次解析仍离线的路径，在检查写入条件时也可能刚好接回。
            if error := self._source_error(path):
                raise OSError(error)
            if is_cancelled():
                raise InterruptedError("已取消")
            try:
                return resolved_input(path)
            except OSError as exc:
                raise OSError(f"无法确认文件路径: {exc}") from exc

        inputs = observed.select(files, late_lookup)
        if not inputs:
            return 0, 0, []  # 首项之前已取消，不生成空历史。
        files = []
        processed = 0

        def progress(done: int) -> None:
            nonlocal processed
            if done > processed:
                processed = done
                if progress_callback:
                    progress_callback(processed, total_files)

        docx_files: list[Path] = []
        xlsx_files: list[Path] = []
        text_files: list[Path] = []
        for file_path, issue in inputs:
            if is_cancelled():
                return 0, 0, errors
            files.append(file_path)
            if error := issue or self._source_error(file_path):
                errors.append(f"{file_path}: {error}")
                continue
            suffix = file_path.suffix.lower()
            if suffix in WORD_FORMATS:
                docx_files.append(file_path)
            elif suffix in EXCEL_FORMATS:
                xlsx_files.append(file_path)
            else:
                text_files.append(file_path)

        total_files = len(files)
        if on_prepared is not None:
            on_prepared(list(files))
        for done in range(1, len(errors) + 1):
            progress(done)

        def prepare_write(path: Path) -> bool:
            if is_cancelled():
                return False
            if keep_backup:
                try:
                    self._create_backup(path)
                except Exception as exc:
                    raise OSError(f"备份失败 - {exc}") from exc
            return not is_cancelled()

        for file_path in text_files:
            if is_cancelled():
                break
            try:
                count = self._text_handler.replace_file(
                    file_path,
                    operations,
                    before_commit=prepare_write,
                    preview_stat=observed.expected(file_path),
                )
                if count is None:
                    break
                if count > 0:
                    total_replacements += count
                    success_count += 1
            except Exception as exc:
                errors.append(f"{file_path}: {exc}")
            progress(processed + 1)

        # 两种 Office 引擎都只接收已完成备份或明确关闭备份的文件。
        for group, handler in (
            (docx_files, self._word_handler),
            (xlsx_files, self._excel_handler),
        ):
            if not group or is_cancelled():
                continue
            ready = PathMap[stat_result]()
            for file_path in group:
                try:
                    if is_cancelled():
                        break
                    before_backup = file_path.stat()
                    verify_file_version(observed.expected(file_path), before_backup)
                    if not prepare_write(file_path):
                        break
                    ready[file_path] = before_backup
                except OSError as exc:
                    errors.append(f"{file_path}: {exc}")
                    progress(processed + 1)
            if not ready or is_cancelled():
                continue

            # handler 在打开文件前传入从零开始的序号，完成整批后再补最后一项。
            start = processed

            def file_progress(index: int, base: int = start) -> None:
                progress(base + index)

            result = handler.batch_replace(
                list(ready),
                operations,
                keep_new_format,
                cancel_check,
                file_progress,
                source_stats=ready,
            )
            success_count += result["success_count"]
            total_replacements += result["total_replacements"]
            errors.extend(result["errors"])
            if on_upgraded and (upgraded := result.get("upgraded")):
                on_upgraded(upgraded)
            if not is_cancelled():
                progress(start + len(ready))

        # 记录历史(执行后):无论是否有 errors 都记录,与原 GUI replace_tab 内联
        # 写入一致。形状 {"files": [str], "operations": operations}。
        if self._history_store is not None:
            with preserve_history_result((success_count, total_replacements, errors)):
                self._history_store.add_record(
                    "replace",
                    {"files": [str(f) for f in files], "operations": operations},
                )
        return success_count, total_replacements, errors

    def _count_matches(self, file_path: Path, operations: list[dict[str, Any]]) -> int:
        """估算 Office 文件的匹配数量。"""
        content = self._read_file_content(file_path)

        if content is None:
            return 0

        return count_text_matches(content, operations)

    def _read_file_content(self, file_path: Path) -> str | list[str] | None:
        """读取 Office 预览所需的提取文本。"""

        suffix = file_path.suffix.lower()

        try:
            if suffix in EXCEL_FORMATS:
                return self._excel_handler.read_cells(file_path)
            if suffix in WORD_FORMATS:
                content = self._word_handler.read_content(file_path)
                return TextHandler.normalize_text(content)
            return None

        except Exception as e:
            self.logger.error(f"读取文件失败: {file_path} - {e}")

            raise

    def close(self, *, strict: bool = False) -> None:
        """只清理本服务记录的临时文件；Office 由各创建线程关闭。"""
        with self._operation():
            if strict:
                self.converter.close(strict=True)
            else:
                self.converter.close()

    def _create_backup(self, file_path: Path) -> Path:
        """创建文件备份

        Args:
            file_path: 原文件路径

        Returns:
            备份文件路径
        """

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = self._backup_dir / f"{file_path.stem}_{timestamp}{file_path.suffix}"
        with TemporaryDirectory(prefix=".file-toolbox-", dir=self._backup_dir) as temp_dir:
            staged = Path(temp_dir) / "backup"
            shutil.copy2(file_path, staged)
            backup_path = commit_numbered_output(staged, backup_path)
        self.logger.info(f"创建备份: {file_path} -> {backup_path}")
        return backup_path
