"""历史记录对话框:查看各工具操作历史(基于 JsonHistoryStore)。

工具的摘要展示来自统一工具登记(common/tool_registry):登记项提供
history_key/summary 回调,本对话框不按工具写摘要分支。rename 历史额外
提供「撤销」按钮(既有特例):由核心验证记录并持久化逐项恢复进度;
其余工具操作不可逆，仅展示记录。
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common import tool_registry
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.batch_rename import FileRenameService
from file_toolbox.gui.rename_undo import match_selection

if TYPE_CHECKING:
    from file_toolbox.gui.dialogs.rename_tab import FileRenamerDialog


def _summary_label(tool: str, data: dict[str, Any]) -> str:
    """薄兼容入口:按历史键查登记,摘要由登记回调产生(新工具零改动)。"""
    if not isinstance(data, dict):
        return "记录数据无效"
    spec = tool_registry.spec_by_history_key(tool)
    if spec is not None and spec.summary is not None:
        return spec.summary(data)
    return str(data)[:40]


class HistoryDialog(QDialog):
    """历史记录查看对话框。传入 JsonHistoryStore 与工具名。

    tool == "rename" 时额外显示「撤销」按钮(反向重命名),撤销执行由核心
    校验并恢复尚未撤销的文件;该特例不随登记泛化。
    """

    def __init__(
        self, history_store: JsonHistoryStore, tool: str = "rename", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"历史记录 - {tool}")
        self.resize(560, 440)
        self._history = history_store
        self._tool = tool
        # rename 专属撤销(既有特例):由核心校验并恢复尚未撤销的文件。
        self._undoable = tool == "rename"
        self.rename_page: FileRenamerDialog | None = None

        layout = QVBoxLayout(self)
        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        layout.addWidget(self.list_widget)

        # 撤销按钮仅 rename 可见(专属特例:反向重命名恢复剩余文件)。
        self.btn_undo = QPushButton("撤销选中项(反向重命名)")
        self.btn_undo.setVisible(self._undoable)
        self.btn_undo.clicked.connect(self._undo_selected)
        layout.addWidget(self.btn_undo)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._load()

    def _load(self) -> None:
        self.list_widget.clear()
        records = self._history.get_records(self._tool, limit=0)
        if not records:
            self.list_widget.addItem("(无历史记录)")
            self.btn_undo.setEnabled(False)
            return
        self.btn_undo.setEnabled(self._undoable)
        for r in reversed(records):
            undone = "[已撤销] " if r.get("undone") else ""
            summary = _summary_label(self._tool, r.get("data", {}))
            label = f"#{r['id']}  {r['timestamp'][:19]}  {summary}  {undone}"
            item = QListWidgetItem(label)
            # 存记录 id,供撤销使用
            item.setData(0x0100, r["id"])
            self.list_widget.addItem(item)

    def _undo_selected(self) -> None:
        """恢复选中记录的剩余文件;全部完成后才标记已撤销。"""
        if not self._undoable:
            return
        item = self.list_widget.currentItem()
        if item is None:
            QMessageBox.information(self, "提示", "请先选择一条记录。")
            return
        rid = item.data(0x0100)
        if rid is None:
            return
        record = self._history.get_record(self._tool, rid)
        if record is None:
            QMessageBox.warning(self, "错误", "找不到该记录。")
            return
        data = record.get("data", {})
        rename_map = data.get("rename_map", {}) if isinstance(data, dict) else {}
        if not isinstance(rename_map, dict) or not rename_map:
            QMessageBox.information(self, "提示", "该记录无可撤销的映射。")
            return

        if record.get("undone"):
            QMessageBox.information(self, "提示", "该记录已经撤销。")
            return

        remaining = data.get("undo_remaining", list(rename_map))
        count = len(remaining) if isinstance(remaining, list) else len(rename_map)
        reply = QMessageBox.question(
            self,
            "确认撤销",
            f"将尝试把剩余 {count} 个文件改回原名。仅恢复可确认归属且原路径未被占用的文件。继续?",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # 确认框内也可能启动预览。直到任务真实结束，才允许在同一份清单上撤销。
        page = self.rename_page
        if page is not None and not page.can_undo_rename():
            QMessageBox.information(
                self, "暂时无法撤销", "请等重命名页的任务结束或页面恢复可用后，再次选择撤销。"
            )
            return
        # Windows 短名和目录别名只能在文件仍在原处时核实。
        selection = None
        if page is not None and isinstance(remaining, list):
            targets = (
                Path(rename_map[key])
                for key in remaining
                if isinstance(key, str) and isinstance(rename_map.get(key), str)
            )
            selection = match_selection(page.selected_files, targets)
        svc = FileRenameService(self._history)
        outcome = svc.undo_record(rid)
        count, errors = outcome.count, outcome.messages
        msg = f"已反向重命名 {count} 个文件。"
        if page is not None and selection is not None:
            notice = page.apply_history_undo(selection, outcome)
            if notice:
                msg += "\n" + notice
        if errors:
            msg += "\n部分失败:\n" + "\n".join(errors)
        QMessageBox.information(self, "撤销结果", msg)
        self._load()
