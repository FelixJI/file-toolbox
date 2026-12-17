"""文档整理页：扫描/预览/导出三段经真实 DocumentBatchWorker 跑通，TaskLifecycle 结果如实上报。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import cast

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QTableWidgetSelectionRange

from file_toolbox.core.document_ai import RequestCancelled
from file_toolbox.core.document_batch import (
    ExportConfig,
    ScanCancelled,
    SourceRef,
    load_decisions,
)
from file_toolbox.gui.dialogs import document_batch_tab
from file_toolbox.gui.dialogs.document_batch_tab import DocumentBatchTab
from file_toolbox.gui.task_lifecycle import TaskOutcome
from file_toolbox.gui.workers.document_batch_worker import DocumentBatchWorker, ReviewOutcome

TEXT = "Supplier shall respond within 24 hours; fee USD 500 per day at 15%."


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def quiet_boxes(monkeypatch):
    """所有模态框静默：确认导出一律 Yes，其余只记录。"""
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    for name in ("warning", "information", "critical"):
        monkeypatch.setattr(
            QMessageBox, name, lambda parent, title, text, *a, **k: shown.append(f"{title}|{text}")
        )
    return shown


def _pump(app: QApplication, condition, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            return False
        app.processEvents()
        time.sleep(0.01)
    return True


def _settle(app: QApplication, tab: DocumentBatchTab) -> DocumentBatchWorker:
    """等真实 worker 结束并把 finished 消费掉：之后页面必须不再 busy。"""
    worker = tab._worker
    assert isinstance(worker, DocumentBatchWorker), "页面没有启动 worker"
    assert worker.wait(20_000), "worker 未在 20s 内结束"
    app.processEvents()
    app.processEvents()
    assert tab._worker is None and not tab._task.busy
    return worker


def _sample(root: Path) -> None:
    root.mkdir()
    (root / "合同_V1.txt").write_text(TEXT, encoding="utf-8")
    (root / "合同_V2.txt").write_text(
        TEXT.replace("24", "36").replace("500", "700"), encoding="utf-8"
    )
    (root / "独立.txt").write_text("与其他材料无关的独立内容。", encoding="utf-8")


def _tab(app, tmp_path, monkeypatch) -> tuple[DocumentBatchTab, list, Path]:
    monkeypatch.chdir(tmp_path)
    snapshots: list = []
    tab = DocumentBatchTab()
    tab._task.observe_session("document_batch", snapshots.append)
    tab.lst_roots.addItem(f"r={tmp_path / 'src'}")
    tab.edt_export.setText(str(tmp_path / "out"))
    return tab, snapshots, tmp_path / "src"


def _row_of(tab: DocumentBatchTab, name: str) -> int:
    return next(row for row, source in tab._rows.items() if source.relative_path == name)


def test_scan_preview_export_run_through_real_worker(app, tmp_path, monkeypatch, quiet_boxes):
    tab, snapshots, source = _tab(app, tmp_path, monkeypatch)
    _sample(source)
    tab.btn_scan.click()
    assert tab._task.busy and tab.btn_scan.isEnabled() is False
    _settle(app, tab)
    assert tab._review is not None and tab._review.roots.paths["r"] == source
    assert len(tab._review.report.documents) == 3 and tab.table.rowCount() == 3
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.SUCCEEDED
    assert tab.btn_preview.isEnabled() and tab.btn_export.isEnabled() is False

    tab.table.selectRow(_row_of(tab, "合同_V1.txt"))
    tab.btn_reviewed.click()
    assert tab._decisions is not None
    group = next(g for g in tab._decisions.groups if len(g.members) == 2)
    assert group.state == "reviewed" and group.representative.relative_path == "合同_V1.txt"
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.btn_reviewed.click()

    decisions = tab._decisions
    tab.btn_preview.click()
    locked = not tab.edt_root.isEnabled() and not tab.btn_rules.isEnabled()
    tab._append_root(f"other={tmp_path}")
    _settle(app, tab)
    assert locked and tab.edt_root.isEnabled() and tab.btn_rules.isEnabled()
    assert tab.lst_roots.count() == 1 and tab._decisions == decisions
    assert tab._plan is not None and tab.btn_export.isEnabled()
    assert {item.status for item in tab._plan[1].items} == {"publish", "skip"}
    assert snapshots[-1].outcome is TaskOutcome.SUCCEEDED and snapshots[-1].finished
    assert not (tmp_path / "out").exists(), "预览不得写入"

    tab.btn_export.click()
    _settle(app, tab)
    category = ExportConfig().default_category
    assert (tmp_path / "out" / "publish" / category / "合同_V1.txt").read_text(
        encoding="utf-8"
    ) == TEXT
    assert (tmp_path / "out" / "publish" / category / "独立.txt").exists()
    assert not (tmp_path / "out" / "publish" / category / "合同_V2.txt").exists()
    rows = [
        json.loads(line)
        for line in (tmp_path / "out" / "reports" / "export.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert {row.get("status") for row in rows if row.get("type") == "export_entry"} >= {
        "published",
        "skip",
    }
    assert {row.get("type") for row in rows} == {"export_header", "export_entry", "export_summary"}
    assert tab._plan is None, "执行后预览必须失效"
    assert tab._items and {item.status for item in tab._items.values()} >= {"published"}
    assert snapshots[-1].outcome is TaskOutcome.SUCCEEDED and snapshots[-1].finished
    assert tab.btn_export.isEnabled() is False and tab.btn_preview.isEnabled()

    # 同计划再次预览+执行：已存在同哈希跳过，沿用旧报告。
    tab.btn_preview.click()
    _settle(app, tab)
    tab.btn_export.click()
    _settle(app, tab)
    assert {item.status for item in tab._items.values()} >= {"exists_same", "skip"}
    assert snapshots[-1].outcome is TaskOutcome.SUCCEEDED


def test_scan_cancel_at_checkpoint_releases_worker_and_reports_cancelled(
    app, tmp_path, monkeypatch, quiet_boxes
):
    tab, snapshots, _ = _tab(app, tmp_path, monkeypatch)
    entered: list[int] = []

    class BlockingSession:
        def build(self, roots, **kwargs):
            cancel_check = kwargs["cancel_check"]
            while not cancel_check():
                entered.append(1)
                time.sleep(0.005)
            raise ScanCancelled("stopped in test")

    monkeypatch.setattr(document_batch_tab, "ReviewSession", BlockingSession)
    tab.btn_scan.click()
    assert _pump(app, lambda: bool(entered)), "worker 未进入扫描"
    tab.btn_cancel.click()
    worker = _settle(app, tab)
    assert worker.cancellation_observed is True
    assert tab._review is None and tab._plan is None
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.CANCELLED
    assert "已取消" in tab.lbl_status.text()
    assert tab.btn_scan.isEnabled() and tab.btn_cancel.isHidden()


def test_export_cancel_midway_reports_cancelled_and_keeps_committed_files(
    app, tmp_path, monkeypatch, quiet_boxes
):
    tab, snapshots, source = _tab(app, tmp_path, monkeypatch)
    _sample(source)
    real = document_batch_tab.execute_export
    tab.btn_scan.click()
    _settle(app, tab)
    tab.table.selectRow(_row_of(tab, "合同_V1.txt"))
    tab.btn_reviewed.click()
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.btn_reviewed.click()
    tab.btn_preview.click()
    _settle(app, tab)

    ticks: list[str] = []

    def cancelling(plan, roots, *, report_name, progress, cancel_check):
        def tick(current, total, message):
            progress(current, total, message)
            ticks.append(message)
            if message.startswith("提交") and sum(m.startswith("提交") for m in ticks) == 1:
                # 第一次提交之后、下一次检查点之前请求取消。
                cast(DocumentBatchWorker, tab._worker).cancel()

        return real(plan, roots, report_name=report_name, progress=tick, cancel_check=cancel_check)

    monkeypatch.setattr(document_batch_tab, "execute_export", cancelling)
    tab.btn_export.click()
    worker = _settle(app, tab)
    assert worker.cancellation_observed is True
    assert tab._plan is None and tab.btn_export.isEnabled() is False
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.CANCELLED
    statuses = {item.status for item in tab._items.values()}
    assert "published" in statuses and statuses & {"unprocessed", "skip"}
    assert (tmp_path / "out" / "reports").is_dir() and list(
        (tmp_path / "out" / "reports").iterdir()
    ), "取消时已提交文件必须留下报告"


def test_worker_converts_cancel_and_oserror(app):
    def blocking(cancel_check, progress):
        while not cancel_check():
            time.sleep(0.005)
        raise ScanCancelled("stop")

    worker = DocumentBatchWorker(blocking)
    results: list[object] = []
    worker.finished_ok.connect(results.append)
    worker.start()
    worker.cancel()
    assert worker.wait(10_000)
    app.processEvents()
    assert results == [None] and worker.cancellation_observed is True

    def broken(cancel_check, progress):
        raise PermissionError(13, "denied", "C:/secret/absolute/path.txt")

    worker = DocumentBatchWorker(broken)
    errors: list[str] = []
    worker.failed.connect(errors.append)
    worker.start()
    assert worker.wait(10_000)
    app.processEvents()
    assert errors == ["无法读写文件（denied）"]

    ok = DocumentBatchWorker(lambda c, p: ReviewOutcome)
    results.clear()
    ok.finished_ok.connect(results.append)
    ok.start()
    assert ok.wait(10_000)
    app.processEvents()
    assert results == [ReviewOutcome] and ok.cancellation_observed is False


def test_worker_treats_request_cancelled_as_a_normal_cancel(app):
    """AI 请求期间的协作取消（RequestCancelled）与扫描取消一样走 finished_ok(None)，不进失败分支。"""
    worker = DocumentBatchWorker(lambda c, p: (_ for _ in ()).throw(RequestCancelled()))
    results: list[object] = []
    errors: list[str] = []
    worker.finished_ok.connect(results.append)
    worker.failed.connect(errors.append)
    worker.start()
    assert worker.wait(10_000)
    app.processEvents()
    assert results == [None] and errors == [] and worker.cancellation_observed is True


def _reviewed(app, tmp_path, monkeypatch, quiet_boxes) -> DocumentBatchTab:
    tab, _, source = _tab(app, tmp_path, monkeypatch)
    _sample(source)
    tab.btn_scan.click()
    _settle(app, tab)
    return tab


def test_execute_refuses_when_export_dir_changes_during_confirmation(
    app, tmp_path, monkeypatch, quiet_boxes
):
    """确认框期间路径被改：返回 Yes 也不得按旧预览执行。"""
    tab = _reviewed(app, tmp_path, monkeypatch, quiet_boxes)
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.btn_reviewed.click()
    tab.btn_preview.click()
    _settle(app, tab)
    assert tab._plan is not None

    def change_path_then_yes(*_args, **_kwargs):
        tab.edt_export.setText(str(tmp_path / "elsewhere"))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", change_path_then_yes)
    tab.btn_export.click()
    assert tab._worker is None and not tab._task.busy
    assert any("预览已失效" in text for text in quiet_boxes)
    assert not (tmp_path / "elsewhere").exists() and not (tmp_path / "out").exists()
    # 改回原路径后重新预览即可正常执行。
    tab.edt_export.setText(str(tmp_path / "out"))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    tab.btn_preview.click()
    _settle(app, tab)
    tab.btn_export.click()
    _settle(app, tab)
    assert (tmp_path / "out" / "publish" / ExportConfig().default_category / "独立.txt").exists()


def test_rescan_asks_to_save_and_only_proceeds_once_saved(app, tmp_path, monkeypatch, quiet_boxes):
    """再次扫描与改根一样会丢决定：先确认；取消保存或保存失败保留编辑状态，保存成功才继续。"""
    tab = _reviewed(app, tmp_path, monkeypatch, quiet_boxes)
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.btn_reviewed.click()
    decisions = tab._decisions
    yes = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Cancel)
    tab.btn_scan.click()
    assert tab._worker is None and tab._decisions == decisions
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: yes)
    # 选“是”后取消保存对话框：不加根、不重扫，当前编辑状态原样保留。
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: ("", ""))
    tab.edt_root.setText(f"r2={tmp_path / 'other'}")
    tab.edt_root.returnPressed.emit()
    tab.btn_scan.click()
    assert tab.lst_roots.count() == 1 and tab._worker is None and tab._review is not None
    assert tab._decisions == decisions and "未保存" in tab.lbl_status.text()
    # 目标已存在导致写入失败：同样不丢决定。
    existing = tmp_path / "decisions.json"
    existing.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(existing), ""))
    tab.btn_scan.click()
    assert tab._worker is None and tab._decisions == decisions
    assert any("保存失败" in text for text in quiet_boxes)
    # 真正保存成功后才重新扫描；保存的文件就是当前编辑后的决定。
    saved = tmp_path / "saved.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(saved), ""))
    tab.btn_scan.click()
    assert tab._task.busy
    _settle(app, tab)
    assert tab._review is not None and load_decisions(saved, tab._review.report) == decisions


def test_manual_categories_are_config_and_reset_when_roots_change(
    app, tmp_path, monkeypatch, quiet_boxes
):
    """人工分类属于导出配置：只有分类时不询问保存、不阻塞切换；改根后不套到同 ID 同路径的新文件。"""
    tab = _reviewed(app, tmp_path, monkeypatch, quiet_boxes)
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.edt_category.setText("人工指定")
    tab.btn_category.click()
    assert tab._manual_categories == {SourceRef("r", "独立.txt"): "人工指定"}
    asked: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *a, **k: asked.append("q") or QMessageBox.StandardButton.Cancel,
    )
    other = tmp_path / "other"
    _sample(other)
    tab.lst_roots.item(0).setSelected(True)
    tab.btn_remove_root.click()
    assert not asked and tab.lst_roots.count() == 0 and tab._manual_categories == {}
    tab.edt_root.setText(f"r={other}")
    tab.edt_root.returnPressed.emit()
    assert not asked and tab.lst_roots.count() == 1
    tab.btn_scan.click()
    _settle(app, tab)
    assert tab._review is not None and tab._review.roots.paths["r"] == other
    assert tab._manual_categories == {}  # 旧分类没有套到新根的同名文件
    assert tab.table.item(_row_of(tab, "独立.txt"), 4).text() == ""


def test_regroup_keeps_supplement_and_sets_representative_per_group(
    app, tmp_path, monkeypatch, quiet_boxes
):
    tab = _reviewed(app, tmp_path, monkeypatch, quiet_boxes)

    def select(*names: str) -> None:
        tab.table.clearSelection()
        last = tab.table.columnCount() - 1
        for name in names:
            row = _row_of(tab, name)
            tab.table.setRangeSelected(QTableWidgetSelectionRange(row, 0, row, last), True)
        assert len(tab._selected()) == len(names)

    # 同一组多个候选：明确拒绝，不静默选。
    before = tab._decisions
    select("合同_V1.txt", "合同_V2.txt")
    tab.btn_reviewed.click()
    assert tab._decisions == before
    assert any("同一组内有多个候选" in text for text in quiet_boxes)
    # 补充协议后再点“指定为代表”：仍保持补充协议（独立可导出），只补代表。
    select("合同_V2.txt")
    tab.btn_supplement.click()
    v2 = next(g for g in tab._decisions.groups if g.members[0].relative_path == "合同_V2.txt")
    assert v2.state == "supplement" and v2.representative is None
    select("合同_V2.txt")
    tab.btn_reviewed.click()
    v2 = next(g for g in tab._decisions.groups if g.members[0].relative_path == "合同_V2.txt")
    assert v2.state == "supplement" and v2.representative.relative_path == "合同_V2.txt"
    # 跨组多选：逐组各指定一个代表；补充协议不受影响。
    select("合同_V1.txt", "独立.txt")
    tab.btn_reviewed.click()
    states = {g.members[0].relative_path: g for g in tab._decisions.groups}
    assert states["合同_V1.txt"].state == "reviewed" and states["独立.txt"].state == "reviewed"
    assert states["独立.txt"].representative == states["独立.txt"].members[0]
    assert states["合同_V2.txt"].state == "supplement"
    # 设为待定只改状态，不合并不同组。
    select("合同_V1.txt", "独立.txt")
    tab.btn_pending.click()
    groups = sorted(
        (g.members[0].relative_path, g.state, g.representative) for g in tab._decisions.groups
    )
    assert [(name, state) for name, state, _ in groups] == [
        ("合同_V1.txt", "pending"),
        ("合同_V2.txt", "supplement"),
        ("独立.txt", "pending"),
    ]
    assert groups[1][2] is not None and groups[1][2].relative_path == "合同_V2.txt"
    assert groups[0][2] is None and groups[2][2] is None


def test_table_renders_in_batches_and_drops_stale_callbacks(
    app, tmp_path, monkeypatch, quiet_boxes
):
    monkeypatch.setattr(document_batch_tab, "_BATCH_ROWS", 2)
    tab = _reviewed(app, tmp_path, monkeypatch, quiet_boxes)
    assert tab.table.rowCount() == 3  # settle 已消费完全部分批
    tab._refresh_table()
    assert tab.table.rowCount() == 2 and len(tab._rows) == 2 and tab._row_cursor == 2
    assert tab._batch_timer.isActive()
    tab._refresh_table()  # 中途再次刷新：旧回调必须被丢弃
    assert tab.table.rowCount() == 2 and tab._row_cursor == 2
    app.processEvents()
    app.processEvents()
    assert tab.table.rowCount() == 3 and tab._row_data is None and not tab._batch_timer.isActive()
    expected = [doc.scan.source for doc in tab._review.report.documents]
    assert [tab._rows[i] for i in range(3)] == expected
    assert tab.table.item(0, 0).text().startswith("合同_V1.txt")
    assert tab.table.item(0, 0).toolTip() == "r:合同_V1.txt"


def test_page_minimum_size_fits_narrow_window(app, tmp_path, monkeypatch, quiet_boxes):
    tab = DocumentBatchTab()
    hint = tab.minimumSizeHint()
    # 窄窗（950×640@150%）下页面不得出现外层横向滚动条；高度超出由主窗口纵向滚动。
    assert hint.width() < 700, hint
    assert hint.height() < 900, hint
    assert tab.table.minimumHeight() >= 140 and tab.detail.minimumHeight() >= 90
    for name in document_batch_tab._WIDGET_NAMES:
        button = tab.findChild(type(tab.btn_export), name)
        assert button is not None, name
    tab.close()


def test_browsing_new_rules_requires_rescan_and_stale_rules_block_preview(
    app, tmp_path, monkeypatch, quiet_boxes
):
    """浏览选定新规则不会失焦：同样要走保存确认与重新扫描；输入规则后未失焦直接预览
    也不能沿用旧扫描绑定。"""
    tab = _reviewed(app, tmp_path, monkeypatch, quiet_boxes)
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.btn_reviewed.click()
    old_rules = tab.edt_rules.text()
    rules = tmp_path / "other-rules.json"
    rules.write_text('{"rules": []}', encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(rules), ""))
    asked: list[str] = []

    def cancel(parent, title, text, *a, **k):
        asked.append(f"{title}|{text}")
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "question", cancel)
    tab.btn_rules.click()
    assert len(asked) == 1 and "更改命名规则" in asked[0]
    assert tab.edt_rules.text() == old_rules and tab._review is not None and tab._plan is None
    # 放弃编辑：按新规则重新扫描，旧绑定失效。
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    tab.btn_rules.click()
    assert tab.edt_rules.text() == str(rules) and tab._rules_text == str(rules)
    assert tab._review is None and tab._decisions is None
    tab.btn_scan.click()
    _settle(app, tab)
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.btn_reviewed.click()
    # 输入规则后没有失焦（无 editingFinished）：预览不得沿用旧扫描。
    tab.edt_rules.setText(old_rules)
    tab.btn_preview.click()
    assert tab._worker is None and quiet_boxes[-1].startswith("命名规则已变更|")
    tab.edt_rules.setText(tab._rules_text)
    tab.btn_preview.click()
    _settle(app, tab)
    assert tab._plan is not None
    tab.close()


def test_scan_failure_is_shown_and_blocks_preview(app, tmp_path, monkeypatch, quiet_boxes):
    """来源根不可访问：审阅完成时显示扫描失败，预览在 plan_export 被拦下并指出来源与原因。"""
    tab, _, source = _tab(app, tmp_path, monkeypatch)
    _sample(source)
    tab.edt_root.setText(f"gone={tmp_path / 'missing'}")
    tab.edt_root.returnPressed.emit()
    assert tab.lst_roots.count() == 2
    tab.btn_scan.click()
    _settle(app, tab)
    assert tab._review is not None and tab._review.report.scan_summary.failed == 1
    assert "扫描失败 1 处" in tab.lbl_status.text()
    tab.table.selectRow(_row_of(tab, "独立.txt"))
    tab.btn_reviewed.click()
    tab.btn_preview.click()
    _settle(app, tab)
    assert tab._plan is None
    assert "来源扫描失败 1 处" in tab.lbl_status.text() and "gone" in tab.lbl_status.text()
    assert not (tmp_path / "out").exists()
    tab.close()
