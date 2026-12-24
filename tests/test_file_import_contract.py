"""#140:事件同步扫描/冻结预览/真实写入取消，不依赖吞吐时间猜测。"""

import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import cell, wait_page
from PySide6.QtCore import QEventLoop, QThread, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QTabWidget, QWidget

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy
from file_toolbox.core import rename_execution
from file_toolbox.core.batch_rename import FileRenameService
from file_toolbox.gui.dialogs.excel_merge_tab import ExcelMergeTab
from file_toolbox.gui.dialogs.invoice_tab import InvoiceTab
from file_toolbox.gui.dialogs.markdown_tab import MarkdownConvertTab
from file_toolbox.gui.dialogs.pdf_sort_tab import PdfSortTab
from file_toolbox.gui.dialogs.pdf_tab import PDFGeneratorDialog
from file_toolbox.gui.dialogs.rename_tab import FileRenamerDialog
from file_toolbox.gui.dialogs.replace_tab import ContentReplaceDialog
from file_toolbox.gui.main_window import MainWindow
from file_toolbox.gui.workers.file_scan_worker import FileScanWorker
from file_toolbox.gui.workers.rename_worker import RenameExecuteWorker, RenamePreviewWorker
from file_toolbox.updater import UpdateCheckResult, UpdateCheckStatus


def until(predicate):
    loop = QEventLoop()
    poll = QTimer()
    timeout = QTimer()
    timeout.setSingleShot(True)
    expired = []
    poll.timeout.connect(lambda: loop.quit() if predicate() else None)
    timeout.timeout.connect(lambda: (expired.append(True), loop.quit()))
    poll.start(5)
    timeout.start(5000)
    loop.exec()
    assert not expired


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def isolated(app, tmp_path, monkeypatch):
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: QMessageBox.StandardButton.Ok)
    with use_data_root_policy(GuiDataRootPolicy(tmp_path / "data")):
        yield


@pytest.mark.parametrize(
    "page_type,suffix",
    [
        (FileRenamerDialog, ".txt"),
        (ContentReplaceDialog, ".txt"),
        (PDFGeneratorDialog, ".pdf"),
        (MarkdownConvertTab, ".md"),
        (InvoiceTab, ".xml"),
        (PdfSortTab, ".pdf"),
        (ExcelMergeTab, ".xlsx"),
    ],
)
def test_first_batch_can_switch_cancel_and_queue_new_directory(
    isolated, app, tmp_path, monkeypatch, page_type, suffix
):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    source = old / ("blocked" + suffix)
    source.write_text("synthetic")
    latest = new / ("latest" + suffix)
    latest.write_text("synthetic")
    entered = threading.Event()
    release = threading.Event()
    original_stat = Path.stat
    threads = []

    def held_stat(path, *args, **kwargs):
        if path == source:
            threads.append(QThread.currentThread())
            entered.set()
            assert release.wait(5)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", held_stat)
    page = page_type()
    if not isinstance(page, PDFGeneratorDialog):
        assert page.ui.list_files.uniformItemSizes()
    tabs = QTabWidget()
    tabs.addTab(page, "导入")
    tabs.addTab(QWidget(), "其他")
    if isinstance(page, (FileRenamerDialog, ContentReplaceDialog, PDFGeneratorDialog)):
        supported = page._is_file_supported
    else:
        supported = page._is_source
    inserted_threads = []
    page._file_model.rowsInserted.connect(
        lambda *_: inserted_threads.append(QThread.currentThread())
    )
    page._queue_import([], supported, old)
    worker = page._task.worker
    try:
        until(entered.is_set)
        assert isinstance(worker, FileScanWorker)
        assert worker.parent() is page and worker.isRunning()
        assert page._file_model.rowCount() == 0
        switched = []
        QTimer.singleShot(0, lambda: (tabs.setCurrentIndex(1), switched.append(True)))
        until(lambda: bool(switched))
        assert tabs.currentIndex() == 1
        page._invalidate_import()  # 清空发起取消，后台不可中断调用仍准确等待。
        assert page._task.worker is worker
        page._queue_import([], supported, new)
        assert page._task.worker is worker and bool(page._import_pending)
        release.set()
        wait_page(page)
        assert page._file_model.files == [latest]
        assert source not in page._file_model.files
        assert threads and all(t != app.thread() for t in threads)
        assert inserted_threads and all(t == app.thread() for t in inserted_threads)
    finally:
        release.set()
        page._task.cancel()
        wait_page(page)
        tabs.close()


def test_scan_error_is_diagnosable_and_close_rejects_late_batch(isolated, tmp_path, monkeypatch):
    page = MarkdownConvertTab()
    source = tmp_path / "blocked.md"
    source.write_text("synthetic")
    entered, release = threading.Event(), threading.Event()
    original_stat = Path.stat

    def denied(path, *args, **kwargs):
        if path == source:
            entered.set()
            assert release.wait(5)
            raise PermissionError("controlled denied")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    page._add_paths([source])
    try:
        until(entered.is_set)
        release.set()
        wait_page(page)
        assert page._import_error_count == 1 and "controlled denied" in page._last_import_error
        assert "controlled denied" in page.ui.lbl_status.text()
        entered.clear()
        release.clear()
        page._add_paths([source])
        until(entered.is_set)
        event = QCloseEvent()
        page.closeEvent(event)
        assert not event.isAccepted() and page._task.close_pending
        release.set()
        until(lambda: page._task.worker is None)
        assert page._file_model.files == []
    finally:
        release.set()
        page._task.cancel()
        until(lambda: page._task.worker is None)


def test_rename_preview_freezes_nested_params_and_rejects_stale_input(
    isolated, tmp_path, monkeypatch
):
    page = FileRenamerDialog()
    source = tmp_path / "abc.txt"
    source.write_text("payload")
    page.selected_files = [source]
    page.operations = [{"type": "delete_chars", "params": {"value": 1}}]
    entered, release = threading.Event(), threading.Event()
    original_validate = page._svc.validate_operations
    observed = []

    def held_validate(operations):
        observed.append(operations)
        entered.set()
        assert release.wait(5)
        return original_validate(operations)

    monkeypatch.setattr(page._svc, "validate_operations", held_validate)
    page._do_refresh_preview()
    worker = page.worker
    try:
        until(entered.is_set)
        assert isinstance(worker, RenamePreviewWorker)
        page.operations[0]["params"]["value"] = 2
        assert worker.operations[0]["params"]["value"] == 1
        release.set()
        wait_page(page)
        assert page.operations[0]["params"]["value"] == 2
        assert observed[0][0]["params"]["value"] == "1"  # 校验只规范化worker快照。
        assert cell(page.ui.table_preview, 0, 1) == "c.txt"
        assert page._preview_snapshot == (page.selected_files, page.operations)

        # 确认框内输入被修改，已展示映射不能被提交。
        def change_during_confirmation(*args, **kwargs):
            page.operations[0]["params"]["value"] = 1
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(QMessageBox, "question", change_during_confirmation)
        page._execute()
        assert page.worker is None and source.read_text() == "payload"
        assert not (tmp_path / "c.txt").exists()
    finally:
        release.set()
        page._task.cancel()
        wait_page(page)


