"""ReplaceController —— 内容替换 Tab 的视图层格式化(操作标签、历史行展示)。

不 import PySide6 —— 与 pdf/mkdir/invoice 三控制器对齐,纯 Python 可无 Qt 单测。
历史记录构建已下沉 ContentReplaceService(本控制器不含 build_history_record)。
"""

from __future__ import annotations

from typing import Any

from file_toolbox.gui.controllers.operation_params import describe_replacement


class ReplaceController:
    """内容替换 Tab 的视图层格式化(纯 Python)。

    - format_op_label:单个操作 -> 操作列表展示文本(替代 replace_tab._refresh_op_list 内联)。
    - format_history_line:历史记录 -> 一行展示文本(替代 replace_tab._show_history 内联)。
    """

    def format_op_label(self, op: dict[str, object]) -> str:
        params = op.get("params")
        return describe_replacement(
            params if isinstance(params, dict) else {}, regex=op.get("type") == "regex_replace"
        )

    def format_history_line(self, record: dict[str, Any]) -> str:
        """历史记录 -> 一行展示文本(与 replace_tab._show_history 内联格式一致)。

        格式:"#<id> <timestamp[:19]>  <首个文件>"(取 files 列表首项)。
        """
        rid = record.get("id", "?")
        ts = str(record.get("timestamp", ""))[:19]
        data = record.get("data")
        files = data.get("files") if isinstance(data, dict) else None
        first = str(files[0]) if isinstance(files, list) and files else "无文件"
        return f"#{rid} {ts}  {first}"


__all__ = ["ReplaceController"]
