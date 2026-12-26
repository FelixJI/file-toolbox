"""批处理对话框混入类 - 提供文件选择、预览、进度显示等公共功能。"""

import logging
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import cast

from PySide6.QtCore import QEvent, QObject, QThread, QTimer
from PySide6.QtWidgets import (
    QFileDialog,
    QListView,
    QListWidget,
    QMessageBox,
    QTableView,
    QTableWidget,
    QWidget,
)

from file_toolbox.common.file_utils import is_pdf_staging_dir
from file_toolbox.common.path_map import PathMap
from file_toolbox.gui.file_models import FileListModel, table_model
from file_toolbox.gui.task_lifecycle import TaskLifecycle
from file_toolbox.gui.workers.file_scan_worker import (
    FileScanWorker,
    RejoinedSources,
    ScannedFile,
    SourceWorker,
)


class _PreviewTimer(QTimer):
    """禁用页面时保留一个待预览请求，重新启用后再走正常防抖。"""

    def __init__(self, owner: QObject, task: TaskLifecycle, preview: Callable[[], None]) -> None:
        super().__init__(owner)
        self._owner = owner
        self._task = task
        self._preview = preview
        self._deferred = False
        self.setSingleShot(True)
        self.timeout.connect(self.dispatch)
        owner.installEventFilter(self)

    def dispatch(self) -> None:
        if self._task.closing:
            return
        if self._blocked():
            self._deferred = True
            return
        self._deferred = False
        self._preview()

    def stop(self) -> None:
        self._deferred = False
        super().stop()

    def _blocked(self) -> bool:
        return isinstance(self._task.worker, FileScanWorker) or (
            isinstance(self._owner, QWidget) and not self._owner.isEnabled()
        )

    def resume_if_deferred(self) -> None:
        if self._deferred and not self._task.closing and not self._blocked():
            self._deferred = False
            self.start()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.EnabledChange:
            self.resume_if_deferred()
        return super().eventFilter(watched, event)


