"""主窗口侧栏：只发出工具 ID；选中态由主窗口在页面切换成功后确认。"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPersistentModelIndex,
    Qt,
    Signal,
)
from PySide6.QtGui import QIcon, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common.tool_registry import ABOUT_TOOL_ID, NavigationGroup, ToolSpec
from file_toolbox.gui.tool_icons import tool_icon


class _ToolTree(QTreeWidget):
    """方向键移动焦点，点击/Enter/Space 请求打开；焦点不是页面选中态。"""

    open_requested = Signal(QTreeWidgetItem, int)

    def selectionCommand(
        self, index: QModelIndex | QPersistentModelIndex, event: QEvent | None = None
    ) -> QItemSelectionModel.SelectionFlag:
        return QItemSelectionModel.SelectionFlag.NoUpdate

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        # 单击已经导航；不走原生双击的激活或展开逻辑。
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            item = self.currentItem()
            if item is not None:
                self.open_requested.emit(item, 0)
            event.accept()
            return
        super().keyPressEvent(event)


class _DestinationButton(QPushButton):
    def nextCheckState(self) -> None:
        # 不乐观切换选中态，只有主窗口确认后才调用 setChecked。
        pass


class ToolNavigation(QWidget):
    """可滚动分组和固定底部入口；不持有页面、历史或更新状态。"""

    tool_requested = Signal(str)
    home_requested = Signal()
    tasks_requested = Signal()
    settings_requested = Signal()
    _COMPACT_BELOW = 1020  # Qt 逻辑像素；950 宽度仍需给工作区留足空间。

    def __init__(self, specs: Sequence[ToolSpec]) -> None:
        super().__init__()
        self.setObjectName("toolNavigation")
        self._narrow: bool | None = None
        self._task_count = 0
        self._expanded = True
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        header = QHBoxLayout()
        self._heading = QLabel("工具导航")
        font = self._heading.font()
        font.setBold(True)
        self._heading.setFont(font)
        self._toggle = QToolButton()
        self._toggle.setObjectName("toggleToolNavigation")
        self._toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._toggle.setMinimumSize(36, 34)
        header.addWidget(self._heading, stretch=1)
        header.addWidget(self._toggle)
        layout.addLayout(header)

        self._home = _DestinationButton("首页")
        self._home.setObjectName("homeNavigation")
        self._home.setAccessibleName("首页")
        self._home.setToolTip("首页 · 搜索 Ctrl+K")
        self._home.setMinimumHeight(36)
        self._home.setCheckable(True)
        self._home.clicked.connect(self.home_requested.emit)
        layout.addWidget(self._home)
        self._tree = _ToolTree()
        self._toggle.clicked.connect(lambda: self._set_expanded(self._tree.isHidden()))
        self._tree.setObjectName("toolTree")
        self._tree.setAccessibleName("工具分组")
        self._tree.setAccessibleDescription("方向键移动，回车或空格打开工具或展开、收起分组。")
        self._tree.setHeaderHidden(True)
        self._tree.setIndentation(17)
        self._tree.setAnimated(False)
        self._tree.setUniformRowHeights(True)
        self._tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._tree.itemClicked.connect(self._activate_item)
        self._tree.open_requested.connect(self._activate_item)
        self._items: dict[str, QTreeWidgetItem] = {}
        for group in NavigationGroup:
            members = sorted(
                (s for s in specs if s.tool_id != ABOUT_TOOL_ID and s.group is group),
                key=lambda s: s.order,
            )
            if not members:
                continue
            heading = QTreeWidgetItem(self._tree, [group.value])
            heading.setFont(0, font)
            heading.setFlags(Qt.ItemFlag.ItemIsEnabled)
            heading.setData(0, Qt.ItemDataRole.AccessibleTextRole, group.value)
            for spec in members:
                item = QTreeWidgetItem(heading, [spec.label])
                item.setData(0, Qt.ItemDataRole.UserRole, spec.tool_id)
                item.setData(0, Qt.ItemDataRole.AccessibleTextRole, spec.label)
                item.setData(0, Qt.ItemDataRole.AccessibleDescriptionRole, spec.description)
                item.setToolTip(0, spec.description or spec.label)
                self._items[spec.tool_id] = item
            heading.setExpanded(True)
        layout.addWidget(self._tree, stretch=1)
        self._tasks = _DestinationButton()
        self._tasks.setObjectName("taskNavigation")
        self._tasks.setMinimumHeight(36)
        self._tasks.setCheckable(True)
        self._tasks.clicked.connect(self.tasks_requested.emit)
        layout.addWidget(self._tasks)
        self._rail_space = QWidget()
        layout.addWidget(self._rail_space, stretch=1)

        # 设置入口与「关于」并列在底部：不是业务工具，不进分组树，也不记历史。
        self._settings = _DestinationButton("设置")
        self._settings.setObjectName("settingsNavigation")
        self._settings.setAccessibleName("设置")
        self._settings.setToolTip("设置")
        self._settings.setMinimumHeight(36)
        self._settings.setCheckable(True)
        self._settings.clicked.connect(self.settings_requested.emit)
        layout.addWidget(self._settings)

        self._about = _DestinationButton("关于与更新")
        self._about.setObjectName("aboutNavigation")
        self._about.setAccessibleName("关于与更新")
        self._about.setToolTip("关于与更新")
        self._about.setMinimumHeight(36)
        self._about.setCheckable(True)
        self._icon_names = {spec.tool_id: spec.icon_name for spec in specs}
        if ABOUT_TOOL_ID not in self._icon_names:
            self._about.hide()
        self._about.clicked.connect(lambda: self.tool_requested.emit(ABOUT_TOOL_ID))
        layout.addWidget(self._about)

        self.setStyleSheet("""
            QWidget#toolNavigation { background: palette(alternate-base); }
            QTreeWidget#toolTree {
                background: transparent; border: 1px solid transparent; outline: 0;
                show-decoration-selected: 1;
            }
            QTreeWidget#toolTree:focus { border-color: palette(highlight); border-radius: 5px; }
            QTreeWidget#toolTree::item { height: 30px; border: 1px solid transparent; }
            QTreeWidget#toolTree::item:hover { border-color: palette(mid); border-radius: 5px; }
            QTreeWidget#toolTree::item:selected {
                background: palette(highlight); color: palette(highlighted-text); border: none;
            }
            QTreeWidget#toolTree::branch:!has-children:selected { background: palette(highlight); }
            QTreeWidget#toolTree::item:focus:!selected { border-color: palette(window-text); }
            QPushButton#homeNavigation, QPushButton#taskNavigation, QPushButton#aboutNavigation,
            QPushButton#settingsNavigation {
                background: palette(base); border: 2px solid palette(midlight); border-radius: 6px;
            }
            QPushButton#homeNavigation:checked, QPushButton#taskNavigation:checked,
            QPushButton#aboutNavigation:checked, QPushButton#settingsNavigation:checked {
                background: palette(highlight); color: palette(highlighted-text);
            }
            QPushButton#homeNavigation:hover, QPushButton#taskNavigation:hover,
            QPushButton#aboutNavigation:hover, QPushButton#settingsNavigation:hover {
                border-color: palette(mid);
            }
            QPushButton#homeNavigation:focus, QPushButton#taskNavigation:focus,
            QPushButton#aboutNavigation:focus, QPushButton#settingsNavigation:focus,
            QPushButton#homeNavigation:checked:focus, QPushButton#taskNavigation:checked:focus,
            QPushButton#aboutNavigation:checked:focus, QPushButton#settingsNavigation:checked:focus {
                border-color: palette(window-text);
            }
        """)

        self.refresh_icons()
        self.set_task_status(0, 0)

    def refresh_icons(self) -> None:
        palette = self.palette()
        self._toggle.setIcon(tool_icon("navigation", palette))
        self._home.setIcon(tool_icon("home", palette))
        self._settings.setIcon(tool_icon("settings", palette))
        self._tasks_icon = tool_icon("tasks", palette)
        self._render_task_button()
        if ABOUT_TOOL_ID in self._icon_names:
            self._about.setIcon(tool_icon(self._icon_names[ABOUT_TOOL_ID], palette))
        for tool_id, item in self._items.items():
            item.setIcon(0, tool_icon(self._icon_names[tool_id], palette))

    def _activate_item(self, item: QTreeWidgetItem, column: int) -> None:
        tool_id = item.data(column, Qt.ItemDataRole.UserRole)
        if isinstance(tool_id, str):
            self.tool_requested.emit(tool_id)
        else:
            item.setExpanded(not item.isExpanded())

    def select_tool(self, tool_id: str | None) -> None:
        """仅在主窗口切换成功后调用；None 选中独立首页。"""
        tree = self._tree
        tree.clearSelection()
        self._home.setChecked(tool_id is None)
        self._tasks.setChecked(False)
        self._about.setChecked(tool_id == ABOUT_TOOL_ID)
        self._settings.setChecked(False)
        item = self._items.get(tool_id) if tool_id is not None else None
        if item is not None:
            tree.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            tree.scrollToItem(item)

    def select_settings(self) -> None:
        """仅由主窗口在设置页切换成功后调用。"""
        tree = self._tree
        tree.clearSelection()
        self._home.setChecked(False)
        self._tasks.setChecked(False)
        self._about.setChecked(False)
        self._settings.setChecked(True)

    def select_tasks(self) -> None:
        self._tree.clearSelection()
        self._home.setChecked(False)
        self._about.setChecked(False)
        self._settings.setChecked(False)
        self._tasks.setChecked(True)

    def set_task_status(self, active: int, cancelling: int) -> None:
        self._task_count = active
        message = f"任务中心 · 运行中 {active}" if active else "任务中心 · 无运行中任务"
        if cancelling:
            message += f"（取消中 {cancelling}）"
        self._tasks.setToolTip(message)
        self._tasks.setAccessibleName(message)
        self._render_task_button()

    def _render_task_button(self) -> None:
        count = self._task_count
        # 窄栏的 38px 按钮不并排放图标和双位数；有任务时整颗按钮用作计数徽记。
        self._tasks.setIcon(self._tasks_icon if self._expanded or not count else QIcon())
        if self._expanded:
            self._tasks.setText(f"任务中心 · {count} 项运行中" if count else "任务中心")
        else:
            self._tasks.setText(str(count) if count else "")

    def adapt_to_width(self, width: int) -> None:
        narrow = width < self._COMPACT_BELOW
        if narrow != self._narrow:
            self._narrow = narrow
            self._set_expanded(not narrow)

    def dismiss_on_narrow(self) -> None:
        """手动展开用于选择；窄窗成功选页后把空间交还给页面。"""
        if self._narrow:
            self._set_expanded(False)

    def _set_expanded(self, expanded: bool) -> None:
        if not expanded and self._tree.hasFocus():
            self._toggle.setFocus()
        self._tree.setVisible(expanded)
        self._rail_space.setVisible(not expanded)
        self._heading.setVisible(expanded)
        self._expanded = expanded
        self._home.setText("首页" if expanded else "")
        self._render_task_button()
        self._about.setText("关于与更新" if expanded else "")
        self._settings.setText("设置" if expanded else "")
        self.setFixedWidth(204 if expanded else 54)
        action = "收起工具导航" if expanded else "展开工具导航"
        self._toggle.setToolTip(action)
        self._toggle.setAccessibleName(action)
        if expanded:
            current = self._tree.currentItem()
            if current is not None:
                self._tree.scrollToItem(current)
