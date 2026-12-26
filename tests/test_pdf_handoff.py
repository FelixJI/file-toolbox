"""生成 PDF → PDF 排序：临时文件、真实 worker 和显式 GUI 操作。"""

from dataclasses import replace
from os import utime
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import Mock

import pytest
from pypdf import PdfReader, PdfWriter

pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import cell, wait_page
from PySide6.QtCore import QEventLoop, QItemSelectionModel, QRect, Qt, QThread, QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from file_toolbox.core.pdf_sort.types import PdfFileVersion
from file_toolbox.gui import main_window as mw_mod
from file_toolbox.gui.dialogs.pdf_tab import PDFGeneratorDialog
from file_toolbox.gui.main_window import MainWindow
from file_toolbox.gui.workers.file_scan_worker import FileScanWorker
from file_toolbox.updater.coordinator import UpdateCoordinator, UpdateRequest
from file_toolbox.updater.models import (
    UpdateApplyResult,
    UpdateApplyStatus,
    UpdateCheckResult,
    UpdateCheckStatus,
)

_PATTERN = r"No: (\d+)"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(PDFGeneratorDialog, "_show_engine_status", lambda self: None)
    for name in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, name, Mock())
    monkeypatch.setattr(
        QMessageBox, "question", Mock(return_value=QMessageBox.StandardButton.Cancel)
    )
    win = MainWindow(Mock(spec=UpdateCoordinator))
    assert win.navigate_to("pdf")
    yield win
    win.close()


def _generate(window, monkeypatch, *paths, merge=False, merge_name="joined.pdf"):
    source = window._pdf_tab
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: (list(map(str, paths)), ""))
    source.ui.btn_select_files.click()
    wait_page(source)
    source.ui.radio_merge.setChecked(merge)
    source.ui.edit_merge_filename.setText(merge_name)
    source.ui.btn_generate.click()
    wait_page(source)
    return source