class FileImportMixin:
    """七个文件入口的扫描队列，沿用页面唯一 TaskLifecycle。"""

    _task: TaskLifecycle
    _follow_file_links = True

    def _init_import(
        self,
        files: list[Path],
        view: QListView | None = None,
        full_path: bool = False,
        resolved: bool = False,
        check_files: bool = False,
        metadata: bool = False,
        recheck_existing: bool = False,
    ) -> None:
        self._import_files = files
        self._file_model = FileListModel(files, full_path, cast(QObject, self))
        if view is not None:
            view.setUniformItemSizes(True)
            view.setModel(self._file_model)
        # epoch仅由清空/取消废弃；追加请求排队，不使正在收尾的业务结果失效。
        self._import_generation = 0
        self._business_generation = 0
        self._import_pending: deque[FileScanWorker] = deque()
        self._import_changed = False
        self._import_resolved = resolved
        self._import_check_files = check_files
        self._import_metadata = metadata
        self._recheck_existing = recheck_existing
        self._file_metadata = PathMap[ScannedFile]()
        self._reset_import_errors()

    def _reset_import_errors(self) -> None:
        self._import_error_count = 0
        self._last_import_error = ""

    def _queue_import(
        self,
        paths: list[Path],
        supported: Callable[[Path], bool],
        folder: Path | None = None,
        recursive: bool = False,
        *,
        unchecked: bool = False,
        expand_folders: bool = False,
    ) -> None:
        if self._task.closing:
            return
        active = self._task.worker
        if not self._import_pending and (
            not isinstance(active, FileScanWorker) or active.cancel_requested
        ):
            self._reset_import_errors()
        worker = FileScanWorker(
            self._import_generation,
            paths,
            folder,
            recursive,
            supported,
            [],
            self._import_resolved and not unchecked,
            self._import_check_files and not unchecked,
            self._import_metadata and not unchecked,
            cast(QWidget, self),
        )
        worker.deduplicate = not unchecked
        worker.follow_file_links = self._follow_file_links
        worker.recheck_existing = self._recheck_existing and not unchecked
        worker.expand_folders = expand_folders
        self._import_pending.append(worker)
        self._resume_import()

    def _resume_import(self) -> bool:
        if self._task.closing:
            self._discard_import_queue()
            return False
        if self._task.busy or not self._import_pending:
            return False
        worker = self._import_pending.popleft()
        worker.existing = list(self._import_files)
        worker.batch.connect(self._on_import_batch)
        worker.failed.connect(self._on_import_error)
        worker.finished.connect(self._on_import_finished)
        self._task.track(worker, "扫描导入文件", cancel_action=self._cancel_import)
        self._import_busy(True)
        worker.start()
        return True

    def _on_import_batch(self, generation: int, batch: list[ScannedFile]) -> None:
        sender = cast(QObject, self).sender()
        if (
            sender is not self._task.worker
            or generation != self._import_generation
            or self._task.closing
        ):
            return
        self._import_changed = True
        self._file_metadata.update((item.path, item) for item in batch)
        self._file_model.append_paths([item.path for item in batch])
        self._task.report_progress(sender, 0, 0, f"列表中已有 {len(self._import_files)} 个文件")
        self._import_updated(batch)

    def _on_import_error(self, generation: int, message: str) -> None:
        worker = self._task.worker
        if (
            not isinstance(worker, FileScanWorker)
            or cast(QObject, self).sender() is not worker
            or generation != self._import_generation
            or self._task.closing
        ):
            return
        self._import_error_count += worker.error_count
        self._last_import_error = message
        logging.getLogger(type(self).__module__).warning(
            "扫描发生 %d 项错误，最后一项为 %s", worker.error_count, message
        )
        self._import_status(f"扫描失败: {message}")

    def _apply_rejoined_sources(self, change: RejoinedSources) -> None:
        count = len(change.original)
        # 追加扫描可能已交付后续行。清空、换批或旧任务晚到时不能写回旧路径。
        if list(map(str, self._import_files[:count])) == list(map(str, change.original)):
            self._file_model.replace_paths(change.kept + self._import_files[count:])

    def _sync_rechecked_sources(self) -> str:
        worker = cast(QObject, self).sender()
        if not isinstance(worker, SourceWorker) or worker.rejoined is None:
            return ""
        if self._accept_business_result() and not self._task.closing:
            self._apply_rejoined_sources(worker.rejoined)
        return "\n" + worker.rejoined.notice()

    def _report_scan_result(self, sender: QObject | None, worker: FileScanWorker) -> None:
        summary = f"扫描发现 {worker.scanned_count} 个文件。"
        if worker.error_count:
            summary += f"错误 {worker.error_count} 项：{worker.last_error}"
        self._task.report_result(
            sender,
            summary,
            success=not worker.error_count or worker.scanned_count > 0,
            partial=bool(worker.error_count),
            cancelled=worker.cancellation_observed,
        )

    def _on_import_finished(self) -> None:
        worker = self._task.worker
        if not isinstance(worker, FileScanWorker):
            return
        sender = cast(QObject, self).sender()
        cancelled = worker.cancel_requested
        current = worker.generation == self._import_generation
        change = worker.rejoined if current and not cancelled else None
        if change and self._task.accepts(sender) and not self._task.closing:
            self._apply_rejoined_sources(change)
        self._report_scan_result(sender, worker)
        if not self._task.finish(sender):
            return
        self._import_busy(False)
        if self._task.closing:
            self._discard_import_queue()
            return
        if cancelled and current:
            self._import_cancelled()
            self._discard_import_queue()
        if not self._resume_import():
            if current and not cancelled:
                self._after_import()
                self._after_import_queue_drained()
            self._import_changed = False
            if change:
                self._import_status(f"{self._import_summary()}\n{change.notice()}")
            elif self._import_error_count:
                self._import_status(self._import_summary())

    def _import_summary(self) -> str:
        result = f"已添加 {len(self._import_files)} 个文件"
        if self._import_error_count:
            result += (
                f"，扫描错误 {self._import_error_count} 项，最后一项为 {self._last_import_error}"
            )
        return result

    def _invalidate_import(self) -> None:
        self._import_generation += 1
        self._reset_import_errors()
        self._discard_import_queue()
        self._import_changed = False
        self._task.cancel()
        self._import_cancelled()
        self._file_metadata.clear()
        self._file_model.replace_paths([])

    def _discard_import_queue(self) -> None:
        while self._import_pending:
            self._import_pending.popleft().deleteLater()

    def _cancel_active(self) -> bool:
        if isinstance(self._task.worker, FileScanWorker):
            return self._cancel_import()
        return self._task.cancel()

    def _cancel_import(self) -> bool:
        # 仅第一次成功请求才废弃当前扫描的队列；之后追加的请求归新一批。
        if not isinstance(self._task.worker, FileScanWorker) or not self._task.cancel():
            return False
        self._import_generation += 1
        self._discard_import_queue()
        self._import_changed = False
        self._import_cancelled()
        return True

    def _import_cancelled(self) -> None:
        pass

    def _accept_business_result(self) -> bool:
        return self._task.accepts(cast(QObject, self).sender()) and (
            cast(QObject, self).sender() is None
            or self._business_generation == self._import_generation
        )

    def _import_updated(self, batch: list[ScannedFile]) -> None:
        self._import_status(f"已选择 {len(self._import_files)} 个文件")

    def _import_status(self, text: str) -> None:
        pass

    def _import_busy(self, busy: bool) -> None:
        pass

    def _after_import(self) -> None:
        pass

    def _after_import_queue_drained(self) -> None:
        pass