def test_rename_cancel_keeps_success_history_and_safe_undo(isolated, tmp_path, monkeypatch):
    page = FileRenamerDialog()
    source = tmp_path / "a.txt"
    second = tmp_path / "b.txt"
    source.write_text("first")
    second.write_text("second")
    page.selected_files = [source, second]
    page.operations = [{"type": "add_prefix", "params": {"text": "done_"}}]
    page._history = JsonHistoryStore(tmp_path / "history")
    page._svc = FileRenameService(page._history)
    page._do_refresh_preview()
    wait_page(page)
    entered, release = threading.Event(), threading.Event()
    original_rename = rename_execution.rename_no_replace
    calls = []

    def held_rename(old, new):
        calls.append(QThread.currentThread())
        original_rename(old, new)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(rename_execution, "rename_no_replace", held_rename)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    preview_starts = []
    original_preview = RenamePreviewWorker.run

    def record_preview(worker):
        preview_starts.append(worker)
        original_preview(worker)

    monkeypatch.setattr(RenamePreviewWorker, "run", record_preview)
    page._execute()
    worker = page.worker
    results = []
    assert isinstance(worker, RenameExecuteWorker)
    worker.execute_ok.connect(results.append)
    try:
        until(entered.is_set)
        assert worker.isRunning()
        page._on_cancel()
        assert page.worker is worker and not page.ui.btn_execute.isEnabled()
        page._execute()
        assert page.worker is worker
        release.set()
        wait_page(page)
        settled = []
        QTimer.singleShot(250, lambda: settled.append(True))
        until(lambda: bool(settled))
        assert not preview_starts
        assert page._preview_snapshot is None
        assert results[0].cancelled and results[0].successful == {
            source: source.with_name("done_a.txt")
        }
        assert page.selected_files == [source.with_name("done_a.txt"), second]
        assert second.read_text() == "second"
        assert calls and all(t != QApplication.instance().thread() for t in calls)
        records = page._history.get_records("rename")
        assert len(records) == 1 and len(records[0]["data"]["rename_map"]) == 1
        monkeypatch.setattr(rename_execution, "rename_no_replace", original_rename)
        undo = page._svc.undo_record(records[0]["id"])
        assert undo.count == 1 and not undo.messages
        assert source.read_text() == "first" and second.read_text() == "second"
    finally:
        release.set()
        page._task.cancel()
        wait_page(page)


def test_cancel_interrupts_rename_preflight_before_all_stats(tmp_path, monkeypatch):
    files = [tmp_path / f"a{i}.txt" for i in range(20)]
    for path in files:
        path.write_text("synthetic")
    cancelled = threading.Event()
    visited = []
    original_stat = Path.stat

    def stop_after_first_stat(path, *args, **kwargs):
        if path in files:
            visited.append(path)
            cancelled.set()
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stop_after_first_stat)
    result = FileRenameService().execute_rename_result(
        {path: path.with_name("done_" + path.name) for path in files}, cancelled.is_set
    )
    assert result.cancelled and not result.successful
    assert len(visited) == 1 and all(path.exists() for path in files)


def test_scan_parent_and_finished_queue_block_update(isolated, tmp_path, monkeypatch):
    owner = MainWindow()
    assert owner.navigate_to("rename")
    owner._on_update_checked(UpdateCheckResult(UpdateCheckStatus.AVAILABLE, "9.9.9"))
    page = owner._rename_tab
    source = tmp_path / "a.txt"
    source.write_text("synthetic")
    entered, release = threading.Event(), threading.Event()
    original_stat = Path.stat

    def held(path, *args, **kwargs):
        if path == source:
            entered.set()
            assert release.wait(5)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", held)
    page._queue_import([source], page._is_file_supported)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    worker = page.worker
    try:
        until(entered.is_set)
        assert owner._running_business_workers() == [worker]
        owner._start_download()
        assert warnings and owner._download_request is None
        release.set()
        assert worker.wait(5000)
        # OS线程已退出但finished尚未消费时仍禁止更新/下一轮。
        assert page.worker is worker and worker in owner._running_business_workers()
        owner._start_download()
        assert len(warnings) == 2
        wait_page(page)
        assert page.worker is None and not owner._running_business_workers()
    finally:
        release.set()
        page._task.cancel()
        wait_page(page)
        owner.close()


@pytest.mark.parametrize("finished_in_queue", [False, True])
def test_main_close_suppresses_late_result_dialog_and_queued_scan(
    isolated, tmp_path, monkeypatch, finished_in_queue
):
    source = tmp_path / "queued.txt"
    source.write_text("synthetic")
    window = MainWindow()
    assert window.navigate_to("rename")
    page = window._rename_tab
    window.show()
    entered, release = threading.Event(), threading.Event()
    dialogs, cancelled, started, cleaned = [], [], [], []

    class HeldBusiness(QThread):
        result = Signal(object)

        def cancel(self):
            cancelled.append(True)
            self.requestInterruption()

        def run(self):
            entered.set()
            assert release.wait(5)
            self.result.emit(rename_execution.RenameResult(cancelled=True))

    worker = HeldBusiness(page)
    worker.result.connect(page._on_execute_ok)
    worker.finished.connect(page._on_worker_finished)
    page._task.track(worker)
    page._task.on_worker_tracked = lambda worker: started.append(type(worker).__name__)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: dialogs.append(args))
    original_close = page.closeEvent

    def cleanup(event):
        cleaned.append(True)
        original_close(event)

    monkeypatch.setattr(page, "closeEvent", cleanup)
    worker.start()
    try:
        assert entered.wait(5)
        page._queue_import([source], page._is_file_supported)
        assert len(page._import_pending) == 1
        if finished_in_queue:
            release.set()
            assert worker.wait(5000) and page.worker is worker
        assert not window.close() and not window.close()
        assert page._task.close_pending and cleaned == [] and cancelled == [True]
    finally:
        release.set()
        until(lambda: not window.isVisible())
    window.close()  # 已排队的自动续关或重复关闭不能再执行页面清理。
    assert dialogs == started == []
    assert cleaned == cancelled == [True]
    assert page.worker is None and not page._import_pending
    assert source.read_text() == "synthetic"


def test_pdf_parameter_edit_reuses_metadata_and_model(isolated, tmp_path, monkeypatch):
    page = PDFGeneratorDialog()
    source = tmp_path / "a.pdf"
    source.write_text("synthetic")
    page.selected_files = [source]
    page._do_refresh_preview()
    wait_page(page)
    before = cell(page.ui.table_files, 0, 2)
    resets = []
    page.ui.table_files.model().modelReset.connect(lambda: resets.append(True))

    def unexpected_stat(*args, **kwargs):
        raise AssertionError("参数变更不得重新stat源文件")

    monkeypatch.setattr(Path, "stat", unexpected_stat)
    page.ui.radio_merge.setChecked(True)
    page.ui.edit_merge_filename.setText("new.pdf")
    page._do_refresh_preview()
    assert page.worker is None and not resets
    assert cell(page.ui.table_files, 0, 1) == "new.pdf"
    assert cell(page.ui.table_files, 0, 2) == before and before


