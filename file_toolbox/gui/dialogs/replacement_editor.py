"""文件名和文档内容共用的替换规则编辑器。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common.op_schema import regex_pattern_error
from file_toolbox.gui.operation_workspace import style_primary


class ReplacementEditor(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        *,
        regex: bool,
        find: str,
        replacement: str | None,
        case_sensitive: bool,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("正则替换" if regex else "文本替换")
        self._regex = regex
        self.resize(440, 226)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(14)
        fields = QFormLayout()
        fields.setHorizontalSpacing(14)
        fields.setVerticalSpacing(10)
        self.find_input = QLineEdit(find)
        self.find_input.setPlaceholderText(r"例如 (合同)-(\d+)" if regex else "要查找的文字")
        self.replacement = QLineEdit(replacement or "")
        self.replacement.setPlaceholderText(r"例如 \1（\2）" if regex else "替换后的文字")
        fields.addRow("正则表达式" if regex else "查找", self.find_input)
        fields.addRow("替换为", self.replacement)
        self.sensitive = QCheckBox("区分大小写")
        self.sensitive.setChecked(case_sensitive)
        self.delete_matches = QCheckBox("删除匹配内容")
        self.delete_matches.setChecked(replacement == "")
        options = QHBoxLayout()
        options.addWidget(self.sensitive)
        options.addWidget(self.delete_matches)
        options.addStretch()
        fields.addRow("", options)
        layout.addLayout(fields)
        self.hint = QLabel()
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        cancel = QPushButton("取消")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        self.save = QPushButton("保存规则")
        self.save.setDefault(True)
        style_primary(self.save)
        actions.addStretch()
        actions.addWidget(cancel)
        actions.addWidget(self.save)
        layout.addLayout(actions)
        self.setStyleSheet("""
            QLineEdit {
                padding: 6px 8px; border: 1px solid palette(mid); border-radius: 5px;
                background: palette(base); color: palette(text);
            }
            QLineEdit:focus { border-color: palette(highlight); }
            QLineEdit:disabled { background: palette(window); color: palette(placeholder-text); }
            QPushButton { min-width: 64px; padding: 5px 10px; }
        """)
        self.save.clicked.connect(self.accept)
        self.find_input.textChanged.connect(self._sync)
        self.replacement.textChanged.connect(self._sync)
        self.delete_matches.toggled.connect(self._sync)
        self._sync()
        self.find_input.selectAll()

    def _sync(self) -> None:
        deleting = self.delete_matches.isChecked()
        self.replacement.setEnabled(not deleting)
        self.save.setEnabled(
            bool(self.find_input.text().strip()) and (deleting or bool(self.replacement.text()))
        )
        self.hint.setText(
            "执行时会删除所有匹配的内容。"
            if deleting
            else "保存后可预览效果，确认执行时才会修改文件。"
        )

    def accept(self) -> None:
        if not self.save.isEnabled():
            return
        if self._regex:
            error = regex_pattern_error(
                self.find_input.text(), ignore_case=not self.sensitive.isChecked()
            )
            if error:
                self.hint.setText(error)
                self.find_input.setFocus()
                return
        super().accept()

    def values(self) -> tuple[str, str, bool]:
        replacement = "" if self.delete_matches.isChecked() else self.replacement.text()
        return self.find_input.text(), replacement, self.sensitive.isChecked()
