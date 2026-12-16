"""文档整理页复核：同一时刻单个在途读取、过期回传不覆盖、预览失败不改决定、回退/重载保持一致。"""

from __future__ import annotations

import pytest
from document_batch_gui_helpers import (
    TEXT,
    extracted,
    install_fake_preview,
    make_tab,
    row_of,
    scan,
    write_texts,
)
from document_batch_gui_helpers import (
    quiet_boxes as _quiet_boxes,
)
from PySide6.QtWidgets import QApplication, QFileDialog

from file_toolbox.core.document_batch import write_decisions

pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def quiet_boxes(monkeypatch):
    return _quiet_boxes(monkeypatch)


def _source(tab, name):
    return next(s for s in tab._rows.values() if s.relative_path == name)


def test_tree_and_table_share_exact_multi_selection(app, tmp_path, monkeypatch, quiet_boxes):
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    group = tab.tree_groups.topLevelItem(0)
    first, second = group.child(0), group.child(1)
    first.setSelected(True)
    second.setSelected(True)
    assert len(tab._selected()) == 2
    assert set(tab._tree_sources()) == set(tab._selected())
    assert workers[-1].cancelled and not tab.preview_view.toPlainText()
    tab.table.clearSelection()
    assert not tab._tree_sources()
    tab.table.selectAll()
    assert set(tab._tree_sources()) == set(tab._selected())


def test_single_in_flight_and_stale_results_do_not_override(
    app, tmp_path, monkeypatch, quiet_boxes
):
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    assert tab.steps.currentIndex() == 1  # 扫描完成后自动进入复核步骤

    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    first = workers[-1]
    tab.table.selectRow(row_of(tab, "合同_V2.txt"))
    assert first.cancelled and workers == [first]  # 旧线程结束前不启动新线程
    assert "随后按指纹读取 合同_V2.txt" in tab.preview_view.toPlainText()
    first.finished_ok.emit(extracted("V1 的过期原文"))  # 旧线程的回传：不得覆盖
    first.failed.emit("旧请求失败")
    app.processEvents()
    assert "过期原文" not in tab.preview_view.toPlainText()
    first.finished.emit()  # 旧线程结束 → 只为最后想要的选择启动读取
    app.processEvents()
    second = workers[-1]
    assert workers == [first, second] and not second.cancelled
    second.complete(extracted("V2 的原文"))
    assert tab.preview_view.toPlainText().startswith("body: V2 的原文")

    # 当前文件在三处标识并与表格/树一致：表格组列用 G 编号而不是成员数。
    assert tab.table.item(row_of(tab, "合同_V2.txt"), 1).text() == "G1"
    for label in (tab.lbl_current, tab.lbl_preview_file, tab.lbl_decision_file):
        assert "合同_V2.txt" in label.text() and "G1" in label.text()
        assert "合同_V1.txt" not in label.text()

    # 实际显示与确认决定一致：对 V2 指定代表后，树、属性与表格都说 V2 是代表。
    tab.btn_reviewed.click()
    app.processEvents()
    assert tab._selected() == [_source(tab, "合同_V2.txt")]
    assert len(workers) == 2  # 决定变更不作废同一文件的原文预览
    assert tab.preview_view.toPlainText().startswith("body: V2 的原文")
    head = tab.tree_groups.topLevelItem(0)
    assert head.text(0).startswith("G1 · 已审阅 · 代表 合同_V2.txt · 2 个成员")
    assert "·代表" in head.child(1).text(0) and "非代表" in head.child(0).text(0)
    detail = tab.detail.toPlainText()
    assert "分组：G1 已审阅，代表：合同_V2.txt" in detail
    assert "SourceRef" not in detail and "None" not in detail  # 不暴露内部值
    assert "已审阅" in tab.lbl_decision_file.text() and "非代表" not in tab.lbl_decision_file.text()
    assert [tab.tree_groups.selectedItems()] == [[head.child(1)]]


def test_preview_failure_keeps_decisions_and_recovers(app, tmp_path, monkeypatch, quiet_boxes):
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    decisions = tab._decisions
    workers[-1].complete("fail:来源不可访问")
    app.processEvents()
    assert tab.preview_view.toPlainText() == "合同_V1.txt 预览失败：来源不可访问"
    assert tab._decisions == decisions and tab._selected() == [_source(tab, "合同_V1.txt")]
    assert tab.tree_groups.topLevelItemCount() == len(decisions.groups)
    tab.table.selectRow(row_of(tab, "独立.txt"))
    workers[-1].complete(extracted("独立原文"))
    app.processEvents()
    assert tab.preview_view.toPlainText().startswith("body: 独立原文")
    assert "独立.txt" in tab.lbl_current.text()
    assert tab._decisions == decisions


def test_step_back_and_forth_keeps_selection_decisions_and_preview(
    app, tmp_path, monkeypatch, quiet_boxes
):
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    workers[-1].complete(extracted(TEXT))
    tab.btn_reviewed.click()
    app.processEvents()
    assert tab._preview_worker is None
    decisions = tab._decisions
    selected = [_source(tab, "合同_V1.txt")]
    assert tab._selected() == selected  # 刷新后恢复所选，当前文件不变
    requests = len(workers)

    tab._go_step(0)
    tab._go_step(3)
    tab._go_step(1)
    app.processEvents()
    assert tab.step_pages.currentIndex() == 1
    assert tab._selected() == selected and tab._decisions == decisions
    assert len(workers) == requests + 1  # 回到复核时重新核对原件，不能沿用离开前的内容
    assert TEXT not in tab.preview_view.toPlainText()
    workers[-1].complete(extracted(TEXT))
    assert TEXT in tab.preview_view.toPlainText()
    assert "·代表" in tab.tree_groups.topLevelItem(0).child(0).text(0)


