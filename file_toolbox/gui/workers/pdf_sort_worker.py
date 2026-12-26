"""PDF 排序后台 worker(QThread)。

把 PdfSortService.sort 搬到后台线程,避免多页 PDF 文字提取与写出期间冻结 GUI。
与 ExcelMergeWorker 同范式:纯 pypdf,不需要 COM 初始化。

信号(均跨线程安全投递回主线程):
  progress(int, int, str)  — (current, total, message)
  finished_ok(object)      — SortResult(含 cancelled/success 语义)
  failed(str)              — 错误信息(中文友好)
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.operation_errors import HistorySaveError
from file_toolbox.core.pdf_sort import SORTED_MARKER, PdfSortService, SortOptions
from file_toolbox.core.pdf_sort.types import FilePlan, PdfFileVersion
from file_toolbox.gui.workers.file_scan_worker import SourceWorker


class PdfSortPreviewWorker(SourceWorker):
    """只读预览，沿用排序页的 TaskLifecycle；绝不调用执行接口。"""

    progress = Signal(int, int, str)
    finished_ok = Signal(object, object)
    failed = Signal(str)

    def __init__(
        self,
        svc: PdfSortService,
        files: list[Path],
        options: SortOptions,
        versions: Mapping[Path, PdfFileVersion],
        parent: QWidget,
    ) -> None:
        super().__init__(files, parent)
        self._svc = svc
        self._options = options
        self._versions = versions

    def run(self) -> None:
        try:
            self._recheck_sources()
            plans, failed = self._svc.plan_pages(
                self._files,
                self._options,
                self.progress.emit,
                expected_versions=self._versions,
                unresolved=self._unresolved,
            )
        except Exception as error:
            self.failed.emit(str(error))
        else:
            self.finished_ok.emit(plans, failed)


class PdfSortWorker(SourceWorker, LoggableMixin):
    """PDF 排序后台线程。

    用法(主线程):
      worker = PdfSortWorker(svc, files, output, options)
      worker.progress.connect(on_progress)
      worker.finished_ok.connect(on_done)
      worker.failed.connect(on_error)
      worker.start()
    """

    progress = Signal(int, int, str)
    finished_ok = Signal(object)
    failed = Signal(str)
    warning = Signal(str)

    def __init__(
        self,
        svc: PdfSortService,
        files: list[Path],
        output: Path | None,
        options: SortOptions,
        parent: QWidget | None = None,
        *,
        expected_versions: Mapping[Path, PdfFileVersion] | None = None,
        approved_plans: Mapping[Path, FilePlan] | None = None,
    ) -> None:
        super().__init__(files, parent)
        self._svc = svc
        self._output = output
        self._options = options
        self._cancel = False
        self._expected_versions = expected_versions
        self._approved_plans = approved_plans

    def cancel(self) -> None:
        """请求取消(下一个源文件前生效)。"""
        self._cancel = True

    def _cancel_check(self) -> bool:
        return self._cancel

    def run(self) -> None:  # noqa: D401 (QThread 命名)
        """worker 入口(在后台线程执行)。"""
        try:
            self._recheck_sources(self._cancel_check)
            self.logger.info("PDF 排序 worker 开始 files=%d", len(self._files))
            output = self._output
            if self.rejoined:
                if self._expected_versions is not None or self._approved_plans is not None:
                    raise ValueError("输入已变为重复来源，请重新预览后排序。")
                # 选择多份时传入的是目录。去重为一份后仍须写到该目录内。
                if len(self._files) == 1 and output is not None:
                    output = output / f"{self._files[0].stem}{SORTED_MARKER}.pdf"
            sort = self._svc.sort
            if self._expected_versions is not None or self._approved_plans is not None:
                sort = partial(
                    sort,
                    expected_versions=self._expected_versions,
                    approved_plans=self._approved_plans,
                )
            result = sort(
                self._files,
                self._options,
                output=output,
                progress_callback=lambda c, t, m: self.progress.emit(c, t, m),
                cancel_check=self._cancel_check,
                unresolved=self._unresolved,
            )
            self.logger.info(
                "PDF 排序 worker 完成 files=%d cancelled=%s",
                len(self._files),
                result.cancelled,
            )
            self.finished_ok.emit(result)
        except HistorySaveError as error:
            self.logger.warning("PDF 排序历史保存失败: %s", error)
            self.finished_ok.emit(error.result)
            self.warning.emit(str(error))
        except Exception as e:  # noqa: BLE001 - 任意异常转 failed 信号
            self.logger.exception("PDF 排序 worker 异常 files=%d", len(self._files))
            self.failed.emit(str(e))
