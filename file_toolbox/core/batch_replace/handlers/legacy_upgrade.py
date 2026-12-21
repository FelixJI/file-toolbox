"""在发布新格式文件前保留旧格式文件和任何既有目标。"""

import os
from collections.abc import Callable
from pathlib import Path

from file_toolbox.core.batch_replace.staged_write import publish, staged_file
from file_toolbox.core.batch_replace.types import LEGACY_UPGRADES


def legacy_upgrade_target(source: Path) -> Path | None:
    """在打开旧文档之前检查同名的新格式文件。"""
    suffix = LEGACY_UPGRADES.get(source.suffix.lower())
    if not suffix:
        return None
    target = source.with_suffix(suffix)
    if target.exists(follow_symlinks=False):
        raise FileExistsError(f"目标文件已存在: {target}")
    return target


def upgrade_legacy_file(
    source: Path,
    target: Path,
    save: Callable[[str], None],
    close: Callable[[], None],
    check_cancel: Callable[[], None],
    original: os.stat_result,
) -> None:
    """在 Office 关闭暂存文档后以目标原名发布，然后清理旧格式。"""
    # 保持与最终文件相同的父目录，保留 Office 相对链接的解析基准。
    with staged_file(target.parent, target.suffix) as staged:
        try:
            save(str(staged.absolute()))
        except Exception as error:
            try:
                close()
            except Exception as close_error:
                raise RuntimeError(f"{error}；关闭 Office 文档失败: {close_error}") from error
            raise
        else:
            close()
        check_cancel()
        if not staged.is_file() or staged.stat().st_size == 0:
            raise OSError(f"Office 未生成有效的转换文件: {target}")
        try:
            publish(source, staged, target, original)
        except FileExistsError as error:
            raise FileExistsError(f"目标文件已存在: {target}") from error
