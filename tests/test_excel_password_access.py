"""Excel 动态 COM 在缺少密码参数时会弹出隐藏窗口。普通 CI 核对调用边界。"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from file_toolbox.core.batch_replace import file_converter
from file_toolbox.core.batch_replace.handlers import excel_handler
from file_toolbox.core.batch_replace.service import ContentReplaceService

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Excel COM 参数契约")


@pytest.fixture
def excel(monkeypatch, tmp_path):
    import pythoncom

    app = MagicMock()
    app.Workbooks.Count = 0
    book = MagicMock()
    book.Worksheets = [MagicMock()]
    book.Worksheets[0].UsedRange.Value = "old"
    opened = []

    def open_workbook(
        filename, links, read_only, text_format, password, write_password, ignore_rec
    ):
        # 位置与空值类型由 Windows 桌面 Excel 的动态 IDispatch 对照确认。
        assert links is pythoncom.Empty and text_format is pythoncom.Empty
        assert password == write_password == "" and ignore_rec is True
        name = Path(filename).stem
        opened.append((name, read_only))
        if name == "encrypted" or (name == "write-reserved" and not read_only):
            raise RuntimeError("Excel 1004: 密码不正确")
        return book

    app.Workbooks.Open.side_effect = open_workbook
    monkeypatch.setattr(excel_handler, "init_office_app", lambda _: app)
    monkeypatch.setattr(file_converter, "init_office_app", lambda _: app)
    service = ContentReplaceService()
    paths = [tmp_path / (name + ".xls") for name in ("encrypted", "write-reserved", "ordinary")]
    for path in paths:
        path.touch()
    try:
        yield service, paths, opened, book
    finally:
        service.close(strict=True)


_OPERATIONS = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]


def test_preview_reads_write_reserved_source_without_making_an_editable_copy(excel, monkeypatch):
    service, paths, opened, book = excel
    monkeypatch.setattr(
        service.converter, "auto_convert_if_needed", lambda *_: pytest.fail("预览不应另存工作簿")
    )
    rows = service.preview_replace(paths, _OPERATIONS)
    assert "密码不正确" in rows[paths[0]]["status"]
    assert [rows[p]["match_count"] for p in paths] == [0, 1, 1]
    assert not any(rows[p]["needs_conversion"] for p in paths)
    assert opened == [(p.stem, True) for p in paths]
    book.SaveAs.assert_not_called()


def test_batch_keeps_protection_and_continues_with_next_file(excel, monkeypatch):
    service, paths, opened, book = excel
    monkeypatch.setattr(service._excel_handler, "_execute_operation", lambda *args, **kwargs: 1)
    success, count, errors = service.execute_replace(paths, _OPERATIONS, keep_backup=False)
    assert (success, count) == (1, 1)
    assert errors == [f"{p}: Excel 1004: 密码不正确" for p in paths[:2]]
    assert opened == [
        ("encrypted", True),
        ("write-reserved", True),
        ("write-reserved", False),
        ("ordinary", True),
        ("ordinary", False),
    ]
    book.Save.assert_called_once()


def test_explicit_conversion_preserves_write_reservation_and_existing_output(excel, tmp_path):
    service, (_, reserved, _), opened, book = excel
    output = tmp_path / "destination.xlsx"
    output.write_bytes(b"original output")
    ok, _, error = service.converter.convert_xls_to_xlsx(reserved, output)
    assert not ok and "密码不正确" in error
    assert opened == [("write-reserved", False)]
    book.SaveAs.assert_not_called()
    assert output.read_bytes() == b"original output"


@pytest.mark.skipif(
    os.environ.get("FILE_TOOLBOX_REAL_EXCEL") != "1",
    reason="需要显式启用本机 Microsoft Excel 真机验证",
)
def test_real_excel_release_exits_without_disconnected_rpc(tmp_path):
    import subprocess
    import textwrap

    from openpyxl import Workbook

    source = tmp_path / "考勤.xlsx"
    workbook = Workbook()
    workbook.active["A2"] = "张三"
    workbook.active["C2"] = "市场部"
    workbook.active["G2"] = "正常"
    workbook.save(source)
    workbook.close()

    # 原生 RPC 异常可被系统处理，单看 Python 返回码会漏报。
    probe = textwrap.dedent("""
        import sys
        from concurrent.futures import ThreadPoolExecutor
        from dataclasses import replace
        import pywintypes
        from pathlib import Path
        from file_toolbox.common.office_session import (
            ComSession, dispose_office_app, init_isolated_office_app,
        )
        from file_toolbox.core.attendance.excel import ExcelComAdapter
        from file_toolbox.core.attendance.types import CellRef, SourceLayout

        layout = SourceLayout("Sheet", CellRef(2, 1), CellRef(2, 3), CellRef(2, 7))
        with ThreadPoolExecutor(1) as pool:
            source = pool.submit(ExcelComAdapter().read_source, Path(sys.argv[1]), layout, 1)
            assert source.result().department == "市场部"
            missing = replace(layout, sheet_name="Missing")
            try:
                pool.submit(ExcelComAdapter().read_source, Path(sys.argv[1]), missing, 1).result()
            except pywintypes.com_error as error:
                assert any("Excel 操作调用栈" in note for note in error.__notes__)
            else:
                raise AssertionError("缺少工作表时应返回原始 COM 错误")
        with ComSession():
            app = init_isolated_office_app("Excel.Application")
            try:
                book = app.Workbooks.Add()
                book.Close(False)
                del book
            finally:
                dispose_office_app(app, "Excel.Application", raise_on_error=True)
                del app
    """)
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", probe, str(source)],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert b"Windows fatal exception" not in result.stderr, result.stderr


@pytest.mark.skipif(
    os.environ.get("FILE_TOOLBOX_REAL_EXCEL") != "1",
    reason="需要显式启用本机 Microsoft Excel 真机验证",
)
@pytest.mark.parametrize(("suffix", "file_format"), [(".xls", 56), (".xlsx", 51)])
def test_real_recommended_readonly_workbook_respects_requested_access(
    tmp_path, suffix, file_format
):
    from file_toolbox.common.office_session import (
        ComSession,
        dispose_office_app,
        init_isolated_office_app,
    )
    from file_toolbox.core.batch_replace.excel_workbook import open_batch_workbook

    path = tmp_path / f"recommended{suffix}"
    with ComSession():
        app = init_isolated_office_app("Excel.Application")
        try:
            book = app.Workbooks.Add()
            try:
                book.SaveAs(str(path), file_format, "", "", True, False)
            finally:
                book.Close(False)
                del book
            # Excel 只读打开 BIFF8 后 ReadOnlyRecommended 可能返回 False，
            # 用默认打开行为验证输入确实会建议只读。
            book = app.Workbooks.Open(str(path))
            try:
                assert book.ReadOnlyRecommended and book.ReadOnly
            finally:
                book.Close(False)
                del book
            for read_only in (True, False):
                book = open_batch_workbook(app, path, read_only=read_only)
                try:
                    assert book.ReadOnly is read_only
                    if not read_only:
                        assert book.ReadOnlyRecommended
                finally:
                    book.Close(False)
                    del book
        finally:
            dispose_office_app(app, "Excel.Application", raise_on_error=True)
            del app


@pytest.mark.skipif(
    os.environ.get("FILE_TOOLBOX_REAL_EXCEL") != "1",
    reason="需要显式启用本机 Microsoft Excel 真机验证",
)
@pytest.mark.parametrize(
    ("number", "find", "replacement", "expected", "count"),
    [(2024, "2024", "2025", 2025, 1), (2020, "0", "1", 2121, 2)],
)
def test_real_excel_replaces_numeric_constant_alongside_formula(
    tmp_path, monkeypatch, number, find, replacement, expected, count
):
    from openpyxl import Workbook, load_workbook

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "数字与公式.xlsx"
    book = Workbook()
    book.active["A1"] = number
    book.active["B1"] = "=1+1"
    book.save(path)
    book.close()
    rules = [{"type": "simple_replace", "params": {"find": find, "replace": replacement}}]
    service = ContentReplaceService()
    try:
        preview = service.preview_replace([path], rules)[path]
        result = service.execute_replace([path], rules, keep_backup=False)
    finally:
        service.close(strict=True)
    assert preview["match_count"] == count
    assert result == (1, count, [])
    saved = load_workbook(path)
    try:
        assert saved.active["A1"].value == expected
        assert saved.active["B1"].value == "=1+1"
    finally:
        saved.close()


@pytest.mark.skipif(
    os.environ.get("FILE_TOOLBOX_REAL_EXCEL") != "1",
    reason="需要显式启用本机 Microsoft Excel 真机验证",
)
@pytest.mark.parametrize("regex", [False, True])
def test_real_replace_preserves_displayed_text_formula(tmp_path, monkeypatch, regex):
    from openpyxl import Workbook, load_workbook

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "公式和文本.xlsx"
    book = Workbook()
    sheet = book.active
    sheet["A1"] = '="甲"'
    sheet["A2"] = "甲"
    sheet["B2"] = 42
    plain = book.create_sheet("普通文本")
    plain["A1"] = "甲甲"
    book.save(path)
    book.close()
    service = ContentReplaceService()
    rule = (
        {"type": "regex_replace", "params": {"pattern": "^甲$", "replace": "乙"}}
        if regex
        else {"type": "simple_replace", "params": {"find": "甲", "replace": "乙"}}
    )
    try:
        success, count, errors = service.execute_replace([path], [rule])
    finally:
        service.close(strict=True)
    assert not errors and success == 1 and count == (1 if regex else 3)
    saved = load_workbook(path)
    try:
        assert saved.active["A1"].value == '="甲"'
        assert saved.active["A2"].value == "乙"
        assert saved.active["B2"].value == 42
        assert saved["普通文本"]["A1"].value == ("甲甲" if regex else "乙乙")
    finally:
        saved.close()
