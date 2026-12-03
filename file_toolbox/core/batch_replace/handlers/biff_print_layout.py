"""编辑 Excel 自己保存的 BIFF8 副本中的普通 Header/Footer，不经过打印驱动。

MS-XLS 的 PAGESETUP 位于行块之前。变长后需要更新 BoundSheet8 和 Index 的绝对
位置；Globals 中 SST 的位置和行块内部的 DBCell 相对偏移不受影响。PLS、首页、
偶数页、自定义视图及其他 OLE 流均由 Excel 保留。
"""

import re
import struct
from bisect import bisect_right
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import accumulate
from mmap import ACCESS_READ, mmap
from pathlib import Path
from tempfile import TemporaryFile
from typing import cast

type HeaderChanges = dict[str, list[Callable[[str], str]]]
type Patch = tuple[int, int, bytes]
type WorkbookBytes = bytes | mmap
_CHUNK = 1024 * 1024

_BOF, _EOF, _BOUNDSHEET, _INDEX = 0x0809, 0x000A, 0x0085, 0x020B
_HEADER, _FOOTER, _FILEPASS = 0x0014, 0x0015, 0x002F
_RECORD = struct.Struct("<HH")
_OFFSET = struct.Struct("<I")


def ordinary_sections(layout: str) -> list[str]:
    """双写 & 和字体引号中的分段符都是字段内容。默认字段是居中。"""
    sections = {"&L": "", "&C": "", "&R": ""}
    side = "&C"
    for match in re.finditer(r'&&|&"[^"]*"|&[LCR]|[^&]+|&', layout):
        token = match[0]
        if token in sections:
            side = token
        else:
            sections[side] += token
    return list(sections.values())


def _text(payload: bytes, count: int, flags: int) -> str:
    if flags not in (0, 1) or len(payload) != count * (flags + 1):
        raise ValueError("BIFF8 字符串长度或编码标志无效")
    return payload.decode("utf-16-le" if flags else "latin-1")


