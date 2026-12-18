"""#193 页面接入：显式两行 A → B、非模态对话框的动作只作用于实际展示的那一对。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from document_batch_gui_helpers import (
    make_tab,
    row_of,
    scan,
    settle,
    write_texts,
)
from document_batch_gui_helpers import (
    quiet_boxes as _quiet_boxes,
)
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QTableWidgetSelectionRange
from test_document_batch_relations_decisions import _model_result

from file_toolbox.cli.document_batch_export import ExportConfig, plan_export
from file_toolbox.core.document_batch.decisions import DecisionGroup
from file_toolbox.core.document_batch.relations_decisions import group_of
from file_toolbox.gui.dialogs.document_batch_relations import RelationAction
from file_toolbox.gui.dialogs.document_batch_relations_panel import COMPARE_KIND, _facts
from file_toolbox.gui.task_lifecycle import TaskOutcome

pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def quiet_boxes(monkeypatch):
    return _quiet_boxes(monkeypatch)


def _source(tab, name):
    return next(s for s in tab._rows.values() if s.relative_path == name)


@pytest.fixture
def scanned(app, tmp_path, monkeypatch, quiet_boxes):
    write_texts(tmp_path / "src")
    tab = make_tab(monkeypatch, tmp_path)
    scan(app, tab)
    return tab


def _select(tab, *names):
    """按行选中（SelectRows 下 selectedRows 要求整行都选中，逐格 setSelected 不解）。"""
    tab.table.clearSelection()
    last = tab.table.columnCount() - 1
    for name in names:
        tab.table.setRangeSelected(
            QTableWidgetSelectionRange(row_of(tab, name), 0, row_of(tab, name), last), True
        )
    assert sorted(s.relative_path for s in tab._selected()) == sorted(names)  # 顺序由行序决定


def _open(app, tab, *names):
    _select(tab, *names)
    tab.btn_relations.click()
    app.processEvents()
    return tab._relations._dialog


def _assert_bound(tab, dialog):
    """对话框展示的这一对必须绑定主页面当前的输入复核与确定性事实，不继承上一对（如交换后）。"""
    review, decisions = tab._review, tab._decisions
    shown = dialog.comparison
    assert tab._relations._shown is shown
    assert dialog._input_guard is not None and dialog._input_guard() is None
    assert dialog._extra_facts == _facts(review.report, decisions, shown.before, shown.after)


def test_open_needs_exactly_two_rows_and_reuses_scan_comparison(app, scanned):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt")
    assert dialog is None and tab._worker is None  # 只选一行：提示，不启动任务
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt", "独立.txt")
    assert dialog is None
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    assert dialog is not None and dialog.isVisible() and not dialog.isModal()
    assert dialog.comparison.before.relative_path == "合同_V1.txt"
    assert dialog.comparison.after.relative_path == "合同_V2.txt"
    _assert_bound(tab, dialog)
    assert "A=合同_V1.txt → B=合同_V2.txt" in dialog.windowTitle()
    assert tab._worker is None  # 扫描时已有同向比较：不新开线程
    assert dialog.btn_start.isEnabled() is False  # 未启用 AI：对话框不能发起请求
    assert tab._relations._shown is dialog.comparison


def test_actions_bind_to_displayed_pair_and_keep_other_groups(app, scanned, quiet_boxes):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    before_groups = tab._decisions.groups
    other = next(g for g in before_groups if _source(tab, "独立.txt") in g.members)
    assert "A 与 B 当前在同一人工组" in dialog._extra_facts
    dialog.action_decided.emit(RelationAction("split", None, "拆组"))
    groups = tab._decisions.groups
    assert any(g.members == (_source(tab, "合同_V1.txt"),) for g in groups)
    assert any(g.members == (_source(tab, "合同_V2.txt"),) for g in groups)
    assert other in groups and tab._decisions.relations == ()
    status = tab.lbl_status.text()
    assert status.startswith("已拆组：") and status.count("拆组") == 1 and "成为独立组" in status
    assert "A 与 B 当前在同一人工组" not in dialog._extra_facts  # 决定变化后事实同步
    assert dialog._extra_facts == _facts(
        tab._review.report, tab._decisions, dialog.comparison.before, dialog.comparison.after
    )
    # 改判只记录关系：分组与代表不变，详情里可离线读到。
    dialog.action_decided.emit(
        RelationAction("rejudge", "main_and_supplement", "人工判断：主协议与补充协议")
    )
    assert tab._decisions.groups == groups
    (relation,) = tab._decisions.relations
    assert relation.source == "manual" and relation.relation == "main_and_supplement"
    assert relation.before.relative_path == "合同_V1.txt"
    tab.table.selectRow(row_of(tab, "合同_V1.txt"))
    app.processEvents()
    assert "候选关系 → 合同_V2.txt：主件与补充（人工判断）" in tab.detail.toPlainText()
    # 采纳没有模型置信度时拒绝，不写入任何决定。
    dialog.action_decided.emit(RelationAction("adopt", "main_and_supplement", "模型说明"))
    assert tab._decisions.relations == (relation,)


def test_swap_runs_on_demand_compare_and_old_dialog_cannot_act_meanwhile(app, scanned, quiet_boxes):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    assert dialog.comparison.after.relative_path == "合同_V2.txt"
    dialog.btn_swap.click()
    assert tab._pending is not None and tab._pending[0] == COMPARE_KIND
    assert dialog.comparison.before.relative_path == "合同_V1.txt"  # 旧对仍在展示
    assert not dialog.btn_split.isEnabled() and not dialog.btn_start.isEnabled()  # 但被锁定
    assert not dialog.btn_swap.isEnabled()
    assert tab._pending[1] == tab._input_revision
    settle(app, tab)
    assert dialog.comparison.before.relative_path == "合同_V2.txt"
    assert dialog.comparison.after.relative_path == "合同_V1.txt"
    assert "A=合同_V2.txt → B=合同_V1.txt" in dialog.windowTitle()
    assert tab._relations._shown is dialog.comparison
    assert dialog.btn_split.isEnabled()  # 主页面空闲：旧锁解除
    # 按需比较完成时页面仍在忙态收尾：不得误弹“请先扫描并审阅”，新对必须正确绑定复核与事实
    assert not [box for box in quiet_boxes if "请先扫描" in box]
    _assert_bound(tab, dialog)


def test_swap_reports_to_task_center_from_tab_slot(app, scanned):
    """按需比较由页面槽以 self.sender() 上报：任务中心记录“完成”，不是“未确认结果”。"""
    tab = scanned
    snapshots = []
    tab._task.observe_session("document_batch", snapshots.append)
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    dialog.btn_swap.click()
    settle(app, tab)
    texts = [s.summary for s in snapshots if s.summary]
    assert any("按需比较完成" in text for text in texts)
    assert not any(s.outcome == TaskOutcome.UNCONFIRMED for s in snapshots if s.finished)
    assert dialog.comparison.before.relative_path == "合同_V2.txt"


def test_keep_all_designates_both_single_representatives_and_preview_shows_two_ready(
    app, scanned, tmp_path
):
    """保留全部 = 用户明确为两个单件组指定代表：两项在导出预览中都可复制，组外不变。"""
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    other = next(g for g in tab._decisions.groups if _source(tab, "独立.txt") in g.members)
    dialog.action_decided.emit(RelationAction("keep_all", None, ""))
    groups = tab._decisions.groups
    v1, v2 = _source(tab, "合同_V1.txt"), _source(tab, "合同_V2.txt")
    assert DecisionGroup((v1,), "reviewed", v1) in groups
    assert DecisionGroup((v2,), "reviewed", v2) in groups
    assert other in groups and tab._decisions.relations == ()
    assert tab.lbl_status.text().startswith("已保留全部：") and "split" not in tab.lbl_status.text()
    assert "等待" not in dialog.lbl_status.text()  # 对话框不覆盖式提示；结果由主页面给出
    preview = plan_export(
        tab._review.roots, tab._review.report, tab._decisions, ExportConfig(), tmp_path / "o"
    )
    assert {i.source: i.status for i in preview.items if i.source in (v1, v2)} == {
        v1: "publish",
        v2: "publish",
    }


def test_cross_group_pair_is_compared_on_demand_and_stale_result_is_dropped(
    app, scanned, monkeypatch, quiet_boxes
):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "独立.txt")
    assert dialog is None and tab._pending[0] == COMPARE_KIND  # 扫描没有这一对：按需比较
    tab._input_revision += 1  # 在途时输入变化：结果作废
    settle(app, tab)
    assert tab._relations._dialog is None
    # A/B 由表中上下位置决定（靠上者为 A），与点选先后无关；对话框里可交换方向。
    dialog = _open(app, tab, "独立.txt", "合同_V2.txt")
    assert dialog is None
    settle(app, tab)
    dialog = tab._relations._dialog
    assert dialog is not None and dialog.comparison.before.relative_path == "合同_V2.txt"
    assert dialog.comparison.after.relative_path == "独立.txt"
    assert not quiet_boxes  # 跨组按需比较全程无警告框
    _assert_bound(tab, dialog)
    assert "A 与 B 当前在同一人工组" not in dialog._extra_facts


def test_jump_selects_only_the_displayed_side(app, scanned):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    dialog.jump_requested.emit(1, "B")
    app.processEvents()
    assert [s.relative_path for s in tab._selected()] == ["合同_V2.txt"]
    assert tab.diff_view.toPlainText().startswith("候选关系片段 1（B）")
    dialog.jump_requested.emit(1, "A")
    assert [s.relative_path for s in tab._selected()] == ["合同_V1.txt"]
    # 窄窗：跳回后自动切到“预览与差异”分区，差异立即可见（宽窗三栏本就可见）。
    tab.workspace._wide = False
    tab.workspace.stack.setCurrentIndex(0)
    assert tab.workspace.stack.currentIndex() != 1
    dialog.jump_requested.emit(1, "B")
    assert tab.workspace.stack.currentIndex() == 1
    tab.workspace._wide = True


def test_host_close_and_rescan_close_dialog(app, scanned):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    scan(app, tab)  # 路径不变、直接重扫也要关闭旧对话框
    assert not dialog.isVisible() and tab._relations._shown is None
    assert tab._relations.compared(dialog.comparison, tab._input_revision, None)  # 迟到结果不生效
    assert tab._relations._dialog is None or not tab._relations._dialog.isVisible()
    assert group_of(tab._decisions, _source(tab, "独立.txt")) is not None  # 决定不受影响


@pytest.mark.parametrize("source", ["center", "dialog", "page", "close"])
def test_cancel_relation_once_across_views(app, scanned, monkeypatch, source):
    from threading import Event

    from test_document_batch_relations_gui import config, launch

    from file_toolbox.gui.dialogs import document_batch_relations as relations

    tab = scanned
    monkeypatch.setattr(tab, "_service", config)
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    snapshots = []
    tab._task.observe_session("document_batch", snapshots.append)
    release = Event()
    calls = []
    cancel = relations.RelationWorker.cancel

    def record(worker):
        calls.append(worker)
        cancel(worker)

    def delayed(worker):
        if release.wait(5):
            # 请求已经返回，结果信号晚于 UI 取消。不得采纳或误报成功。
            worker.finished_ok.emit(worker.token, object())

    monkeypatch.setattr(relations.RelationWorker, "cancel", record)
    monkeypatch.setattr(relations.RelationWorker, "run", delayed)
    assert launch(dialog)
    worker = dialog.worker
    sequence = snapshots[-1].sequence
    try:
        if source == "center":
            tab._task.cancel_from_session(sequence)
        elif source == "page":
            tab.btn_cancel.click()
        elif source == "close":
            tab._task.begin_owner_close(lambda: None)
        else:
            dialog.btn_cancel.click()
        pending = snapshots[-1]
        cancel_enabled = dialog.btn_cancel.isEnabled()
        tab._task.cancel_from_session(sequence)
        dialog.cancel_analysis()
    finally:
        release.set()
        assert worker.wait(5000)
        app.processEvents()
    assert pending.status == "取消中" and not pending.can_cancel
    assert calls == [worker] and not cancel_enabled
    assert dialog.worker is None and dialog.model_result is None
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.CANCELLED


def test_ai_worker_is_tracked_and_its_finished_does_not_trigger_send(app, scanned, monkeypatch):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")

    class Worker(QObject):  # 真实信号：页面槽以 self.sender() 收尾，与生产路径一致
        finished = Signal()
        cancellation_requested = Signal(int)
        cancelled = False

        def cancel(self):
            self.cancelled = True

    worker = Worker()
    tab._ai_scope = object()  # 页面有未发送的范围：对话框线程的 finished 不得触发发送
    sent = []
    monkeypatch.setattr(tab, "_ai_send", lambda: sent.append(True))
    assert tab._relations._tracked(worker) is True
    assert tab._task.busy and dialog._host_busy
    assert tab._relations._tracked(Worker()) is False  # 宿主正忙：拒绝登记，对话框不会启动它
    worker.finished.emit()
    assert not sent and not tab._task.busy  # 收尾只解锁，不发送
    tab._ai_scope = None


def test_page_decision_changes_mark_dialog_suggestions_stale(app, scanned):
    tab = scanned
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    dialog._result = _model_result()  # 任意已显示的建议：主页面任一决定变化都使其不可采纳
    dialog._stale = False
    tab._changed()  # 例如用户改了别的分组/复核
    assert dialog._decision_revision == tab._revision and dialog._stale
    assert "人工决定已变化" in dialog.lbl_status.text()


def test_extra_facts_carry_supplement_hint_and_group_state(app, scanned):
    tab = scanned
    review, decisions = tab._require_review()
    v1, v2 = _source(tab, "合同_V1.txt"), _source(tab, "合同_V2.txt")
    plain = _facts(review.report, decisions, v1, v2)
    assert not any("补充" in fact for fact in plain)  # 没有肯定线索时不得出现“补充”
    assert "A 与 B 当前在同一人工组" in plain
    marked = replace(
        decisions, groups=(DecisionGroup((v2,), "supplement", v2), *decisions.groups[1:])
    )
    facts = _facts(review.report, marked, v1, v2)
    assert "B 所在人工组状态：补充协议" in facts and "A 与 B 当前在同一人工组" not in facts
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt")
    assert (
        dialog._extra_facts == plain and "A 所在人工组状态：待定" in dialog.txt_facts.toPlainText()
    )
