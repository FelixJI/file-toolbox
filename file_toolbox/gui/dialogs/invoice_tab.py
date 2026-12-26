"""发票识别 Tab:选文件 -> 解析 -> 表格预览 -> 导出。

标色:重复行黄底,待核对或失败行橙底,PDF 弱解析行灰底。嵌入主窗口作为第 5 个 Tab。
UI 布局由 generated/ui_invoice_dialog.py 的 Ui_InvoiceDialog(setupUi) 构建,
本类只做信号连接 + 业务编排(与其他 Tab 一致)。
"""

import logging
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QThread
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPushButton, QWidget

from file_toolbox.common import settings
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.operation_errors import OperationResultError
from file_toolbox.core.invoice.dedupe import MARK
from file_toolbox.core.invoice.service import InvoiceService
from file_toolbox.core.invoice.types import ParseResult
from file_toolbox.gui.batch_mixin import FileImportMixin
from file_toolbox.gui.controllers.invoice_controller import InvoiceController
from file_toolbox.gui.file_models import table_model
from file_toolbox.gui.generated.ui_invoice_dialog import Ui_InvoiceDialog
from file_toolbox.gui.report_directory import report_directory, show_directory_hint
from file_toolbox.gui.task_lifecycle import TaskLifecycle, cancellation_observed
from file_toolbox.gui.workers.file_scan_worker import FileScanWorker, ScannedFile, SourceWorker
from file_toolbox.gui.workers.invoice_worker import InvoiceParseWorker

_DUP_COLOR = QColor(255, 242, 204)  # 浅黄(明确重复)
_REVIEW_COLOR = QColor(252, 228, 214)  # 浅橙(待核对:缺票号或同号字段冲突)
_PDF_COLOR = QColor(230, 230, 230)  # 浅灰(PDF 弱解析)
_INVOICE_EXTS = (".zip", ".xml", ".ofd", ".pdf")
# 上次导出目录的 settings key:输出框留空时默认复用,避免每次落到程序目录
_LAST_OUTDIR_KEY = "invoice/last_output_dir"
_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ParseBatch:
    file_count: int
    dedupe_strategy: str