def _pick(source, row):
    table = source.ui.table_files
    table.selectionModel().select(
        table.model().index(row, 0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    return source.ui.btn_open_sort


def _files(root: Path):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_explicit_selected_output_preview_and_sort(
    window, app, monkeypatch, tmp_path, make_text_pdf
):
    first = make_text_pdf("first.pdf", ["No: 8", "No: 1"])
    second = make_text_pdf("second.pdf", ["No: 9", "No: 2"])
    # 服务应使用真实编号路径，而非把预览名称推测为输出。
    existing = make_text_pdf("second_1.pdf", ["No: 5"])
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not an image")
    source = _generate(window, monkeypatch, first, second, broken)
    assert cell(source.ui.table_files, 0, 3) == "成功"
    assert cell(source.ui.table_files, 1, 1) == "second_2.pdf"
    assert cell(source.ui.table_files, 2, 1) == "未生成"
    assert cell(source.ui.table_files, 2, 0, Qt.ItemDataRole.ToolTipRole) == str(broken)
    assert cell(source.ui.table_files, 2, 3).startswith("失败")
    assert window._pdf_sort_tab is None  # 未点击不构造目标页
    assert not source.ui.btn_open_sort.isEnabled()
    assert not _pick(source, 2).isEnabled()
    action = _pick(source, 1)
    source.ui.table_files.selectionModel().select(
        source.ui.table_files.model().index(0, 0),
        QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert not action.isEnabled()
    _pick(source, 1)
    # 即使在 950×640 下，两个页面的操作按钮也能滚入视口。
    window.resize(950, 640)
    window.show()
    app.processEvents()
    _assert_button_reachable(window, "pdf", action)

    original_files = _files(tmp_path)
    tasks_before = set(window._session_tasks)
    action.click()
    action.click()  # 已离开源页，即使有重复请求也不能再次交接。
    target = window._pdf_sort_tab
    output = tmp_path / "second_2.pdf"
    assert window._current_tool_id == "pdf_sort"
    assert window.btn_history.isEnabled()
    assert target._files == [output]
    assert target.ui.edit_pattern.text() == ""
    assert target.ui.table.model().rowCount() == 0
    assert set(window._session_tasks) == tasks_before
    assert _files(tmp_path) == original_files
    assert window._open_task_center()
    window._exit_search()  # 任务中心的 Esc 路径返回交接页，不改变预填或验证状态。
    assert window._current_tool_id == "pdf_sort"
    assert target._files == [output]
    assert not target.ui.btn_sort.isEnabled()
    target.ui.edit_pattern.setText(_PATTERN)
    assert not target.ui.btn_sort.isEnabled()
    target.ui.btn_sort.click()
    assert set(window._session_tasks) == tasks_before

    _assert_button_reachable(window, "pdf_sort", target.ui.btn_preview)
    _assert_button_reachable(window, "pdf_sort", target.ui.btn_sort)
    # 任务中心返回走普通导航，会记最近使用；单独比对预览前后文件。
    before_preview = _files(tmp_path)
    target.ui.btn_preview.click()
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    assert cell(target.ui.table, 0, 2) == "2"
    assert cell(target.ui.table, 1, 2) == "1"
    assert [
        window._session_tasks[i].operation for i in set(window._session_tasks) - tasks_before
    ] == ["预览 PDF 排序"]
    assert _files(tmp_path) == before_preview
    assert window._open_task_center()
    window._exit_search()
    assert window._current_tool_id == "pdf_sort"
    assert target.ui.btn_sort.isEnabled() and cell(target.ui.table, 0, 2) == "2"

    # 回到源页再打开同一交接，保留预览，且不新增任务、不要求替换。
    assert window.navigate_to("pdf")
    action.click()
    QMessageBox.question.assert_not_called()
    assert target.ui.btn_sort.isEnabled()
    assert cell(target.ui.table, 0, 2) == "2"

    target.ui.btn_sort.click()
    target.ui.btn_sort.click()
    wait_page(target)
    target.ui.btn_sort.click()
    sorted_pdf = tmp_path / "second_2_排序.pdf"
    assert [page.extract_text().strip() for page in PdfReader(sorted_pdf).pages] == [
        "No: 2",
        "No: 9",
    ]
    for path in (first, second, existing, output):
        assert path.read_bytes() == original_files[path.relative_to(tmp_path)]
    assert set(tmp_path.glob("*_排序*.pdf")) == {sorted_pdf}
    assert len(target._history.get_records("pdf_sort")) == 1
    assert len(source._history.get_records("pdf")) == 1


def _assert_button_reachable(window, tool_id, button):
    scroll = window._page_containers[tool_id]
    scroll.ensureWidgetVisible(button)
    origin = button.mapTo(scroll.viewport(), button.rect().topLeft())
    assert scroll.viewport().rect().contains(QRect(origin, button.size()))


def test_merged_image_output_has_no_text_and_cannot_execute(window, monkeypatch, tmp_path):
    from PIL import Image

    first, second = tmp_path / "first.png", tmp_path / "second.png"
    for path in (first, second):
        Image.new("RGB", (40, 40), "white").save(path)
    source = _generate(window, monkeypatch, first, second, merge=True)
    assert cell(source.ui.table_files, 0, 1) == cell(source.ui.table_files, 1, 1) == "joined.pdf"
    original = _files(tmp_path)
    _pick(source, 1).click()
    target = window._pdf_sort_tab
    assert target._files == [tmp_path / "joined.pdf"]
    target.ui.edit_pattern.setText(_PATTERN)
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.table.model().rowCount() == 2
    assert "无文字层" in cell(target.ui.table, 0, 4)
    assert not target.ui.btn_sort.isEnabled()
    target._sort()  # 槽本身也不允许绕过失效/失败的预览。
    assert target._worker is None
    assert _files(tmp_path) == original


@pytest.fixture
def replacement(window, monkeypatch, make_text_pdf):
    new = make_text_pdf("new.pdf", ["No: 2", "No: 1"])
    old = make_text_pdf("old.pdf", ["No: 4", "No: 3"])
    source = _generate(window, monkeypatch, new)
    assert window.navigate_to("pdf_sort")
    target = window._pdf_sort_tab
    target._add_paths([old])
    wait_page(target)
    target.ui.edit_pattern.setText(_PATTERN)
    target.ui.btn_preview.click()
    wait_page(target)
    assert window.navigate_to("pdf")
    action = _pick(source, 0)
    return action, target, old


@pytest.mark.parametrize(
    ("transition", "reason"),
    [
        ("cancel", ""),
        ("busy", "正忙"),
        ("removed", "不存在"),
        ("removed_after", "不存在"),
        ("replaced_after", "输出文件已变更"),
        ("locked_after", "更新锁定"),
        ("busy_after", "正忙"),
        ("source_changed", "选择已变更"),
        ("target_changed", "状态已变更"),
    ],
)
def test_rejected_handoff_never_replaces_existing_state(
    window, replacement, tmp_path, transition, reason
):
    action, target, old = replacement
    output = tmp_path / "new_1.pdf"
    sheet = target.ui.table.model()
    old_rows = list(sheet.rows)
    old_status = target.ui.lbl_status.text()
    pending = QThread(target)  # 未收到真实 finished 即视为忙，即使不是 isRunning()。

    def during_confirm(*args):
        action.click()  # 模拟 confirmation 嵌套循环中的重复请求。
        if transition == "removed_after":
            output.unlink()
        if transition == "replaced_after":
            output.unlink()
            output.write_bytes(old.read_bytes())
        if transition == "locked_after":
            window._download_request = UpdateRequest()
        if transition == "busy_after":
            target._worker = pending
        if transition == "source_changed":
            window._pdf_tab.ui.table_files.clearSelection()
        if transition == "target_changed":
            target.ui.edit_pattern.setText("other")
        if transition == "cancel":
            return QMessageBox.StandardButton.Cancel
        return QMessageBox.StandardButton.Yes

    QMessageBox.question.side_effect = during_confirm
    if transition == "removed":
        output.unlink()
    if transition == "busy":
        target._worker = pending
    try:
        action.click()
        assert window._current_tool_id == "pdf"
        assert target._files == [old]
        if transition != "target_changed":
            assert sheet.rows == old_rows
            assert target.ui.lbl_status.text() == old_status
        if reason:
            assert reason in window.statusBar().currentMessage()
        assert QMessageBox.question.call_count == (transition not in {"busy", "removed"})
        if transition == "cancel":
            assert action.isEnabled()
    finally:
        target._worker = None
        window._download_request = None


def test_update_download_explains_disabled_handoff(window, monkeypatch, make_text_pdf):
    source = _generate(window, monkeypatch, make_text_pdf("source.pdf", ["No: 1"]))
    action = _pick(source, 0)
    request = UpdateRequest()
    submit = Mock(return_value=request)
    monkeypatch.setattr(window._update_worker, "start_download", submit)
    window._on_update_checked(UpdateCheckResult(UpdateCheckStatus.AVAILABLE, version="9.0.0"))
    assert window.navigate_to("about")
    QMessageBox.question.return_value = QMessageBox.StandardButton.Apply
    window._update_tab.btn_download_update.click()
    submit.assert_called_once_with(expected_version="9.0.0")
    assert window.navigate_to("pdf")
    assert not action.isEnabled()
    assert "已锁定，不能交接" in window._page_description.text()
    assert window._pdf_sort_tab is None
    window._on_update_applied(request, UpdateApplyResult(UpdateApplyStatus.CANCELLED))
    assert action.isEnabled()
    assert "已锁定" not in window._page_description.text()


def test_confirmed_replacement_preserves_options_and_invalidates_old_preview(
    window, replacement, tmp_path
):
    action, target, _ = replacement
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
    original = _files(tmp_path)
    action.click()
    assert window._current_tool_id == "pdf_sort"
    assert target._files == [tmp_path / "new_1.pdf"]
    assert target.ui.edit_pattern.text() == _PATTERN
    assert target.ui.table.model().rowCount() == 0
    assert not target.ui.btn_sort.isEnabled()
    assert _files(tmp_path) == original


def test_preview_result_cannot_authorize_changed_inputs(
    window, monkeypatch, tmp_path, make_text_pdf
):
    source = _generate(window, monkeypatch, make_text_pdf("a.pdf", ["No: 2", "No: 1"]))
    _pick(source, 0).click()
    target = window._pdf_sort_tab
    target.ui.edit_pattern.setText(_PATTERN)
    reading, release = Event(), Event()
    caller = get_ident()
    real_plan = target._svc.plan_pages

    def slow_plan(*args, **kwargs):
        assert get_ident() != caller
        reading.set()
        assert release.wait(5)
        return real_plan(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(target._svc, "plan_pages", slow_plan)
        target.ui.btn_preview.click()
        try:
            assert reading.wait(5)
            target.ui.cmb_order.setCurrentIndex(1)
            target.ui.cmb_order.setCurrentIndex(0)
            assert not target.ui.btn_sort.isEnabled()
        finally:
            release.set()
            wait_page(target)
    assert not target.ui.btn_sort.isEnabled()
    assert target.ui.table.model().rowCount() == 0
    assert "重新预览" in target.ui.lbl_status.text()

    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    target.ui.cmb_unmatched.setCurrentIndex(1)
    assert not target.ui.btn_sort.isEnabled()
    assert target.ui.table.model().rowCount() == 0
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    target._add_paths([make_text_pdf("added.pdf", ["No: 4", "No: 3"])])
    wait_page(target)
    assert not target.ui.btn_sort.isEnabled()
    assert target.ui.table.model().rowCount() == 0
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    make_text_pdf("a_1.pdf", ["Changed content after preview"])
    target.ui.btn_sort.click()
    assert target._worker is None
    assert not target.ui.btn_sort.isEnabled()
    assert "文件已变更" in target.ui.lbl_status.text()
    assert not list(tmp_path.glob("*_排序*.pdf"))


def test_preview_worker_failure_does_not_grant_execute(
    window, monkeypatch, tmp_path, make_text_pdf
):
    source = _generate(window, monkeypatch, make_text_pdf("a.pdf", ["No: 2", "No: 1"]))
    _pick(source, 0).click()
    target = window._pdf_sort_tab
    target.ui.edit_pattern.setText(_PATTERN)
    original = _files(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(target._svc, "plan_pages", Mock(side_effect=OSError("测试读取失败")))
        target.ui.btn_preview.click()
        wait_page(target)
    assert "预览失败：测试读取失败" in target.ui.lbl_status.text()
    assert not target.ui.btn_sort.isEnabled()
    assert target.ui.btn_preview.isEnabled()
    assert not window._active_session_tasks
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    assert _files(tmp_path) == original


def test_new_run_or_refresh_never_reuses_previous_success(window, monkeypatch, tmp_path):
    image = tmp_path / "input.png"
    from PIL import Image

    Image.new("RGB", (30, 30), "white").save(image)
    source = _generate(window, monkeypatch, image)
    assert _pick(source, 0).isEnabled()
    source.ui.btn_refresh.click()
    wait_page(source)
    assert not _pick(source, 0).isEnabled()
    # 新一轮失败，即便上轮的 PDF 仍存在也不能交接。
    source.ui.btn_generate.click()
    wait_page(source)
    assert _pick(source, 0).isEnabled()
    image.write_bytes(b"corrupt")
    source.ui.btn_generate.click()
    wait_page(source)
    assert (tmp_path / "input.pdf").is_file()
    assert not _pick(source, 0).isEnabled()
    source.sort_output_requested.emit()
    assert window._pdf_sort_tab is None
    assert "当前批次" in window.statusBar().currentMessage()


def test_version_is_captured_before_next_conversion(window, monkeypatch, make_text_pdf, tmp_path):
    first = make_text_pdf("a.pdf", ["No: 2", "No: 1"])
    second = make_text_pdf("b.pdf", ["No: 4", "No: 3"])
    alternate = make_text_pdf("alternate.pdf", ["Not generated by this batch"])
    source = window._pdf_tab
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames", lambda *args: ([str(first), str(second)], "")
    )
    source.ui.btn_select_files.click()
    wait_page(source)
    converting_second, release = Event(), Event()
    generate = source._svc.generate_pdf

    def paused_generation(path, output, config):
        if path == second:
            converting_second.set()
            assert release.wait(5)
        return generate(path, output, config)

    monkeypatch.setattr(source._svc, "generate_pdf", paused_generation)
    source.ui.btn_generate.click()
    try:
        assert converting_second.wait(5)
        alternate.replace(tmp_path / "a_1.pdf")
    finally:
        release.set()
        wait_page(source)
    assert cell(source.ui.table_files, 0, 3) == cell(source.ui.table_files, 1, 3) == "成功"
    _pick(source, 0).click()
    assert window._pdf_sort_tab is None
    assert "不再是本批次生成的文件" in window.statusBar().currentMessage()
    _pick(source, 1).click()
    assert window._pdf_sort_tab._files == [tmp_path / "b_1.pdf"]


def test_same_path_from_new_batch_requires_replacement_and_new_preview(
    window, monkeypatch, make_text_pdf, tmp_path
):
    source = _generate(window, monkeypatch, make_text_pdf("same.pdf", ["No: 2", "No: 1"]))
    action = _pick(source, 0)
    action.click()
    target = window._pdf_sort_tab
    target.ui.edit_pattern.setText(_PATTERN)
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    assert window.navigate_to("pdf")
    output = tmp_path / "same_1.pdf"
    output.unlink()
    make_text_pdf("same.pdf", ["No: 9", "No: 3"])
    source.ui.btn_generate.click()
    wait_page(source)
    assert cell(source.ui.table_files, 0, 1) == output.name
    _pick(source, 0).click()
    QMessageBox.question.assert_called_once()
    assert window._current_tool_id == "pdf"
    assert target.ui.btn_sort.isEnabled() and cell(target.ui.table, 0, 3) == "2"
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
    action.click()
    assert window._current_tool_id == "pdf_sort"
    assert target._files == [output]
    assert target.ui.table.model().rowCount() == 0
    assert not target.ui.btn_sort.isEnabled()
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled() and cell(target.ui.table, 0, 3) == "9"


def test_replaced_output_before_click_is_not_a_generated_artifact(
    window, monkeypatch, make_text_pdf
):
    source = _generate(window, monkeypatch, make_text_pdf("source.pdf", ["No: 2", "No: 1"]))
    action = _pick(source, 0)
    action.click()
    target = window._pdf_sort_tab
    target.ui.edit_pattern.setText(_PATTERN)
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    assert window.navigate_to("pdf")
    replacement = make_text_pdf("replacement.pdf", ["Not the approved PDF"])
    replacement.replace(target._files[0])
    action.click()
    assert window._current_tool_id == "pdf"
    assert "不再是本批次生成的文件" in window.statusBar().currentMessage()
    assert cell(target.ui.table, 0, 2) == "2"
    QMessageBox.question.assert_not_called()


def test_same_name_in_distinct_directories_identifies_each_output(
    window, monkeypatch, make_text_pdf, tmp_path
):
    (tmp_path / "left").mkdir()
    (tmp_path / "right").mkdir()
    source = _generate(
        window,
        monkeypatch,
        make_text_pdf("left/same.pdf", ["No: 1"]),
        make_text_pdf("right/same.pdf", ["No: 1"]),
    )
    table = source.ui.table_files
    outputs = [tmp_path / directory / "same_1.pdf" for directory in ("left", "right")]
    for i, output in enumerate(outputs):
        assert cell(table, i, 0, Qt.ItemDataRole.ToolTipRole) == str(output.with_name("same.pdf"))
        assert cell(table, i, 0, Qt.ItemDataRole.AccessibleTextRole) == str(
            output.with_name("same.pdf")
        )
        assert cell(table, i, 1) == "same_1.pdf"
        assert cell(table, i, 1, Qt.ItemDataRole.ToolTipRole) == str(output)
    _pick(source, 0).click()
    assert window._pdf_sort_tab._files == [outputs[0]]
    assert window.navigate_to("pdf")
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
    _pick(source, 1).click()
    assert str(outputs[1]) in QMessageBox.question.call_args.args[2]
    assert window._pdf_sort_tab._files == [outputs[1]]


def test_extensionless_merge_keeps_name_and_explains_unavailable_handoff(
    window, monkeypatch, make_text_pdf, tmp_path
):
    source = _generate(
        window,
        monkeypatch,
        make_text_pdf("source.pdf", ["No: 1"]),
        merge=True,
        merge_name="joined",
    )
    assert cell(source.ui.table_files, 0, 3) == "成功"
    assert PdfReader(tmp_path / "joined").pages[0].extract_text().strip() == "No: 1"
    assert not (tmp_path / "joined.pdf").exists()
    assert not _pick(source, 0).isEnabled()
    assert not source.ui.label_sort_hint.isHidden()
    assert ".pdf" in source.ui.label_sort_hint.text()
    assert window._pdf_sort_tab is None


@pytest.mark.parametrize(
    ("cancel", "edit_before_scan"), [(False, False), (True, False), (True, True)]
)
def test_append_duplicates_keeps_edited_output_name(
    window, monkeypatch, make_text_pdf, tmp_path, cancel, edit_before_scan
):
    (tmp_path / "归档").mkdir()
    original = make_text_pdf("归档/扫描.pdf", ["original"])
    source = window._pdf_tab
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: ([str(original)], ""))
    source.ui.btn_select_files.click()
    wait_page(source)
    assert cell(source.ui.table_files, 0, 1) == original.name
    run = FileScanWorker.run
    release = Event()

    def slow_scan(worker):
        assert release.wait(5)
        run(worker)

    monkeypatch.setattr(FileScanWorker, "run", slow_scan)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(original.parent))
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes

    def edit_name():
        source.ui.radio_merge.click()
        source.ui.edit_merge_filename.setText("本月合订.pdf")

    if edit_before_scan:
        edit_name()
    source.ui.btn_select_folder.click()
    try:
        assert source._task.busy
        if edit_before_scan:
            source._preview_timer.dispatch()  # 在扫描期间触发此前排队的预览
        else:
            edit_name()
        if cancel:
            source.ui.btn_cancel.click()
    finally:
        release.set()
        wait_page(source)
    assert source.selected_files == [original]
    assert cell(source.ui.table_files, 0, 1) == "本月合订.pdf"
    assert cell(source.ui.table_files, 0, 3) == "待转换"
    assert list(original.parent.iterdir()) == [original]


def test_cancel_append_before_any_files_preserves_success(window, monkeypatch, make_text_pdf):
    source = _generate(window, monkeypatch, make_text_pdf("source.pdf", ["No: 1"]))
    extra = make_text_pdf("extra.pdf", ["No: 1"])
    action = _pick(source, 0)
    real_run = FileScanWorker.run
    release = Event()

    def slow_scan(worker):
        assert release.wait(5)
        real_run(worker)

    monkeypatch.setattr(FileScanWorker, "run", slow_scan)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: ([str(extra)], ""))
    source.ui.btn_select_files.click()
    try:
        assert not action.isEnabled()
        source.ui.btn_cancel.click()
    finally:
        release.set()
        wait_page(source)
    assert source.ui.table_files.model().rowCount() == 1
    assert cell(source.ui.table_files, 0, 3) == "成功"
    assert action.isEnabled()
    action.click()
    assert window._current_tool_id == "pdf_sort"


@pytest.mark.parametrize("change_at", ["before_write", "wrong_handle", "after_serialization"])
def test_sort_refuses_a_version_change_inside_the_worker(
    window, monkeypatch, make_text_pdf, tmp_path, change_at
):
    source = _generate(window, monkeypatch, make_text_pdf("source.pdf", ["No: 2", "No: 1"]))
    _pick(source, 0).click()
    target = window._pdf_sort_tab
    path = target._files[0]
    target.ui.edit_pattern.setText(_PATTERN)
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    replacement = tmp_path / "no-text.pdf"
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(72, 72)
    writer.write(replacement)
    writer.close()
    real_write = target._svc._write_sorted
    real_open = Path.open
    real_serialize = PdfWriter.write
    replacement_bytes = replacement.read_bytes()
    gui_thread = get_ident()

    def change_before_write(source, order, output, expected, **kwargs):
        assert get_ident() != gui_thread
        replacement.replace(source)
        return real_write(source, order, output, expected, **kwargs)

    def open_other_file(self, *args, **kwargs):
        # 路径本身未改变，但实际取得的句柄不属于批准版本。
        if self == path and get_ident() != gui_thread:
            return real_open(replacement, *args, **kwargs)
        return real_open(self, *args, **kwargs)

    def change_after_serialization(self, stream):
        result = real_serialize(self, stream)
        path.write_bytes(replacement_bytes)
        return result

    with monkeypatch.context() as patch:
        if change_at == "before_write":
            patch.setattr(target._svc, "_write_sorted", change_before_write)
        elif change_at == "wrong_handle":
            patch.setattr(Path, "open", open_other_file)
        else:
            patch.setattr(PdfWriter, "write", change_after_serialization)
        target.ui.btn_sort.click()
        wait_page(target)
    assert not target.ui.btn_sort.isEnabled()
    assert "PDF 已变更" in cell(target.ui.table, 0, 4)
    assert not list(tmp_path.glob("*_排序*.pdf"))
    assert not list(tmp_path.glob(".file-toolbox-*"))
    assert not target._history.get_records("pdf_sort")


@pytest.mark.parametrize("when", ["before_execute", "after_analysis"])
def test_equal_version_with_changed_sort_semantics_is_rejected(window, monkeypatch, tmp_path, when):
    from reportlab.pdfgen import canvas

    # 模拟只提供创建时间的文件系统；保留编号、大小与真实 mtime 检查。
    from_stat = PdfFileVersion.from_stat

    def creation_time_only(cls, info):
        version = from_stat(info)
        return replace(version, changed_ns=0) if version is not None else None

    monkeypatch.setattr(PdfFileVersion, "from_stat", classmethod(creation_time_only))
    source_path = tmp_path / "source.pdf"
    document = canvas.Canvas(str(source_path), pageCompression=0)
    for number in (8, 1):
        document.drawString(60, 60, f"No: {number}")
        document.showPage()
    document.save()
    source = _generate(window, monkeypatch, source_path)
    _pick(source, 0).click()
    target = window._pdf_sort_tab
    path = target._files[0]
    target.ui.edit_pattern.setText(_PATTERN)
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.btn_sort.isEnabled()
    version = PdfFileVersion.read(path)
    real_write = target._svc._write_sorted

    def rewrite(new_key):
        info = path.stat()
        before = path.read_bytes()
        assert before.count(b"(No: 8)") == 1
        path.write_bytes(before.replace(b"(No: 8)", new_key))
        utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        assert PdfFileVersion.read(path) == version

    def rewrite_before_write(*args, **kwargs):
        rewrite(b"(No: 7)")  # 新页序不变，但已批准的匹配键变了。
        return real_write(*args, **kwargs)

    if when == "before_execute":
        rewrite(b"(No: 0)")  # 保持元数据，但原先批准的新页序已不成立。
    else:
        monkeypatch.setattr(target._svc, "_write_sorted", rewrite_before_write)
    target.ui.btn_sort.click()
    wait_page(target)
    assert "匹配文字与预览不一致" in cell(target.ui.table, 0, 4)
    assert not target.ui.btn_sort.isEnabled()
    assert not list(tmp_path.glob("*_排序*.pdf"))
    assert not target._history.get_records("pdf_sort")


def _wait_for_close(window):
    loop = QEventLoop()
    poll = QTimer()
    poll.timeout.connect(lambda: loop.quit() if window._close_finished else None)
    poll.start(5)
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    timeout.start(5000)
    loop.exec()
    assert window._close_finished


def test_close_waits_for_running_preview(window, monkeypatch, make_text_pdf, tmp_path):
    source = _generate(window, monkeypatch, make_text_pdf("source.pdf", ["No: 2", "No: 1"]))
    _pick(source, 0).click()
    target = window._pdf_sort_tab
    target.ui.edit_pattern.setText(_PATTERN)
    reading, release = Event(), Event()
    real_plan = target._svc.plan_pages

    def slow_plan(*args, **kwargs):
        reading.set()
        assert release.wait(5)
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(target._svc, "plan_pages", slow_plan)
    target.ui.btn_preview.click()
    try:
        assert reading.wait(5)
        assert not window.close()
        assert target._worker.isRunning() and not window._close_finished
    finally:
        release.set()
        _wait_for_close(window)
    assert target._worker is None
    assert not window._active_session_tasks
    assert not list(tmp_path.glob("*_排序*.pdf"))
    assert not target._history.get_records("pdf_sort")


def test_close_during_confirmation_does_not_commit_handoff(window, replacement):
    action, target, old = replacement
    old_rows = list(target.ui.table.model().rows)

    def close_before_answer(*args):
        assert not window.close()
        return QMessageBox.StandardButton.Yes

    QMessageBox.question.side_effect = close_before_answer
    action.click()
    assert window._current_tool_id == "pdf"
    assert target._files == [old]
    assert target.ui.table.model().rows == old_rows
    _wait_for_close(window)


def test_target_construction_failure_keeps_source_selection(window, monkeypatch, make_text_pdf):
    source = _generate(window, monkeypatch, make_text_pdf("source.pdf", ["No: 1"]))
    original_factory = mw_mod.create_tab

    def create(spec):
        if spec.tool_id == "pdf_sort":
            raise RuntimeError("test construction failure")
        return original_factory(spec)

    monkeypatch.setattr(mw_mod, "create_tab", create)
    action = _pick(source, 0)
    action.click()
    assert window._current_tool_id == "pdf"
    assert action.isEnabled()
    assert window._pdf_sort_tab is None
    assert "无法打开 PDF 排序页" in window.statusBar().currentMessage()
    monkeypatch.setattr(mw_mod, "create_tab", original_factory)
    action.click()
    assert window._current_tool_id == "pdf_sort"


def test_recursive_import_excludes_another_batch_still_writing_its_pdf(
    window, tmp_path, monkeypatch, make_text_pdf
):
    from file_toolbox.core.batch_pdf import PDFGeneratorService

    folder = tmp_path / "归档"
    (folder / ".file-toolbox-pdf-另一批").mkdir(parents=True)
    real = make_text_pdf("归档/.file-toolbox-pdf-另一批/扫描.pdf", ["previous"])
    source = make_text_pdf("扫描.pdf", ["current"])
    tab = window._pdf_tab
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(folder))
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
    service = PDFGeneratorService()
    convert = service.generate_pdf

    def scan_during_export(path, destination, config):
        result = convert(path, destination, config)
        assert result[0] and destination.is_file()
        assert not tab._is_file_supported(destination)
        tab.ui.btn_select_folder.click()
        wait_page(tab)
        return result

    monkeypatch.setattr(service, "generate_pdf", scan_during_export)
    try:
        row = service.batch_generate([source], {"same_as_source": False, "output_dir": folder})[0]
    finally:
        service.close(strict=True)
    assert row["success"] and row["output"] == folder / "扫描.pdf"
    assert tab.selected_files == [real]
    tab.ui.btn_select_folder.click()
    wait_page(tab)
    assert set(tab.selected_files) == {real, row["output"]}


