"""#192 GUI：显式选中 → 预览确认 → 单次发送 → 逐字段核对采纳；入口只在设置启用后出现。"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from document_batch_gui_helpers import (
    make_tab,
    row_of,
    scan,
    settle,
)
from document_batch_gui_helpers import (
    quiet_boxes as _quiet_boxes,
)
from PySide6.QtWidgets import QApplication, QDialog

from file_toolbox.core.document_ai import SETTINGS_KEY
from file_toolbox.core.document_batch.ai_fields import accepted_map

TEXT = "甲项目采购合同\n项目：甲项目\n文件编号：REF-123\n版本：V1\n甲方：某某公司\n2023年5月10日\n"
OTHER = "乙项目服务协议\n项目：乙项目\n文件编号：REF-222\n"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def quiet_boxes(monkeypatch):
    return _quiet_boxes(monkeypatch)


class _Server:
    def __init__(self):
        self.requests: list[dict] = []
        self.on_request = None  # 收到请求后、回复前执行（模拟服务在处理期间改写文件）
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length))
                outer.requests.append(body)
                if outer.on_request is not None:
                    outer.on_request()
                payload = json.dumps(outer.reply(body), ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def reply(self, body: dict) -> dict:
        material = json.loads(body["messages"][1]["content"])
        suggestions = []
        for item in material["items"]:
            prefix = item["item_id"]

            def cited(needle, prefix=prefix):
                return next(
                    (
                        e["evidence_id"]
                        for e in material["evidence"]
                        if e["evidence_id"].startswith(prefix) and needle in e["text"]
                    ),
                    None,
                )

            number_block, contract_block = cited("编号"), cited("合同")
            number = (
                next(
                    (
                        line.partition("编号：")[2].strip()
                        for line in material["evidence"][0]["text"].splitlines()
                        if "编号：" in line
                    ),
                    "",
                )
                or "REF-123"
            )
            suggestions.append(
                {
                    "item_id": item["item_id"],
                    "evidence_ids": [b for b in (number_block, contract_block) if b],
                    "category": "合同",
                    "project": None,
                    "year": None,
                    "document_number": number,
                    "version": None,
                    "name": None,
                    "target_dir": None,
                    "pending": [],
                    "field_evidence": {
                        "category": [contract_block] if contract_block else [],
                        "project": [],
                        "year": [],
                        "document_number": [number_block] if number_block else [],
                        "version": [],
                        "name": [],
                        "target_dir": [],
                    },
                }
            )
        content = json.dumps({"suggestions": suggestions}, ensure_ascii=False)
        message = {"finish_reason": "stop", "message": {"content": content}}
        return {"choices": [message]}

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class FakePreview:
    """可控的发送预览替身：记录展示文本，按预设结果确认或取消。"""

    lines: list[list[str]] = []
    result = QDialog.DialogCode.Accepted

    def __init__(self, lines, parent=None) -> None:
        self.lines = list(lines)
        FakePreview.lines.append(self.lines)

    def exec(self):
        return FakePreview.result


def _enable(monkeypatch, tmp_path, server):
    store = {
        SETTINGS_KEY: {
            "enabled": True,
            "endpoint": server.url,
            "model": "fake-model",
            "allow_plain_http": True,
            "timeout_seconds": 5.0,
        }
    }
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.document_batch_tab.settings.get",
        lambda key, default=None: store.get(key, default),
    )


def _write(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "甲项目_2023_REF-123_V1.txt").write_text(TEXT, encoding="utf-8")
    (source / "乙项目_2024_REF-222_V2.txt").write_text(OTHER, encoding="utf-8")
    return source


def _rows(tab):
    return [tab.ai_table.item(row, 0).text() for row in range(tab.ai_table.rowCount())]


def _settle_ai(app, tab, done) -> None:
    """范围 → 预览 → 发送是两段线程，中间靠零定时器衔接：等到条件满足且页面空闲。"""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if tab._worker is not None:
            assert tab._worker.wait(20_000), "worker 未在 20s 内结束"
        for _ in range(5):
            app.processEvents()
        if done() and tab._worker is None and not tab._task.busy:
            return
        time.sleep(0.01)
    raise AssertionError(f"AI 流程未在时限内完成：{tab.lbl_status.text()}")


def _status(tab, label):
    row = _rows(tab).index(label)
    return tab.ai_table.item(row, 3).text()


def _table_text(app, tab, name: str, column: int) -> str:
    """材料表分批经零定时器渲染：等渲染完后读某行的单元格。"""
    for _ in range(500):
        app.processEvents()
        if tab._row_data is None and tab.table.rowCount():
            break
        time.sleep(0.005)
    for row in range(tab.table.rowCount()):
        if tab.table.item(row, 0).text() == name:
            return tab.table.item(row, column).text()
    raise AssertionError(f"表格里没有 {name}")


def test_no_ai_entry_until_service_enabled(app, tmp_path, monkeypatch, quiet_boxes):
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.document_batch_tab.settings.get", lambda key, default=None: None
    )
    _write(tmp_path)
    tab = make_tab(monkeypatch, tmp_path)
    scan(app, tab)
    assert tab.btn_ai is None and tab._ai_panel is None
    assert tab.findChild(type(tab.btn_scan), "btn_ai") is None
    # 设置里未启用（enabled=False）同样不出现
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.document_batch_tab.settings.get",
        lambda key, default=None: {SETTINGS_KEY: {"enabled": False}}.get(key, default),
    )
    tab._sync_actions()
    assert tab.btn_ai is None


def test_request_needs_explicit_selection_then_preview_then_send(
    app, tmp_path, monkeypatch, quiet_boxes
):
    server = _Server()
    FakePreview.lines = []
    FakePreview.result = QDialog.DialogCode.Accepted
    monkeypatch.setattr("file_toolbox.gui.dialogs.document_batch_tab.AiPreview", FakePreview)
    _enable(monkeypatch, tmp_path, server)
    _write(tmp_path)
    try:
        tab = make_tab(monkeypatch, tmp_path)
        assert tab.btn_ai is not None and not tab.btn_ai.isEnabled()  # 未扫描前只灰显
        assert tab._ai_panel is not None and tab._suggestions is None
        tab.edt_default.setText("合同")  # 已有分类，模型建议的分类才能被核实
        scan(app, tab)
        assert tab.btn_ai is not None and tab._ai_panel is not None and tab.btn_ai.isEnabled()
        tab.table.selectRow(row_of(tab, "乙项目_2024_REF-222_V2.txt"))
        tab.table.clearSelection()
        tab.btn_ai.click()
        app.processEvents()
        assert quiet_boxes[-1].endswith("请先在列表中显式选中要请求建议的文件")
        assert tab._worker is None and not server.requests
        # 只选中甲：预览展示实际采样范围与完整内容，确认后才发送一次
        tab.table.clearSelection()
        tab.table.selectRow(row_of(tab, "甲项目_2023_REF-123_V1.txt"))
        tab.btn_ai.click()
        _settle_ai(app, tab, lambda: tab._suggestions is not None)
        assert len(FakePreview.lines) == 1
        shown = FakePreview.lines[0]
        assert any("标题" in line for line in shown) and any("REF-123" in line for line in shown)
        assert len(server.requests) == 1
        body = server.requests[0]
        material = json.loads(body["messages"][1]["content"])
        assert [item["fields"]["relative_path"] for item in material["items"]] == [
            "甲项目_2023_REF-123_V1.txt"
        ]
        assert "AI 建议已返回" in tab.lbl_status.text()
        assert _rows(tab) == ["分类", "项目", "年度", "文件编号", "版本", "名称", "目标相对目录"]
        assert _status(tab, "文件编号") == "可采纳"
        assert _status(tab, "分类") == "可采纳"
        assert _status(tab, "项目") == "未给出"
        # 证据原文随所选行显示
        tab.ai_table.selectRow(3)
        app.processEvents()
        assert (
            "REF-123" in tab.ai_evidence.toPlainText() and "证据" in tab.ai_evidence.toPlainText()
        )
        # 采纳前决定里没有 AI 字段；采纳分类后写入 ai_fields，表格分类列显示它，预览失效
        assert tab._decisions.ai_fields == ()
        tab.ai_table.selectRow(0)
        tab.btn_ai_adopt.click()
        adopted = accepted_map(tab._decisions.ai_fields, tab._ai_source)
        assert adopted["category"].value == "合同" and adopted["category"].model == "fake-model"
        assert (
            _status(tab, "分类").startswith("已采纳")
            and "已采纳 AI 分类：合同" in tab.detail.toPlainText()
        )
        assert tab._plan is None
        # 编辑并采纳编号（改值后标记为编辑）
        tab.ai_table.selectRow(3)
        monkeypatch.setattr(
            "file_toolbox.gui.dialogs.document_batch_tab.QInputDialog.getText",
            lambda *a, **k: ("REF-123-改", True),
        )
        tab.btn_ai_edit.click()
        assert accepted_map(tab._decisions.ai_fields, tab._ai_source)["document_number"].edited
        assert _status(tab, "文件编号") == "已采纳（编辑）"
        # 表格分类列与详情以人工分类为准，同时显示已采纳的 AI 编号
        assert "已采纳 AI 文件编号：REF-123-改[编辑]" in tab.detail.toPlainText()
        # 人工分类属于分类上下文：一变旧建议整份作废，不能再按修改前的状态采纳；
        # 已采纳的值仍是决定，表格与详情以人工分类为准
        tab.edt_category.setText("协议")
        tab.btn_category.click()
        assert tab._suggestions is None and tab._ai_scope is None and tab._ai_context is None
        assert "旧 AI 建议已作废" in tab.lbl_status.text()
        assert _status(tab, "分类") == "已采纳（人工分类优先）"
        assert accepted_map(tab._decisions.ai_fields, tab._ai_source)["category"].value == "合同"
        tab.ai_table.selectRow(1)
        tab.btn_ai_adopt.click()
        assert quiet_boxes[-1].endswith("当前文件还没有 AI 建议")
        # 建议作废后已采纳值仍可单独撤销；人工分类不受影响，编辑过的值不撤销
        tab.ai_table.selectRow(0)
        tab.btn_ai_reject.click()
        assert "category" not in accepted_map(tab._decisions.ai_fields, tab._ai_source)
        assert tab._manual_categories[tab._ai_source] == "协议"
        assert _status(tab, "分类") == "尚未请求建议"
        # 表格分类列仍以人工分类为准
        assert _table_text(app, tab, "甲项目_2023_REF-123_V1.txt", 4) == "协议"
        tab.ai_table.selectRow(3)
        tab.btn_ai_reject.click()
        assert accepted_map(tab._decisions.ai_fields, tab._ai_source)["document_number"].edited
        assert quiet_boxes[-1].endswith("人工编辑过的采纳值不会被拒绝撤销")
        # 缺省分类变化同样作废建议：重新请求后再改缺省分类
        tab.btn_ai.click()
        _settle_ai(app, tab, lambda: tab._suggestions is not None)
        assert len(server.requests) == 2
        tab.edt_default.setText("协议类")
        assert tab._suggestions is None and tab._ai_context is None
        assert "旧 AI 建议已作废" in tab.lbl_status.text()
        # 导出预览可重新生成（组仍待定所以跳过，但不再是“预览失效”）
        tab.btn_preview.click()
        settle(app, tab)
        assert (
            tab._plan is not None
            and "甲项目_2023_REF-123_V1.txt → skip" in tab.plan_view.toPlainText()
        )
    finally:
        server.close()


def test_suggestions_are_discarded_when_a_file_changes_during_request(
    app, tmp_path, monkeypatch, quiet_boxes
):
    """服务在处理期间改写了文件：返回的建议整份作废并提示重扫，不能按旧状态显示“可采纳”。"""
    server = _Server()
    FakePreview.lines = []
    FakePreview.result = QDialog.DialogCode.Accepted
    monkeypatch.setattr("file_toolbox.gui.dialogs.document_batch_tab.AiPreview", FakePreview)
    _enable(monkeypatch, tmp_path, server)
    source = _write(tmp_path)
    target = source / "甲项目_2023_REF-123_V1.txt"
    server.on_request = lambda: target.write_text(TEXT + "\n（服务改写）", encoding="utf-8")
    try:
        tab = make_tab(monkeypatch, tmp_path)
        tab.edt_default.setText("合同")
        scan(app, tab)
        tab.table.selectRow(row_of(tab, "甲项目_2023_REF-123_V1.txt"))
        tab.btn_ai.click()
        _settle_ai(app, tab, lambda: "重新扫描" in tab.lbl_status.text())
        assert len(server.requests) == 1 and len(FakePreview.lines) == 1
        assert tab._suggestions is None and tab._ai_scope is None and tab._ai_context is None
        assert "在请求期间已变化" in tab.lbl_status.text()
        assert quiet_boxes and "重新扫描" in quiet_boxes[-1]
        assert _status(tab, "文件编号") == "尚未请求建议"
        assert tab._decisions is None or tab._decisions.ai_fields == ()
    finally:
        server.close()


def test_cancelled_preview_sends_nothing(app, tmp_path, monkeypatch, quiet_boxes):
    server = _Server()
    FakePreview.lines = []
    FakePreview.result = QDialog.DialogCode.Rejected
    monkeypatch.setattr("file_toolbox.gui.dialogs.document_batch_tab.AiPreview", FakePreview)
    _enable(monkeypatch, tmp_path, server)
    _write(tmp_path)
    try:
        tab = make_tab(monkeypatch, tmp_path)
        scan(app, tab)
        tab.table.selectRow(row_of(tab, "甲项目_2023_REF-123_V1.txt"))
        tab.btn_ai.click()
        settle(app, tab)
        assert len(FakePreview.lines) == 1 and not server.requests
        assert "已取消发送" in tab.lbl_status.text() and tab._ai_scope is None
        assert _status(tab, "文件编号") == "尚未请求建议"
    finally:
        server.close()


def test_empty_mode_only_requests_missing_fields_per_file(app, tmp_path, monkeypatch, quiet_boxes):
    server = _Server()
    FakePreview.lines = []
    FakePreview.result = QDialog.DialogCode.Rejected
    monkeypatch.setattr("file_toolbox.gui.dialogs.document_batch_tab.AiPreview", FakePreview)
    _enable(monkeypatch, tmp_path, server)
    _write(tmp_path)
    try:
        tab = make_tab(monkeypatch, tmp_path)
        tab.edt_field.setText("category")
        scan(app, tab)
        tab.cmb_ai_mode.setCurrentIndex(1)  # 仅补空字段
        tab.table.selectRow(row_of(tab, "甲项目_2023_REF-123_V1.txt"))
        tab.btn_ai.click()
        settle(app, tab)
        material = json.loads(json.loads(FakePreview.lines[0][-1])["messages"][1]["content"])
        requested = material["items"][0]["fields"]["requested_fields"].split(",")
        assert "category" in requested and requested, requested
        assert not server.requests
    finally:
        server.close()
