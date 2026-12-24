"""桌面端发票待核对交接:解析后表格区分待核对,导出前提示,导出后仍可见。"""

import pytest

pytest.importorskip("PySide6.QtWidgets")

from contextlib import closing  # noqa: E402

from gui_model_helpers import cell, color, wait_page  # noqa: E402
from openpyxl import load_workbook  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402
from test_invoice_conflicts import _batch, _inv  # noqa: E402

from file_toolbox.common.history import JsonHistoryStore  # noqa: E402
from file_toolbox.core.invoice.types import FailedFile, ParseResult  # noqa: E402
from file_toolbox.gui.controllers.invoice_controller import InvoiceController  # noqa: E402
from file_toolbox.gui.dialogs.invoice_tab import InvoiceTab  # noqa: E402


@pytest.fixture
def tab(app, tmp_path, monkeypatch):
    # InvoiceTab 构造时创建历史存储并交给服务，必须先切换目录。
    monkeypatch.chdir(tmp_path)
    return InvoiceTab()


def _capture(monkeypatch, name):
    calls = []
    monkeypatch.setattr(
        QMessageBox, name, lambda *a, **k: calls.append(a[1:]) or QMessageBox.StandardButton.Ok
    )
    return calls


# ---------------------------------------------------------------------------
# 控制器:状态串与待核对提示
# ---------------------------------------------------------------------------


def test_status_only_adds_pending_when_present():
    controller = InvoiceController()
    assert controller.format_status(12, 3, 2, 1) == "可导出 12 | 重复标记 3 | 去重移除 2 | 失败 1"
    assert controller.format_status(1, 0, 0, 0, pending=3) == (
        "可导出 1 | 重复标记 0 | 去重移除 0 | 待核对 3 | 失败 0"
    )


def test_pending_notice_lists_number_source_and_reason():
    pending = [_inv("123", source="a.xml"), _inv("", "pdf", "b.pdf")]
    notice = InvoiceController().pending_notice(pending)
    assert notice.splitlines()[0] == "2 条发票待核对，未按重复处理，请核对原件："
    assert "123 | a.xml | " in notice
    assert "无票号 | b.pdf | " in notice


# ---------------------------------------------------------------------------
# Tab:dedupe 仅冲突 → 表格、提示与导出按钮
# ---------------------------------------------------------------------------


def test_dedupe_only_conflict_lists_pending_and_blocks_export(tab, tmp_path, monkeypatch):
    tab._file_model.replace_paths(_batch(tmp_path))
    tab.ui.cmb_dedupe.setCurrentIndex(1)
    warnings = _capture(monkeypatch, "warning")
    tab._parse()
    wait_page(tab)

    assert tab._result is not None and tab._result.invoices == []
    assert len(tab._result.pending) == 3
    assert tab.ui.lbl_status.text() == "可导出 0 | 重复标记 0 | 去重移除 0 | 待核对 3 | 失败 0"
    assert tab.ui.btn_export.isEnabled() is False
    assert tab.ui.table.model().rowCount() == 3
    assert [cell(tab.ui.table, r, 8) for r in range(3)] == ["待核对"] * 3
    assert [cell(tab.ui.table, r, 6) for r in range(3)] == ["甲.xml", "甲-转发.xml", "乙.xml"]
    assert {color(tab.ui.table, r, 0) for r in range(3)} == {"#fce4d6"}
    assert len(warnings) == 1 and warnings[0][0] == "待核对"
    assert "乙.xml" in warnings[0][1] and "价税合计" in warnings[0][1]
    assert not list(tmp_path.glob("*.xlsx"))  # 写入前无业务写入


# ---------------------------------------------------------------------------
# Tab:mark → 明确重复标黄,冲突行浅橙,导出提醒
# ---------------------------------------------------------------------------


def test_mark_tab_separates_duplicates_from_pending_and_export_warns(tab, tmp_path, monkeypatch):
    clear = _batch(tmp_path / "clear", number="99990000000000000003", totals=("1130.00",) * 3)
    conflict = _batch(tmp_path / "conflict")
    tab._file_model.replace_paths([*clear, *conflict])
    tab.ui.cmb_dedupe.setCurrentIndex(2)
    _capture(monkeypatch, "warning")
    tab._parse()
    wait_page(tab)

    assert tab.ui.lbl_status.text() == "可导出 6 | 重复标记 2 | 去重移除 0 | 待核对 3 | 失败 0"
    assert tab.ui.btn_export.isEnabled() is True
    statuses = [cell(tab.ui.table, r, 8) for r in range(6)]
    assert statuses == ["", "重复", "重复", "待核对", "待核对", "待核对"]
    assert {color(tab.ui.table, r, 0) for r in (1, 2)} == {"#fff2cc"}
    assert {color(tab.ui.table, r, 0) for r in (3, 4, 5)} == {"#fce4d6"}

    tab.ui.edit_outdir.setText(str(tmp_path / "out"))
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: pytest.fail(str(a[2])))
    infos = _capture(monkeypatch, "information")
    tab._export()
    assert len(infos) == 1 and infos[0][0] == "导出提醒"
    assert "另有 3 条待核对" in infos[0][1]
    records = JsonHistoryStore().get_records("invoice")
    assert len(records) == 1
    assert records[0]["data"]["outputs"] == [str(tmp_path / "out" / "发票结果.xlsx")]
    with closing(load_workbook(tmp_path / "out" / "发票结果.xlsx")) as book:
        assert book.sheetnames == ["发票汇总", "明细清单", "待核对"]
        assert len(list(book["待核对"].values)) == 4


def test_populate_table_renders_pending_from_direct_result(tab):
    """直接构造 ParseResult(不经 worker)也能渲染待核对行,不重复计入汇总行。"""
    kept = _inv("1", source="c.xml")
    pending = _inv("2", source="b.xml", amount_with_tax="9.00", review_reason="价税合计不一致")
    tab._result = ParseResult(invoices=[kept, pending], pending=[pending])
    tab._populate_table()
    assert tab.ui.table.model().rowCount() == 2
    assert [cell(tab.ui.table, r, 8) for r in range(2)] == ["", "待核对"]
    assert color(tab.ui.table, 1, 0) == "#fce4d6" and color(tab.ui.table, 0, 0) == ""


def test_long_notice_stays_short_and_details_remain_available_in_table(tab):
    group = [_inv("001", source=f"{n}.xml", review_reason="价税合计不一致") for n in range(500)]
    notice = InvoiceController().pending_notice(group)
    assert "500" in notice and "核对说明" in notice and len(notice.splitlines()) < 10
    tab._result = ParseResult(invoices=[], pending=group, failed=[FailedFile("坏件.xml", "不完整")])
    tab._populate_table()
    assert cell(tab.ui.table, 499, 6) == "499.xml"
    assert cell(tab.ui.table, 499, 9) == "价税合计不一致"
    assert cell(tab.ui.table, 500, 6) == "坏件.xml"
    assert cell(tab.ui.table, 500, 9) == "不完整"
