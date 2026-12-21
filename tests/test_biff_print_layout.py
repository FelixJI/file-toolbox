"""BIFF8 变长编辑仅移动打印字段和依赖位置的索引，其他记录保持不透明。"""

import io
import struct
import sys

import pytest

from file_toolbox.core.batch_replace import staged_write
from file_toolbox.core.batch_replace.handlers import biff_print_layout as biff
from file_toolbox.core.batch_replace.handlers import legacy_print_save


def _record(kind, payload=b""):
    return struct.pack("<HH", kind, len(payload)) + payload


def _text(value):
    encoded = value.encode("utf-16-le")
    return struct.pack("<HB", len(encoded) // 2, 1) + encoded


def _directory(start, name):
    return _record(0x85, struct.pack("<IBBBB", start, 0, 0, len(name), 0) + name.encode())


def _sheet(start, name):
    bof = _record(0x0809, struct.pack("<HH", 0x600, 0x10))
    header = _record(0x14, _text("&Cbefore"))
    footer = _record(0x15, _text("&Rbefore"))
    settings = _record(0x4D, b"original-printer-" + name.encode())
    default_width = _record(0x55, b"\x08\0")
    dimensions = _record(0x200, bytes(14))
    dbcell = _record(0xD7, bytes(4))
    offset = start + len(bof) + 24 + len(header + footer + settings)
    index = _record(
        0x20B, struct.pack("<5I", 0, 0, 32, offset, offset + len(default_width + dimensions))
    )
    custom_view = _record(0x1AA, b"view") + header + footer + _record(0x1AB)
    return (
        bof
        + index
        + header
        + footer
        + settings
        + default_width
        + dimensions
        + dbcell
        + custom_view
        + _record(0x0A)
    )


def _workbook():
    global_bof = _record(0x809, struct.pack("<HH", 0x600, 5))
    eof = _record(0x0A)
    first = len(global_bof + _directory(0, "One") + _directory(0, "Two") + eof)
    one = _sheet(first, "One")
    second = first + len(one)
    return (
        global_bof
        + _directory(first, "One")
        + _directory(second, "Two")
        + eof
        + one
        + _sheet(second, "Two")
    )


def test_resize_preserves_custom_views_printer_data_and_later_sheet_indices():
    original = _workbook()
    changes = {
        "One": [
            lambda s: s.replace("before", "middle"),
            lambda s: s.replace("middle", "中文📄" * 12),
        ],
        "Two": [lambda s: s.replace("before", "x")],
    }
    patched = io.BytesIO()
    length = biff._write_patches(original, biff._layout_patches(original, changes), patched.write)
    result = patched.getvalue()
    assert len(result) == length
    assert result.count(_text("&Cbefore")) == result.count(_text("&Rbefore")) == 2
    for name in ("One", "Two"):
        directory = result.index(name.encode()) - 8
        sheet = struct.unpack_from("<I", result, directory)[0]
        assert result[sheet : sheet + 2] == b"\x09\x08"
        index = sheet + 8
        width, dbcell = struct.unpack_from("<II", result, index + 16)
        assert result[width : width + 2] == b"\x55\x00"
        assert result[dbcell : dbcell + 2] == b"\xd7\x00"
        assert _record(0x4D, b"original-printer-" + name.encode()) in result
    assert _text("&C" + "中文📄" * 12) in result


def test_invalid_index_is_rejected_before_any_stream_write():
    data = bytearray(_workbook())
    index = data.index(b"\x0b\x02\x14\x00")
    struct.pack_into("<I", data, index + 20, len(data) - 1)
    with pytest.raises(ValueError, match="位置|记录"):
        biff._layout_patches(bytes(data), {"One": [str.upper]})


def test_macro_sheet_blocks_automatic_reopen_for_upgrade():
    data = bytearray(_workbook())
    data[data.index(b"Two") - 3] = 1  # BoundSheet8.dt
    with pytest.raises(ValueError, match="Excel 4.0 宏表"):
        biff._layout_patches(bytes(data), {"One": [str.upper]}, reopening=True)


def test_header_limit_uses_utf16_and_rejects_cross_section_changes():
    payload = _text("&Lold")
    with pytest.raises(ValueError, match="LeftHeader"):
        biff._edit_layout(payload, [lambda _: "📄" * 127], "Header")
    with pytest.raises(ValueError, match="LeftHeader"):
        biff._edit_layout(payload, [lambda _: "&Rother"], "Header")
    assert biff._edit_layout(payload, [lambda _: ""], "Header") == b""


def test_large_snapshot_is_bounded_and_rejects_short_input():
    data = b"z" * (biff._CHUNK + 20)
    with biff._snapshot(io.BytesIO(data).read, len(data)) as snapshot:
        assert snapshot[:] == data
    with (
        pytest.raises(OSError, match="完整读取"),
        biff._snapshot(io.BytesIO(data).read, len(data) + 1),
    ):
        pytest.fail("短读不能产生快照")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 原生文件替换")
def test_publish_keeps_destination_name_and_original_named_stream(tmp_path):
    from pathlib import Path

    target, staged = tmp_path / "report.xls", tmp_path / "edited.xls"
    target.write_bytes(b"old")
    staged.write_bytes(b"new")
    metadata = Path(str(target) + ":source-info")
    metadata.write_bytes(b"keep")
    staged_write.publish(target, staged, target, target.stat())
    assert target.read_bytes() == b"new"
    assert metadata.read_bytes() == b"keep"
    assert not staged.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 原生复合文档存储")
def test_native_workbook_stream_grows_and_shrinks_without_touching_sibling_stream(tmp_path):
    import pythoncom
    from win32com.storagecon import STGM_CREATE, STGM_READ, STGM_READWRITE, STGM_SHARE_EXCLUSIVE

    from file_toolbox.common.office_session import ComSession

    path = tmp_path / "layout.xls"
    data = _workbook()
    # 刚好处于 OLE 4096 字节分界以下，让增大和缩短分别跨越一次分界。
    initial_size = 4090
    padding = bytes(initial_size - len(data))
    write_mode = STGM_READWRITE | STGM_SHARE_EXCLUSIVE | STGM_CREATE
    read_mode = STGM_READ | STGM_SHARE_EXCLUSIVE
    opaque = b"unrelated compound-file data"

    def seed():
        storage = pythoncom.StgCreateDocfile(str(path), write_mode)
        for name, content in (("Workbook", data + padding), ("ExtraData", opaque)):
            stream = storage.CreateStream(name, write_mode)
            stream.Write(content)
            stream.Commit(0)
        storage.Commit(0)

    def read_stream(name):
        storage = pythoncom.StgOpenStorage(str(path), None, read_mode)
        stream = storage.OpenStream(name, None, read_mode)
        size = stream.Seek(0, 2)
        stream.Seek(0, 0)
        return stream.Read(size)

    with ComSession():
        seed()
        for replacement in ("报表📄" * 30, "短"):
            biff.patch_print_layout(path, {"One": [lambda _, value=replacement: value]})
            result = read_stream("Workbook")
            growth_per_field = len(_text(replacement)) - len(_text("before"))
            assert len(result) == initial_size + 2 * growth_per_field
            assert _text("&C" + replacement) in result and _text("&R" + replacement) in result
            assert result.count(_text("&Cbefore")) == result.count(_text("&Rbefore")) == 3
            assert result.endswith(padding)
            assert read_stream("ExtraData") == opaque


@pytest.mark.parametrize("occupied", [False, True])
def test_partial_native_replace_restores_original_or_retains_recovery(
    tmp_path, monkeypatch, occupied
):
    target, staged = tmp_path / "report.xls", tmp_path / "stage.xls"
    target.write_bytes(b"old")
    staged.write_bytes(b"edited")
    recovery = []

    def partial_replace(source, replacement, backup):
        source.rename(backup)
        recovery.append(backup)
        if occupied:
            target.write_bytes(b"concurrent file")
        raise OSError("1177")

    monkeypatch.setattr(staged_write, "_replace_file", partial_replace)
    with pytest.raises(OSError, match="1177"):
        staged_write.publish(target, staged, target, target.stat())
    if occupied:
        assert target.read_bytes() == b"concurrent file"
        assert recovery[0].read_bytes() == b"old"
    else:
        assert target.read_bytes() == b"old"
        assert not recovery[0].parent.exists()


def test_changed_source_is_preserved_before_publication(tmp_path, monkeypatch):
    from types import SimpleNamespace

    source = tmp_path / "report.xls"
    source.write_bytes(b"old")
    book = SimpleNamespace(
        ReadOnly=False,
        MultiUserEditing=False,
        HasPassword=False,
        WriteReserved=False,
        SaveCopyAs=lambda _: None,
    )
    monkeypatch.setattr(legacy_print_save, "patch_print_layout", lambda *args, **kwargs: None)
    with pytest.raises(OSError, match="原工作簿发生变化"):
        legacy_print_save.save_with_print_layout(
            None,
            book,
            source,
            None,
            {"Sheet": [str.upper]},
            lambda: source.write_bytes(b"concurrent contents"),
            lambda: None,
            source.stat(),
        )
    assert source.read_bytes() == b"concurrent contents"
    assert list(tmp_path.iterdir()) == [source]


def test_cleanup_warning_after_publication_keeps_committed_result(tmp_path, monkeypatch, caplog):
    from pathlib import Path

    source, staged = tmp_path / "report.xls", tmp_path / "stage.xls"
    source.write_bytes(b"original")
    staged.write_bytes(b"edited")

    def replace(held, edited, backup):
        held.rename(backup)
        edited.rename(held)

    unlink = Path.unlink

    def deny_backup(path, **kwargs):
        if path.name == "original.xls":
            raise PermissionError("busy")
        unlink(path, **kwargs)

    monkeypatch.setattr(staged_write, "_replace_file", replace)
    monkeypatch.setattr(Path, "unlink", deny_backup)
    staged_write.publish(source, staged, source, source.stat())
    assert source.read_bytes() == b"edited"
    backup = next(tmp_path.glob(".ft-original-*/original.xls"))
    assert backup.read_bytes() == b"original"
    assert str(backup) in caplog.text


def test_upgrading_keeps_file_created_at_source_during_publication(tmp_path, monkeypatch):
    old, staged, target = (tmp_path / f for f in ("source.xls", "stage.xlsx", "source.xlsx"))
    old.write_bytes(b"original")
    staged.write_bytes(b"upgraded")

    def replace(held, edited, backup):
        held.rename(backup)
        edited.rename(held)
        old.write_bytes(b"new source from another writer")

    monkeypatch.setattr(staged_write, "_replace_file", replace)
    staged_write.publish(old, staged, target, old.stat())
    assert old.read_bytes() == b"new source from another writer"
    assert target.read_bytes() == b"upgraded"
    assert set(tmp_path.iterdir()) == {old, target}
