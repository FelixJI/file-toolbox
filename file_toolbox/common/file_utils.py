"""文件工具函数(不依赖 Qt)。"""

import os
import sys
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

PDF_STAGING_PREFIX = ".file-toolbox-pdf-"


def is_pdf_staging_dir(name: str) -> bool:
    """排除正在生成的 PDF 私有目录，不影响用户同前缀的普通文件夹。"""
    return name.startswith(PDF_STAGING_PREFIX) and name.endswith(".tmp")


def verify_file_version(
    expected: os.stat_result | None,
    current: os.stat_result,
    message: str = "文件在预览后已变化，已跳过，请重新预览",
) -> None:
    """拒绝预览或暂存之后被替换、改写或增加硬链接的文件。"""
    if expected is None:
        return
    if not os.path.samestat(expected, current) or (
        expected.st_mtime_ns,
        expected.st_size,
        expected.st_nlink,
    ) != (current.st_mtime_ns, current.st_size, current.st_nlink):
        raise OSError(message)


def format_file_size(size: int | float) -> str:
    """格式化文件大小为人类可读格式。"""
    if size < 0:
        return "未知"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024.0:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


def format_datetime(dt: datetime | str | None = None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """格式化日期时间，返回带时区信息的字符串。"""
    if dt is None:
        dt = datetime.now().astimezone()
    elif isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(str(dt).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.astimezone()
        except (ValueError, AttributeError):
            return str(dt)
    elif dt.tzinfo is None:
        dt = dt.astimezone()
    time_str = dt.strftime(fmt)
    offset_str = dt.strftime("%z")
    tz_info = f"UTC{offset_str}" if offset_str else "UTC"
    return f"{time_str} [{tz_info}]"


def get_file_info(file_path: Path) -> dict[str, Any]:
    """获取文件信息(存在性、大小、修改时间)。"""
    result: dict[str, Any] = {
        "exists": False,
        "size": 0,
        "size_str": "未知",
        "modified": None,
        "modified_str": "未知",
        "suffix": "",
        "is_file": False,
    }
    try:
        if not isinstance(file_path, Path):
            file_path = Path(file_path)
        if file_path.exists():
            result["exists"] = True
            result["is_file"] = file_path.is_file()
            result["suffix"] = file_path.suffix.lower()
            if file_path.is_file():
                stat = file_path.stat()
                result["size"] = stat.st_size
                result["size_str"] = format_file_size(stat.st_size)
                result["modified"] = datetime.fromtimestamp(stat.st_mtime)
                result["modified_str"] = format_datetime(result["modified"])
    except Exception as e:
        result["error"] = str(e)
    return result


def path_spelling(name: str) -> str:
    """只统一 Windows 盘符和共享路径的扩展前缀。读写仍用用户选定的路径。"""
    if os.name == "nt" and name.startswith("\\\\?\\"):
        if name[4:8].upper() == "UNC\\":
            return "\\\\" + name[8:]
        if name[5:7] == ":\\":
            return name[4:]
    return name


def expand_files(
    files: list[Path],
    directory: Path | None,
    recursive: bool,
    *,
    on_duplicate: Callable[[Path, Path], None] | None = None,
) -> list[Path]:
    """扩展文件列表:合并显式 files 与 directory(可选递归),去重并保持顺序。"""
    result: list[Path] = list(files)
    if directory:
        if recursive:
            # 保留 rglob 的原顺序，避免改变顺序编号或合并次序。只过滤自动加入的子目录。
            depth = len(directory.parts)
            result.extend(
                path
                for path in directory.rglob("*")
                if not any(is_pdf_staging_dir(part) for part in path.parts[depth:-1])
                and path.is_file()
            )
        else:
            result.extend(p for p in directory.iterdir() if p.is_file())
    return list(unique_paths(result, on_duplicate=on_duplicate))


def resolved_input(path: Path) -> str:
    """只相信文件系统实际返回的拼写。缺件时不能把未解析的尾部当作已确认路径。"""
    return path_spelling(str(path.resolve(strict=True)))


class ResolvedSpellings:
    """为同批已解析路径保留第一次拼写。macOS 的 realpath 可能原样返回大小写别名。"""

    def __init__(self) -> None:
        self._groups: dict[str, list[str]] = {}

    def key(self, resolved: str, *, register: bool = True) -> str:
        if sys.platform != "darwin":
            return resolved
        name = _fold_name(resolved)
        group = self._groups.get(name, [])
        for known in group:
            if known == resolved:
                return known
            try:
                if _same_entry(Path(known), Path(resolved)):
                    return known
            except OSError:
                continue  # 已下线或无法核实的文件保持各自的路径，留给逐项检查。
        if register:
            group.append(resolved)
            self._groups[name] = group
        return resolved


def _fold_name(name: str) -> str:
    return unicodedata.normalize("NFD", name).casefold()


def _same_entry(first: Path, other: Path) -> bool:
    """近似拼写只缩小查找范围，区分大小写的卷仍可包含两个不同条目。"""
    if not first.samefile(other):
        return False
    if first.is_dir() or first.stat().st_nlink <= 1:
        return True
    # 同一文件可以有多个硬链接。不同目录或同目录内的不同条目不能被当作一次选择。
    if not first.parent.samefile(other.parent):
        return False
    if first.name == other.name:
        return True
    name = _fold_name(first.name)
    return sum(_fold_name(p.name) == name for p in first.parent.iterdir()) == 1


class InputPaths:
    """把输入关联到首次选择。仅在解析失败时才按原路径拼写匹配已知别名。"""

    def __init__(self) -> None:
        self._aliases = ResolvedSpellings()
        self._resolved: dict[str, Path] = {}
        self._candidates: dict[str, list[tuple[Path, bool]]] = {}

    def first(self, key: str) -> Path | None:
        return self._resolved.get(self._aliases.key(key, register=False))

    def remember(
        self, path: Path, key: str | None, *, prefix: "InputPaths | None" = None
    ) -> Path | None:
        """登记实际接受的路径，返回它之前的首次输入。允许同批中路径重新可读。"""
        absolute = path_spelling(str(path.absolute()))
        if key is None:
            try:
                canonical = path_spelling(os.path.realpath(path))
            except OSError:
                canonical = absolute
        else:
            canonical = self._aliases.key(key)
            first = self._resolved.get(canonical)
            if first is None and prefix is not None:
                first = prefix.first(key)
            if first is not None:
                self._resolved[key] = first
                return first

        # 非严格 realpath 只用于找出可能相同的路径。例如 POSIX 下
        # 缺失/../日报.txt 无法打开，不能因此吞掉有效的 日报.txt。
        fold = _fold_name if sys.platform == "darwin" else os.path.normcase
        names = dict.fromkeys((fold(absolute), fold(canonical)))
        # 可取消的扫描还须匹配已交付的前缀，包括同一路径第二次访问时掉线的情况。
        match = prefix._prior_input(names, path, True) if prefix and key is None else None
        if match is None:
            match = self._prior_input(names, path, key is None)
        if key is not None:
            self._resolved[key] = match or path
        if match is None:
            for name in names:
                self._candidates.setdefault(name, []).append((path, key is None))
        return match

    def _prior_input(self, names: Iterable[str], path: Path, offline: bool) -> Path | None:
        for name in names:
            for prior, missing in self._candidates.get(name, ()):
                if not (offline or missing):
                    continue
                if str(prior.absolute()) == str(path.absolute()):
                    return prior
                try:
                    if _same_entry(prior, path):
                        return prior
                except OSError:
                    continue  # 仍无法确认的两条路径保留各自的读取结果。
        return None


def unique_paths(
    paths: Iterable[Path],
    cancel_check: Callable[[], bool] | None = None,
    *,
    on_duplicate: Callable[[Path, Path], None] | None = None,
) -> Iterator[Path]:
    """保留首次输入。可选回调依次收到重复项及其首次路径，无法解析的交由逐文件检查。"""
    for path, _ in unique_inputs(paths, cancel_check, on_duplicate=on_duplicate):
        yield path


def _short_name(key: str) -> str | None:
    """Windows 的可选短名只用于推迟不确定的通知，不作为文件去重依据。"""
    import win32api

    try:
        return _fold_name(Path(win32api.GetShortPathName(key)).name)
    except win32api.error:
        return None


def unique_inputs(
    paths: Iterable[Path],
    cancel_check: Callable[[], bool] | None = None,
    *,
    on_duplicate: Callable[[Path, Path], None] | None = None,
) -> Iterator[tuple[Path, str | None]]:
    """同时返回首次选择时的解析结果，便于写入方只复核之后恢复的路径。"""
    seen = InputPaths()
    pending: list[tuple[Path, str | None, Path | None]] = []
    scanned = InputPaths() if cancel_check else None
    for path in paths:
        if cancel_check and cancel_check():
            yield from _already_scanned(pending)
            return
        key = _try_resolve(path)
        if key is not None and not pending:
            first = seen.remember(path, key)
            if first is None:
                yield path, key
            elif on_duplicate is not None:
                on_duplicate(path, first)
            continue

        # 缺件可能是后续条目的首次来源。只有中途取消才使用初选时的结果。
        first = scanned.remember(path, key, prefix=seen) if scanned is not None else None
        pending.append((path, key, first))

    # 末项复核也可能补回前面的文件。全部复核结束后才按原顺序交付这一段。
    for index, (path, key, first) in enumerate(pending):
        if key is None:
            if cancel_check and cancel_check():
                yield from _already_scanned(pending)
                return
            pending[index] = path, _try_resolve(path), first

    reported: set[int] = set()
    if on_duplicate and any(key is None for _, key, _ in pending):
        # 通知其它文件的重复项时用户也可能补件。涉及未确认路径的提示留到交付时。
        provisional = InputPaths()
        uncertain: set[str] = set()
        short_names: dict[str, str | None] = {}
        for index, (path, key, _) in enumerate(pending):
            if cancel_check and cancel_check():
                yield from _already_scanned(pending)
                return
            if key is None:
                uncertain.add(_fold_name(path.name))
                continue
            first = provisional.remember(path, key, prefix=seen)
            if first is None:
                continue
            # 目录恢复会改变同名文件的首次来源。近似拼写只推迟提示，不决定去重。
            if not uncertain.isdisjoint(_fold_name(p.name) for p in (first, path, Path(key))):
                continue
            if uncertain and sys.platform == "win32":
                if key not in short_names:
                    short_names[key] = _short_name(key)
                if short_names[key] is None or short_names[key] in uncertain:
                    continue
            on_duplicate(path, first)
            reported.add(index)

    for index, (path, key, _) in enumerate(pending):
        if index in reported:
            continue
        if cancel_check and cancel_check():
            yield from _already_scanned(pending[index:])
            return
        first = seen.remember(path, key)
        if first is None:
            yield path, key
        elif on_duplicate is not None:
            on_duplicate(path, first)


def _already_scanned(
    pending: Iterable[tuple[Path, str | None, Path | None]],
) -> Iterator[tuple[Path, str | None]]:
    """取消只返回已登记的首次输入，不再探测磁盘或网络目录。"""
    for path, key, first in pending:
        if first is None:
            yield path, key


def _try_resolve(path: Path) -> str | None:
    try:
        return resolved_input(path)
    except OSError:
        return None
