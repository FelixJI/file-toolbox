"""文档整理页的小型手写组件：三栏复核工作区与分组标题。

ReviewWorkspace 在宽窗口把分组、预览与差异、属性与决定并排成三栏；窄窗口改为同一
QStackedWidget 内分区切换，避免撑大页面最小宽度（主窗口会套 QScrollArea）。面板本身由
页面构造并传入，切换布局只重新挂载，不复制控件，键盘与多选行为保持不变。
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.core.document_batch import DecisionGroup, SourceRef

# 低于此宽度（Qt 逻辑像素）三栏改为分区切换；950 宽窗口减去导航栏后落入窄模式。
WIDE_ABOVE = 980
_SECTION_LABEL = "分区"
# 宽屏三栏占比：左栏分组与材料约三成，中栏预览与差异最宽，右栏属性与决定。
_SHARES = (30, 40, 30)


def group_caption(index: int, group: DecisionGroup, labels: dict[str, str]) -> str:
    """分组标题带稳定序号标识、状态与代表文件名；成员数只是附带信息。"""
    state = labels[group.state]
    if group.representative is not None:
        name = group.representative.relative_path.rpartition("/")[2]
        return f"G{index + 1} · {state} · 代表 {name} · {len(group.members)} 个成员"
    return f"G{index + 1} · {state} · 未选代表 · {len(group.members)} 个成员"


def member_role(group: DecisionGroup, member: SourceRef) -> str:
    """成员在组内的角色：代表 / 非代表 / 候选 / 补充协议。"""
    if group.state == "supplement":
        return "补充协议"
    if group.representative is None:
        return "候选"
    return "代表" if group.representative == member else "非代表"


def member_caption(
    source_name: str, group: DecisionGroup, member: SourceRef, labels: dict[str, str]
) -> str:
    """成员行：文件名开头，角色在后；代表/非代表/补充协议显式可见。"""
    return f"{source_name}  · {labels[group.state]}·{member_role(group, member)}"


class ReviewWorkspace(QWidget):
    """三栏/分区切换容器；``wide`` 记录当前模式，``section_combo`` 只在窄模式可见。"""

    def __init__(
        self,
        panels: tuple[QWidget, QWidget, QWidget],
        titles: tuple[str, str, str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._panels = panels
        self._titles = titles
        self._wide: bool | None = None
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._section_row = QWidget()
        row = QHBoxLayout(self._section_row)
        row.setContentsMargins(0, 0, 0, 0)
        caption = QLabel(_SECTION_LABEL)
        self.section_combo = QComboBox()
        self.section_combo.setObjectName("cmb_review_section")
        self.section_combo.setAccessibleName("复核分区")
        for title in titles:
            self.section_combo.addItem(title)
        caption.setBuddy(self.section_combo)
        row.addWidget(caption)
        row.addWidget(self.section_combo, 1)
        layout.addWidget(self._section_row)
        # 当前文件标识：窄窗在页面里滚动后仍能从预览/决定各自的标题看到，不依赖树。
        self.lbl_current = QLabel()
        self.lbl_current.setObjectName("lbl_current_file")
        self.lbl_current.setWordWrap(True)
        self.lbl_current.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_current)
        self.stack = QStackedWidget()
        self.stack.setObjectName("review_sections")
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setObjectName("review_columns")
        layout.addWidget(self.stack, 1)
        layout.addWidget(self.splitter, 1)
        # 窄模式底部的分区按钮：滚到决定控件下方时不必回到顶部也能切分区。
        self._section_row_bottom = QWidget()
        bottom = QHBoxLayout(self._section_row_bottom)
        bottom.setContentsMargins(0, 0, 0, 0)
        self.section_buttons: list[QPushButton] = []
        for index, title in enumerate(titles):
            button = QPushButton(title)
            button.setObjectName(f"btn_section_{index}")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.clicked.connect(lambda _checked=False, index=index: self.show_section(index))
            bottom.addWidget(button)
            self.section_buttons.append(button)
        self.section_buttons[0].setChecked(True)
        layout.addWidget(self._section_row_bottom)
        self.section_combo.currentIndexChanged.connect(self._section_changed)
        self._adapt(self.width())

    @property
    def wide(self) -> bool:
        return self._wide is True

    def set_current(self, text: str) -> None:
        self.lbl_current.setText(text)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._adapt(event.size().width())

    def show_section(self, index: int) -> None:
        """窄模式切换分区；宽模式三栏同时可见，只把焦点交给对应面板。"""
        self.section_combo.setCurrentIndex(index)
        self._section_changed(index)

    def _section_changed(self, index: int) -> None:
        for number, button in enumerate(self.section_buttons):
            button.setChecked(number == index)
        if not self.wide:
            self.stack.setCurrentIndex(index)

    def _adapt(self, width: int) -> None:
        wide = width >= WIDE_ABOVE
        if wide == self._wide:
            return
        self._wide = wide
        for panel in self._panels:
            panel.setParent(self)  # 先从旧容器摘下：QSplitter/QStackedWidget 随 ChildRemoved 清理
        if wide:
            for index, panel in enumerate(self._panels):
                self.splitter.addWidget(panel)
                panel.show()  # setParent 会把可见子控件隐藏：三栏并排时需重新显示
                self.splitter.setStretchFactor(index, _SHARES[index])
            sizes = [width * share // sum(_SHARES) for share in _SHARES]
            sizes[-1] += max(width - sum(sizes), 0)
            self.splitter.setSizes(sizes)
            self.splitter.show()
            self.stack.hide()
            self._section_row.hide()
            self._section_row_bottom.hide()
            return
        for panel in self._panels:
            self.stack.addWidget(panel)
        self.stack.show()
        self.splitter.hide()
        self._section_row.show()
        self._section_row_bottom.show()
        self.stack.setCurrentIndex(max(self.section_combo.currentIndex(), 0))
        current = self.stack.currentWidget()
        if current is not None:
            current.show()


class FlowLayout(QLayout):
    """常驻动作栏布局：放得下时一行排开，窄窗口按可用宽度自动折行（沿用 Qt 手册 Flow Layout 的做法）。

    最小宽度只取决于最宽的一项，不再撑大页面（主窗口在窄窗套滚动区，横向不该出现滚动条）；
    高度随行数变化，经 heightForWidth 告知外层布局；隐藏的项（如「取消」）不占位。
    动态入口（AI/本地增强）用 addWidget 追加在常驻按钮之后，与原布局中「取消」之后的插入位置一致。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setContentsMargins(0, 0, 0, 0)
        self._items: list[QLayoutItem] = []

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._arrange(QRect(0, 0, width, 0), dry_run=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._arrange(rect, dry_run=False)

    def sizeHint(self) -> QSize:
        """偏好宽度是一行排开的总宽（与原单行布局相同）；更窄时按 heightForWidth 折行。"""
        items = [item for item in self._items if not item.isEmpty()]
        width = sum(item.sizeHint().width() for item in items) + self._spacing() * max(
            len(items) - 1, 0
        )
        height = max((item.sizeHint().height() for item in items), default=0)
        margins = self.contentsMargins()
        return QSize(width, height) + QSize(
            margins.left() + margins.right(), margins.top() + margins.bottom()
        )

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            if not item.isEmpty():
                size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _spacing(self, vertical: bool = False) -> int:
        widget = self.parentWidget()
        if widget is not None:
            metric = (
                QStyle.PixelMetric.PM_LayoutVerticalSpacing
                if vertical
                else QStyle.PixelMetric.PM_LayoutHorizontalSpacing
            )
            value = widget.style().pixelMetric(metric)
            if value >= 0:
                return value
        return 6

    def _arrange(self, rect: QRect, *, dry_run: bool) -> int:
        """逐项排布：放不下就换行；dry_run 只算高度（heightForWidth），不改任何子项几何。"""
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        gap, vgap = self._spacing(), self._spacing(vertical=True)
        x, y, line_height = area.x(), area.y(), 0
        for item in self._items:
            if item.isEmpty():
                continue
            hint = item.sizeHint()
            if line_height and x + hint.width() > area.right() + 1:
                x = area.x()
                y += line_height + vgap
                line_height = 0
            if not dry_run:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + gap
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + margins.bottom()


class AiPreviewDialog(QDialog):
    """AI 发送预览确认：展示目标、模型、实际采样范围与完整发送内容；只有显式点「发送」才授权一次请求。

    缺省按钮是「取消」：回车或关闭都不会发送；窗口按可用屏幕放大，正文片段尽量不用滚动就能核对。"""

    PREFERRED_SIZE = (760, 540)
    SCREEN_MARGIN = 40

    def __init__(self, lines: Sequence[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ai_preview_dialog")
        self.setWindowTitle("确认发送内容")
        self.setModal(True)
        self._fit_to_screen()
        layout = QVBoxLayout(self)
        head = QLabel(
            "将向外部服务发送下列内容（含正文片段）。请核对目标、采样范围与片段；"
            "发送只进行一次，不重发、不改投其他地址。"
        )
        head.setWordWrap(True)
        layout.addWidget(head)
        summary = QPlainTextEdit()
        summary.setReadOnly(True)
        summary.setPlainText("\n".join(lines[:-1]))
        summary.setMinimumHeight(96)
        summary.setMaximumHeight(160)
        layout.addWidget(summary)
        layout.addWidget(QLabel("实际发送内容（JSON）："))
        self.body = QPlainTextEdit()
        self.body.setReadOnly(True)
        self.body.setPlainText(lines[-1] if lines else "")
        layout.addWidget(self.body, 1)
        buttons = QHBoxLayout()
        self.btn_send = QPushButton("发送一次")
        self.btn_send.setObjectName("btn_ai_send")
        self.btn_send.setAutoDefault(False)  # 回车不发送；必须是明确的点击
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("btn_ai_cancel")
        self.btn_cancel.setDefault(True)
        buttons.addWidget(self.btn_send)
        buttons.addWidget(self.btn_cancel)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.btn_send.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)

    def _fit_to_screen(self) -> None:
        """期望 760×540；屏幕更小时留出边距，绝不超出可用区域。"""
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        width, height = self.PREFERRED_SIZE
        if available is not None:
            width = min(width, max(available.width() - self.SCREEN_MARGIN, 320))
            height = min(height, max(available.height() - self.SCREEN_MARGIN, 240))
        self.resize(width, height)
