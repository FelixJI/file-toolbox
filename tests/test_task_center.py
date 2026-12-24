"""#200: 受控 worker、真实 Qt 投递和临时配置/结果，不访问网络或 Office。"""

import json
from pathlib import Path
from threading import Event

import pytest

pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import cell, wait_page
from PySide6.QtCore import QCoreApplication, QEvent, Qt, QThread, Signal
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox, QVBoxLayout, QWidget
from shiboken6 import isValid
from test_file_import_contract import until

from file_toolbox.common import settings
from file_toolbox.common.tool_registry import TOOL_SPECS, ToolCategory
from file_toolbox.core.batch_replace.types import ReplaceOperationType
from file_toolbox.core.excel_merge import MergedSheet, MergeResult
from file_toolbox.core.invoice import service as invoice_service
from file_toolbox.core.markdown_convert import ConversionItem, ConversionResult
from file_toolbox.core.pdf_sort import SortResult
from file_toolbox.core.plan_schedule.types import InvalidRow, ScheduleResult
from file_toolbox.gui import main_window
from file_toolbox.gui.dialogs.history_dialog import HistoryDialog
from file_toolbox.gui.home_preferences import PREFERENCE_KEY
from file_toolbox.gui.selftest_driver import SelftestUpdateCoordinator
from file_toolbox.gui.task_lifecycle import TaskLifecycle, TaskOutcome
from file_toolbox.gui.workers.file_scan_worker import FileScanWorker, ScannedFile


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main_window, "is_packaged_runtime", lambda: False)
    messages, windows, gates = [], [], []

    def message(kind):
        def show(_parent, title, text):
            assert QThread.currentThread() == app.thread()
            messages.append((kind, title, text))
            return QMessageBox.StandardButton.Ok

        return show

    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, message(kind))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)

    def make():
        win = main_window.MainWindow(SelftestUpdateCoordinator())
        windows.append(win)
        win.resize(950, 640)
        win.show()
        win.activateWindow()
        app.processEvents()
        return win

    def gate():
        point = Event()
        gates.append(point)
        return point

    yield make, gate, messages
    for point in gates:
        point.set()
    for win in reversed(windows):
        if not win.close():
            until(lambda window=win: window._close_finished)


def latest(win, tool):
    return next(run for run in reversed(win._session_tasks.values()) if run.tool_id == tool)


def finish(worker):
    assert worker.wait(5000)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)


def arm_replace(page, source):
    page.selected_files = [source]
    page.operations = [
        {
            "type": ReplaceOperationType.SIMPLE_REPLACE.value,
            "params": {"find": "old", "replace": "new"},
        }
    ]


def test_cancelled_replace_preview_does_not_render_an_older_rule(workspace, monkeypatch):
    make, gate, _ = workspace
    win = make()
    win.navigate_to("replace")
    page = win._replace_tab
    source = Path("input.txt")
    arm_replace(page, source)
    entered, release = Event(), gate()

    def preview(files, operations, **_):
        result = {files[0]: {"match_count": 1, "status": operations[0]["params"]["find"]}}
        entered.set()
        assert release.wait(5)
        return result  # 模拟不可中断的最后一份文件，未观察到取消请求。

    monkeypatch.setattr(page._svc, "preview_replace", preview)
    monkeypatch.setattr(page, "_prompt_params", lambda *_: {"find": "other", "replace": "new"})
    page._do_refresh_preview()
    worker = page.worker
    assert entered.wait(5)
    page._refresh_operation_list()
    page.ui.list_operations.setCurrentRow(0)
    page._edit_operation()
    assert page.operations[0]["params"]["find"] == "other"
    win._navigation._tasks.click()
    assert win._task_center.progress.maximum() == 0
    win._task_center.btn_cancel.click()
    assert worker._cancel
    release.set()
    finish(worker)
    wait_page(page)
    assert "未应用到当前预览" in latest(win, "replace").summary
    assert page.ui.table_preview.model().rowCount() == 0


