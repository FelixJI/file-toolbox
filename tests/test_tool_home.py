"""首页验收：真实 Qt 导航与临时 JSON 偏好，不启动 Office、网络或文件任务。"""

from dataclasses import replace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QVBoxLayout, QWidget

from file_toolbox.common import settings
from file_toolbox.common.tool_registry import TOOL_SPECS
from file_toolbox.gui import main_window as mw
from file_toolbox.gui.home_preferences import PREFERENCE_KEY
from file_toolbox.gui.selftest_driver import SelftestUpdateCoordinator


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    visits, windows = [], []
    real_create = mw.create_tab

    def fake_page(spec):
        visits.append(spec.tool_id)
        if spec.tool_id == "about":
            return real_create(spec)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLineEdit())
        return page

    def make(specs=None, size=(950, 640)):
        win = mw.MainWindow(SelftestUpdateCoordinator(), specs=specs)
        windows.append(win)
        win.resize(*size)
        win.show()
        win.activateWindow()
        app.processEvents()
        return win

    monkeypatch.setattr(mw, "create_tab", fake_page)
    yield make, visits
    for win in reversed(windows):
        win.close()


def _assert_home(win):
    assert win._stack.currentWidget() is win._home and win._current_tool_id is None
    assert win._navigation._home.isChecked() and not win._navigation._tree.selectedItems()
    assert not win.btn_history.isEnabled() and win._history_key() is None


def test_preferences_roundtrip_deduplicates_and_limits_recent(workspace):
    make, visits = workspace
    win = make()
    _assert_home(win)
    assert win._stack.count() == 1 and visits == []
    assert settings.get(PREFERENCE_KEY) is None
    home = win._home
    assert home.favorites.isHidden() and home.recent.isHidden()
    card = home.catalog.cards["rename"]
    card.star.click()
    assert home.favorites.active_ids == ("rename",) and home.favorites.isVisible()
    assert home.favorites.cards["rename"].star.isChecked()
    home.favorites.cards["rename"].star.click()
    assert home.favorites.active_ids == () and not card.star.isChecked()
    assert home.favorites.isHidden() and visits == []
    card.star.click()

    visited = [spec.tool_id for spec in TOOL_SPECS[:-1]]
    for tool_id in [*visited, "rename", "rename"]:
        assert win.navigate_to(tool_id)
    assert visits == visited
    expected_recent = ["rename", *list(reversed(visited[1:]))[:7]]
    assert settings.get(PREFERENCE_KEY) == {
        "favorites": ["rename"],
        "recent": expected_recent,
        "last_tool": "rename",
        "restore_last": True,
    }
    assert win.close()

    win = make()
    assert win._current_tool_id == "rename" and visits == [*visited, "rename"]
    assert win._stack.count() == 2 and win.btn_history.isEnabled()
    QTest.mouseClick(win._navigation._home, Qt.MouseButton.LeftButton)
    _assert_home(win)
    assert win._home.recent.isVisible()
    assert list(win._home.recent.active_ids) == expected_recent
    assert win._home.favorites.active_ids == ("rename",)
    win._home.restore.setFocus()
    QTest.keyClick(win._home.restore, Qt.Key.Key_Space)
    assert settings.get(PREFERENCE_KEY)["restore_last"] is False
    assert win.close()
    win = make()
    _assert_home(win)
    assert not win._home.restore.isChecked() and win._page_containers == {}
    assert visits == [*visited, "rename"]


def test_prunes_invalid_entries_and_does_not_substitute_for_removed_last(workspace):
    make, visits = workspace
    settings.set(
        PREFERENCE_KEY,
        {
            "favorites": ["mkdir", "rename", "mkdir", "pdf", ["rename"], False],
            "recent": ["pdf", "rename", "rename", "mkdir", None, {"bad": "shape"}],
            "last_tool": "pdf",
            "restore_last": True,
        },
    )
    win = make([spec for spec in TOOL_SPECS if spec.tool_id != "pdf"])
    _assert_home(win)
    assert win._home.favorites.active_ids == ("mkdir", "rename")
    assert win._home.recent.active_ids == ("rename", "mkdir")
    assert visits == []
    assert not win.navigate_to("pdf")
    assert win.navigate_to("mkdir")
    assert settings.get(PREFERENCE_KEY)["favorites"] == ["mkdir", "rename"]
    assert settings.get(PREFERENCE_KEY)["recent"] == ["mkdir", "rename"]


