"""文档整理页的小型手写组件：三栏复核工作区与分组标题。

ReviewWorkspace 在宽窗口把分组、预览与差异、属性与决定并排成三栏；窄窗口改为同一
QStackedWidget 内分区切换，避免撑大页面最小宽度（主窗口会套 QScrollArea）。面板本身由
页面构造并传入，切换布局只重新挂载，不复制控件，键盘与多选行为保持不变。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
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
