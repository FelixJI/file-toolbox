"""计划排布 Tab:选清单 -> 后台生成按月排布工作簿 -> 结果表格。

把项点清单(项点名称/起始日期/终止日期)生成为按月分块、标记周末、体现项点内
第几天与逐日并行数的排布表(纯 openpyxl,不依赖 Office)。
UI 布局由 generated/ui_plan_schedule_dialog.py 的 Ui_PlanScheduleDialog(setupUi)
构建,本类只做信号连接 + 业务编排(与其他 Tab 一致)。
"""

import logging
from dataclasses import replace
from datetime import date
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QThread
from PySide6.QtGui import QBrush, QCloseEvent, QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHeaderView,
    QMessageBox,
    QTableWidgetItem,
    QWidget,
)

from file_toolbox.common import settings
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.plan_schedule import (
    DEFAULT_OUTPUT_NAME,
    SUPPORTED_SUFFIXES,
    TEMPLATE_NAME,
    PlanScheduleService,
    ScheduleOptions,
    SchedulePreview,
    ScheduleResult,
)
from file_toolbox.gui.controllers.plan_schedule_controller import PlanScheduleController
from file_toolbox.gui.generated.ui_plan_schedule_dialog import Ui_PlanScheduleDialog
from file_toolbox.gui.task_lifecycle import TaskLifecycle
from file_toolbox.gui.workers.plan_schedule_worker import (
    PlanScheduleWorker,
    ScheduleInspection,
    SchedulePreviewWorker,
)

type _Request = tuple[str, str, ScheduleOptions]

_FAIL_COLOR = QColor(255, 242, 204)  # 浅黄(无效行)
# 上次输出目录的 settings key:输出框留空时默认复用,避免每次落到程序目录
_LAST_OUTDIR_KEY = "plan_schedule/last_output_dir"
_logger = logging.getLogger(__name__)


