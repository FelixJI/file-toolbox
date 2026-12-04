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
    monkeypatch.setattr(service._excel_handler, "_execute_operation", lambda *args: 1)
    success, count, errors = service.execute_replace(paths, _OPERATIONS, keep_backup=False)
    assert (success, count) == (1, 1)
    assert errors == [f"{p.name}: Excel 1004: 密码不正确" for p in paths[:2]]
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
