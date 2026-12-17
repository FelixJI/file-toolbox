"""#193 关系对话框：本地差异完整显示、先预览再确认发送、迟到结果丢弃、动作只发信号不改决定。"""

from __future__ import annotations

import pytest
from document_batch_gui_helpers import quiet_boxes as _quiet_boxes
from PySide6.QtWidgets import QApplication, QMessageBox
from test_document_batch_relations import fragment, make_comparison

from file_toolbox.core.document_ai import (
    ServiceConfig,
    Suggestions,
    environment_credential,
    prepare_preview,
)
from file_toolbox.core.document_ai.validation import Suggestion
from file_toolbox.core.document_batch.relations import build_relation_request
from file_toolbox.core.document_batch.relations_result import review
from file_toolbox.gui.dialogs import document_batch_relations as module
from file_toolbox.gui.dialogs.document_batch_relations import RelationAction, RelationDialog

pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def quiet_boxes(monkeypatch):
    return _quiet_boxes(monkeypatch)


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


class FakeWorker:
    started = []

    def __init__(self, config, request, preview, resolver, guard=None, parent=None):
        self.request, self.preview, self.guard = request, preview, guard
        self.finished_ok, self.failed, self.finished = _Signal(), _Signal(), _Signal()
        self.cancelled = False
        self.running = False
        self.stubborn = False  # 模拟 wait 超时、线程拒不结束
        self.token = self.revision = 0
        FakeWorker.started.append(self)

    def start(self):
        self.running = True

    def cancel(self):
        self.cancelled = True

    def isRunning(self):  # noqa: N802 (Qt 命名)
        return self.running

    def wait(self, _ms):
        if self.stubborn:
            return False
        self.running = False
        return True

    def deleteLater(self):  # noqa: N802 (Qt 命名)
        pass


@pytest.fixture
def workers(monkeypatch):
    FakeWorker.started = []
    monkeypatch.setattr(module, "RelationWorker", FakeWorker)
    return FakeWorker.started


def config(enabled=True):
    return ServiceConfig(
        enabled=enabled, endpoint="http://127.0.0.1:9/v1", model="fake", allow_plain_http=True
    )


def pair(count=8, long_text=False):
    texts = [
        fragment(i, f"条款{i}付款 100 元", f"条款{i}付款 200 元", ("money",), ("money",))
        for i in range(1, count + 1)
    ]
    if long_text:
        texts.append(fragment(9, "甲" * 200, "乙" * 200, ("party",), ("party",)))
    return make_comparison(fragments=texts)


def make_dialog(comparison=None, cfg=None):
    dialog = RelationDialog(comparison if comparison is not None else pair(), cfg or config())
    dialog.show()
    return dialog


def launch(dialog):
    """两步启动：先预览（不发），再确认发送。"""
    assert dialog.start_analysis() is False
    return dialog.start_analysis()


def deliver(dialog, worker, result):
    """模拟 worker 回传结果并结束线程。"""
    worker.running = False
    dialog._on_result(worker.token, result)
    dialog._on_finished()


def suggestion(**overrides):
    payload = {
        "relation": "revision_replacement_candidate",
        "confidence": "supported",
        "basis": "数值变化",
        "changes": [
            {
                "aspect": "money",
                "before_evidence": "A1",
                "after_evidence": "B1",
                "note": "100 元改为 200 元",
            }
        ],
        "representative": "none",
        "keep_together": [],
        "to_verify": [],
    }
    payload.update(overrides)
    return Suggestions("batch", (Suggestion("pair", ("A0", "B0", "A1", "B1"), payload),))


def answer_with(monkeypatch, answers):
    calls = []
    queue = list(answers)

    def question(*_args, **_kwargs):
        calls.append(len(calls))
        return queue.pop(0) if queue else NO

    monkeypatch.setattr(QMessageBox, "question", question)
    return calls


YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No


def test_first_open_shows_first_change_with_context_and_no_misleading_status(app, quiet_boxes):
    dialog = make_dialog(pair(count=8, long_text=True))
    assert dialog.table.rowCount() == 9  # 超过 5 条也全部显示
    assert "输入已变化" not in dialog.lbl_status.text()
    assert dialog.table.currentRow() == 0
    assert "位置" in dialog.txt_a.toPlainText() and "条款1付款 100 元" in dialog.txt_a.toPlainText()
    assert "条款1付款 200 元" in dialog.txt_b.toPlainText()
    assert "片段" not in dialog.txt_a.toPlainText() and "[" not in dialog.txt_a.toPlainText()
    assert "共 9 个片段" in dialog.txt_facts.toPlainText()
    aspects = dialog.table.item(0, 0).text()
    assert aspects.startswith("金额") and "时限" not in aspects and "比例" not in aspects
    assert dialog.table.verticalHeaderItem(0).text() == "1"  # 片段序号只在行头显示一次
    assert dialog.table.columnCount() == 6 and not hasattr(dialog, "cmb_representative")
    dialog.table.selectRow(8)
    assert "甲" * 200 in dialog.txt_a.toPlainText() and "乙" * 200 in dialog.txt_b.toPlainText()
    dialog.close()