@pytest.mark.parametrize("contents", [b"{broken JSON", b"\xff", b"[]", b'{"workspace/home": []}'])
def test_corrupt_configuration_falls_back_to_home(workspace, contents):
    make, visits = workspace
    settings._settings_path().write_bytes(contents)
    win = make()
    _assert_home(win)
    assert not win._home.favorites.active_ids and not win._home.recent.active_ids
    assert visits == []
    assert settings._settings_path().read_bytes() == contents  # 不因读取失败覆盖原配置。


@pytest.mark.parametrize("value", ["false", 1, None, []])
def test_malformed_restore_switch_never_opens_a_valid_last_tool(workspace, value):
    make, visits = workspace
    settings.set(PREFERENCE_KEY, {"last_tool": "pdf", "restore_last": value})
    win = make()
    _assert_home(win)
    assert not win._home.restore.isChecked()
    assert visits == [] and win._pdf_tab is None
    win._home.restore.setChecked(True)
    assert win.close()
    assert make()._current_tool_id == "pdf" and visits == ["pdf"]


def test_transient_home_read_failure_preserves_original_preferences(workspace, monkeypatch):
    make, visits = workspace
    previous = {
        "favorites": ["rename"],
        "recent": ["rename"],
        "last_tool": "rename",
        "restore_last": False,
    }
    settings.set(PREFERENCE_KEY, previous)
    reads = []
    real_get = settings.get

    def fail_once(key, default=None):
        if key == PREFERENCE_KEY and key not in reads:
            reads.append(key)
            raise OSError("模拟首次读取失败")
        reads.append(key)
        return real_get(key, default)

    monkeypatch.setattr(settings, "get", fail_once)
    win = make()
    _assert_home(win)
    assert visits == []
    assert reads == ["window/geometry", "update/pending_apply", PREFERENCE_KEY]
    warning = win._home._preference_warning
    assert warning.isVisible() and "无法读取首页偏好" in warning.text()
    win._home.catalog.cards["mkdir"].star.click()
    win._home.restore.setChecked(False)
    assert win.navigate_to("mkdir")
    win._navigation._home.click()
    assert win._home.favorites.active_ids == ("mkdir",) and win._home.recent.active_ids == (
        "mkdir",
    )
    assert warning.isVisible()
    assert win.close()
    assert settings.get(PREFERENCE_KEY) == previous
    reopened = make()
    _assert_home(reopened)
    assert reopened._home.favorites.active_ids == ("rename",)
    assert not reopened._home.restore.isChecked() and visits == ["mkdir"]


@pytest.mark.parametrize("failing_key", ["window/geometry", "gh_proxies", "update/pending_apply"])
def test_required_settings_io_error_still_fails_closed_without_extra_home_read(
    app, tmp_path, monkeypatch, failing_key
):
    monkeypatch.chdir(tmp_path)
    reads, starts = [], []

    def broken_setting(key, default=None):
        reads.append(key)
        if key == failing_key:
            raise TimeoutError("模拟设置文件锁超时")
        return default

    monkeypatch.setattr(settings, "get", broken_setting)
    monkeypatch.setattr(mw, "is_packaged_runtime", lambda: True)
    monkeypatch.setattr(mw.UpdateWorker, "start", lambda *a: starts.append("update"))
    with pytest.raises(TimeoutError, match="模拟设置文件锁超时"):
        mw.MainWindow()
    assert reads.count(failing_key) == 1 and reads[-1] == failing_key
    assert PREFERENCE_KEY not in reads and starts == []