class BatchDialogMixin(FileImportMixin):
    """批处理对话框混入类，提供文件选择、预览刷新和工作线程管理功能"""

    SUPPORTED_FORMATS: set[str] = set()
    PREVIEW_DEBOUNCE_MS: int = 200  # 预览防抖(毫秒)

    # _stop_worker/_cleanup_batch_dialog 需要 logger。子类可显式提供(如
    # PDFGeneratorDialog 的模块级类属性);未提供时由 _init_batch_dialog 兜底,
    # 否则 closeEvent 清理会抛 AttributeError(旧版 FileRenamerDialog 即如此)。
    logger: logging.Logger

    @property
    def worker(self) -> QThread | None:
        return self._task.worker

    @worker.setter
    def worker(self, value: QThread | None) -> None:
        self._task.worker = value

    @property
    def selected_files(self) -> list[Path]:
        return self._selected_files

    @selected_files.setter
    def selected_files(self, files: list[Path]) -> None:
        if hasattr(self, "_file_model"):
            self._file_model.replace_paths(files)
        else:
            self._selected_files = files

    def _init_batch_dialog(self, *, resolved: bool = False) -> None:
        """初始化批处理对话框功能（在__init__中调用）"""
        # logger 兜底:实例属性而非 @property——property 与 Qt 元类在解释器退出期
        # GC 交互有堆损坏风险(见 pdf_tab 中放弃 LoggableMixin 的同类注释)。
        if not hasattr(self, "logger"):
            self.logger = logging.getLogger(type(self).__module__)
        self.selected_files = []
        self._import_auto_preview = True
        if not hasattr(self, "_task"):
            self._task = TaskLifecycle(cast(QWidget, self))
        self._init_import(self.selected_files, metadata=True, resolved=resolved)
        # 本 mixin 总是被混入 QDialog(本身是 QObject)。用 cast 如实表达
        # "运行期 self 即为 QWidget"这一契约,以满足 Qt API 的类型要求。
        self._preview_timer = _PreviewTimer(
            cast(QObject, self), self._task, self._do_refresh_preview
        )

    def _get_file_filter(self) -> str:
        """获取文件选择过滤器"""
        if self.SUPPORTED_FORMATS:
            formats = " ".join(f"*{ext}" for ext in sorted(self.SUPPORTED_FORMATS))
            return f"支持的文件 ({formats});;所有文件 (*.*)"
        return "所有文件 (*.*)"

    def _is_temp_file(self, file_path: Path) -> bool:
        """检查是否为临时文件（Word/Excel临时文件、.tmp文件等）"""
        name = file_path.name
        return (
            name.startswith("~")
            or file_path.suffix.lower() == ".tmp"
            or is_pdf_staging_dir(file_path.parent.name)
        )

    def _is_file_supported(self, file_path: Path) -> bool:
        """检查文件是否支持"""
        if self._is_temp_file(file_path):
            return False
        if not self.SUPPORTED_FORMATS:
            return True
        return file_path.suffix.lower() in self.SUPPORTED_FORMATS

    def _select_files(
        self, list_widget: QListView | QListWidget | None = None, auto_preview: bool = True
    ) -> None:
        """选择文件"""
        files, _ = QFileDialog.getOpenFileNames(
            cast(QWidget, self), "选择文件", "", self._get_file_filter()
        )
        if files:
            if isinstance(list_widget, QListView):
                list_widget.setModel(self._file_model)
                self._file_model.full_path = True
            self._prepare_import_preview(auto_preview)
            self._queue_import([Path(p) for p in files], self._is_file_supported)

    def _select_folder(
        self,
        list_widget: QListView | QListWidget | None = None,
        ask_recursive: bool = True,
        auto_preview: bool = True,
    ) -> None:
        """选择文件夹"""
        folder = QFileDialog.getExistingDirectory(cast(QWidget, self), "选择文件夹")
        if not folder:
            return

        folder_path = Path(folder)
        recursive = False

        if ask_recursive:
            reply = QMessageBox.question(
                cast(QWidget, self),
                "选择模式",
                "是否包含子文件夹中的文件？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            recursive = reply == QMessageBox.StandardButton.Yes

        if isinstance(list_widget, QListView):
            list_widget.setModel(self._file_model)
            self._file_model.full_path = True
        self._prepare_import_preview(auto_preview)
        self._queue_import([], self._is_file_supported, folder_path, recursive)

    def _import_updated(self, batch: list[ScannedFile]) -> None:
        self._update_status()

    def _prepare_import_preview(self, auto_preview: bool) -> None:
        active = self._task.worker
        if not self._import_pending and (
            not isinstance(active, FileScanWorker) or active.cancel_requested
        ):
            self._import_auto_preview = auto_preview
        elif auto_preview:
            self._import_auto_preview = True

    def _after_import(self) -> None:
        if self._import_auto_preview and self._import_changed:
            self._refresh_preview()

    def _after_import_queue_drained(self) -> None:
        # 无新增文件也要消费规则变更触发的预览，不能只依据 _import_changed。
        self._preview_timer.resume_if_deferred()

    def _import_cancelled(self) -> None:
        self._preview_timer.stop()

    def _import_status(self, text: str) -> None:
        ui = getattr(self, "ui", None)
        if ui is not None:
            ui.label_status.setText(text)

    def _import_busy(self, busy: bool) -> None:
        ui = getattr(self, "ui", None)
        if ui is not None:
            ui.btn_cancel.setVisible(busy)
            ui.btn_cancel.setEnabled(busy)

    def _clear_files(
        self,
        list_widget: QListView | QListWidget | None = None,
        table_widget: QTableView | QTableWidget | None = None,
    ) -> None:
        """清空文件列表"""
        self._preview_timer.stop()
        self._invalidate_import()
        if isinstance(table_widget, QTableWidget):
            table_widget.setRowCount(0)
        elif table_widget is not None:
            table_model(table_widget).replace_rows([])
        self._update_status()

    def _refresh_preview(self) -> None:
        """刷新预览（带防抖机制）"""
        self._preview_timer.stop()
        self._preview_timer.start(self.PREVIEW_DEBOUNCE_MS)

    def _do_refresh_preview(self) -> None:
        """执行刷新预览（子类必须实现）"""
        pass

    def _stop_worker(self, timeout_ms: int = 3000) -> None:
        """请求工作线程协作停止(cancel),不阻塞 GUI 线程、不强制终止。

        线程引用的清空与 deleteLater 只由真实 finished(TaskLifecycle.finish)消费:
        这里既不清引用,也不断开 worker 信号——清理期间线程可能仍在收尾(尤其持
        COM 的 worker),断开信号会让 finished 无法投递回页面,terminate/同步 wait
        则可能泄漏 Office 进程或冻结关闭。业务 worker 无事件循环,quit() 是 no-op,
        不再调用。保留 timeout_ms 兼容已有调用，GUI 线程始终不阻塞等待。
        """
        worker = self.worker
        if worker is None or not worker.isRunning():
            return
        self._task.cancel()

    def _update_status(self) -> None:
        """文件列表变更后的钩子(选择/清空文件后由 mixin 自动调用)。

        默认空实现;子类按需覆盖(如更新"已选择 N 个文件"标签)。
        旧实现需在每个子类里重写 _select_files/_select_folder/_clear_files
        仅为了转发到本方法 —— 现在子类只需实现这一个钩子。
        """
        pass

    def _cleanup_batch_dialog(self) -> None:
        """清理批处理对话框资源（在closeEvent中调用）"""
        self._preview_timer.stop()
        self._discard_import_queue()
        self._stop_worker()
        self.logger.debug("%s 已停止预览并清空导入队列", type(self).__name__)
