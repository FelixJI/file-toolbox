"""用真实列表、预览线程和临时文本验证用户看到的规则与实际写入一致。"""

from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import cell, header, wait_page
from PySide6.QtCore import QItemSelectionModel, QMimeData, QModelIndex, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QInputDialog,
    QMessageBox,
    QStyle,
    QStyleOptionButton,
)

from file_toolbox.gui.dialogs.rename_tab import FileRenamerDialog
from file_toolbox.gui.dialogs.replace_tab import ContentReplaceDialog
from file_toolbox.gui.dialogs.replacement_editor import ReplacementEditor


@pytest.fixture
def workspace(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    messages = []
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Yes)
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(
            QMessageBox, kind, lambda _parent, title, body: messages.append((title, body))
        )
    pages = []

    def open_page(kind, *answers):
        page = kind()
        pages.append(page)
        prompts = iter(answers)
        monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_kw: next(prompts))

        def edit_replacement(editor):
            find, accepted = next(prompts)
            if not accepted:
                return QDialog.DialogCode.Rejected
            target, accepted = next(prompts)
            editor.find_input.setText(find)
            editor.replacement.setText(target)
            return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected

        monkeypatch.setattr(ReplacementEditor, "exec", edit_replacement)
        source = Path("月报.txt")
        source.write_text("甲方", encoding="utf-8")
        page.selected_files = [source]
        return page, source

    yield open_page, messages
    for page in pages:
        wait_page(page)
        page.close()


def _drop_urls(view, urls, actions=Qt.DropAction.CopyAction | Qt.DropAction.MoveAction):
    mime = QMimeData()
    mime.setUrls(urls)
    args = (
        QPointF(10, 10),
        actions,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    enter = QDragEnterEvent(*args)
    QApplication.sendEvent(view.viewport(), enter)
    if not enter.isAccepted():
        return None
    drop = QDropEvent(*args)
    QApplication.sendEvent(view.viewport(), drop)
    assert drop.isAccepted()
    return drop.dropAction()


def _move_rule(page, row, before):
    model = page.ui.list_operations.model()
    assert model.moveRow(QModelIndex(), row, QModelIndex(), before)


def test_rename_follows_visible_rule_order_and_discards_stale_rows(workspace):
    open_page, _ = workspace
    page, source = open_page(FileRenamerDialog, ("草稿-", True), ("草稿", True), ("终稿", True))
    ui = page.ui
    ui.btn_add_prefix.click()
    ui.btn_replace_text.click()
    wait_page(page)
    assert cell(ui.table_preview, 0, 1) == "终稿-月报.txt"

    _move_rule(page, 0, 2)
    assert ui.table_preview.model().rowCount() == 0
    wait_page(page)
    assert cell(ui.table_preview, 0, 1) == "草稿-月报.txt"
    ui.btn_execute.click()
    wait_page(page)
    assert not source.exists()
    assert Path("草稿-月报.txt").read_text(encoding="utf-8") == "甲方"
    assert page._file_metadata[page.selected_files[0]].path == page.selected_files[0]
    ui.btn_clear_files.click()
    assert ui.table_preview.model().rowCount() == 0


def test_replace_follows_visible_rule_order_when_writing(workspace):
    open_page, _ = workspace
    page, source = open_page(
        ContentReplaceDialog, ("乙", True), ("丙", True), ("甲", True), ("乙", True)
    )
    ui = page.ui
    ui.btn_simple_replace.click()
    ui.btn_simple_replace.click()
    wait_page(page)
    _move_rule(page, 1, 0)
    wait_page(page)
    ui.btn_execute.click()
    wait_page(page)
    assert source.read_text(encoding="utf-8") == "丙方"


@pytest.mark.parametrize(
    "kind, button",
    [
        (FileRenamerDialog, "btn_replace_text"),
        (ContentReplaceDialog, "btn_simple_replace"),
        (ContentReplaceDialog, "btn_regex_replace"),
    ],
)
def test_cancel_replacement_preserves_original_rule(workspace, kind, button):
    open_page, _ = workspace
    page, _ = open_page(kind, ("甲", True), ("乙", True), ("甲", True), ("", False))
    ui = page.ui
    getattr(ui, button).click()
    ui.list_operations.setCurrentRow(0)
    ui.btn_edit_operation.click()
    assert ui.list_operations.count() == 1
    assert "乙" in ui.list_operations.item(0).text()


@pytest.mark.parametrize("kind", [FileRenamerDialog, ContentReplaceDialog])
def test_narrow_window_does_not_overlap_file_actions_and_guidance(workspace, app, kind):
    open_page, _ = workspace
    page, _ = open_page(kind)
    page.resize(520, 640)
    page.show()
    app.processEvents()
    ui = page.ui
    assert ui.groupBox_operations.y() > ui.groupBox_files.geometry().bottom()
    assert ui.btn_select_files.height() >= ui.btn_select_files.minimumSizeHint().height()
    assert ui.list_files.geometry().bottom() < ui.label_file_filter.y()
    assert ui.label_file_filter.geometry().bottom() < ui.groupBox_files.height()

    # 首次预览前按钮禁用。切换状态后 Qt 仍可能缓存最初的尺寸。
    action = ui.btn_execute
    assert not action.isEnabled()
    action.setEnabled(True)
    app.processEvents()
    option = QStyleOptionButton()
    action.initStyleOption(option)
    box = action.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, action)
    assert box.width() >= action.fontMetrics().horizontalAdvance(action.text())
    assert box.height() >= action.fontMetrics().height()


