"""批量预览、替换和转换共用的 Excel 非交互打开方式。"""

from pathlib import Path
from typing import Any

from file_toolbox.common.office_session import open_office_document


def open_batch_workbook(app: Any, path: Path, *, read_only: bool) -> Any:
    import pythoncom

    # pywin32 动态分派可能丢掉可选参数空位后的值。按 Workbooks.Open 的顺序
    # 连续传至 IgnoreReadOnlyRecommended。用 VT_EMPTY 留空 UpdateLinks 和 Format，
    # 两个空字符串分别表示本次操作不提供打开密码和修改密码。
    return open_office_document(
        app, "Workbooks", path, pythoncom.Empty, read_only, pythoncom.Empty, "", "", True
    )
