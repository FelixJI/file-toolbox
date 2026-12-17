"""#194 主页面接入：批量建议入口 → 对话框离线预览 → 确认后发送 → 复核载入 → 失效保护。

关系复核只载入当前一对：服务、输入（文件状态）、比较对象、实际发送范围与人工决定事实任一不同即丢弃。
"""

from __future__ import annotations

import threading
import time

import pytest
from document_batch_gui_helpers import make_tab, row_of, scan
from document_batch_gui_helpers import quiet_boxes as _quiet_boxes
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QApplication, QFileDialog
from test_document_ai_batch_dialog import PLAN, _result
from test_document_batch_gui_ai import A, B, _enable, _Server, _write
from test_document_batch_relations import fragment, make_comparison
from test_document_batch_relations_gui import config, make_dialog, suggestion

from file_toolbox.core.document_ai import SETTINGS_KEY, SuggestionCache
from file_toolbox.core.document_batch.relations import prepare_relation
from file_toolbox.core.document_batch.relations_result import review
from file_toolbox.gui.dialogs.document_ai_batch_dialog import DocumentAIBatchDialog
from file_toolbox.gui.task_lifecycle import TaskOutcome

pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture
def quiet_boxes(monkeypatch):
    return _quiet_boxes(monkeypatch)


@pytest.fixture(scope="module")
def app():
    application = QApplication.instance() or QApplication([])
    yield application


def _idle(app, dlg) -> None:
    for _ in range(600):
        if not dlg._task.busy:
            app.processEvents()
            return
        app.processEvents()
        time.sleep(0.01)
    raise AssertionError("批量对话框未在预期时间内空闲")


def test_batch_entry_previews_offline_sends_after_confirm_and_reviews_into_main_page(
    app, tmp_path, monkeypatch, quiet_boxes
):
    server = _Server()
    _enable(monkeypatch, tmp_path, server)
    _write(tmp_path)
    try:
        tab = make_tab(monkeypatch, tmp_path)
        tab.edt_default.setText("合同")  # 已有分类，模型建议的分类才能被核实
        scan(app, tab)
        assert tab.btn_ai_batch is not None and tab.btn_ai_batch.isEnabled()
        tab.table.clearSelection()
        for name in (A, B):  # 扩展选择：逐行加入选中，不依赖修饰键
            tab.table.selectionModel().select(
                tab.table.model().index(row_of(tab, name), 0),
                QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
            )
        assert {one.relative_path for one in tab._selected()} == {A, B}
        tab.btn_ai_batch.click()
        app.processEvents()
        dlg = tab._batch_dialog
        assert (
            dlg is not None and dlg.isVisible() and tab._task.worker is dlg._worker
        )  # 对话框自己跑任务
        _idle(app, dlg)
        assert tab._inputs.isEnabled() and tab.btn_ai_batch.isEnabled()  # 结束后解锁
        assert dlg.items.count() == 2 and not server.requests  # 预览离线：未确认前不发送
        assert dlg._authorized and dlg.btn_send.isEnabled()
        dlg.btn_send.click()
        _idle(app, dlg)
        assert len(server.requests) == 2
        reviews: list = []
        dlg.review_requested.connect(reviews.append)
        assert dlg.btn_review.isEnabled()
        dlg.btn_review.click()
        assert len(reviews) == 1 and len(reviews[0]) == 2
        assert {one.relative_path for one, _ in reviews[0]} == {A, B}
        assert set(tab._batch_sets) == {source for source, _ in reviews[0]}
        first = reviews[0][0][0]  # 复核选中对话框里的第一项（按来源排序，不一定是最初点选的文件）
        assert tab._suggestions is not None and first.relative_path in tab.lbl_ai_file.text()
        assert tab.ai_table.rowCount() == 7
        # 另一个文件（甲项目）：点选后载入它的批量建议（可采纳的仍需逐项采纳）；用户换了所选材料，对话框收回旧授权
        source_a = next(s for s in tab._batch_sets if s.relative_path == A)
        tab.table.clearSelection()
        tab.table.selectRow(row_of(tab, A))
        tab._show_detail()
        app.processEvents()
        assert A in tab.lbl_ai_file.text() and tab._suggestions is tab._batch_sets[source_a]
        assert "可采纳" in {tab.ai_table.item(row, 3).text() for row in range(7)}
        assert not dlg._authorized and "所选材料已变化" in dlg.status.text()
        # 重扫：挂起的批量建议作废，对话框收回旧授权，不能在旧上下文上重建预览（在途响应由 fresh() 作废）
        scan(app, tab)
        assert tab._batch_sets == {} and not tab._batch_fresh()
        assert not dlg._authorized and not dlg.btn_send.isEnabled()
        assert "回主页面重新打开" in dlg.status.text()
    finally:
        server.close()