def test_keyboard_move_and_removal_update_the_selected_rule(workspace):
    open_page, _ = workspace
    page, _ = open_page(FileRenamerDialog, ("甲", True), ("乙", True))
    ui = page.ui
    ui.btn_add_prefix.click()
    ui.btn_add_prefix.click()
    assert ui.btn_move_up.isEnabled() and not ui.btn_move_down.isEnabled()
    ui.btn_move_up.click()
    assert ui.list_operations.currentRow() == 0
    assert ui.btn_move_down.isEnabled() and not ui.btn_move_up.isEnabled()
    wait_page(page)
    assert cell(ui.table_preview, 0, 1) == "甲乙月报.txt"
    ui.btn_move_down.click()
    ui.btn_remove_operation.click()
    wait_page(page)
    assert cell(ui.table_preview, 0, 1) == "甲月报.txt"


def test_replace_preview_keeps_size_conversion_status_and_path_separate(workspace):
    open_page, source_messages = workspace
    page, source = open_page(ContentReplaceDialog, ("甲", True), ("乙", True))
    page.selected_files = [source.resolve(), Path("丢失.txt")]
    page.ui.btn_simple_replace.click()
    wait_page(page)
    table = page.ui.table_preview
    assert [header(table, i) for i in range(5)] == [
        "文件名",
        "匹配数",
        "文件大小",
        "写入格式",
        "状态",
    ]
    assert [cell(table, 0, i) for i in range(5)] == ["月报.txt", "1", "6 B", "TXT", "有匹配"]
    assert cell(table, 0, 0, Qt.ItemDataRole.ToolTipRole) == str(source.resolve())
    assert cell(table, 1, 1) == "—" and "不存在" in cell(table, 1, 4)
    assert "失败 1" in page.ui.preview_hint.text()
    assert not source_messages


def test_invalid_template_does_not_replace_current_rules(workspace, monkeypatch):
    open_page, messages = workspace
    page, _ = open_page(FileRenamerDialog, ("保留", True))
    page.ui.btn_add_prefix.click()
    assert page._template_svc.add_template(
        "无效", [{"type": "add_number", "params": {"start": "非数字"}}]
    )
    monkeypatch.setattr(
        QInputDialog, "getItem", lambda _p, _t, _l, items, _index, **_kw: (items[0], True)
    )
    page.ui.btn_load_template.click()
    assert "保留" in page.ui.list_operations.item(0).text()
    assert messages and "无效" in messages[-1][0]


