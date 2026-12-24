# -*- coding: utf-8 -*-

################################################################################
## Form generated from reading UI file 'plan_schedule_dialog.ui'
##
## Created by: Qt User Interface Compiler version 6.12.0
##
## WARNING! All changes made in this file will be lost when recompiling UI file!
################################################################################

from PySide6.QtCore import (QCoreApplication, QDate, QDateTime, QLocale,
    QMetaObject, QObject, QPoint, QRect,
    QSize, QTime, QUrl, Qt)
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QCursor,
    QFont, QFontDatabase, QGradient, QIcon,
    QImage, QKeySequence, QLinearGradient, QPainter,
    QPalette, QPixmap, QRadialGradient, QTransform)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QSpacerItem, QSpinBox,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

class Ui_PlanScheduleDialog(object):
    def setupUi(self, PlanScheduleDialog):
        if not PlanScheduleDialog.objectName():
            PlanScheduleDialog.setObjectName(u"PlanScheduleDialog")
        self.verticalLayout_main = QVBoxLayout(PlanScheduleDialog)
        self.verticalLayout_main.setObjectName(u"verticalLayout_main")
        self.horizontalLayout_input = QHBoxLayout()
        self.horizontalLayout_input.setObjectName(u"horizontalLayout_input")
        self.label_input = QLabel(PlanScheduleDialog)
        self.label_input.setObjectName(u"label_input")

        self.horizontalLayout_input.addWidget(self.label_input)

        self.edit_input = QLineEdit(PlanScheduleDialog)
        self.edit_input.setObjectName(u"edit_input")

        self.horizontalLayout_input.addWidget(self.edit_input)

        self.btn_browse_input = QPushButton(PlanScheduleDialog)
        self.btn_browse_input.setObjectName(u"btn_browse_input")

        self.horizontalLayout_input.addWidget(self.btn_browse_input)

        self.btn_template = QPushButton(PlanScheduleDialog)
        self.btn_template.setObjectName(u"btn_template")

        self.horizontalLayout_input.addWidget(self.btn_template)


        self.verticalLayout_main.addLayout(self.horizontalLayout_input)

        self.horizontalLayout_output = QHBoxLayout()
        self.horizontalLayout_output.setObjectName(u"horizontalLayout_output")
        self.label_outdir = QLabel(PlanScheduleDialog)
        self.label_outdir.setObjectName(u"label_outdir")

        self.horizontalLayout_output.addWidget(self.label_outdir)

        self.edit_outdir = QLineEdit(PlanScheduleDialog)
        self.edit_outdir.setObjectName(u"edit_outdir")

        self.horizontalLayout_output.addWidget(self.edit_outdir)

        self.btn_browse = QPushButton(PlanScheduleDialog)
        self.btn_browse.setObjectName(u"btn_browse")

        self.horizontalLayout_output.addWidget(self.btn_browse)

        self.label_year = QLabel(PlanScheduleDialog)
        self.label_year.setObjectName(u"label_year")

        self.horizontalLayout_output.addWidget(self.label_year)

        self.spin_year = QSpinBox(PlanScheduleDialog)
        self.spin_year.setObjectName(u"spin_year")
        self.spin_year.setMinimum(2000)
        self.spin_year.setMaximum(2100)

        self.horizontalLayout_output.addWidget(self.spin_year)

        self.label_cell = QLabel(PlanScheduleDialog)
        self.label_cell.setObjectName(u"label_cell")

        self.horizontalLayout_output.addWidget(self.label_cell)

        self.cmb_cell = QComboBox(PlanScheduleDialog)
        self.cmb_cell.addItem("")
        self.cmb_cell.addItem("")
        self.cmb_cell.setObjectName(u"cmb_cell")

        self.horizontalLayout_output.addWidget(self.cmb_cell)


        self.verticalLayout_main.addLayout(self.horizontalLayout_output)

        self.horizontalLayout_source = QHBoxLayout()
        self.horizontalLayout_source.setObjectName(u"horizontalLayout_source")
        self.label_sheet = QLabel(PlanScheduleDialog)
        self.label_sheet.setObjectName(u"label_sheet")

        self.horizontalLayout_source.addWidget(self.label_sheet)

        self.cmb_sheet = QComboBox(PlanScheduleDialog)
        self.cmb_sheet.setObjectName(u"cmb_sheet")
        self.cmb_sheet.setEnabled(False)
        self.cmb_sheet.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_sheet.setMinimumContentsLength(9)

        self.horizontalLayout_source.addWidget(self.cmb_sheet)

        self.label_name = QLabel(PlanScheduleDialog)
        self.label_name.setObjectName(u"label_name")

        self.horizontalLayout_source.addWidget(self.label_name)

        self.cmb_name = QComboBox(PlanScheduleDialog)
        self.cmb_name.setObjectName(u"cmb_name")
        self.cmb_name.setEnabled(False)
        self.cmb_name.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_name.setMinimumContentsLength(6)

        self.horizontalLayout_source.addWidget(self.cmb_name)

        self.label_start = QLabel(PlanScheduleDialog)
        self.label_start.setObjectName(u"label_start")

        self.horizontalLayout_source.addWidget(self.label_start)

        self.cmb_start = QComboBox(PlanScheduleDialog)
        self.cmb_start.setObjectName(u"cmb_start")
        self.cmb_start.setEnabled(False)
        self.cmb_start.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_start.setMinimumContentsLength(6)

        self.horizontalLayout_source.addWidget(self.cmb_start)

        self.label_end = QLabel(PlanScheduleDialog)
        self.label_end.setObjectName(u"label_end")

        self.horizontalLayout_source.addWidget(self.label_end)

        self.cmb_end = QComboBox(PlanScheduleDialog)
        self.cmb_end.setObjectName(u"cmb_end")
        self.cmb_end.setEnabled(False)
        self.cmb_end.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_end.setMinimumContentsLength(6)

        self.horizontalLayout_source.addWidget(self.cmb_end)

        self.horizontalLayout_source.setStretch(1, 4)
        self.horizontalLayout_source.setStretch(3, 3)
        self.horizontalLayout_source.setStretch(5, 3)
        self.horizontalLayout_source.setStretch(7, 3)

        self.verticalLayout_main.addLayout(self.horizontalLayout_source)

        self.horizontalLayout_buttons = QHBoxLayout()
        self.horizontalLayout_buttons.setObjectName(u"horizontalLayout_buttons")
        self.btn_preview = QPushButton(PlanScheduleDialog)
        self.btn_preview.setObjectName(u"btn_preview")

        self.horizontalLayout_buttons.addWidget(self.btn_preview)

        self.btn_generate = QPushButton(PlanScheduleDialog)
        self.btn_generate.setObjectName(u"btn_generate")

        self.horizontalLayout_buttons.addWidget(self.btn_generate)

        self.horizontalSpacer_status = QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self.horizontalLayout_buttons.addItem(self.horizontalSpacer_status)

        self.chk_issues = QCheckBox(PlanScheduleDialog)
        self.chk_issues.setObjectName(u"chk_issues")
        self.chk_issues.setEnabled(False)

        self.horizontalLayout_buttons.addWidget(self.chk_issues)


        self.verticalLayout_main.addLayout(self.horizontalLayout_buttons)

        self.lbl_status = QLabel(PlanScheduleDialog)
        self.lbl_status.setObjectName(u"lbl_status")
        self.lbl_status.setTextFormat(Qt.PlainText)
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.verticalLayout_main.addWidget(self.lbl_status)

        self.table = QTableWidget(PlanScheduleDialog)
        if (self.table.columnCount() < 5):
            self.table.setColumnCount(5)
        __qtablewidgetitem = QTableWidgetItem()
        self.table.setHorizontalHeaderItem(0, __qtablewidgetitem)
        __qtablewidgetitem1 = QTableWidgetItem()
        self.table.setHorizontalHeaderItem(1, __qtablewidgetitem1)
        __qtablewidgetitem2 = QTableWidgetItem()
        self.table.setHorizontalHeaderItem(2, __qtablewidgetitem2)
        __qtablewidgetitem3 = QTableWidgetItem()
        self.table.setHorizontalHeaderItem(3, __qtablewidgetitem3)
        __qtablewidgetitem4 = QTableWidgetItem()
        self.table.setHorizontalHeaderItem(4, __qtablewidgetitem4)
        self.table.setObjectName(u"table")
        sizePolicy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        sizePolicy.setHorizontalStretch(0)
        sizePolicy.setVerticalStretch(1)
        sizePolicy.setHeightForWidth(self.table.sizePolicy().hasHeightForWidth())
        self.table.setSizePolicy(sizePolicy)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setColumnCount(5)
        self.table.setRowCount(0)

        self.verticalLayout_main.addWidget(self.table)

        self.lbl_detail = QLabel(PlanScheduleDialog)
        self.lbl_detail.setObjectName(u"lbl_detail")
        self.lbl_detail.setTextFormat(Qt.PlainText)
        self.lbl_detail.setWordWrap(True)
        self.lbl_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.verticalLayout_main.addWidget(self.lbl_detail)