def test_rescan_and_reload_invalidate_stale_preview(app, tmp_path, monkeypatch, quiet_boxes):
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    stale = workers[-1]
    scan(app, tab)  # 重扫：旧请求取消；令牌已失效，同一路径的新来源也不认领旧线程
    assert stale.cancelled and workers[-1] is stale  # 旧线程结束前不启动新线程
    assert tab._preview_pending == _source(tab, "合同_V1.txt")
    assert "正在" in tab.preview_view.toPlainText()
    stale.finished_ok.emit(extracted("过期原文"))
    stale.finished.emit()
    app.processEvents()
    assert "过期原文" not in tab.preview_view.toPlainText()
    assert workers[-1] is not stale
    workers[-1].complete(extracted("新扫描原文"))
    app.processEvents()
    assert tab.preview_view.toPlainText().startswith("body: 新扫描原文")
    assert tab.tree_groups.topLevelItemCount() > 0  # 新扫描结果已重建分组

    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    tab.btn_reviewed.click()
    app.processEvents()
    path = tmp_path / "decisions.json"
    write_decisions(path, tab._review.report, tab._decisions)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), "JSON"))
    tab.btn_load_decisions.click()
    app.processEvents()
    head = tab.tree_groups.topLevelItem(0)
    assert head.text(0).startswith("G1 · 已审阅 · 代表 合同_V1.txt")
    assert "代表：合同_V1.txt" in tab.detail.toPlainText()
    assert tab._selected() == [_source(tab, "合同_V1.txt")]
    assert "合同_V1.txt" in tab.lbl_decision_file.text()


def test_switching_back_to_a_cancelled_source_rereads_it(app, tmp_path, monkeypatch, quiet_boxes):
    """被取代的读取只协作取消、线程尚未结束：关页必须等它结束，期间不得销毁。"""
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    first = workers[-1]
    tab.table.selectRow(row_of(tab, "合同_V2.txt"))
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))  # A→B→A：A 已取消，令牌失效不认领
    assert first.cancelled and workers == [first] and tab._preview_worker is first
    assert tab._preview_pending == _source(tab, "合同_V1.txt")
    first.complete(extracted("A 取消前的回传"))  # 过期：既不显示也不当作"已取消"
    app.processEvents()
    text = tab.preview_view.toPlainText()
    assert "取消前的回传" not in text and "已取消" not in text
    assert workers[-1] is not first and tab._preview_worker_source == _source(tab, "合同_V1.txt")
    workers[-1].complete(extracted("A 重新读取"))
    assert tab.preview_view.toPlainText().startswith("body: A 重新读取")
    assert tab._preview_pending is None and len(workers) == 2


def test_pending_preview_resumes_after_unlock(app, tmp_path, monkeypatch, quiet_boxes):
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    tab.table.selectRow(0)
    tab.table.selectRow(1)
    tab.setEnabled(False)
    workers[0].complete(extracted("旧内容"))
    assert len(workers) == 1 and "旧内容" not in tab.preview_view.toPlainText()
    tab.setEnabled(True)
    assert len(workers) == 2 and tab._preview_worker_source == tab._rows[1]
    workers[1].complete(extracted("新内容"))
    assert "新内容" in tab.preview_view.toPlainText()


def test_close_waits_for_cancelled_preview_that_is_still_running(
    app, tmp_path, monkeypatch, quiet_boxes
):
    """被取代的读取只协作取消、线程尚未结束：关页必须等它结束，期间不得销毁。"""
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    first = workers[-1]
    tab.table.selectRow(row_of(tab, "合同_V2.txt"))
    assert first.cancelled and tab._preview_worker is first  # 仍是唯一在途线程
    assert tab.close() is False  # 关闭被推迟
    app.processEvents()
    assert tab._preview_closing and tab._preview_worker is first
    first.finished_ok.emit(extracted("关闭前的回传"))
    first.finished.emit()
    app.processEvents()
    assert not tab._preview_closing and tab._preview_worker is None
    assert "关闭前的回传" not in tab.preview_view.toPlainText()
    assert len(workers) == 1  # 关闭中不为待处理选择启动新读取


def test_rapid_switching_reads_only_the_final_selection(app, tmp_path, monkeypatch, quiet_boxes):
    """压测：快速切换 40 次，同一时刻最多一个在途读取，最终只显示最后所选。"""
    workers = install_fake_preview(monkeypatch)
    tab = make_tab(monkeypatch, tmp_path)
    write_texts(tmp_path / "src")
    scan(app, tab)
    rows = [row_of(tab, "合同_V1.txt"), row_of(tab, "合同_V2.txt"), row_of(tab, "独立.txt")]
    started = 0
    for round_ in range(20):
        for row in rows:
            tab.table.selectRow(row)
            current = tab._preview_worker
            assert sum(1 for w in workers if w is current) <= 1
            if current is not None:
                current.complete(extracted(f"第{round_}轮 {tab._selected()[0].relative_path}"))
                started += 1
            app.processEvents()
            assert tab._preview_worker is None  # 每次读取结束即释放，不保留结束线程
    assert started == 60
    final = tab._selected()[0].relative_path
    assert (
        tab.preview_view.toPlainText().startswith("body: 第19轮 ")
        and final in tab.preview_view.toPlainText()
    )
    assert final in tab.lbl_current.text() and final in tab.lbl_decision_file.text()
    assert tab._preview_pending is None
