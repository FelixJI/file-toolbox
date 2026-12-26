"""内容替换 Tab:批量替换 Word/Excel/txt 文档内容(简单+正则),自动备份。"""

from collections.abc import Mapping
from pathlib import Path

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QMessageBox,
    QWidget,
)

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.batch_replace import ContentReplaceService, ReplaceOperationType
from file_toolbox.core.batch_replace.types import (
    LEGACY_UPGRADES,
    PreviewBlock,
    PreviewVersion,
    ReplacePreview,
)
from file_toolbox.core.office_capability import (
    format_office_brief,
    format_statuses,
    tool_capability_statuses,
)
from file_toolbox.gui.controllers.replace_controller import ReplaceController
from file_toolbox.gui.dialogs.operation_dialog import OperationDialog
from file_toolbox.gui.file_models import table_model
from file_toolbox.gui.generated.ui_replace_dialog import Ui_ContentReplaceDialog
from file_toolbox.gui.task_lifecycle import cancellation_observed


class ContentReplaceDialog(OperationDialog):
    """批量内容替换对话框(作为 Tab 嵌入)。"""

    SUPPORTED_FORMATS = ContentReplaceService.SUPPORTED_FORMATS
    ui: Ui_ContentReplaceDialog

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._init_batch_dialog(resolved=True)
        self.ui = Ui_ContentReplaceDialog()
        self.ui.setupUi(self)
        self._controller = ReplaceController()
        # history_store 先于 svc 创建并注入:CLI 与 GUI 共用同一记录路径(记录下沉 service)
        self._history = JsonHistoryStore()
        self._svc = ContentReplaceService(history_store=self._history)
        self._bind_editor(self._controller.format_op_label)
        # 预览运行期间的变更(增删改操作/文件)挂起于此,worker 结束后自动重跑
        self._connect_signals()
        self._refresh_capability_hint()
        self._update_status()

    def _refresh_capability_hint(self) -> None:
        """能力提示:按文件类型展示 Office 状态(消费统一登记声明,预筛结论)。

        txt/md 为纯文件处理,不因任何引擎缺失受影响;页面不禁用任何按钮,
        依赖缺失只在执行期对对应操作报错。除构造时外,真实 worker finished
        后也会刷新(F11):预览/替换/旧格式转换的 COM 成功已在进程内登记
        verified 证据,同一页面应及时从"检测失败/预检"更新为"已验证"。
        """
        statuses = tool_capability_statuses("replace")
        label = self.ui.label_file_filter
        label.setText(f"TXT、MD 无需 Office。{format_office_brief(statuses)}")
        details = format_statuses(statuses)
        label.setToolTip(details)
        label.setAccessibleDescription(details)

    def _connect_signals(self) -> None:
        self.ui.btn_simple_replace.clicked.connect(
            lambda: self._add_operation(ReplaceOperationType.SIMPLE_REPLACE.value)
        )
        self.ui.btn_regex_replace.clicked.connect(
            lambda: self._add_operation(ReplaceOperationType.REGEX_REPLACE.value)
        )
        self.ui.chk_keep_new_format.toggled.connect(self._update_output_formats)
        self.ui.btn_execute.clicked.connect(self._execute)
        self.ui.btn_show_history.clicked.connect(self._show_history)
        self.ui.btn_cancel.clicked.connect(self._on_cancel)

    # ---------- 预览 / 执行 ----------
    # Word/Excel COM 的 Dispatch/Open 单文件可达数十秒:预览与执行均经 worker
    # 移入后台线程(ComSession 负责 COM 线程初始化),主线程只做校验与结果渲染,
    # 避免 freeze_watchdog 转储的 30-45s 冻结。结果经信号(queued)回主线程;
    # 线程引用/控件恢复只在真实 finished(task.finish)后进行,预览期间对操作/文件
    # 的变更挂起为 _preview_pending,同样等真实 finished 后重跑。
    def _clear_preview(self) -> None:
        self._confirmation_note = ""
        self._preview_stats = PathMap[PreviewVersion]()
        super()._clear_preview()

    def _do_refresh_preview(self) -> None:
        self._preview_timer.stop()
        self._clear_preview()
        if not self.selected_files or not self.operations:
            if self._task.busy:
                # 清空发生在老预览运行中:挂起待刷新,老结果返回时被丢弃,
                # 空表不会被旧结果覆盖
                self._preview_pending = True
            return
        if self._task.busy:
            # 预览期间操作/文件仍可编辑(见 _set_preview_busy),防抖定时器或手动
            # 刷新的重入不能像旧实现那样直接丢弃——否则预览会停留在旧操作集上;
            # 挂起为待刷新,当前 worker 真实结束后由 _on_worker_finished 重跑
            self._preview_pending = True
            return
        valid, msg = self._svc.validate_operations(self.operations)
        if not valid:
            self.ui.preview_hint.setText(msg)
            QMessageBox.warning(self, "操作无效", msg)
            return
        from file_toolbox.gui.workers.replace_worker import ReplacePreviewWorker

        snapshot = self._inputs()
        self._requested_snapshot = snapshot
        worker = ReplacePreviewWorker(self._svc, *snapshot, parent=self)
        worker.preview_ok.connect(self._on_preview_ok)
        worker.failed.connect(self._on_worker_failed)
        worker.cleanup_warning.connect(self._on_cleanup_warning)
        worker.finished.connect(self._on_worker_finished)
        # 启动即清挂起标记:本次启动就是最新状态的消费
        self._preview_pending = False
        self._set_preview_busy(True)
        self.ui.preview_hint.setText("正在查找匹配内容，预览不会修改原文件。")
        self.ui.label_status.setText("正在预览匹配…")
        self.ui.progress_bar.setRange(0, 0)  # 不定态:预览无逐文件进度回调
        self.ui.progress_bar.setVisible(True)
        self._business_generation = self._import_generation
        self._task.track(worker, "预览匹配", cancel_action=self._on_cancel)
        worker.start()

    def _on_preview_ok(self, result: Mapping[Path, ReplacePreview]) -> None:
        sender = self.sender()
        if not self._task.accepts(sender):
            return
        # 待刷新只是调度标记，取消可清它，但不能让过期的文件/规则快照重新有效。
        apply_result = (
            self._accept_business_result()
            and not self._preview_pending
            and (sender is None or self._matches_inputs(self._requested_snapshot))
        )
        failed = sum(1 for info in result.values() if info.get("failed", False))
        matches = sum(info["match_count"] for info in result.values())
        unchanged = sum(bool(info.get("unchanged")) for info in result.values())
        changes = any(
            info["match_count"] and not info.get("unchanged") and not info.get("failed")
            for info in result.values()
        )
        estimated = any(
            info.get("estimated") and not info.get("failed") for info in result.values()
        )
        summary = f"预览 {len(result)} 个文件，匹配 {matches} 处"
        if unchanged:
            summary += f"，匹配后内容不变 {unchanged} 个"
        if failed:
            summary += f"，失败 {failed} 个"
        summary += "。"
        removed = 0
        if apply_result and sender is not None and not cancellation_observed(sender):
            removed = len(self.selected_files) - len(result)
            if removed:
                summary += f"已保留首次选择，合并 {removed} 个重复项。"
        if estimated:
            summary += "Word 和 Excel 的匹配数为估算值。"
        if not apply_result:
            summary += "未应用到当前预览。"
        self._task.report_result(
            sender,
            summary,
            success=len(result) > failed,
            partial=failed > 0,
            cancelled=cancellation_observed(sender),
        )
        self.ui.btn_cancel.setEnabled(False)
        if apply_result:
            if removed and not self._sync_preview_files(list(result)):
                return
            if cancellation_observed(sender):
                summary = "已取消，仅显示已检查的文件。请刷新预览后再执行。" + summary
            elif changes or estimated:
                self._preview_snapshot = self._requested_snapshot or self._inputs()
                self._preview_stats = PathMap(
                    (path, row.get("source_stat")) for path, row in result.items()
                )
                self._confirmation_note = summary
                if failed:
                    if any(
                        isinstance(row.get("source_stat"), PreviewBlock) for row in result.values()
                    ):
                        self._confirmation_note += (
                            "目录已变化的文件将跳过，请重新预览。其余失败项会重试。"
                        )
                    else:
                        self._confirmation_note += "执行时会重新尝试预览失败的文件。"
            elif failed:
                summary += "请检查问题文件后刷新预览。"
            else:
                summary += "无需替换。"
            self.ui.preview_hint.setText(summary)
            self._render_preview(result)

    def _render_preview(self, result: Mapping[Path, ReplacePreview]) -> None:
        rows: list[tuple[list[str], None]] = []
        issues = []
        for path, info in result.items():
            status = info["status"]
            if info.get("unchanged"):
                status = "内容不变"
            elif not info.get("failed"):
                status = "有匹配" if info["match_count"] else "无匹配"
            else:
                issues.append(len(rows))
                status = status.removeprefix("❌ ")
            cells = [
                path.name,
                str(info["match_count"]) if not info.get("failed") else "—",
                info.get("file_size", "未知"),
                "—" if info.get("failed") else self._output_format(path),
                status,
            ]
            rows.append((cells, None))
        self._show_preview(rows, list(result), issues)

    def _output_format(self, path: Path) -> str:
        suffix = path.suffix.lower()
        if self.ui.chk_keep_new_format.isChecked():
            suffix = LEGACY_UPGRADES.get(suffix, suffix)
        return suffix.removeprefix(".").upper()

    def _update_output_formats(self) -> None:
        # 选项只改变写入格式，不重读 Office 文档，也不重置选择或滚动位置。
        model = table_model(self.ui.table_preview)
        failed = set(self._issue_rows)
        changed = False
        for index, (values, _) in enumerate(model.rows):
            path = model.source_path(index)
            if index not in failed and path is not None and path.suffix.lower() in LEGACY_UPGRADES:
                values[3] = self._output_format(path)
                changed = True
        if changed:
            model.dataChanged.emit(model.index(0, 3), model.index(model.rowCount() - 1, 3))

    def _refresh_preview(self) -> None:
        self._clear_preview()
        if self._task.busy:
            self._preview_pending = True
        super()._refresh_preview()

    def _execute(self) -> None:
        if not self.selected_files or not self.operations:
            QMessageBox.information(self, "提示", "请先选择文件并添加操作。")
            return
        # 任务未在真实 finished 中释放(或预览仍在跑/延迟关闭中)时拒绝重复启动,
        # 不以 isRunning() 为准——排队的 finished 尚未消费时同样不能开下一轮
        if self._task.busy or self._preview_timer.isActive() or not self.isEnabled():
            return
        inputs = self._inputs()
        files, operations = inputs
        keep_new_format = self.ui.chk_keep_new_format.isChecked()
        note = self._confirmation_note or "当前没有完整预览，请先确认文件和规则。"
        message = f"{note}\n将按顺序对 {len(files)} 个文件应用 {len(operations)} 条规则。"
        if keep_new_format and any(path.suffix.lower() in LEGACY_UPGRADES for path in files):
            message += (
                "\n成功替换的 .doc 和 .xls 会转为 .docx 和 .xlsx，并移除旧格式原件。"
                "已有同名新文件时会跳过。"
            )
        message += "\n写入前会自动备份原文件，是否继续？"
        if not self._confirm_execution("确认替换", message, inputs):
            return
        if keep_new_format != self.ui.chk_keep_new_format.isChecked():
            return
        from file_toolbox.gui.workers.replace_worker import ReplaceExecuteWorker

        self._preview_timer.stop()
        worker = ReplaceExecuteWorker(
            self._svc,
            files,
            operations,
            keep_new_format=keep_new_format,
            parent=self,
            preview_stats=self._preview_stats,
        )
        self._clear_preview()
        worker.progress.connect(self._on_execute_progress)
        worker.inputs_merged.connect(self._on_inputs_merged)
        worker.paths_upgraded.connect(self._on_paths_upgraded)
        worker.execute_ok.connect(self._on_execute_ok)
        worker.failed.connect(self._on_worker_failed)
        worker.warning.connect(self._on_history_warning)
        worker.cleanup_warning.connect(self._on_cleanup_warning)
        worker.finished.connect(self._on_worker_finished)
        self._set_ui_enabled(False)
        self.ui.label_status.setText("正在执行替换…")
        self.ui.preview_hint.setText("正在按顺序替换，已完成的文件会保留。")
        self.ui.progress_bar.setRange(0, len(self.selected_files))
        self.ui.progress_bar.setValue(0)
        self.ui.progress_bar.setVisible(True)
        self._business_generation = self._import_generation
        self._task.track(worker, "执行内容替换", cancel_action=self._on_cancel)
        worker.start()

    def _on_inputs_merged(self, original: list[Path], kept: list[Path]) -> None:
        # 格式升级会使旧路径消失。必须先按实际执行清单合并，不能事后再解析旧别名。
        if self.sender() is not self.worker or not self._accept_business_result():
            return
        if list(map(str, self.selected_files)) == list(map(str, original)):
            self._file_metadata = PathMap(
                (path, self._file_metadata[path]) for path in kept if path in self._file_metadata
            )
            self.selected_files = list(kept)

    def _on_paths_upgraded(self, upgraded: Mapping[Path, Path]) -> None:
        if self.sender() is not self.worker or not self._accept_business_result():
            return
        # 同名新文件可能早已存在，只采纳本次成功提交的映射。格式改变后旧元数据失效。
        for source in upgraded:
            self._file_metadata.pop(source, None)
        targets = (upgraded.get(p, p) for p in self.selected_files)
        self.selected_files = list({str(target): target for target in targets}.values())

    def _on_execute_progress(self, processed: int, total: int) -> None:
        self._task.report_progress(self.sender(), processed, total, "处理文件")
        if not self._accept_business_result():
            return
        self.ui.progress_bar.setMaximum(total)
        self.ui.progress_bar.setValue(processed)

    def _on_execute_ok(self, success: int, total: int, errors: list[str]) -> None:
        """结果槽:只展示结果;引用释放/控件恢复/预览重跑等真实 finished。"""
        # 历史记录已下沉 ContentReplaceService.execute_replace(注入了 history_store)
        sender = self.sender()
        # 只按本批次已确认的写入数判断，不解析或丢弃附带错误。
        written_with_warnings = (
            bool(errors) and getattr(sender, "all_inputs_written", False) is True
        )
        summary = f"处理 {success} 个文件, 替换 {total} 处。"
        warning = ""
        if written_with_warnings:
            warning = "\n".join(errors) + "\n全部输入已写入，请勿重复执行。"
        elif errors:
            summary += "\n" + "\n".join(errors)
        cancelled = cancellation_observed(sender)
        uncertain = getattr(sender, "cancellation_uncertain", False) is True
        if uncertain:
            summary += (
                "\n取消已被检查点接收，但未能确认是否跳过文件。请核对已完成的替换，不要直接重试。"
            )
        self._task.report_result(
            sender,
            summary,
            success=success > 0 or not errors,
            partial=bool(errors) and not written_with_warnings,
            cancelled=cancelled,
            cancel_uncertain=uncertain,
        )
        if warning:
            self._task.report_warning(sender, warning)
        if not self._accept_business_result():
            return
        # 先标记预览过期，再开模态框；嵌套事件循环可能先消费 finished。
        self.ui.btn_cancel.setEnabled(False)
        self._preview_pending = True
        if not self._task.close_pending:
            if written_with_warnings:
                QMessageBox.warning(self, "替换完成（有警告）", f"{summary}\n{warning}")
            elif uncertain:
                QMessageBox.warning(self, "取消影响未确认", summary)
            else:
                title = "已取消" if cancelled else "替换有错误" if errors else "完成"
                QMessageBox.information(self, title, summary)

    def _on_history_warning(self, msg: str) -> None:
        self._task.report_warning(self.sender(), msg)
        if self._accept_business_result() and not self._task.close_pending:
            QMessageBox.warning(self, "历史保存失败", f"{msg}\n已完成的替换保留，请勿重复执行。")

    def _on_cleanup_warning(self, msg: str) -> None:
        self._task.report_warning(self.sender(), msg)
        if self._accept_business_result() and not self._task.close_pending:
            QMessageBox.warning(self, "资源释放警告", msg)

    def _on_worker_failed(self, msg: str) -> None:
        self._task.report_result(self.sender(), msg, success=False)
        if not self._accept_business_result() or self._task.close_pending:
            return
        self.ui.btn_cancel.setEnabled(False)
        if self._requested_snapshot is not None:
            if self._preview_pending or not self._matches_inputs(self._requested_snapshot):
                return
            # 保留旧版在整个预览服务不可用时直接执行的入口，并在确认框明确风险。
            self._preview_snapshot = self._requested_snapshot
            self._confirmation_note = "预览未完成，无法确认匹配范围。"
            self.ui.preview_hint.setText("预览未完成，请检查文件和规则后刷新预览。")
            QMessageBox.critical(self, "预览失败", msg)
        else:
            self.ui.preview_hint.setText("替换未完成，请检查文件后重新预览。")
            QMessageBox.critical(self, "替换失败", msg)
        # 失败后控件恢复与挂起标记的消费均在真实 finished(_on_worker_finished)

    def _on_worker_finished(self) -> None:
        """真实 finished 后释放线程、恢复控件并消费挂起的预览刷新。

        同时刷新能力提示(F11):预览/执行/失败收尾共享本入口,真实 COM
        成功登记的 verified 证据在同一页面即时呈现,无需重建页面。
        """
        if not self._task.finish(self.sender()):
            return
        self._requested_snapshot = None
        self._restore_ui()
        self._refresh_capability_hint()
        if self._task.close_pending:
            return  # 关闭中:不重跑预览,交给 TaskLifecycle 续接关闭
        if not self._resume_import():
            self._rerun_pending_preview()

    def _on_cancel(self) -> None:
        if not self._cancel_active():
            return
        self._preview_pending = False
        self._preview_timer.stop()
        self.ui.btn_cancel.setEnabled(False)
        self.ui.label_status.setText("正在取消(当前文件完成后停止)...")

    def _set_ui_enabled(self, enabled: bool) -> None:
        """执行进行中禁用全部操作按钮并显示取消;完成则反之。

        预览只做轻量禁用(_set_preview_busy):保留增删改操作与文件选择入口,
        不阻塞连续添加;全量禁用仅用于真正改写文件的执行阶段。
        """
        self.ui.groupBox_files.setEnabled(enabled)
        self.ui.groupBox_operations.setEnabled(enabled)
        self.ui.btn_refresh_preview.setEnabled(enabled)
        self.ui.btn_execute.setEnabled(enabled)
        self.ui.btn_show_history.setEnabled(enabled)
        self.ui.btn_cancel.setVisible(not enabled)
        self.ui.btn_cancel.setEnabled(not enabled)

    def _set_preview_busy(self, busy: bool) -> None:
        """预览进行中只禁用会并发启动 worker 的入口(执行/手动刷新)。

        预览只读、worker 持有文件与操作列表的快照,进行期间继续增删改操作、
        选文件、看历史都安全;旧实现全量禁用,导致"每加一条查找替换都要等
        一次 COM 预览才能继续添加"。变更由 _preview_pending 挂起,结束后重跑。
        """
        self.ui.btn_execute.setEnabled(not busy)
        self.ui.btn_refresh_preview.setEnabled(not busy)
        self.ui.btn_cancel.setVisible(busy)
        self.ui.btn_cancel.setEnabled(busy)

    def _restore_ui(self) -> None:
        """worker 结束(成功/失败/取消)后恢复控件状态。"""
        self._set_ui_enabled(True)
        self.ui.progress_bar.setRange(0, 100)
        self.ui.progress_bar.setValue(0)
        self.ui.progress_bar.setVisible(False)
        self._update_status()

    def _show_history(self) -> None:
        records = self._history.get_records("replace")
        if not records:
            QMessageBox.information(self, "历史", "暂无历史记录。")
            return
        lines = [self._controller.format_history_line(r) for r in records]
        QMessageBox.information(self, "历史", "\n".join(lines))

    def closeEvent(self, event: QCloseEvent) -> None:
        """任务未结束时延迟关闭:协作取消后等真实 finished 异步重关。

        不再 wait/terminate 后假定线程结束——worker 持 COM 对象,同步等待会冻结
        关闭、强杀会泄漏 Office 进程。仅在 worker 释放后清理队列和服务，
        关闭等待期不触发新预览、不弹模态框。
        """
        if self._task.defer_close(event):
            # 关闭等待期不再触发新预览(不等 finished 后的清理):立即停防抖定时器
            self._preview_timer.stop()
            self.ui.label_status.setText("正在等待替换任务安全结束,完成后自动关闭…")
            return
        self._cleanup_batch_dialog()
        try:
            self._svc.close()
        except Exception:
            self.logger.exception("关闭内容替换服务时未能清理临时文件")
        super().closeEvent(event)
