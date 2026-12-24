################################################################################
## 手写 UI 布局(HANDMADE,无 .ui 源)。
##
## Excel 合并 Tab 的纯布局代码:一个 Ui_* 类,setupUi 构建控件树。
## 业务逻辑(信号连接/合并/结果展示)留在 dialogs/excel_merge_tab.py。
##
## 本文件在 scripts/regen_ui.py 的 HANDMADE 白名单中:无 .ui、不走
## pyside6-uic 再生,regen/check 不会生成、覆盖或比对本文件;新增 .ui
## 也不会自动接管(要改走 .ui 生成链路须先更新 regen_ui.py 登记)。
## 本文件与仓库普通代码一样遵守 Ruff/mypy 规则,由人工维护。
################################################################################
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.gui.file_models import FileTableModel

# 结果表格列头(与合并结果字段一一对应;放此处供 setupUi 与测试共用)
HEADERS = ["文件", "工作表", "合并后名称", "状态"]

# 选项下拉框文案(索引 -> 常量值的映射见 controllers/excel_merge_controller.py)
NAMING_LABELS = ["文件名-工作表名", "保留原名(冲突自动加序号)"]
MODE_LABELS = ["值(公式取计算结果)", "公式(跨表引用随表名重定向)"]


class Ui_ExcelMergeDialog:
    """Excel 合并 Tab 的 UI 构建器(setupUi 模式,与其他 Tab 一致)。"""

    def setupUi(self, ExcelMergeDialog: QWidget) -> None:
        if not ExcelMergeDialog.objectName():
            ExcelMergeDialog.setObjectName("ExcelMergeDialog")

        layout = QVBoxLayout(ExcelMergeDialog)
        layout.setObjectName("verticalLayout_main")

        # ---- 文件选择行 ----
        file_row = QHBoxLayout()
        file_row.setObjectName("horizontalLayout_files")

        self.btn_add_files = QPushButton("添加文件", ExcelMergeDialog)
        self.btn_add_files.setObjectName("btn_add_files")
        file_row.addWidget(self.btn_add_files)

        self.btn_add_folder = QPushButton("添加文件夹", ExcelMergeDialog)
        self.btn_add_folder.setObjectName("btn_add_folder")
        file_row.addWidget(self.btn_add_folder)

        self.btn_clear = QPushButton("清空", ExcelMergeDialog)
        self.btn_clear.setObjectName("btn_clear")
        file_row.addWidget(self.btn_clear)

        file_row.addStretch(1)
        layout.addLayout(file_row)

        self.list_files = QListView(ExcelMergeDialog)
        self.list_files.setObjectName("list_files")
        layout.addWidget(self.list_files)

        # ---- 选项行(命名 / 内容模式 / 隐藏工作表) ----
        opt_row = QHBoxLayout()
        opt_row.setObjectName("horizontalLayout_options")

        opt_row.addWidget(QLabel("工作表命名:", ExcelMergeDialog))

        self.cmb_naming = QComboBox(ExcelMergeDialog)
        self.cmb_naming.setObjectName("cmb_naming")
        self.cmb_naming.addItems(NAMING_LABELS)
        self.cmb_naming.setCurrentIndex(0)
        opt_row.addWidget(self.cmb_naming)

        opt_row.addWidget(QLabel("内容:", ExcelMergeDialog))

        self.cmb_mode = QComboBox(ExcelMergeDialog)
        self.cmb_mode.setObjectName("cmb_mode")
        self.cmb_mode.addItems(MODE_LABELS)
        self.cmb_mode.setCurrentIndex(0)
        self.cmb_mode.setToolTip(
            "选「值」会取上次保存的计算结果，未缓存的公式将留空。\n"
            "选「公式」会把同一文件内的直接跨工作表引用改到合并后的工作表名。\n"
            "含未选的隐藏表引用、失效引用或无法确认去向的 INDIRECT 等公式时，跳过该文件并注明位置。"
        )
        opt_row.addWidget(self.cmb_mode)

        self.chk_hidden = QCheckBox("包含隐藏工作表", ExcelMergeDialog)
        self.chk_hidden.setObjectName("chk_hidden")
        opt_row.addWidget(self.chk_hidden)

        opt_row.addStretch(1)
        layout.addLayout(opt_row)

        # ---- 输出目录行 ----
        out_row = QHBoxLayout()
        out_row.setObjectName("horizontalLayout_output")

        out_row.addWidget(QLabel("输出目录:", ExcelMergeDialog))

        self.edit_outdir = QLineEdit(ExcelMergeDialog)
        self.edit_outdir.setObjectName("edit_outdir")
        self.edit_outdir.setPlaceholderText("留空沿用上次目录，失效时用首个源文件所在目录")
        out_row.addWidget(self.edit_outdir)

        self.btn_browse = QPushButton("浏览", ExcelMergeDialog)
        self.btn_browse.setObjectName("btn_browse")
        out_row.addWidget(self.btn_browse)
        self.btn_check_dir = QPushButton("核对去向", ExcelMergeDialog)
        self.btn_check_dir.setObjectName("btn_check_dir")
        self.btn_check_dir.setToolTip("查看将使用的目录和选择依据，不写入文件")
        out_row.addWidget(self.btn_check_dir)

        layout.addLayout(out_row)

        # ---- 操作按钮行 ----
        btn_row = QHBoxLayout()
        btn_row.setObjectName("horizontalLayout_buttons")

        self.btn_merge = QPushButton("开始合并", ExcelMergeDialog)
        self.btn_merge.setObjectName("btn_merge")
        btn_row.addWidget(self.btn_merge)

        self.lbl_status = QLabel("就绪", ExcelMergeDialog)
        self.lbl_status.setObjectName("lbl_status")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_status.setWordWrap(True)
        btn_row.addWidget(self.lbl_status, 1)

        layout.addLayout(btn_row)

        # ---- 结果表格 ----
        self.table = QTableView(ExcelMergeDialog)
        self.table.setObjectName("table")
        self.table.setModel(FileTableModel(list(HEADERS), self.table))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, stretch=1)
