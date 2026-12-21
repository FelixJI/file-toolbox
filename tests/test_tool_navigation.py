"""侧栏交互回归：真实点击/键盘、窄窗布局、ID 绑定和事务式懒加载。"""

from dataclasses import replace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QPushButton, QScrollArea, QWidget

from file_toolbox.common.tool_registry import TOOL_SPECS, NavigationGroup
from file_toolbox.gui import main_window as mw


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    # 普通源码窗口不进行自动检查；测试不会触发网络或操作文件。
    win = mw.MainWindow()
    yield win
    win.close()


def _show(win, app, width, height):
    win.resize(width, height)
    win.show()
    app.processEvents()
    assert win.size().toTuple() == (width, height)


def _mouse_item(tree, item):
    rect = tree.visualItemRect(item)
    assert tree.viewport().rect().contains(rect.center())
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())


def test_all_registered_tools_open_from_grouped_sidebar(window, app):
    _show(window, app, 1120, 700)
    nav = window._navigation
    tree = nav._tree
    assert [tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())] == [
        group.value for group in NavigationGroup
    ]
    assert [
        [
            tree.topLevelItem(i).child(j).data(0, Qt.ItemDataRole.UserRole)
            for j in range(tree.topLevelItem(i).childCount())
        ]
        for i in range(tree.topLevelItemCount())
    ] == [
        ["rename", "mkdir"],
        ["pdf", "pdf_sort", "replace", "markdown_convert", "document_batch"],
        ["excel_merge", "attendance", "plan_schedule"],
        ["invoice"],
    ]
    assert window._stack.count() == 1
    for spec in TOOL_SPECS[:-1]:
        item = nav._items[spec.tool_id]
        tree.scrollToItem(item)
        _mouse_item(tree, item)
        assert item.isSelected() and not nav._about.isChecked()
        assert window._current_tool_id == spec.tool_id
        assert window._stack.currentWidget().widget() is getattr(window, spec.attr)
        assert window._history_key() == spec.history_key
    assert window._stack.count() == 12 and window._about_tab is None
    QTest.mouseClick(nav._about, Qt.MouseButton.LeftButton)
    assert window._stack.count() == 13 and window._stack.currentWidget() is window._about_tab
    assert nav._about.isChecked() and tree.selectedItems() == []
    assert not window.btn_history.isEnabled()
    assert window._update_tab.btn_check_update.isEnabled()


