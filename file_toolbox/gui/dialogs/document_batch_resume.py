"""桌面续审的只读预览。用户可核对变化、当前待定组和仍可交付的材料。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.core.document_batch import DecisionGroup, SourceRef
from file_toolbox.core.document_batch.resume import ResumePlan

DISCLAIMER = (
    "应用后只替换当前草稿，原导出预览随之失效。不会自动保存、导出或选择新版。"
    "旧决定文件和原件保持不变。"
)


def visible_text(value: str) -> str:
    """不可信路径按纯文本显示：控制符（换行、终端转义、双向覆盖、零宽字符等）转为可见转义。"""
    return "".join(char if char.isprintable() else f"\\u{ord(char):04x}" for char in value)


def _ref(source: SourceRef) -> str:
    return f"{visible_text(source.root_id)}:{visible_text(source.relative_path)}"


@dataclass(frozen=True, slots=True)
class ExportOutlook:
    """草稿中各类分组在后续导出时的处理方式。"""

    supplement: int  # 补充协议组：每组一份，导出时逐份复制，不需要代表
    represented: int  # 已审阅且已指定代表：导出时各复制 1 份代表
    unrepresented: int  # 已审阅但未指定代表：不复制
    pending: int  # 待定：不复制


def export_outlook(groups: Iterable[DecisionGroup]) -> ExportOutlook:
    """按 export.plan_export 的选择条件区分代表、补充协议与未交付组。"""
    counts = {"supplement": 0, "represented": 0, "unrepresented": 0, "pending": 0}
    for group in groups:
        if group.state == "supplement":
            counts["supplement"] += 1
        elif group.state == "reviewed":
            counts["represented" if group.representative is not None else "unrepresented"] += 1
        else:
            counts["pending"] += 1
    return ExportOutlook(**counts)


def resume_lines(plan: ResumePlan, notes: Sequence[str] = ()) -> list[str]:
    """变化只展示来源与原因，不含正文片段。"""
    outlook = export_outlook(plan.decisions.groups)
    # 新增或受影响的组一律待定。沿用的组中也可能有上次尚未审完的组。
    kept_pending = plan.retained_groups - (len(plan.decisions.groups) - outlook.pending)
    lines = [
        *notes,
        f"保留原分组 {plan.retained_groups} 组，撤下人工确认 {plan.cleared_reviews} 条。",
        f"待定 {outlook.pending} 组，其中 {kept_pending} 组沿用上次的待定状态。",
        "",
        f"需核对的变化（{len(plan.changes)} 处）",
    ]
    lines.extend(f"  {_ref(change.source)}  {change.reason}" for change in plan.changes)
    if not plan.changes:
        lines.append("  （无）")
    if plan.weak_matches:
        lines.extend(
            [
                "",
                f"仅文字相似，已保留原选择。建议核对以下 {len(plan.weak_matches)} 对材料。",
                *(f"  {_ref(old)} ↔ {_ref(new)}" for old, new in plan.weak_matches),
            ]
        )
    lines.extend(
        [
            "",
            "后续导出范围（以导出预览为准）",
            f"  已指定代表 {outlook.represented} 组，每组复制 1 份代表。",
            f"  补充协议 {outlook.supplement} 组逐份复制，无需指定代表。",
            f"  已审阅但未指定代表 {outlook.unrepresented} 组、待定 {outlook.pending} 组暂不复制。",
        ]
    )
    return lines


class ResumePreviewDialog(QDialog):
    """续审预览默认取消，只有用户明确应用时才进入确认检查。

    正文按控件宽度折行，窄窗口（主窗口套滚动区）下也能完整查看；旧决定文件里的路径
    只以可见转义的纯文本显示。"""

    PREFERRED_SIZE = (580, 404)
    SCREEN_MARGIN = 40
    MINIMUM_WIDTH = 320

    def __init__(
        self, plan: ResumePlan, notes: Sequence[str] = (), parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.setObjectName("resume_preview_dialog")
        self.setWindowTitle("续审预览")
        self.setModal(True)
        self.setMinimumWidth(self.MINIMUM_WIDTH)
        self._fit_to_screen()
        layout = QVBoxLayout(self)
        self.summary = QLabel(
            f"共 {len(plan.decisions.groups)} 组材料，{plan.pending_groups} 组待定"
        )
        font = self.summary.font()
        font.setBold(True)
        self.summary.setFont(font)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.head = QLabel(DISCLAIMER)
        self.head.setObjectName("lbl_resume_head")
        self.head.setWordWrap(True)
        self.head.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.head)
        self.body = QPlainTextEdit()
        self.body.setObjectName("resume_body")
        self.body.setReadOnly(True)
        self.body.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.body.setPlainText("\n".join(resume_lines(plan, notes)))
        layout.addWidget(self.body, 1)
        buttons = QHBoxLayout()
        self.btn_apply = QPushButton("应用到当前草稿")
        self.btn_apply.setObjectName("btn_resume_apply")
        self.btn_apply.setAutoDefault(False)  # 回车不应用；必须是明确的点击
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("btn_resume_cancel")
        self.btn_cancel.setDefault(True)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_apply)
        buttons.addWidget(self.btn_cancel)
        layout.addLayout(buttons)
        self.btn_apply.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)

    def _fit_to_screen(self) -> None:
        """期望 640×520；屏幕更小时留出边距，绝不超出可用区域。"""
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        width, height = self.PREFERRED_SIZE
        if available is not None:
            width = min(width, max(available.width() - self.SCREEN_MARGIN, self.MINIMUM_WIDTH))
            height = min(height, max(available.height() - self.SCREEN_MARGIN, 240))
        self.resize(width, height)
