"""独立首页：只呈现登记与偏好，不导入、构造或探测任何业务页。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from unicodedata import normalize

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QKeyEvent, QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common.tool_registry import NavigationGroup, ToolCategory, ToolSpec
from file_toolbox.gui.home_preferences import HomePreferences
from file_toolbox.gui.tool_navigation import tool_icon

_GAP = 12
_MARGIN = 20
_CARD_WIDTH = 250  # 用来选择列数，不固定卡片宽高；文本可以换行。
_APP_LABELS = {"word": "Word", "excel": "Excel", "ppt": "PowerPoint"}
_ENGINE_LABELS = {"office": "Microsoft Office", "wps": "WPS"}
_SECTION_ORDER = {group: index for index, group in enumerate(NavigationGroup)}
# 展示可选安装项，不探测本机依赖。pdfplumber 来自 pyproject.toml 的 invoice extra。
_OPTIONAL_DEPENDENCIES = {"invoice": "PDF 发票解析需 pdfplumber（invoice 扩展）"}


def _declared_dependencies(spec: ToolSpec) -> str:
    parts: list[str] = []
    groups: dict[tuple[str, ...], list[str]] = {}
    for need in spec.office_needs:
        groups.setdefault(need.engines, []).append(_APP_LABELS.get(need.kind, need.kind))
    for engines, apps in groups.items():
        suites = " / ".join(_ENGINE_LABELS.get(engine, engine) for engine in engines)
        parts.append(f"{'、'.join(apps)} 文件需 Windows + {suites}")
    if spec.requires_pandoc:
        parts.append("转 Word 需 Pandoc")
    if optional := _OPTIONAL_DEPENDENCIES.get(spec.tool_id):
        parts.append(optional)
    return "；".join(parts)


def _search_text(text: str) -> str:
    return normalize("NFKC", text).casefold()


def _label(text: str, *, bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    if bold:
        font = label.font()
        font.setBold(True)
        label.setFont(font)
    return label


class _OpenButton(QPushButton):
    def keyPressEvent(self, event: QKeyEvent) -> None:
        # 普通 QWidget 工作区没有 QDialog 的默认按钮；卡片仍支持 Enter。
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)


class _ToolCard(QFrame):
    def __init__(
        self, spec: ToolSpec, open_tool: Callable[[str], None], favorite: Callable[[str], None]
    ) -> None:
        super().__init__()
        self.setObjectName("toolCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._pressed = False
        self.details = _label(spec.description or spec.capability)
        dependencies = _declared_dependencies(spec)
        status = f"{dependencies}（未检测）" if dependencies else "无 Office 或 Pandoc 依赖"
        self.requirements = _label(f"未检测 · {dependencies}" if dependencies else status)
        self.requirements.setAccessibleName(status)
        self.requirements.setObjectName("cardRequirements")
        for label in (self.details, self.requirements):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self.open_button = _OpenButton(spec.label)
        self.open_button.setObjectName("openTool")
        self.open_button.setIcon(tool_icon(spec.icon_name, self.palette()))
        self.open_button.setIconSize(QSize(16, 16))
        self.open_button.setAccessibleDescription(f"{self.details.text()} {status}")
        self.open_button.clicked.connect(lambda: open_tool(spec.tool_id))
        self.open_button.installEventFilter(self)
        self.star: QToolButton | None = None
        heading = QHBoxLayout()
        heading.setSpacing(4)
        heading.addWidget(self.open_button, 1)
        if spec.category is ToolCategory.BUSINESS:
            self.star = QToolButton()
            self.star.setObjectName("favoriteTool")
            self.star.setIcon(tool_icon("star", self.palette()))
            self.star.setFixedSize(34, 34)
            self.star.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.star.setCheckable(True)
            self.star.clicked.connect(lambda: favorite(spec.tool_id))
            self.set_favorite(False)
            heading.addWidget(self.star)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)
        layout.addLayout(heading)
        layout.addWidget(self.details)
        layout.addStretch(1)
        layout.addWidget(self.requirements)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._pressed:
            self._pressed = False
            event.accept()
            if self.rect().contains(event.position().toPoint()):
                self.open_button.setFocus(Qt.FocusReason.MouseFocusReason)
                self.open_button.click()
        else:
            super().mouseReleaseEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.open_button and event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
        ):
            self.setProperty("openFocused", event.type() == QEvent.Type.FocusIn)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()
        return super().eventFilter(watched, event)

    def set_favorite(self, selected: bool) -> None:
        if self.star is not None:
            self.star.setChecked(selected)
            action = "取消收藏" if selected else "收藏"
            self.star.setToolTip(action)
            self.star.setAccessibleName(f"{action}：{self.open_button.text()}")


class _CardSection(QWidget):
    """同一套卡片布局服务三个分区；变列或过滤时保留已有控件。"""

    def __init__(self, title: str, empty_text: str, home: HomePage) -> None:
        super().__init__()
        self._home = home
        self.cards: dict[str, _ToolCard] = {}
        self.active_ids: tuple[str, ...] = ()
        self._columns = 0
        self.heading = _label(title, bold=True)
        self.empty = _label(empty_text)
        self.grid = QGridLayout()
        self.grid.setSpacing(_GAP)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self.heading)
        layout.addWidget(self.empty)
        layout.addLayout(self.grid)

    def display(self, ids: tuple[str, ...], columns: int, favorites: tuple[str, ...]) -> None:
        for tool_id in ids:
            if tool_id not in self.cards:
                self.cards[tool_id] = _ToolCard(
                    self._home.specs[tool_id],
                    self._home.tool_requested.emit,
                    self._home.favorite_requested.emit,
                )
            self.cards[tool_id].set_favorite(tool_id in favorites)
        if ids == self.active_ids and columns == self._columns:
            return
        for tool_id in self.active_ids:
            card = self.cards[tool_id]
            self.grid.removeWidget(card)
            if tool_id not in ids:
                card.hide()
        self.active_ids = ids
        self._columns = columns
        self.empty.setVisible(not ids)
        for n in range(4):
            self.grid.setColumnStretch(n, int(n < columns))
        for index, tool_id in enumerate(ids):
            card = self.cards[tool_id]
            self.grid.addWidget(card, index // columns, index % columns)
            card.show()


class HomePage(QWidget):
    tool_requested = Signal(str)
    favorite_requested = Signal(str)
    restore_requested = Signal(bool)
    tasks_requested = Signal()

    def __init__(self, specs: Sequence[ToolSpec], preferences: HomePreferences) -> None:
        super().__init__()
        self.setObjectName("toolHome")
        self.setAccessibleName("工具首页")
        self._preferences = preferences
        ordered = sorted(
            specs,
            key=lambda spec: (
                spec.category is ToolCategory.SYSTEM,
                _SECTION_ORDER[spec.group],
                spec.order,
            ),
        )
        self.specs = {spec.tool_id: spec for spec in ordered}
        self._search_entries = {
            spec.tool_id: (
                _search_text(spec.label),
                _search_text(" ".join((spec.label, spec.capability, *spec.keywords))),
            )
            for spec in ordered
        }

        self.search = QLineEdit()
        self.search.setObjectName("toolSearch")
        self.search.setPlaceholderText("搜索名称或关键词，如：重命名、PDF")
        self.search.setAccessibleName("搜索工具")
        self.search.setAccessibleDescription("回车打开第一个结果，Esc 退出搜索。")
        self.search.addAction(
            tool_icon("search", self.palette()), QLineEdit.ActionPosition.LeadingPosition
        )
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._refresh)
        self.search.returnPressed.connect(self._open_first_result)
        self.restore = QCheckBox("启动时恢复上次打开的工具")
        self.restore.setChecked(preferences.restore_last)
        self.restore.toggled.connect(self.restore_requested.emit)
        bar = QHBoxLayout()
        bar.setSpacing(_GAP)
        bar.addWidget(self.search, 1)
        bar.addWidget(_label("Ctrl+K"))
        options = QVBoxLayout()
        options.setContentsMargins(_MARGIN, 16, _MARGIN, 10)
        options.setSpacing(8)
        options.addLayout(bar)
        options.addWidget(self.restore)
        self._running_tasks = QWidget()
        self._running_tasks.hide()
        running = QHBoxLayout(self._running_tasks)
        running.setContentsMargins(0, 0, 0, 0)
        self._running_summary = _label("")
        self._running_summary.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        running.addWidget(self._running_summary, 1)
        self.btn_tasks = _OpenButton("查看任务中心")
        self.btn_tasks.clicked.connect(self.tasks_requested.emit)
        running.addWidget(self.btn_tasks)
        options.addWidget(self._running_tasks)
        self._preference_warning = _label("")
        self._preference_warning.hide()
        options.addWidget(self._preference_warning)

        self.scroll_area = QScrollArea()
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        content = QWidget()
        content.setObjectName("homeContent")
        sections = QVBoxLayout(content)
        sections.setContentsMargins(_MARGIN, 4, _MARGIN, 18)
        sections.setSpacing(16)
        self.favorites = _CardSection("收藏", "", self)
        self.recent = _CardSection("最近使用", "", self)
        self.catalog = _CardSection("全部工具", "没有匹配的工具，试试其他关键词。", self)
        for section in (self.favorites, self.recent, self.catalog):
            sections.addWidget(section)
        sections.addStretch(1)
        self.scroll_area.setWidget(content)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addLayout(options)
        layout.addWidget(self.scroll_area, 1)
        self.setStyleSheet("""
            QWidget#homeContent { background: palette(window); }
            QFrame#toolCard {
                background: palette(base); border: 2px solid palette(midlight); border-radius: 8px;
            }
            QFrame#toolCard:hover {
                background: palette(alternate-base); border-color: palette(mid);
            }
            QFrame#toolCard[openFocused="true"], QFrame#toolCard[openFocused="true"]:hover {
                border-color: palette(highlight);
            }
            QLabel#cardRequirements { background: palette(alternate-base); padding: 4px; }
            QLineEdit#toolSearch, QPushButton#openTool, QToolButton#favoriteTool {
                background: palette(base); border: 2px solid palette(midlight); border-radius: 6px;
            }
            QLineEdit#toolSearch { padding: 6px; }
            QPushButton#openTool {
                padding: 6px 4px; font-weight: bold; text-align: left;
                background: transparent; border-color: transparent;
            }
            QToolButton#favoriteTool:checked {
                background: palette(highlight); color: palette(highlighted-text);
            }
            QToolButton#favoriteTool:hover { border-color: palette(mid); }
            QLineEdit#toolSearch:focus, QToolButton#favoriteTool:focus {
                border-color: palette(highlight);
            }
            QToolButton#favoriteTool:checked:focus { border-color: palette(window-text); }
        """)
        self._refresh()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._refresh()

    def focus_search(self, *, clear: bool = False) -> None:
        if clear:
            self.search.clear()
        self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search.selectAll()
        self.scroll_area.verticalScrollBar().setValue(0)

    def show_running_tasks(self, names: list[str]) -> None:
        if names:
            summary = "、".join(names[:3])
            if len(names) > 3:
                summary += "等"
            self._running_summary.setText(f"运行中 {len(names)} 项：{summary}")
        elif self.btn_tasks.hasFocus():
            self.search.setFocus()
        self._running_tasks.setVisible(bool(names))

    def show_preference_warning(self, message: str) -> None:
        self._preference_warning.setText(message)
        self._preference_warning.setVisible(bool(message))

    def update_preferences(self, preferences: HomePreferences) -> None:
        self._preferences = preferences
        with QSignalBlocker(self.restore):
            self.restore.setChecked(preferences.restore_last)
        self._refresh()

    def _refresh(self) -> None:
        query = " ".join(_search_text(self.search.text()).split())
        prefs = self._preferences
        ids = tuple(self.specs)
        if query:
            terms = query.split()
            matches = [
                tool_id
                for tool_id, (_, text) in self._search_entries.items()
                if all(term in text for term in terms)
            ]

            def priority(tool_id: str) -> tuple[bool, bool, bool]:
                label = self._search_entries[tool_id][0]
                return label != query, not label.startswith(query), query not in label

            ids = tuple(sorted(matches, key=priority))
        self.catalog.heading.setText(f"搜索结果 · {len(ids)} 项" if query else "全部工具")
        focused = self.focusWidget()
        self.favorites.setVisible(not query and bool(prefs.favorites))
        self.recent.setVisible(not query and bool(prefs.recent))
        # 预留滚动条宽度，滚动条出现/消失时不来回切换列数。
        reserve = self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
        usable = self.width() - 2 * _MARGIN - reserve
        columns = max(1, min(4, (usable + _GAP) // (_CARD_WIDTH + _GAP)))
        previous: QWidget = self.restore
        for section, items in (
            (self.favorites, prefs.favorites if not query else ()),
            (self.recent, prefs.recent if not query else ()),
            (self.catalog, ids),
        ):
            section.display(items, columns, prefs.favorites)
            for tool_id in items:
                card = section.cards[tool_id]
                QWidget.setTabOrder(previous, card.open_button)
                previous = card.open_button
                if card.star is not None:
                    QWidget.setTabOrder(card.open_button, card.star)
                    previous = card.star
        if focused is not None and self.isVisible() and not focused.isVisible():
            self.search.setFocus()

    def _open_first_result(self) -> None:
        if self.search.text().strip() and self.catalog.active_ids:
            self.tool_requested.emit(self.catalog.active_ids[0])
