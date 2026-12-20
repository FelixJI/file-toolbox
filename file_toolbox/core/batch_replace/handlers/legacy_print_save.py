"""BIFF8 工作簿暂存、原生转存和排他发布。"""

import os
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from file_toolbox.common.office_session import office_document
from file_toolbox.core.batch_replace.handlers.biff_print_layout import (
    HeaderChanges,
    patch_print_layout,
)
from file_toolbox.core.batch_replace.staged_write import publish, staged_file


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
        edited = files.enter_context(staged_file(source.parent, ".xls"))
        book.SaveCopyAs(str(edited))
        check()
        patch_print_layout(edited, changes, reopening=upgrade_target is not None)
        check()
        staged = edited
        if upgrade_target is not None:
            staged = files.enter_context(staged_file(source.parent, ".xlsx"))
            _save_as_xlsx(app, edited, staged)
        close()
        check()
        publish(source, staged, upgrade_target or source, original)