@pytest.mark.parametrize("clear", [False, True])
def test_replace_file_changes_remove_old_preview_even_if_scan_is_cancelled(
    workspace, monkeypatch, clear
):
    make, gate, _ = workspace
    win = make()
    win.navigate_to("replace")
    page = win._replace_tab
    old, added = Path("a.txt"), Path("b.txt")
    arm_replace(page, old)
    monkeypatch.setattr(
        page._svc, "preview_replace", lambda *_a, **_k: {old: {"match_count": 1, "status": "就绪"}}
    )
    page._do_refresh_preview()
    finish(page.worker)
    model = page.ui.table_preview.model()
    assert model.rowCount() == 1
    if clear:
        page.ui.btn_clear_files.click()
        assert model.rowCount() == 0
    release = gate()

    def scan(worker):
        worker.batch.emit(worker.generation, [ScannedFile(added)])
        assert release.wait(5)

    monkeypatch.setattr(FileScanWorker, "run", scan)
    page._queue_import([added], page._is_file_supported)
    until(lambda: added in page.selected_files)
    worker = page.worker
    win._navigation._tasks.click()
    win._task_center.btn_cancel.click()
    release.set()
    finish(worker)
    assert page.selected_files == ([added] if clear else [old, added])
    assert model.rowCount() == 0


@pytest.mark.parametrize(
    "suffix,file_count,expected",
    [
        (".docx", 1, TaskOutcome.SUCCEEDED),
        (".xlsx", 1, TaskOutcome.SUCCEEDED),
        (".docx", 2, TaskOutcome.CANCEL_UNCERTAIN),
        (".txt", 2, TaskOutcome.CANCELLED),
    ],
)
def test_replace_cancel_uses_completed_write_evidence(
    workspace, monkeypatch, suffix, file_count, expected
):
    make, gate, messages = workspace
    win = make()
    win.navigate_to("replace")
    page = win._replace_tab
    arm_replace(page, Path(f"source{suffix}"))
    page.selected_files = [Path(f"input{i}{suffix}") for i in range(file_count)]
    written, release = Event(), gate()
    errors = (
        ["input0: 已请求取消，当前 Office 调用返回后停止", "模拟收尾告警：原文保留"]
        if file_count == 1
        else []
    )

    def execute(*_a, progress_callback, cancel_check, **_k):
        assert not cancel_check()
        # 文本回调计数已处理文件，Office handler 的回调发生在打开文件前。
        progress_callback(1 if suffix == ".txt" else 0, file_count)
        written.set()  # 模拟第一个文件已保存，再等 Office 释放或下一次检查点。
        assert release.wait(5)
        assert cancel_check()  # service 因此跳过最终的 1/1 回调。
        return 1, 1, errors

    monkeypatch.setattr(page._svc, "execute_replace", execute)
    page._execute()
    worker = page.worker
    assert written.wait(5)
    win._navigation._tasks.click()
    win._task_center.btn_cancel.click()
    release.set()
    finish(worker)
    run = latest(win, "replace")
    assert run.outcome is expected and (run.current, run.total) == (1, file_count)
    if expected is TaskOutcome.CANCEL_UNCERTAIN:
        assert "不要直接重试" in run.summary
    if errors:
        assert run.status == "完成（有警告）"
        assert all(error in run.warning for error in errors)
        assert "请勿重复执行" in run.warning
        kind, title, message = messages[-1]
        assert (kind, title) == ("warning", "替换完成（有警告）")
        assert all(error in message for error in errors) and "请勿重复执行" in message


