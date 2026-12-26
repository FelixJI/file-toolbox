"""文件工具函数(不依赖 Qt)。"""

import os
import stat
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


def check_batch_sources(
    files: list[Path],
    cancel_check: Callable[[], bool] | None,
    unresolved: set[str] | None,
) -> dict[str, str] | None:
    """冻结交接时不可用的原件，避免首条进度、稍后补件或本批成品激活另一行。

    CLI 和桌面传入复核后仍未解析的路径。直接调用服务时也要在第一条进度前
    确认首件。每件处理前调用方仍须检查取消。
    """
    errors: dict[str, str] = {}
    if len(files) < 2 and not unresolved:
        return errors
    for index, path in enumerate(files):
        if cancel_check and cancel_check():
            return None
        if unresolved and str(path) in unresolved:
            errors[str(path)] = f"选定时无法确认源文件 {path}，请核对后再试"
            continue
        try:
            # 已通过导入复核的首件紧接预检读取。直接传入时也检查首件是否存在，
            # 但无需把文件名能否再次规范化当作能否打开原件的条件。
            if index or unresolved is None:
                path.stat()
        except (OSError, ValueError) as exc:
            errors[str(path)] = f"批次开始时无法读取源文件 {path}（{exc}），请核对后再试"
    return errors


def expand_files(
    files: list[Path],
    directory: Path | None,
    recursive: bool,
    *,
    include: Callable[[Path], bool] | None = None,
    on_duplicate: Callable[[Path, Path], None] | None = None,
    follow_file_links: bool = True,
    unresolved: set[str] | None = None,
) -> list[Path]:
    """合并文件与目录。先按入口筛选，再保留每个来源的首个可处理路径。"""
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
    candidates = filter(include, result) if include is not None else result
    return list(
        unique_paths(
            candidates,
            on_duplicate=on_duplicate,
            follow_file_links=follow_file_links,
            unresolved=unresolved,
        )
    )


def preview_name_key(name: str) -> str:
    """按当前平台的默认卷预估未创建名称的冲突。实际写入仍由文件系统裁决。"""
    # WindowsPath 对整个路径做 lower()，词尾的 Σ 会被转成 ς，偏离 Windows 文件名比较。
    if sys.platform == "win32":
        return os.path.normcase(name)
    # macOS 的 Path 按 POSIX 比较，默认卷却可能把大小写和组合字符不同的名称视为相同。
    if sys.platform == "darwin":
        return folded_name(name)
    return name


def resolved_input(path: Path) -> str:
    """只相信文件系统实际返回的拼写。缺件时不能把未解析的尾部当作已确认路径。"""
    return path_spelling(str(path.resolve(strict=True)))


def resolved_entry(path: Path, cancel_check: Callable[[], bool] | None = None) -> str | None:
    """改名处理目录项本身。末端链接不能占用普通原件的位置，父目录仍按实际解析。"""
    mode = path.stat(follow_symlinks=False).st_mode
    if cancel_check and cancel_check():
        return None
    if stat.S_ISREG(mode) or path.name in {"", ".."}:
        return resolved_input(path)
    return _entry_spelling(path, cancel_check)


def _entry_spelling(path: Path, cancel_check: Callable[[], bool] | None) -> str | None:
    parent = path.parent.resolve(strict=True)
    if cancel_check and cancel_check():
        return None
    return entry_in_directory(parent, path.name)


def entry_in_directory(parent: Path, name: str) -> str:
    """在已核实的父目录中还原实际叶名，不跟随末端链接。"""
    if os.name == "nt":
        name = _windows_leaf(parent / name)
    return path_spelling(str(parent / name))


def _windows_leaf(path: Path) -> str:
    """取目录项的长名和磁盘大小写，不把末端联接或符号链接解析为它的目标。"""
    import pywintypes
    import win32file

    try:
        entries = win32file.FindFilesW(str(path))
    except pywintypes.error as exc:
        raise OSError(f"无法核对目录项 {path}（{exc}）") from exc
    if len(entries) != 1:
        raise OSError(f"无法唯一确认目录项 {path}")
    return entries[0][8]  # WIN32_FIND_DATA.cFileName


