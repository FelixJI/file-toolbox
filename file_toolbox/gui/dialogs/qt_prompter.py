"""重命名和替换共用的 Qt 输入窗口。取消通过 PromptCancelled 传回控制器。"""

from __future__ import annotations

from PySide6.QtWidgets import QDialog, QInputDialog, QWidget

from file_toolbox.gui.controllers.operation_params import PromptCancelled
from file_toolbox.gui.dialogs.replacement_editor import ReplacementEditor


class QInputDialogPrompter:
    """Prompter 的 QInputDialog 实现。parent 用于弹窗的模态父控件。"""

    def __init__(self, parent: QWidget | None = None):
        self._parent = parent

    def get_replacement(
        self, *, regex: bool, find: str, replacement: str | None, case_sensitive: bool
    ) -> tuple[str, str, bool]:
        editor = ReplacementEditor(
            self._parent,
            regex=regex,
            find=find,
            replacement=replacement,
            case_sensitive=case_sensitive,
        )
        try:
            if editor.exec() != QDialog.DialogCode.Accepted:
                raise PromptCancelled
            return editor.values()
        finally:
            editor.deleteLater()

    def get_text(self, title: str, label: str, text: str = "") -> str:
        result, ok = QInputDialog.getText(self._parent, title, label, text=text)
        if not ok:
            raise PromptCancelled
        return result

    def get_int(
        self, title: str, label: str, value: int = 0, minimum: int = 0, maximum: int = 99
    ) -> int:
        result, ok = QInputDialog.getInt(
            self._parent, title, label, value=value, minValue=minimum, maxValue=maximum
        )
        if not ok:
            raise PromptCancelled
        return result

    def get_item(
        self, title: str, label: str, items: list[str], current: int = 0, editable: bool = False
    ) -> str:
        result, ok = QInputDialog.getItem(
            self._parent, title, label, items, current, editable=editable
        )
        if not ok:
            raise PromptCancelled
        return result