@pytest.mark.parametrize("preview", [False, True])
def test_replace_com_release_failure_preserves_single_outcome(workspace, monkeypatch, preview):
    from file_toolbox.gui.workers import replace_worker

    make, _, messages = workspace
    win = make()
    win.navigate_to("replace")
    page = win._replace_tab
    source = Path("source.docx")
    arm_replace(page, source)
    entered, released, failed = [], [], []

    class BrokenRelease:
        def __enter__(self):
            entered.append(QThread.currentThread())

        def __exit__(self, *_):
            released.append(QThread.currentThread())
            raise OSError("mock COM release failure")

    monkeypatch.setattr(replace_worker, "ComSession", BrokenRelease)
    page._task.on_worker_tracked = lambda worker: worker.failed.connect(failed.append)
    if preview:
        monkeypatch.setattr(
            page._svc,
            "preview_replace",
            lambda *_a, **_k: {source: {"match_count": 1, "status": "就绪"}},
        )
        page._do_refresh_preview()
    else:
        monkeypatch.setattr(page._svc, "execute_replace", lambda *_a, **_k: (1, 1, []))
        page._execute()
    worker = page.worker
    finish(worker)
    assert entered == released == [worker]
    run = latest(win, "replace")
    assert run.finished and run.outcome is TaskOutcome.SUCCEEDED
    assert not failed and not any(kind == "critical" for kind, _, _ in messages)
    assert "mock COM release failure" in run.warning and "mock COM release failure" in str(messages)


def test_replace_confirmation_cannot_authorize_changed_rules(workspace, monkeypatch):
    make, _, _ = workspace
    win = make()
    win.navigate_to("replace")
    page = win._replace_tab
    arm_replace(page, Path("source.txt"))

    def changed(*_):
        page.operations[0]["params"]["find"] = "new input"
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", changed)
    page._execute()
    assert page.worker is None and not win._session_tasks


@pytest.mark.parametrize("tool", ["markdown_convert", "plan_schedule"])
def test_real_page_reports_partial_failure_with_progress(workspace, monkeypatch, tool):
    make, gate, _ = workspace
    win = make()
    win.navigate_to(tool)
    page = getattr(win, win._spec_by_id[tool].attr)
    release, entered = gate(), Event()
    source = Path("source.md" if tool == "markdown_convert" else "source.xlsx")

    def work(*_args, progress_callback, **_kwargs):
        progress_callback(1, 2, "已处理第一项")
        entered.set()
        assert release.wait(5)
        if tool == "markdown_convert":
            return ConversionResult(
                [
                    ConversionItem(source, Path("output.xlsx")),
                    ConversionItem(Path("bad.md"), error="失败"),
                ]
            )
        return ScheduleResult(output=Path("output.xlsx"), invalid=[InvalidRow(2, "日期无效")])

    if tool == "markdown_convert":
        monkeypatch.setattr(page._svc, "convert", work)
        page._file_model.replace_paths([source, Path("bad.md")])
        page._convert()
    else:
        source.touch()
        page.ui.edit_input.setText(str(source))
        monkeypatch.setattr(page._svc, "generate", work)
        page._generate()
    worker = page._task.worker
    assert entered.wait(5)
    win._navigation._tasks.click()
    center = win._task_center
    until(lambda: center.progress.value() == 1)
    assert center.progress.maximum() == 2 and "已处理第一项" in center.details.toPlainText()
    assert center.btn_cancel.isEnabled() == (tool == "markdown_convert")
    release.set()
    finish(worker)
    assert latest(win, tool).outcome is TaskOutcome.PARTIAL
    assert "部分失败" in center.details.toPlainText()


@pytest.mark.parametrize("tool", ["pdf", "replace"])
def test_history_denied_preserves_real_write_and_warns(workspace, monkeypatch, tool, tmp_path):
    make, _, messages = workspace
    win = make()
    win.navigate_to(tool)
    page = getattr(win, win._spec_by_id[tool].attr)
    attempts = []

    def deny(*args):
        attempts.append(args[0])
        raise PermissionError("mock history denial")

    monkeypatch.setattr(page._history, "add_record", deny)
    if tool == "pdf":
        from PIL import Image

        source = tmp_path / "source.png"
        Image.new("RGB", (12, 12), "red").save(source)
        page.selected_files = [source]
        page._generate()
    else:
        source = tmp_path / "source.txt"
        source.write_text("old", encoding="utf-8")
        arm_replace(page, source)
        page._execute()
    sequence = latest(win, tool).sequence
    finish(page._task.worker)
    assert attempts == [tool]
    if tool == "pdf":
        assert list(tmp_path.glob("*.pdf"))
    else:
        assert source.read_text(encoding="utf-8") == "new"
    run = win._session_tasks[sequence]
    assert run.finished and run.outcome is TaskOutcome.SUCCEEDED
    assert "mock history denial" in run.warning and "mock history denial" in str(messages)
    assert not any(kind == "critical" for kind, _, _ in messages)