@pytest.mark.parametrize("kind", [FileRenamerDialog, ContentReplaceDialog])
def test_removing_selected_rows_updates_preview_without_touching_disk(workspace, kind):
    open_page, _ = workspace
    page, source = open_page(kind, ("甲", True), ("乙", True))
    page.show()
    ui = page.ui
    second, third = Path("保留.txt"), Path("移除.txt")
    for path in (second, third):
        path.write_text("甲", encoding="utf-8")
    page._queue_import([second, third], page._is_file_supported)
    wait_page(page)
    button = ui.btn_replace_text if kind is FileRenamerDialog else ui.btn_simple_replace
    button.click()
    wait_page(page)
    model, selection = ui.list_files.model(), ui.list_files.selectionModel()
    for row in (0, 2):
        selection.select(model.index(row, 0), QItemSelectionModel.SelectionFlag.Select)
    assert ui.btn_remove_files.isEnabled()
    ui.btn_remove_files.click()
    assert ui.table_preview.model().rowCount() == 0
    wait_page(page)
    assert page.selected_files == [second]
    assert third not in page._file_metadata and source not in page._file_metadata
    assert cell(ui.table_preview, 0, 0) == second.name
    ui.list_files.setCurrentIndex(model.index(0, 0))
    QTest.keyClick(ui.list_files, Qt.Key.Key_Delete)
    wait_page(page)
    assert not page.selected_files and not ui.btn_execute.isEnabled()
    assert all(p.exists() for p in (source, second, third))


def test_closing_and_reopening_same_dialog_keeps_auto_preview(workspace):
    open_page, _ = workspace
    page, _ = open_page(FileRenamerDialog, ("本月-", True))
    page.show()
    page.close()
    page.show()
    page.ui.btn_add_prefix.click()
    wait_page(page)
    assert cell(page.ui.table_preview, 0, 1) == "本月-月报.txt"


def test_cancelled_rename_preview_no_longer_shows_busy_hint(workspace, monkeypatch):
    import threading

    open_page, _ = workspace
    page, _ = open_page(FileRenamerDialog, ("本月-", True))
    entered, release = threading.Event(), threading.Event()

    def held(files, operations, check):
        entered.set()
        assert release.wait(5)
        check()
        return {}

    monkeypatch.setattr(page._svc, "plan_operations", held)
    page.ui.btn_add_prefix.click()
    page._do_refresh_preview()
    try:
        assert entered.wait(5)
        page.ui.btn_cancel.click()
    finally:
        release.set()
    wait_page(page)
    assert "取消" in page.ui.preview_hint.text()
    assert page.ui.btn_refresh_preview.isEnabled() and not page.ui.btn_execute.isEnabled()


def test_jump_between_conflicts_selects_the_correct_source_and_clears_stale_selection(workspace):
    open_page, _ = workspace
    page, source = open_page(FileRenamerDialog, ("发布-", True))
    tasks = []
    page._task.observe_session("rename", tasks.append)
    other = Path("年度.txt")
    third = Path("周报.txt")
    for path in (other, third, Path("发布-年度.txt"), Path("发布-周报.txt")):
        path.write_text("保留", encoding="utf-8")
    page.selected_files = [source, other, third]
    ui = page.ui
    ui.btn_add_prefix.click()
    wait_page(page)
    assert not ui.btn_next_issue.isHidden()
    assert tasks[-1].status == "完成（有警告）"
    assert "未修改" in tasks[-1].warning and "冲突" in tasks[-1].warning
    for row in (1, 2, 1):
        ui.btn_next_issue.click()
        assert ui.table_preview.currentIndex().row() == row
        assert [i.row() for i in ui.list_files.selectedIndexes()] == [row]
    ui.btn_remove_files.click()
    assert ui.btn_next_issue.isHidden()
    wait_page(page)
    ui.btn_next_issue.click()
    assert [page.selected_files[i.row()] for i in ui.list_files.selectedIndexes()] == [third]
    ui.btn_remove_files.click()
    wait_page(page)
    assert ui.btn_next_issue.isHidden() and ui.btn_execute.isEnabled()
    assert page.selected_files == [source]
    assert other.exists() and third.exists()


