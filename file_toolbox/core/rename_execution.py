"""重命名结果与可重试撤销;只对已证实成功的文件建立恢复记录。"""

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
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
    verified_in_place: set[str] = field(default_factory=set)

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
    paths: Iterable[Path],
    cancel_check: Callable[[], bool] | None = None,
    *,
    require_existing_parent: bool = False,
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
                    folders[key] = path_spelling(
                        str(parent.resolve(strict=require_existing_parent))
                    )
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
) -> PathMap[PlanEntry]:
    """对直接提交的映射重新核对来源和目标。"""
    return plan_sources(mapping, lambda _, path: (mapping[path], None), cancel_check)


def plan_sources(
    sources: Iterable[Path],
    destination: Callable[[int, Path], tuple[Path, Path | None]],
    cancel_check: Callable[[], bool] | None = None,
    *,
    unresolved: set[str] | None = None,
) -> PathMap[PlanEntry]:
    """先确认普通文件，再计算目标和实际可改名行之间的冲突。"""
    result = PathMap[PlanEntry]()
    for index, source in enumerate(sources):
        if cancel_check and cancel_check():
            return PathMap()
        if unresolved and str(source) in unresolved:
            result[source] = PlanEntry(
                source, PlanState.INVALID, "选定时无法确认源文件，请核对后再试"
            )
            continue
        # 预览信息、普通文件检查和执行前版本复核共用此读数。不借用链接所指文件名。
        try:
            info = source.stat(follow_symlinks=False)
        except (OSError, ValueError) as exc:
            result[source] = PlanEntry(source, PlanState.INVALID, f"无法读取文件（{exc}）")
            continue
        if not stat.S_ISREG(info.st_mode):
            result[source] = PlanEntry(source, PlanState.INVALID, "仅支持普通文件", info)
            continue
        try:
            target, original = destination(index, source)
        except Exception as exc:
            result[source] = PlanEntry(source, PlanState.INVALID, str(exc), info)
            continue

        detail = ""
        if not _same_parent(source, target):
            state, detail = PlanState.INVALID, "仅支持同目录内的重命名"
        elif path_key(source) == path_key(target):
            state = PlanState.NOOP
        elif (
            not target.name
            or any(c in target.name for c in "\\/:\x00")
            or (os.name == "nt" and os.path.isreserved(target.name))
        ):
            state, detail = PlanState.INVALID, "仅支持同目录内普通文件的有效文件名"
        elif os.path.lexists(target):
            # 直接执行没有预览中的原名。遇到已有目标时核实是否是原件的长名。
            if original is None:
                try:
                    original = source_spelling(source)
                except (OSError, ValueError):
                    original = None  # 未确认时仍拒绝已有目标。
            if original is not None and path_key(original) == path_key(target):
                state = PlanState.NOOP
            else:
                state, detail = PlanState.CONFLICT, "目标已存在"
        else:
            state = PlanState.READY
        alias = original if original is not None and original.name != source.name else None
        result[source] = PlanEntry(target, state, detail, info, disk_source=alias)

    conflicts = conflicting_paths(
        (row.target for row in result.values() if row.state == PlanState.READY), cancel_check
    )
    if conflicts is None:
        return PathMap()
    if conflicts:
        for source, row in result.items():
            if cancel_check and cancel_check():
                return PathMap()
            if row.state == PlanState.READY and (reason := conflicts.get(str(row.target))):
                result[source] = replace(row, state=PlanState.CONFLICT, detail=reason)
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

        def verify_current(source: Path, key: str) -> None:
            if file_id(source) != identities[key]:
                raise ValueError("文件已被替换,拒绝撤销")

        rejected: set[str] = set()

        def check_stopped(keys: Iterable[str]) -> None:
            """写入中断时只读核实后续选择，避免把已换件的路径留给下一次预览。"""
            for key in keys:
                source = Path(mapping[key])
                if key in rejected:
                    continue
                try:
                    verify_current(source, key)
                except (OSError, ValueError):
                    rejected.add(key)
                    result.verified_in_place.discard(str(source))
                else:
                    result.verified_in_place.add(str(source))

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
                rejected.add(pending)
                check_stopped(remaining)
                result.errors.append(f"撤销进度不确定,请人工核对: {exc}")
                return result
        data["undo_remaining"] = remaining
        data["undo_pending"] = None
        try:
            store.update_record_data("rename", record_id, data)
            for old_str in list(remaining):
                old, new = Path(old_str), Path(mapping[old_str])
                try:
                    verify_current(new, old_str)
                except (OSError, ValueError) as exc:
                    rejected.add(old_str)
                    result.errors.append(f"{new} → {old}: {exc}")
                    continue
                if os.path.lexists(old):
                    result.verified_in_place.add(str(new))
                    result.errors.append(f"{new} → {old}: 原路径已存在: {old}")
                    continue
                data["undo_pending"] = old_str
                store.update_record_data("rename", record_id, data)
                try:
                    # 写进度期间来源可能已变化，实际移动前再次核对同一条历史。
                    verify_current(new, old_str)
                    rename_no_replace(new, old)
                except (OSError, ValueError) as exc:
                    check_stopped([old_str])
                    result.errors.append(f"{new} → {old}: {exc}")
                else:
                    result.successful[new] = old
                    remaining.remove(old_str)
                data["undo_pending"] = None
                store.update_record_data("rename", record_id, data)
            if not remaining:
                store.mark_undone("rename", record_id)
        except (OSError, ValueError, TimeoutError) as exc:
            check_stopped(remaining)
            result.history_error = (
                f"已反向重命名 {result.count} 个,撤销进度未保存;停止后续操作,请核对或重试: {exc}"
            )
    return result