@pytest.mark.parametrize("tool", ["excel_merge", "pdf_sort"])
def test_clear_discards_presentation_but_not_real_outcome(workspace, monkeypatch, tool):
    make, gate, _ = workspace
    win = make()
    win.navigate_to(tool)
    page = getattr(win, win._spec_by_id[tool].attr)
    entered, release = Event(), gate()
    page._file_model.replace_paths([Path("source.xlsx" if tool == "excel_merge" else "source.pdf")])
    page.ui.edit_outdir.setText("outputs")

    def held(*a, **k):
        entered.set()
        assert release.wait(5)
        if tool == "pdf_sort":
            return SortResult(cancelled=k["cancel_check"]())
        return MergeResult(output=Path("completed.xlsx"), sheets=[MergedSheet("a", "b", "c")])

    if tool == "excel_merge":
        monkeypatch.setattr(page._svc, "merge", held)
        page._merge()
    else:
        monkeypatch.setattr(page._svc, "sort", held)
        page.ui.edit_pattern.setText(r"(\d+)")
        page._sort()
    worker = page._task.worker
    assert entered.wait(5)
    page.ui.btn_clear.click()
    release.set()
    finish(worker)
    assert page.ui.table.model().rowCount() == 0 and page._file_model.rowCount() == 0
    run = latest(win, tool)
    assert run.finished
    if tool == "excel_merge":
        assert run.outcome is TaskOutcome.SUCCEEDED and "completed.xlsx" in run.summary
    else:
        assert run.outcome is TaskOutcome.CANCELLED


@pytest.mark.parametrize("cancelled", [False, True])
def test_invoice_export_uses_frozen_parse_batch(workspace, monkeypatch, zip_with_xml, cancelled):
    make, gate, _ = workspace
    win = make()
    win.navigate_to("invoice")
    page = win._invoice_tab
    entered, release = Event(), gate()
    parse_invoice = invoice_service.parse_invoice

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return parse_invoice(*args, **kwargs)

    monkeypatch.setattr(invoice_service, "parse_invoice", held)
    page._file_model.replace_paths(
        [zip_with_xml, Path("second.zip")] if cancelled else [zip_with_xml]
    )
    page.ui.cmb_dedupe.setCurrentIndex(1)  # dedupe
    page._parse()
    worker = page._task.worker
    assert entered.wait(5)
    page._queue_import([Path("later.xml")], lambda _: True, unchecked=True)
    page.ui.cmb_dedupe.setCurrentIndex(2)  # mark，仅影响下一次解析
    if cancelled:
        win._navigation._tasks.click()
        win._task_center.btn_cancel.click()
    release.set()
    finish(worker)
    wait_page(page)
    assert Path("later.xml") in page._files and page._result.invoices
    page.ui.rb_json.setChecked(True)
    page.ui.edit_outdir.setText("export")
    page._export()
    data = win._history.get_records("invoice")[0]["data"]
    assert data["file_count"] == data["invoice_count"] == 1
    assert data["dedupe_strategy"] == "dedupe"
    exported = json.loads(Path(data["outputs"][0]).read_text(encoding="utf-8"))
    assert exported["dedupe_strategy"] == "dedupe"