def test_failed_preview_selects_a_file_by_path_even_when_some_rows_were_skipped(workspace):
    open_page, _ = workspace
    page, source = open_page(ContentReplaceDialog)
    missing = Path("缺失.txt")
    page.selected_files = [source, missing]
    page._render_preview({missing: {"failed": True, "status": "不存在", "match_count": 0}})
    page.ui.btn_next_issue.click()
    assert page.ui.table_preview.currentIndex().row() == 0
    assert [i.row() for i in page.ui.list_files.selectedIndexes()] == [1]


def test_concurrent_change_during_template_confirmation_is_preserved(workspace, monkeypatch):
    from file_toolbox.core.rename_template import RenameTemplateService

    open_page, messages = workspace
    page, _ = open_page(FileRenamerDialog, ("旧-", True), ("新-", True), ("模板", True))
    page.ui.btn_add_prefix.click()
    assert page._template_svc.add_template("模板", page.operations, "归档说明")
    page.ui.btn_add_prefix.click()
    other = RenameTemplateService(page._template_svc.config_path)
    concurrent = [{"type": "add_suffix", "params": {"text": "-第三版"}}]

    def overwrite(*args):
        assert other.update_template("模板", concurrent, "另一个窗口的说明")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", overwrite)
    page.ui.btn_save_template.click()
    assert other.get_template("模板")["operations"] == concurrent
    assert messages and "已更改" in messages[-1][1]


@pytest.mark.parametrize("kind", [FileRenamerDialog, ContentReplaceDialog])
def test_drop_local_files_and_directories_uses_existing_import_queue(workspace, kind, tmp_path):
    open_page, _ = workspace
    page, source = open_page(kind, ("甲", True), ("乙", True))
    ui = page.ui
    page.show()
    ui.btn_clear_files.click()
    assert ui.empty_files.isVisible() and ui.empty_rules.isVisible()
    (ui.btn_add_prefix if kind is FileRenamerDialog else ui.btn_simple_replace).click()
    folder = tmp_path / "子目录"
    nested = folder / "更深层"
    nested.mkdir(parents=True)
    extra = folder / "会议.txt"
    for path in (extra, nested / "不应递归.txt", folder / "~临时.txt"):
        path.write_text("甲", encoding="utf-8")
    urls = [QUrl.fromLocalFile(str(path)) for path in (source.resolve(), folder, extra)]
    assert _drop_urls(ui.list_files, urls) == Qt.DropAction.CopyAction
    wait_page(page)
    assert page.selected_files == [source.resolve(), extra]
    assert all(path.exists() for path in page.selected_files)
    assert not ui.empty_files.isVisible() and not ui.empty_rules.isVisible()
    assert ui.table_preview.model().rowCount() == 2
    assert _drop_urls(ui.list_files, urls) == Qt.DropAction.CopyAction
    wait_page(page)
    assert "未添加" in ui.label_status.text()


def test_drop_ignores_remote_or_move_only_input(workspace):
    open_page, _ = workspace
    page, source = open_page(FileRenamerDialog)
    page.show()
    view = page.ui.list_files
    local = QUrl.fromLocalFile(str(source.resolve()))
    assert _drop_urls(view, [local, QUrl("https://example.invalid/file.txt")]) is None
    assert _drop_urls(view, [local], Qt.DropAction.MoveAction) is None
    assert page.worker is None and page.selected_files == [source] and source.exists()


def test_replace_waits_for_fresh_preview_and_avoids_writes_without_matches(workspace):
    open_page, _ = workspace
    page, source = open_page(ContentReplaceDialog, ("未找到", True), ("乙", True))
    ui = page.ui
    ui.btn_simple_replace.click()
    assert not ui.btn_execute.isEnabled()
    wait_page(page)
    assert "无匹配" in cell(ui.table_preview, 0, 4)
    assert not ui.btn_execute.isEnabled() and ui.btn_refresh_preview.isEnabled()
    source.write_text("未找到", encoding="utf-8")
    ui.btn_refresh_preview.click()
    wait_page(page)
    assert ui.btn_execute.isEnabled()


