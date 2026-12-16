"""文档整理页布局与临时样本：宽屏三栏/窄窗分区真实测量，DOCX/PDF 无 AI 复核并导出。"""

from __future__ import annotations

import time

import pytest
from document_batch_gui_helpers import (
    extracted,
    install_fake_preview,
    make_tab,
    row_of,
    scan,
    settle,
    wait_preview,
    write_docx,
    write_pdf,
)
from document_batch_gui_helpers import (
    quiet_boxes as _quiet_boxes,
)
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QScrollArea

from file_toolbox.gui import main_window as mw

pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def quiet_boxes(monkeypatch):
    return _quiet_boxes(monkeypatch)


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    win = mw.MainWindow()
    yield win
    win.close()


def _show(win, app, width, height):
    win.resize(width, height)
    win.show()
    app.processEvents()
    return win


def _columns(tab):
    return [tab.tree_groups, tab.preview_view, tab.detail]


@pytest.mark.parametrize("size", [(1360, 800), (1500, 900)])
def test_wide_window_shows_three_columns_without_squeezing(window, app, size):
    _show(window, app, *size)
    assert window.navigate_to("document_batch")
    app.processEvents()
    tab = window._document_batch_tab
    tab._go_step(1)
    app.processEvents()
    page = window._stack.currentWidget()
    area = page if isinstance(page, QScrollArea) else window._about_tab._scroll
    assert tab.workspace.wide, "宽窗应并排三栏"
    for widget in _columns(tab):
        assert widget.isVisible() and widget.width() >= 180
    left, center, right = (
        widget.mapTo(tab.workspace, widget.rect().topLeft()).x() for widget in _columns(tab)
    )
    assert left < center < right and right + tab.detail.width() <= tab.workspace.width() + 1
    assert tab.minimumSizeHint().width() <= area.viewport().width()
    assert not tab.workspace.section_combo.isVisible()
    # 左栏约三成、中栏最宽、右栏留足人工分类输入框。
    total = tab.workspace.width()
    left_width = tab.tree_groups.parentWidget().width()
    assert total * 0.26 <= left_width <= total * 0.34, (left_width, total)
    assert tab.preview_view.parentWidget().width() > left_width
    assert tab.edt_category.width() >= 200, tab.edt_category.width()
    assert tab.lbl_preview_file.isVisible() and tab.lbl_decision_file.isVisible()


@pytest.mark.parametrize("size", [(950, 640), (633, 426)])
def test_narrow_window_switches_sections_instead_of_squeezing(window, app, size):
    """633×426 逻辑像素约为 150% 缩放下的 950×640 物理尺寸。"""
    _show(window, app, *size)
    assert window.navigate_to("document_batch")
    app.processEvents()
    tab = window._document_batch_tab
    tab._go_step(1)
    app.processEvents()
    page = window._stack.currentWidget()
    area = page if isinstance(page, QScrollArea) else window._about_tab._scroll
    assert not tab.workspace.wide
    assert tab.workspace.section_combo.isVisible() and not tab.workspace.stack.isHidden()
    if size == (950, 640):
        assert area.verticalScrollBar().maximum() == 0
    assert tab.minimumSizeHint().width() <= area.viewport().width()
    for index, widget in enumerate(_columns(tab)):
        tab.workspace.show_section(index)
        app.processEvents()
        assert tab.workspace.stack.currentIndex() == index
        assert widget.isVisible() and widget.width() >= 180
    assert tab.btn_export.isVisible()
    # 底部分区按钮：滚到决定控件处也能切分区，当前文件标识在每个分区都可见。
    for index in range(3):
        button = tab.findChild(QPushButton, f"btn_section_{index}")
        assert button.isVisible()
        button.click()
        app.processEvents()
        assert tab.workspace.stack.currentIndex() == index and button.isChecked()
    assert tab.lbl_current.isVisible()
    tab.workspace.show_section(1)
    assert tab.lbl_preview_file.isVisible() and not tab.lbl_decision_file.isVisible()
    tab.workspace.show_section(2)
    app.processEvents()
    assert tab.lbl_decision_file.isVisible() and tab.lbl_current.isVisible()


