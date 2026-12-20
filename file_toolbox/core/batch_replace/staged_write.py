"""替换前暂存完整内容，认领原文件后复查版本，提交失败时归还原件。"""

import logging
import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkdtemp, mkstemp

from file_toolbox.common.file_utils import verify_file_version
from file_toolbox.core.rename_execution import rename_no_replace

_LOGGER = logging.getLogger(__name__)


def _discard_copy(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        _LOGGER.warning("未能清理暂存副本 %s: %s", path, error)


def _replace_file(source: Path, staged: Path, backup: Path) -> None:
    """Windows 用 ReplaceFileW 保留 ACL 和命名流，其他平台保留文件权限。"""
    if sys.platform != "win32":
        shutil.copymode(source, staged)
        rename_no_replace(source, backup)
        rename_no_replace(staged, source)
        return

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
def staged_file(parent: Path, suffix: str) -> Iterator[Path]:
    fd, name = mkstemp(prefix=".ft-", suffix=suffix, dir=parent)
    os.close(fd)
    path = Path(name)
    try:
        yield path
    except BaseException as error:
        try:
            path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            raise OSError(f"{error}；暂存文件清理失败: {path} ({cleanup_error})") from error
        raise
    else:
        _discard_copy(path)


def publish(source: Path, staged: Path, target: Path, expected: os.stat_result) -> None:
    # 取得原路径上实际的文件再核对版本；排他发布不会覆盖后来出现的文件。
    recovery = Path(mkdtemp(prefix=".ft-original-", dir=source.parent))
    held = recovery / f"captured{source.suffix}"
    backup = recovery / f"original{source.suffix}"
    kind = "工作簿" if source.suffix.lower() == ".xls" else "文件"
    try:
        rename_no_replace(source, held)
        try:
            current = held.stat(follow_symlinks=False)
            verify_file_version(expected, current, f"保存期间原{kind}发生变化，已停止提交")
            # 1176/1177 可发生在 Win32 内部改名期间，必须传入恢复名。
            _replace_file(held, staged, backup)
            rename_no_replace(held, target)
            if target != source:
                # 格式升级需移除旧格式。删除被拒绝时，保留新文件并恢复原路径。
                try:
                    backup.unlink()
                except OSError as error:
                    raise OSError(
                        f"已生成 {target}，无法删除旧格式文件 {source}: {error}"
                    ) from error
        except BaseException as error:
            original = backup if backup.exists() else held
            try:
                rename_no_replace(original, source)
            except OSError as restore_error:
                raise OSError(f"提交失败（{error}），原{kind}保存在 {original}") from restore_error
            if original == backup:
                _discard_copy(held)
            raise
        if target == source:
            _discard_copy(backup)
    finally:
        try:
            if not any(recovery.iterdir()):
                recovery.rmdir()
        except OSError as error:
            _LOGGER.warning("未能清理原件恢复目录 %s: %s", recovery, error)
