"""按文件交付的协作扫描；无 GUI、Office 或正文解析依赖。"""

import errno
import hashlib
import os
import stat
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from file_toolbox.core.rename_execution import path_key

from .models import (
    RootMap,
    ScanIssue,
    ScanRecord,
    SourceRef,
    canonical_scan_location,
    normalize_scan_path,
)
from .rules import NamingRules

DOCUMENT_SUFFIXES = frozenset(
    (
        ".pdf",
        ".ofd",
        ".doc",
        ".docx",
        ".docm",
        ".xls",
        ".xlsx",
        ".xlsm",
        ".ppt",
        ".pptx",
        ".pptm",
        ".odt",
        ".ods",
        ".odp",
        ".rtf",
        ".txt",
        ".md",
        ".markdown",
        ".csv",
    )
)
_CHUNK_SIZE = 1024 * 1024


class ScanCancelled(Exception):
    """协作取消已被观察到；迭代停止，当前未交付的记录不可用。"""


def check_cancel(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise ScanCancelled("文档批量扫描已取消")


def _os_issue(code: str, message: str, error: OSError) -> ScanIssue:
    # 不复制异常字符串/filename：可能包含绝对路径或连接信息。
    return ScanIssue(code, message, error.errno, getattr(error, "winerror", None))


def _is_link(info: os.stat_result) -> bool:
    # Windows junction 是 reparse point，不一定被 S_ISLNK 识别。
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _is_regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not _is_link(info)


def _skip_reason(name: str) -> ScanIssue | None:
    lower = name.lower()
    if lower == ".file_toolbox" or lower.startswith((".ft-", ".file-toolbox-")):
        return ScanIssue("internal", "工具内部、暂存或恢复路径")
    if (
        lower.startswith(("~$", ".~lock."))
        or lower.endswith(("~", ".tmp", ".temp", ".part", ".crdownload"))
        or ".tmp." in lower
    ):
        return ScanIssue("temporary", "临时文件或路径")
    return None


class _FileChanged(Exception):
    pass


class _DirectoryChanged(Exception):
    pass


type _DirectoryChain = tuple[tuple[Path, os.stat_result], ...]
_DIRECTORY_CHANGED = ScanIssue("directory_changed", "扫描时目录已变化、消失或改为链接")


def _check_directories(chain: _DirectoryChain, cancel_check: Callable[[], bool] | None) -> None:
    # 必须从显式根向下逐级检查：末级 lstat 不会阻止跟随中间组件上的链接。
    for path, before in chain:
        check_cancel(cancel_check)
        try:
            now = path.lstat()
        except (FileNotFoundError, NotADirectoryError) as error:
            raise _DirectoryChanged from error
        if (
            not stat.S_ISDIR(now.st_mode)
            or _is_link(now)
            or (before.st_dev, before.st_ino) != (now.st_dev, now.st_ino)
        ):
            raise _DirectoryChanged


def _list_children(
    path: Path, chain: _DirectoryChain, cancel_check: Callable[[], bool] | None
) -> tuple[list[Path], ScanIssue | None]:
    _check_directories(chain, cancel_check)
    children: list[Path] = []
    issue = None
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                check_cancel(cancel_check)
                children.append(path / entry.name)
    except OSError as error:
        issue = _os_issue("list_failed", "无法完整枚举目录", error)
    # 目录仍是原目录时保留部分结果；目录身份不再可信时丢弃所有子项。
    _check_directories(chain, cancel_check)
    return children, issue


def _same_file(
    before: os.stat_result, now: os.stat_result, *, across_path_and_handle: bool = False
) -> bool:
    # Windows 上 lstat 和 fstat 的 st_ctime 来源不同；只在同类统计之间比较。
    return (
        _is_regular(now)
        and (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        == (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns)
        and ((across_path_and_handle and os.name == "nt") or before.st_ctime_ns == now.st_ctime_ns)
    )


def _open_readonly(path: str, flags: int) -> int:
    # 支持的平台上拒绝末级链接，也避免竞争中被换成 FIFO 时阻塞在 open。
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _fingerprint(
    path: Path,
    before: os.stat_result,
    parents: _DirectoryChain,
    cancel_check: Callable[[], bool] | None,
    *,
    capture: bytearray | None = None,
    sink: Callable[[bytes], object] | None = None,
) -> str:
    digest = hashlib.sha256()
    total = 0
    _check_directories(parents, cancel_check)
    with open(path, "rb", buffering=0, opener=_open_readonly) as stream:
        _check_directories(parents, cancel_check)
        handle_before = os.fstat(stream.fileno())
        if not _same_file(before, handle_before, across_path_and_handle=True):
            raise _FileChanged
        while True:
            check_cancel(cancel_check)
            block = stream.read(_CHUNK_SIZE)
            if not block:
                break
            total += len(block)
            if total > before.st_size:
                raise _FileChanged
            digest.update(block)
            if capture is not None:
                capture.extend(block)
            if sink is not None:
                sink(block)
        if total != before.st_size or not _same_file(handle_before, os.fstat(stream.fileno())):
            raise _FileChanged
        _check_directories(parents, cancel_check)
        if not _same_file(before, path.lstat()):
            raise _FileChanged
    return digest.hexdigest()


class ScanInputChanged(Exception):
    """A later read could not be bound to the successful #187 scan record."""


def read_scan_bytes(
    roots: RootMap,
    record: ScanRecord,
    *,
    max_bytes: int,
    cancel_check: Callable[[], bool] | None = None,
) -> bytearray:
    """Read bounded bytes using the scanner's own fingerprint and link checks."""
    if record.size is not None and record.size > max_bytes:
        raise ValueError("输入超过提取大小上限")
    capture = bytearray()
    _verify_scan_input(roots, record, cancel_check, capture=capture)
    return capture


def verify_scan_fingerprint(
    roots: RootMap, record: ScanRecord, *, cancel_check: Callable[[], bool] | None = None
) -> None:
    """Recheck a #187 fingerprint without retaining bytes, including unparsed formats."""
    _verify_scan_input(roots, record, cancel_check)


def stream_scan_copy(
    roots: RootMap,
    record: ScanRecord,
    sink: Callable[[bytes], object],
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> str:
    """Stream the verified #187 bytes into *sink*; return the SHA-256 of what was streamed.

    Same link, directory-identity and size checks as every other scan read, so a
    copy can never follow a swapped link or deliver more bytes than fingerprinted.
    Raises ScanInputChanged instead of writing anything that cannot be bound.
    """
    return _verify_scan_input(roots, record, cancel_check, sink=sink)


def _verify_scan_input(
    roots: RootMap,
    record: ScanRecord,
    cancel_check: Callable[[], bool] | None,
    *,
    capture: bytearray | None = None,
    sink: Callable[[bytes], object] | None = None,
) -> str:
    if record.status != "ok" or record.sha256 is None or record.size is None:
        raise ValueError("只能读取已扫描并取得指纹的普通文件")
    path = roots.path_for(record.source)
    root = roots.paths[record.source.root_id]
    chain: _DirectoryChain = ()
    try:
        for parent in reversed(path.parents):
            if parent == root or parent.is_relative_to(root):
                check_cancel(cancel_check)
                info = parent.lstat()
                if not stat.S_ISDIR(info.st_mode) or _is_link(info):
                    raise _DirectoryChanged
                chain += ((parent, info),)
        before = path.lstat()
        if not _is_regular(before) or before.st_size != record.size:
            raise _FileChanged
        streamed = _fingerprint(path, before, chain, cancel_check, capture=capture, sink=sink)
        if streamed != record.sha256:
            raise _FileChanged
    except (_DirectoryChanged, _FileChanged, FileNotFoundError, NotADirectoryError) as error:
        raise ScanInputChanged from error
    return streamed


def _scan_file(
    path: Path,
    info: os.stat_result,
    source: SourceRef,
    parents: _DirectoryChain,
    rules: NamingRules | None,
    cancel_check: Callable[[], bool] | None,
) -> ScanRecord:
    suffix = path.suffix.lower()
    base = ScanRecord(
        source,
        "file",
        "skipped",
        format=suffix[1:] or None,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
    )
    if suffix not in DOCUMENT_SUFFIXES:
        return replace(base, issue=ScanIssue("unsupported_format", "不在文档格式列表内"))
    if rules is not None:
        base = replace(base, fields=rules.extract(source))
    check_cancel(cancel_check)
    try:
        fingerprint = _fingerprint(path, info, parents, cancel_check)
    except _DirectoryChanged:
        return replace(base, status="changed", issue=_DIRECTORY_CHANGED)
    except (_FileChanged, FileNotFoundError):
        return replace(
            base, status="changed", issue=ScanIssue("file_changed", "扫描时文件已变化或消失")
        )
    except OSError as error:
        if error.errno == errno.ELOOP:
            return replace(
                base, status="changed", issue=ScanIssue("file_changed", "扫描时文件已改为链接")
            )
        return replace(
            base, status="unavailable", issue=_os_issue("read_failed", "无法读取文档", error)
        )
    return replace(base, status="ok", sha256=fingerprint)


def _path_skip(path: Path, excluded: set[str], canonical: Path | None = None) -> ScanIssue | None:
    if excluded and (
        path_key(path) in excluded or (canonical is not None and path_key(canonical) in excluded)
    ):
        return ScanIssue("excluded", "显式排除的输出或路径")
    return _skip_reason(path.name)


@dataclass(frozen=True, slots=True)
class _FileEntry:
    path: Path
    info: os.stat_result
    source: SourceRef
    parents: _DirectoryChain


def _walk_sources(
    roots: RootMap,
    exclude: Iterable[Path],
    cancel_check: Callable[[], bool] | None,
) -> Iterator[ScanRecord | _FileEntry]:
    excluded = {
        path_key(location)
        for path in map(normalize_scan_path, exclude)
        for location in (path, canonical_scan_location(path))
    }
    for root_id, root in roots.paths.items():
        check_cancel(cancel_check)
        # 同时检查用户路径和物理父路径；子项可沿同一比较根定位，不逐个解引用。
        canonical_root = canonical_scan_location(root)
        comparison_roots = (root,) if canonical_root == root else (root, canonical_root)
        root_skip = next(
            (
                issue
                for base in comparison_roots
                for parent in (base, *base.parents)
                if (issue := _path_skip(parent, excluded))
            ),
            None,
        )
        if root_skip is not None:
            yield ScanRecord(SourceRef(root_id, "."), "unknown", "skipped", root_skip)
            continue
        pending: list[tuple[Path, _DirectoryChain]] = [(root, ())]
        while pending:
            check_cancel(cancel_check)
            path, parents = pending.pop()
            relative = path.relative_to(root)
            source = SourceRef(root_id, relative.as_posix())
            if parents:
                canonical = canonical_root / relative if canonical_root != root else None
                if (skip := _path_skip(path, excluded, canonical)) is not None:
                    yield ScanRecord(source, "unknown", "skipped", skip)
                    continue
            try:
                _check_directories(parents, cancel_check)
                info = path.lstat()
            except _DirectoryChanged:
                yield ScanRecord(source, "unknown", "changed", _DIRECTORY_CHANGED)
                continue
            except OSError as error:
                issue = _os_issue("stat_failed", "无法访问路径", error)
                yield ScanRecord(source, "unknown", "unavailable", issue)
                continue
            if _is_link(info):
                yield ScanRecord(
                    source, "other", "skipped", ScanIssue("link", "不跟随链接或重解析点")
                )
            elif stat.S_ISDIR(info.st_mode):
                chain = (*parents, (path, info))
                try:
                    children, list_issue = _list_children(path, chain, cancel_check)
                except _DirectoryChanged:
                    yield ScanRecord(source, "directory", "changed", _DIRECTORY_CHANGED)
                    continue
                except OSError as error:
                    issue = _os_issue("list_failed", "无法复核扫描目录", error)
                    yield ScanRecord(source, "directory", "unavailable", issue)
                    continue
                if list_issue is not None:
                    yield ScanRecord(source, "directory", "unavailable", list_issue)
                pending.extend(
                    (child, chain)
                    for child in sorted(children, key=lambda child: child.name, reverse=True)
                )
            elif path == root:
                yield ScanRecord(
                    source, "other", "unavailable", ScanIssue("not_directory", "根不是目录")
                )
            elif stat.S_ISREG(info.st_mode):
                yield _FileEntry(path, info, source, parents)
            else:
                yield ScanRecord(
                    source, "other", "skipped", ScanIssue("not_regular", "不是普通文件")
                )
    check_cancel(cancel_check)


class ScanInventory:
    """仅本轮使用。核对目录枚举后到达的文件和已读文件的常规变动，不再次读正文。"""

    def __init__(self) -> None:
        self._files: dict[SourceRef, os.stat_result] = {}

    def remember(self, source: SourceRef, info: os.stat_result) -> None:
        self._files[source] = info

    def first_change(
        self,
        roots: RootMap,
        *,
        exclude: Iterable[Path],
        cancel_check: Callable[[], bool],
    ) -> SourceRef | None:
        remaining = self._files.copy()
        for entry in _walk_sources(roots, exclude, cancel_check):
            if isinstance(entry, ScanRecord):
                if entry.status != "skipped":
                    return entry.source
            elif entry.path.suffix.lower() in DOCUMENT_SUFFIXES:
                previous = remaining.pop(entry.source, None)
                if previous is None or not _same_file(previous, entry.info):
                    return entry.source
        return next(iter(remaining), None)


def iter_scan(
    roots: RootMap,
    *,
    rules: NamingRules | None = None,
    exclude: Iterable[Path] = (),
    cancel_check: Callable[[], bool] | None = None,
    inventory: ScanInventory | None = None,
) -> Iterator[ScanRecord]:
    """稳定的根 ID / 逐目录名称顺序；每个来源独立，失败后继续。

    每次 yield 可立即更新进度（总量未知）；取消会抛出 ScanCancelled，已交付记录不回收。
    跳过项或失败目录各计一条记录，不枚举被剪枝的子树。
    """
    if rules is not None and any(source.root_id not in roots.paths for source in rules.manual):
        raise ValueError("人工值引用了未指定的 root_id")
    for entry in _walk_sources(roots, exclude, cancel_check):
        if isinstance(entry, ScanRecord):
            yield entry
            continue
        record = _scan_file(
            entry.path, entry.info, entry.source, entry.parents, rules, cancel_check
        )
        check_cancel(cancel_check)
        if inventory is not None and record.status == "ok":
            inventory.remember(entry.source, entry.info)
        yield record
