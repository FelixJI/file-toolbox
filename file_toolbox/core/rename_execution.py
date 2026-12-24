"""重命名结果与可重试撤销;只对已证实成功的文件建立恢复记录。"""

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from file_toolbox.common.file_utils import path_spelling, verify_file_version
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.path_map import PathMap


class PlanState(Enum):
    READY = "✓ 准备就绪"
    NOOP = "无变化"
    CONFLICT = "⚠️ 文件名冲突"
    INVALID = "❌ 错误"


@dataclass(frozen=True)
class PlanEntry:
    target: Path
    state: PlanState
    detail: str = ""
    source_stat: os.stat_result | None = field(default=None, repr=False, compare=False)
    disk_source: Path | None = None  # 仅当输入文件名与磁盘上的原名不同。

    @property
    def message(self) -> str:
        return self.state.value + (f": {self.detail}" if self.detail else "")


@dataclass
class RenameResult:
    successful: MutableMapping[Path, Path] = field(default_factory=PathMap)
    errors: list[str] = field(default_factory=list)
    history_error: str | None = None
    cancelled: bool = False

    @property
    def count(self) -> int:
        return len(self.successful)

    @property
    def messages(self) -> list[str]:
        return self.errors + ([self.history_error] if self.history_error else [])


def source_spelling(path: Path) -> Path:
    """在 Windows 上取磁盘中的原名和扩展名，保留用户选择的父目录及输入行。"""
    if sys.platform == "win32":
        return path.with_name(path.resolve(strict=True).name)
    return path


def path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _same_parent(source: Path, target: Path) -> bool:
    left, right = source.parent, target.parent
    try:
        return left.parts == right.parts or left.resolve().parts == right.resolve().parts
    except (OSError, ValueError):
        return False


def conflicting_paths(
    paths: Iterable[Path], cancel_check: Callable[[], bool] | None = None
) -> dict[str, str] | None:
    """只对同名候选核对实际父目录。返回各输入拼写的冲突原因，取消时返回 None。"""
    groups: dict[str, list[Path]] = {}
    for path in paths:
        if cancel_check and cancel_check():
            return None
        groups.setdefault(os.path.normcase(path.name), []).append(path)

    conflicts: dict[str, str] = {}
    folders: dict[str, str] = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        # 目标通常尚不存在。只解析目录，避免将目标位置已有的链接当成目标本身。
        seen: dict[str, str] = {}
        for path in group:
            if cancel_check and cancel_check():
                return None
            parent = path.parent
            key = str(parent)
            if key not in folders:
                try:
                    folders[key] = path_spelling(str(parent.resolve()))
                except (OSError, ValueError, RuntimeError) as exc:
                    conflicts[str(path)] = f"无法核对同名目标的目录（{exc}）"
                    continue
            folder = folders[key]
            if folder in seen:
                conflicts[seen[folder]] = conflicts[str(path)] = "批内重复目标"
            else:
                seen[folder] = str(path)
    return conflicts