def test_pdf_cancelled_retry_reports_actual_count_and_clears_old_rows(
    workspace, monkeypatch, pdf_conversion
):
    make, gate, _ = workspace
    win = make()
    win.navigate_to("pdf")
    page = win._pdf_tab
    files = [Path(f"source{i}.png") for i in range(3)]
    page.selected_files = files
    page.ui.radio_separate.setChecked(True)
    page._file_metadata.update({path: ScannedFile(path) for path in files})
    page._do_refresh_preview()
    entered, release = Event(), gate()
    calls = []

    def fake_generate(source, output, config):
        calls.append(source)
        if len(calls) == 4:
            entered.set()
            assert release.wait(5)
        return pdf_conversion(source, output, config)

    monkeypatch.setattr(page._svc, "generate_pdf", fake_generate)
    page._generate()
    finish(page.worker)
    assert [cell(page.ui.table_files, i, 3) for i in range(3)] == ["成功"] * 3
    page._generate()
    worker = page.worker
    assert entered.wait(5)
    win._navigation._tasks.click()
    win._task_center.btn_cancel.click()
    release.set()
    finish(worker)
    run = latest(win, "pdf")
    assert run.finished and run.outcome is TaskOutcome.CANCELLED
    assert (run.current, run.total) == (1, 3) and run.detail != "完成"
    assert cell(page.ui.table_files, 0, 3) == "成功"
    assert all("未处理" in cell(page.ui.table_files, i, 3) for i in (1, 2))


def test_result_before_finished_cannot_cancel_from_original_page(
    workspace, monkeypatch, pdf_conversion
):
    make, gate, _ = workspace
    win = make()
    win.navigate_to("pdf")
    page = win._pdf_tab
    page.selected_files = [Path("fake.png")]
    monkeypatch.setattr(page._svc, "generate_pdf", pdf_conversion)
    entered, release = Event(), gate()

    def close(*, strict=False):
        if strict:
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(page._svc, "close", close)
    page._generate()
    worker = page.worker
    assert entered.wait(5)
    until(lambda: latest(win, "pdf").outcome is TaskOutcome.SUCCEEDED)
    win._navigation._tasks.click()
    center = win._task_center
    assert not center.btn_cancel.isEnabled() and not latest(win, "pdf").finished
    center.btn_tool.click()
    status = page.ui.label_progress.text()
    assert not page.ui.btn_cancel.isEnabled()
    page._on_cancel()  # 即使按钮已经禁用，迟到的调用也不能改变结果。
    assert not worker._cancel and page.ui.label_progress.text() == status
    release.set()
    finish(worker)
    assert latest(win, "pdf").outcome is TaskOutcome.SUCCEEDED


def test_repeated_scan_cancel_does_not_discard_newly_queued_import(
    workspace, monkeypatch, tmp_path
):
    make, gate, _ = workspace
    win = make()
    win.navigate_to("rename")
    page = win._rename_tab
    only_a, only_b = tmp_path / "a.txt", tmp_path / "b.txt"
    only_a.write_text("test")
    only_b.write_text("test")
    entered, release = Event(), gate()
    original = FileScanWorker.run
    cancels = []
    cancel = FileScanWorker.cancel

    def held(worker):
        if worker.paths == [only_a]:
            entered.set()
            assert release.wait(5)
        original(worker)

    def observed(worker):
        cancels.append(worker.paths)
        cancel(worker)

    monkeypatch.setattr(FileScanWorker, "run", held)
    monkeypatch.setattr(FileScanWorker, "cancel", observed)
    page._queue_import([only_a], page._is_file_supported)
    assert entered.wait(5)
    win._navigation._tasks.click()
    win._task_center.btn_cancel.click()
    win._task_center.btn_tool.click()
    page._queue_import([only_b], page._is_file_supported)
    page.ui.btn_cancel.click()
    release.set()
    wait_page(page)
    assert page.selected_files == [only_b] and cancels == [[only_a]]