@pytest.mark.parametrize("kind", [FileRenamerDialog, ContentReplaceDialog])
def test_partial_scan_keeps_omission_visible_after_auto_preview(
    workspace, kind, tmp_path, monkeypatch
):
    open_page, _ = workspace
    page, _ = open_page(kind, ("甲", True), ("乙", True))
    ui = page.ui
    ui.btn_clear_files.click()
    (ui.btn_add_prefix if kind is FileRenamerDialog else ui.btn_simple_replace).click()
    denied = tmp_path / "受限"
    denied.mkdir()
    same = tmp_path / "已添加.txt"
    same.write_text("甲", encoding="utf-8")
    original = Path.iterdir

    def restrict(path):
        if path == denied:
            raise PermissionError("无访问权限")
        yield from original(path)

    monkeypatch.setattr(Path, "iterdir", restrict)
    page._import_dropped([denied, same])
    wait_page(page)
    assert page.selected_files == [same] and ui.table_preview.model().rowCount() == 1
    assert "受限" in ui.label_status.text() and "1 项" in ui.label_status.text()
    ui.btn_clear_files.click()
    assert "受限" not in ui.label_status.text()


def test_duplicate_import_cannot_swallow_a_deferred_rule_preview(workspace, monkeypatch):
    from threading import Event

    open_page, _ = workspace
    page, source = open_page(
        ContentReplaceDialog, ("甲", True), ("乙", True), ("乙", True), ("丙", True)
    )
    original = page._svc.preview_replace
    entered, release = Event(), Event()

    def held(files, rules, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(files, rules, **kwargs)

    monkeypatch.setattr(page._svc, "preview_replace", held)
    ui = page.ui
    ui.btn_simple_replace.click()
    page._do_refresh_preview()
    try:
        assert entered.wait(5)
        ui.btn_simple_replace.click()
        page._do_refresh_preview()
        page._queue_import([source], page._is_file_supported)
    finally:
        release.set()
    wait_page(page)
    assert page.selected_files == [source]
    assert ui.table_preview.model().rowCount() == 1
    assert cell(ui.table_preview, 0, 1) == "2" and ui.btn_execute.isEnabled()


def test_template_lock_contention_warns_without_waiting(workspace, monkeypatch):
    from file_toolbox.common import store_lock

    open_page, messages = workspace
    page, _ = open_page(FileRenamerDialog, ("新-", True), ("忙碌", True))
    page.ui.btn_add_prefix.click()
    delays = []

    class Busy:
        def acquire(self, *, timeout):
            delays.append(timeout)
            return False

    monkeypatch.setattr(store_lock, "_thread_lock_for", lambda _key: Busy())
    page.ui.btn_save_template.click()
    assert delays == [0] and "稍后" in messages[-1][1]
    assert not page._template_svc.template_exists("忙碌")


def test_replacements_that_cancel_each_other_are_labeled_as_unchanged(workspace):
    open_page, _ = workspace
    page, _ = open_page(
        ContentReplaceDialog, ("甲", True), ("乙", True), ("乙", True), ("甲", True)
    )
    ui = page.ui
    ui.btn_simple_replace.click()
    ui.btn_simple_replace.click()
    wait_page(page)
    assert cell(ui.table_preview, 0, 1) == "2" and cell(ui.table_preview, 0, 4) == "内容不变"
    assert not ui.btn_execute.isEnabled() and ui.btn_next_issue.isHidden()


def test_replace_confirmation_expires_if_a_new_preview_finishes_while_it_is_open(
    workspace, monkeypatch
):
    open_page, _ = workspace
    page, source = open_page(ContentReplaceDialog, ("甲", True), ("乙", True))
    ui = page.ui
    ui.btn_simple_replace.click()
    wait_page(page)
    assert cell(ui.table_preview, 0, 1) == "1"

    def refresh_in_modal(*args):
        assert "匹配 1 处" in args[2]
        source.write_text("甲方与甲方", encoding="utf-8")
        page._do_refresh_preview()
        wait_page(page)
        assert cell(ui.table_preview, 0, 1) == "2"
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", refresh_in_modal)
    ui.btn_execute.click()
    wait_page(page)
    assert source.read_text(encoding="utf-8") == "甲方与甲方"
    assert ui.btn_execute.isEnabled() and cell(ui.table_preview, 0, 1) == "2"


def test_rename_confirmation_counts_skipped_files_and_defaults_to_no(workspace, monkeypatch):
    open_page, _ = workspace
    page, source = open_page(FileRenamerDialog, ("存档-", True))
    other = Path("重复.txt")
    other.write_text("输入文件", encoding="utf-8")
    collision = Path("存档-重复.txt")
    collision.write_text("原有文件", encoding="utf-8")
    page.selected_files = [source, other]
    page.ui.btn_add_prefix.click()
    wait_page(page)
    answers = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: answers.append(args) or QMessageBox.StandardButton.No
    )
    page.ui.btn_execute.click()
    wait_page(page)
    assert len(answers) == 1
    message = answers[0][2]
    assert "重命名 1 个" in message and "另有 1 个" in message and "跳过" in message
    assert answers[0][-1] == QMessageBox.StandardButton.No
    assert (
        source.exists() and other.exists() and collision.read_text(encoding="utf-8") == "原有文件"
    )