class ResolvedSpellings:
    """同批保留首次拼写。macOS 可能返回别名，Windows 也可能在两次解析之间仅改大小写。"""

    def __init__(self, cancel_check: Callable[[], bool] | None = None) -> None:
        self._cancel_check = cancel_check
        self._groups: dict[str, list[str]] = {}

    def key(
        self, resolved: str, *, register: bool = True, uncertain: set[str] | None = None
    ) -> str:
        if sys.platform not in {"darwin", "win32"}:
            return resolved
        # 原始入口也可按同一规则查重。规范化只缩小范围，拼写不同时仍须核实目录项。
        name = folded_name(
            os.path.normpath(path_spelling(resolved)) if sys.platform == "win32" else resolved
        )
        group = self._groups.get(name, [])
        for known in group:
            if known == resolved:
                return known
            try:
                if _same_entry(Path(known), Path(resolved), self._cancel_check):
                    return known
            except OSError:
                # 未核实的文件保持各自的路径。需要跟随历史移动时，调用方可暂停这些行。
                if uncertain is not None:
                    uncertain.add(known)
        if register:
            group.append(resolved)
            self._groups[name] = group
        return resolved


def folded_name(name: str) -> str:
    return unicodedata.normalize("NFD", name).casefold()


def _same_entry(first: Path, other: Path, cancel_check: Callable[[], bool] | None = None) -> bool:
    """近似拼写只缩小查找范围。两次访问之间也允许用户停止扫描。"""

    def info(path: Path, *, follow: bool = True) -> os.stat_result:
        if cancel_check and cancel_check():
            raise InterruptedError("已取消文件比对")
        return path.stat(follow_symlinks=follow)

    original = info(first)
    if not os.path.samestat(original, info(other)):
        return False
    if stat.S_ISLNK(info(first, follow=False).st_mode) != stat.S_ISLNK(
        info(other, follow=False).st_mode
    ):
        return False
    if stat.S_ISDIR(original.st_mode) or original.st_nlink <= 1:
        return True
    # 同一文件可以有多个硬链接。不同目录或同目录内的不同条目不能被当作一次选择。
    if not os.path.samestat(info(first.parent), info(other.parent)):
        return False
    if first.name == other.name:
        return True
    if cancel_check and cancel_check():
        return False
    name = folded_name(first.name)
    matches = 0
    for item in first.parent.iterdir():
        if cancel_check and cancel_check():
            return False
        if folded_name(item.name) == name:
            matches += 1
            if matches > 1:
                return False
    return matches == 1


def _use_confirmed_names(pending: list[tuple[Path, str | None]]) -> None:
    """同一拼写可能先失败后恢复，也可能恰好相反。只合并同批已有的证据。"""
    known = {str(path.absolute()): key for path, key in pending if key is not None}
    for index, (path, key) in enumerate(pending):
        if key is None:
            pending[index] = path, known.get(str(path.absolute()))


