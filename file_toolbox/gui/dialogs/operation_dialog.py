"""共享文件入口和有序规则编辑。Qt 移动行后同步规则，预览与执行都读取同一份列表。"""

from bisect import bisect_right
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QModelIndex
from PySide6.QtGui import QResizeEvent, QShowEvent
from PySide6.QtWidgets import QAbstractItemView, QDialog, QListWidgetItem, QMessageBox

from file_toolbox.gui.batch_mixin import BatchDialogMixin
from file_toolbox.gui.controllers.operation_params import OperationParamCollector
from file_toolbox.gui.dialogs.qt_prompter import QInputDialogPrompter
from file_toolbox.gui.file_models import table_model
from file_toolbox.gui.operation_workspace import OperationWorkspace
from file_toolbox.gui.workers.file_scan_worker import FileScanWorker

type _Inputs = tuple[list[Path], list[dict[str, object]]]


class OperationDialog(QDialog, BatchDialogMixin):
    ui: OperationWorkspace

    def _bind_editor(self, label: Callable[[dict[str, object]], str]) -> None:
        self.operations: list[dict[str, object]] = []
        self._rule_label = label
        self._issue_rows: list[int] = []
        self._preview_pending = False
        self._requested_snapshot: _Inputs | None = None
        self._preview_snapshot: _Inputs | None = None
        self.ui.list_files.setModel(self._file_model)
        self._file_model.full_path = True
        self._file_model.modelReset.connect(self._clear_preview)
        self._file_model.rowsInserted.connect(self._clear_preview)
        self.ui.btn_select_files.clicked.connect(lambda: self._select_files())
        self.ui.btn_select_folder.clicked.connect(lambda: self._select_folder())
        self.ui.btn_clear_files.clicked.connect(lambda: self._clear_files())
        self.ui.btn_remove_files.clicked.connect(self._remove_files)
        self.ui.list_files.remove_requested.connect(self._remove_files)
        self.ui.list_files.paths_dropped.connect(self._import_dropped)
        self.ui.list_files.selectionModel().selectionChanged.connect(self._sync_remove_files)
        self.ui.btn_next_issue.clicked.connect(self._next_issue)
        self.ui.btn_refresh_preview.clicked.connect(self._do_refresh_preview)
        self.ui.btn_edit_operation.clicked.connect(self._edit_operation)
        self.ui.btn_remove_operation.clicked.connect(self._remove_operation)
        self.ui.btn_move_up.clicked.connect(lambda: self._move_selected(-1))
        self.ui.btn_move_down.clicked.connect(lambda: self._move_selected(1))
        rules = self.ui.list_operations
        rules.model().rowsMoved.connect(self._rows_moved)
        rules.currentRowChanged.connect(self._sync_move_buttons)
        rules.itemDoubleClicked.connect(self._edit_operation)
        self._sync_move_buttons()
        self._clear_preview()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        # 嵌入工作区时右上角已有统一的历史入口。
        self.ui.btn_show_history.setVisible(self.isWindow())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.ui.adapt_to_width(event.size().width())

    def _import_dropped(self, paths: list[Path]) -> None:
        self._prepare_import_preview(True)
        self._queue_import(paths, self._is_file_supported, expand_folders=True)

    def _after_import(self) -> None:
        super()._after_import()
        if not self._import_changed and not self._import_error_count:
            self.ui.label_status.setText(
                f"未添加新文件，已跳过重复项、临时文件和不支持的格式。当前共 {len(self.selected_files)} 个。"
            )

    def _after_import_queue_drained(self) -> None:
        super()._after_import_queue_drained()
        # 老预览运行期间排队导入的可能全是重复项，仍要消费旧任务挂起的规则变更。
        self._rerun_pending_preview()

    def _rerun_pending_preview(self) -> None:
        if self._preview_pending:
            self._preview_pending = False
            if not self._preview_timer.isActive():
                self._refresh_preview()

    def _sync_remove_files(self) -> None:
        self.ui.btn_remove_files.setEnabled(
            self.ui.list_files.selectionModel().hasSelection()
            and not isinstance(self.worker, FileScanWorker)
        )

    def _remove_files(self) -> None:
        if not self.ui.btn_remove_files.isEnabled():
            return
        selected = {index.row() for index in self.ui.list_files.selectedIndexes()}
        if not selected:
            return
        for row in selected:
            self._file_metadata.pop(self.selected_files[row], None)
        self.selected_files = [
            path for row, path in enumerate(self.selected_files) if row not in selected
        ]
        self._refresh_preview()

    def _sync_move_buttons(self) -> None:
        row = self.ui.list_operations.currentRow()
        self.ui.btn_edit_operation.setEnabled(row >= 0)
        self.ui.btn_remove_operation.setEnabled(row >= 0)
        self.ui.btn_move_up.setEnabled(row > 0)
        self.ui.btn_move_down.setEnabled(0 <= row < len(self.operations) - 1)

    def _move_selected(self, step: int) -> None:
        rules = self.ui.list_operations
        row = rules.currentRow()
        if row < 0 or not 0 <= row + step < rules.count():
            return
        before = row - 1 if step < 0 else row + 2
        rules.model().moveRow(QModelIndex(), row, QModelIndex(), before)

    def _rows_moved(
        self, _parent: QModelIndex, first: int, last: int, _target: QModelIndex, before: int
    ) -> None:
        # before 使用移动前的行号，向下移动时扣除已抽出的区间。
        moved = self.operations[first : last + 1]
        del self.operations[first : last + 1]
        if before > first:
            before -= len(moved)
        self.operations[before:before] = moved
        self._sync_move_buttons()
        self._refresh_preview()

    def _prompt_params(
        self, op_type: str, existing: dict[str, object] | None = None
    ) -> dict[str, object] | None:
        try:
            return OperationParamCollector(QInputDialogPrompter(self)).collect(op_type, existing)
        except (ValueError, OverflowError) as exc:
            QMessageBox.warning(self, "无法编辑规则", f"请检查模板中的数字参数。\n{exc}")
            return None

    def _add_operation(self, op_type: str) -> None:
        params = self._prompt_params(op_type)
        if params is not None:
            self.operations.append({"type": op_type, "params": params})
            self._rules_changed(len(self.operations) - 1)

    def _edit_operation(self) -> None:
        row = self.ui.list_operations.currentRow()
        if not 0 <= row < len(self.operations):
            return
        op = self.operations[row]
        kind, existing = op.get("type"), op.get("params", {})
        if not isinstance(kind, str) or not isinstance(existing, dict):
            QMessageBox.warning(self, "无法编辑规则", "规则格式有误，请移除后重新添加。")
            return
        params = self._prompt_params(kind, existing)
        if params is not None:
            self.operations[row] = {"type": kind, "params": params}
            self._rules_changed(row)

    def _remove_operation(self) -> None:
        row = self.ui.list_operations.currentRow()
        if 0 <= row < len(self.operations):
            del self.operations[row]
            self._rules_changed(min(row, len(self.operations) - 1))

    def _rules_changed(self, row: int) -> None:
        self._refresh_operation_list()
        self.ui.list_operations.setCurrentRow(row)
        self._refresh_preview()

    def _refresh_operation_list(self) -> None:
        rules = self.ui.list_operations
        rules.clear()
        for operation in self.operations:
            label = self._rule_label(operation)
            item = QListWidgetItem(label)
            item.setToolTip(label)
            rules.addItem(item)
        self._sync_move_buttons()

    def _show_preview(
        self, rows: list[tuple[list[str], None]], paths: list[Path], issues: list[int]
    ) -> None:
        self._issue_rows = issues
        table_model(self.ui.table_preview).replace_rows(rows, paths=paths, emphasized=issues)
        self.ui.btn_next_issue.setText("下一个问题" if len(issues) > 1 else "定位问题")
        self.ui.btn_next_issue.setVisible(bool(issues))

    def _next_issue(self) -> None:
        if not self._issue_rows:
            return
        table = self.ui.table_preview
        model = table_model(table)
        pos = bisect_right(self._issue_rows, table.currentIndex().row())
        row = self._issue_rows[pos % len(self._issue_rows)]
        index = model.index(row, len(model.headers) - 1)
        table.setCurrentIndex(index)
        table.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
        # 取消后的部分结果和输入列表不一定同序，不能直接复用预览行号。
        source = model.source_path(row)
        if source is None:
            return
        file_row = next(
            (i for i, path in enumerate(self.selected_files) if path.parts == source.parts), None
        )
        if file_row is None:
            self.ui.list_files.clearSelection()
            return
        self.ui.list_files.setCurrentIndex(self._file_model.index(file_row, 0))

    def _inputs(self) -> _Inputs:
        return list(self.selected_files), deepcopy(self.operations)

    def _matches_inputs(self, inputs: _Inputs | None) -> bool:
        if inputs is None:
            return False
        files, operations = inputs
        return (
            operations == self.operations
            and len(files) == len(self.selected_files)
            and all(
                old.parts == current.parts
                for old, current in zip(files, self.selected_files, strict=True)
            )
        )

    def _sync_preview_files(self, sources: list[Path]) -> bool:
        """完整预览合并恢复可读的重复项后，列表和确认使用同一组文件。"""
        if self._requested_snapshot is None:
            return False
        snapshot = sources, self._requested_snapshot[1]
        self.selected_files = list(sources)
        self._file_metadata.clear()
        if not self._matches_inputs(snapshot):
            # 列表重置期间仍可能收到新的规则或文件。
            self._refresh_preview()
            return False
        self._requested_snapshot = snapshot
        return True

    def _confirm_execution(self, title: str, message: str, inputs: _Inputs) -> bool:
        # 模态框内可以开始并结束新一轮预览。同一组路径和规则也可能出现新的结果。
        preview = self._preview_snapshot
        if preview is not None and (preview != inputs or not self._matches_inputs(preview)):
            self._refresh_preview()
            return False
        reply = QMessageBox.question(
            self,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return (
            reply == QMessageBox.StandardButton.Yes
            and not self._task.busy
            and self.isEnabled()
            and not self._preview_timer.isActive()
            and preview is self._preview_snapshot
            and self._matches_inputs(inputs)
        )

    def _clear_preview(self) -> None:
        self._preview_snapshot = None
        self._issue_rows = []
        self.ui.btn_next_issue.hide()
        model = table_model(self.ui.table_preview)
        if model.rowCount():
            model.replace_rows([])
        if not self.selected_files:
            hint = "添加文件或文件夹，再按顺序设置规则。"
        elif not self.operations:
            hint = "添加一条规则后，会自动生成预览。"
        else:
            hint = "文件或规则已更改，请等待新预览或点击刷新。"
        self.ui.preview_hint.setText(hint)
        self._update_status()

    def _update_status(self) -> None:
        self.ui.empty_files.setVisible(not self.selected_files)
        self.ui.empty_rules.setVisible(not self.operations)
        self.ui.label_status.setText(self._import_summary())
        self._sync_remove_files()
        self.ui.btn_clear_files.setEnabled(bool(self.selected_files) or self._task.busy)
        self.ui.btn_refresh_preview.setEnabled(
            not self._task.busy and bool(self.selected_files and self.operations)
        )
        self.ui.btn_execute.setEnabled(not self._task.busy and self._can_execute())

    def _can_execute(self) -> bool:
        return self._preview_snapshot is not None and bool(self.selected_files and self.operations)

    def _import_busy(self, busy: bool) -> None:
        super()._import_busy(busy)
        self._update_status()