def test_no_fragment_shows_deterministic_basis(app, quiet_boxes):
    dialog = make_dialog(make_comparison("normalized_text_identical", similarity=None))
    assert dialog.table.rowCount() == 0
    facts = dialog.txt_facts.toPlainText()
    assert "normalized_text_identical" in facts and "没有差异片段" in facts
    dialog.close()


def test_disabled_or_pending_cancel_never_sends(app, quiet_boxes, workers):
    dialog = make_dialog(cfg=config(enabled=False))
    assert dialog.start_analysis() is False and workers == []
    assert "未启用" in dialog.lbl_status.text() and dialog.txt_preview.toPlainText() == ""
    dialog.set_config(config())
    assert dialog.start_analysis() is False and workers == []  # 仅预览
    assert dialog.tabs.currentWidget() is dialog.page_preview
    assert dialog.btn_start.text().startswith("确认发送（")
    preview = dialog.txt_preview.toPlainText()
    assert "只包含这一对候选" in preview and "合同_V1.txt" in preview and "SHA" not in preview
    assert "尚未发送" in dialog.lbl_status.text()
    dialog.cancel_analysis()  # 不发送
    assert workers == [] and dialog.btn_start.text() == "开始分析"
    dialog.close()


def test_decision_change_invalidates_pending_consent(app, quiet_boxes, workers):
    dialog = make_dialog()
    assert not dialog.start_analysis()
    dialog.set_decision_revision(1)
    assert not dialog.start_analysis()  # 重新预览新决定，不沿用原授权
    assert not workers
    dialog.close()


def test_confirmed_send_result_and_adopt_requires_confirmation(
    app, quiet_boxes, workers, monkeypatch
):
    calls = answer_with(monkeypatch, [NO, YES])
    dialog = make_dialog()
    assert launch(dialog) is True and len(workers) == 1 and len(calls) == 0  # 发送无需模态框
    assert dialog.busy and dialog.btn_adopt.isEnabled() is False
    deliver(dialog, workers[0], review(workers[0].request, suggestion(keep_together=["A", "B"])))
    assert dialog.tabs.currentWidget() is dialog.page_model
    assert "修订替代候选" in dialog.lbl_relation.text() and dialog.btn_adopt.isEnabled()
    assert "（模型未解释）" in dialog.table.item(1, 4).text()  # 漏报片段仍在表里
    # 夹具原文含“条款1”的 1，说明未提及它：只标“证据可定位”，不标“说明与原文一致"
    assert "100 元改为 200 元（证据可定位，说明待核对）" in dialog.table.item(0, 4).text()
    assert "原文变化项已核对" not in dialog.table.item(0, 4).text()
    support = dialog.txt_support.toPlainText()
    assert "建议共同保留：A、B" in support
    dialog.lst_changes.setCurrentRow(0)
    dialog.lst_changes.itemActivated.emit(dialog.lst_changes.currentItem())
    assert dialog.tabs.currentWidget() is dialog.page_local and dialog.table.currentRow() == 0
    dialog.tabs.setCurrentWidget(dialog.page_model)
    assert "分开" not in support and "删除" not in support and "排除" not in support
    actions = []
    dialog.action_decided.connect(actions.append)
    dialog.btn_adopt.click()  # No：不采纳
    assert actions == []
    status_before = dialog.lbl_status.text()
    dialog.btn_adopt.click()  # Yes
    assert actions == [RelationAction("adopt", "revision_replacement_candidate", "数值变化")]
    # 执行结果由主页面按实际结果提示；对话框不覆盖式显示“等待应用”。
    assert dialog.lbl_status.text() == status_before and "等待" not in status_before
    assert dialog.table.rowCount() == 8  # 采纳不改本地差异
    assert not dialog.btn_adopt.isEnabled() and "可能过时" in dialog.lbl_relation.text()
    dialog.btn_adopt.click()  # 同一建议不能重复采纳
    assert len(actions) == 1
    dialog.close()


