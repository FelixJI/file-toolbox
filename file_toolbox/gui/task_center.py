"""本次会话的任务展示，只有快照和导航请求，不持有业务线程。"""

from collections.abc import Mapping

from PySide6.QtCore import QSize, Qt, QTimer, Signal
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
    back_requested = Signal()
    history_requested = Signal(str)

    def __init__(self, specs: Mapping[str, ToolSpec]) -> None:
        super().__init__()
        self.setObjectName("taskCenter")
        self.setAccessibleName("任务中心")
        self._specs = specs
        self._locked = False
        self._rows: dict[int, QTreeWidgetItem] = {}
        self._pending: dict[int, TaskSnapshot] = {}
        self._refresh = QTimer(self)
        self._refresh.setSingleShot(True)
        self._refresh.timeout.connect(self._flush_progress)
        self._empty = QWidget()
        empty = QVBoxLayout(self._empty)
        empty.addStretch()
        title = QLabel("暂无后台任务")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = title.font()
        font.setBold(True)
        font.setPointSize(13)
        title.setFont(font)
        empty.addWidget(title)
        description = QLabel("启动任务后，可以在这里查看进度和处理结果。")
        description.setAlignment(Qt.AlignmentFlag.AlignCenter)
        description.setWordWrap(True)
        empty.addWidget(description)
        empty.addSpacing(10)
        self._back = QPushButton("返回上一页")
        self._back.clicked.connect(self.back_requested.emit)
        empty.addWidget(self._back, 0, Qt.AlignmentFlag.AlignHCenter)
        empty.addStretch()
        self.tasks = QTreeWidget()
        self.tasks.setObjectName("sessionTaskList")
        self.tasks.setAccessibleName("本次会话任务")
        self.tasks.setHeaderLabels(["来源工具", "操作", "状态", "进度"])
        self.tasks.setRootIsDecorated(False)
        self.tasks.setUniformRowHeights(True)
        self.tasks.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tasks.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tasks.setStyleSheet("""
            QTreeWidget#sessionTaskList::item { padding: 4px 6px; }
            QTreeWidget#sessionTaskList::item:selected {
                background: palette(highlight); color: palette(highlighted-text);
            }
            QHeaderView::section { padding: 5px 6px; }
        """)
        self.refresh_palette()
        header = self.tasks.header()
        metrics = self.tasks.fontMetrics()
        header.setMinimumHeight(metrics.lineSpacing() + 14)
        header.setMinimumSectionSize(66)
        header.setStretchLastSection(False)
        for column in range(2):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        # 留足常见状态/计数，同时让窄窗展开侧栏后仍能看到四列。
        # 极长的计数可在所选任务的进度条或单元格提示中完整读取。
        for column, example in ((2, "完成（有警告）"), (3, "000/000")):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(column, max(100, metrics.horizontalAdvance(example) + 24))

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
        self._actions = QWidget()
        actions = QHBoxLayout(self._actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addWidget(self.btn_tool)
        actions.addWidget(self.btn_history)
        actions.addStretch(1)
        actions.addWidget(self.btn_cancel)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self._empty, 1)
        self.tasks.hide()
        self._actions.hide()
        layout.addWidget(self.tasks, 1)
        layout.addWidget(self.progress)
        layout.addWidget(self.details)
        layout.addWidget(self._actions)
        self.tasks.currentItemChanged.connect(self._render_selection)
        self._render_selection()

    def refresh_palette(self) -> None:
        palette = self.palette()
        for role in (QPalette.ColorRole.Highlight, QPalette.ColorRole.HighlightedText):
            palette.setBrush(
                QPalette.ColorGroup.Inactive, role, palette.brush(QPalette.ColorGroup.Active, role)
            )
        self.tasks.setPalette(palette)

    @staticmethod
    def _snapshot(item: QTreeWidgetItem | None) -> TaskSnapshot | None:
        data = item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None
        return data if isinstance(data, TaskSnapshot) else None

    def display(self, run: TaskSnapshot) -> None:
        # 主窗口保留完整任务状态。只合并连续的进度刷新，取消、告警和结果立即显示。
        previous = self._pending.get(run.sequence) or self._snapshot(self._rows.get(run.sequence))
        if (
            previous is not None
            and not run.finished
            and run.outcome is None
            and previous.outcome is None
            and run.cancelling == previous.cancelling
            and run.warning == previous.warning
            and run.cancellable == previous.cancellable
        ):
            self._pending[run.sequence] = run
            if self.isVisible() and not self._refresh.isActive():
                self._refresh.start(0)
            return
        self._pending.pop(run.sequence, None)
        self._display_now(run)

    def _flush_progress(self) -> None:
        pending, self._pending = self._pending, {}
        for run in pending.values():
            self._display_now(run)

    def _display_now(self, run: TaskSnapshot) -> None:
        row = self._rows.get(run.sequence)
        new = row is None
        if row is None:
            row = QTreeWidgetItem()
            row.setSizeHint(0, QSize(0, max(32, self.tasks.fontMetrics().lineSpacing() + 14)))
            self._rows[run.sequence] = row
        row.setData(0, Qt.ItemDataRole.UserRole, run)
        progress = f"{run.current}/{run.total}" if run.total else "—"
        for index, text in enumerate(
            (self._specs[run.tool_id].label, run.operation, run.status, progress)
        ):
            row.setText(index, text)
            row.setToolTip(index, text)
        if new:
            self._empty.hide()
            self.tasks.show()
            self._actions.show()
            self.tasks.insertTopLevelItem(0, row)
            if self.tasks.currentItem() is None:
                self.tasks.setCurrentItem(row)
                if self.isVisible():
                    self.tasks.setFocus()
                return
        if self.tasks.currentItem() is row:
            self._render_selection()

    def focus_tasks(self, *, select_recent: bool) -> None:
        self._flush_progress()
        if not self._rows:
            self._back.setFocus(Qt.FocusReason.ShortcutFocusReason)
            return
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
        self.btn_cancel.setVisible(run is not None and not run.finished)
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