def test_immediate_reimport_keeps_each_source_path_before_and_after_generation(
    window, monkeypatch, make_text_pdf, tmp_path
):
    paths = []
    for department in ("东区", "西区"):
        (tmp_path / department).mkdir()
        paths.append(make_text_pdf(f"{department}/签收.pdf", ["No: 1"]))
    source = window._pdf_tab
    table = source.ui.table_files
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: (list(map(str, paths)), ""))

    def check_sources():
        for i, path in enumerate(paths):
            assert cell(table, i, 0, Qt.ItemDataRole.ToolTipRole) == str(path)
            assert cell(table, i, 0, Qt.ItemDataRole.AccessibleTextRole) == str(path)

    source.ui.btn_select_files.click()
    wait_page(source)
    check_sources()
    source.ui.btn_clear_files.click()
    source.ui.btn_select_files.click()
    wait_page(source)
    check_sources()
    source.ui.btn_generate.click()
    wait_page(source)
    assert all(cell(table, i, 3) == "成功" for i in range(2))
    check_sources()


def test_same_batch_switch_between_similar_paths_requires_confirmation(
    window, monkeypatch, make_text_pdf, tmp_path
):
    parents = ("İ", "i\u0307")
    sources = []
    for folder, pages in zip(
        parents, [["No: 9", "No: 2"], ["No: 7", "No: 1", "No: 4"]], strict=True
    ):
        (tmp_path / folder).mkdir()
        sources.append(make_text_pdf(f"{folder}/附件.pdf", pages))
    page = _generate(window, monkeypatch, *sources)
    outputs = [source.with_name("附件_1.pdf") for source in sources]
    _pick(page, 0).click()
    target = window._pdf_sort_tab
    assert list(map(str, target._files)) == [str(outputs[0])]
    assert window.navigate_to("pdf")
    _pick(page, 0).click()
    QMessageBox.question.assert_not_called()
    assert window.navigate_to("pdf")
    _pick(page, 1).click()
    QMessageBox.question.assert_called_once()
    assert list(map(str, target._files)) == [str(outputs[0])]
    assert window._current_tool_id == "pdf"
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
    _pick(page, 1).click()
    assert list(map(str, target._files)) == [str(outputs[1])]
    assert not target.ui.btn_sort.isEnabled()