def test_input_change_during_preview_or_run_discards_everything(app, quiet_boxes, workers):
    dialog = make_dialog()
    dialog.start_analysis()  # 预览待确认
    dialog.set_comparison(pair(count=3))
    assert dialog._pending is None and workers == []  # 旧预览作废，不会为旧候选发送
    assert launch(dialog) is True
    first = workers[0]
    dialog.set_decision_revision(3)
    deliver(dialog, first, review(first.request, suggestion()))
    assert dialog._result is None and "丢弃" in dialog.lbl_status.text()
    assert launch(dialog) is True
    second = workers[1]
    dialog.set_comparison(pair(count=3))
    assert second.cancelled and dialog._worker is None
    deliver(dialog, second, review(second.request, suggestion()))
    assert dialog._result is None and dialog.table.rowCount() == 3
    assert dialog.btn_start.text() == "开始分析"
    dialog.close()


def test_reject_during_analysis_returns_before_worker_and_discards_late_result(
    app, quiet_boxes, workers
):
    dialog = make_dialog()
    assert launch(dialog)
    worker = workers[0]
    dialog.btn_reject.click()
    assert worker.cancelled and worker.isRunning()
    assert not dialog.btn_start.isEnabled()
    deliver(dialog, worker, review(worker.request, suggestion()))
    assert dialog._result is None and not dialog.btn_adopt.isEnabled()
    assert dialog.table.rowCount() == 8 and dialog.btn_start.isEnabled()
    dialog.close()


def test_cancel_reject_and_failure_keep_local_table(app, quiet_boxes, workers):
    actions = []
    dialog = make_dialog()
    dialog.action_decided.connect(actions.append)
    assert launch(dialog) is True
    dialog.cancel_analysis()
    assert workers[0].cancelled and "取消" in dialog.lbl_status.text()
    workers[0].running = False
    dialog._on_finished()
    assert launch(dialog) is True
    worker = workers[1]
    dialog._on_failed(worker.token, "invalid_response", "服务返回的结构不正确")
    worker.running = False
    dialog._on_finished()
    assert "invalid_response" in dialog.lbl_status.text() and dialog._result is None
    assert dialog.table.rowCount() == 8 and not dialog.btn_adopt.isEnabled()
    assert dialog.tabs.currentWidget() is dialog.page_local
    assert launch(dialog) is True
    deliver(
        dialog,
        workers[2],
        review(workers[2].request, suggestion(relation="undetermined", confidence="insufficient")),
    )
    assert "无法判断" in dialog.lbl_relation.text() and "不可采纳" in dialog.lbl_relation.text()
    dialog.reject_suggestion()
    assert dialog._result is None and dialog.table.rowCount() == 8 and actions == []
    assert "原分组与文件选择不变" in dialog.lbl_status.text()
    dialog.close()


def test_rejudge_split_keep_all_emit_only_after_confirmation(
    app, quiet_boxes, workers, monkeypatch
):
    calls = answer_with(monkeypatch, [YES, NO, YES, YES])
    actions = []
    dialog = make_dialog()
    dialog.action_decided.connect(actions.append)
    assert dialog.cmb_relation.currentData() is None  # 默认不预选任何关系
    dialog.btn_rejudge.click()
    assert actions == [] and "请先" in dialog.lbl_status.text()
    dialog.cmb_relation.setCurrentIndex(2)  # 修订替代候选
    dialog.btn_rejudge.click()
    dialog.btn_split.click()
    assert len(actions) == 1  # No：拆组未确认
    dialog.btn_split.click()
    dialog.btn_keep_all.click()
    assert [a.kind for a in actions] == ["rejudge", "split", "keep_all"]
    assert actions[0].relation == "revision_replacement_candidate" and actions[1].relation is None
    assert actions[2].summary == "人工保留全部"
    assert len(calls) == 4 and workers == []
    dialog.close()


def test_jump_signal_points_back_to_original_difference(app, quiet_boxes):
    dialog = make_dialog()
    seen = []
    dialog.jump_requested.connect(lambda index, side: seen.append((index, side)))
    dialog.table.selectRow(2)
    dialog.btn_jump_b.click()
    dialog.btn_jump_a.click()
    assert seen == [(3, "B"), (3, "A")]
    dialog.close()