#if QT_CONFIG(shortcut)
        self.label_sheet.setBuddy(self.cmb_sheet)
        self.label_name.setBuddy(self.cmb_name)
        self.label_start.setBuddy(self.cmb_start)
        self.label_end.setBuddy(self.cmb_end)
#endif // QT_CONFIG(shortcut)

        self.retranslateUi(PlanScheduleDialog)

        self.cmb_cell.setCurrentIndex(0)
        self.btn_preview.setDefault(True)


        QMetaObject.connectSlotsByName(PlanScheduleDialog)
    # setupUi

    def retranslateUi(self, PlanScheduleDialog):
        self.label_input.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u9879\u70b9\u6e05\u5355", None))
        self.edit_input.setPlaceholderText(QCoreApplication.translate("PlanScheduleDialog", u"\u9009\u62e9\u542b\u9879\u70b9\u540d\u79f0\u3001\u8d77\u59cb\u548c\u7ec8\u6b62\u65e5\u671f\u7684\u5de5\u4f5c\u7c3f", None))
        self.btn_browse_input.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u9009\u62e9", None))
        self.btn_template.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u5bfc\u51fa\u6a21\u677f", None))
        self.label_outdir.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u8f93\u51fa\u76ee\u5f55", None))
        self.edit_outdir.setPlaceholderText(QCoreApplication.translate("PlanScheduleDialog", u"\u9ed8\u8ba4\u6cbf\u7528\u4e0a\u6b21\u76ee\u5f55\u6216\u6e05\u5355\u6240\u5728\u76ee\u5f55", None))
        self.btn_browse.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u6d4f\u89c8", None))
        self.label_year.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u7f3a\u7701\u5e74\u4efd", None))
        self.label_cell.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u683c\u5b50\u5185\u5bb9", None))
        self.cmb_cell.setItemText(0, QCoreApplication.translate("PlanScheduleDialog", u"\u7b2c\u51e0\u5929(1,2,3\u2026)", None))
        self.cmb_cell.setItemText(1, QCoreApplication.translate("PlanScheduleDialog", u"\u9879\u70b9\u540d\u79f0(\u7b2cx\u5217/\u6279\u6b21)", None))

        self.label_sheet.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u5de5\u4f5c\u8868", None))
        self.cmb_sheet.setPlaceholderText(QCoreApplication.translate("PlanScheduleDialog", u"\u9884\u89c8\u540e\u53ef\u9009", None))
        self.label_name.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u9879\u70b9", None))
        self.cmb_name.setPlaceholderText(QCoreApplication.translate("PlanScheduleDialog", u"\u540d\u79f0\u5217", None))
        self.label_start.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u5f00\u59cb", None))
        self.cmb_start.setPlaceholderText(QCoreApplication.translate("PlanScheduleDialog", u"\u8d77\u59cb\u5217", None))
        self.label_end.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u7ed3\u675f", None))
        self.cmb_end.setPlaceholderText(QCoreApplication.translate("PlanScheduleDialog", u"\u7ec8\u6b62\u5217", None))
        self.btn_preview.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u9884\u89c8\u6e05\u5355", None))
