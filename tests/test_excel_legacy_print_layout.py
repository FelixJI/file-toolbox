"""用真实 Excel 验证 BIFF8 工作簿替换；设置 FILE_TOOLBOX_REAL_EXCEL=1 后运行。"""

import os
import re
import sys
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from file_toolbox.common.office_session import (
    ComSession,
    dispose_office_app,
    init_isolated_office_app,
    office_document,
)
from file_toolbox.core.batch_replace.handlers import excel_handler
from file_toolbox.core.batch_replace.handlers.excel_handler import _legacy_layout_may_match
from file_toolbox.core.batch_replace.service import ContentReplaceService


def _excel_save_as(source, target, file_format):
    with ComSession():
        app = init_isolated_office_app("Excel.Application")
        try:
            with office_document(app, "Workbooks", source, ReadOnly=True) as book:
                book.SaveAs(str(target), FileFormat=file_format)
            del book
        finally:
            dispose_office_app(app, "Excel.Application", raise_on_error=True)
            del app


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("FILE_TOOLBOX_REAL_EXCEL") != "1",
    reason="需要显式启用本机 Microsoft Excel 真机验证",
)
@pytest.mark.parametrize("upgrade", [False, True], ids=["xls", "xlsx"])
@pytest.mark.parametrize("ordinary_match", [False, True], ids=["body", "ordinary-header"])
def test_legacy_replace_preserves_print_layout(tmp_path, monkeypatch, upgrade, ordinary_match):
    if ordinary_match:
        # 真正改写普通页眉需要可用的打印队列，仅为本测试拥有的实例设置。
        printer = os.environ.get("FILE_TOOLBOX_EXCEL_TEST_PRINTER")
        if not printer:
            pytest.skip("需要提供可用的 Excel ActivePrinter，以验证普通页眉写入")

        def app_with_printer(prog_id):
            app = init_isolated_office_app(prog_id)
            try:
                scratch = app.Workbooks.Add()
                try:
                    app.ActivePrinter = printer
                finally:
                    scratch.Close(False)
                return app
            except Exception:
                dispose_office_app(app, prog_id, raise_on_error=True)
                raise

        monkeypatch.setattr(excel_handler, "init_office_app", app_with_printer)

    monkeypatch.chdir(tmp_path)
    seed = tmp_path / "seed.xlsx"
    legacy = tmp_path / "report.xls"
    book = Workbook()
    sheet = book.active
    sheet.title = '报表 "北区"'
    book.active = book.create_sheet("目录")
    sheet.sheet_state = "hidden"
    sheet["A1"] = "old body"
    sheet.HeaderFooter.differentFirst = True
    sheet.HeaderFooter.differentOddEven = True
    fields = ("oddHeader", "oddFooter", "firstHeader", "firstFooter", "evenHeader", "evenFooter")
    for field in fields:
        for side in ("left", "center", "right"):
            prefix = "" if field.startswith("odd") else "old "
            getattr(getattr(sheet, field), side).text = f"{prefix}{field}-{side} &P/&N"
    if ordinary_match:
        sheet.oddHeader.left.text = "old ordinary header"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_margins.left = 0.5
    sheet.print_area = "A1:C60"
    book.save(seed)
    book.close()
    _excel_save_as(seed, legacy, 56)

    service = ContentReplaceService()
    operations = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]
    if upgrade:
        operations = [{"type": "regex_replace", "params": {"pattern": r"^old\b", "replace": "new"}}]
    success, count, errors = service.execute_replace([legacy], operations, keep_new_format=upgrade)
    assert errors == []
    assert (success, count) == (1, 1)

    result = legacy.with_suffix(".xlsx") if upgrade else legacy
    inspected = tmp_path / "reopened.xlsx"
    _excel_save_as(result, inspected, 51)
    with ZipFile(inspected) as archive:
        page = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    # Excel 改写普通页眉后可按 C/R/L 保存；按完整字段核对，允许原生分段调序。
    for field in fields:
        parts = []
        for side, code in (("left", "&L"), ("center", "&C"), ("right", "&R")):
            prefix = "" if field.startswith("odd") else "old "
            expected = f"{prefix}{field}-{side} &P/&N"
            if ordinary_match and (field, side) == ("oddHeader", "left"):
                expected = "new ordinary header"
            parts.append(code + expected)
        assert page.findtext(f"{{*}}headerFooter/{{*}}{field}") in {
            "".join(order) for order in permutations(parts)
        }
    reopened = load_workbook(inspected)
    try:
        assert reopened.active.title == "目录"
        sheet = reopened['报表 "北区"']
        assert sheet.sheet_state == "hidden"
        assert sheet["A1"].value == "new body"
        assert sheet.HeaderFooter.differentFirst and sheet.HeaderFooter.differentOddEven
        assert sheet.page_setup.orientation == "landscape"
        assert str(sheet.page_setup.paperSize) == str(sheet.PAPERSIZE_A4)
        assert sheet.page_margins.left == pytest.approx(0.5, abs=0.001)
        assert "$A$1:$C$60" in sheet.print_area
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("layout", "pattern", "expected"),
    [
        ("&Lordinary&Rpage &P", r"^ordinary$", True),
        ('&C&"A&LFont,Bold"literal &&R', r"A&LFont.*&&R$", True),
        ("&Lleft&Ccenter", r"leftcenter", False),
        ("", "^$", False),
        (-2146826246, "absent", True),
        ("x" * 255, "absent", True),
        ("📄" * 127 + "x", "absent", True),
        (RuntimeError("XLM unavailable"), "absent", True),
    ],
)
def test_legacy_header_probe_checks_individual_fields_and_falls_back(layout, pattern, expected):
    macro = Mock(side_effect=["", layout])
    sheet = SimpleNamespace(
        Parent=SimpleNamespace(Name="report.xls"),
        Name='Hidden "Plan"',
        Application=SimpleNamespace(ExecuteExcel4Macro=macro),
    )
    assert _legacy_layout_may_match(sheet, re.compile(pattern)) is expected
    assert [call.args[0] for call in macro.call_args_list] == [
        'GET.DOCUMENT(54,"[report.xls]Hidden ""Plan""")',
        'GET.DOCUMENT(55,"[report.xls]Hidden ""Plan""")',
    ]


def test_legacy_body_replace_does_not_call_the_printer_dependent_header_path(monkeypatch):
    handler = excel_handler.ExcelHandler()
    sheet = Mock()
    sheet.Application.ExecuteExcel4Macro.return_value = "&Cprint label"
    sheet.UsedRange.Find.return_value = None
    monkeypatch.setattr(
        handler, "_replace_headers_footers", lambda *_: pytest.fail("意外访问 PageSetup")
    )
    handler._execute_operation(
        SimpleNamespace(Worksheets=[sheet]),
        {"type": "simple_replace", "params": {"find": "body", "replace": "new"}},
        legacy=True,
    )
    sheet.Cells.Replace.assert_called_once()