def test_close_or_escape_while_running(app, quiet_boxes, workers):
    dialog = make_dialog()
    assert launch(dialog) is True
    dialog.reject()  # Esc：取消并等待线程结束后关闭
    assert workers[0].cancelled and not dialog.close_pending and not dialog.isVisible()
    other = make_dialog()
    assert launch(other) is True
    workers[1].stubborn = True
    other.close()  # 线程拒不结束：推迟关闭，不泄漏引用
    assert other.close_pending and other.isVisible() and other._worker is workers[1]
    workers[1].running = False
    other._on_finished()
    assert not other.close_pending and not other.isVisible()
    app.aboutToQuit.emit()  # 关闭应用：取消在途 worker
    last = make_dialog()
    assert launch(last) is True
    app.aboutToQuit.emit()
    assert workers[-1].cancelled and not workers[-1].isRunning()


def test_real_worker_thread_round_trip_with_local_endpoint(app, quiet_boxes):
    """真实 QThread + 本机模拟端点：确认后发送、结果经 Qt 槽回到界面线程。"""
    import threading
    from http.server import ThreadingHTTPServer

    from test_document_batch_relations import _Handler, reply

    state = {"requests": [], "chat": reply()}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.state = state
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}/v1"
        dialog = make_dialog(
            pair(count=2),
            ServiceConfig(
                enabled=True,
                endpoint=base,
                model="fake",
                allow_plain_http=True,
                timeout_seconds=5.0,
            ),
        )
        results = []
        dialog.analyzed.connect(results.append)
        assert dialog.start_analysis() is False and state["requests"] == []
        assert dialog.start_analysis() is True and isinstance(dialog.worker, module.RelationWorker)
        assert dialog.worker.wait(10_000)
        app.processEvents()
        assert len(state["requests"]) == 1 and results and results[0].adoptable
        assert dialog._worker is None and "修订替代候选" in dialog.lbl_relation.text()
        dialog.close()
    finally:
        server.shutdown()
        server.server_close()


def test_real_worker_refuses_to_send_or_deliver_when_input_changed(monkeypatch):
    """发送前与返回后都复核输入：改动的文件不花配额，迟到的结果整份丢弃。"""
    sent = []
    monkeypatch.setattr(module, "analyze", lambda *args, **kwargs: sent.append(1) or object())
    outcomes = []
    for behaviour in (["已改动"], [None, "已改动"]):
        calls = iter(behaviour)
        request = build_relation_request(pair())
        worker = module.RelationWorker(  # 本测试不激活 workers 夹具：就是真实线程类
            config(),
            request,
            prepare_preview(config(), request.scope),
            environment_credential,
            lambda calls=calls: next(calls),  # 显式绑定本轮迭代器
        )
        worker.failed.connect(lambda token, code, message: outcomes.append((code, message)))
        worker.finished_ok.connect(lambda *_: outcomes.append("delivered"))
        worker.run()
        assert outcomes[-1][0] == "input_changed" and "已改动" in outcomes[-1][1]
    assert len(sent) == 1 and "delivered" not in outcomes  # 第一次未发送；第二次发送了但不交付


def test_worker_is_tracked_before_start_and_not_started_when_host_busy(app, quiet_boxes, workers):
    dialog = make_dialog()
    order = []

    def tracker(worker):
        order.append("track")
        assert not worker.running  # 登记严格先于 start
        return True

    dialog.set_tracker(lambda worker: order.append("refuse") or False)
    assert launch(dialog) is False and "尚未发送" in dialog.lbl_status.text()
    assert dialog._pending is not None and not workers[0].running  # 预览保留，线程未启动
    assert order == ["refuse"]
    dialog.set_tracker(tracker)
    dialog.analysis_started.connect(lambda worker: order.append("started"))
    assert dialog.start_analysis() is True and order == [
        "refuse",
        "track",
        "started",
    ]  # 预览仍有效，直接发送
    dialog.close()


def test_cancel_from_host_reports_cancel_not_failure_and_finished_ignores_running(
    app, quiet_boxes, workers
):
    dialog = make_dialog()
    assert launch(dialog) is True
    worker = workers[0]
    events = []
    dialog.analysis_cancelled.connect(lambda w: events.append(("cancelled", w)))
    dialog.analysis_failed.connect(lambda text: events.append(("failed", text)))
    worker.cancel()  # 任务中心取消：不经对话框的 cancel_analysis
    dialog._on_failed(worker.token, "cancelled", "已取消")
    assert events == [("cancelled", None)] and "已取消分析" in dialog.lbl_status.text()
    assert dialog.btn_start.isEnabled() is False  # 线程尚未结束
    worker.running = True  # Qt 先发 finished 再清 running：不得因此早退
    dialog._on_finished()
    assert dialog._worker is None and dialog.btn_start.isEnabled()
    dialog.close()
