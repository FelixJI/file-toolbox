"""重命名与内容替换的手写布局。文件和规则并排，窄窗口自动改为上下排列。"""

from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QBoxLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListView,
    QListWidget,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.gui.file_models import FileTableModel


def button(name: str, label: str) -> QPushButton:
    result = QPushButton(label)
    result.setObjectName(name)
    result.setAutoDefault(False)
    return result


def style_primary(control: QPushButton) -> None:
    control.setStyleSheet("""
        QPushButton {
            border: 2px solid palette(mid); border-radius: 6px;
            font-weight: bold; padding: 5px 14px;
        }
        QPushButton:enabled {
            background: palette(highlight); color: palette(highlighted-text);
            border-color: palette(highlight);
        }
        QPushButton:enabled:hover, QPushButton:enabled:focus { border-color: palette(text); }
        QPushButton:enabled:pressed { background: palette(text); color: palette(base); }
    """)


def _hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _empty_message(view: QListView, message: str) -> QLabel:
    label = _hint(message)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    label.setStyleSheet("color: palette(text);")
    layout = QVBoxLayout(view.viewport())
    layout.setContentsMargins(8, 2, 8, 2)
    layout.addWidget(label)
    return label


class _FileList(QListView):
    remove_requested = Signal()
    paths_dropped = Signal(object)

    @staticmethod
    def _local_paths(event: QDropEvent) -> list[Path]:
        if not event.possibleActions() & Qt.DropAction.CopyAction:
            return []
        paths = []
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                return []
            name = url.toLocalFile()
            if "\0" in name or not Path(name).is_absolute():
                return []
            paths.append(Path(name))
        return paths

    @staticmethod
    def _accept_copy(event: QDropEvent) -> None:
        # 列表只接收路径。永远不向资源管理器声明移动成功。
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._local_paths(event):
            self._accept_copy(event)
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.possibleActions() & Qt.DropAction.CopyAction:
            self._accept_copy(event)
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = self._local_paths(event)
        if not paths:
            event.ignore()
            return
        self._accept_copy(event)
        self.paths_dropped.emit(paths)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Delete):
            self.remove_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def sizeHint(self) -> QSize:
        # 文件说明会换行，布局按 heightForWidth 分配高度时仍需为列表留出空间。
        return QSize(super().sizeHint().width(), self.minimumHeight())