class InvoiceTab(QWidget, FileImportMixin):
    """发票识别 Tab。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 生命周期句柄:单一事实保存当前任务,只在真实 finished(task.finish)释放
        self._task = TaskLifecycle(self)
        self.ui = Ui_InvoiceDialog()
        self.ui.setupUi(self)
        # history_store 先于 svc 创建并注入:CLI 与 GUI 共用同一记录路径(记录下沉 service)
        self._history = JsonHistoryStore()
        self._svc = InvoiceService(history_store=self._history)
        self._controller = InvoiceController()
        self._result: ParseResult | None = None
        self._result_batch: _ParseBatch | None = None
        self._active_parse: _ParseBatch | None = None
        self._parsed_files = 0
        self._files: list[Path] = []
        self._scanned_rows: set[int] = set()
        self._init_import(self._files, self.ui.list_files, resolved=True, check_files=True)
        self._scan_cancel = QPushButton("取消扫描", self)
        layout = self.layout()
        assert layout is not None
        layout.addWidget(self._scan_cancel)
        self._scan_cancel.hide()
        self._scan_cancel.clicked.connect(self._cancel_import)
        self._connect()

    # 兼容旧 _parse_worker 字段:读写均转发 TaskLifecycle;只有真实
    # finished(task.finish 精确身份校验)才清空,结果信号不提前释放引用。
    @property
    def _parse_worker(self) -> QThread | None:
        return self._task.worker

    @_parse_worker.setter
    def _parse_worker(self, value: QThread | None) -> None:
        self._task.worker = value

    def _connect(self) -> None:
        self.ui.btn_add_files.clicked.connect(self._add_files)
        self.ui.btn_add_folder.clicked.connect(self._add_folder)
        self.ui.btn_clear.clicked.connect(self._clear)
        self.ui.btn_browse.clicked.connect(self._browse_outdir)
        show_directory_hint(self.ui.edit_outdir, self.ui.btn_check_dir)
        self.ui.btn_check_dir.clicked.connect(lambda: self._resolve_outdir(review=True))
        self.ui.btn_parse.clicked.connect(self._parse)
        self.ui.btn_export.clicked.connect(self._export)

    # --- 文件管理 ---
    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择发票文件", "", "发票文件 (*.zip *.xml *.ofd *.pdf)"
        )
        if paths:
            # 显式选择原本不滤后缀、不查存在、不去重；仅移入同一批次队列。
            self._queue_import([Path(p) for p in paths], lambda p: True, unchecked=True)

    def _is_source(self, path: Path) -> bool:
        return path.suffix.lower() in _INVOICE_EXTS

    def _add_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择文件夹")
        if not d:
            return
        recursive = (
            QMessageBox.question(
                self,
                "选择模式",
                "是否包含子文件夹中的发票文件？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            == QMessageBox.StandardButton.Yes
        )
        self._queue_import([], self._is_source, Path(d), recursive)

    def _import_updated(self, batch: list[ScannedFile]) -> None:
        # 同一路径可以由手选和文件夹先后加入，不能按路径本身记录加入方式。
        worker = self._task.worker
        if isinstance(worker, FileScanWorker) and worker.folder is not None:
            self._scanned_rows.update(range(len(self._files) - len(batch), len(self._files)))
        super()._import_updated(batch)

    def _import_status(self, text: str) -> None:
        if self._result_batch is not None:
            count = self._result_batch.file_count
            text += f"。表格和导出仍按上次解析的 {count} 个文件，请重新解析以更新。"
        self.ui.lbl_status.setText(text)

    def _import_busy(self, busy: bool) -> None:
        self._scan_cancel.setVisible(busy)

    def _clear(self) -> None:
        self._scanned_rows.clear()
        self._invalidate_import()
        table_model(self.ui.table).replace_rows([])
        self._result = None
        self._result_batch = None
        self.ui.btn_export.setEnabled(False)
        self.ui.lbl_status.setText("就绪")

    def _browse_outdir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if d:
            self.ui.edit_outdir.setText(d)

    def _dedupe_strategy(self) -> str:
        return self._controller.dedupe_strategy(self.ui.cmb_dedupe.currentIndex())

    def _format(self) -> str:
        return self._controller.format(self.ui.rb_json.isChecked(), self.ui.rb_both.isChecked())

    # --- 解析 ---
    def _parse(self) -> None:
        if not self._files:
            QMessageBox.warning(self, "提示", "请先添加发票文件")
            return
        # 避免重复启动(重复点击不泄漏多个 worker):任务尚未在真实 finished 中释放
        # (或正在延迟关闭)时一律拒绝,不以 isRunning() 为准
        if self._task.busy:
            return
        files = list(self._files)
        batch = self._active_parse = _ParseBatch(len(files), self._dedupe_strategy())
        self._parsed_files = 0
        worker = InvoiceParseWorker(self._svc, files, batch.dedupe_strategy, parent=self)
        worker.scanned_rows = self._scanned_rows.copy()
        worker.progress.connect(self._on_parse_progress)
        worker.finished_ok.connect(self._on_parse_ok)
        worker.failed.connect(self._on_parse_failed)
        worker.finished.connect(self._on_worker_finished)
        self._business_generation = self._import_generation
        self._task.track(worker, "解析发票")
        # 解析期间禁用相关按钮
        self.ui.btn_parse.setEnabled(False)
        self.ui.btn_export.setEnabled(False)
        self.ui.lbl_status.setText("解析中…")
        worker.start()

    def _on_parse_progress(self, current: int, total: int) -> None:
        self._task.report_progress(self.sender(), current, total, "解析文件")
        if not self._accept_business_result():
            return
        self._parsed_files = current
        self.ui.lbl_status.setText(f"解析中… {current}/{total}")

    def _on_parse_ok(self, result: ParseResult) -> None:
        """结果与解析批次一同冻结；导出不能读取后续选择或去重设置。"""
        if not self._task.accepts(self.sender()):
            return
        dup = sum(1 for i in result.invoices if i.is_duplicate)
        pending = len(result.pending)
        summary = self._controller.format_status(
            len(result.invoices), dup, len(result.duplicates), len(result.failed), pending
        )
        cancelled = cancellation_observed(self.sender())
        self._task.report_result(
            self.sender(),
            summary,
            success=bool(result.invoices),
            partial=bool(result.failed) or pending > 0,
            cancelled=cancelled,
        )
        if not self._accept_business_result():
            return
        batch = self._active_parse or _ParseBatch(len(self._files), self._dedupe_strategy())
        worker = self.sender()
        if isinstance(worker, SourceWorker) and worker.rejoined is not None:
            batch = replace(batch, file_count=len(worker.rejoined.kept))
            summary += self._sync_rechecked_sources()
            if isinstance(worker, InvoiceParseWorker):
                self._scanned_rows = worker.scanned_rows.copy()
        self._result_batch = replace(batch, file_count=self._parsed_files) if cancelled else batch
        self._result = result
        self._populate_table()
        self.ui.btn_export.setEnabled(bool(result.invoices))
        self.ui.lbl_status.setText(f"已取消；{summary}" if cancelled else summary)
        if result.pending and not self._task.close_pending:
            action = (
                "仅标记模式会把待核对票据保留在汇总内。"
                if batch.dedupe_strategy == MARK
                else "去重模式下，待核对票据不计入汇总。"
            )
            QMessageBox.warning(
                self, "待核对", f"{action}\n{self._controller.pending_notice(result.pending)}"
            )

    def _on_parse_failed(self, msg: str) -> None:
        self._task.report_result(self.sender(), msg, success=False)
        if not self._accept_business_result():
            return
        # 解析失败:按已有结果重置 btn_export(若曾解析成功则保留可导出状态)
        self.ui.btn_export.setEnabled(self._result is not None and bool(self._result.invoices))
        self.ui.lbl_status.setText("解析失败")
        if not self._task.close_pending:
            QMessageBox.warning(self, "解析失败", msg)

    def _on_worker_finished(self) -> None:
        """真实 finished 后释放线程并恢复启动按钮;延迟关闭由 TaskLifecycle 续接。"""
        if not self._task.finish(self.sender()):
            return
        self._active_parse = None
        self.ui.btn_parse.setEnabled(True)

        self._resume_import()

    def closeEvent(self, event: QCloseEvent) -> None:
        """任务未结束时延迟关闭:协作取消后等真实 finished 异步重关。

        InvoiceParseWorker 是无事件循环的 QThread(quit() 无效),仅靠协作式 cancel()
        在文件间停止。旧实现在这里同步 cancel + wait(3000) 后假定线程结束——等待
        冻结关闭,且 wait 超时后清理仍可能撞上仍在运行的线程(持有 self 为 parent,
        进程退出可能崩溃/泄漏)。现在引用释放/重新关闭全部由 TaskLifecycle 在
        真实 finished 消费时完成。
        """
        if self._task.defer_close(event):
            self.ui.lbl_status.setText("正在等待解析安全结束,完成后自动关闭…")
            return
        super().closeEvent(event)

    def _populate_table(self) -> None:
        assert self._result is not None
        result = self._result
        # mark 下待核对仍在 invoices 内;dedupe 下不在,补列在汇总行之后,不重复计入
        listed = {id(inv) for inv in result.invoices}
        rows: list[tuple[list[str], QColor | None]] = []
        for inv in [*result.invoices, *(p for p in result.pending if id(p) not in listed)]:
            color: QColor | None
            if inv.review_reason:
                color, status = _REVIEW_COLOR, "待核对"
            elif inv.is_duplicate:
                color, status = _DUP_COLOR, "重复"
            else:
                color, status = (_PDF_COLOR if inv.parse_method == "pdf" else None), ""
            rows.append(
                (
                    [
                        inv.invoice_number,
                        inv.invoice_type,
                        inv.issue_date,
                        inv.seller_name,
                        inv.buyer_name,
                        inv.amount_with_tax,
                        inv.source_file,
                        inv.parse_method,
                        status,
                        inv.review_reason,
                    ],
                    color,
                )
            )
        for failure in result.failed:
            row = ["", "", "", "", "", "", failure.file, "", "失败", failure.reason]
            rows.append((row, _REVIEW_COLOR))
        table_model(self.ui.table).replace_rows(rows)

    # --- 导出 ---
    def _resolve_outdir(self, *, review: bool = False) -> Path | None:
        return report_directory(
            self, self.ui.edit_outdir.text(), _LAST_OUTDIR_KEY, self._files, review=review
        )

    def _export(self) -> None:
        result, batch = self._result, self._result_batch
        if not result or not result.invoices or batch is None:
            QMessageBox.warning(self, "提示", "无数据可导出")
            return
        try:
            outdir_path = self._resolve_outdir()
            if outdir_path is None:
                return
            outdir_path = outdir_path.absolute()
            written = self._svc.export(
                result,
                outdir_path / "发票结果.xlsx",
                fmt=self._format(),
                dedupe_strategy=batch.dedupe_strategy,
                file_count=batch.file_count,
                invoice_count=len(result.invoices),
            )
        except OperationResultError as error:
            if error.result:
                paths = "\n".join(str(p) for p in error.result)
                QMessageBox.warning(self, "导出提醒", f"已导出：\n{paths}\n\n{error}")
            else:
                QMessageBox.critical(self, "导出失败", str(error))
            return
        except Exception as error:
            _logger.exception("发票导出失败 format=%s", self._format())
            QMessageBox.critical(self, "导出失败", str(error))
            return
        summary = "已导出：\n" + "\n".join(str(w) for w in written)
        pending = len(result.pending)
        if pending:
            scope = "仍在汇总内" if batch.dedupe_strategy == MARK else "未计入汇总"
            summary += f"\n\n另有 {pending} 条待核对，{scope}。请按待核对清单检查原件。"
        try:
            settings.set(_LAST_OUTDIR_KEY, str(outdir_path))
        except Exception as error:
            _logger.warning("发票导出目录偏好保存失败: %s", error)
            QMessageBox.warning(self, "导出提醒", f"{summary}\n\n无法记住导出目录：{error}")
            return
        QMessageBox.information(self, "导出提醒" if pending else "完成", summary)