@pytest.mark.parametrize("kind", [FileRenamerDialog, ContentReplaceDialog])
def test_confirmation_does_not_change_an_external_revision_or_skip_other_files(
    workspace, monkeypatch, kind
):
    open_page, messages = workspace
    renaming = kind is FileRenamerDialog
    page, source = open_page(kind, ("归档-", True) if renaming else ("甲", True), ("乙", True))
    other = Path("季报.txt")
    other.write_text("甲方", encoding="utf-8")
    page.selected_files = [source, other]
    ui = page.ui
    (ui.btn_add_prefix if renaming else ui.btn_simple_replace).click()
    wait_page(page)
    assert ui.btn_execute.isEnabled()

    def save_from_another_app(*_):
        source.write_text("外部新稿，甲方", encoding="utf-8")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", save_from_another_app)
    ui.btn_execute.click()
    wait_page(page)
    assert source.exists() and source.read_text(encoding="utf-8") == "外部新稿，甲方"
    assert any("预览" in text and source.name in text for _, text in messages)
    if renaming:
        assert not Path("归档-月报.txt").exists()
        assert Path("归档-季报.txt").read_text(encoding="utf-8") == "甲方"
        assert cell(ui.table_preview, 0, 2) == f"{source.stat().st_size} B"
    else:
        assert other.read_text(encoding="utf-8") == "乙方"
        assert not list(page._svc._backup_dir.glob("月报_*.txt"))


def test_legacy_format_option_updates_preview_without_reopening_office(workspace, monkeypatch):
    open_page, _ = workspace
    page, source = open_page(ContentReplaceDialog, ("甲", True), ("乙", True))
    files = [source.with_suffix(ext) for ext in (".DOC", ".xls", ".xlsx")]
    for path in files:
        path.write_bytes(b"sample")
    files.append(Path("missing.doc"))
    page.selected_files = files
    previews = []

    def preview(paths, operations, *args, **kwargs):
        previews.append(paths)
        return {
            path: {
                "status": "文件不存在" if index == 3 else "准备就绪",
                "match_count": 1,
                "estimated": True,
                "failed": index == 3,
                "needs_conversion": index == 0,
            }
            for index, path in enumerate(paths)
        }

    monkeypatch.setattr(page._svc, "preview_replace", preview)
    page.ui.btn_simple_replace.click()
    wait_page(page)
    table = page.ui.table_preview

    def formats():
        return [cell(table, row, 3) for row in range(4)]

    assert formats() == ["DOC", "XLS", "XLSX", "—"]
    table.setCurrentIndex(table.model().index(1, 0))
    page.ui.chk_keep_new_format.click()
    assert formats() == ["DOCX", "XLSX", "XLSX", "—"]
    assert table.currentIndex().row() == 1
    page.ui.chk_keep_new_format.click()
    wait_page(page)
    assert formats() == ["DOC", "XLS", "XLSX", "—"]
    assert len(previews) == 1


