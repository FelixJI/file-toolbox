"""BIFF8 工作簿暂存、原生转存和排他发布。"""

import logging
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import mkdtemp, mkstemp
from typing import Any

from file_toolbox.common.office_session import office_document
from file_toolbox.core.batch_replace.handlers.biff_print_layout import (
    HeaderChanges,
    patch_print_layout,
)
from file_toolbox.core.rename_execution import rename_no_replace

_LOGGER = logging.getLogger(__name__)


def _discard_copy(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        _LOGGER.warning("未能清理工作簿副本 %s: %s", path, error)


def _replace_file(source: Path, staged: Path, backup: Path) -> None:
    """使用系统 ReplaceFileW 的原生参数顺序，保留原文件的 ACL 和命名流。"""
    import ctypes
    from ctypes import wintypes

    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    replace.restype = wintypes.BOOL
    if not replace(str(source), str(staged), str(backup), 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _staged_file(parent: Path, suffix: str) -> Iterator[Path]:
    fd, name = mkstemp(prefix=".ft-", suffix=suffix, dir=parent)
    os.close(fd)
    path = Path(name)
    try:
        yield path
    finally:
        _discard_copy(path)


def _save_as_xlsx(app: Any, edited: Path, output: Path) -> None:
    security = app.AutomationSecurity
    try:
        app.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
        with office_document(
            app, "Workbooks", edited, ReadOnly=True, UpdateLinks=0, AddToMru=False, CorruptLoad=0
        ) as book:
            book.SaveAs(str(output.absolute()), FileFormat=51)
        if output.stat().st_size == 0:
            raise OSError("Excel 未生成有效的升级文件")
    finally:
        app.AutomationSecurity = security


def save_with_print_layout(
    app: Any,
    book: Any,
    source: Path,
    upgrade_target: Path | None,
    changes: HeaderChanges,
    close: Callable[[], None],
    check: Callable[[], None],
    original: os.stat_result,
) -> None:
    if book.ReadOnly or book.MultiUserEditing:
        raise PermissionError("只读或共享编辑的工作簿不能替换打印字段")
    if book.HasPassword or book.WriteReserved:
        raise PermissionError("受密码保护的工作簿不能直接替换打印字段")
    if source.is_symlink() and upgrade_target is not None:
        raise OSError("升级含打印字段的符号链接前请直接选择目标工作簿")
    source = source.resolve(strict=True)
    with ExitStack() as files:
        edited = files.enter_context(_staged_file(source.parent, ".xls"))
        book.SaveCopyAs(str(edited))
        check()
        patch_print_layout(edited, changes, reopening=upgrade_target is not None)
        check()
        staged = edited
        if upgrade_target is not None:
            staged = files.enter_context(_staged_file(source.parent, ".xlsx"))
            _save_as_xlsx(app, edited, staged)
        close()
        check()
        _publish(source, staged, upgrade_target or source, original)


def _publish(source: Path, staged: Path, target: Path, expected: os.stat_result) -> None:
    # 取得原路径上实际的文件再核对版本；排他发布不会覆盖后来出现的文件。
    recovery = Path(mkdtemp(prefix=".ft-original-", dir=source.parent))
    held = recovery / "captured.xls"
    backup = recovery / "original.xls"
    try:
        rename_no_replace(source, held)
        try:
            current = held.stat()
            if not os.path.samestat(expected, current) or (
                expected.st_mtime_ns,
                expected.st_size,
            ) != (current.st_mtime_ns, current.st_size):
                raise OSError("保存期间原工作簿发生变化，已停止提交")
            # 1176/1177 可发生在 Win32 内部改名期间，必须传入恢复名。
            _replace_file(held, staged, backup)
            rename_no_replace(held, target)
        except BaseException as error:
            original = backup if backup.exists() else held
            try:
                rename_no_replace(original, source)
            except OSError as restore_error:
                raise OSError(f"提交失败: {error}；原工作簿保存在 {original}") from restore_error
            if original == backup:
                _discard_copy(held)
            raise
        _discard_copy(backup)
    finally:
        try:
            if not any(recovery.iterdir()):
                recovery.rmdir()
        except OSError as error:
            _LOGGER.warning("未能清理工作簿恢复目录 %s: %s", recovery, error)