class OperationWorkspace:
    def _setup(
        self, page: QWidget, *, title: str, action: str, headers: list[str], fixed: dict[int, str]
    ) -> None:
        page.setWindowTitle(title)
        page.resize(900, 700)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 12, 16, 14)
        layout.setSpacing(12)
        self.inputs = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.inputs.setSpacing(12)
        layout.addLayout(self.inputs, 5)

        self.groupBox_files = QGroupBox("输入文件")
        self.groupBox_files.setObjectName("groupBox_files")
        files = QVBoxLayout(self.groupBox_files)
        self.inputs.addWidget(self.groupBox_files, 4)
        chooser = QHBoxLayout()
        self.btn_select_files = button("btn_select_files", "添加文件")
        self.btn_select_folder = button("btn_select_folder", "添加文件夹")
        self.btn_remove_files = button("btn_remove_files", "移除选中")
        self.btn_remove_files.setToolTip("从列表中移除选中的文件（Delete），保留磁盘上的原件")
        self.btn_clear_files = button("btn_clear_files", "清空列表")
        self.btn_clear_files.setToolTip("只清空列表，保留磁盘上的文件")
        chooser.addWidget(self.btn_select_files)
        chooser.addWidget(self.btn_select_folder)
        chooser.addStretch()
        chooser.addWidget(self.btn_remove_files)
        chooser.addWidget(self.btn_clear_files)
        files.addLayout(chooser)
        self.list_files = _FileList()
        self.list_files.setObjectName("list_files")
        self.list_files.setAccessibleName("待处理的文件")
        self.list_files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list_files.setUniformItemSizes(True)
        self.list_files.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.list_files.setAccessibleDescription("可拖入文件和文件夹。拖入文件夹只添加第一层文件。")
        self.list_files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.list_files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.empty_files = _empty_message(
            self.list_files, "拖入文件或文件夹\n拖入文件夹只添加第一层文件"
        )
        files.addWidget(self.list_files, 1)
        self.label_file_filter = _hint("")
        self.label_file_filter.setObjectName("label_file_filter")
        files.addWidget(self.label_file_filter)

        self.groupBox_operations = QGroupBox("处理规则")
        self.groupBox_operations.setObjectName("groupBox_operations")
        rules = QVBoxLayout(self.groupBox_operations)
        self.inputs.addWidget(self.groupBox_operations, 5)
        self.add_rules = QGridLayout()
        rules.addLayout(self.add_rules)
        self.list_operations = QListWidget()
        self.list_operations.setObjectName("list_operations")
        self.list_operations.setAccessibleName("按从上到下的顺序执行规则")
        self.list_operations.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.list_operations.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list_operations.setToolTip(
            "从上到下依次执行。拖动或使用上移、下移调整顺序，双击编辑。"
        )
        self.empty_rules = _empty_message(
            self.list_operations, "从上方添加规则\n拖动排序，双击编辑"
        )
        rules.addWidget(self.list_operations, 1)
        edit = QHBoxLayout()
        self.btn_move_up = button("btn_move_up", "上移")
        self.btn_move_down = button("btn_move_down", "下移")
        self.btn_edit_operation = button("btn_edit_operation", "编辑")
        self.btn_remove_operation = button("btn_remove_operation", "移除")
        edit.addWidget(self.btn_move_up)
        edit.addWidget(self.btn_move_down)
        edit.addStretch()
        edit.addWidget(self.btn_edit_operation)
        edit.addWidget(self.btn_remove_operation)
        rules.addLayout(edit)
        self.options = QHBoxLayout()
        rules.addLayout(self.options)

        self.groupBox_preview = QGroupBox("预览")
        self.groupBox_preview.setObjectName("groupBox_preview")
        layout.addWidget(self.groupBox_preview, 5)
        preview = QVBoxLayout(self.groupBox_preview)
        info = QHBoxLayout()
        self.preview_hint = _hint("")
        info.addWidget(self.preview_hint, 1)
        self.btn_next_issue = button("btn_next_issue", "定位问题")
        self.btn_next_issue.setToolTip("定位下一条冲突或错误，同时选中对应的输入文件")
        self.btn_next_issue.hide()
        info.addWidget(self.btn_next_issue)
        self.btn_refresh_preview = button("btn_refresh_preview", "刷新预览")
        info.addWidget(self.btn_refresh_preview)
        preview.addLayout(info)
        self.table_preview = QTableView()
        self.table_preview.setObjectName("table_preview")
        self.table_preview.setAccessibleName(f"{title}预览")
        self.table_preview.setModel(FileTableModel(headers, self.table_preview))
        self.table_preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_preview.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table_preview.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_preview.setAlternatingRowColors(True)
        self.table_preview.setShowGrid(False)
        self.table_preview.setWordWrap(False)
        self.table_preview.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table_preview.verticalHeader().setVisible(False)
        header = self.table_preview.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setMinimumSectionSize(72)
        header.setMinimumHeight(header.fontMetrics().lineSpacing() + 12)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for index, example in fixed.items():
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
            header.resizeSection(index, header.fontMetrics().horizontalAdvance(example) + 24)
        preview.addWidget(self.table_preview, 1)
        # 滚动工作区按换行标签计算高度，避免三张列表的默认建议高度挤走执行区。
        for view in (self.list_operations, self.table_preview):
            view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        for listing in (self.list_files, self.list_operations):
            listing.setMinimumHeight(max(68, (listing.fontMetrics().lineSpacing() + 10) * 2 + 8))
        self.table_preview.setMinimumHeight(header.minimumHeight() + 84)

        footer = QHBoxLayout()
        self.label_status = _hint("已选择 0 个文件")
        self.label_status.setObjectName("label_status")
        footer.addWidget(self.label_status, 1)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("progress_bar")
        self.progress_bar.setAccessibleName("任务进度")
        self.progress_bar.setMaximumWidth(180)
        self.progress_bar.hide()
        footer.addWidget(self.progress_bar)
        self.btn_show_history = button("btn_show_history", "历史记录")
        self.btn_cancel = button("btn_cancel", "取消任务")
        self.btn_cancel.hide()
        self.btn_execute = button("btn_execute", action)
        style_primary(self.btn_execute)
        footer.addWidget(self.btn_show_history)
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_execute)
        layout.addLayout(footer)
        page.setStyleSheet("""
            QGroupBox {
                background: palette(base); border: 1px solid palette(midlight);
                border-radius: 8px; margin-top: 0; padding: 1.45em 3px 3px;
                font-weight: bold;
            }
            QGroupBox::title {
                subcontrol-origin: margin; subcontrol-position: top left;
                left: 12px; top: 9px; padding: 0;
            }
            QPushButton {
                background: palette(base); color: palette(text);
                border: 1px solid palette(mid); border-radius: 5px; padding: 5px 8px;
            }
            QPushButton:enabled:hover, QPushButton:enabled:focus {
                background: palette(alternate-base); border-color: palette(highlight);
            }
            QPushButton:enabled:pressed { background: palette(highlight); color: palette(highlighted-text); }
            QPushButton:disabled {
                color: palette(placeholder-text); border-color: palette(midlight);
                background: palette(alternate-base);
            }
            QListView#list_files, QListWidget#list_operations, QTableView#table_preview {
                background: palette(base); border: 1px solid palette(midlight);
                border-radius: 5px; padding: 2px;
            }
            QListView#list_files::item, QListWidget#list_operations::item { padding: 5px 6px; }
            QListView#list_files:focus, QListWidget#list_operations:focus, QTableView#table_preview:focus {
                border-color: palette(highlight);
            }
            QTableView#table_preview { padding: 0; }
            QTableView#table_preview QHeaderView::section {
                background: palette(alternate-base); color: palette(text); padding: 6px;
                border: none; border-bottom: 1px solid palette(midlight);
            }
        """)

    def adapt_to_width(self, width: int) -> None:
        threshold = max(
            720,
            self.groupBox_files.minimumSizeHint().width()
            + self.groupBox_operations.minimumSizeHint().width()
            + 56,
        )
        direction = QBoxLayout.Direction
        self.inputs.setDirection(
            direction.TopToBottom if width < threshold else direction.LeftToRight
        )