class PlanScheduleTab(QWidget):
    """计划排布 Tab。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ui = Ui_PlanScheduleDialog()
        self.ui.setupUi(self)  # type: ignore[no-untyped-call]  # generated UI code
        # .ui 无法表达整表列宽 Stretch(uic 仅支持 stretchLastSection 等属性),
        # 该显示行为等价迁移自原手写布局,留在 Tab 设置
        self.ui.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.ui.spin_year.setValue(date.today().year)
        self._svc = PlanScheduleService(history_factory=JsonHistoryStore)
        self._valid_rows = 0
        self._reviewing = False
        self._request_at_review: _Request | None = None
        self._inspection: ScheduleInspection | None = None
        self._controller = PlanScheduleController()
        # 生命周期句柄:单一事实保存当前任务与延迟关闭,只在真实 finished 释放;
        # PlanScheduleWorker 无 cancel,关闭等待只是等待(不请求取消)
        self._task = TaskLifecycle(self)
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
        """是否正等待写入线程安全退出后重试关闭。"""
        return self._task.close_pending

    def _connect(self) -> None:
        self.ui.btn_browse_input.clicked.connect(self._browse_input)
        self.ui.btn_template.clicked.connect(self._export_template)
        self.ui.btn_browse.clicked.connect(self._browse_outdir)
        self.ui.btn_preview.clicked.connect(self._preview)
        self.ui.btn_generate.clicked.connect(self._generate)
        self.ui.edit_input.returnPressed.connect(self._preview)
        self.ui.edit_outdir.returnPressed.connect(self._preview)
        self.ui.edit_input.textChanged.connect(self._on_input_changed)
        self.ui.edit_outdir.textChanged.connect(self._invalidate)
        self.ui.cmb_sheet.currentIndexChanged.connect(self._on_sheet_changed)
        self.ui.cmb_sheet.activated.connect(self._preview)
        self.ui.spin_year.valueChanged.connect(self._invalidate)
        for combo in (self.ui.cmb_cell, *self._columns):
            combo.currentIndexChanged.connect(self._invalidate)
        self.ui.chk_issues.toggled.connect(self._filter_issues)
        self.ui.table.itemSelectionChanged.connect(self._show_detail)

    # --- 输入/输出选择 ---

    def _browse_input(self) -> None:
        exts = " ".join(f"*{ext}" for ext in SUPPORTED_SUFFIXES)
        path, _ = QFileDialog.getOpenFileName(self, "选择项点清单", "", f"Excel 文件 ({exts})")
        if path:
            self.ui.edit_input.setText(path)

    def _browse_outdir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if d:
            self.ui.edit_outdir.setText(d)

    def _export_template(self) -> None:
        """导出输入清单模板(表头 + 两行示例),避免用户猜输入格式。"""
        suggested = Path(self._resolve_outdir()) / TEMPLATE_NAME
        path, _ = QFileDialog.getSaveFileName(
            self, "导出清单模板", str(suggested), "Excel 文件 (*.xlsx)"
        )
        if not path:
            return
        try:
            output = self._svc.write_template(Path(path))
        except Exception as e:  # noqa: BLE001 - 写盘失败给用户中文反馈而非崩溃
            _logger.exception("导出模板失败")
            QMessageBox.critical(self, "导出失败", f"模板写出失败:{e}")
            return
        QMessageBox.information(self, "导出完成", f"模板已写出:\n{output}")

    def _resolve_outdir(self) -> Path:
        """输出目录解析:输出框内容 > 上次输出目录(仍存在) > 清单所在目录 > 当前目录。"""
        text = self.ui.edit_outdir.text()
        if text.strip():
            return Path(text)
        last = settings.get(_LAST_OUTDIR_KEY)
        if isinstance(last, str) and last.strip() and Path(last).is_dir():
            return Path(last)
        input_text = self.ui.edit_input.text()
        if input_text.strip():
            input_dir = Path(input_text).parent
            if input_dir.is_dir():
                return input_dir
        return Path(".")

    @property
    def _columns(self) -> tuple[QComboBox, ...]:
        return self.ui.cmb_name, self.ui.cmb_start, self.ui.cmb_end

    def _options(self) -> ScheduleOptions:
        base = self._controller.build_options(
            self.ui.spin_year.value(), self.ui.cmb_cell.currentIndex()
        )
        return replace(
            base,
            sheet=self.ui.cmb_sheet.currentData(),
            name_col=self.ui.cmb_name.currentData(),
            start_col=self.ui.cmb_start.currentData(),
            end_col=self.ui.cmb_end.currentData(),
        )

    def _request(self) -> _Request:
        # 保留用户的精确拼写，包括尾部的全角空格。Path 判等会折叠部分不同的目录名。
        source = Path(self.ui.edit_input.text()).absolute()
        output = self._resolve_outdir().absolute() / DEFAULT_OUTPUT_NAME
        return str(source), str(output), self._options()

    def _set_controls(self) -> None:
        ui = self.ui
        idle = not self._task.busy
        for widget in (
            ui.edit_input,
            ui.edit_outdir,
            ui.btn_browse_input,
            ui.btn_browse,
            ui.btn_template,
            ui.btn_preview,
            ui.spin_year,
            ui.cmb_cell,
        ):
            widget.setEnabled(idle)
        for combo in (ui.cmb_sheet, *self._columns):
            combo.setEnabled(idle and combo.count() > 0)
        ui.btn_generate.setEnabled(idle and (not self._reviewing or self._inspection is not None))
        if self._reviewing:
            ui.btn_generate.setText("生成已核对的排布")

    def _clear_review(self, message: str) -> None:
        self._inspection = None
        self._request_at_review = None
        self.ui.table.setRowCount(0)
        self.ui.chk_issues.setChecked(False)
        self.ui.chk_issues.setEnabled(False)
        self.ui.chk_issues.setText("只看异常行")
        self.ui.lbl_detail.clear()
        self.ui.lbl_status.setText(message)
        self._set_controls()

    def _invalidate(self) -> None:
        if self._reviewing and isinstance(self._worker, PlanScheduleWorker):
            # 只让尚在核对来源的任务放弃生成。已经进行中的写盘仍须等到真实完成。
            self._worker.requestInterruption()
        self._clear_review("设置已变化，请重新预览。" if self._reviewing else "就绪")

    def _on_input_changed(self) -> None:
        with QSignalBlocker(self.ui.cmb_sheet):
            self.ui.cmb_sheet.clear()
        self._on_sheet_changed()

    def _on_sheet_changed(self) -> None:
        for combo in self._columns:
            with QSignalBlocker(combo):
                combo.clear()
        self._invalidate()

    def _show_choices(self, preview: SchedulePreview) -> None:
        sheets = self.ui.cmb_sheet
        with QSignalBlocker(sheets):
            sheets.clear()
            for name in preview.sheets:
                sheets.addItem(name, name)
            sheets.setCurrentIndex(sheets.findData(preview.sheet))
        for index, combo in enumerate(self._columns):
            with QSignalBlocker(combo):
                combo.clear()
                if not preview.fields:
                    continue
                field = preview.fields[index]
                for letter, title in field.choices:
                    combo.addItem(f"{letter}{preview.header_row} · {title}", letter)
                combo.setCurrentIndex(combo.findData(field.selected) if field.selected else -1)
                combo.setPlaceholderText("请选择列")

    # --- 读取与生成 ---

    def _preview(self) -> None:
        self._start(preview=True)

    def _generate(self) -> None:
        self._start(preview=False)

    def _start(self, *, preview: bool) -> None:
        if self._task.busy:
            return
        if preview:
            self._reviewing = True
            self._clear_review("请选择有效的项点清单后预览。")
        try:
            request = self._request()
        except (OSError, ValueError, RuntimeError) as exc:
            self._clear_review(f"无法确认输出目录，请手动选择后再试。{exc}")
            return
        if (
            not preview
            and self._reviewing
            and (self._inspection is None or self._request_at_review != request)
        ):
            self._clear_review("清单或设置已变化，请重新预览。")
            return
        source, target, options = request
        input_path = Path(source)
        if not self.ui.edit_input.text().strip():
            if self._reviewing:
                self._clear_review("请核对清单路径后重新预览。")
            QMessageBox.warning(self, "提示", "请先选择有效的项点清单文件")
            return
        if input_path.suffix.lower() not in SUPPORTED_SUFFIXES:
            QMessageBox.warning(
                self,
                "提示",
                f"不支持的格式 {input_path.suffix},仅支持 {'/'.join(SUPPORTED_SUFFIXES)}",
            )
            return
        worker: SchedulePreviewWorker | PlanScheduleWorker
        if preview:
            self._request_at_review = request
            worker = SchedulePreviewWorker(
                self._svc, input_path, Path(target), options, parent=self
            )
            worker.finished_ok.connect(self._on_review)
            worker.failed.connect(self._on_review_failed)
        else:
            worker = PlanScheduleWorker(
                self._svc, input_path, Path(target), options, parent=self, expected=self._inspection
            )
            worker.progress.connect(self._on_progress)
            worker.finished_ok.connect(self._on_generate_ok)
            worker.failed.connect(self._on_generate_failed)
        worker.finished.connect(self._on_worker_finished)
        self._task.track(worker, "预览排布清单" if preview else "生成计划排布")
        self._set_controls()
        self.ui.lbl_status.setText("正在读取清单…" if preview else "生成中…")
        worker.start()

    def _on_review(self, inspection: ScheduleInspection) -> None:
        if not self._task.accepts(self.sender()):
            return
        try:
            request = self._request()
        except (OSError, ValueError, RuntimeError) as exc:
            self._on_review_failed(f"无法确认输出目录，请手动选择后重新预览。{exc}")
            return
        if self._request_at_review != request:
            self._on_review_failed("设置已变化，请重新预览。")
            return
        plan = inspection.preview
        self._show_choices(plan)
        self._populate_table(plan)
        valid = bool(plan.items) and not plan.error_message
        if valid:
            self._inspection = inspection
            # 首次读取会把默认工作表及唯一列填入控件，后续按显示的选择重新核实。
            self._request_at_review = request[0], request[1], self._options()
        # 用户输入相对目录时沿用其写法，后台仍按请求时的绝对目录核对。
        directory = self.ui.edit_outdir.text()
        output = (
            Path(directory) / inspection.output.name if directory.strip() else inspection.output
        )
        summary = self._controller.summarize_preview(plan, output, inspection.peak)
        self.ui.lbl_status.setText(summary)
        self._task.report_result(self.sender(), summary, success=valid, partial=bool(plan.invalid))

    def _on_review_failed(self, msg: str) -> None:
        if not self._task.accepts(self.sender()):
            return
        self._clear_review(f"未能预览清单。{msg}")
        self._task.report_result(self.sender(), msg, success=False)

    def _on_progress(self, current: int, total: int, msg: str) -> None:
        if not self._task.accepts(self.sender()):
            return
        self._task.report_progress(self.sender(), current, total, msg)
        self.ui.lbl_status.setText(self._controller.format_progress(current, total, msg))

    def _on_generate_ok(self, result: ScheduleResult) -> None:
        if not self._task.accepts(self.sender()):
            return
        self._populate_table(result)
        summary = self._controller.summarize(result)
        self._task.report_result(
            self.sender(),
            summary,
            success=result.success,
            partial=bool(result.invalid),
        )
        if result.warning_message:
            self._task.report_warning(self.sender(), result.warning_message)
        self.ui.lbl_status.setText(summary)
        if result.success:
            assert result.output is not None
            try:
                settings.set(_LAST_OUTDIR_KEY, str(result.output.parent))
            except Exception as exc:
                warning = f"输出已生成，但未能记住输出目录。{exc}"
                self._task.report_warning(self.sender(), warning)
                summary += "\n" + warning
                self.ui.lbl_status.setText(summary)
            if not self._task.close_pending:
                QMessageBox.information(self, "生成完成", summary)
        elif not self._task.close_pending:
            QMessageBox.warning(self, "未生成输出", summary + "\n\n输入清单未被修改。")

    def _on_generate_failed(self, msg: str) -> None:
        if not self._task.accepts(self.sender()):
            return
        self._task.report_result(self.sender(), msg, success=False)
        if self._reviewing:
            self._clear_review(f"未生成，请重新预览。{msg}")
        else:
            self.ui.lbl_status.setText("生成失败")
        if not self._task.close_pending:
            QMessageBox.critical(self, "生成失败", msg)

    def _populate_table(self, result: ScheduleResult | SchedulePreview) -> None:
        """预览和交付共用源行号，完整的错误可在表格下方选中复制。"""
        table = self.ui.table
        table.clearSelection()
        self.ui.lbl_detail.clear()
        rows = self._controller.result_rows(result)
        table.setRowCount(len(rows))
        for r, (values, failed) in enumerate(rows):
            source = result.invalid[r - len(result.items)] if failed else result.items[r]
            table.setVerticalHeaderItem(r, QTableWidgetItem(f"第{source.row}行"))
            for c, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if failed:
                    item.setBackground(QBrush(_FAIL_COLOR))
                table.setItem(r, c, item)
        self._valid_rows = len(result.items)
        self.ui.chk_issues.setEnabled(bool(result.invalid))
        self.ui.chk_issues.setText(f"只看异常行（{len(result.invalid)}）")
        if not result.invalid:
            self.ui.chk_issues.setChecked(False)
        self._filter_issues()

    def _filter_issues(self) -> None:
        table = self.ui.table
        table.clearSelection()
        for row in range(table.rowCount()):
            table.setRowHidden(row, self.ui.chk_issues.isChecked() and row < self._valid_rows)
        self.ui.lbl_detail.clear()

    def _show_detail(self) -> None:
        table = self.ui.table
        row = table.currentRow()
        header = table.verticalHeaderItem(row)
        status = table.item(row, 4)
        if header is None or status is None or not table.selectedItems():
            self.ui.lbl_detail.clear()
            return
        name = table.item(row, 0)
        detail = status.text()
        if name is not None and name.text() != header.text():
            detail = f"{name.text()} · {detail}"
        self.ui.lbl_detail.setText(f"{header.text()} · {detail}")

    def _on_worker_finished(self) -> None:
        """只在真实 finished 后释放线程,并恢复按钮;延迟关闭由 TaskLifecycle 续接。"""
        if not self._task.finish(self.sender()):
            return
        self._set_controls()

    def closeEvent(self, event: QCloseEvent) -> None:
        """同步生成不可由 quit 中断;保留窗口直到实际写盘线程退出。"""
        if self._task.defer_close(event):
            self.ui.lbl_status.setText("正在等待当前任务完成，随后自动关闭…")
            return
        super().closeEvent(event)
