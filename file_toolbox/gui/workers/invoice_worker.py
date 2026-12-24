"""发票解析后台 worker(QThread)。

把 InvoiceService.parse_files 搬到后台线程,避免大量 PDF/OFD/XML 解析时冻结 GUI。
与 PdfGenerateWorker 同范式,但发票解析是纯 Python/pdfplumber,不需要 COM 初始化。

信号(均跨线程安全投递回主线程):
  progress(int, int)  — (current, total)
  finished_ok(object) — ParseResult
  failed(str)         — 错误信息(中文友好)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.file_utils import DuplicateInputs, unique_paths
from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.gui.workers.file_scan_worker import RejoinedSources, SourceWorker


class InvoiceParseWorker(SourceWorker, LoggableMixin):
    """发票解析后台线程。

    用法(主线程):
      worker = InvoiceParseWorker(svc, files, dedupe_strategy)
      worker.progress.connect(on_progress)
      worker.finished_ok.connect(on_done)
      worker.failed.connect(on_error)
      worker.start()
    """

    progress = Signal(int, int)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        svc: Any,
        files: list[Path],
        dedupe_strategy: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(files, parent)
        self._svc = svc
        self.scanned_rows: set[int] = set()
        self._dedupe_strategy = dedupe_strategy
        self._cancel = False
        self.cancellation_observed = False

    def cancel(self) -> None:
        """请求取消(下一个文件前生效)。"""
        self._cancel = True

    def _cancel_check(self) -> bool:
        self.cancellation_observed = self._cancel
        return self._cancel

    def _recheck_folders(self) -> set[str] | None:
        """只合并文件夹自动加入的重复行。手工选择即使重复也保留。"""
        if not self.scanned_rows or len(self._files) < 2:
            return None
        duplicates = DuplicateInputs()
        originals = {
            str(path)
            for path in unique_paths(
                self._files,
                self._cancel_check,
                on_duplicate=duplicates.record,
                unresolved=self._unresolved,
            )
        }
        if self._cancel_check():
            return self._unresolved
        first = {str(path): retained for path, retained in duplicates}
        if not first:
            return self._unresolved
        kept: list[Path] = []
        scanned: set[int] = set()
        example = None
        for index, path in enumerate(self._files):
            if index in self.scanned_rows:
                if str(path) not in originals:
                    if example is None:
                        example = path, first[str(path)]
                    continue
                scanned.add(len(kept))
            originals.discard(str(path))
            kept.append(path)
        if example is not None:
            self.rejoined = RejoinedSources(self._files, kept, example)
            self._files = kept
            self.scanned_rows = scanned
        return self._unresolved

    def run(self) -> None:  # noqa: D401 (QThread 命名)
        """worker 入口(在后台线程执行)。"""
        try:
            unresolved = self._recheck_folders()
            self.logger.info("发票解析 worker 开始 files=%d", len(self._files))
            result = self._svc.parse_files(
                self._files,
                dedupe_strategy=self._dedupe_strategy,
                progress_callback=lambda c, t: self.progress.emit(c, t),
                cancel_check=self._cancel_check,
                unresolved=unresolved,
            )
            self.logger.info("发票解析 worker 完成 files=%d", len(self._files))
            self.finished_ok.emit(result)
        except Exception as e:  # noqa: BLE001 - 任意异常转 failed 信号
            self.logger.exception("发票解析 worker 异常 files=%d", len(self._files))
            self.failed.emit(str(e))
