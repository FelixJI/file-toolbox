"""RenameController —— 重命名 Tab 的视图层格式化(操作标签、历史行展示)。

不 import PySide6 —— 与 pdf/mkdir/invoice 三控制器对齐,纯 Python 可无 Qt 单测。
历史记录构建已下沉 FileRenameService(本控制器不含 build_history_record)。
"""

from __future__ import annotations

from typing import Any

from file_toolbox.core.batch_rename import OperationType
from file_toolbox.gui.controllers.operation_params import describe_replacement


class RenameController:
    """重命名 Tab 的视图层格式化(纯 Python)。

    - OP_LABELS:操作类型 -> 中文标签(操作列表展示、模板描述共用)。
    - op_label:取单个操作的中文标签(未知类型回退为 type 字符串)。
    - format_history_line:历史记录 -> 一行展示文本(替代 rename_tab._show_history 内联)。
    """

    # 操作类型 -> 中文标签(从 rename_tab._OP_LABELS 迁入,操作列表展示、模板描述共用)
    OP_LABELS: dict[str, str] = {
        OperationType.ADD_PREFIX.value: "添加前缀",
        OperationType.ADD_SUFFIX.value: "添加后缀",
        OperationType.REPLACE_TEXT.value: "替换字符",
        OperationType.REGEX_REPLACE.value: "正则替换",
        OperationType.ADD_NUMBER.value: "添加序号",
        OperationType.DELETE_CHARS.value: "删除字符",
        OperationType.ADD_DATE.value: "添加日期",
    }

    def op_label(self, op_type: object) -> str:
        """操作类型 -> 中文标签。op_type 非 str 或未知时回退为其字符串形式。"""
        op_type_str = op_type if isinstance(op_type, str) else str(op_type)
        return self.OP_LABELS.get(op_type_str, op_type_str)

    def format_op_label(self, op: dict[str, object]) -> str:
        kind = op.get("type")
        label = self.op_label(kind)
        params = op.get("params")
        if not isinstance(params, dict):
            return label
        match kind:
            case "replace_text" | "regex_replace":
                return describe_replacement(params, regex=kind == "regex_replace")
            case "add_prefix" | "add_suffix":
                return f"{label}  「{params.get('text', '')}」"
            case "delete_chars":
                value = params.get("value", "")
                if params.get("delete_type") == "text":
                    return f"删除文本  「{value}」"
                position = "末尾" if params.get("delete_type") == "suffix" else "开头"
                return f"删除{position} {value} 个字符"
            case "add_date":
                source = "修改日期" if params.get("source") == "file" else "当前日期"
                position = "开头" if params.get("position") == "start" else "末尾"
                return f"{position}添加{source}  {params.get('format', '%Y%m%d')}"
            case "add_number":
                position = "开头" if params.get("position") == "start" else "末尾"
                return f"{position}添加序号  从 {params.get('start', 1)} 开始，补足 {params.get('digits', 3)} 位"
            case _:
                return label

    def format_history_line(self, record: dict[str, Any]) -> str:
        """历史记录 -> 一行展示文本(与 rename_tab._show_history 内联格式一致)。

        格式:"#<id> <timestamp[:19]>  <n> 个文件"。
        """
        rid = record.get("id", "?")
        ts = str(record.get("timestamp", ""))[:19]
        # data 可能缺失或显式为 None(worker 写入 null):用 `or {}` 同时兜底两者,
        # 避免 None.get('rename_map') 抛 AttributeError 让历史列表整体崩溃。
        data = record.get("data") or {}
        n = len(data.get("rename_map", {}))
        return f"#{rid} {ts}  {n} 个文件"


__all__ = ["RenameController"]
