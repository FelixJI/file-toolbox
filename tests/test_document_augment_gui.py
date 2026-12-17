"""#195 GUI：本地增强对话框（MinerU / TEI）两页独立、默认关闭、先预览再分别确认；结果只读。

只连本机模拟端点（``endpoint`` 夹具），临时样本由 pypdf 程序化生成；不触碰真实数据、密钥或用户设置。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable

import pytest
from document_batch_gui_helpers import (
    make_tab,
    row_of,
    scan,
    wait_preview,
    write_pdf,
)
from document_batch_gui_helpers import quiet_boxes as _quiet_boxes
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget
from test_document_ai_local_services import _content
from test_document_ai_local_services import endpoint as endpoint

from file_toolbox.core.document_batch import ReviewSession, SourceRef
from file_toolbox.core.document_batch.semantic import SemanticCandidate
from file_toolbox.gui.dialogs.document_augment_dialog import DocumentAugmentDialog
from file_toolbox.gui.task_lifecycle import TaskOutcome, TaskSnapshot
from file_toolbox.gui.workers.document_augment_worker import MAX_SELECTION, tei_pair_lines

V1 = "同一份合同的第一版。\nSupplier shall respond within 24 hours; fee USD 500 per day at 15%."
V2 = "同一份合同的第二版。\nSupplier shall respond within 36 hours; fee USD 700 per day at 15%."
ALONE = "与其他材料无关的独立内容，没有任何共通条款。"


@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture
def quiet_boxes(monkeypatch):
    return _quiet_boxes(monkeypatch)


@pytest.fixture
def no_ai(monkeypatch):
    """普通文档 AI 服务未启用：本地增强入口必须仍然存在，且页面没有任何 AI 控件。"""
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.document_batch_tab.settings.get", lambda key, default=None: None
    )


# ------------------------------------------------------------------ 样板


def _write(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    write_pdf(source / "扫描件.pdf", "")  # 无文字层扫描件：本地提取为空，只有 MinerU 能给正文
    (source / "合同_V1.txt").write_text(V1, encoding="utf-8")
    (source / "合同_V2.txt").write_text(V2, encoding="utf-8")
    (source / "独立.txt").write_text(ALONE, encoding="utf-8")
    return source


def _wait(app: QApplication, condition: Callable[[], bool], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    assert condition()


def _idle(dialog: DocumentAugmentDialog) -> bool:
    return dialog._worker is None and dialog._pending is None and not dialog._task.busy


def _select(tab, *names: str) -> None:
    tab.table.clearSelection()
    model = tab.table.selectionModel()
    flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
    for name in names:
        model.select(tab.table.model().index(row_of(tab, name), 0), flags)


def _reviewed(app, tmp_path, monkeypatch) -> object:
    _write(tmp_path)
    tab = make_tab(monkeypatch, tmp_path)
    scan(app, tab)
    return tab


def _open(app, tab, *names: str) -> DocumentAugmentDialog:
    _select(tab, *names)
    app.processEvents()
    wait_preview(app, tab)
    tab.btn_augment.click()
    app.processEvents()
    dialog = tab._augment_dialog
    assert isinstance(dialog, DocumentAugmentDialog) and dialog.isVisible()
    return dialog


def _enable(page, url: str, *, http: bool = True) -> None:
    page.chk_enabled.setChecked(True)
    page.edt_endpoint.setText(url)
    page.chk_http.setChecked(http)


def _inside(dialog: DocumentAugmentDialog, widget: QWidget) -> bool:
    rect = dialog.rect()
    top = widget.mapTo(dialog, widget.rect().topLeft())
    bottom = widget.mapTo(dialog, widget.rect().bottomRight())
    return widget.isVisible() and rect.contains(top) and rect.contains(bottom)


def _pages(*pages: str) -> bytes:
    """MinerU 回环响应：每页一个文本块。"""
    return _content(
        *({"type": "text", "page_idx": i, "text": text} for i, text in enumerate(pages))
    )


def _gated(state, gate: threading.Event, content: bytes) -> None:
    def handler(_handler, _body):
        gate.wait(10)
        return 200, content

    state["mineru"] = handler


# ------------------------------------------------------------------ 入口


def test_entry_exists_without_ai_and_requires_multi_select(
    app, tmp_path, monkeypatch, quiet_boxes, no_ai
):
    tab = _reviewed(app, tmp_path, monkeypatch)
    button = tab.findChild(QPushButton, "btn_augment")
    assert button is tab.btn_augment and button.text() == "本地增强…"
    assert "AI" not in button.text() and "自动" not in button.text()
    assert tab.btn_ai is None and tab.btn_ai_batch is None  # 独立于普通 AI 服务
    assert button.isEnabled()
    button.click()  # 未多选：说明要先选，不打开对话框
    assert quiet_boxes and "请先在列表中多选" in quiet_boxes[-1]
    assert tab._augment_dialog is None
    for index in range(MAX_SELECTION + 2):
        (tmp_path / "src" / f"附件_{index}.txt").write_text(f"附件 {index}", encoding="utf-8")
    scan(app, tab)  # 重新扫描（quiet_boxes 自动确认）
    over = ["扫描件.pdf", "合同_V1.txt", *(f"附件_{i}.txt" for i in range(MAX_SELECTION))]
    _select(tab, *over)
    assert len(tab._selected()) == MAX_SELECTION + 2
    tab.btn_augment.click()
    assert f"最多选择 {MAX_SELECTION} 项" in quiet_boxes[-1] and tab._augment_dialog is None
    _select(tab, *(f"附件_{i}.txt" for i in range(MAX_SELECTION)))
    tab.btn_augment.click()
    assert tab._augment_dialog is not None and tab._augment_dialog.isVisible()
    assert f"{MAX_SELECTION} 份材料" in tab._augment_dialog.heading.text()
    wait_preview(app, tab)


# ---------------------------------------------------------- 默认关闭 / 预览门


def test_pages_default_off_and_send_requires_preview_then_consent(
    app, tmp_path, monkeypatch, no_ai, endpoint
):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    dialog = _open(app, tab, "扫描件.pdf", "合同_V1.txt")
    for page in (dialog.mineru, dialog.tei):
        assert not page.chk_enabled.isChecked() and page.edt_endpoint.text() == ""
        assert not page.chk_http.isChecked() and not page.authorized and page.plan is None
    assert dialog.btn_prepare.isEnabled() and not dialog.btn_send.isEnabled()
    dialog.btn_prepare.click()  # 未启用：不发任何请求
    app.processEvents()
    assert "未启用" in dialog.status.text() and state["requests"] == []
    _enable(dialog.mineru, url, http=False)  # 启用 + 明文地址，但未同意明文
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    assert "明文" in dialog.status.text() and not dialog.mineru.authorized
    assert state["requests"] == []
    dialog.mineru.chk_http.setChecked(True)
    dialog.btn_prepare.click()  # 预览：按主页面此刻的选择构建计划，仍不发请求
    _wait(app, lambda: _idle(dialog))
    preview = dialog.mineru.preview.toPlainText()
    assert url + "/file_parse" in preview and "明文 HTTP" in preview
    assert "r:扫描件.pdf" in preview and "document.pdf" in preview  # 不上传真实文件名
    assert "对照：同时选中的 1 份" in preview and "不上传" in preview
    assert dialog.mineru.authorized and dialog.mineru.plan is not None
    assert not dialog.btn_send.isEnabled() and state["requests"] == []  # 默认拒绝
    dialog.mineru.chk_consent.setChecked(True)
    app.processEvents()
    assert dialog.btn_send.isEnabled() and dialog.btn_send.text() == "确认并发送 MinerU"
    dialog.mineru.spn_timeout.setValue(300)  # 任何配置变化：授权收回、同意清空、预览作废
    app.processEvents()
    assert not dialog.mineru.authorized and not dialog.mineru.chk_consent.isChecked()
    assert not dialog.btn_send.isEnabled() and dialog.mineru.preview.toPlainText() == ""
    dialog.tabs.setCurrentIndex(1)  # TEI 页独立：不受 MinerU 页配置影响
    app.processEvents()
    assert not dialog.tei.chk_enabled.isChecked() and not dialog.tei.authorized
    assert dialog.btn_send.text() == "确认并发送" and not dialog.btn_send.isEnabled()
    dialog.tei.chk_consent.setChecked(True)
    app.processEvents()
    assert not dialog.btn_send.isEnabled()
    assert state["requests"] == []  # 全程零外发
    wait_preview(app, tab)


# ------------------------------------------------------------------ MinerU


def test_mineru_send_shows_pages_extractor_and_pair_evidence_read_only(
    app, tmp_path, monkeypatch, no_ai, endpoint
):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    snapshots: list[TaskSnapshot] = []
    tab._task.observe_session("docs", snapshots.append)
    state["mineru"] = (200, _pages("同一份合同的第一版。", V1.split("\n")[1]))
    dialog = _open(app, tab, "扫描件.pdf", "合同_V1.txt")
    report = tab._review.report
    baseline = ReviewSession().build(tab._review.roots).comparisons
    _enable(dialog.mineru, url)
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    dialog.mineru.chk_consent.setChecked(True)
    dialog.btn_send.click()
    _wait(app, lambda: _idle(dialog))
    assert len(state["requests"]) == 1 and state["requests"][0][:2] == ("POST", "/file_parse")
    body = state["requests"][0][3]
    assert "扫描件".encode() not in body and b'filename="document.pdf"' in body
    assert dialog.mineru.items.count() == 1
    assert dialog.mineru.items.item(0).text().startswith("[1] 成功 r:扫描件.pdf")
    evidence = dialog.mineru.evidence.toPlainText()
    assert "提取器：mineru/3.4.5/pipeline" in evidence and "版本：mineru/3.4.5" in evidence
    assert "页数 2" in evidence and "[page 1]" in evidence and "[page 2]" in evidence
    assert "对照候选 1 对" in evidence and "文本相同" in evidence
    assert "r:扫描件.pdf ↔ r:合同_V1.txt" in evidence
    assert "同一份合同的第一版" in evidence and "Supplier shall respond" in evidence  # 双方原文
    assert "成功 1；对照候选 1 对" in dialog.status.text()
    # 只读：报告、决定与本地文件都不变；再次发送需再次同意
    assert tab._review.report is report and report.comparisons == baseline
    assert all(group.state == "pending" for group in tab._decisions.groups)
    assert (tmp_path / "src" / "合同_V1.txt").read_text(encoding="utf-8") == V1
    assert not dialog.mineru.chk_consent.isChecked() and not dialog.btn_send.isEnabled()
    assert dialog.mineru.authorized  # 同一预览可重新同意后再发
    summaries = [s.summary for s in snapshots if s.finished]
    assert any("预览已就绪：1 项" in s for s in summaries)
    assert snapshots[-1].outcome == TaskOutcome.SUCCEEDED and "成功 1" in snapshots[-1].summary
    wait_preview(app, tab)


def test_local_change_after_upload_preserves_parse(app, tmp_path, monkeypatch, no_ai, endpoint):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    snapshots: list[TaskSnapshot] = []
    tab._task.observe_session("docs", snapshots.append)
    dialog = _open(app, tab, "扫描件.pdf", "合同_V1.txt")
    _enable(dialog.mineru, url)
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    dialog.mineru.chk_consent.setChecked(True)
    gate = threading.Event()
    _gated(state, gate, _pages("解析成功的原文"))
    dialog.btn_send.click()
    _wait(app, lambda: len(state["requests"]) == 1)
    (tmp_path / "src" / "合同_V1.txt").write_text("已改写", encoding="utf-8")
    gate.set()
    _wait(app, lambda: _idle(dialog))
    assert "解析成功的原文" in dialog.mineru.evidence.toPlainText()
    assert "重新扫描" in dialog.status.text()
    assert snapshots[-1].outcome == TaskOutcome.PARTIAL
    assert not dialog.mineru.authorized and len(state["requests"]) == 1
    wait_preview(app, tab)


def test_mineru_failure_keeps_reason_without_retry(app, tmp_path, monkeypatch, no_ai, endpoint):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    snapshots: list[TaskSnapshot] = []
    tab._task.observe_session("docs", snapshots.append)
    state["mineru"] = (500, b"")
    dialog = _open(app, tab, "扫描件.pdf")
    _enable(dialog.mineru, url)
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    dialog.mineru.chk_consent.setChecked(True)
    dialog.btn_send.click()
    _wait(app, lambda: _idle(dialog))
    assert len(state["requests"]) == 1  # 失败不重试
    assert dialog.mineru.items.item(0).text().startswith("[1] 失败")
    evidence = dialog.mineru.evidence.toPlainText()
    assert "失败：服务不可用、重定向或连接失败（请求 1 次）" in evidence  # 失败不重试
    assert "（没有解析结果）" in evidence and "对照候选 0 对" in evidence
    assert "失败 1" in dialog.status.text()
    assert snapshots[-1].outcome == TaskOutcome.FAILED
    assert not dialog.btn_send.isEnabled() and not dialog.mineru.chk_consent.isChecked()
    assert dialog.mineru.authorized  # 同一预览仍有效：再次发送需再次手动同意，不会自动重试
    dialog.mineru.chk_consent.setChecked(True)
    assert dialog.btn_send.isEnabled()
    wait_preview(app, tab)


# ------------------------------------------------------------------ TEI


def test_tei_preview_shows_original_text_and_send_shows_both_sides(
    app, tmp_path, monkeypatch, no_ai, endpoint
):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    dialog = _open(app, tab, "合同_V1.txt", "合同_V2.txt", "独立.txt", "扫描件.pdf")
    assert "4 份材料" in dialog.heading.text()
    dialog.tabs.setCurrentIndex(1)
    _enable(dialog.tei, url)
    dialog.tei.spn_threshold.setValue(90)  # 阈值变化同样收回授权
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    preview = dialog.tei.preview.toPlainText()
    assert url + "/embed" in preview and "明文 HTTP" in preview
    assert V1.split("\n")[1] in preview and '"inputs"' in preview  # 展示实际将发送的原文
    body_json = dialog.tei.plan.preview.groups[0].body_json
    assert json.loads(body_json)["inputs"] == [V1, V2, ALONE]  # 原文逐字、不带文件名
    assert state["requests"] == [] and dialog.tei.authorized
    dialog.tei.chk_consent.setChecked(True)
    assert dialog.btn_send.text() == "确认并发送 TEI" and dialog.btn_send.isEnabled()
    dialog.btn_send.click()
    _wait(app, lambda: _idle(dialog))
    assert [r[:2] for r in state["requests"]] == [("POST", "/embed")]  # 没有任何 MinerU 请求
    sent = json.loads(state["requests"][0][3])
    assert len(sent["inputs"]) == 3 and sent["truncate"] is False
    assert "合同_V1" not in state["requests"][0][3].decode()  # 文件名不发送
    assert dialog.tei.items.count() == 1
    assert dialog.tei.items.item(0).text() == "[1] 1.00 r:合同_V1.txt ↔ r:合同_V2.txt"
    evidence = dialog.tei.evidence.toPlainText()
    assert "语义相似度 1.00" in evidence and "疑似关联" in evidence
    assert "同一份合同的第一版。" in evidence and V1.split("\n")[1] in evidence  # 双方原文
    assert "同一份合同的第二版。" in evidence and V2.split("\n")[1] in evidence
    assert "独立.txt" not in dialog.tei.items.item(0).text()  # 低于阈值的不成为候选
    assert "TEI 语义候选 1 对" in dialog.status.text()
    assert all(group.state == "pending" for group in tab._decisions.groups)  # 只读
    wait_preview(app, tab)


def test_tei_pair_lines_render_conflict_risk_and_plain_text():
    lines = "\n".join(
        tei_pair_lines(
            SemanticCandidate(
                SourceRef("r", "a.txt"), SourceRef("r", "b.txt"), 0.9, "<b>甲</b>", "乙", True, True
            )
        )
    )
    assert "不同项目" in lines and "已在本地候选关系中" in lines and "<b>甲</b>" in lines
    assert "语义相似度 0.90" in lines


# --------------------------------------------------------- 取消 / 关闭安全


def test_cancel_escape_and_close_are_safe_and_leave_no_worker(
    app, tmp_path, monkeypatch, no_ai, endpoint
):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    snapshots: list[TaskSnapshot] = []
    tab._task.observe_session("docs", snapshots.append)
    gate = threading.Event()
    _gated(state, gate, _pages("x"))
    dialog = _open(app, tab, "扫描件.pdf")
    _enable(dialog.mineru, url)
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    dialog.mineru.chk_consent.setChecked(True)
    dialog.btn_send.click()
    _wait(app, lambda: len(state["requests"]) == 1)  # 请求已到达服务端，被闸门挡住
    assert dialog._worker is not None and tab._task.busy and not tab.btn_scan.isEnabled()
    assert dialog.btn_cancel.isVisible() and _inside(dialog, dialog.btn_cancel)
    assert dialog.tabs.isEnabled() is False
    QTest.keyClick(dialog, Qt.Key.Key_Escape)  # Esc：在途只取消，不关闭
    assert dialog.isVisible() and not dialog._close_pending
    gate.set()
    _wait(app, lambda: _idle(dialog))
    assert dialog.isVisible() and dialog._worker is None and tab._worker is None
    assert "已取消" in dialog.status.text() and snapshots[-1].outcome == TaskOutcome.CANCELLED
    assert tab.btn_scan.isEnabled()
    # 在途关闭：先协作取消，等真实 finished 后才关闭
    gate.clear()
    assert not dialog.mineru.authorized
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    dialog.mineru.chk_consent.setChecked(True)
    dialog.btn_send.click()
    _wait(app, lambda: len(state["requests"]) == 2)
    dialog.close()
    app.processEvents()
    assert dialog.isVisible() and dialog._close_pending
    gate.set()
    _wait(app, lambda: _idle(dialog) and not dialog.isVisible())
    assert dialog._worker is None and tab._worker is None
    dialog.show()
    QTest.keyClick(dialog, Qt.Key.Key_Escape)  # 空闲 Esc 直接关闭
    assert not dialog.isVisible()
    # 主页面关闭时对话框随之关闭；在途则由同一任务句柄延迟放行
    gate.clear()
    dialog.show()
    assert not dialog.mineru.authorized
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    dialog.mineru.chk_consent.setChecked(True)
    dialog.btn_send.click()
    _wait(app, lambda: len(state["requests"]) == 3)
    tab.show()  # 主页面是顶层窗口时：关闭被同一任务句柄延迟到真实 finished 之后
    app.processEvents()
    tab.close()
    app.processEvents()
    assert tab.isVisible() and tab._task.close_pending
    gate.set()
    _wait(app, lambda: not tab._task.busy and not tab.isVisible())
    assert dialog._worker is None and not dialog.isVisible()
    assert "正在等待后台任务" in tab.lbl_status.text()
    wait_preview(app, tab)


# ------------------------------------------------------------ 过期保护


def test_decision_or_selection_change_invalidates_preview_and_inflight_results(
    app, tmp_path, monkeypatch, no_ai, endpoint
):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    dialog = _open(app, tab, "扫描件.pdf", "合同_V1.txt")
    _enable(dialog.mineru, url)
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    assert dialog.mineru.authorized
    tab.btn_reviewed.click()  # 人工决定变化（指定代表）
    app.processEvents()
    assert dialog._context_stale and not dialog.mineru.authorized
    assert not dialog.btn_prepare.isEnabled() and not dialog.btn_send.isEnabled()
    assert "已变更" in dialog.status.text()
    assert dialog.mineru.preview.toPlainText() == ""
    tab.btn_augment.click()  # 重新打开：按此刻选择重新绑定；配置只在本次会话保留
    app.processEvents()
    assert not dialog._context_stale and dialog.btn_prepare.isEnabled()
    assert dialog.mineru.chk_enabled.isChecked() and dialog.mineru.edt_endpoint.text() == url
    dialog.btn_prepare.click()
    _wait(app, lambda: _idle(dialog))
    dialog.mineru.chk_consent.setChecked(True)
    gate = threading.Event()
    _gated(state, gate, _pages("x"))
    dialog.btn_send.click()
    _wait(app, lambda: len(state["requests"]) == 1)
    _select(tab, "独立.txt")  # 在途时主页面选择变化
    app.processEvents()
    assert dialog._context_stale and not dialog.btn_send.isEnabled()
    gate.set()
    _wait(app, lambda: _idle(dialog))
    assert dialog.mineru.outcome is None and dialog.mineru.items.count() == 0
    assert "已忽略过期" in dialog.status.text()
    wait_preview(app, tab)


# ------------------------------------------------------------------ 布局


def test_dialog_fits_150_percent_950x640(app, tmp_path, monkeypatch, no_ai, endpoint):
    tab = _reviewed(app, tmp_path, monkeypatch)
    url, state = endpoint
    dialog = _open(app, tab, "扫描件.pdf", "合同_V1.txt", "合同_V2.txt")
    dialog.resize(633, 427)  # 150% 缩放下 950×640 物理像素
    app.processEvents()
    assert dialog.width() <= 633 and dialog.height() <= 427, (dialog.width(), dialog.height())
    for index in (0, 1):
        dialog.tabs.setCurrentIndex(index)
        page = dialog.tabs.currentWidget()
        _enable(page, url)
        dialog.btn_prepare.click()
        _wait(app, lambda: _idle(dialog))
        app.processEvents()
        for widget in (
            dialog.heading,
            dialog.tabs,
            page.chk_enabled,
            page.edt_endpoint,
            page.chk_http,
            page.spn_timeout,
            page.preview,
            page.items,
            page.evidence,
            page.chk_consent,
            dialog.status,
            dialog.btn_prepare,
            dialog.btn_send,
            dialog.btn_close,
        ):
            assert _inside(dialog, widget), (index, widget.objectName())
        if index == 1:
            assert _inside(dialog, dialog.tei.spn_threshold)
        assert page.preview.height() > 60 and page.evidence.height() > 60
        assert page.items.height() >= 48 and page.chk_consent.text()
    dialog.tabs.setCurrentIndex(0)  # 在途检查回到 MinerU 页（TEI 页没有同意、不会发送）
    app.processEvents()
    assert not dialog.btn_send.isEnabled()
    dialog.mineru.chk_consent.setChecked(True)
    gate = threading.Event()
    _gated(state, gate, _pages("x"))
    dialog.btn_send.click()  # 在途：取消任务按钮也在界内
    _wait(app, lambda: len(state["requests"]) == 1)
    app.processEvents()
    assert _inside(dialog, dialog.btn_cancel) and _inside(dialog, dialog.progress)
    dialog.btn_cancel.click()
    gate.set()
    _wait(app, lambda: _idle(dialog))
    assert dialog._worker is None
    wait_preview(app, tab)