def test_docx_pdf_temporary_samples_review_and_export_without_ai(
    app, tmp_path, monkeypatch, quiet_boxes
):
    tab = make_tab(monkeypatch, tmp_path)
    source = tmp_path / "src"
    source.mkdir()
    write_docx(source / "协议.docx", "Supplier shall respond within 24 hours.")
    write_pdf(source / "协议.pdf", "Supplier shall respond within 36 hours.")
    (source / "其他.txt").write_text("无关内容", encoding="utf-8")
    scan(app, tab)
    assert tab._review.report.scan_summary.failed == 0
    tab.table.selectRow(row_of(tab, "协议.docx"))
    wait_preview(app, tab)
    assert all(
        "AI" not in b.text() and "自动" not in b.text() for b in tab.findChildren(QPushButton)
    )
    assert all(
        g.state == "pending" and g.representative is None for g in tab._decisions.groups
    )  # 扫描后一律待定，代表只能人工指定
    preview = tab.preview_view.toPlainText()
    assert "Supplier shall respond within 24 hours." in preview and "docx" in preview
    assert "对比" in tab.diff_view.toPlainText()

    # 分组树里选成员即选文件；指定代表后树与属性都显示确认结果，预览与差异仍对应同一文件。
    def find_member(name):
        for i in range(tab.tree_groups.topLevelItemCount()):
            head = tab.tree_groups.topLevelItem(i)
            for j in range(head.childCount()):
                if name in head.child(j).text(0):
                    return head, head.child(j)
        raise AssertionError(name)

    head, member = find_member("协议.pdf")
    assert "2 个成员" in head.text(0) and "待定" in head.text(0)
    tab.tree_groups.setCurrentItem(member)
    QTest.keyClick(tab.tree_groups, Qt.Key.Key_Down)
    app.processEvents()
    assert tab._selected() and all(s.relative_path != "协议.docx" for s in tab._selected())
    tab.tree_groups.setCurrentItem(member)
    app.processEvents()
    assert [s.relative_path for s in tab._selected()] == ["协议.pdf"]
    tab.btn_reviewed.click()
    app.processEvents()
    assert find_member("协议.pdf")[0].text(0).endswith("· 已审阅 · 代表 协议.pdf · 2 个成员")
    assert "代表：协议.pdf" in tab.detail.toPlainText()
    assert "SourceRef" not in tab.detail.toPlainText() and "None" not in tab.detail.toPlainText()
    assert "协议.pdf" in tab.lbl_current.text()
    assert "已审阅" in tab.lbl_decision_file.text() and "非代表" not in tab.lbl_decision_file.text()
    assert "suggestion" not in tab.detail.toPlainText().lower()
    # 建议只是候选：确认前该组仍是待定（上面已断言），页面没有任何 AI/自动决定入口。

    tab.btn_preview.click()
    settle(app, tab)
    assert tab.steps.currentIndex() == 2 and "publish" in tab.plan_view.toPlainText()
    tab.btn_export.click()
    settle(app, tab)
    assert tab.steps.currentIndex() == 3 and "新增 1" in tab.report_view.toPlainText()
    assert "报告：" in tab.report_view.toPlainText()
    published = list((tmp_path / "out" / "publish").rglob("*.pdf"))
    assert len(published) == 1 and published[0].read_bytes() == (source / "协议.pdf").read_bytes()


@pytest.fixture
def paused_preview(monkeypatch):
    from threading import Event

    from file_toolbox.gui.dialogs import document_batch_tab

    started, resume = Event(), Event()
    extract = document_batch_tab.extract_text

    def pause(*args, **kwargs):
        started.set()
        assert resume.wait(10)
        return extract(*args, **kwargs)

    monkeypatch.setattr(document_batch_tab, "extract_text", pause)
    try:
        yield started, resume
    finally:
        resume.set()


def test_close_waits_for_preview_thread_and_drops_its_result(
    app, tmp_path, monkeypatch, quiet_boxes, paused_preview
):
    tab = make_tab(monkeypatch, tmp_path)
    write_texts_source = tmp_path / "src"
    write_texts_source.mkdir()
    (write_texts_source / "a.txt").write_text("hello", encoding="utf-8")
    scan(app, tab)
    tab.show()
    app.processEvents()
    tab.table.selectRow(0)
    assert tab._preview_worker is not None
    started, resume = paused_preview
    assert started.wait(5)
    tab.close()
    app.processEvents()
    assert tab.isVisible() and tab._preview_closing  # 线程未结束前不关闭，避免泄漏
    resume.set()
    assert tab._preview_worker.wait(20_000)
    deadline = 50
    while tab.isVisible() and deadline:
        app.processEvents()
        deadline -= 1
    assert not tab.isVisible() and tab._preview_worker is None
    # 已结束的预览线程不保留：deleteLater 后页面下没有残留 QThread。
    from PySide6.QtCore import QEvent, QThread

    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert tab.findChildren(QThread) == []


