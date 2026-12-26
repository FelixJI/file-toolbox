################################################################################
## 手写 UI 布局(HANDMADE,无 .ui 源)。
##
## 发票识别 Tab 的纯布局代码:一个 Ui_* 类,setupUi 构建控件树。
## 业务逻辑(信号连接/解析/导出)留在 dialogs/invoice_tab.py。
##
## 本文件在 scripts/regen_ui.py 的 HANDMADE 白名单中:无 .ui、不走
## pyside6-uic 再生,regen/check 不会生成、覆盖或比对本文件;新增 .ui
## 也不会自动接管(要改走 .ui 生成链路须先更新 regen_ui.py 登记)。
## 本文件与仓库普通代码一样遵守 Ruff/mypy 规则,由人工维护。
################################################################################
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QRadioButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.gui.file_models import FileTableModel

# 表格列头(与 invoice 业务字段一一对应;放此处供 setupUi 与测试共用)
HEADERS = [
    "发票号码",
    "发票类型",
    "开票日期",
    "销售方",
    "购买方",
    "价税合计",
    "来源",
    "解析方式",
    "状态",
    "核对说明",
]


class Ui_InvoiceDialog:
    """发票识别 Tab 的 UI 构建器(setupUi 模式,与其他 Tab 一致)。"""

    def setupUi(self, InvoiceDialog: QWidget) -> None:
        if not InvoiceDialog.objectName():
            InvoiceDialog.setObjectName("InvoiceDialog")

        layout = QVBoxLayout(InvoiceDialog)
        layout.setObjectName("verticalLayout_main")

        # ---- 文件选择行 ----
        file_row = QHBoxLayout()
        file_row.setObjectName("horizontalLayout_files")

        self.btn_add_files = QPushButton("添加文件", InvoiceDialog)
        self.btn_add_files.setObjectName("btn_add_files")
        file_row.addWidget(self.btn_add_files)

        self.btn_add_folder = QPushButton("添加文件夹", InvoiceDialog)
        self.btn_add_folder.setObjectName("btn_add_folder")
        file_row.addWidget(self.btn_add_folder)

        self.btn_clear = QPushButton("清空", InvoiceDialog)
        self.btn_clear.setObjectName("btn_clear")
        file_row.addWidget(self.btn_clear)

        file_row.addStretch(1)
        layout.addLayout(file_row)

        self.list_files = QListView(InvoiceDialog)
        self.list_files.setObjectName("list_files")
        layout.addWidget(self.list_files)

        # ---- 选项行(格式 / 去重 / 输出目录) ----
        opt_row = QHBoxLayout()
        opt_row.setObjectName("horizontalLayout_options")

        opt_row.addWidget(QLabel("格式:", InvoiceDialog))

        self.rb_excel = QRadioButton("Excel", InvoiceDialog)
        self.rb_excel.setObjectName("rb_excel")
        self.rb_excel.setChecked(True)
        opt_row.addWidget(self.rb_excel)

        self.rb_json = QRadioButton("JSON", InvoiceDialog)
        self.rb_json.setObjectName("rb_json")
        opt_row.addWidget(self.rb_json)

        self.rb_both = QRadioButton("两者", InvoiceDialog)
        self.rb_both.setObjectName("rb_both")
        opt_row.addWidget(self.rb_both)

        # 单选按钮互斥:QButtonGroup(默认 autoExclusive=True 仅在同父控件内生效,
        # 这里显式分组确保语义清晰,与其他 Tab 的 QButtonGroup 用法一致)
        self.fmt_group = QButtonGroup(InvoiceDialog)
        for rb in (self.rb_excel, self.rb_json, self.rb_both):
            self.fmt_group.addButton(rb)

        opt_row.addWidget(QLabel("去重:", InvoiceDialog))

        self.cmb_dedupe = QComboBox(InvoiceDialog)
        self.cmb_dedupe.setObjectName("cmb_dedupe")
        self.cmb_dedupe.addItems(["不去重", "去重", "标色保留"])
        self.cmb_dedupe.setCurrentIndex(0)
        opt_row.addWidget(self.cmb_dedupe)

        opt_row.addStretch(1)
        layout.addLayout(opt_row)

        out_row = QHBoxLayout()
        out_row.addWidget(QLabel("输出目录:", InvoiceDialog))

        self.edit_outdir = QLineEdit(InvoiceDialog)
        self.edit_outdir.setObjectName("edit_outdir")
        self.edit_outdir.setPlaceholderText("留空沿用上次目录，失效时用首个源文件所在目录")
        out_row.addWidget(self.edit_outdir)

        self.btn_browse = QPushButton("浏览", InvoiceDialog)
        self.btn_browse.setObjectName("btn_browse")
        out_row.addWidget(self.btn_browse)
        self.btn_check_dir = QPushButton("核对去向", InvoiceDialog)
        self.btn_check_dir.setObjectName("btn_check_dir")
        self.btn_check_dir.setToolTip("查看将使用的目录和选择依据，不写入文件")
        out_row.addWidget(self.btn_check_dir)

        layout.addLayout(out_row)

        # ---- 操作按钮行 ----
        btn_row = QHBoxLayout()
        btn_row.setObjectName("horizontalLayout_buttons")

        self.btn_parse = QPushButton("开始解析", InvoiceDialog)
        self.btn_parse.setObjectName("btn_parse")
        btn_row.addWidget(self.btn_parse)

        self.btn_export = QPushButton("导出", InvoiceDialog)
        self.btn_export.setObjectName("btn_export")
        self.btn_export.setEnabled(False)
        btn_row.addWidget(self.btn_export)

        btn_row.addStretch(1)

        self.lbl_status = QLabel("就绪", InvoiceDialog)
        self.lbl_status.setObjectName("lbl_status")
        btn_row.addWidget(self.lbl_status)

        layout.addLayout(btn_row)

        # ---- 结果表格 ----
        self.table = QTableView(InvoiceDialog)
        self.table.setObjectName("table")
        self.table.setModel(FileTableModel(list(HEADERS), self.table))
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        metrics = self.table.fontMetrics()
        # 保留 20 位票号的尾数，说明列占用余下宽度；窄窗口允许水平滚动。
        self.table.setColumnWidth(0, metrics.horizontalAdvance("0" * 20) + 16)
        for column, chars in enumerate((9, 8, 8, 8, 7, 9, 6, 5, 14), 1):
            self.table.setColumnWidth(column, metrics.horizontalAdvance("票") * chars)
        header.setStretchLastSection(True)
        layout.addWidget(self.table, stretch=1)
