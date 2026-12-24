"""内容替换后台 worker(QThread):预览与执行两个入口。

把 ContentReplaceService.preview_replace / execute_replace 搬到后台线程,
避免 Word/Excel COM 的 Dispatch/Open(单文件可达数十秒)冻结 GUI 主线程
(freeze_watchdog 曾对此多次转储 30-45s 冻结)。与 pdf_worker 同构:
  - COM 线程初始化(pythoncom.CoInitialize/CoUninitialize,win32com 跨线程要求)
  - 协作式取消(cancel → service 的 cancel_check,文件间生效)
  - 信号回主线程:preview_ok / execute_ok / progress / failed

Office 引用由 handler 在创建线程释放；service.close 仅清理本服务临时文件。
取消在 COM 调用返回后的检查点生效，不能硬中断正在进行的调用。
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from os import stat_result
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.office_session import ComSession
from file_toolbox.common.operation_errors import HistorySaveError
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.batch_replace.types import OFFICE_FORMATS

if TYPE_CHECKING:
    from file_toolbox.core.batch_replace import ContentReplaceService


class _ReplaceWorker(QThread, LoggableMixin):
    """共用取消检查点和收尾报告；已经投递结果后不得再发业务失败。"""

    failed = Signal(str)
    cleanup_warning = Signal(str)
    _cancel = False
    cancellation_observed = False

    def cancel(self) -> None:
        """正在进行的 COM 调用返回后，在下一个检查点停止。"""
        self._cancel = True

    def _cancel_check(self) -> bool:
        self.cancellation_observed = self._cancel
        return self._cancel

    def _report_error(self, error: Exception, *, result_emitted: bool) -> None:
        self.logger.exception("内容替换任务或资源释放异常")
        if result_emitted:
            self.cleanup_warning.emit(f"已返回的结果保留；COM 资源释放失败：{error}")
        else:
            self.failed.emit(str(error))


class ReplacePreviewWorker(_ReplaceWorker):
    """预览(统计匹配,不改文件)后台线程。

    信号(跨线程安全投递回主线程):
      preview_ok(object) — Mapping[Path, ReplacePreview]，与 service.preview_replace 同形
      failed(str)        — 错误信息(中文友好)
    """

    preview_ok = Signal(object)

    def __init__(
        self,
        svc: ContentReplaceService,
        files: list[Path],
        operations: list[dict[str, object]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._svc = svc
        self._files = list(files)
        self._operations = deepcopy(operations)

    def run(self) -> None:  # noqa: D401 (QThread 命名)
        """worker 入口(在后台线程执行)。"""
        # COM:win32com 要求使用它的线程先 CoInitialize(非 Windows/无 pywin32 时 no-op)
        result_emitted = False
        try:
            with ComSession():
                self.logger.info("替换预览 worker 开始 files=%d", len(self._files))
                result = self._svc.preview_replace(
                    self._files, self._operations, cancel_check=self._cancel_check
                )
                self.logger.info("替换预览 worker 完成 files=%d", len(self._files))
                self.preview_ok.emit(result)
                result_emitted = True
        except Exception as error:
            self._report_error(error, result_emitted=result_emitted)


class ReplaceExecuteWorker(_ReplaceWorker):
    """执行替换(含备份/转换/写回)后台线程。

    信号(跨线程安全投递回主线程):
      progress(int, int)   — (processed, total_files)
      execute_ok(int, int, list) — (成功数, 替换处数, 错误消息列表)
      failed(str)          — 错误信息(中文友好)
    """

    progress = Signal(int, int)
    inputs_merged = Signal(object, object)
    paths_upgraded = Signal(object)  # 仅包含本批次实际完成升级的旧路径和新路径
    execute_ok = Signal(int, int, list)
    warning = Signal(str)

    def __init__(
        self,
        svc: ContentReplaceService,
        files: list[Path],
        operations: list[dict[str, object]],
        keep_new_format: bool = False,
        parent: QWidget | None = None,
        *,
        preview_stats: Mapping[Path, stat_result | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._svc = svc
        self._files = list(files)
        self._operations = deepcopy(operations)
        self._keep_new_format = keep_new_format
        self._preview_stats = PathMap[stat_result | None]((preview_stats or {}).items())
        self._processed = 0
        self.cancellation_uncertain = False
        self.all_inputs_written = False

    def _on_prepared(self, sources: list[Path]) -> None:
        # 补回的别名可能在预览和确认之间合并。保存后即使取消，也用这次实际清单。
        if len(sources) != len(self._files):
            self.inputs_merged.emit(self._files, sources)
        self._files = sources

    def _progress(self, current: int, total: int) -> None:
        self._processed = max(self._processed, current)
        self.progress.emit(current, total)

    def _resolve_cancellation(self, written: int) -> None:
        if not self.cancellation_observed:
            return
        total = len(self._files)
        if written > self._processed:
            self._progress(written, total)  # 已保存的文件数是可证实的下界。
        if self._processed >= total:
            self.cancellation_observed = False
        elif any(path.suffix.lower() in OFFICE_FORMATS for path in self._files):
            # Office 回调发生在文件开始前，且批次收尾的检查点会跳过满进度通知。
            # 返回值不含未修改文件数，不能证明有文件因取消而未完成。
            self.cancellation_observed = False
            self.cancellation_uncertain = True

    def run(self) -> None:  # noqa: D401 (QThread 命名)
        """worker 入口(在后台线程执行)。"""
        warning = ""
        result_emitted = False
        try:
            with ComSession():
                self.logger.info("替换执行 worker 开始 files=%d", len(self._files))
                try:
                    success, total, errors = self._svc.execute_replace(
                        self._files,
                        self._operations,
                        keep_new_format=self._keep_new_format,
                        preview_stats=self._preview_stats,
                        on_upgraded=self.paths_upgraded.emit,
                        on_prepared=self._on_prepared,
                        progress_callback=self._progress,
                        cancel_check=self._cancel_check,
                    )
                except HistorySaveError as error:
                    success, total, errors = error.result
                    warning = str(error)
                    self.logger.warning("已完成的替换保留；%s", warning)
                self.logger.info(
                    "替换执行 worker 完成 files=%d success=%d", len(self._files), success
                )
                self.all_inputs_written = success > 0 and success == len(self._files)
                self._resolve_cancellation(success)
                self.execute_ok.emit(success, total, list(errors))
                result_emitted = True
                if warning:
                    self.warning.emit(warning)
        except Exception as error:
            self._report_error(error, result_emitted=result_emitted)