@pytest.mark.parametrize("reload_file", [False, True])
def test_batch_result_rejection_survives_refresh_and_reopen(
    app, tmp_path, monkeypatch, quiet_boxes, reload_file
):
    server = _Server()
    _enable(monkeypatch, tmp_path, server)
    _write(tmp_path)
    path = tmp_path / "batch.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    try:
        tab = make_tab(monkeypatch, tmp_path)
        tab.edt_default.setText("合同")
        scan(app, tab)
        tab.table.selectRow(row_of(tab, A))
        tab.btn_ai_batch.click()
        dlg = tab._batch_dialog
        _idle(app, dlg)
        dlg.btn_send.click()
        _idle(app, dlg)
        if reload_file:
            dlg.btn_save.click()
            assert path.exists()
            dlg.close()
            scan(app, tab)
            tab.btn_ai_load.click()
        else:
            dlg.btn_review.click()
        assert tab._suggestions is not None, quiet_boxes
        source = tab._ai_source
        document = tab._suggestions.for_source(source)
        assert document.field("category").adoptable
        tab.ai_table.selectRow(0)
        tab.btn_ai_reject.click()
        assert tab._suggestions.is_rejected(source, "category")
        if not reload_file:
            dlg.btn_save.click()
            assert path.exists()
            dlg.close()
            scan(app, tab)
            tab.btn_ai_load.click()
        assert tab._suggestions.is_rejected(source, "category")
        tab.btn_ai_adopt_all.click()
        assert all(one.name != "category" for one in tab._decisions.ai_fields)
        assert len(server.requests) == 1
    finally:
        server.close()


def test_adopt_result_loads_only_the_displayed_pair_with_consistent_input(app, quiet_boxes):
    dialog = make_dialog()
    comparison = dialog.comparison
    request, _preview = prepare_relation(config(), comparison, extra_facts=())
    result = review(request, suggestion())
    seen: list = []
    dialog.analyzed.connect(seen.append)
    assert dialog.adopt_result(result) is True  # 与单对分析同源的事实：直接载入，不发送
    assert seen == [result] and dialog.tabs.currentWidget() is dialog.page_model
    assert dialog.btn_adopt.isEnabled() and dialog.model_result is result
    dialog.set_extra_facts(("A 所在组：主件",))  # 人工决定事实变了：旧结果不再对应当前输入
    assert dialog.adopt_result(result) is False and "不一致" in dialog.lbl_status.text()
    dialog.set_extra_facts(())
    dialog.set_input_guard(lambda: "A 已被修改")
    assert dialog.adopt_result(result) is False and "已被修改" in dialog.lbl_status.text()
    dialog.set_input_guard(lambda: None)
    other = make_comparison(
        fragments=[fragment(1, "甲付款 1 元", "乙付款 2 元", ("money",), ("money",))]
    )  # 另一对材料：不能跨材料载入
    other_request, _other_preview = prepare_relation(config(), other, extra_facts=())
    other_result = review(other_request, suggestion())
    assert dialog.adopt_result(other_result) is False and "不一致" in dialog.lbl_status.text()
    dialog.set_config(config(enabled=False))
    assert dialog.adopt_result(result) is False and "未启用" in dialog.lbl_status.text()
    assert dialog.model_result is result  # 拒绝载入时不清掉已核对的结果
    dialog.close()


def _blocking_plan(gate: threading.Event):
    def job():
        def run(cancel, progress):
            progress(0, 1, "正在准备")
            while not cancel() and not gate.wait(0.01):
                pass
            return PLAN

        return run

    return job


def _running(app, dlg) -> None:
    for _ in range(600):
        if dlg._worker is not None:
            return
        app.processEvents()
        time.sleep(0.01)
    raise AssertionError("批量对话框没有启动任务")


def test_invalidate_or_settings_change_drops_in_flight_preview(app) -> None:
    """决定/配置在预览准备期间变化：旧预览完成后不得恢复授权，也不能显示出来。"""
    gate = threading.Event()
    dlg = DocumentAIBatchDialog(
        _blocking_plan(gate),
        lambda plan, skip, cache: lambda c, q: _result({0: "success"}),
        SuggestionCache(0),
    )
    dlg.show()
    dlg.prepare()
    _running(app, dlg)
    dlg.invalidate("人工决定已变更")
    gate.set()
    _idle(app, dlg)
    assert not dlg._authorized and not dlg.btn_send.isEnabled() and dlg.items.count() == 0
    assert "已忽略过期" in dlg.status.text()
    gate.clear()
    dlg.prepare()
    _running(app, dlg)
    dlg.panel.workers.setValue(5)  # 预览准备期间改并发：按旧配置算的在途预览作废
    gate.set()
    _idle(app, dlg)
    assert dlg._settings.workers == 5 and not dlg._authorized and dlg.items.count() == 0
    assert "已忽略过期" in dlg.status.text()
    gate.clear()
    dlg.prepare()
    _running(app, dlg)
    dlg.close()  # 自己的任务在跑：先取消，等真实 finished 后才关闭
    assert dlg.isVisible() and dlg._close_pending
    _idle(app, dlg)
    assert not dlg.isVisible()


