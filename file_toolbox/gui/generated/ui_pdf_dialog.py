################################################################################
## 手写 UI 布局(HANDMADE,无 .ui 源)。
##
## 批量生成 PDF Tab 的纯布局代码:一个 Ui_* 类,setupUi 构建控件树。
## 业务逻辑(信号连接/转换/进度)留在 dialogs/pdf_tab.py。
##
## 本文件在 scripts/regen_ui.py 的 HANDMADE 白名单中:无 .ui、不走
## pyside6-uic 再生,regen/check 不会生成、覆盖或比对本文件;新增 .ui
## 也不会自动接管(要改走 .ui 生成链路须先更新 regen_ui.py 登记)。
## 本文件与仓库普通代码一样遵守 Ruff/mypy 规则,由人工维护。
################################################################################
from pathlib import Path

from PySide6.QtCore import (
    QCoreApplication,
    QMetaObject,
    QModelIndex,
    QPersistentModelIndex,
    QSize,
    Qt,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpacerItem,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.gui.file_models import FileTableModel


class PdfResultTableModel(FileTableModel):
    """仍显示简短文件名；提示和无障碍文本说明实际输出路径。"""

    output_paths: dict[int, Path]

    def __init__(self, view: QTableView) -> None:
        super().__init__(["源文件", "输出", "大小", "状态"], view)
        self.output_paths = {}

    def data(
        self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        if (
            index.isValid()
            and index.column() in (0, 1)
            and role in (Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.AccessibleTextRole)
        ):
            path = (
                self.source_path(index.row())
                if index.column() == 0
                else self.output_paths.get(index.row())
            )
            if path is not None:
                return str(path)
        return super().data(index, role)


class Ui_PDFGeneratorDialog:
    def setupUi(self, PDFGeneratorDialog: QWidget) -> None:
        if not PDFGeneratorDialog.objectName():
            PDFGeneratorDialog.setObjectName("PDFGeneratorDialog")
        PDFGeneratorDialog.resize(900, 700)
        # 不设页级 setMinimumSize:嵌入 QTabWidget 后页最小尺寸会抬高整个主窗口的
        # 最小高度(曾为 800×600 → 全部 Tab 构造后主窗口最小高度被钉到 ~963px)。
        # 可收缩性交给各控件自身的 minimumSize 与布局推导。
        self.mainLayout = QVBoxLayout(PDFGeneratorDialog)
        self.mainLayout.setSpacing(6)
        self.mainLayout.setObjectName("mainLayout")
        self.mainLayout.setContentsMargins(9, 9, 9, 9)
        self.group_files = QGroupBox(PDFGeneratorDialog)
        self.group_files.setObjectName("group_files")
        self.filesLayout = QVBoxLayout(self.group_files)
        self.filesLayout.setObjectName("filesLayout")
        self.btnFileLayout = QHBoxLayout()
        self.btnFileLayout.setObjectName("btnFileLayout")
        self.btn_select_files = QPushButton(self.group_files)
        self.btn_select_files.setObjectName("btn_select_files")
        self.btn_select_files.setMinimumSize(QSize(100, 30))

        self.btnFileLayout.addWidget(self.btn_select_files)

        self.btn_select_folder = QPushButton(self.group_files)
        self.btn_select_folder.setObjectName("btn_select_folder")
        self.btn_select_folder.setMinimumSize(QSize(100, 30))

        self.btnFileLayout.addWidget(self.btn_select_folder)

        self.btn_clear_files = QPushButton(self.group_files)
        self.btn_clear_files.setObjectName("btn_clear_files")
        self.btn_clear_files.setMinimumSize(QSize(80, 30))

        self.btnFileLayout.addWidget(self.btn_clear_files)

        self.btn_open_sort = QPushButton("在 PDF 排序中打开", self.group_files)
        self.btn_open_sort.setObjectName("btn_open_sort")
        self.btn_open_sort.setToolTip("选中当前批次的一条成功结果，仅将其输出填入 PDF 排序")
        self.btn_open_sort.setEnabled(False)
        self.btnFileLayout.addWidget(self.btn_open_sort)

        self.horizontalSpacer_files = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.btnFileLayout.addItem(self.horizontalSpacer_files)

        self.label_status = QLabel(self.group_files)
        self.label_status.setObjectName("label_status")
        self.label_status.setStyleSheet("color: #666;")

        self.btnFileLayout.addWidget(self.label_status)

        self.filesLayout.addLayout(self.btnFileLayout)

        self.table_files = QTableView(self.group_files)
        self.results_model = PdfResultTableModel(self.table_files)
        self.table_files.setModel(self.results_model)
        self.table_files.setObjectName("table_files")
        self.table_files.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table_files.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_files.setAlternatingRowColors(True)
        self.table_files.setColumnWidth(0, 175)
        self.table_files.setColumnWidth(1, 175)
        self.table_files.setColumnWidth(2, 86)
        self.table_files.horizontalHeader().setStretchLastSection(True)
        self.table_files.setAcceptDrops(True)
        self.table_files.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)

        self.filesLayout.addWidget(self.table_files)
        self.label_sort_hint = QLabel(
            "交接到 PDF 排序要求输出文件名以 .pdf 结尾。", self.group_files
        )
        self.label_sort_hint.setWordWrap(True)
        self.label_sort_hint.hide()
        self.filesLayout.addWidget(self.label_sort_hint)

        self.mainLayout.addWidget(self.group_files, 1)

        self.group_settings = QGroupBox(PDFGeneratorDialog)
        self.group_settings.setObjectName("group_settings")
        self.settingsLayout = QVBoxLayout(self.group_settings)
        self.settingsLayout.setSpacing(8)
        self.settingsLayout.setObjectName("settingsLayout")
        self.typeLayout = QHBoxLayout()
        self.typeLayout.setObjectName("typeLayout")
        self.label_pdf_type = QLabel(self.group_settings)
        self.label_pdf_type.setObjectName("label_pdf_type")
        self.label_pdf_type.setMinimumSize(QSize(80, 0))

        self.typeLayout.addWidget(self.label_pdf_type)

        self.radio_type_editable = QRadioButton(self.group_settings)
        self.radio_type_editable.setObjectName("radio_type_editable")

        self.typeLayout.addWidget(self.radio_type_editable)

        self.radio_type_image = QRadioButton(self.group_settings)
        self.radio_type_image.setObjectName("radio_type_image")

        self.typeLayout.addWidget(self.radio_type_image)

        self.horizontalSpacer_type1 = QSpacerItem(
            30, 20, QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum
        )

        self.typeLayout.addItem(self.horizontalSpacer_type1)

        self.label_dpi = QLabel(self.group_settings)
        self.label_dpi.setObjectName("label_dpi")
        self.label_dpi.setEnabled(False)

        self.typeLayout.addWidget(self.label_dpi)

        self.combo_dpi = QComboBox(self.group_settings)
        self.combo_dpi.setObjectName("combo_dpi")
        self.combo_dpi.setEnabled(False)
        self.combo_dpi.setMinimumSize(QSize(100, 28))

        self.typeLayout.addWidget(self.combo_dpi)

        self.horizontalSpacer_type2 = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.typeLayout.addItem(self.horizontalSpacer_type2)

        self.settingsLayout.addLayout(self.typeLayout)

        self.engineLayout = QHBoxLayout()
        self.engineLayout.setObjectName("engineLayout")
        self.label_engine = QLabel(self.group_settings)
        self.label_engine.setObjectName("label_engine")
        self.label_engine.setMinimumSize(QSize(80, 0))

        self.engineLayout.addWidget(self.label_engine)

        self.radio_engine_auto = QRadioButton(self.group_settings)
        self.radio_engine_auto.setObjectName("radio_engine_auto")

        self.engineLayout.addWidget(self.radio_engine_auto)

        self.radio_engine_office = QRadioButton(self.group_settings)
        self.radio_engine_office.setObjectName("radio_engine_office")

        self.engineLayout.addWidget(self.radio_engine_office)

        self.radio_engine_wps = QRadioButton(self.group_settings)
        self.radio_engine_wps.setObjectName("radio_engine_wps")

        self.engineLayout.addWidget(self.radio_engine_wps)

        self.label_engine_info = QLabel(self.group_settings)
        self.label_engine_info.setObjectName("label_engine_info")
        self.label_engine_info.setStyleSheet("color: #666; font-size: 11px;")
        # 引擎提示允许换行:不换行的 QLabel 会把整段文案算进最小宽度,嵌入主窗口
        # 后抬高主窗口的最小宽度(两行文案曾把本页撑到约 1150px)。换行后 QLabel 的
        # minimumSizeHint 只取最宽的不可断片段,必须给拉伸系数让它领取剩余宽度,
        # 否则文案会被右侧弹簧挤成窄条多行。
        self.label_engine_info.setWordWrap(True)

        self.engineLayout.addWidget(self.label_engine_info, 1)

        self.horizontalSpacer_engine = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.engineLayout.addItem(self.horizontalSpacer_engine)

        self.settingsLayout.addLayout(self.engineLayout)

        self.paperLayout = QHBoxLayout()
        self.paperLayout.setObjectName("paperLayout")
        self.label_paper_size = QLabel(self.group_settings)
        self.label_paper_size.setObjectName("label_paper_size")
        self.label_paper_size.setMinimumSize(QSize(80, 0))

        self.paperLayout.addWidget(self.label_paper_size)

        self.combo_paper_size = QComboBox(self.group_settings)
        self.combo_paper_size.setObjectName("combo_paper_size")
        self.combo_paper_size.setMinimumSize(QSize(120, 28))

        self.paperLayout.addWidget(self.combo_paper_size)

        self.horizontalSpacer_paper1 = QSpacerItem(
            30, 20, QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum
        )

        self.paperLayout.addItem(self.horizontalSpacer_paper1)

        self.label_orientation = QLabel(self.group_settings)
        self.label_orientation.setObjectName("label_orientation")
        self.label_orientation.setMinimumSize(QSize(80, 0))

        self.paperLayout.addWidget(self.label_orientation)

        self.combo_orientation = QComboBox(self.group_settings)
        self.combo_orientation.setObjectName("combo_orientation")
        self.combo_orientation.setMinimumSize(QSize(120, 28))

        self.paperLayout.addWidget(self.combo_orientation)

        self.label_scale = QLabel(self.group_settings)
        self.label_scale.setObjectName("label_scale")
        self.label_scale.setMinimumSize(QSize(80, 0))
        self.label_scale.setEnabled(False)

        self.paperLayout.addWidget(self.label_scale)

        self.combo_scale = QComboBox(self.group_settings)
        self.combo_scale.setObjectName("combo_scale")
        self.combo_scale.setEnabled(False)
        self.combo_scale.setMinimumSize(QSize(120, 28))

        self.paperLayout.addWidget(self.combo_scale)

        self.horizontalSpacer_paper2 = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.paperLayout.addItem(self.horizontalSpacer_paper2)

        self.settingsLayout.addLayout(self.paperLayout)

        # 页面旋转与纸张方向正交:方向决定目标页宽高谁长,旋转决定内容放上去前
        # 是否先转 90° 对齐纸张长边。启用条件由 pdf_tab 按纸张/方向选择治理。
        self.rotateLayout = QHBoxLayout()
        self.rotateLayout.setObjectName("rotateLayout")
        self.label_rotate = QLabel(self.group_settings)
        self.label_rotate.setObjectName("label_rotate")
        self.label_rotate.setMinimumSize(QSize(80, 0))
        self.label_rotate.setEnabled(False)

        self.rotateLayout.addWidget(self.label_rotate)

        self.combo_rotate = QComboBox(self.group_settings)
        self.combo_rotate.setObjectName("combo_rotate")
        self.combo_rotate.setEnabled(False)
        self.combo_rotate.setMinimumSize(QSize(120, 28))

        self.rotateLayout.addWidget(self.combo_rotate)

        self.horizontalSpacer_rotate = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.rotateLayout.addItem(self.horizontalSpacer_rotate)

        self.settingsLayout.addLayout(self.rotateLayout)

        self.line1 = QFrame(self.group_settings)
        self.line1.setObjectName("line1")
        self.line1.setFrameShape(QFrame.Shape.HLine)
        self.line1.setFrameShadow(QFrame.Shadow.Sunken)

        self.settingsLayout.addWidget(self.line1)

        self.outputModeLayout = QHBoxLayout()
        self.outputModeLayout.setObjectName("outputModeLayout")
        self.label_output_mode = QLabel(self.group_settings)
        self.label_output_mode.setObjectName("label_output_mode")
        self.label_output_mode.setMinimumSize(QSize(80, 0))

        self.outputModeLayout.addWidget(self.label_output_mode)

        self.radio_separate = QRadioButton(self.group_settings)
        self.radio_separate.setObjectName("radio_separate")

        self.outputModeLayout.addWidget(self.radio_separate)

        self.radio_merge = QRadioButton(self.group_settings)
        self.radio_merge.setObjectName("radio_merge")

        self.outputModeLayout.addWidget(self.radio_merge)

        self.horizontalSpacer_output1 = QSpacerItem(
            20, 20, QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum
        )

        self.outputModeLayout.addItem(self.horizontalSpacer_output1)

        self.label_merge_name = QLabel(self.group_settings)
        self.label_merge_name.setObjectName("label_merge_name")
        self.label_merge_name.setEnabled(False)

        self.outputModeLayout.addWidget(self.label_merge_name)

        self.edit_merge_filename = QLineEdit(self.group_settings)
        self.edit_merge_filename.setObjectName("edit_merge_filename")
        self.edit_merge_filename.setEnabled(False)
        self.edit_merge_filename.setMinimumSize(QSize(200, 28))

        self.outputModeLayout.addWidget(self.edit_merge_filename)

        self.horizontalSpacer_output2 = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.outputModeLayout.addItem(self.horizontalSpacer_output2)

        self.settingsLayout.addLayout(self.outputModeLayout)

        self.printModeLayout = QHBoxLayout()
        self.printModeLayout.setObjectName("printModeLayout")
        self.label_print_mode = QLabel(self.group_settings)
        self.label_print_mode.setObjectName("label_print_mode")
        self.label_print_mode.setEnabled(False)
        self.label_print_mode.setMinimumSize(QSize(80, 0))

        self.printModeLayout.addWidget(self.label_print_mode)

        self.radio_print_single = QRadioButton(self.group_settings)
        self.radio_print_single.setObjectName("radio_print_single")
        self.radio_print_single.setEnabled(False)

        self.printModeLayout.addWidget(self.radio_print_single)

        self.radio_print_duplex = QRadioButton(self.group_settings)
        self.radio_print_duplex.setObjectName("radio_print_duplex")
        self.radio_print_duplex.setEnabled(False)

        self.printModeLayout.addWidget(self.radio_print_duplex)

        self.label_print_hint = QLabel(self.group_settings)
        self.label_print_hint.setObjectName("label_print_hint")
        self.label_print_hint.setEnabled(False)
        self.label_print_hint.setStyleSheet("color: #888; font-size: 11px;")

        self.printModeLayout.addWidget(self.label_print_hint)

        self.horizontalSpacer_print = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.printModeLayout.addItem(self.horizontalSpacer_print)

        self.settingsLayout.addLayout(self.printModeLayout)

        self.outputDirLayout = QHBoxLayout()
        self.outputDirLayout.setObjectName("outputDirLayout")
        self.label_output_dir = QLabel(self.group_settings)
        self.label_output_dir.setObjectName("label_output_dir")
        self.label_output_dir.setMinimumSize(QSize(80, 0))

        self.outputDirLayout.addWidget(self.label_output_dir)

        self.radio_same_dir = QRadioButton(self.group_settings)
        self.radio_same_dir.setObjectName("radio_same_dir")

        self.outputDirLayout.addWidget(self.radio_same_dir)

        self.radio_custom_dir = QRadioButton(self.group_settings)
        self.radio_custom_dir.setObjectName("radio_custom_dir")

        self.outputDirLayout.addWidget(self.radio_custom_dir)

        self.edit_output_dir = QLineEdit(self.group_settings)
        self.edit_output_dir.setObjectName("edit_output_dir")
        self.edit_output_dir.setEnabled(False)
        self.edit_output_dir.setMinimumSize(QSize(250, 28))
        self.edit_output_dir.setReadOnly(True)

        self.outputDirLayout.addWidget(self.edit_output_dir)

        self.btn_browse_dir = QPushButton(self.group_settings)
        self.btn_browse_dir.setObjectName("btn_browse_dir")
        self.btn_browse_dir.setEnabled(False)
        self.btn_browse_dir.setMinimumSize(QSize(60, 28))

        self.outputDirLayout.addWidget(self.btn_browse_dir)

        self.horizontalSpacer_dir = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.outputDirLayout.addItem(self.horizontalSpacer_dir)

        self.settingsLayout.addLayout(self.outputDirLayout)

        self.mainLayout.addWidget(self.group_settings)

        self.progressLayout = QHBoxLayout()
        self.progressLayout.setObjectName("progressLayout")
        self.progress_bar = QProgressBar(PDFGeneratorDialog)
        self.progress_bar.setObjectName("progress_bar")
        self.progress_bar.setValue(0)
        self.progress_bar.setMinimumSize(QSize(0, 25))

        self.progressLayout.addWidget(self.progress_bar)

        self.label_progress = QLabel(PDFGeneratorDialog)
        self.label_progress.setObjectName("label_progress")
        self.label_progress.setMinimumSize(QSize(80, 0))
        self.label_progress.setAlignment(
            Qt.AlignmentFlag.AlignRight
            | Qt.AlignmentFlag.AlignTrailing
            | Qt.AlignmentFlag.AlignVCenter
        )

        self.progressLayout.addWidget(self.label_progress)

        self.mainLayout.addLayout(self.progressLayout)

        self.btnLayout = QHBoxLayout()
        self.btnLayout.setObjectName("btnLayout")
        self.horizontalSpacer_btn = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        self.btnLayout.addItem(self.horizontalSpacer_btn)

        self.btn_refresh = QPushButton(PDFGeneratorDialog)
        self.btn_refresh.setObjectName("btn_refresh")
        self.btn_refresh.setMinimumSize(QSize(100, 0))

        self.btnLayout.addWidget(self.btn_refresh)

        self.btn_generate = QPushButton(PDFGeneratorDialog)
        self.btn_generate.setObjectName("btn_generate")
        self.btn_generate.setMinimumSize(QSize(100, 0))
        self.btn_generate.setStyleSheet(
            "QPushButton { background-color: #4CAF50; color: white; font-weight: bold; }\n"
            "QPushButton:hover { background-color: #45a049; }\n"
            "QPushButton:disabled { background-color: #cccccc; }"
        )

        self.btnLayout.addWidget(self.btn_generate)

        self.btn_cancel = QPushButton(PDFGeneratorDialog)
        self.btn_cancel.setObjectName("btn_cancel")
        self.btn_cancel.setMinimumSize(QSize(80, 0))

        self.btnLayout.addWidget(self.btn_cancel)

        self.mainLayout.addLayout(self.btnLayout)

        self.retranslateUi(PDFGeneratorDialog)
        self.radio_type_image.toggled.connect(self.label_dpi.setEnabled)
        self.radio_type_image.toggled.connect(self.combo_dpi.setEnabled)
        # 缩放/旋转的启用不再跟随 PDF 类型:#163 起可编辑重排同样消费 scale_mode,
        # rotate 也适用于重排与图片型;两者改由 pdf_tab 按纸张/方向选择统一治理。
        self.radio_merge.toggled.connect(self.label_merge_name.setEnabled)
        self.radio_merge.toggled.connect(self.edit_merge_filename.setEnabled)
        self.radio_merge.toggled.connect(self.label_print_mode.setEnabled)
        self.radio_merge.toggled.connect(self.radio_print_single.setEnabled)
        self.radio_merge.toggled.connect(self.radio_print_duplex.setEnabled)
        self.radio_merge.toggled.connect(self.label_print_hint.setEnabled)
        self.radio_custom_dir.toggled.connect(self.edit_output_dir.setEnabled)
        self.radio_custom_dir.toggled.connect(self.btn_browse_dir.setEnabled)

        QMetaObject.connectSlotsByName(PDFGeneratorDialog)

    # setupUi

    def retranslateUi(self, PDFGeneratorDialog: QWidget) -> None:
        PDFGeneratorDialog.setWindowTitle(
            QCoreApplication.translate("PDFGeneratorDialog", "\u6279\u91cf\u751f\u6210PDF", None)
        )
        self.group_files.setTitle(
            QCoreApplication.translate("PDFGeneratorDialog", "\u6587\u4ef6\u9009\u62e9", None)
        )
        self.btn_select_files.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u9009\u62e9\u6587\u4ef6", None)
        )
        self.btn_select_folder.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u9009\u62e9\u6587\u4ef6\u5939", None)
        )
        self.btn_clear_files.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u6e05\u7a7a", None)
        )
        self.label_status.setText(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "\u5df2\u9009\u62e9 0 \u4e2a\u6587\u4ef6", None
            )
        )
        self.group_settings.setTitle(
            QCoreApplication.translate("PDFGeneratorDialog", "PDF\u8bbe\u7f6e", None)
        )
        self.label_pdf_type.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "PDF\u7c7b\u578b:", None)
        )
        self.radio_type_editable.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u53ef\u7f16\u8f91\u578b", None)
        )
        self.radio_type_image.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "图片型", None)
        )
        self.radio_type_image.setToolTip(
            QCoreApplication.translate("PDFGeneratorDialog", "生成扫描/图片型 PDF,不可编辑", None)
        )
        self.label_dpi.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u6e05\u6670\u5ea6:", None)
        )
        self.label_engine.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u8f6c\u6362\u5f15\u64ce:", None)
        )
        self.radio_engine_auto.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u81ea\u52a8\u9009\u62e9", None)
        )
        self.radio_engine_office.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "MS Office", None)
        )
        # 引擎选项是"优先"而非"仅用":首选套件 Dispatch 失败时按
        # EngineManager._prog_ids_to_try 的顺序回退另一套。auto 与 office 都以
        # MS Office 为先(微软 ProgID 已启动不了微软应用时 auto 只试 WPS),
        # 提示文案因此一致。
        self.radio_engine_auto.setToolTip(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "优先用 MS Office,无法启动时改用 WPS", None
            )
        )
        self.radio_engine_office.setToolTip(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "优先用 MS Office,无法启动时改用 WPS", None
            )
        )
        self.radio_engine_wps.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "WPS Office", None)
        )
        self.radio_engine_wps.setToolTip(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "优先用 WPS,无法启动时改用 MS Office", None
            )
        )
        self.label_engine_info.setText("")
        self.label_paper_size.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u7eb8\u5f20\u5927\u5c0f:", None)
        )
        self.label_orientation.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u7eb8\u5f20\u65b9\u5411:", None)
        )
        self.label_scale.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u7f29\u653e:", None)
        )
        self.label_rotate.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u9875\u9762\u65cb\u8f6c:", None)
        )
        self.combo_rotate.setToolTip(
            QCoreApplication.translate(
                "PDFGeneratorDialog",
                "方向为纵向/横向时生效:自动旋转匹配会先转 90° 让内容长边对齐纸张长边再缩放,"
                "减少留白;不旋转则等比缩放居中",
                None,
            )
        )
        self.label_output_mode.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u8f93\u51fa\u6a21\u5f0f:", None)
        )
        self.radio_separate.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u5404\u81ea\u751f\u6210PDF", None)
        )
        self.radio_merge.setText(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "\u5408\u5e76\u4e3a\u4e00\u4e2aPDF", None
            )
        )
        self.label_merge_name.setText(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "\u5408\u5e76\u6587\u4ef6\u540d:", None
            )
        )
        self.edit_merge_filename.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u5408\u5e76\u6587\u6863.pdf", None)
        )
        self.edit_merge_filename.setPlaceholderText(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "\u8f93\u5165\u5408\u5e76\u540e\u7684\u6587\u4ef6\u540d", None
            )
        )
        self.label_print_mode.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u6253\u5370\u6a21\u5f0f:", None)
        )
        self.radio_print_single.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u5355\u9762\u6253\u5370", None)
        )
        self.radio_print_duplex.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u53cc\u9762\u6253\u5370", None)
        )
        self.label_print_hint.setText(
            QCoreApplication.translate(
                "PDFGeneratorDialog",
                "(\u53cc\u9762\u6a21\u5f0f\u4f1a\u4e3a\u5947\u6570\u9875\u6587\u6863\u81ea\u52a8\u6dfb\u52a0\u7a7a\u767d\u9875)",
                None,
            )
        )
        self.label_output_dir.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u8f93\u51fa\u76ee\u5f55:", None)
        )
        self.radio_same_dir.setText(
            QCoreApplication.translate(
                "PDFGeneratorDialog", "\u4e0e\u6e90\u6587\u4ef6\u76f8\u540c", None
            )
        )
        self.radio_custom_dir.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u6307\u5b9a\u76ee\u5f55", None)
        )
        self.btn_browse_dir.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u6d4f\u89c8", None)
        )
        self.label_progress.setText(QCoreApplication.translate("PDFGeneratorDialog", "0%", None))
        self.btn_refresh.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u5237\u65b0\u9884\u89c8", None)
        )
        self.btn_generate.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u5f00\u59cb\u751f\u6210", None)
        )
        self.btn_cancel.setText(
            QCoreApplication.translate("PDFGeneratorDialog", "\u53d6\u6d88", None)
        )

    # retranslateUi