class _Worker(QThread):
    progress = Signal(int, int, str)
    result = Signal(str, bool, bool)

    def __init__(self, parent, response, release, outcome, total):
        super().__init__(parent)
        self.response, self.release, self.outcome, self.total = response, release, outcome, total
        self.started_work = Event()
        self.responded = Event()
        self.delete_calls = 0

    def run(self):
        self.progress.emit(1, self.total, "读取模拟输入")
        self.started_work.set()
        assert self.response.wait(5)
        if self.outcome is not None:
            self.result.emit(*self.outcome)
        self.responded.set()
        assert self.release.wait(5)

    def deleteLater(self):
        self.delete_calls += 1
        super().deleteLater()


class _CancellableWorker(_Worker):
    cancel_calls = 0

    def cancel(self):
        self.cancel_calls += 1


class _Page(QWidget):
    def __init__(self):
        super().__init__()
        self._task = TaskLifecycle(self)
        self.input = QLineEdit("保留的输入", self)
        QVBoxLayout(self).addWidget(self.input)
        self.tracked = 0
        self._task.on_worker_tracked = self._observe_start

    def _observe_start(self, worker):
        assert worker is self._task.worker and not worker.isRunning()
        self.tracked += 1

    def track(self, worker):
        worker.progress.connect(self.on_progress)
        worker.result.connect(self.on_result)
        worker.finished.connect(self.on_finished)
        self._task.track(worker, "模拟操作", cancel_action=self._task.cancel)
        return worker

    def on_progress(self, current, total, phase):
        assert QThread.currentThread() == self.thread()
        self._task.report_progress(self.sender(), current, total, phase)

    def on_result(self, summary, success, cancelled):
        assert QThread.currentThread() == self.thread()
        self._task.report_result(self.sender(), summary, success=success, cancelled=cancelled)

    def on_finished(self):
        self._task.finish(self.sender())


def start(win, tool, gate, outcome, *, total=2, cancellable=True):
    assert win.navigate_to(tool)
    page = getattr(win, win._spec_by_id[tool].attr)
    worker_type = _CancellableWorker if cancellable else _Worker
    worker = page.track(worker_type(page, gate(), gate(), outcome, total))
    worker.start()
    assert worker.started_work.wait(5)
    return page, worker