def _edit_layout(payload: bytes, edits: list[Callable[[str], str]], kind: str) -> bytes:
    if not payload:
        return payload
    if len(payload) < 3:
        raise ValueError("BIFF8 页眉页脚记录不完整")
    layout = _text(payload[3:], int.from_bytes(payload[:2], "little"), payload[2])
    original = ordinary_sections(layout)
    parts = original.copy()
    for edit in edits:
        for index, value in enumerate(parts):
            if value:
                parts[index] = edit(value)
        if parts == original:
            continue
        combined = "".join(
            tag + val for tag, val in zip(("&L", "&C", "&R"), parts, strict=True) if val
        )
        if len(combined.encode("utf-16-le")) > 510 or ordinary_sections(combined) != parts:
            field = next(
                name
                for name, a, b in zip(("Left", "Center", "Right"), original, parts, strict=True)
                if a != b
            )
            raise ValueError(f"{field}{kind} 替换结果超过 255 字符或含无效的 Excel 分段符")
    if parts == original:
        return payload
    if not any(parts):
        return b""
    wide = any(ord(c) > 255 for c in combined)
    raw = combined.encode("utf-16-le" if wide else "latin-1")
    return struct.pack("<HB", len(raw) // (1 + wide), wide) + raw


def _record(data: WorkbookBytes, pos: int, limit: int) -> tuple[int, int]:
    if pos < 0 or pos + 4 > limit:
        raise ValueError("BIFF8 记录头位置无效")
    kind, size = _RECORD.unpack_from(data, pos)
    end = pos + 4 + size
    if end > limit:
        raise ValueError("BIFF8 记录越过子流边界")
    return kind, end


def _index_pointers(
    data: WorkbookBytes, pos: int, end: int, start: int, limit: int
) -> list[tuple[int, int]]:
    if end < pos + 20 or (end - pos) % 4:
        raise ValueError("BIFF8 行块索引长度无效")
    pointers = []
    for address in range(pos + 16, end, 4):
        target = _OFFSET.unpack_from(data, address)[0]
        if target:
            expected = 0x0055 if address == pos + 16 else 0x00D7  # DefColWidth / DBCell
            if target < start or _record(data, target, limit)[0] != expected:
                raise ValueError("BIFF8 行块索引目标无效")
            pointers.append((address, target))
    return pointers


def _layout_patches(
    data: WorkbookBytes, changes: HeaderChanges, *, reopening: bool = False
) -> list[Patch]:
    if data[:2] != b"\x09\x08" or data[4:8] != b"\x00\x06\x05\x00":
        raise ValueError("工作簿不是 BIFF8 Globals 子流")
    sheets: dict[int, tuple[str, int]] = {}
    pointers: list[tuple[int, int]] = []
    pos = 0
    while True:
        record, end = _record(data, pos, len(data))
        if record == _FILEPASS:
            raise ValueError("加密工作簿不能直接修改打印字段")
        if record == _BOUNDSHEET:
            payload = data[pos + 4 : end]
            if len(payload) < 8:
                raise ValueError("BIFF8 工作表目录不完整")
            target = _OFFSET.unpack_from(payload)[0]
            name = _text(payload[8:], payload[6], payload[7])
            if target in sheets:
                raise ValueError("BIFF8 工作表位置重复")
            if reopening and payload[5] == 1:
                raise ValueError("包含 Excel 4.0 宏表，不能自动重开副本升级格式")
            sheets[target] = name, payload[5]
            pointers.append((pos + 4, target))
        pos = end
        if record == _EOF:
            break

    if not changes.keys() <= {name for name, _ in sheets.values()}:
        raise ValueError("BIFF8 打印字段与工作表名称不一致")
    patches: list[Patch] = []
    starts = sorted(sheets)
    for start, limit in zip(starts, [*starts[1:], len(data)], strict=True):
        name, sheet_type = sheets[start]
        if start < pos or _record(data, start, limit)[0] != _BOF:
            raise ValueError("BIFF8 工作表入口无效")
        edits = changes.get(name)
        if sheet_type not in (0, 1):
            if edits:
                raise ValueError(f"不支持修改此工作表的打印字段: {name}")
            continue
        cursor = start
        fields = []
        while cursor < limit:
            record, end = _record(data, cursor, limit)
            if record == _INDEX:
                pointers.extend(_index_pointers(data, cursor, end, start, limit))
            elif record in (_HEADER, _FOOTER):
                fields.append(record)
                if edits:
                    raw = data[cursor + 4 : end]
                    updated = _edit_layout(raw, edits, "Header" if record == _HEADER else "Footer")
                    if updated != raw:
                        patches.append((cursor, end, _RECORD.pack(record, len(updated)) + updated))
                if record == _FOOTER:
                    break
            elif record in (_EOF, 0x0200):
                break
            cursor = end
        if edits and fields != [_HEADER, _FOOTER]:
            raise ValueError(f"找不到工作表的普通打印字段: {name}")

    ends = [end for _, end, _ in patches]
    shifts = list(accumulate((len(raw) - (end - start) for start, end, raw in patches), initial=0))
    for address, target in pointers:
        delta = shifts[bisect_right(ends, target)]
        if delta:
            patches.append((address, address + 4, _OFFSET.pack(target + delta)))
    return sorted(patches)


@contextmanager
def _snapshot(read: Callable[[int], object], size: int) -> Iterator[WorkbookBytes]:
    """小流直接读取，大流落在自动清理的临时文件中，避免整本复制到 Python 堆。"""

    def chunk(n: int) -> bytes:
        data = read(n)
        if not isinstance(data, bytes) or len(data) != n:
            raise OSError("未能完整读取 BIFF8 Workbook 流")
        return data

    if size <= _CHUNK:
        yield chunk(size)
    else:
        with TemporaryFile() as out:
            for pos in range(0, size, _CHUNK):
                out.write(chunk(min(size - pos, _CHUNK)))
            out.flush()
            with mmap(out.fileno(), 0, access=ACCESS_READ) as mapped:
                yield mapped


def _write_patches(
    data: WorkbookBytes,
    patches: list[Patch],
    write: Callable[[bytes | memoryview], object],
) -> int:
    previous = 0
    with memoryview(data) as view:
        for start, end, raw in [*patches, (len(data), len(data), b"")]:
            for pos in range(previous, start, _CHUNK):
                write(view[pos : min(start, pos + _CHUNK)])
            if raw:
                write(raw)
            previous = end
    return len(data) + sum(len(raw) - (end - start) for start, end, raw in patches)


def patch_print_layout(copy_path: Path, changes: HeaderChanges, *, reopening: bool = False) -> None:
    """调用方拥有且尚未发布的 SaveCopyAs 副本；异常时整份副本由调用方丢弃。"""
    import pythoncom
    from win32com.storagecon import STGM_READWRITE, STGM_SHARE_EXCLUSIVE

    mode = STGM_READWRITE | STGM_SHARE_EXCLUSIVE
    storage = pythoncom.StgOpenStorage(str(copy_path), None, mode)
    try:
        stream = storage.OpenStream("Workbook", None, mode)
        try:
            size = stream.Seek(0, 2)
            stream.Seek(0, 0)
            with _snapshot(stream.Read, size) as data:
                patches = _layout_patches(data, changes, reopening=reopening)
                if not patches:
                    return
                stream.Seek(0, 0)
                # pywin32 的 IStream 接受 buffer，类型存根仍将 Write 标成 str。
                write = cast(Callable[[bytes | memoryview], object], stream.Write)
                final_size = _write_patches(data, patches, write)
            if stream.Seek(0, 1) != final_size:
                raise OSError("BIFF8 Workbook 流写入不完整")
            stream.SetSize(final_size)
            stream.Commit(0)
        finally:
            del stream
        storage.Commit(0)
    finally:
        del storage