def test_rename_close_waits_for_actual_write_and_preserves_success(isolated, tmp_path, monkeypatch):
    page = FileRenamerDialog()
    source = tmp_path / "a.txt"
    source.write_text("synthetic")
    page.selected_files = [source]
    page.operations = [{"type": "add_prefix", "params": {"text": "done_"}}]
    page._do_refresh_preview()
    wait_page(page)
    entered, release = threading.Event(), threading.Event()
    original = rename_execution.rename_no_replace

    def held(old, new):
        original(old, new)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(rename_execution, "rename_no_replace", held)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    messages = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: messages.append(args))
    page._execute()
    worker = page.worker
    try:
        until(entered.is_set)
        event = QCloseEvent()
        page.closeEvent(event)
        assert not event.isAccepted() and page._task.close_pending
        assert page.worker is worker and worker.isRunning()
        release.set()
        until(lambda: page.worker is None)
        assert source.with_name("done_a.txt").read_text() == "synthetic"
        assert not source.exists() and not messages
        assert len(page._history.get_records("rename")) == 1
        assert not page._import_pending
    finally:
        release.set()
        page._task.cancel()
        until(lambda: page.worker is None)


def test_scan_applies_one_model_notification_per_batch(isolated, tmp_path, monkeypatch, app):
    page = FileRenamerDialog()
    files = [tmp_path / f"a{i}.txt" for i in range(130)]
    for path in files:
        path.write_text("synthetic")
    entered, release = threading.Event(), threading.Event()
    original = Path.stat

    def held(path, *args, **kwargs):
        if path == files[64]:
            entered.set()
            assert release.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", held)
    notifications = []
    page._file_model.rowsInserted.connect(
        lambda parent, first, last: notifications.append((first, last, QThread.currentThread()))
    )
    page._queue_import(files, page._is_file_supported)
    try:
        until(lambda: entered.is_set() and page._file_model.rowCount() == 64)
        assert notifications == [(0, 63, app.thread())]
        assert page._task.busy
        page._task.cancel()
        release.set()
        wait_page(page)
        assert page.selected_files == files[:64]
        assert notifications == [(0, 63, app.thread())]
    finally:
        release.set()
        page._task.cancel()
        wait_page(page)


def test_invoice_explicit_paths_keep_duplicates_without_file_checks(
    isolated, tmp_path, monkeypatch
):
    page = InvoiceTab()
    path = tmp_path / "missing.unsupported"
    from PySide6.QtWidgets import QFileDialog

    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: ([str(path)] * 2, ""))

    def forbidden(*args, **kwargs):
        raise AssertionError("发票显式选择原本不查存在")

    monkeypatch.setattr(Path, "stat", forbidden)
    page._add_files()
    wait_page(page)
    assert page._files == [path, path]
    assert page._import_error_count == 0


def test_plan_same_parent_avoids_resolve_but_alias_still_resolves(tmp_path, monkeypatch):
    source = tmp_path / "a.txt"
    source.write_text("synthetic")
    original = Path.resolve
    calls = []

    def record(path, *args, **kwargs):
        calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", record)
    target = tmp_path / "done.txt"
    assert rename_execution.plan_mapping({source: target})[source].state.value.startswith("✓")
    assert not calls
    alias = tmp_path / "nested"
    alias.mkdir()
    target_alias = alias / ".." / "done.txt"
    assert rename_execution.plan_mapping({source: target_alias})[source].state.value.startswith("✓")
    assert calls == [source.parent, target_alias.parent]


def test_rename_reuses_one_stat_per_plan_and_refreshes_stale_metadata(
    isolated, tmp_path, monkeypatch
):
    source = tmp_path / "a.txt"
    source.write_text("synthetic")
    page = FileRenamerDialog()
    page.selected_files = [source]
    page.operations = [{"type": "add_prefix", "params": {"text": "done_"}}]
    original_stat = Path.stat
    metadata_stats = []

    def record(path, *args, **kwargs):
        if path == source:
            metadata_stats.append(QThread.currentThread())
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", record)
    try:
        page._do_refresh_preview()
        wait_page(page)
        assert len(metadata_stats) == 1
        assert metadata_stats[0] != QApplication.instance().thread()
        assert cell(page.ui.table_preview, 0, 2) == "9 B"
        assert page._file_metadata[source].size == "9 B"
        source.write_bytes(b"externally updated")
        page._do_refresh_preview()
        wait_page(page)
        assert len(metadata_stats) == 2
        assert all(thread != QApplication.instance().thread() for thread in metadata_stats)
        assert cell(page.ui.table_preview, 0, 2) == "18 B"
    finally:
        page._task.cancel()
        wait_page(page)
        page.close()