#if QT_CONFIG(tooltip)
        self.btn_preview.setToolTip(QCoreApplication.translate("PlanScheduleDialog", u"\u53ea\u8bfb\u6838\u5bf9\u5de5\u4f5c\u8868\u3001\u5217\u3001\u65e5\u671f\u548c\u4f8b\u5916\uff0c\u4e0d\u5199\u6587\u4ef6", None))
#endif // QT_CONFIG(tooltip)
        self.btn_generate.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u76f4\u63a5\u6309\u9996\u8868\u751f\u6210", None))
        self.chk_issues.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u53ea\u770b\u5f02\u5e38\u884c", None))
        self.lbl_status.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u5c31\u7eea", None))
        ___qtablewidgetitem = self.table.horizontalHeaderItem(0)
        ___qtablewidgetitem.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u9879\u70b9", None))
        ___qtablewidgetitem1 = self.table.horizontalHeaderItem(1)
        ___qtablewidgetitem1.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u5f00\u59cb", None))
        ___qtablewidgetitem2 = self.table.horizontalHeaderItem(2)
        ___qtablewidgetitem2.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u7ed3\u675f", None))
        ___qtablewidgetitem3 = self.table.horizontalHeaderItem(3)
        ___qtablewidgetitem3.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u5929\u6570", None))
        ___qtablewidgetitem4 = self.table.horizontalHeaderItem(4)
        ___qtablewidgetitem4.setText(QCoreApplication.translate("PlanScheduleDialog", u"\u72b6\u6001", None))
        self.lbl_detail.setText("")
        pass
    # retranslateUi