class InputPaths:
    """把输入关联到首次选择。同一入口在处理中改指新件，也只接受首次结果。"""

    def __init__(self, cancel_check: Callable[[], bool] | None = None) -> None:
        self._cancel_check = cancel_check
        self._aliases = ResolvedSpellings(cancel_check)
        self._references = ResolvedSpellings(cancel_check)
        self._accepted: dict[str, Path] = {}
        self._resolved: dict[str, Path] = {}
        self._candidates: dict[str, list[tuple[Path, bool]]] = {}

    def already_scanned(
        self, pending: list[tuple[Path, str | None]]
    ) -> Iterator[tuple[Path, str | None]]:
        """取消后仅凭取得的解析结果和原拼写交付，不再探测磁盘或网络目录。"""
        _use_confirmed_names(pending)
        known = set(self._resolved)
        inputs = {str(path.absolute()) for group in self._candidates.values() for path, _ in group}
        inputs.update(self._accepted)
        for path, key in pending:
            name = str(path.absolute())
            if name in inputs:
                continue
            inputs.add(name)
            if key is not None:
                if key in known:
                    continue
                known.add(key)
            yield path, key

    def first(self, key: str) -> Path | None:
        return self._resolved.get(self._aliases.key(key, register=False))

    def remember_duplicate(self, path: Path, key: str) -> bool:
        """扫描器跳过已知文件的元数据前，仍须记住本次可读的别名。"""
        spelling = str(path.absolute())
        if known := self._accepted.get(self._references.key(spelling, register=False)):
            self._accepted[spelling] = known
            return True
        first = self.first(key)
        if first is None:
            return False
        self._resolved[key] = first
        self._accepted[self._references.key(spelling)] = first
        return True

    def remember(
        self, path: Path, key: str | None, *, prefix: "InputPaths | None" = None
    ) -> Path | None:
        """登记实际接受的路径，返回它之前的首次输入。允许同批中路径重新可读。"""
        spelling = str(path.absolute())
        absolute = path_spelling(spelling)
        # 先认领已选入口的复选，再按解析结果查找其他入口。改指后的新目标仍可单独选择。
        reference = self._references.key(spelling) if key is not None else spelling
        duplicate = self._accepted.get(reference)
        if duplicate is None and prefix is not None:
            duplicate = prefix._accepted.get(prefix._references.key(spelling, register=False))
        if duplicate is not None:
            # 取消后只按已有原拼写交付，不能再读盘判断曾经可访问的别名。
            self._accepted[spelling] = duplicate
            return duplicate
        if key is None:
            if self._cancel_check and self._cancel_check():
                return None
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
                self._accepted[spelling] = first
                return first

        # 非严格 realpath 只用于找出可能相同的路径。例如 POSIX 下
        # 缺失/../日报.txt 无法打开，不能因此吞掉有效的 日报.txt。
        fold = folded_name if sys.platform == "darwin" else os.path.normcase
        names = dict.fromkeys((fold(absolute), fold(canonical)))
        # 可取消的扫描还须匹配已交付的前缀，包括同一路径第二次访问时掉线的情况。
        match = prefix._prior_input(names, path, True) if prefix and key is None else None
        if match is None:
            match = self._prior_input(names, path, key is None)
        if key is not None:
            self._resolved[key] = match or path
            self._accepted[spelling] = match or path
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
                    if _same_entry(prior, path, self._cancel_check):
                        return prior
                except OSError:
                    continue  # 仍无法确认的两条路径保留各自的读取结果。
        return None


class DuplicateInputs:
    """收集扫描期间的合并，交付后才把重复项关联到最终保留的首次输入。"""

    def __init__(self) -> None:
        self._pairs: list[tuple[Path, Path]] = []

    def record(self, path: Path, first: Path) -> None:
        self._pairs.append((path, first))

    def __iter__(self) -> Iterator[tuple[Path, Path]]:
        # 例如已知 B 的绝对路径属于 B，随后入口 A 恢复，B 又归入 A。
        # 后发生的合并先展开，用户看到的两条提示均指向 A。
        original: dict[str, Path] = {}
        for path, first in reversed(self._pairs):
            if str(path) != str(first):
                original[str(path)] = original.get(str(first), first)
        for path, first in self._pairs:
            yield path, original.get(str(first), first)


def unique_paths(
    paths: Iterable[Path],
    cancel_check: Callable[[], bool] | None = None,
    *,
    on_duplicate: Callable[[Path, Path], None] | None = None,
    follow_file_links: bool = True,
    unresolved: set[str] | None = None,
) -> Iterator[Path]:
    """保留首次输入。回调传递逐次合并，展示时用 DuplicateInputs 展开最终归属。"""
    for path, key in unique_inputs(
        paths, cancel_check, on_duplicate=on_duplicate, follow_file_links=follow_file_links
    ):
        if key is None and unresolved is not None:
            unresolved.add(str(path))
        yield path