def test_rename_preflight_cancel_does_not_start_another_preview(isolated, tmp_path, monkeypatch):
    source = tmp_path / "a.txt"
    source.write_text("synthetic")
    page = FileRenamerDialog()
    page.selected_files = [source]
    page.operations = [{"type": "add_prefix", "params": {"text": "done_"}}]
    page._do_refresh_preview()
    wait_page(page)
    entered, release = threading.Event(), threading.Event()
    original_plan = rename_execution.plan_mapping
    original_preview = RenamePreviewWorker.run
    preview_starts = []

    def held_plan(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_plan(*args, **kwargs)

    def record_preview(worker):
        preview_starts.append(worker)
        original_preview(worker)

    monkeypatch.setattr(rename_execution, "plan_mapping", held_plan)
    monkeypatch.setattr(RenamePreviewWorker, "run", record_preview)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    try:
        page._execute()
        worker = page.worker
        assert isinstance(worker, RenameExecuteWorker)
        results = []
        worker.execute_ok.connect(results.append)
        until(entered.is_set)
        page._on_cancel()
        assert page.worker is worker and worker.isRunning()
        release.set()
        wait_page(page)
        settled = []
        QTimer.singleShot(250, lambda: settled.append(True))
        until(lambda: bool(settled))
        assert results[0].cancelled and not results[0].successful
        assert not preview_starts and page.worker is None
        assert page._preview_snapshot is None
        assert not page._preview_timer.isActive()
        assert page.selected_files == [source] and source.read_text() == "synthetic"
        assert not page._history.get_records("rename")
    finally:
        release.set()
        page._task.cancel()
        wait_page(page)
        page.close()


@pytest.mark.parametrize("timestamp", [1e30, float("nan")])
@pytest.mark.parametrize("folder_scan", [False, True])
def test_invalid_timestamp_keeps_pending_file_and_later_candidates(
    isolated, tmp_path, monkeypatch, timestamp, folder_scan
):
    files = [tmp_path / f"stamp{i}.txt" for i in range(3)]
    for path in files:
        path.write_text("synthetic")
    original = Path.stat

    def bad_time(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path == files[1]:
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_mtime=timestamp)
        return info

    monkeypatch.setattr(Path, "stat", bad_time)
    parent = QWidget()
    worker = FileScanWorker(
        0,
        [] if folder_scan else files,
        tmp_path if folder_scan else None,
        False,
        lambda p: p.suffix == ".txt",
        [],
        False,
        True,
        True,
        parent,
    )
    batches, errors = [], []
    worker.batch.connect(lambda generation, batch: batches.extend(batch))
    worker.failed.connect(lambda generation, message: errors.append(message))
    worker.run()
    assert {item.path for item in batches} == set(files)
    item = next(item for item in batches if item.path == files[1])
    assert item.size == "9 B" and item.modified == "未知" and item.error
    assert len(errors) == 1 and str(files[1]) in errors[0]
    parent.close()


@pytest.mark.parametrize("timestamp", [1e30, float("nan")])
def test_rename_uncached_invalid_timestamp_preserves_preview(
    isolated, tmp_path, monkeypatch, timestamp
):
    source = tmp_path / "timestamp.txt"
    source.write_text("synthetic")
    original = Path.stat

    def bad_time(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path == source:
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_mtime=timestamp)
        return info

    parent = QWidget()
    service = FileRenameService(JsonHistoryStore(tmp_path / "history"))
    worker = RenamePreviewWorker(
        service, [source], [{"type": "add_prefix", "params": {"text": "new_"}}], {}, parent
    )
    results, errors = [], []
    worker.preview_ok.connect(lambda plan, rows: results.append(rows))
    worker.failed.connect(errors.append)
    monkeypatch.setattr(Path, "stat", bad_time)
    worker.run()
    assert not errors and len(results) == 1
    assert results[0][0][0][2:4] == ["9 B", "未知"]
    parent.close()


def test_partial_directory_scan_preserves_pending_rows_and_reports_failure(
    isolated, tmp_path, monkeypatch
):
    source = tmp_path / "可读.md"
    source.write_text("ok")
    page = MarkdownConvertTab()
    history = []
    page._task.observe_session("markdown_convert", history.append)
    original = Path.iterdir

    def interrupted(folder):
        if folder == tmp_path:
            yield source
            raise PermissionError("目录已断开")
        yield from original(folder)

    monkeypatch.setattr(Path, "iterdir", interrupted)
    page._queue_import([], page._is_source, tmp_path)
    wait_page(page)
    assert page._files == [source]
    assert "目录已断开" in page.ui.lbl_status.text()
    assert history[-1].status == "部分失败" and "1 个文件" in history[-1].summary
    page.close()


def test_recursive_scan_reports_denied_subdirectory_and_continues(isolated, tmp_path, monkeypatch):
    import os

    denied = tmp_path / "受限"
    good = tmp_path / "其余"
    denied.mkdir()
    good.mkdir()
    file = good / "可读.md"
    file.write_text("ok")
    (denied / "不可读.md").write_text("blocked")
    original = os.scandir

    def restricted(folder):
        if str(folder) == str(denied):
            raise PermissionError(13, "无访问权限", str(folder))
        return original(folder)

    page = MarkdownConvertTab()
    monkeypatch.setattr(os, "scandir", restricted)
    page._queue_import([], page._is_source, tmp_path, recursive=True)
    wait_page(page)
    assert page._files == [file]
    assert "受限" in page.ui.lbl_status.text()
    page.close()


def test_unresolvable_previous_file_does_not_stop_append(isolated, tmp_path, monkeypatch):
    old, source = tmp_path / "旧.md", tmp_path / "新.md"
    page = MarkdownConvertTab()
    page._file_model.replace_paths([old])
    source.write_text("ok")
    original = Path.resolve

    def offline(path, *args, **kwargs):
        if path == old:
            raise OSError("原位置已离线")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", offline)
    page._add_paths([source, source])
    wait_page(page)
    assert page._files == [old, source]
    assert "原位置已离线" in page.ui.lbl_status.text()
    page.close()


def test_scan_error_burst_reports_one_summary_with_exact_count(isolated, tmp_path):
    parent = QWidget()
    missing = [tmp_path / f"丢失{i}.md" for i in range(200)]
    worker = FileScanWorker(2, missing, None, False, lambda p: True, [], False, True, True, parent)
    notifications = []
    worker.failed.connect(lambda generation, message: notifications.append((generation, message)))
    worker.run()
    assert worker.error_count == 200 and worker.scanned_count == 0
    assert len(notifications) == 1
    assert notifications[0][0] == 2 and str(missing[-1]) in notifications[0][1]
    parent.close()


def test_cancel_before_first_batch_does_not_claim_discarded_files(isolated, tmp_path):
    parent = QWidget()
    files = [tmp_path / "已读取.txt", tmp_path / "取消.txt"]

    def supported(path):
        if path == files[-1]:
            worker.cancel()
        return True

    worker = FileScanWorker(3, files, None, False, supported, [], False, False, False, parent)
    rows = []
    worker.batch.connect(lambda generation, batch: rows.extend(batch))
    worker.run()
    assert worker.cancellation_observed
    assert worker.scanned_count == len(rows) == 0
    parent.close()


def test_pdf_metadata_batch_ignores_replaced_input_in_same_row(isolated, tmp_path):
    page = PDFGeneratorDialog()
    old, new = tmp_path / "原件.pdf", tmp_path / "新件.pdf"
    old.write_text("old")
    page.selected_files = [old]
    page._do_refresh_preview()
    assert page.worker.wait(5000)
    # 扫描批次已排入 GUI 队列，此时用户切换为另一份输入。
    page.selected_files = [new]
    page._reset_preview_rows()
    wait_page(page)
    assert cell(page.ui.table_files, 0, 0) == new.name
    assert not cell(page.ui.table_files, 0, 2)
    page.close()


def test_dropped_folder_failure_preserves_other_files_and_skips_nested_items(
    isolated, tmp_path, monkeypatch
):
    parent = QWidget()
    blocked = tmp_path / "无法打开"
    folder = tmp_path / "材料"
    for directory in (blocked, folder, folder / "子目录"):
        directory.mkdir()
    duplicate = folder / "已导入.txt"
    keep = folder / "新文档.txt"
    explicit = tmp_path / "单独拖入.txt"
    for path in (duplicate, keep, explicit, folder / "子目录" / "深层.txt"):
        path.write_text("内容", encoding="utf-8")
    iterdir = Path.iterdir

    def limited(path):
        if path == blocked:
            raise PermissionError("没有读取权限")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", limited)
    worker = FileScanWorker(
        7,
        [blocked, folder, explicit, keep],
        None,
        False,
        lambda _: True,
        [duplicate],
        True,
        True,
        True,
        parent,
    )
    worker.expand_folders = True
    rows, failures = [], []
    worker.batch.connect(lambda generation, batch: rows.extend(batch))
    worker.failed.connect(lambda generation, error: failures.append((generation, error)))
    worker.run()
    assert [row.path for row in rows] == [keep, explicit]
    assert all(row.size and row.modified for row in rows)
    assert failures == [(7, f"{blocked}: 没有读取权限")]
    assert worker.scanned_count == 2 and worker.error_count == 1
    parent.close()


def test_recursive_import_reports_an_unreadable_branch_and_skips_invalid_aliases(
    isolated, tmp_path, monkeypatch
):
    parent = QWidget()
    root = tmp_path / "项目"
    root.mkdir()
    child = root / "资料"
    child.mkdir()
    keep = child / "有效.txt"
    keep.touch()
    invalid = root / "别名.txt"
    original_resolve = Path.resolve

    def walk(path, *, on_error):
        yield path, ["未授权", child.name], [invalid.name, "忽略.csv"]
        on_error(PermissionError("子目录不可读"))
        yield child, [], [keep.name]

    def resolve(path, **kwargs):
        if path == invalid:
            raise OSError("别名失效")
        return original_resolve(path, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(Path, "walk", walk)
    worker = FileScanWorker(
        8,
        [],
        root,
        True,
        lambda p: p.suffix == ".txt",
        [],
        True,
        True,
        True,
        parent,
    )
    rows, failures = [], []
    worker.batch.connect(lambda generation, batch: rows.extend(item.path for item in batch))
    worker.failed.connect(lambda generation, error: failures.append((generation, error)))
    worker.run()
    assert rows == [keep] and worker.error_count == 2
    assert failures == [(8, "子目录不可读")]
    parent.close()


def test_cancel_during_large_import_keeps_exactly_the_rows_already_delivered(isolated):
    parent = QWidget()
    files = [Path(f"材料-{i}.txt") for i in range(180)]
    worker = FileScanWorker(5, files, None, False, lambda _: True, [], False, False, False, parent)
    received = []

    def accept_first_batch(generation, items):
        received.extend(item.path for item in items)
        worker.cancel()

    worker.batch.connect(accept_first_batch)
    worker.run()
    assert worker.cancellation_observed and 0 < len(received) < len(files)
    assert received == files[: worker.scanned_count]
    assert not worker.error_count
    parent.close()


def test_scan_preserves_prior_files_when_directory_iterator_ends_in_error(
    isolated, tmp_path, monkeypatch
):
    parent = QWidget()
    source = tmp_path / "已读.txt"
    source.touch()

    def interrupted(path):
        yield source
        raise OSError("设备已移除")

    monkeypatch.setattr(Path, "iterdir", interrupted)
    worker = FileScanWorker(4, [], tmp_path, False, lambda _: True, [], False, False, True, parent)
    events = []
    worker.batch.connect(lambda generation, items: events.append([item.path for item in items]))
    worker.failed.connect(lambda generation, error: events.append(error))
    worker.run()
    assert events == [[source], "设备已移除"]
    parent.close()


def test_rename_workers_report_bad_rule_and_unavailable_target_without_writes(isolated, tmp_path):
    parent = QWidget()
    source = tmp_path / "文件.txt"
    source.write_text("内容", encoding="utf-8")
    invalid = [{"type": "delete_chars", "params": {"value": "-1"}}]
    worker = RenamePreviewWorker(FileRenameService(), [source], invalid, {}, parent)
    messages, plans = [], []
    worker.failed.connect(messages.append)
    worker.preview_ok.connect(lambda plan, rows: plans.append(plan))
    worker.run()
    assert not plans and len(messages) == 1 and "数量" in messages[0]
    target = tmp_path / "现有.txt"
    target.write_text("目标", encoding="utf-8")
    execution = RenameExecuteWorker(FileRenameService(), {source: target}, parent)
    results = []
    execution.execute_ok.connect(results.append)
    execution.failed.connect(messages.append)
    execution.run()
    assert len(messages) == 1 and len(results) == 1
    assert (
        source.read_text(encoding="utf-8") == "内容"
        and target.read_text(encoding="utf-8") == "目标"
    )
    parent.close()


def _similar_names(tmp_path):
    parents = ("İ", "i\u0307") if os.name == "nt" else ("甲", "乙")
    paths = [tmp_path / p / "复函.txt" for p in parents]
    for p, content in zip(paths, ("alpha", "beta"), strict=True):
        p.parent.mkdir()
        p.write_text(content)
    return paths


def _rename_preview(tmp_path, files):
    page = FileRenamerDialog()
    page.selected_files = files
    page.operations = [{"type": "add_prefix", "params": {"text": "done-"}}]
    page._history = JsonHistoryStore(tmp_path / "history")
    page._svc = FileRenameService(page._history)
    page._do_refresh_preview()
    wait_page(page)
    return page


def test_rename_distinct_folders_keep_both_files_and_retry_undo(isolated, tmp_path, monkeypatch):
    files = _similar_names(tmp_path)
    targets = [p.with_name("done-复函.txt") for p in files]
    page = _rename_preview(tmp_path, files)
    assert page.ui.table_preview.model().rowCount() == 2
    assert [cell(page.ui.table_preview, row, 0) for row in range(2)] == [
        f"{source.parent.name}/复函.txt" for source in files
    ]
    assert [p.read_text() for p in files] == ["alpha", "beta"]
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    page._execute()
    wait_page(page)
    assert list(map(str, page.selected_files)) == list(map(str, targets))
    assert [p.read_text() for p in targets] == ["alpha", "beta"]
    assert not any(p.exists() for p in files)
    (record,) = page._history.get_records("rename")
    assert record["data"]["rename_map"] == dict(
        zip(map(str, files), map(str, targets), strict=True)
    )
    files[1].write_text("existing")
    first = page._svc.undo_record(record["id"])
    assert first.count == 1 and first.errors
    assert files[0].read_text() == "alpha" and files[1].read_text() == "existing"
    assert targets[1].read_text() == "beta"
    files[1].rename(tmp_path / "existing.txt")
    second = page._svc.undo_record(record["id"])
    assert second.count == 1 and not second.messages
    assert [p.read_text() for p in files] == ["alpha", "beta"]
    assert not any(p.exists() for p in targets)


def test_rename_distinct_folders_locate_conflict_and_recheck_first(isolated, tmp_path, monkeypatch):
    files = _similar_names(tmp_path)
    targets = [p.with_name("done-复函.txt") for p in files]
    targets[1].write_text("existing")
    page = _rename_preview(tmp_path, files)
    page._next_issue()
    assert page.ui.list_files.currentIndex().row() == 1
    files[0].write_text("changed after preview")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    page._execute()
    wait_page(page)
    assert not targets[0].exists() and targets[1].read_text() == "existing"
    assert [p.read_text() for p in files] == ["changed after preview", "beta"]
    assert not page._history.get_records("rename")


def test_rename_distinct_folder_swap_during_confirmation_does_not_write(
    isolated, tmp_path, monkeypatch
):
    files = _similar_names(tmp_path)
    page = _rename_preview(tmp_path, files[:1])

    def change(*args):
        page.selected_files = files[1:]
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", change)
    page._execute()
    wait_page(page)
    assert not page._task.busy
    assert [p.read_text() for p in files] == ["alpha", "beta"]
    assert not page._history.get_records("rename")


def test_drop_rename_imports_both_distinct_sources_but_only_first_alias(
    isolated, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    first, second = _similar_names(tmp_path)
    relative = first.relative_to(tmp_path)
    page = FileRenamerDialog()
    page.operations = [{"type": "add_prefix", "params": {"text": "done-"}}]
    page._import_dropped([relative, first.parent, second, second])
    wait_page(page)
    assert list(map(str, page.selected_files)) == [str(relative), str(second)]
    assert page.ui.table_preview.model().rowCount() == 2
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    page._execute()
    wait_page(page)
    assert [p.with_name("done-复函.txt").read_text() for p in (first, second)] == ["alpha", "beta"]
    (record,) = page._history.get_records("rename")
    assert page._svc.undo_record(record["id"]).count == 2
    assert [first.read_text(), second.read_text()] == ["alpha", "beta"]
    page.close()


def test_drop_replace_retains_each_preview_version_through_worker(isolated, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first, second = _similar_names(tmp_path)
    page = ContentReplaceDialog()
    page.operations = [{"type": "simple_replace", "params": {"find": "a", "replace": "aa"}}]
    page._import_dropped([first, second, first.relative_to(tmp_path)])
    wait_page(page)
    assert list(map(str, page.selected_files)) == [str(first), str(second)]
    assert page.ui.table_preview.model().rowCount() == 2
    assert [first.read_text(), second.read_text()] == ["alpha", "beta"]
    first.write_text("changed-after-preview")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    page._execute()
    wait_page(page)
    assert [first.read_text(), second.read_text()] == ["changed-after-preview", "betaa"]
    assert [p.read_bytes() for p in page._svc._backup_dir.iterdir()] == [b"beta"]
    page.close()


def test_import_recovered_existing_file_is_not_appended(isolated, tmp_path, monkeypatch):
    page = MarkdownConvertTab()
    source = tmp_path / "Summary.md"
    source.write_text("one")
    page._file_model.replace_paths([source])
    original = Path.resolve
    calls = 0

    def resolve(path, *args, **kwargs):
        nonlocal calls
        if path == source:
            calls += 1
            if calls == 1:
                raise OSError("原件暂时离线")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    page._add_paths([source])
    wait_page(page)
    assert page._files == [source]
    assert "原件暂时离线" in page.ui.lbl_status.text()
    page.close()


def test_import_missing_manual_source_retains_error_row(isolated, tmp_path):
    parent = QWidget()
    missing = tmp_path / "待补收据.txt"
    worker = FileScanWorker(
        6, [missing], None, False, lambda p: True, [], True, False, True, parent
    )
    rows, errors = [], []
    worker.batch.connect(lambda generation, batch: rows.extend(batch))
    worker.failed.connect(lambda generation, error: errors.append(error))
    worker.run()
    assert [item.path for item in rows] == [missing]
    assert rows[0].error and len(errors) == 1 and str(missing) in errors[0]
    parent.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows 目录恢复后的大小写别名")
def test_rename_restored_alias_only_takes_one_number(isolated, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    source = tmp_path / "Combo.txt"
    alias = tmp_path / "COMBO.txt"
    second = tmp_path / "第二件.txt"
    page = FileRenamerDialog()
    page._history = JsonHistoryStore(tmp_path / "history")
    page._svc = FileRenameService(page._history)
    page.operations = [{"type": "add_prefix", "params": {"text": "复核-"}}]

    def select(files):
        monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: (list(map(str, files)), ""))
        page.ui.btn_select_files.click()
        wait_page(page)

    try:
        select([alias, source])
        assert len(page._preview_plan) == 2 and not page._ready_count
        source.write_text("alpha")
        second.write_text("beta")
        select([second])
        assert page._ready_count == 2 and len(page._preview_plan) == 2
        assert list(map(str, page.selected_files)) == [str(alias), str(second)]
        assert "重复" in page.ui.preview_hint.text()
        page.operations = [{"type": "add_number", "params": {"start": 1, "digits": 3}}]
        page.ui.btn_refresh_preview.click()
        wait_page(page)
        assert page._ready_count == 2 and "002" in page._preview_plan[second].target.name
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
        page._execute()
        wait_page(page)
        assert [p.read_text() for p in page.selected_files] == ["alpha", "beta"]
        (record,) = page._history.get_records("rename")
        assert len(record["data"]["rename_map"]) == 2
        undone = page._svc.undo_record(record["id"])
        assert undone.count == 2 and not undone.messages
        assert source.read_text() == "alpha" and second.read_text() == "beta"
        assert sorted(p.name for p in tmp_path.glob("*.txt")) == ["Combo.txt", "第二件.txt"]
    finally:
        page.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows 真实磁盘名和目录别名")
def test_rename_preview_reuses_confirmed_leaf_names(isolated, tmp_path, monkeypatch):
    from file_toolbox.gui.workers.file_scan_worker import ScannedFile

    files = []
    for name in ("甲", "乙"):
        folder = tmp_path / name
        folder.mkdir()
        for i in range(12):
            path = folder / f"流水-{i}.txt"
            path.write_text(name)
            files.append(path)
    metadata = {p: ScannedFile.from_stat(p, p.stat()) for p in files}
    parent = QWidget()
    worker = RenamePreviewWorker(
        FileRenameService(),
        files,
        [{"type": "add_number", "params": {"digits": 2}}],
        metadata,
        parent,
    )
    original = Path.resolve
    lookups = []

    def counted(path, *args, **kwargs):
        lookups.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)
    results = []
    worker.preview_ok.connect(lambda plan, rows: results.append((plan, rows)))
    worker.run()
    ((plan, rows),) = results
    assert len(plan) == len(rows) == len(files)
    assert [str(p) for p in plan] == list(map(str, files))
    assert all(entry.state == rename_execution.PlanState.READY for entry in plan.values())
    assert rows[0][0][0] == "甲/流水-0.txt" and rows[12][0][0] == "乙/流水-0.txt"
    assert len(lookups) <= 2 and all(p in (tmp_path / "甲", tmp_path / "乙") for p in lookups)
    parent.close()


def test_replace_confirms_only_the_files_in_the_refreshed_preview(isolated, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    alias, other = Path("甲.txt"), Path("乙.txt")
    alias.write_bytes(b"old")
    other.write_bytes(b"old ok")
    failed = Path("补件.txt")
    page = ContentReplaceDialog()
    page.operations = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]
    # 初选时两条入口尚未能合并，刷新预览时重新可读。
    page.selected_files = [alias, alias.absolute(), other, failed]
    asked = []

    def confirm(parent, title, body, *args):
        asked.append(body)
        alias.write_bytes(b"old changed")
        failed.write_bytes(b"old recovered")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    try:
        page.ui.btn_refresh_preview.click()
        wait_page(page)
        assert page.ui.table_preview.model().rowCount() == 3
        assert list(map(str, page.selected_files)) == list(map(str, [alias, other, failed]))
        assert "重复" in page.ui.preview_hint.text()
        page.ui.btn_execute.click()
        wait_page(page)
        (body,) = asked
        assert "预览 3 个" in body and "对 3 个文件" in body and "重新尝试" in body
        assert alias.read_bytes() == b"old changed"
        assert other.read_bytes() == b"new ok" and failed.read_bytes() == b"new recovered"
        assert sorted(p.read_bytes() for p in page._svc._backup_dir.iterdir()) == [
            b"old ok",
            b"old recovered",
        ]
    finally:
        page.close()


@pytest.mark.parametrize("append", [None, "new", "again"])
def test_merged_workbook_counts_rejoined_sources_once(isolated, tmp_path, make_xlsx, append):
    from contextlib import closing

    from openpyxl import load_workbook

    from file_toolbox.core.excel_merge import DEFAULT_OUTPUT_NAME

    first = make_xlsx("甲.xlsx", {"流水": [[740]]})
    second = make_xlsx("乙.xlsx", {"流水": [[230]]})
    (tmp_path / "入口").mkdir()
    alias = tmp_path / "入口" / ".." / first.name
    out = tmp_path / "待核"
    page = ExcelMergeTab()
    page.ui.edit_outdir.setText(str(out))
    # 等价于导入时两个目录不连通，执行前第一个入口恢复指向甲。
    page._file_model.replace_paths([alias, first, second])
    amounts = [740, 230]
    expected = [alias, second]
    if append:
        extra = first
        if append == "new":
            extra = make_xlsx("丙.xlsx", {"流水": [[30]]})
            amounts.append(30)
            expected.append(extra)
        page._add_paths([extra])
        wait_page(page)
        assert page._files == expected
        assert "重复" in page.ui.lbl_status.text()
    page.ui.btn_merge.click()
    wait_page(page)
    with closing(load_workbook(out / DEFAULT_OUTPUT_NAME, read_only=True)) as workbook:
        assert [sheet["A1"].value for sheet in workbook.worksheets] == amounts
    assert page._files == expected
    (record,) = page._history.get_records("excel_merge")
    assert record["data"]["file_count"] == len(expected)
    if not append:
        assert "重复" in page.ui.lbl_status.text()
    page.close()


def test_conversion_rechecks_rejoined_sources_before_writing(isolated, tmp_path):
    src = tmp_path / "流水.md"
    src.write_text("|单位|金额|\n|---|---|\n|甲|0007|\n", encoding="utf-8")
    (tmp_path / "入口").mkdir()
    alias = tmp_path / "入口" / ".." / src.name
    out = tmp_path / "交付"
    page = MarkdownConvertTab()
    page.ui.cmb_target.setCurrentIndex(1)
    page.ui.edit_outdir.setText(str(out))
    page._file_model.replace_paths([alias, src])
    page.ui.btn_convert.click()
    wait_page(page)
    assert list(out.iterdir()) == [out / "流水.xlsx"]
    assert page._files == [alias]
    assert "重复" in page.ui.lbl_status.text()
    page.close()


@pytest.mark.parametrize("handoff", [True, False])
def test_sort_rejoined_sources_keeps_chosen_folder_and_first_plan(
    isolated, tmp_path, make_text_pdf, handoff
):
    src = make_text_pdf("流水.pdf", ["No: 7", "No: 2"])
    (tmp_path / "入口").mkdir()
    alias = tmp_path / "入口" / ".." / src.name
    out = tmp_path / "本月交付"
    page = PdfSortTab()
    page.ui.edit_pattern.setText(r"No: (\d+)")
    page.ui.edit_outdir.setText(str(out))
    if handoff:
        page.accept_handoff(alias, object())
        page._file_model.append_paths([src])
        assert not page.ui.btn_sort.isEnabled()
        page.ui.btn_preview.click()
        wait_page(page)
        assert page.ui.table.model().rowCount() == 2
        assert page._approved_preview.inputs.files == (alias,)
        assert "重复" in page.ui.lbl_status.text()
        assert not out.exists()
    else:
        page._file_model.replace_paths([alias, src])
    page.ui.btn_sort.click()
    wait_page(page)
    assert page._files == [alias]
    assert list(out.iterdir()) == [out / "流水_排序.pdf"]
    assert not out.with_suffix(".pdf").exists()
    if handoff:
        assert not page.ui.btn_sort.isEnabled()
    page.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_rename_link_entry_cannot_hide_the_regular_file(isolated, tmp_path, monkeypatch, reverse):
    import stat

    from file_toolbox.common.file_utils import expand_files

    source = tmp_path / "原件.txt"
    link = tmp_path / "入口.txt"
    source.write_bytes(b"original")
    # 在不允许创建 Windows 文件链接的机器也验证链接的解析与 lstat 契约。
    link.write_bytes(b"link")
    resolve, inspect = Path.resolve, Path.stat

    def linked(path, *args, **kwargs):
        if path == link:
            if kwargs.get("follow_symlinks", True):
                return inspect(source, *args, **kwargs)
            info = inspect(link, *args, **kwargs)
            return os.stat_result((stat.S_IFLNK | 0o777, *info[1:]))
        return inspect(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", linked)
    monkeypatch.setattr(
        Path, "resolve", lambda p, *a, **k: source if p == link else resolve(p, *a, **k)
    )
    files = [source, link] if reverse else [link, source]
    assert expand_files(files, None, False) == files[:1]
    page = FileRenamerDialog()
    page.operations = [{"type": "add_prefix", "params": {"text": "已核-"}}]
    page._import_dropped([*files, source])
    wait_page(page)
    assert page.selected_files == files
    assert page._preview_plan[source].target == tmp_path / "已核-原件.txt"
    assert page._preview_plan[link].state == rename_execution.PlanState.INVALID
    assert page._ready_count == 1
    assert link.read_bytes() == b"link" and source.read_bytes() == b"original"
    page.close()


@pytest.mark.parametrize("recursive", [False, True])
def test_cancel_in_final_existing_selection_does_not_open_the_new_folder(
    isolated, tmp_path, monkeypatch, recursive
):
    host = QWidget()
    missing = tmp_path / "断开.txt"
    worker = FileScanWorker(
        1, [], tmp_path, recursive, lambda _: True, [missing], True, True, True, host
    )
    worker.recheck_existing = True
    opened = []
    realpath = os.path.realpath

    def cancel(path, *args, **kwargs):
        value = realpath(path, *args, **kwargs)
        if str(path) == str(missing) and not kwargs.get("strict", False):
            worker.cancel()
        return value

    def track(path, **kwargs):
        opened.append(path)
        return iter(())

    monkeypatch.setattr(os.path, "realpath", cancel)
    monkeypatch.setattr(Path, "walk" if recursive else "iterdir", track)
    worker.run()
    assert worker.cancellation_observed and not worker.scanned_count
    assert not opened
    host.close()


@pytest.mark.parametrize("timing", ["during_check", "after_check", "disconnected"])
@pytest.mark.parametrize("rule", ["add_number", "add_prefix"])
def test_rename_second_plan_reflects_the_final_input_check(
    isolated, tmp_path, monkeypatch, timing, rule
):
    monkeypatch.chdir(tmp_path)
    late, regular, other = Path("补交.txt"), Path("甲.txt"), Path("乙.txt")
    regular.write_bytes(b"740")
    other.write_bytes(b"230")
    first = [late, regular, other]
    expected = list(first)
    if timing == "after_check":
        # 选择时尚未核对别名。复查会合并乙，不能把随后到达的补交文件算进去。
        first.append(other.absolute())
    else:
        # 一份始终缺失的材料要求复核全批，复核前后文件总数不变。
        expected.append(Path("待收.txt"))
        first = list(expected)
        if timing == "disconnected":
            late.write_bytes(b"012")

    service = FileRenameService()
    original = service.plan_operations
    passes = []

    def change_between_passes(files, *args, **kwargs):
        passes.append(list(files))
        if len(passes) == 2 and timing == "after_check":
            late.write_bytes(b"012")
        plan = original(files, *args, **kwargs)
        if len(passes) == 1:
            if timing == "disconnected":
                late.rename("已取走.txt")
            if timing == "during_check":
                late.write_bytes(b"012")
        return plan

    monkeypatch.setattr(service, "plan_operations", change_between_passes)
    parent = QWidget()
    params = {"digits": 3} if rule == "add_number" else {"text": "已核-"}
    worker = RenamePreviewWorker(service, first, [{"type": rule, "params": params}], {}, parent)
    results = []
    worker.preview_ok.connect(lambda plan, rows: results.append((plan, rows)))
    worker.run()
    ((plan, rows),) = results
    assert list(plan) == worker.sources == expected
    assert len(rows) == len(expected)
    ready = [path for path in plan if plan[path].state == rename_execution.PlanState.READY]
    assert ready == ([late, regular, other] if timing == "during_check" else [regular, other])
    if timing != "during_check":
        assert plan[late].state == rename_execution.PlanState.INVALID
    assert plan[regular].target.name == ("甲[002].txt" if rule == "add_number" else "已核-甲.txt")
    assert plan[other].target.name == ("乙[003].txt" if rule == "add_number" else "已核-乙.txt")
    assert regular.read_bytes() == b"740" and other.read_bytes() == b"230"
    parent.close()


def test_rename_preview_rechecks_a_same_name_folder_lost_after_the_first_read(
    isolated, tmp_path, monkeypatch
):
    first, second = tmp_path / "先交", tmp_path / "后交"
    first.mkdir()
    second.mkdir()
    left, right = first / "复函.txt", second / "复函.txt"
    left.write_bytes(b"740")
    right.write_bytes(b"230")
    service = FileRenameService()
    original = service.plan_operations
    offline = tmp_path / "离线"

    def disconnect(*args, **kwargs):
        plan = original(*args, **kwargs)
        if not offline.exists():
            first.rename(offline)
        return plan

    monkeypatch.setattr(service, "plan_operations", disconnect)
    parent = QWidget()
    worker = RenamePreviewWorker(
        service, [left, right], [{"type": "add_number", "params": {"digits": 3}}], {}, parent
    )
    results = []
    worker.preview_ok.connect(lambda plan, rows: results.append(plan))
    worker.run()
    (plan,) = results
    assert plan[left].state == rename_execution.PlanState.INVALID
    assert plan[right].state == rename_execution.PlanState.READY
    assert plan[right].target == second / "复函[002].txt"
    assert (offline / left.name).read_bytes() == b"740" and right.read_bytes() == b"230"
    parent.close()


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("follow_links", [False, True])
def test_scan_repeated_alias_going_offline_keeps_only_genuine_error_rows(
    isolated, tmp_path, monkeypatch, existing, follow_links
):
    parent = QWidget()
    first, second = tmp_path / "甲.txt", tmp_path / "乙.txt"
    first.write_bytes(b"740")
    second.write_bytes(b"230")
    alias = tmp_path / "入口" / first.name
    missing = tmp_path / "待收.txt"
    files = [alias, alias, second, missing]
    worker = FileScanWorker(
        1,
        files if existing else [first, *files],
        None,
        False,
        lambda p: True,
        [first] if existing else [],
        True,
        False,
        True,
        parent,
    )
    worker.follow_file_links = follow_links
    original = worker._key
    seen = False

    def disconnect(path):
        nonlocal seen
        if path == alias and not seen:
            seen = True
            return original(first)
        return original(path)

    monkeypatch.setattr(worker, "_key", disconnect)
    rows = []
    worker.batch.connect(lambda generation, batch: rows.extend(batch))
    worker.run()
    assert [row.path for row in rows] == (
        [second, missing] if existing else [first, second, missing]
    )
    assert [row.path for row in rows if row.error] == [missing]
    assert [row.path.read_bytes() for row in rows if not row.error] == (
        [b"230"] if existing else [b"740", b"230"]
    )
    parent.close()


@pytest.mark.parametrize(
    ("sources", "scanned", "expected"),
    [
        ("ab", {0}, "ab"),
        ("aAb", {0, 1}, "ab"),
        ("aAb", {1}, "ab"),
        ("aAb", {0}, "aab"),
        ("aAb", set(), "aab"),
        ("ab", set(), "ab"),
    ],
)
def test_invoice_recheck_keeps_readable_aliases_and_explicit_repeats(
    isolated, tmp_path, monkeypatch, sources, scanned, expected
):
    from test_invoice_conflicts import _xml

    from file_toolbox.common import file_utils

    numbers = {"a": "99990000000000000001", "b": "99990000000000000002"}
    folder = tmp_path / "入口"
    folder.mkdir()
    original = _xml(tmp_path / "收件.xml", numbers["a"])
    alias = folder / ".." / original.name
    paths = {"a": alias, "A": original, "b": _xml(tmp_path / "乙.xml", numbers["b"])}
    tab = InvoiceTab()
    tab.ui.cmb_dedupe.setCurrentIndex(0)
    tab._file_model.replace_paths([paths[key] for key in sources])
    tab._scanned_rows = scanned.copy()
    resolve = file_utils.resolved_input

    def deny_one_spelling(path):
        if str(path) == str(alias):
            raise PermissionError("仅首个入口无法规范化")
        return resolve(path)

    monkeypatch.setattr(file_utils, "resolved_input", deny_one_spelling)
    tab.ui.btn_parse.click()
    wait_page(tab)
    assert tab._result and not tab._result.failed
    assert [inv.invoice_number for inv in tab._result.invoices] == [numbers[c] for c in expected]
    assert str(tab._files[0]) == str(alias) and tab._result_batch.file_count == len(expected)
    tab.close()


@pytest.mark.parametrize("folder", [True, False])
def test_invoice_selection_count_distinguishes_prior_results_from_new_inputs(
    isolated, tmp_path, folder
):
    from test_invoice_conflicts import _xml

    tab = InvoiceTab()

    def add(name, number):
        source = _xml(tmp_path / name / "票.xml", number)
        if folder:
            tab._queue_import([], tab._is_source, source.parent, False)
        else:
            tab._queue_import([source], lambda _: True, unchecked=True)
        wait_page(tab)

    add("甲", "99990000000000000001")
    assert "已选择 1 个文件" in tab.ui.lbl_status.text()
    tab.ui.btn_parse.click()
    wait_page(tab)
    first = tab._result
    add("乙", "99990000000000000002")
    status = tab.ui.lbl_status.text()
    assert "已选择 2 个文件" in status and "上次" in status and "重新解析" in status
    assert tab._result is first and tab.ui.btn_export.isEnabled()
    tab.ui.btn_parse.click()
    wait_page(tab)
    assert [inv.invoice_number for inv in tab._result.invoices] == [
        "99990000000000000001",
        "99990000000000000002",
    ]
    tab.close()