def test_failed_restore_or_result_never_records_a_visit(workspace, monkeypatch):
    make, visits = workspace
    previous = {"favorites": ["pdf"], "recent": ["rename"], "last_tool": "pdf"}
    settings.set(PREFERENCE_KEY, previous)
    fake_page = mw.create_tab

    def fail_pdf(spec):
        if spec.tool_id == "pdf":
            raise RuntimeError("模拟页面加载失败")
        return fake_page(spec)

    monkeypatch.setattr(mw, "create_tab", fail_pdf)
    win = make()
    _assert_home(win)
    assert "模拟页面加载失败" in win.statusBar().currentMessage()
    win._home.search.setText("生成PDF")
    QTest.keyClick(win._home.search, Qt.Key.Key_Return)
    _assert_home(win)
    assert win._home.search.text() == "生成PDF" and win._home.search.hasFocus()
    assert visits == [] and settings.get(PREFERENCE_KEY) == previous
    monkeypatch.setattr(mw, "create_tab", fake_page)
    QTest.keyClick(win._home.search, Qt.Key.Key_Return)
    assert win._current_tool_id == "pdf" and visits == ["pdf"]
    assert settings.get(PREFERENCE_KEY)["recent"] == ["pdf", "rename"]


def test_search_shortcuts_and_all_entries_reuse_same_page(workspace):
    make, visits = workspace
    win = make()
    mods = Qt.KeyboardModifier.ControlModifier
    home = win._home
    QTest.keyClick(win, Qt.Key.Key_K, mods)
    assert home.search.hasFocus()
    home.search.setText("文件名")
    home.restore.setFocus()
    home.findChild(QPushButton, "searchShortcut").click()
    assert home.search.hasFocus() and home.search.selectedText() == "文件名"
    assert home.catalog.active_ids == ("rename",)
    home.search.setText("ＰｄＦ")
    assert set(home.catalog.active_ids) == {"pdf", "pdf_sort", "invoice"}
    home.search.setText("不会匹配")
    assert home.catalog.empty.isVisible() and home.catalog.active_ids == ()
    QTest.keyClick(home.search, Qt.Key.Key_Return)
    assert win._stack.count() == 1 and visits == []
    home.search.setText("重命名")
    QTest.keyClick(home.search, Qt.Key.Key_Return)
    rename = win._rename_tab
    assert rename is not None and win._current_tool_id == "rename"
    edit = rename.findChild(QLineEdit)
    edit.setFocus()
    edit.setText("保留当前页面输入")
    QTest.keyClick(edit, Qt.Key.Key_K, mods)
    _assert_home(win)
    assert home.search.hasFocus()
    home.search.setText("PDF 排序")
    QTest.keyClick(home.search, Qt.Key.Key_K, mods)  # 再次聚焦不丢失 Esc 返回目标。
    assert home.search.selectedText() == "PDF 排序"
    QTest.keyClick(home.search, Qt.Key.Key_Escape)
    assert win._current_tool_id == "rename" and win._rename_tab is rename
    assert edit.text() == "保留当前页面输入" and edit.hasFocus()
    assert visits == ["rename"]

    win._navigation._home.click()
    _assert_home(win)
    home.search.setText("不存在")
    QTest.keyClick(home.search, Qt.Key.Key_Escape)
    _assert_home(win)
    assert home.search.text() == ""
    home.catalog.cards["rename"].star.click()
    for section in (home.favorites, home.recent, home.catalog):
        section.cards["rename"].open_button.click()
        assert win._rename_tab is rename and win._stack.currentWidget().widget() is rename
        win._navigation._home.click()
    win._navigation.tool_requested.emit("rename")
    assert win._rename_tab is rename and visits == ["rename"]