@pytest.mark.parametrize("handoff", [True, False])
def test_pdf_import_keeps_versions_and_page_plans_per_folder(
    window, tmp_path, make_text_pdf, handoff
):
    (tmp_path / "İ").mkdir()
    (tmp_path / "i\u0307").mkdir()
    first = make_text_pdf("İ/附件.pdf", ["No: 9", "No: 2"])
    second = make_text_pdf("i\u0307/附件.pdf", ["No: 7", "No: 1", "No: 4"])
    assert window.navigate_to("pdf_sort")
    target = window._pdf_sort_tab
    if handoff:
        target.accept_handoff(first, object())
    target._add_paths([second] if handoff else [first, second])
    wait_page(target)
    assert list(map(str, target._files)) == list(map(str, [first, second]))
    target.ui.edit_pattern.setText(_PATTERN)
    destination = tmp_path / "结果"
    target.ui.edit_outdir.setText(str(destination))
    target.ui.btn_preview.click()
    wait_page(target)
    assert target.ui.table.model().rowCount() == 5 and not destination.exists()
    assert target.ui.btn_sort.isEnabled()
    target.ui.btn_sort.click()
    wait_page(target)
    actual = []
    for output in destination.glob("*.pdf"):
        with output.open("rb") as stream:
            actual.append([p.extract_text().strip() for p in PdfReader(stream).pages])
    assert sorted(actual) == [["No: 1", "No: 4", "No: 7"], ["No: 2", "No: 9"]]
