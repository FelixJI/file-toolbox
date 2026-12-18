"""本次会话的任务展示，只有快照和导航请求，不持有业务线程。"""

from collections.abc import Mapping

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common.tool_registry import ToolSpec
from file_toolbox.gui.task_lifecycle import TaskSnapshot


class TaskCenter(QWidget):
    cancel_requested = Signal(object)  # TaskSnapshot（包含 sequence 与 tool_id）
    tool_requested = Signal(str)
    history_requested = Signal(str)

    def __init__(self, specs: Mapping[str, ToolSpec]) -> None:
        super().__init__()
        self.setObjectName("taskCenter")
        self.setAccessibleName("任务中心")
        self._specs = specs
        self._locked = False
        self._rows: dict[int, QTreeWidgetItem] = {}
        self._empty = QLabel("本次会话还没有后台任务。请从工具页启动任务。")
        self._empty.setWordWrap(True)
        self.tasks = QTreeWidget()
        self.tasks.setObjectName("sessionTaskList")
        self.tasks.setAccessibleName("本次会话任务")
        self.tasks.setHeaderLabels(["来源工具", "操作", "状态", "进度"])
        self.tasks.setRootIsDecorated(False)
        self.tasks.setUniformRowHeights(True)
        self.tasks.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tasks.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tasks.setStyleSheet("""
            QTreeWidget#sessionTaskList::item { padding: 4px 10px; }
            QTreeWidget#sessionTaskList::item:selected {
                background: palette(highlight); color: palette(highlighted-text);
            }
            QHeaderView::section { padding: 5px 10px; }
        """)
        palette = self.tasks.palette()
        for role in (QPalette.ColorRole.Highlight, QPalette.ColorRole.HighlightedText):
            palette.setBrush(
                QPalette.ColorGroup.Inactive, role, palette.brush(QPalette.ColorGroup.Active, role)
            )
        self.tasks.setPalette(palette)
        header = self.tasks.header()
        font = self.tasks.fontMetrics()
        header.setMinimumHeight(font.lineSpacing() + 14)
        header.setMinimumSectionSize(66)
        header.setStretchLastSection(False)
        for column in range(2):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        # 留足常见状态/计数，同时让窄窗展开侧栏后仍能看到四列。
        # 极长的计数可在所选任务的进度条或单元格提示中完整读取。
        for column, example in ((2, "完成（有警告）"), (3, "000/000")):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(column, max(100, font.horizontalAdvance(example) + 24))

        self.progress = QProgressBar()
        self.progress.setAccessibleName("所选任务进度")
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName("所选任务的阶段和结果")
        self.details.setFixedHeight(self.details.fontMetrics().lineSpacing() * 5 + 12)
        self.btn_tool = QPushButton("返回工具")
        self.btn_history = QPushButton("工具历史")
        self.btn_cancel = QPushButton("请求取消")
        self.btn_tool.clicked.connect(self._open_tool)
        self.btn_history.clicked.connect(self._open_history)
        self.btn_cancel.clicked.connect(self._cancel)
        actions = QHBoxLayout()
        actions.addWidget(self.btn_tool)
        actions.addWidget(self.btn_history)
        actions.addStretch(1)
        actions.addWidget(self.btn_cancel)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self._empty)
        layout.addWidget(self.tasks, 1)
        layout.addWidget(self.progress)
        layout.addWidget(self.details)
        layout.addLayout(actions)
        self.tasks.currentItemChanged.connect(self._render_selection)
        self._render_selection()

    @staticmethod
    def _snapshot(item: QTreeWidgetItem | None) -> TaskSnapshot | None:
        data = item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None
        return data if isinstance(data, TaskSnapshot) else None

    def display(self, run: TaskSnapshot) -> None:
        row = self._rows.get(run.sequence)
        new = row is None
        if row is None:
            row = QTreeWidgetItem()
            row.setSizeHint(0, QSize(0, max(32, self.tasks.fontMetrics().lineSpacing() + 14)))
            self._rows[run.sequence] = row
        row.setData(0, Qt.ItemDataRole.UserRole, run)
        progress = f"{run.current}/{run.total}" if run.total else "—" if run.finished else "不定"
        for index, text in enumerate(
            (self._specs[run.tool_id].label, run.operation, run.status, progress)
        ):
            row.setText(index, text)
            row.setToolTip(index, text)
        if new:
            self._empty.hide()
            self.tasks.insertTopLevelItem(0, row)
            if self.tasks.currentItem() is None:
                self.tasks.setCurrentItem(row)
        if self.tasks.currentItem() is row:
            self._render_selection()

    def focus_tasks(self, *, select_recent: bool) -> None:
        if select_recent:
            row = next(
                (
                    item
                    for item in reversed(self._rows.values())
                    if (run := self._snapshot(item)) is not None and not run.finished
                ),
                self.tasks.topLevelItem(0),
            )
            if row is not None:
                self.tasks.setCurrentItem(row)
                self.tasks.scrollToItem(row)
        self.tasks.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def set_business_locked(self, locked: bool) -> None:
        self._locked = locked
        self._render_selection()

    def _render_selection(self) -> None:
        run = self._snapshot(self.tasks.currentItem())
        self.details.setVisible(run is not None)
        self.btn_tool.setEnabled(run is not None)
        self.btn_history.setEnabled(
            run is not None
            and not self._locked
            and self._specs[run.tool_id].history_key is not None
        )
        self.btn_cancel.setEnabled(run is not None and not self._locked and run.can_cancel)
        self.progress.setVisible(run is not None and (bool(run.total) or not run.finished))
        if run is None:
            return
        self.progress.setRange(0, run.total)  # (0, 0) 是 Qt 的不定进度。
        if run.total:
            self.progress.setValue(min(run.current, run.total))
            self.progress.setFormat("%v / %m")
        source = self._specs[run.tool_id].label
        text = f"#{run.sequence}  {source} · {run.operation} · {run.status}"
        if run.detail:
            text += f"\n阶段：{run.detail}"
        if run.summary:
            text += f"\n结果：{run.summary}"
        if run.warning:
            text += f"\n警告：{run.warning}"
        if self.details.toPlainText() != text:
            self.details.setPlainText(text)

    def _open_tool(self) -> None:
        if (run := self._snapshot(self.tasks.currentItem())) is not None:
            self.tool_requested.emit(run.tool_id)

    def _open_history(self) -> None:
        if (run := self._snapshot(self.tasks.currentItem())) is not None:
            self.history_requested.emit(run.tool_id)

    def _cancel(self) -> None:
        if (run := self._snapshot(self.tasks.currentItem())) is not None:
            self.cancel_requested.emit(run)