def unique_inputs(
    paths: Iterable[Path],
    cancel_check: Callable[[], bool] | None = None,
    *,
    on_duplicate: Callable[[Path, Path], None] | None = None,
    follow_file_links: bool = True,
) -> Iterator[tuple[Path, str | None]]:
    """返回首次选择的来源及确认过的实际路径，缺件保留为未解析。"""

    def resolve(item: Path) -> str | None:
        try:
            return resolve_selection(item, follow_file_links, cancel_check)
        except OSError:
            return None

    seen = InputPaths(cancel_check)
    pending: list[tuple[Path, str | None]] = []
    for path in paths:
        if cancel_check and cancel_check():
            yield from seen.already_scanned(pending)
            return
        key = resolve(path)
        if key is not None and not pending:
            first = seen.remember(path, key)
            if first is None:
                yield path, key
            elif on_duplicate is not None:
                on_duplicate(path, first)
            continue

        # 缺件可能是后续条目的首次来源。先缓存解析结果，取消前不启动额外探测。
        pending.append((path, key))

    def refresh_missing() -> bool:
        for index, (item, key) in enumerate(pending):
            if key is None:
                if cancel_check and cancel_check():
                    return False
                pending[index] = item, resolve(item)
        _use_confirmed_names(pending)
        return True

    # 末项复核也可能补回前面的文件。全部复核结束后才按原顺序交付这一段。
    if not refresh_missing():
        yield from seen.already_scanned(pending)
        return

    reported: set[int] = set()
    if on_duplicate:
        # 缺件尚未补回时，先处理可读路径的直接复选，再处理不同拼写。
        # 不在回调期间交付代表行。提示若使入口恢复，按原顺序把该组再归到早先入口。
        for direct_only in (True, False):
            if not any(key is None for _, key in pending):
                break
            provisional = InputPaths(cancel_check)
            offline: dict[str, int] = {}
            previous = len(reported)
            for index, (path, key) in enumerate(pending):
                if index in reported:
                    continue
                if cancel_check and cancel_check():
                    yield from seen.already_scanned(pending)
                    return
                first = provisional.remember(path, key, prefix=seen)
                if first is None:
                    if key is None:
                        offline[str(path)] = index
                    continue
                if key is None or (direct_only and str(path) != str(first)):
                    continue
                # 已证实首件和本次选择是同一目录项。上报后将不再访问本行，
                # 必须先把解析结果交回首件，避免提示重复反而把可读原件列成缺件。
                if (slot := offline.pop(str(first), None)) is not None:
                    pending[slot] = first, key
                on_duplicate(path, first)
                reported.add(index)
            if len(reported) != previous and not refresh_missing():
                yield from seen.already_scanned(pending)
                return

    # 后面的别名可能是最后一个恢复的入口。完成判重后再交付，保留首选路径，
    # 同时采用已核实属于它的解析结果，不把已补回的首行交给服务当作缺件。
    kept: list[tuple[Path, str | None]] = []
    missing: dict[str, int] = {}
    for index, (path, key) in enumerate(pending):
        if index in reported:
            continue
        if cancel_check and cancel_check():
            yield from kept
            yield from seen.already_scanned(pending[index:])
            return
        first = seen.remember(path, key)
        if first is None:
            if key is None:
                missing[str(path)] = len(kept)
            kept.append((path, key))
        else:
            if key is not None and (slot := missing.pop(str(first), None)) is not None:
                kept[slot] = first, key
            if on_duplicate:
                on_duplicate(path, first)
    yield from kept


def resolve_selection(
    path: Path, follow_file_links: bool, cancel_check: Callable[[], bool] | None
) -> str | None:
    """仅在常规文件的完整路径解析被拒时，用已核实的父目录与真实叶名判重。"""
    try:
        return resolved_input(path) if follow_file_links else resolved_entry(path, cancel_check)
    except PermissionError:
        if cancel_check and cancel_check():
            return None
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise
        if cancel_check and cancel_check():
            return None
        return _entry_spelling(path, cancel_check)
