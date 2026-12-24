"""重命名 Tab:批量重命名界面(文件选择 + 操作列表 + 预览/执行)。"""

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QInputDialog,
    QMessageBox,
    QWidget,
)

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.batch_rename import FileRenameService, OperationType
from file_toolbox.core.rename_execution import PlanEntry, PlanState, RenameResult
from file_toolbox.core.rename_retry import RenameRemainder
from file_toolbox.core.rename_template import RenameTemplateService
from file_toolbox.gui.controllers.rename_controller import RenameController
from file_toolbox.gui.dialogs.operation_dialog import OperationDialog, _Inputs
from file_toolbox.gui.generated.ui_rename_dialog import Ui_FileRenamerDialog
from file_toolbox.gui.rename_undo import UndoSelection, match_selection, restored_selection
from file_toolbox.gui.task_lifecycle import cancellation_observed
from file_toolbox.gui.workers.file_scan_worker import ScannedFile
from file_toolbox.gui.workers.rename_worker import RenameExecuteWorker, RenamePreviewWorker


@dataclass(frozen=True)
class _HistorySelection:
    current: UndoSelection
    retry: UndoSelection | None


class FileRenamerDialog(OperationDialog):
    """文件重命名对话框(作为 Tab 嵌入)。"""

    ui: Ui_FileRenamerDialog
    _follow_file_links = False

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._init_batch_dialog(resolved=True)
        self.ui = Ui_FileRenamerDialog()
        self.ui.setupUi(self)
        self._preview_plan: Mapping[Path, PlanEntry] = {}
        self._reselect_after_undo: set[str] = set()
        self._attempt: tuple[_Inputs, Mapping[Path, PlanEntry]] | None = None
        self._remainder: RenameRemainder | None = None
        self._retry_inputs: _Inputs | None = None
        self._changed: list[Path] = []
        self._ready_count = 0

        self._controller = RenameController()
        # history_store 先于 svc 创建并注入:CLI 与 GUI 共用同一记录路径(记录下沉 service)
        self._history = JsonHistoryStore()
        self._svc = FileRenameService(history_store=self._history)
        self._template_svc = RenameTemplateService(lock_timeout=0)
        self._bind_editor(self._controller.format_op_label)
        self._connect_signals()
        self._update_status()

    # ---------- 信号连接 ----------
    def _connect_signals(self) -> None:
        self.ui.btn_add_prefix.clicked.connect(
            lambda: self._add_operation(OperationType.ADD_PREFIX.value)
        )
        self.ui.btn_add_suffix.clicked.connect(
            lambda: self._add_operation(OperationType.ADD_SUFFIX.value)
        )
        self.ui.btn_replace_text.clicked.connect(
            lambda: self._add_operation(OperationType.REPLACE_TEXT.value)
        )
        self.ui.btn_regex_replace.clicked.connect(
            lambda: self._add_operation(OperationType.REGEX_REPLACE.value)
        )
        self.ui.btn_add_number.clicked.connect(
            lambda: self._add_operation(OperationType.ADD_NUMBER.value)
        )
        self.ui.btn_delete_chars.clicked.connect(
            lambda: self._add_operation(OperationType.DELETE_CHARS.value)
        )
        self.ui.btn_add_date.clicked.connect(
            lambda: self._add_operation(OperationType.ADD_DATE.value)
        )
        self.ui.btn_execute.clicked.connect(self._execute)
        self.ui.btn_replan.clicked.connect(self._replan_all)
        self.ui.btn_cancel.clicked.connect(self._on_cancel)
        self.ui.btn_show_history.clicked.connect(self._show_history)
        self.ui.btn_load_template.clicked.connect(self._load_template)
        self.ui.btn_save_template.clicked.connect(self._save_template)

    def _can_execute(self) -> bool:
        return self._preview_snapshot is not None and self._ready_count > 0

    def _replan_all(self) -> None:
        if self._task.busy:
            return
        self._remainder = None
        self._retry_inputs = None
        self._do_refresh_preview()

    def _retry_summary(self) -> str:
        batch = self._remainder
        if batch is None:
            return ""
        summary = f"已完成 {len(batch.completed)} 个"
        if batch.unchanged:
            summary += f"，无变化 {len(batch.unchanged)} 个"
        return summary + f"，未完成 {len(batch.pending)} 个"

    def _can_resume(self) -> bool:
        return bool(
            self._remainder and self._remainder.pending and self._matches_inputs(self._retry_inputs)
        )

    def _clear_preview(self) -> None:
        if self._reselect_after_undo:
            self._reselect_after_undo.intersection_update(str(p) for p in self.selected_files)
        self._preview_plan = {}
        self._ready_count = 0
        self._changed = []
        if not self.selected_files:
            self._remainder = None
            self._retry_inputs = None
        super()._clear_preview()
        batch = self._remainder
        self.ui.btn_replan.setVisible(batch is not None)
        self.ui.btn_refresh_preview.setText("核对未完成" if batch else "刷新预览")
        self.ui.btn_execute.setText("补做未完成" if batch else "执行重命名")
        if batch is not None:
            if self._retry_inputs is None:
                message = "本批来源已撤销或无法核实，旧补做计划已停止。请核对列表并重新规划整批。"
            elif not batch.pending:
                message = self._retry_summary() + "。要继续改名，请重新规划整批。"
            elif not self._matches_inputs(self._retry_inputs):
                message = "文件或规则已变化，补做已暂停。恢复原选择和规则，或重新规划整批。"
            else:
                message = self._retry_summary() + "。点击“核对未完成”检查原定文件名。"
            self.ui.preview_hint.setText(message)

    def _update_status(self) -> None:
        super()._update_status()
        self.ui.btn_replan.setEnabled(
            not self._task.busy and bool(self.selected_files and self.operations)
        )
        if self._remainder is not None and not self._can_resume():
            self.ui.btn_refresh_preview.setEnabled(False)

    def _refresh_preview(self) -> None:
        self._clear_preview()
        if isinstance(self.worker, RenamePreviewWorker):
            self._preview_pending = True
            self._task.cancel()
        super()._refresh_preview()

    def _do_refresh_preview(self) -> None:
        self._preview_timer.stop()
        self._clear_preview()
        if not self.selected_files or not self.operations:
            return
        if self._remainder is not None and not self._can_resume():
            return
        if self._task.busy:
            self._preview_pending = True
            return
        self._preview_pending = False
        snapshot = self._inputs()
        worker = RenamePreviewWorker(
            self._svc,
            *snapshot,
            self._file_metadata,
            self,
            self._remainder,
            reselect=self._reselect_after_undo,
        )
        self._requested_snapshot = snapshot
        worker.preview_ok.connect(self._on_preview_ok)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._on_worker_finished)
        self._business_generation = self._import_generation
        self._task.track(worker, "预览重命名", cancel_action=self._on_cancel)
        self._set_busy(True)
        self.ui.preview_hint.setText("正在检查新文件名和冲突…")
        self.ui.label_status.setText("正在计算预览…")
        worker.start()

    def _on_preview_ok(
        self, plan: Mapping[Path, PlanEntry], rows: list[tuple[list[str], None]]
    ) -> None:
        sender = self.sender()
        if sender is None or sender is not self.worker:
            return
        apply = self._accept_business_result() and not (
            self._preview_pending or self._task.close_pending
        )
        if apply and not self._matches_inputs(self._requested_snapshot):
            self._preview_pending = True
            apply = False
        ready = sum(entry.state == PlanState.READY for entry in plan.values())
        issues = [
            i
            for i, entry in enumerate(plan.values())
            if entry.state in (PlanState.CONFLICT, PlanState.INVALID)
        ]
        invalid = len(issues)
        summary = f"预览 {len(rows)} 个文件；就绪 {ready} 个，冲突或错误 {invalid} 个。"
        if not apply:
            summary += "未应用到当前预览。"
        errors = sum(entry.state == PlanState.INVALID for entry in plan.values())
        if invalid > errors:
            self._task.report_warning(sender, "发现重名冲突，仅预览，未修改任何文件。")
        self._task.report_result(sender, summary, success=len(rows) > errors, partial=errors > 0)
        self.ui.btn_cancel.setEnabled(False)
        if not apply:
            return
        removed = 0
        if isinstance(sender, RenamePreviewWorker) and self._requested_snapshot is not None:
            removed = len(self.selected_files) - len(sender.sources)
            if removed and not self._sync_preview_files(list(sender.sources)):
                return
        self._preview_snapshot = self._requested_snapshot
        self._ready_count = ready
        unchanged = len(rows) - ready - invalid
        parts = [f"可重命名 {ready} 个"]
        if unchanged and self._remainder is None:
            parts.append(f"无变化 {unchanged} 个")
        if removed:
            parts.append(f"已保留首次选择，合并 {removed} 个重复项")
        if invalid:
            parts.append(f"冲突或错误 {invalid} 个")
        if self._remainder is not None:
            self._remainder = self._remainder.finish_unchanged(plan)
            parts.insert(0, self._retry_summary())
            if isinstance(sender, RenamePreviewWorker):
                self._changed = sender.changed
                if self._changed:
                    parts.append(f"来源变化 {len(self._changed)} 个")
                    changed = {str(path) for path in self._changed}
                    issues.extend(i for i, path in enumerate(plan) if str(path) in changed)
                    issues.sort()
        self.ui.preview_hint.setText("   ·   ".join(parts))
        self._preview_plan = plan
        if isinstance(self.worker, RenamePreviewWorker):
            self._file_metadata.update(
                (path, self.worker.metadata[path]) for path in plan if path in self.worker.metadata
            )
        self._show_preview(rows, list(plan), issues)

    def _execute(self) -> None:
        if self._task.busy or not self.isEnabled():
            return
        if self._preview_snapshot is None or not self._matches_inputs(self._preview_snapshot):
            QMessageBox.information(self, "提示", "请先等待当前文件和规则的预览完成。")
            self._do_refresh_preview()
            return
        ready = PathMap(
            (old, entry.target)
            for old, entry in self._preview_plan.items()
            if entry.state == PlanState.READY
        )
        if not ready:
            QMessageBox.warning(self, "无可执行", "没有就绪的文件(可能全部冲突或无变化)。")
            return
        snapshot = self._preview_snapshot
        skipped = len(self._preview_plan) - len(ready)
        message = f"将按预览重命名 {len(ready)} 个文件。"
        if self._remainder is not None:
            message = f"仅补做未完成的 {len(ready)} 个文件，沿用原批次的序号。"
            if self._changed:
                message += (
                    f"\n有 {len(self._changed)} 个来源已变化或恢复，请确认当前文件仍对应原计划。"
                )
                message += "\n" + "\n".join(str(path) for path in self._changed[:3])
                if len(self._changed) > 3:
                    message += "\n其余变化请在预览中核对。"
                message += "\n"
        if skipped:
            message += f"另有 {skipped} 个无变化、冲突或无效的文件会跳过。"
        if not self._confirm_execution("确认重命名", message + "\n是否继续？", snapshot):
            return
        self._preview_timer.stop()
        self._attempt = snapshot, self._preview_plan
        self._preview_snapshot = None
        observed = PathMap(
            (path, info)
            for path in ready
            if (info := self._preview_plan[path].source_stat) is not None
        )
        worker = RenameExecuteWorker(self._svc, ready, self, preview_stats=observed)
        worker.execute_ok.connect(self._on_execute_ok)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._on_worker_finished)
        self._task.track(worker, "执行重命名", cancel_action=self._on_cancel)
        self._set_busy(True, executing=True)
        self.ui.label_status.setText("正在重命名…")
        worker.start()

    def _on_execute_ok(self, outcome: RenameResult) -> None:
        if self.sender() is not self.worker:
            return
        self.ui.btn_cancel.setEnabled(False)
        if self._attempt is None:
            return
        (files, operations), plan = self._attempt
        self._attempt = None
        cancelled = outcome.cancelled or bool(self.worker and self.worker.isInterruptionRequested())
        batch = RenameRemainder.after_attempt(plan, outcome, self._remainder)
        if self._remainder is not None or batch.pending or cancelled:
            self._remainder = batch
            updated = [outcome.successful.get(path, path) for path in files]
            self._retry_inputs = updated, operations
        self._sync_selected_paths_after_rename(outcome.successful)
        self._preview_pending = not cancelled and (self._remainder is None or self._can_resume())
        summary = f"已重命名 {outcome.count} 个文件。"
        if self._remainder is not None:
            summary += "\n本批" + self._retry_summary() + "。"
            if batch.pending:
                summary += "\n处理冲突或错误后，点击“核对未完成”再补做。"
        if outcome.messages:
            summary += "\n" + "\n".join(outcome.messages)
        self._task.report_result(
            self.sender(),
            summary,
            success=outcome.count > 0,
            partial=bool(outcome.errors),
            cancelled=outcome.cancelled,
        )
        if outcome.history_error:
            self._task.report_warning(self.sender(), outcome.history_error)
        if not self._task.close_pending:
            QMessageBox.information(self, "已取消" if outcome.cancelled else "完成", summary)

    def _on_worker_failed(self, message: str) -> None:
        if self.sender() is not self.worker:
            return
        self._attempt = None
        self._task.report_result(self.sender(), message, success=False)
        self.ui.btn_cancel.setEnabled(False)
        if self._task.close_pending:
            return
        if isinstance(self.worker, RenamePreviewWorker) and (
            self.worker.isInterruptionRequested()
            or self._preview_pending
            or not self._accept_business_result()
            or not self._matches_inputs(self._requested_snapshot)
        ):
            return
        self.ui.preview_hint.setText("操作未完成，请检查文件和规则后刷新预览。")
        QMessageBox.warning(self, "重命名失败", message)

    def _on_worker_finished(self) -> None:
        if isinstance(self.worker, RenamePreviewWorker) and cancellation_observed(self.sender()):
            self._task.report_result(self.sender(), "已取消重命名预览。", cancelled=True)
            if not self._preview_pending and self._matches_inputs(self._requested_snapshot):
                self.ui.preview_hint.setText("已取消预览。点击刷新预览可重新检查文件名。")
        if not self._task.finish(self.sender()):
            return
        self._requested_snapshot = None
        self._set_busy(False)
        self._update_status()
        if self._task.close_pending or self._resume_import():
            return
        self._rerun_pending_preview()

    def _set_busy(self, busy: bool, executing: bool = False) -> None:
        self.ui.btn_execute.setEnabled(not busy and self._can_execute())
        self.ui.btn_refresh_preview.setEnabled(not busy)
        self.ui.btn_replan.setEnabled(not busy)
        self.ui.btn_cancel.setVisible(busy)
        self.ui.btn_cancel.setEnabled(busy)
        self.ui.btn_next_issue.setEnabled(not executing)
        self.ui.groupBox_files.setEnabled(not executing)
        self.ui.groupBox_operations.setEnabled(not executing)

    def _on_cancel(self) -> None:
        if not self._cancel_active():
            return
        self._preview_pending = False
        self._preview_timer.stop()
        self.ui.btn_cancel.setEnabled(False)
        self.ui.label_status.setText("正在取消，等待当前操作安全结束…")

    def _sync_selected_paths_after_rename(self, rename_map: Mapping[Path, Path]) -> None:
        self._file_model.replace_paths([rename_map.get(p, p) for p in self.selected_files])
        metadata = PathMap[ScannedFile]()
        for path, info in self._file_metadata.items():
            if path in rename_map:
                target = rename_map[path]
                metadata[target] = replace(info, path=target)
            else:
                metadata[path] = info
        self._file_metadata = metadata

    def can_undo_rename(self) -> bool:
        return self.isEnabled() and not self._task.busy and not self._import_pending

    def match_history_targets(self, targets: Iterable[Path]) -> _HistorySelection:
        """即使移除了某行，撤销也会影响暂停中的补做计划。永远不把已移除的行加回来。"""
        entries = list(targets)

        def match(files: Iterable[Path]) -> UndoSelection:
            available = (p for p in files if str(p) not in self._reselect_after_undo)
            return match_selection(available, entries)

        current = match(self.selected_files)
        retry = None
        if self._retry_inputs is not None:
            retry = (
                current
                if self._matches_inputs(self._retry_inputs)
                else match(self._retry_inputs[0])
            )
        return _HistorySelection(current, retry)

    def apply_history_undo(self, before: _HistorySelection, outcome: RenameResult) -> str:
        """任务结束后才允许撤销。进度保存失败时，已完成的改名仍然生效。"""
        blocked = self._reselect_after_undo
        selection = before.current.checked(self.selected_files, outcome, blocked)
        retired = False
        if before.retry is not None and self._retry_inputs is not None:
            retry = (
                selection
                if before.retry is before.current
                else before.retry.checked(self._retry_inputs[0], outcome, blocked)
            )
            if retry.uncertain or any(p in outcome.successful for p in retry.matched.values()):
                # 以后即使收齐相同路径，也不能把新到件标成上次已完成的文件。
                self._retry_inputs = None
                retired = True
        if not retired and not selection.matched and not selection.uncertain:
            return ""
        self._preview_timer.stop()
        self._preview_pending = False
        uncertain = selection.uncertain
        self._reselect_after_undo.update(str(p) for p in uncertain)
        updated, count = restored_selection(
            self.selected_files, selection, outcome.successful, self._reselect_after_undo
        )
        removed = len(self.selected_files) - len(updated)
        if count:
            # 元数据来自撤销前的文件，重新预览后再显示新路径的实际读数。
            self._file_metadata.clear()
            self._file_model.replace_paths(updated)
            notice = f"已同步撤销后的 {count} 个文件。"
            if removed:
                notice += f"已合并 {removed} 个重复项。"
        else:
            self._clear_preview()
            notice = "当前列表未更改。"
        if uncertain:
            notice += f"{len(uncertain)} 个入口无法核实，请核对并移除后重新选择。"
        if self._remainder is not None and self._retry_inputs is None:
            notice += "旧补做计划已停止，请核对列表并重新规划整批。"
        elif not uncertain:
            notice += "请核对列表并重新预览。"
        self.ui.preview_hint.setText(notice)
        if uncertain:
            notice += "\n首个无法核实的入口：" + str(uncertain[0])
        return notice

    def _show_history(self) -> None:
        records = self._history.get_records("rename")
        if not records:
            QMessageBox.information(self, "历史", "暂无历史记录。")
            return
        lines = [self._controller.format_history_line(r) for r in records]
        QMessageBox.information(self, "历史", "\n".join(lines))

    # ---------- 模板管理 ----------
    def _load_template(self) -> None:
        """加载已保存的重命名模板,替换当前操作列表。"""
        try:
            templates = self._template_svc.get_all_templates()
        except OSError as exc:
            QMessageBox.warning(self, "无法加载模板", str(exc))
            return
        if not templates:
            QMessageBox.information(self, "加载模板", "暂无已保存的模板。")
            return
        # 显示名:模板名 + 操作描述
        labels = []
        for t in templates:
            ops_desc = ", ".join(self._op_label(o) for o in t["operations"])
            labels.append(f"{t['name']}  ({ops_desc})")
        choice, ok = QInputDialog.getItem(self, "加载模板", "选择模板:", labels, 0, editable=False)
        if not ok:
            return
        idx = labels.index(choice)
        chosen = templates[idx]
        operations = chosen["operations"]
        valid, reason = self._svc.validate_operations(operations)
        if not valid:
            QMessageBox.warning(self, "模板规则无效", reason)
            return
        self.operations = operations
        self._rules_changed(0)
        QMessageBox.information(self, "加载模板", f"已加载模板「{chosen['name']}」。")

    def _save_template(self) -> None:
        """把当前操作列表保存为模板。同名时提示覆盖。"""
        if not self.operations:
            QMessageBox.information(self, "保存模板", "当前没有操作可保存。")
            return
        name, ok = QInputDialog.getText(self, "保存模板", "模板名称:")
        if not ok or not name.strip():
            return
        name = name.strip()
        rules = deepcopy(self.operations)
        valid, reason = self._svc.validate_operations(rules)
        if not valid:
            QMessageBox.warning(self, "无法保存模板", reason)
            return
        try:
            previous = self._template_svc.get_template(name)
            if previous is not None:
                reply = QMessageBox.question(self, "覆盖模板", f"模板「{name}」已存在，是否覆盖？")
                if reply != QMessageBox.StandardButton.Yes:
                    return
                saved = self._template_svc.update_template(
                    name, rules, previous.get("description", ""), expected=previous
                )
            else:
                saved = self._template_svc.add_template(name, rules)
        except TimeoutError:
            QMessageBox.warning(self, "模板正在使用", "另一个窗口正在保存模板，请稍后重试。")
            return
        except OSError as exc:
            QMessageBox.warning(self, "无法保存模板", str(exc))
            return
        if not saved:
            QMessageBox.warning(self, "模板未保存", "模板已更改，请重新检查内容后再保存。")
            return
        QMessageBox.information(self, "保存模板", f"已保存模板「{name}」。")

    def _op_label(self, op: dict[str, object]) -> str:
        """操作转简短描述(供模板列表展示)。委托给 RenameController。"""
        return self._controller.op_label(op.get("type", ""))

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._task.defer_close(event):
            self._preview_timer.stop()
            return
        self._cleanup_batch_dialog()
        super().closeEvent(event)