def test_escape_returns_from_sidebar_focus_and_restores_history_owner(workspace, monkeypatch):
    make, visits = workspace
    win = make()
    opened = []

    class HistorySpy:
        def __init__(self, _store, tool_id, _parent):
            opened.append(tool_id)

        def exec(self):
            return 0

    monkeypatch.setattr("file_toolbox.gui.dialogs.history_dialog.HistoryDialog", HistorySpy)
    assert win.navigate_to("mkdir") and win.btn_history.isEnabled()
    QTest.keyClick(win, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
    _assert_home(win)
    win._home.search.setText("重命名")
    toggle = win._navigation._toggle
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    assert toggle.hasFocus() and win._navigation._tree.isVisible()
    QTest.keyClick(toggle, Qt.Key.Key_Escape)
    assert win._current_tool_id == "mkdir" and win._stack.currentWidget().widget() is win._mkdir_tab
    assert win.btn_history.isEnabled() and visits == ["mkdir"]
    QTest.mouseClick(win.btn_history, Qt.MouseButton.LeftButton)
    assert opened == ["mkdir"]


def test_system_page_is_searchable_but_not_saved_in_home_preferences(workspace):
    make, visits = workspace
    settings.set(
        PREFERENCE_KEY,
        {"favorites": ["about", "mkdir"], "recent": ["about", "rename"], "last_tool": "about"},
    )
    win = make()
    _assert_home(win)
    home = win._home
    assert home.favorites.active_ids == ("mkdir",) and home.recent.active_ids == ("rename",)
    assert home.catalog.cards["about"].star is None and visits == []
    assert win.navigate_to("mkdir")
    saved = settings.get(PREFERENCE_KEY)
    assert saved["last_tool"] == "mkdir" and saved["recent"] == ["mkdir", "rename"]
    win._navigation._home.click()
    home.favorite_requested.emit("about")  # 防御无效偏好请求，不只是藏按钮。
    home.search.setText("更新")
    assert home.catalog.active_ids == ("about",)
    QTest.keyClick(home.search, Qt.Key.Key_Return)
    assert win._current_tool_id == "about" and not win.btn_history.isEnabled()
    assert settings.get(PREFERENCE_KEY) == saved
    assert win.close()
    assert make()._current_tool_id == "mkdir"


def test_card_body_opens_but_star_only_toggles_favorite(workspace, app):
    make, visits = workspace
    win = make()
    card = win._home.catalog.cards["rename"]
    QTest.mouseClick(card.star, Qt.MouseButton.LeftButton)
    app.processEvents()
    _assert_home(win)
    assert visits == [] and card.star.isChecked()
    pos = card.details.mapTo(win, card.details.rect().center())
    # 用窗口实际命中的控件验证事件路由（透明的标签本身不吃事件）。
    target = win.childAt(pos)
    assert target is card
    QTest.mouseClick(target, Qt.MouseButton.LeftButton, pos=target.mapFrom(win, pos))
    assert win._current_tool_id == "rename"
    win._navigation._home.click()
    app.processEvents()
    assert visits == ["rename"]


def test_home_search_uses_metadata_only(workspace, monkeypatch):
    from file_toolbox.core import office_capability
    from file_toolbox.gui.workers.file_scan_worker import FileScanWorker

    make, visits = workspace
    unexpected = []
    monkeypatch.setattr(
        office_capability, "tool_capability_statuses", lambda *a: unexpected.append("office")
    )
    monkeypatch.setattr(FileScanWorker, "start", lambda *a: unexpected.append("scan"))
    monkeypatch.setattr(mw.UpdateWorker, "start", lambda *a: unexpected.append("update"))
    win = make()
    home = win._home
    assert {s.tool_id for s in TOOL_SPECS} == set(home.catalog.active_ids)
    cards = home.catalog.cards
    for spec in TOOL_SPECS:
        card = cards[spec.tool_id]
        assert card.details.text() == spec.description and not card.open_button.icon().isNull()
    pdf = cards["pdf"].toolTip()
    assert all(text in pdf for text in ("Windows", "Office", "WPS", "Word", "PowerPoint"))
    assert pdf in cards["pdf"].open_button.accessibleDescription()
    replace_req = cards["replace"].toolTip()
    assert "Microsoft Office" in replace_req and "WPS" not in replace_req
    assert cards["markdown_convert"].toolTip() == "转 Word 需 Pandoc"
    assert cards["invoice"].toolTip() == ("PDF 发票解析需 pdfplumber（invoice 扩展）")
    assert not cards["rename"].toolTip()
    for query in ("办公", "Excel", "pdf", "Pandoc", "更新", ""):
        home.search.setText(query)
    assert visits == unexpected == [] and win._stack.count() == 1
    assert not win._update_worker.isRunning()


@pytest.mark.parametrize(("size", "columns"), [((633, 426), 2), ((950, 640), 3), ((1440, 800), 4)])
def test_cards_reflow_wrap_and_are_keyboard_reachable(workspace, app, size, columns):
    make, visits = workspace
    sample = replace(TOOL_SPECS[2], description="这是一段用来验证换行的长说明。" * 5)
    specs = (*TOOL_SPECS[:2], sample, *TOOL_SPECS[3:-1])  # 轻量夹具不模拟关于页。
    win = make(specs, size=size)
    assert win.size().toTuple() == size
    home = win._home
    catalog = home.catalog
    assert catalog._columns == columns
    area = home.scroll_area
    assert area.horizontalScrollBar().maximum() == 0
    for item in catalog.cards.values():
        label = item.details
        assert label.wordWrap() and label.height() >= label.heightForWidth(label.width())
        button = item.open_button
        assert button.width() >= button.sizeHint().width(), item.open_button.text()
    assert area.verticalScrollBar().value() == 0 and home.search.hasFocus()
    QTest.keyClick(home.search, Qt.Key.Key_Tab)
    assert home.restore.hasFocus()
    for tool_id in catalog.active_ids:
        card = catalog.cards[tool_id]
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        app.processEvents()
        assert card.open_button.hasFocus() and card.property("openFocused") is True
        rect = QRect(card.open_button.mapTo(area.viewport(), QPoint()), card.open_button.size())
        assert area.viewport().rect().contains(rect), tool_id
        QTest.keyClick(card.open_button, Qt.Key.Key_Tab)
        assert card.star.hasFocus()
    final_card = catalog.cards[catalog.active_ids[-1]]
    QTest.keyClick(final_card.star, Qt.Key.Key_Backtab)
    QTest.keyClick(final_card.open_button, Qt.Key.Key_Return)
    assert visits == [catalog.active_ids[-1]]


def test_home_respects_update_lock_and_close(workspace):
    make, visits = workspace
    win = make()
    win._set_business_tabs_locked(True)
    win._home.search.setText("目录")
    QTest.keyClick(win._home.search, Qt.Key.Key_Return)
    assert visits == ["mkdir"] and win._current_tool_id == "mkdir"
    assert not win._mkdir_tab.isEnabled() and not win.btn_history.isEnabled()
    win._navigation._home.click()
    _assert_home(win)
    assert win.close()
    assert not win.navigate_to("rename") and not win.navigate_to(None)
    assert visits == ["mkdir"]


def test_search_by_task_format_or_cli_command_then_open_first(workspace):
    make, visits = workspace
    window = make()
    home = window._home
    queries = {
        "批量改名": "rename",
        "新建多级目录": "mkdir",
        "文档归档": "document_batch",
        "提取表格": "markdown_convert",
        "Ｗｏｒｄ转ＰＤＦ": "pdf",
        "PPT 转 PDF": "pdf",
        "图片 合并": "pdf",
        "TXT替换": "replace",
        ".docx 查找": "replace",
        "excel-merge": "excel_merge",
        "PDF 排序": "pdf_sort",
    }
    for query, expected in queries.items():
        home.search.setText(query)
        assert home.catalog.active_ids[:1] == (expected,), query
    assert not visits
    home.search.setText("。")
    QTest.keyClick(home.search, Qt.Key.Key_Return)
    assert not visits
    home.search.setText("WORD 转 PDF")
    QTest.keyClick(home.search, Qt.Key.Key_Return)
    assert visits == ["pdf"] and window._current_tool_id == "pdf"