def test_30_tools_can_be_scrolled_and_opened_by_keyboard_and_mouse(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    template = TOOL_SPECS[0]
    specs = [
        replace(
            template,
            tool_id=f"sim_{n}",
            label=f"模拟工具 {n + 1:02}",
            attr=f"_sim_{n}",
            group=list(NavigationGroup)[n // 8],
            order=n,
        )
        for n in reversed(range(30))
    ]
    created = []

    def create(spec):
        created.append(spec.tool_id)
        return QWidget()

    monkeypatch.setattr(mw, "create_tab", create)
    win = mw.MainWindow(specs=[TOOL_SPECS[-1], *specs])
    _show(win, app, 1100, 400)
    nav = win._navigation
    tree = nav._tree
    assert win._current_tool_id is None and not created
    assert win.navigate_to("sim_29")  # 指定起点；侧栏显示仍按 group/order。
    assert tree.verticalScrollBar().maximum() > 0
    assert tree.accessibleName() == "工具分组"

    tree.setFocus()
    QTest.keyClick(tree, Qt.Key.Key_Home)
    group = tree.topLevelItem(0)
    assert tree.currentItem() is group and group.isExpanded()
    QTest.keyClick(tree, Qt.Key.Key_Space)
    assert not group.isExpanded() and win._current_tool_id == "sim_29"
    QTest.keyClick(tree, Qt.Key.Key_Right)
    assert group.isExpanded()
    QTest.keyClick(tree, Qt.Key.Key_Home)
    for n in range(30):
        item = nav._items[f"sim_{n}"]
        before = win._current_tool_id
        QTest.keyClick(tree, Qt.Key.Key_Down)
        if tree.currentItem().parent() is None:
            QTest.keyClick(tree, Qt.Key.Key_Down)
        assert tree.currentItem() is item
        assert win._current_tool_id == before and nav._items[before].isSelected()
        QTest.keyClick(tree, Qt.Key.Key_Return)
        assert win._current_tool_id == f"sim_{n}" and item.isSelected()
    assert created == ["sim_29", *(f"sim_{i}" for i in range(29))]
    assert win._stack.count() == 31 and tree.verticalScrollBar().value() > 0

    # 鼠标也能到达两端；滚动本身不应改变选中页或把底部入口滚出视野。
    tree.scrollToTop()
    _mouse_item(tree, group)
    assert not group.isExpanded() and win._current_tool_id == "sim_29"
    _mouse_item(tree, group)
    _mouse_item(tree, nav._items["sim_0"])
    viewport = tree.viewport()
    point = viewport.rect().center()
    wheel = QWheelEvent(
        QPointF(point),
        QPointF(viewport.mapToGlobal(point)),
        QPoint(),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    for _ in range(45):
        QApplication.sendEvent(viewport, wheel)
    app.processEvents()
    assert nav._about.isVisible() and win._current_tool_id == "sim_0"
    _mouse_item(tree, nav._items["sim_29"])
    assert win._current_tool_id == "sim_29" and len(created) == 30
    win.close()


def test_narrow_manual_navigation_failure_can_retry_without_losing_focus_or_selection(
    window, app, monkeypatch
):
    _show(window, app, 950, 640)
    nav = window._navigation
    tree = nav._tree
    assert tree.isHidden()
    assert window.navigate_to("rename")
    previous = window._stack.currentWidget()
    original = mw.create_tab
    calls = []

    def flaky(spec):
        calls.append(spec.tool_id)
        if len(calls) == 1:
            raise RuntimeError("临时失败")
        return original(spec)

    monkeypatch.setattr(mw, "create_tab", flaky)
    nav._toggle.setFocus()
    QTest.keyClick(nav._toggle, Qt.Key.Key_Space)
    assert tree.isVisible()
    QTest.keyClick(nav._toggle, Qt.Key.Key_Tab)
    assert nav._home.hasFocus()
    QTest.keyClick(nav._home, Qt.Key.Key_Tab)
    assert tree.hasFocus()
    QTest.keyClick(tree, Qt.Key.Key_Down)
    QTest.keyClick(tree, Qt.Key.Key_Return)
    assert tree.isVisible() and tree.hasFocus()
    assert tree.currentItem() is nav._items["mkdir"] and not tree.currentItem().isSelected()
    assert nav._items["rename"].isSelected() and window._stack.currentWidget() is previous
    assert window._history_key() == "rename"
    assert "临时失败" in window.statusBar().currentMessage()
    QTest.keyClick(tree, Qt.Key.Key_Return)  # 不必先换到另一行再回来
    assert tree.isHidden() and nav._toggle.hasFocus()
    assert calls == ["mkdir", "mkdir"] and window._history_key() == "mkdir"
    assert window._current_tool_id == "mkdir" and nav._items["mkdir"].isSelected()


@pytest.mark.parametrize("size", [(950, 640), (633, 426)])
def test_narrow_workspace_primary_controls_are_reachable(window, app, size):
    """633×426 逻辑像素约为 150% 缩放下的 950×640 物理尺寸。"""
    width, height = size
    _show(window, app, width, height)
    nav = window._navigation
    assert nav._tree.isHidden()
    assert nav._toggle.y() < 16
    assert nav.height() - nav._about.geometry().bottom() <= 16
    assert not window.btn_history.isVisible()

    QTest.mouseClick(nav._toggle, Qt.MouseButton.LeftButton)
    assert nav._tree.isVisible()
    _mouse_item(nav._tree, nav._items["rename"])
    app.processEvents()
    assert nav._tree.isHidden() and window._current_tool_id == "rename"
    assert window.btn_history.isVisible() and window.btn_history.isEnabled()

    primary = {
        "rename": "btn_execute",
        "mkdir": "btn_create_folders",
        "pdf": "btn_generate",
        "replace": "btn_execute",
        "attendance": "btn_preview",
        "invoice": "btn_parse",
        "excel_merge": "btn_merge",
        "pdf_sort": "btn_sort",
        "plan_schedule": "btn_generate",
        "markdown_convert": "btn_convert",
        "document_batch": "btn_export",
        "about": "btn_check_update",
    }
    for tool_id, button_name in primary.items():
        assert window.navigate_to(tool_id)
        app.processEvents()
        container = window._stack.currentWidget()
        area = container if isinstance(container, QScrollArea) else window._about_tab._scroll
        button = (
            window._update_tab.btn_check_update
            if tool_id == "about"
            else container.findChild(QPushButton, button_name)
        )
        assert button is not None and button.isVisible(), tool_id
        # 离屏平台可能没有中文字体，内容宽度与原生 Windows 不同；
        # 验证主操作可滚入视野，而非钉死字体、尺寸和滚动范围。
        area.ensureWidgetVisible(button, 0, 0)
        app.processEvents()
        assert (
            area.viewport()
            .rect()
            .contains(QRect(button.mapTo(area.viewport(), QPoint()), button.size()))
        ), tool_id

    assert window.navigate_to("rename")
    app.processEvents()
    rename = window._rename_tab
    area = window._stack.currentWidget()
    for button in (
        rename.ui.btn_refresh_preview,
        rename.ui.btn_load_template,
        rename.ui.btn_save_template,
    ):
        area.ensureWidgetVisible(button, 0, 0)
        assert (
            area.viewport()
            .rect()
            .contains(QRect(button.mapTo(area.viewport(), QPoint()), button.size()))
        )


@pytest.mark.parametrize("tool_id", ["rename", "mkdir", "pdf", "replace"])
def test_escape_does_not_dismiss_embedded_dialog_or_block_real_popups(window, app, tool_id):
    _show(window, app, 950, 640)
    assert window.navigate_to(tool_id)
    app.processEvents()
    page = window._stack.currentWidget().widget()
    assert isinstance(page, QDialog) and not page.isWindow()
    child = page.findChild(QPushButton)
    assert child is not None
    child.setFocus()
    QTest.keyClick(child, Qt.Key.Key_Escape)
    assert page.isVisible()
    assert window.navigate_to("about") and window.navigate_to(tool_id)
    assert page.isVisible() and window._stack.currentWidget().widget() is page

    popup = QDialog(page)
    popup.setModal(True)
    edit = QLineEdit(popup)
    popup.show()
    edit.setFocus()
    QTest.keyClick(edit, Qt.Key.Key_Escape)
    assert not popup.isVisible() and page.isVisible()


@pytest.mark.parametrize(("tool_id", "after_insert"), [("mkdir", False), ("about", True)])
def test_stack_insertion_failure_does_not_commit_page(window, monkeypatch, tool_id, after_insert):
    assert window.navigate_to("rename")
    stack = window._stack
    prior = stack.currentWidget()
    created = []
    original_create = mw.create_tab
    original_add = stack.addWidget

    def tracked_create(spec):
        page = original_create(spec)
        created.append(page)
        return page

    def broken_add(widget):
        if after_insert:
            original_add(widget)
        raise RuntimeError("入栈失败")

    monkeypatch.setattr(mw, "create_tab", tracked_create)
    with monkeypatch.context() as patch:
        patch.setattr(stack, "addWidget", broken_add)
        assert not window.navigate_to(tool_id)
    assert "入栈失败" in window.statusBar().currentMessage()
    assert tool_id not in window._page_containers
    attr = window._spec_by_id[tool_id].attr
    assert getattr(window, attr) is None and window._update_tab is None
    assert stack.count() == 2 and stack.currentWidget() is prior
    assert window._navigation._items["rename"].isSelected() and window._history_key() == "rename"
    assert window.navigate_to(tool_id)
    assert stack.count() == 3 and created[0] is not created[1] is getattr(window, attr)


def test_resize_threshold_respects_manual_choice_within_same_width_range(window, app):
    _show(window, app, 1130, 640)
    nav = window._navigation
    assert nav._tree.isVisible()
    QTest.mouseClick(nav._toggle, Qt.MouseButton.LeftButton)
    window.resize(1100, 680)
    app.processEvents()
    assert nav._tree.isHidden()
    window.resize(950, 640)
    app.processEvents()
    QTest.mouseClick(nav._toggle, Qt.MouseButton.LeftButton)
    window.resize(900, 630)
    app.processEvents()
    assert nav._tree.isVisible()
    window.resize(1100, 630)
    app.processEvents()
    assert nav._tree.isVisible()
    window.resize(950, 630)
    app.processEvents()
    assert nav._tree.isHidden()


def test_live_palette_change_refreshes_cached_pages_icons_and_inactive_task_selection(window, app):
    from PySide6.QtGui import QColor, QPalette

    _show(window, app, 1100, 760)
    home = window._home
    home.search.setText("改名")
    card = home.catalog.cards["rename"]
    window._open_task_center()
    tasks = window._task_center.tasks
    assert window.navigate_to("replace")
    page = window._replace_tab
    saved = app.palette()
    palette = QPalette(saved)
    for role, value in (
        (QPalette.ColorRole.WindowText, "#f5ede0"),
        (QPalette.ColorRole.Text, "#f5ede0"),
        (QPalette.ColorRole.Window, "#132432"),
        (QPalette.ColorRole.Base, "#112438"),
        (QPalette.ColorRole.Highlight, "#f7b74a"),
        (QPalette.ColorRole.HighlightedText, "#251b14"),
    ):
        palette.setColor(role, QColor(value))

    def darkest_opaque_pixel(icon):
        image = icon.pixmap(16, 16).toImage()
        return min(
            color.lightness()
            for x in range(image.width())
            for y in range(image.height())
            if (color := image.pixelColor(x, y)).alpha() > 220
        )

    try:
        app.setPalette(palette)
        app.processEvents()
        assert page is window._replace_tab and page.isVisible()
        assert home.search.text() == "改名"
        assert window._page_title.palette().windowText().color() == palette.windowText().color()
        assert page.ui.groupBox_files.palette().window().color() == palette.base().color()
        assert darkest_opaque_pixel(window._navigation._home.icon()) > 200
        assert darkest_opaque_pixel(card.open_button.icon()) > 200
        assert (
            tasks.palette().color(QPalette.ColorGroup.Inactive, QPalette.ColorRole.Highlight)
            == palette.highlight().color()
        )
    finally:
        app.setPalette(saved)
        app.processEvents()
    assert window._page_title.palette().windowText().color() == saved.windowText().color()
