"""PDF 排序 Tab:选文件 -> 后台按文字层排序 -> 结果表格。

按用户给定的正则匹配每页文字(日期/流水号等)作为排序键,重排页面写出新 PDF。
UI 布局由 generated/ui_pdf_sort_dialog.py 的 Ui_PdfSortDialog(setupUi)构建,
本类只做信号连接 + 业务编排(与其他 Tab 一致)。
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPushButton, QWidget

from file_toolbox.common import settings
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.pdf_sort import (
    SORTED_MARKER,
    SUPPORTED_SUFFIXES,
    FailedFile,
    FilePlan,
    PdfSortService,
    SortOptions,
    SortResult,
    compile_pattern,
)
from file_toolbox.core.pdf_sort.types import PdfFileVersion
from file_toolbox.gui.batch_mixin import FileImportMixin
from file_toolbox.gui.controllers.pdf_sort_controller import PdfSortController
from file_toolbox.gui.file_models import table_model
from file_toolbox.gui.generated.ui_pdf_sort_dialog import Ui_PdfSortDialog
from file_toolbox.gui.report_directory import report_directory, show_directory_hint
from file_toolbox.gui.task_lifecycle import TaskLifecycle
from file_toolbox.gui.workers.pdf_sort_worker import PdfSortPreviewWorker, PdfSortWorker

_FAIL_COLOR = QColor(255, 242, 204)  # 浅黄(失败行)
# 上次输出目录的 settings key:输出框留空时默认复用,避免每次落到程序目录
_LAST_OUTDIR_KEY = "pdf_sort/last_output_dir"
_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _PreviewInput:
    revision: int
    files: tuple[Path, ...]
    versions: tuple[PdfFileVersion | None, ...]
    options: SortOptions

    def known_versions(self) -> PathMap[PdfFileVersion]:
        return PathMap(
            (path, version)
            for path, version in zip(self.files, self.versions, strict=True)
            if version is not None
        )


@dataclass(frozen=True, slots=True)
class _ApprovedPreview:
    inputs: _PreviewInput
    plans: PathMap[FilePlan]


class PdfSortTab(QWidget, FileImportMixin):
    """PDF 排序 Tab。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 生命周期句柄:单一事实保存当前任务与延迟关闭,只在真实 finished 释放
        self._task = TaskLifecycle(self)
        self.ui = Ui_PdfSortDialog()
        self.ui.setupUi(self)
        # history_store 先于 svc 创建并注入:CLI 与 GUI 共用同一记录路径(记录下沉 service)
        self._history = JsonHistoryStore()
        self._svc = PdfSortService(history_store=self._history)
        self._controller = PdfSortController()
        self._files: list[Path] = []
        self.handoff_revision = 0
        self._handoff_batch: object | None = None
        self._preview_displayed = False
        self._preview_request: _PreviewInput | None = None
        self._approved_preview: _ApprovedPreview | None = None
        self._init_import(
            self._files, self.ui.list_files, resolved=True, check_files=True, recheck_existing=True
        )
        self._scan_cancel = QPushButton("取消扫描", self)
        layout = self.layout()
        assert layout is not None
        layout.addWidget(self._scan_cancel)
        self._scan_cancel.hide()
        self._scan_cancel.clicked.connect(self._cancel_import)
        self._connect()

    # 兼容旧 _worker 字段:读写均转发 TaskLifecycle;只有真实
    # finished(task.finish 精确身份校验)才清空,结果信号不提前释放引用。
    @property
    def _worker(self) -> QThread | None:
        return self._task.worker

    @_worker.setter
    def _worker(self, value: QThread | None) -> None:
        self._task.worker = value

    @property
    def close_pending(self) -> bool:
        """是否正等待排序 worker 安全退出后重试关闭。"""
        return self._task.close_pending

    def _connect(self) -> None:
        self.ui.btn_add_files.clicked.connect(self._add_files)
        self.ui.btn_add_folder.clicked.connect(self._add_folder)
        self.ui.btn_clear.clicked.connect(self._clear)
        self.ui.btn_browse.clicked.connect(self._browse_outdir)
        show_directory_hint(self.ui.edit_outdir, self.ui.btn_check_dir)
        self.ui.btn_check_dir.clicked.connect(lambda: self._resolve_outdir(review=True))
        self.ui.btn_sort.clicked.connect(self._sort)
        self.ui.btn_preview.clicked.connect(self._preview)
        self.ui.edit_pattern.textChanged.connect(self._preview_input_changed)
        self.ui.cmb_order.currentIndexChanged.connect(self._preview_input_changed)
        self.ui.cmb_unmatched.currentIndexChanged.connect(self._preview_input_changed)
        self.ui.edit_outdir.textChanged.connect(self._preview_input_changed)
        self._file_model.rowsInserted.connect(self._preview_input_changed)
        self._file_model.modelReset.connect(self._preview_input_changed)

    # --- 生成 PDF 交接 ---

    def handoff_block_reason(self) -> str | None:
        if self._task.busy or self._import_pending:
            return "PDF 排序页正忙，请等当前任务结束后重试。"
        if not self.isEnabled():
            return "PDF 排序页当前不可用。"
        return None

    @property
    def _requires_preview(self) -> bool:
        return self._handoff_batch is not None

    def handoff_needs_confirmation(self, path: Path, batch: object) -> bool:
        return bool(self._files) and not self._same_handoff(path, batch)

    def _same_handoff(self, path: Path, batch: object) -> bool:
        return (
            self._handoff_batch is batch
            and len(self._files) == 1
            and self._files[0].parts == path.parts
        )

    def accept_handoff(self, path: Path, batch: object) -> None:
        """提交已由主窗口复核的输入；不扫描、不预览、不执行。"""
        if self._same_handoff(path, batch):
            return  # 同一输入重复打开，保留已完成的预览或结果。
        if not self._is_source(path):
            raise ValueError("选中的输出不是 PDF 排序支持的输入文件。")
        self._handoff_batch = batch
        self._import_generation += 1
        self._file_metadata.clear()
        self._reset_import_errors()
        self._file_model.replace_paths([path])
        table_model(self.ui.table).replace_rows([])
        self.ui.lbl_status.setText("已填入 1 个 PDF，请先预览再排序。")

    # --- 文件管理 ---

    def _is_source(self, path: Path) -> bool:
        """受支持的源文件:后缀匹配且非 Office/阅读器临时文件(~$ 开头)。"""
        return path.suffix.lower() in SUPPORTED_SUFFIXES and not path.name.startswith("~$")

    def _add_paths(self, paths: list[Path]) -> None:
        self._queue_import(paths, self._is_source)

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择 PDF 文件", "", "PDF 文件 (*.pdf)")
        self._add_paths([Path(p) for p in paths])

    def _add_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择文件夹")
        if not d:
            return
        recursive = (
            QMessageBox.question(
                self,
                "选择模式",
                "是否包含子文件夹中的 PDF 文件？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            == QMessageBox.StandardButton.Yes
        )
        self._queue_import([], self._is_source, Path(d), recursive)

    def _import_status(self, text: str) -> None:
        self.ui.lbl_status.setText(text)

    def _import_busy(self, busy: bool) -> None:
        self._scan_cancel.setVisible(busy)
        self._sync_sort_actions()

    def _clear(self) -> None:
        self._handoff_batch = None
        self._invalidate_import()
        table_model(self.ui.table).replace_rows([])
        self.ui.lbl_status.setText("就绪")

    def _browse_outdir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if d:
            self.ui.edit_outdir.setText(d)

    def _options(self) -> SortOptions:
        return self._controller.build_options(
            self.ui.edit_pattern.text().strip(),
            self.ui.cmb_order.currentIndex(),
            self.ui.cmb_unmatched.currentIndex(),
        )

    # --- 只读预览 ---

    def _preview_input(self) -> _PreviewInput:
        files = tuple(self._files)
        return _PreviewInput(
            self.handoff_revision,
            files,
            tuple(PdfFileVersion.read(path) for path in files),
            self._options(),
        )

    def _preview_input_changed(self) -> None:
        self.handoff_revision += 1
        self._approved_preview = None
        had_preview = self._preview_displayed
        if had_preview:
            self._preview_displayed = False
            table_model(self.ui.table).replace_rows([])
        if (had_preview or self._requires_preview) and not self._task.busy:
            self.ui.lbl_status.setText("输入或选项已变更，请重新预览。")
        self._sync_sort_actions()

    def _sync_sort_actions(self) -> None:
        idle = not self._task.busy
        self.ui.btn_preview.setEnabled(idle)
        self.ui.btn_sort.setEnabled(
            idle and (not self._requires_preview or self._approved_preview is not None)
        )

    def _preview(self) -> None:
        if not self.isEnabled() or self._task.busy or not self._validate_options():
            return
        self._preview_input_changed()
        self._preview_request = request = self._preview_input()
        table_model(self.ui.table).replace_rows([])
        worker = PdfSortPreviewWorker(
            self._svc, list(request.files), request.options, request.known_versions(), self
        )
        worker.progress.connect(self._on_progress)
        worker.finished_ok.connect(self._on_preview_ok)
        worker.failed.connect(self._on_preview_failed)
        worker.finished.connect(self._on_worker_finished)
        self._business_generation = self._import_generation
        self._task.track(worker, "预览 PDF 排序")
        self._sync_sort_actions()
        self.ui.lbl_status.setText("正在读取文字层并预览…")
        worker.start()

    def _on_preview_ok(self, plans: list[FilePlan], failed: list[FailedFile]) -> None:
        sender = self.sender()
        request = self._preview_request
        if request is None or not self._task.accepts(sender):
            return
        if not self._accept_business_result() or request != self._preview_input():
            self._task.report_result(sender, "输入或选项已变更，未使用本次预览。", success=False)
            if not self._task.closing and self._business_generation == self._import_generation:
                self.ui.lbl_status.setText("输入或选项已变更，请重新预览。")
            return
        notice = self._sync_rechecked_sources()
        if notice:
            # 模型重置推进了交接版本。保留读取前的文件版本，不借用后来换入的文件。
            versions = request.known_versions()
            request = _PreviewInput(
                self.handoff_revision,
                tuple(self._files),
                tuple(versions.get(path) for path in self._files),
                request.options,
            )
        usable = sum(plan.order is not None for plan in plans)
        summary = f"预览：{usable}/{len(request.files)} 个 PDF 可排序，未写文件。" + notice
        self._task.report_result(
            sender, summary, success=usable > 0, partial=usable < len(request.files)
        )
        if self._task.closing:
            return
        rows: list[tuple[list[str], QColor | None]] = []
        for plan in plans:
            for page in plan.pages:
                new_pos = str(page.new_index + 1) if page.new_index >= 0 else "-"
                status = plan.note or ("已匹配" if page.matched else "未匹配")
                rows.append(
                    ([plan.file, str(page.page + 1), new_pos, page.key or "—", status], None)
                )
            if not plan.pages and plan.note:
                rows.append(([plan.file, "", "", "", plan.note], _FAIL_COLOR))
        rows.extend(([item.file, "", "", "", f"失败:{item.error}"], _FAIL_COLOR) for item in failed)
        table_model(self.ui.table).replace_rows(rows)
        self._preview_displayed = True
        if not failed and usable == len(plans) == len(request.files):
            # 无失败时 plan_pages 与输入同序；用完整路径区分同名文件。
            self._approved_preview = _ApprovedPreview(
                request, PathMap(zip(request.files, plans, strict=True))
            )
        self.ui.lbl_status.setText(summary)

    def _on_preview_failed(self, message: str) -> None:
        self._task.report_result(self.sender(), message, success=False)
        if self._accept_business_result() and not self._task.closing:
            self.ui.lbl_status.setText(f"预览失败：{message}")

    # --- 排序 ---

    def _resolve_outdir(self, *, review: bool = False) -> Path | None:
        return report_directory(
            self, self.ui.edit_outdir.text(), _LAST_OUTDIR_KEY, self._files, review=review
        )

    def _validate_options(self) -> bool:
        if not self._files:
            QMessageBox.warning(self, "提示", "请先添加 PDF 文件")
            return False
        pattern = self.ui.edit_pattern.text().strip()
        if not pattern:
            QMessageBox.warning(self, "提示", "请先填写匹配格式(正则表达式)")
            return False
        try:
            compile_pattern(pattern)
        except ValueError as e:
            QMessageBox.warning(self, "匹配格式无效", str(e))
            return False
        return True

    def _sort(self) -> None:
        # 排队的 finished 尚未消费时同样不能开下一轮。
        if not self.isEnabled() or self._task.busy or not self._validate_options():
            return
        if self._requires_preview:
            if self._approved_preview is None:
                self.ui.lbl_status.setText("请先预览并确认所有输入均有可匹配的排序文字。")
                return
            if self._approved_preview.inputs != self._preview_input():
                self._preview_input_changed()
                self.ui.lbl_status.setText("输入文件已变更，请重新预览。")
                return
        outdir = self._resolve_outdir()
        if outdir is None:
            return
        outdir = outdir.absolute()
        # 单文件:输出文件;多文件:输出目录(命名策略由 service 决定)
        if len(self._files) == 1:
            output: Path | None = outdir / f"{self._files[0].stem}{SORTED_MARKER}.pdf"
        else:
            output = outdir
        if self._requires_preview and self._approved_preview is not None:
            worker = PdfSortWorker(
                self._svc,
                list(self._files),
                output,
                self._options(),
                parent=self,
                expected_versions=self._approved_preview.inputs.known_versions(),
                approved_plans=self._approved_preview.plans,
            )
        else:
            worker = PdfSortWorker(
                self._svc, list(self._files), output, self._options(), parent=self
            )
        worker.progress.connect(self._on_progress)
        worker.finished_ok.connect(self._on_sort_ok)
        worker.failed.connect(self._on_sort_failed)
        worker.warning.connect(self._on_history_warning)
        worker.finished.connect(self._on_worker_finished)
        self._business_generation = self._import_generation
        self._preview_input_changed()  # 消费预览；交接输入再次执行前需重新预览。
        self._task.track(worker, "排序 PDF")
        self._sync_sort_actions()
        self.ui.lbl_status.setText("排序中…")
        worker.start()

    def _on_progress(self, current: int, total: int, msg: str) -> None:
        self._task.report_progress(self.sender(), current, total, msg)
        if not self._accept_business_result():
            return
        self.ui.lbl_status.setText(self._controller.format_progress(current, total, msg))

    def _on_sort_ok(self, result: SortResult) -> None:
        if not self._task.accepts(self.sender()):
            return
        summary = self._controller.summarize(result) + self._sync_rechecked_sources()
        self._task.report_result(
            self.sender(),
            summary,
            success=result.success,
            partial=bool(result.failed),
            cancelled=result.cancelled,
        )
        if not self._accept_business_result():
            return
        self._populate_table(result)
        self.ui.lbl_status.setText(summary)
        outputs = [Path(f.output) for f in result.sorted_files if f.output is not None]
        preference_warning = ""
        if outputs:
            try:
                settings.set(_LAST_OUTDIR_KEY, str(outputs[0].parent.absolute()))
            except Exception as error:
                _logger.warning("PDF 排序输出目录偏好保存失败: %s", error)
                preference_warning = f"输出文件已保留,但未能记住上次输出目录: {error}"
                self._task.report_warning(self.sender(), preference_warning)
        if self._task.close_pending:
            return
        if result.cancelled:
            details = "\n".join(str(path) for path in outputs)
            QMessageBox.warning(
                self, "排序已取消", summary + "\n" + details + "\n源文件均未被修改。"
            )
        elif result.success:
            directory = f"\n\n输出目录\n“{outputs[0].parent.absolute()}”" if outputs else ""
            QMessageBox.information(self, "排序完成", summary + directory)
        else:
            QMessageBox.warning(self, "未生成输出", summary + "\n\n源文件均未被修改。")

        if preference_warning and not self._task.close_pending:
            QMessageBox.warning(self, "偏好保存失败", preference_warning)

    def _on_history_warning(self, msg: str) -> None:
        self._task.report_warning(self.sender(), msg)
        if self._accept_business_result() and not self._task.close_pending:
            QMessageBox.warning(self, "历史保存失败", msg)

    def _on_sort_failed(self, msg: str) -> None:
        self._task.report_result(self.sender(), msg, success=False)
        if not self._accept_business_result():
            return
        self.ui.lbl_status.setText("排序失败")
        if not self._task.close_pending:
            QMessageBox.critical(self, "排序失败", msg)

    def _populate_table(self, result: SortResult) -> None:
        """结果表格:每个已处理文件每页一行(原页->新页+排序文字),失败文件浅黄行。"""
        rows: list[tuple[list[str], bool]] = []
        for f in result.sorted_files:
            prefix = "" if f.output is not None else "顺序未变,"
            for p in f.pages:
                new_pos = str(p.new_index + 1) if p.new_index >= 0 else "-"
                status = prefix + ("已排序" if p.matched else "未匹配")
                rows.append(
                    ([f.file, str(p.page + 1), new_pos, p.key if p.matched else "—", status], False)
                )
        rows += [([f.file, "", "", "", f"失败:{f.error}"], True) for f in result.failed]
        table_model(self.ui.table).replace_rows(
            [(values, _FAIL_COLOR if failed else None) for values, failed in rows]
        )

    def _on_worker_finished(self) -> None:
        """结果不释放线程;只消费当前 worker 的真实 finished,恢复按钮/续接关闭。"""
        if not self._task.finish(self.sender()):
            return
        self._preview_request = None
        self._sync_sort_actions()
        self._resume_import()

    def closeEvent(self, event: QCloseEvent) -> None:
        """协作取消后异步等待 finished,保留窗口及正在写入的线程。"""
        if self._task.defer_close(event):
            self.ui.lbl_status.setText("正在等待排序安全结束,完成后自动关闭…")
            return
        super().closeEvent(event)
