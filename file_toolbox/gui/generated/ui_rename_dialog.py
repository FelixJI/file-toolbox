"""批量重命名手写布局，登记为 scripts/regen_ui.py 中的 HANDMADE。"""

from PySide6.QtWidgets import QWidget

from file_toolbox.gui.operation_workspace import OperationWorkspace, button


class Ui_FileRenamerDialog(OperationWorkspace):
    def setupUi(self, dialog: QWidget) -> None:
        dialog.setObjectName("FileRenamerDialog")
        self._setup(
            dialog,
            title="批量重命名文件",
            action="执行重命名",
            headers=["原文件名", "新文件名", "大小", "修改时间", "状态"],
            fixed={2: "000.00 MB", 3: "0000-00-00 00:00:00"},
        )
        self.groupBox_operations.setTitle("重命名规则")
        self.label_file_filter.setText("只修改文件名，保留扩展名。可按住 Ctrl 或 Shift 多选文件。")
        self.btn_add_prefix = button("btn_add_prefix", "添加前缀")
        self.btn_add_suffix = button("btn_add_suffix", "添加后缀")
        self.btn_add_number = button("btn_add_number", "添加序号")
        self.btn_add_date = button("btn_add_date", "添加日期")
        self.btn_replace_text = button("btn_replace_text", "替换文本")
        self.btn_regex_replace = button("btn_regex_replace", "正则替换")
        self.btn_delete_chars = button("btn_delete_chars", "删除字符")
        for index, control in enumerate(
            (
                self.btn_add_prefix,
                self.btn_add_suffix,
                self.btn_add_number,
                self.btn_add_date,
                self.btn_replace_text,
                self.btn_regex_replace,
                self.btn_delete_chars,
            )
        ):
            self.add_rules.addWidget(control, index // 4, index % 4, 1, 2 if index == 6 else 1)

        self.btn_load_template = button("btn_load_template", "加载模板")
        self.btn_save_template = button("btn_save_template", "保存模板")
        self.options.addWidget(self.btn_load_template)
        self.options.addWidget(self.btn_save_template)
        self.btn_replan = button("btn_replan", "重新规划整批")
        self.btn_replan.setToolTip("结束当前补做，按现在的文件和规则重新预览，包含已完成的文件")
        self.btn_replan.hide()
        self.options.addWidget(self.btn_replan)
