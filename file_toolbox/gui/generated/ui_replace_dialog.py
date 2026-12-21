"""内容替换手写布局，登记为 scripts/regen_ui.py 中的 HANDMADE。"""

from PySide6.QtWidgets import QCheckBox, QWidget

from file_toolbox.gui.operation_workspace import OperationWorkspace, button


class Ui_ContentReplaceDialog(OperationWorkspace):
    def setupUi(self, dialog: QWidget) -> None:
        dialog.setObjectName("ContentReplaceDialog")
        self._setup(
            dialog,
            title="批量替换内容",
            action="执行替换",
            headers=["文件名", "匹配数", "文件大小", "写入格式", "状态"],
            fixed={1: "000000", 2: "000.00 MB", 3: "写入格式"},
        )
        self.groupBox_operations.setTitle("替换规则")
        self.btn_simple_replace = button("btn_simple_replace", "文本替换")
        self.btn_regex_replace = button("btn_regex_replace", "正则替换")
        self.add_rules.addWidget(self.btn_simple_replace, 0, 0)
        self.add_rules.addWidget(self.btn_regex_replace, 0, 1)
        self.chk_keep_new_format = QCheckBox("升级 DOC、XLS 并移除旧格式原件")
        self.chk_keep_new_format.setObjectName("chk_keep_new_format")
        self.chk_keep_new_format.setToolTip(
            "成功替换后将 .doc 转为 .docx、.xls 转为 .xlsx，并移除旧格式原件。已有同名新文件时跳过。"
        )
        self.options.addWidget(self.chk_keep_new_format)