def test_upgrade_refresh_tracks_only_published_paths_and_keeps_other_inputs(workspace, monkeypatch):
    open_page, messages = workspace
    page, _ = open_page(ContentReplaceDialog, ("甲", True), ("乙", True))
    first, second = Path("已完成.doc"), Path("冲突.doc")
    modern = first.with_suffix(".docx")
    conflict = second.with_suffix(".docx")
    for path in (first, second, conflict):
        path.write_bytes(b"original")
    previews = []

    def preview(paths, *_args, **_kwargs):
        previews.append(list(paths))
        return {
            path: {
                "status": "准备就绪",
                "match_count": int(path.suffix == ".doc"),
                "estimated": True,
                "source_stat": path.stat(),
            }
            for path in paths
        }

    def convert(paths, *_args, **_kwargs):
        assert paths == [first, second]
        first.rename(modern)
        return {
            "success_count": 1,
            "total_replacements": 1,
            "errors": [f"{second}: 目标文件已存在"],
            "upgraded": {first: modern},
        }

    monkeypatch.setattr(page._svc, "preview_replace", preview)
    monkeypatch.setattr(page._svc._word_handler, "batch_replace", convert)
    page.selected_files = [first, second]
    page.ui.chk_keep_new_format.setChecked(True)
    page.ui.btn_simple_replace.click()
    wait_page(page)
    page.ui.btn_execute.click()
    wait_page(page)
    assert page.selected_files == [modern, second]
    assert previews == [[first, second], [modern, second]]
    assert [cell(page.ui.table_preview, i, 0) for i in (0, 1)] == [modern.name, second.name]
    assert any("目标文件已存在" in body for _, body in messages)
    assert conflict.read_bytes() == b"original"


def test_format_upgrade_drops_rejoined_alias_before_legacy_path_disappears(workspace, monkeypatch):
    open_page, _ = workspace
    page, _ = open_page(ContentReplaceDialog, ("甲", True), ("乙", True))
    source, other = Path("月报.xls"), Path("保留.xls")
    source.write_bytes(b"old")
    other.write_bytes(b"other")
    Path("入口").mkdir()
    alias = Path("入口") / ".." / source
    modern = alias.with_suffix(".xlsx")
    existing = other.with_suffix(".xlsx")
    existing.write_bytes(b"keep")
    initial = [alias, source, other]

    # 仅模拟首次离线预览，执行阶段入口已经指向月报。
    def preview(paths, *_args, **_kwargs):
        return {
            p: {
                "status": "准备就绪",
                "match_count": 1,
                "estimated": True,
                "source_stat": None if paths == initial and p == alias else p.stat(),
            }
            for p in paths
        }

    def upgrade(paths, *_args, **_kwargs):
        assert paths == [alias, other]
        alias.rename(modern)
        return {
            "success_count": 1,
            "total_replacements": 1,
            "errors": ["保留.xls 目标已存在"],
            "upgraded": {alias: modern},
        }

    monkeypatch.setattr(page._svc, "preview_replace", preview)
    monkeypatch.setattr(page._svc._excel_handler, "batch_replace", upgrade)
    page.selected_files = initial
    page.ui.chk_keep_new_format.setChecked(True)
    page.ui.btn_simple_replace.click()
    wait_page(page)
    page.ui.btn_execute.click()
    wait_page(page)
    assert page.selected_files == [modern, other]
    assert existing.read_bytes() == b"keep"
    source.write_bytes(b"another report")
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert list(page._preview_stats) == [modern, other]
    assert source.read_bytes() == b"another report"