def plan_mapping(
    mapping: Mapping[Path, Path],
    cancel_check: Callable[[], bool] | None = None,
    *,
    disk_sources: Mapping[Path, Path] | None = None,
) -> PathMap[PlanEntry]:
    """只允许原目录内普通文件改名;批内重复目标全部拒绝。"""
    conflicts = conflicting_paths(mapping.values(), cancel_check)
    if conflicts is None:
        return PathMap()
    result = PathMap[PlanEntry]()
    for source, target in mapping.items():
        if cancel_check and cancel_check():
            break
        original = disk_sources.get(source) if disk_sources else None
        # 一次读取同时供普通文件检查、预览信息展示和执行前复核。
        try:
            info = source.stat(follow_symlinks=False)
        except (OSError, ValueError) as error:
            result[source] = PlanEntry(
                target, PlanState.INVALID, f"无法读取文件（{error}）", disk_source=original
            )
            continue
        detail = ""
        if not _same_parent(source, target):
            state, detail = PlanState.INVALID, "仅支持同目录内的重命名"
        elif path_key(source) == path_key(target) or (
            # 8.3 短名与长名的路径拼写不同。只承认本次核实的原名，不合并其它硬链接。
            original is not None and original.name == target.name and stat.S_ISREG(info.st_mode)
        ):
            state = PlanState.NOOP
        elif (
            not target.name
            or any(c in target.name for c in "\\/:\x00")
            or (os.name == "nt" and os.path.isreserved(target.name))
            or not stat.S_ISREG(info.st_mode)
        ):
            state, detail = PlanState.INVALID, "仅支持同目录内普通文件的有效文件名"
        elif str(target) in conflicts:
            state, detail = PlanState.CONFLICT, conflicts[str(target)]
        elif os.path.lexists(target):
            state, detail = PlanState.CONFLICT, "目标已存在"
            # 直接执行时只有映射，未携带规则预览核实的原名。只为已占用的候选补查。
            if disk_sources is None:
                try:
                    actual = source_spelling(source)
                except (OSError, ValueError):
                    pass  # 无法确认时仍拒绝已占用的目标。
                else:
                    if actual.name == target.name:
                        original = actual
                        state, detail = PlanState.NOOP, ""
        else:
            state = PlanState.READY
        result[source] = PlanEntry(target, state, detail, info, disk_source=original)
    return result


def rename_no_replace(source: Path, target: Path) -> None:
    """原子拒绝已有目标;不支持排他重命名的平台/文件系统明确失败。"""
    if sys.platform == "win32":
        source.rename(target)  # Windows MoveFile 不替换已有目标。
        return
    libc = ctypes.CDLL(None, use_errno=True)
    result = -1
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(os.fsencode(source), os.fsencode(target), 4)
    else:
        raise OSError(errno.ENOTSUP, "当前平台不支持排他重命名")
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def file_id(path: Path, expected: os.stat_result | None = None) -> list[int]:
    """现有撤销记录需要系统文件编号。执行时用同一次读取复核已确认的源文件。"""
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        raise ValueError(f"无法确认普通文件身份: {path}")
    verify_file_version(expected, info)
    return [info.st_dev, info.st_ino]


def execute(
    mapping: Mapping[Path, Path],
    store: JsonHistoryStore | None,
    cancel_check: Callable[[], bool] | None = None,
    *,
    preview_stats: Mapping[Path, os.stat_result] | None = None,
) -> RenameResult:
    result = RenameResult()
    restored_names: dict[str, str] = {}
    identities: dict[str, list[int]] = {}
    lock = store.operation_lock("rename") if store else nullcontext()
    with lock:
        plan = plan_mapping(mapping, cancel_check)
        for source, entry in plan.items():
            if cancel_check and cancel_check():
                result.cancelled = True
                break
            if entry.state == PlanState.NOOP:
                continue
            if entry.state != PlanState.READY:
                result.errors.append(f"{source}: {entry.message}")
                continue
            try:
                # 文件移动后已无法由大小写别名查回原名。结果仍以用户输入为键。
                original = source_spelling(source).absolute() if store else source
                expected = preview_stats.get(source) if preview_stats else entry.source_stat
                identity = file_id(source, expected)
                if cancel_check and cancel_check():
                    result.cancelled = True
                    break
                rename_no_replace(source, entry.target)
            except PermissionError as exc:
                result.errors.append(f"权限不足: {source} → {entry.target}: {exc}")
                continue
            except (OSError, ValueError) as exc:
                result.errors.append(f"{source} → {entry.target}: {exc}")
                continue
            result.successful[source] = entry.target
            if store:
                restored_names[str(original)] = str(entry.target.absolute())
                identities[str(original)] = identity
        if cancel_check and cancel_check():
            result.cancelled = True
        if store and result.successful:
            try:
                store.add_record(
                    "rename",
                    {
                        "schema_version": 2,
                        "rename_map": restored_names,
                        "file_ids": identities,
                    },
                )
            except (OSError, ValueError, TimeoutError) as exc:
                result.history_error = (
                    f"文件已操作 {result.count} 个,历史未保存;请勿重复执行: {exc}"
                )
    return result