def test_task_center_sees_batch_cancel_and_reopen_never_revives_old_results(
    app, tmp_path, monkeypatch, quiet_boxes
):
    server = _Server()
    _enable(monkeypatch, tmp_path, server)
    _write(tmp_path)
    gate = threading.Event()
    server.on_request = gate.wait  # 服务端先不回应，直到放行
    try:
        tab = make_tab(monkeypatch, tmp_path)
        tab.edt_default.setText("合同")
        scan(app, tab)
        snapshots: list = []
        tab._task.observe_session("document_batch", snapshots.append)
        tab.table.clearSelection()
        tab.table.selectRow(row_of(tab, A))
        tab.btn_ai_batch.click()
        app.processEvents()
        dlg = tab._batch_dialog
        assert (
            dlg is not None and dlg._task is tab._task and tab._task.worker is dlg._worker
        )  # 共用任务句柄：任务中心看得到
        _idle(app, dlg)
        assert dlg._authorized
        prepared = [s for s in snapshots if s.finished and s.operation == "准备批量建议预览"]
        assert prepared and prepared[-1].outcome is TaskOutcome.SUCCEEDED
        assert prepared[-1].summary == "批量预览已就绪：1 项可发送"
        # 任务中心取消：按会话序号取消到对话框自己的 worker，结果记“已取消”
        dlg.btn_send.click()
        _running(app, dlg)
        tab._sync_actions()  # 用户中途在页面输入触发 _changed：忙时按钮灰掉
        assert not tab._inputs.isEnabled() and not tab.btn_ai_batch.isEnabled()
        sending = [s for s in snapshots if not s.finished and s.operation.startswith("发送")]
        assert sending and sending[-1].can_cancel
        tab._task.cancel_from_session(sending[-1].sequence)
        assert [s for s in snapshots if s.cancelling]
        gate.set()
        _idle(app, dlg)
        sent = [s for s in snapshots if s.finished and s.operation.startswith("发送")]
        assert sent[-1].outcome is TaskOutcome.CANCELLED and "取消 1" in sent[-1].summary
        assert (
            tab._inputs.isEnabled() and tab.btn_ai_batch.isEnabled()
        )  # 对话框任务结束后主页面解锁，不会永久灰
        # 发送期间重复打开（同一选择、同一决定）：入口已锁定；即使被程序触发，绑定没变就只提前窗口，在途任务保留
        gate.clear()
        dlg.btn_send.click()
        _running(app, dlg)
        assert not dlg.btn_send.isEnabled() and not tab.btn_ai_batch.isEnabled()
        tab._ai_batch()
        app.processEvents()
        assert (
            dlg._worker is not None and dlg._authorized and "任务尚未结束" not in dlg.status.text()
        )
        gate.set()
        _idle(app, dlg)
        assert dlg._authorized and tab._batch_fresh()
        # 正常一轮后复核载入：任务中心记成功
        dlg.btn_review.click()
        assert A in tab.lbl_ai_file.text() and set(tab._batch_sets) and tab._batch_fresh()
        # 换选其他材料：旧预览授权收回；重新打开产生新绑定后，旧绑定手里的回调不能指向新授权
        old_fresh = dlg._context.fresh
        tab.table.clearSelection()
        tab.table.selectRow(row_of(tab, B))
        assert not dlg._authorized and not tab._batch_fresh()
        assert "所选材料已变化" in dlg.status.text()
        tab.btn_ai_batch.click()
        _idle(app, dlg)
        assert dlg._authorized and tab._batch_fresh() and not old_fresh()
        dlg.btn_send.click()
        _idle(app, dlg)
        assert [s for s in snapshots if s.finished][-1].outcome is TaskOutcome.SUCCEEDED
        dlg.btn_review.click()
        assert B in tab.lbl_ai_file.text() and set(tab._batch_sets)
        # 人工分类变化：挂起的批量建议作废（与单次建议同一规则）；作废后不能在旧上下文上重建预览
        assert tab._batch_sets
        tab.edt_default.setText("协议")
        assert tab._batch_sets == {} and tab._suggestions is None
        dlg.prepare()
        _idle(app, dlg)
        assert not dlg._authorized and "回主页面重新打开" in dlg.status.text()
        # 回主页面重新打开才按新决定绑定；服务配置随后变化：主页面向未同步，发送前也当场作废
        tab.btn_ai_batch.click()
        _idle(app, dlg)
        assert dlg._authorized and tab._batch_fresh()
        dlg.btn_send.click()
        _idle(app, dlg)
        dlg.btn_review.click()
        assert set(tab._batch_sets)
        raw = {
            SETTINGS_KEY: {
                "enabled": True,
                "endpoint": server.url,
                "model": "fake-model-2",
                "allow_plain_http": True,
                "timeout_seconds": 5.0,
            }
        }
        monkeypatch.setattr(
            "file_toolbox.gui.dialogs.document_batch_tab.settings.get",
            lambda key, default=None: raw.get(key, default),
        )
        dlg.btn_send.click()  # 主线程核对服务：不发送，收回授权；已载入的建议仍可在主页面核对
        app.processEvents()
        assert tab._task.worker is None and not dlg._authorized and not dlg.btn_send.isEnabled()
        assert "AI 服务配置已变更" in dlg.status.text() and tab._batch_sets
    finally:
        gate.set()
        server.close()