def test_tree_selection_during_batched_rendering_targets_the_clicked_member(
    app, tmp_path, monkeypatch, quiet_boxes
):
    """压测：大批次分批渲染时在树里点到尚未渲染的成员，立即补渲染并选中该文件。"""
    from file_toolbox.gui.dialogs import document_batch_tab

    install_fake_preview(monkeypatch)
    monkeypatch.setattr(document_batch_tab, "_BATCH_ROWS", 10)
    tab = make_tab(monkeypatch, tmp_path)
    source = tmp_path / "src"
    source.mkdir()
    for index in range(120):
        (source / f"合同_{index:03d}.txt").write_text(f"第 {index} 份合同正文", encoding="utf-8")
    tab.btn_scan.click()
    assert tab._worker is not None and tab._worker.wait(20_000)
    app.processEvents()  # 只消费一次：首批 10 行已渲染，其余仍在定时器里排队
    assert tab._worker is None and tab._batch_timer.isActive()
    assert 10 <= tab.table.rowCount() < 120
    tab.table.selectRow(0)
    assert "合同_000.txt" in tab.lbl_current.text()
    tab._preview_worker.complete(extracted("第 0 份合同正文"))
    tab._refresh_table()
    tab.table.selectRow(1)
    tab._render_all_rows()
    assert tab._selected() == [tab._rows[1]]
    assert "合同_001.txt" in tab.lbl_current.text()
    tab._preview_worker.complete(extracted("第 1 份合同正文"))
    tab._refresh_table()
    target = next(s for s in tab._member_items if s.relative_path == "合同_119.txt")
    tab.tree_groups.setCurrentItem(tab._member_items[target])
    app.processEvents()
    assert tab.table.rowCount() == 120 and tab._row_data is None  # 点到未渲染成员：立即渲染完
    assert tab._selected() == [target]
    assert tab._preview_worker is not None and tab._preview_worker_source == target
    assert "合同_119.txt" in tab.lbl_current.text()
    assert "合同_119.txt" in tab.lbl_decision_file.text()
    group_index = next(i for i, g in enumerate(tab._decisions.groups) if target in g.members)
    assert tab.table.item(row_of(tab, "合同_119.txt"), 1).text() == f"G{group_index + 1}"
    assert tab.tree_groups.topLevelItem(group_index).text(0).startswith(f"G{group_index + 1} ")
    assert [tab.tree_groups.selectedItems()] == [[tab._member_items[target]]]  # 树与表同步
    tab._preview_worker.complete(extracted("第 119 份合同正文"))
    assert tab.preview_view.toPlainText().startswith("body: 第 119 份合同正文")
    tab._refresh_table()
    tab._append_root(f"other={tmp_path / 'other'}")
    app.processEvents()
    assert not tab.table.rowCount() and tab._review is None
    assert not tab.preview_view.toPlainText() and not tab.detail.toPlainText()
    assert "合同_119" not in tab.lbl_current.text()


def test_close_with_finished_preview_still_in_event_queue(window, app, tmp_path, quiet_boxes):
    from document_batch_gui_helpers import write_texts

    assert window.navigate_to("document_batch")
    tab = window._document_batch_tab
    write_texts(tmp_path / "src")
    tab.lst_roots.addItem(f"r={tmp_path / 'src'}")
    _show(window, app, 1360, 800)
    scan(app, tab)
    tab.table.selectRow(0)
    assert tab._preview_worker.wait(20_000)
    assert tab._preview_worker is not None
    window.close()
    deadline = time.monotonic() + 5
    while window.isVisible() and time.monotonic() < deadline:
        app.processEvents()
    assert not window.isVisible()
    app.processEvents()
    assert tab._preview_worker is None and not tab.preview_view.toPlainText()


def test_main_window_close_awaits_every_preview_thread(
    window, app, tmp_path, quiet_boxes, paused_preview
):
    """主窗口关闭：在途预览线程（含被取代但仍在跑的）都被 findChildren(QThread) 等到，结束后不残留。"""
    from document_batch_gui_helpers import write_texts
    from PySide6.QtCore import QEvent, QThread

    assert window.navigate_to("document_batch")
    tab = window._document_batch_tab
    write_texts(tmp_path / "src")
    tab.lst_roots.addItem(f"r={tmp_path / 'src'}")
    _show(window, app, 1360, 800)
    scan(app, tab)
    tab._go_step(1)
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    started, resume = paused_preview
    assert started.wait(5)
    tab.table.selectRow(row_of(tab, "合同_V2.txt"))  # 旧线程被取代但仍在跑
    running = [t for t in tab.findChildren(QThread) if t.isRunning()]
    assert len(running) == 1 and running[0] is tab._preview_worker
    window.close()
    app.processEvents()
    assert window.isVisible() and window._close_requested  # 等待中，不关闭
    resume.set()
    assert running[0].wait(20_000)
    deadline = time.monotonic() + 10
    while window.isVisible() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert not window.isVisible()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert [t for t in tab.findChildren(QThread) if t.isRunning()] == []