def undo_record(store: JsonHistoryStore, record_id: int) -> RenameResult:
    result = RenameResult()
    with store.operation_lock("rename"):
        record = store.get_record("rename", record_id)
        if record is None or record.get("undone"):
            result.errors.append("记录不存在或已经撤销,未执行文件操作。")
            return result
        data = record.get("data")
        if not isinstance(data, dict) or data.get("schema_version") != 2:
            result.errors.append("旧格式记录无法证明实际成功与文件归属,仅可查看,请人工核对。")
            return result
        mapping = data.get("rename_map")
        identities = data.get("file_ids")
        remaining = data.get("undo_remaining", list(mapping) if isinstance(mapping, dict) else None)
        if (
            not isinstance(mapping, dict)
            or not mapping
            or not isinstance(identities, dict)
            or not isinstance(remaining, list)
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in mapping.items())
            or any(not isinstance(k, str) or k not in mapping for k in remaining)
            or len(set(remaining)) != len(remaining)
            or conflicting_paths(Path(v) for v in mapping.values())
            or conflicting_paths(Path(k) for k in mapping)
        ):
            result.errors.append("撤销记录不完整或有重复目标,未执行文件操作。")
            return result
        for old, new in mapping.items():
            identity = identities.get(old)
            if (
                not Path(old).is_absolute()
                or not Path(new).is_absolute()
                or not _same_parent(Path(old), Path(new))
                or path_key(Path(old)) == path_key(Path(new))
                or not isinstance(identity, list)
                or len(identity) != 2
                or any(type(n) is not int for n in identity)
                or identity[1] == 0
            ):
                result.errors.append("撤销路径或文件编号无效,未执行文件操作。")
                return result
        pending = data.get("undo_pending")
        if pending is not None:
            if not isinstance(pending, str) or pending not in remaining:
                result.errors.append("撤销进度不一致,请人工核对。")
                return result
            old, new = Path(pending), Path(mapping[pending])
            try:
                if not os.path.lexists(new) and file_id(old) == identities[pending]:
                    remaining.remove(pending)
                elif not os.path.lexists(old) and file_id(new) == identities[pending]:
                    pass  # 操作尚未提交,可以继续。
                else:
                    raise ValueError("无法确认上次撤销是否完成")
            except (OSError, ValueError) as exc:
                result.errors.append(f"撤销进度不确定,请人工核对: {exc}")
                return result
        data["undo_remaining"] = remaining
        data["undo_pending"] = None
        try:
            store.update_record_data("rename", record_id, data)
            for old_str in list(remaining):
                old, new = Path(old_str), Path(mapping[old_str])
                try:
                    if file_id(new) != identities[old_str]:
                        raise ValueError("文件已被替换,拒绝撤销")
                    if os.path.lexists(old):
                        raise FileExistsError(f"原路径已存在: {old}")
                except (OSError, ValueError) as exc:
                    result.errors.append(f"{new} → {old}: {exc}")
                    continue
                data["undo_pending"] = old_str
                store.update_record_data("rename", record_id, data)
                try:
                    rename_no_replace(new, old)
                except OSError as exc:
                    result.errors.append(f"{new} → {old}: {exc}")
                else:
                    result.successful[new] = old
                    remaining.remove(old_str)
                data["undo_pending"] = None
                store.update_record_data("rename", record_id, data)
            if not remaining:
                store.mark_undone("rename", record_id)
        except (OSError, ValueError, TimeoutError) as exc:
            result.history_error = (
                f"已反向重命名 {result.count} 个,撤销进度未保存;停止后续操作,请核对或重试: {exc}"
            )
    return result