def test_interleaved_session_is_navigation_safe_and_ignores_late_signals(
    workspace, app, monkeypatch
):
    make, gate, _ = workspace
    monkeypatch.setattr(main_window, "create_tab", lambda _: _Page())
    win = make()
    invoice, first = start(win, "invoice", gate, ("已保留部分发票", False, True))
    _, second = start(win, "excel_merge", gate, ("已输出", True, False))
    _, third = start(
        win, "plan_schedule", gate, ("输入有误", False, False), total=0, cancellable=False
    )
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert set(win._running_business_workers()) == {first, second, third}
    assert win._task_center is None and win._navigation._tasks.text() == "3"
    QTest.keyClick(win, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
    assert win._home.btn_tasks.isVisible() and "运行中 3" in win._home._running_summary.text()
    win._home.btn_tasks.click()
    center = win._task_center
    assert win._navigation._tasks.isChecked() and not win.btn_history.isEnabled()
    assert center.progress.isVisible() and (
        center.progress.minimum(),
        center.progress.maximum(),
    ) == (0, 0)
    assert not center.btn_cancel.isEnabled() and "读取模拟输入" in center.details.toPlainText()
    QTest.keyClick(center.tasks, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(win._home.search, Qt.Key.Key_Escape)
    assert win._stack.currentWidget() is center

    old = latest(win, "invoice")
    center.tasks.setCurrentItem(center._rows[old.sequence])
    assert center.progress.maximum() == 2 and center.progress.value() == 1
    center.btn_cancel.click()
    assert first.cancel_calls == 1 and not center.btn_cancel.isEnabled()
    assert latest(win, "invoice").status == "取消中"
    center.btn_tool.click()
    assert invoice.input.text() == "保留的输入"
    assert not invoice._task.cancel()

    # 失败先结束、取消结果先到但尚在收尾、成功在最后；三个终态互不覆盖。
    third.response.set()
    third.release.set()
    finish(third)
    assert latest(win, "plan_schedule").outcome is TaskOutcome.FAILED
    first.response.set()
    assert first.responded.wait(5)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert latest(win, "invoice").status == "取消中"
    assert not latest(win, "invoice").finished
    first.release.set()
    finish(first)
    assert latest(win, "invoice").outcome is TaskOutcome.CANCELLED
    second.response.set()
    second.release.set()
    finish(second)
    assert latest(win, "excel_merge").outcome is TaskOutcome.SUCCEEDED
    assert not win._active_session_tasks and win._home._running_tasks.isHidden()

    _, new = start(win, "invoice", gate, None)
    before = latest(win, "invoice")
    assert before.sequence > max(run.sequence for run in (old, latest(win, "plan_schedule")))
    assert invoice.tracked == 2 and isValid(first)
    first.progress.emit(99, 99, "迟到进度")
    first.result.emit("迟到结果", True, False)
    first.finished.emit()
    # 旧中心行的取消请求也不能窜到同工具的新批次。
    center.cancel_requested.emit(old)
    assert latest(win, "invoice") == before and new.cancel_calls == 0
    win._navigation._tasks.click()
    center.btn_cancel.click()
    assert new.cancel_calls == 1 and latest(win, "invoice").status == "取消中"
    assert not win.close()
    new.response.set()
    new.release.set()
    until(lambda: win._close_finished)
    assert new.cancel_calls == 1 and latest(win, "invoice").outcome is TaskOutcome.UNCONFIRMED
    assert not win._active_session_tasks
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert all(w.delete_calls == 1 and not isValid(w) for w in (first, second, third, new))


def test_task_history_is_filtered_locked_and_not_replayed(workspace, monkeypatch):
    make, gate, _ = workspace
    monkeypatch.setattr(main_window, "create_tab", lambda _: _Page())
    win = make()
    _, worker = start(win, "markdown_convert", gate, ("完成", True, False))
    win._history.add_record("markdown_convert", {"file_count": 1, "target": "xlsx"})
    win._history.add_record("invoice", {"invoice_count": 5})
    before = settings.get(PREFERENCE_KEY)
    win._navigation._tasks.click()
    center = win._task_center
    opened = []
    monkeypatch.setattr(
        HistoryDialog, "exec", lambda dlg: opened.append((dlg._tool, dlg.list_widget.count()))
    )
    win._set_business_tabs_locked(True)
    assert center.btn_tool.isEnabled() and not center.btn_history.isEnabled()
    assert not center.btn_cancel.isEnabled()
    center.history_requested.emit("markdown_convert")  # 同时验证主窗口入口的锁守卫。
    center.cancel_requested.emit(latest(win, "markdown_convert"))
    assert opened == [] and worker.cancel_calls == 0
    win._set_business_tabs_locked(False)
    center.btn_history.click()
    assert opened == [("markdown_convert", 1)] and settings.get(PREFERENCE_KEY) == before

    # 新窗口从同一持久数据根启动，即使上一会话有在途任务也只有历史，不会回放任务。
    reopened = make()
    reopened._navigation._tasks.click()
    assert reopened._task_center.tasks.topLevelItemCount() == 0
    for tool in ("markdown_convert", "invoice"):
        assert len(reopened._history.get_records(tool)) == 1
    worker.response.set()
    worker.release.set()
    finish(worker)
    assert len(win._history.get_records("markdown_convert")) == 1


def test_task_list_spacing_and_two_digit_count_in_compact_rail(workspace, app, monkeypatch):
    make, gate, _ = workspace
    monkeypatch.setattr(main_window, "create_tab", lambda _: _Page())
    win = make()
    workers = [
        start(win, spec.tool_id, gate, None)[1]
        for spec in TOOL_SPECS
        if spec.category is ToolCategory.BUSINESS
    ]
    app.processEvents()
    button = win._navigation._tasks
    assert 10 <= len(workers) <= 99
    assert button.text() == str(len(workers)) and button.icon().isNull()
    assert button.contentsRect().width() > button.fontMetrics().horizontalAdvance(button.text())
    button.click()
    center = win._task_center
    app.processEvents()
    tree = center.tasks
    row = tree.currentItem()
    assert tree.visualItemRect(row).height() >= 32
    header = tree.header()
    assert header.height() > tree.fontMetrics().lineSpacing()
    assert header.sectionSize(2) >= 100 and header.sectionSize(3) >= 100
    # 950×640 物理像素按 150% 缩放的近似工作区，展开栏后仍可见四列和动作。
    win.resize(633, 427)
    win._navigation._toggle.click()
    app.processEvents()
    assert header.length() <= tree.viewport().width(), (
        [header.sectionSize(i) for i in range(4)],
        header.minimumSectionSize(),
        tree.fontMetrics().horizontalAdvance("完成（有警告）"),
        tree.fontMetrics().horizontalAdvance("00000 / 00000"),
    )
    assert all(btn.isVisible() for btn in (center.btn_tool, center.btn_history, center.btn_cancel))
    center.btn_tool.setFocus()
    assert not tree.hasFocus() and row.isSelected()
    palette = tree.palette()
    for role in (QPalette.ColorRole.Highlight, QPalette.ColorRole.HighlightedText):
        assert palette.color(QPalette.ColorGroup.Inactive, role) == palette.color(
            QPalette.ColorGroup.Active, role
        )
    for worker in workers:
        worker.response.set()
        worker.release.set()
    until(lambda: not win._active_session_tasks)
    assert button.text() == "任务中心" and not button.icon().isNull()
    win._navigation._toggle.click()
    assert button.text() == "" and not button.icon().isNull()


def test_burst_progress_renders_latest_details_and_cannot_revive_finished_task(workspace, app):
    from dataclasses import replace

    from file_toolbox.gui.task_lifecycle import TaskSnapshot

    make, _, _ = workspace
    win = make()
    win._navigation._tasks.click()
    center = win._task_center
    run = TaskSnapshot(8800, "replace", "替换", True, total=200)
    win._on_session_task(run)
    rendered = []
    center.details.textChanged.connect(lambda: rendered.append(center.details.toPlainText()))
    for i in range(1, 151):
        win._on_session_task(replace(run, current=i, detail=f"进度 {i}"))
    until(lambda: center.progress.value() == 150)
    assert len(rendered) == 1
    assert "进度 150" in rendered[-1]
    win.navigate_to(None)
    for i in range(151, 190):
        win._on_session_task(replace(run, current=i, detail=f"进度 {i}"))
    app.processEvents()
    assert len(rendered) == 1
    win._navigation._tasks.click()
    assert center.progress.value() == 189
    win._on_session_task(replace(run, current=190, detail="旧进度"))
    win._on_session_task(
        replace(run, current=200, finished=True, outcome=TaskOutcome.SUCCEEDED, summary="全部完成")
    )
    app.processEvents()
    assert "全部完成" in center.details.toPlainText()
    assert not center.btn_cancel.isVisible()
    assert not center.btn_cancel.isEnabled() and center.progress.value() == 200
    win._on_session_task(replace(run, current=195, detail="过期的进度"))
    app.processEvents()
    assert "全部完成" in center.details.toPlainText()
    assert run.sequence not in win._active_session_tasks
    win._on_session_task(
        replace(run, sequence=8801, finished=True, outcome=TaskOutcome.SUCCEEDED, warning="有重名")
    )
    app.processEvents()
    assert center.tasks.header().sectionSize(2) >= center.tasks.sizeHintForColumn(2)


def test_empty_task_center_can_return_to_the_open_page(workspace):
    make, _, _ = workspace
    win = make()
    win.navigate_to("rename")
    page = win._rename_tab
    win._navigation._tasks.click()
    center = win._task_center
    assert center._back.isVisible() and not center.tasks.isVisible()
    assert not center.btn_cancel.isVisible()
    center._back.click()
    assert win._current_tool_id == "rename" and win._rename_tab is page
