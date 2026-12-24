"""文档整理 Tab（手写 PySide6 页）：扫描 → 归组与复核 → 导出 → 报告，同一工具内切换。

与 CLI 共用 ReviewSession 与导出计划/执行器；本页只负责输入、决定编辑、预览失效与
TaskLifecycle 接线。复核步骤宽屏为三栏（分组与材料 / 原文预览与差异 / 属性与决定），窄窗
改为分区切换。原文预览按指纹复核后在后台单条提取，任何切组、选文件、重扫、载入、回退
或异步失败都会丢弃过期结果。预览只读；任何输入或决定变化都使导出预览失效，执行前必须
重新预览并明确确认。待定/未选是正常跳过；只有人工指定的代表会被复制，冲突绝不覆盖。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from PySide6.QtCore import QEvent, QItemSelectionModel, QObject, QSignalBlocker, Qt, QThread, QTimer
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common import settings
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.document_ai import (
    SETTINGS_KEY,
    CredentialResolver,
    ServiceConfig,
    environment_credential,
)
from file_toolbox.core.document_batch import (
    DEFAULT_REPORT_NAME,
    FIELD_NAMES,
    AcceptedField,
    DecisionGroup,
    DocumentSuggestion,
    ExportConfig,
    ExportItem,
    ExportPlan,
    ExportResult,
    ExtractedText,
    FieldSuggestion,
    ManualReview,
    NamingRules,
    ReviewDecisions,
    ReviewReport,
    ReviewSession,
    RootMap,
    ScopeMode,
    SourceRef,
    SuggestionSet,
    adopt_fields,
    draft_decisions,
    edit_accepted,
    execute_export,
    load_decisions,
    load_export_config,
    load_rules,
    plan_export,
    reject_fields,
    to_accepted,
    validate_category,
    validate_decisions,
    write_decisions,
    write_suggestions,
)
from file_toolbox.core.document_batch.ai_batch import load_for_review
from file_toolbox.core.document_batch.ai_fields import FIELD_LABELS, accepted_map, original_name
from file_toolbox.core.document_batch.decisions import Approval, Signature, Validity
from file_toolbox.core.document_batch.extraction import extract_text
from file_toolbox.core.document_batch.relations_decisions import relations_of
from file_toolbox.core.document_batch.relations_result import RelationResult
from file_toolbox.core.document_batch.relations_schema import RELATION_LABELS
from file_toolbox.core.document_batch.suggestions import MODE_LABELS
from file_toolbox.gui.dialogs.document_ai_batch_dialog import DocumentAIBatchDialog
from file_toolbox.gui.dialogs.document_augment_dialog import DocumentAugmentDialog
from file_toolbox.gui.dialogs.document_batch_panels import (
    AiPreviewDialog,
    FlowLayout,
    ReviewWorkspace,
    group_caption,
    member_caption,
    member_role,
)
from file_toolbox.gui.dialogs.document_batch_relations_panel import (
    COMPARE_KIND,
    RelationsCoordinator,
    _facts,
)
from file_toolbox.gui.dialogs.document_batch_resume import ResumePreviewDialog, visible_text
from file_toolbox.gui.task_lifecycle import TaskLifecycle
from file_toolbox.gui.workers.document_ai_batch_worker import BatchContext
from file_toolbox.gui.workers.document_augment_worker import (
    MAX_SELECTION,
    AugmentContext,
    check_selection,
)
from file_toolbox.gui.workers.document_batch_worker import (
    DocumentBatchWorker,
    Job,
    ResumeConflict,
    ResumeOutcome,
    ReviewOutcome,
    ScopeOutcome,
    SendOutcome,
    confirm_resume_job,
    resume_job,
    scope_job,
    send_job,
)

# 原文预览单独用轻量 worker（不经 TaskLifecycle 的忙碌门，不锁页面）；测试可替换为可控替身。
PreviewWorker = DocumentBatchWorker
AiPreview = AiPreviewDialog  # 测试可替换为可控替身


def _text(value: object) -> str:
    """界面文字只显示用户能读的值：空值显示为占位符，不暴露 None 等内部值。"""
    return "—" if value is None else str(value)


_LAST_DIR_KEY = "document_batch/last_dir"
_STEPS = ("① 扫描", "② 归组与复核", "③ 导出", "④ 报告")
# 预览显示上限：正文只进控件不入历史；超出部分按行截断并提示。
_PREVIEW_LINES = 400
_COLUMNS = (
    "来源",
    "组",
    "决定",
    "人工复核",
    "分类",
    "状态",
    "理由",
    "SHA-256",
    "格式",
    "大小",
    "覆盖",
)
_SIGNATURES = ("unconfirmed", "present", "absent")
_APPROVALS = ("unconfirmed", "approved", "not_approved")
_VALIDITIES = ("unconfirmed", "valid", "not_valid")
_LABELS = {
    "unconfirmed": "未确认",
    "present": "有签章",
    "absent": "无签章",
    "approved": "已确认",
    "not_approved": "不通过",
    "valid": "有效",
    "not_valid": "无效",
    "pending": "待定",
    "reviewed": "已审阅",
    "supplement": "补充协议",
}
_PHASES = {"scan": "扫描", "extract": "提取", "compare": "比对"}
# 大列表分批更新：每批行数；小批直接渲染，大批经事件循环分批，重扫/关窗丢弃过期回调。
_BATCH_ROWS = 100
# 列宽：来源列文件名优先可读；总宽超出时只在表格内部横向滚动，不撑开页面。
_COLUMN_WIDTHS = (220, 48, 96, 210, 96, 120, 280, 96, 64, 72, 90)
_TABLE_MIN_HEIGHT = 140
_DETAIL_MIN_HEIGHT = 90
_WIDGET_NAMES = (
    "btn_add_root",
    "btn_remove_root",
    "btn_rules",
    "btn_export_dir",
    "btn_config",
    "btn_scan",
    "btn_load_decisions",
    "btn_save_decisions",
    "btn_resume",
    "btn_preview",
    "btn_export",
    "btn_cancel",
    "btn_split",
    "btn_merge",
    "btn_pending",
    "btn_reviewed",
    "btn_supplement",
    "btn_relations",
    "btn_apply_review",
    "btn_clear_review",
    "btn_category",
    "btn_clear_category",
    "btn_augment",
)
_logger = logging.getLogger(__name__)


def _source_cell(source: SourceRef) -> tuple[str, str]:
    """来源列：文件名开头、目录在后；完整来源（根 ID:相对路径）放 tooltip。"""
    folder, _, name = source.relative_path.rpartition("/")
    text = name if not folder else f"{name}  ({folder}/)"
    return text, f"{source.root_id}:{source.relative_path}"


@dataclass(frozen=True)
class _Review:
    """一次扫描/审阅结果及其输入修订号；输入变化后不再可用。"""

    revision: int
    roots: RootMap
    rules: NamingRules | None
    report: ReviewReport


@dataclass(frozen=True, slots=True)
class _Row:
    """表格一行待渲染的数据：来源、各列文本与是否需要关注。"""

    source: SourceRef
    texts: tuple[str, ...]
    tooltip: str
    attention: bool


class _StepLayout(QVBoxLayout):
    """外层滚动只需容纳最小操作区，避免隐藏步骤的建议高度撑开窗口。"""

    def hasHeightForWidth(self) -> bool:
        return False


class DocumentBatchTab(QWidget):
    """文档整理 Tab：惰性构造，后台任务经 TaskLifecycle 统一注册。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._task = TaskLifecycle(self)
        self._history = JsonHistoryStore()
        self._review: _Review | None = None
        self._decisions: ReviewDecisions | None = None
        self._plan: tuple[int, ExportPlan] | None = None
        self._items: dict[SourceRef, ExportItem] = {}
        self._rows: dict[int, SourceRef] = {}
        self._row_data: list[_Row] | None = None
        self._row_cursor = 0
        self._batch_timer = QTimer(self)
        self._batch_timer.setSingleShot(True)
        self._batch_timer.timeout.connect(self._flush_rows)
        self._manual_categories: dict[SourceRef, str] = {}
        self._input_revision = 0
        self._revision = 0
        self._pending: tuple[str, int, Path | None] | None = None
        self._resume_ready: ResumeOutcome | None = None
        self._rules_text = ""
        # 原文预览：每次请求递增令牌；结果回传时必须仍匹配当前令牌、输入修订号与所选来源。
        self._preview_token = 0
        self._preview_worker: PreviewWorker | None = None
        self._preview_worker_source: SourceRef | None = None
        self._preview_worker_token = 0
        self._preview_pending: SourceRef | None = None  # 在途读取期间最后想要的选择
        self._preview_worker_report: _Review | None = None
        self._preview_source: SourceRef | None = None
        self._preview_revision = -1
        self._preview_closing = False
        self._reselect: list[SourceRef] | None = None
        self._member_items: dict[SourceRef, QTreeWidgetItem] = {}
        # AI 建议（#192）：原始建议与已采纳字段分开保存；入口只在设置里启用服务后出现。
        self._suggestions: SuggestionSet | None = None
        self._ai_scope: ScopeOutcome | None = None
        self._ai_source: SourceRef | None = None
        self._batch_dialog: DocumentAIBatchDialog | None = None
        self._batch_sets: dict[SourceRef, SuggestionSet] = {}  # 批量结果按文件挂起，点选文件即载入
        self._batch_bound: tuple[ReviewReport, int, tuple[SourceRef, ...], int] | None = None
        self._batch_stamp = 0  # 输入/配置/选择变化时推进：在途批量响应作废
        self._batch_service: ServiceConfig | None = None  # 绑定时的服务配置：复核时核对未变
        self._batch_context: tuple[str, ...] | None = None  # 挂起的批量建议对应的分类上下文
        # #195 本地增强（MinerU / TEI）：与普通 AI 服务无关；绑定 = 扫描结果、输入修订号、本次选择、戳记。
        self._augment_dialog: DocumentAugmentDialog | None = None
        self._augment_bound: tuple[ReviewReport, int, tuple[SourceRef, ...], int] | None = None
        self._augment_stamp = 0  # 输入/决定/选择变化时推进：在途预览或发送结果作废
        self.btn_augment: QPushButton | None = None
        self._batch_reviewing = False  # 对话框复核引起的选择变化不算“用户换了材料”
        self._ai_credential: CredentialResolver | None = None
        self.btn_ai: QPushButton | None = None
        self.btn_ai_batch: QPushButton | None = None
        self._ai_panel: QGroupBox | None = None
        self.lbl_ai_file: QLabel | None = None
        self._ai_context: tuple[str, ...] | None = None
        """建议/范围建立时的分类上下文快照；上下文一变旧建议即作废。"""
        self._ai_confirming = False
        self._ai_finished_sender: QObject | None = None
        """发送预览确认框是嵌套事件循环：worker 的 finished 会先于确认结果到达，先暂存再收尾。"""
        self._relations = RelationsCoordinator(self)
        self._build_ui()
        self._connect()
        self._sync_actions()

    # 兼容旧 _worker 字段：读写均转发 TaskLifecycle；只有真实 finished 才清空。
    @property
    def _worker(self) -> QThread | None:
        return self._task.worker

    @_worker.setter
    def _worker(self, value: QThread | None) -> None:
        self._task.worker = value

    @property
    def close_pending(self) -> bool:
        return self._task.close_pending

    def handoff_block_reason(self) -> str | None:
        if self._task.busy:
            return "文档整理页正忙，请等当前任务结束后重试。"
        return None

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = _StepLayout(self)
        # 步骤条：每个步骤只展示自己必需的信息，不需要滚动整张长表单。
        self.steps = QTabBar()
        self.steps.setObjectName("steps")
        self.steps.setAccessibleName("文档整理步骤")
        for title in _STEPS:
            self.steps.addTab(title)
        root.addWidget(self.steps)
        self.step_pages = QStackedWidget()
        self.step_pages.setObjectName("step_pages")
        root.addWidget(self.step_pages, 1)
        self._build_scan_step()
        self._build_review_step()
        self._build_export_step()
        self._build_report_step()
        self.steps.currentChanged.connect(self._step_changed)

        # 动作栏常驻：扫描/决定/预览/执行/取消在各步骤都可达，历史契约不变；
        # 宽时一行排开，窄窗口自动折行而不撑大页面。
        self.btn_scan = QPushButton("扫描并审阅")
        self.btn_load_decisions = QPushButton("加载决定…")
        self.btn_save_decisions = QPushButton("保存决定…")
        self.btn_load_decisions.setToolTip(
            "恢复与当前材料完全匹配的决定。有补件或改动时请用“续审”。"
        )
        self.btn_resume = QPushButton("续审…")
        self.btn_resume.setToolTip(
            "补件或材料有改动时，先重新扫描，再选择旧决定。核对哪些组可以保留后，再应用到草稿。"
        )
        self.btn_preview = QPushButton("导出预览")
        self.btn_export = QPushButton("执行导出")
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setVisible(False)
        self._actions = FlowLayout()
        root.addLayout(self._actions)
        for button in (
            self.btn_scan,
            self.btn_load_decisions,
            self.btn_save_decisions,
            self.btn_resume,
            self.btn_preview,
            self.btn_export,
            self.btn_cancel,
        ):
            self._actions.addWidget(button)
        self.lbl_status = QLabel("先添加来源根并扫描；导出前必须预览并确认。")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)
        for button in self.findChildren(QPushButton):
            name = next((n for n in _WIDGET_NAMES if getattr(self, n, None) is button), None)
            if name is not None:
                button.setObjectName(name)

    def _build_scan_step(self) -> None:
        page = QWidget()
        self.step_pages.addWidget(page)
        box = QVBoxLayout(page)
        self._inputs = inputs = QGroupBox("来源根与命名规则")
        grid = QGridLayout(inputs)
        grid.setColumnStretch(1, 1)
        grid.addWidget(QLabel("来源根（ID=目录，可多个）"), 0, 0)
        self.lst_roots = QListWidget()
        self.lst_roots.setMaximumHeight(72)
        grid.addWidget(self.lst_roots, 0, 1, 2, 3)
        self.edt_root = QLineEdit()
        self.edt_root.setPlaceholderText("ID=目录 后回车添加")
        grid.addWidget(self.edt_root, 2, 1)
        self.btn_add_root = QPushButton("添加目录…")
        self.btn_remove_root = QPushButton("移除所选根")
        grid.addWidget(self.btn_add_root, 2, 2)
        grid.addWidget(self.btn_remove_root, 2, 3)
        grid.addWidget(QLabel("命名规则 JSON"), 3, 0)
        self.edt_rules = QLineEdit()
        self.btn_rules = QPushButton("浏览…")
        grid.addWidget(self.edt_rules, 3, 1)
        grid.addWidget(self.btn_rules, 3, 2)
        box.addWidget(inputs)
        box.addStretch(1)

    def _build_export_step(self) -> None:
        page = QWidget()
        self.step_pages.addWidget(page)
        box = QVBoxLayout(page)
        self._export_inputs = inputs = QGroupBox("导出位置与分类配置")
        grid = QGridLayout(inputs)
        grid.setColumnStretch(1, 1)
        grid.addWidget(QLabel("导出目录（同步范围外）"), 0, 0)
        self.edt_export = QLineEdit()
        self.btn_export_dir = QPushButton("浏览…")
        grid.addWidget(self.edt_export, 0, 1)
        grid.addWidget(self.btn_export_dir, 0, 2)
        grid.addWidget(QLabel("导出配置"), 1, 0)
        self.edt_config = QLineEdit()
        self.btn_config = QPushButton("加载配置…")
        grid.addWidget(self.edt_config, 1, 1)
        grid.addWidget(self.btn_config, 1, 2)
        grid.addWidget(QLabel("缺省分类"), 2, 0)
        self.edt_default = QLineEdit(ExportConfig().default_category)
        grid.addWidget(self.edt_default, 2, 1)
        grid.addWidget(QLabel("补充协议分类"), 3, 0)
        self.edt_supplement = QLineEdit(ExportConfig().supplement_category)
        grid.addWidget(self.edt_supplement, 3, 1)
        grid.addWidget(QLabel("分类字段（可选）"), 4, 0)
        self.edt_field = QLineEdit()
        grid.addWidget(self.edt_field, 4, 1)
        grid.addWidget(QLabel("报告文件名"), 5, 0)
        self.edt_report = QLineEdit("export.jsonl")
        grid.addWidget(self.edt_report, 5, 1)
        box.addWidget(inputs)
        box.addWidget(QLabel("导出计划（最近一次预览或执行；输入或决定变化后失效）"))
        self.plan_view = QTextEdit()
        self.plan_view.setReadOnly(True)
        self.plan_view.setMinimumHeight(120)
        self.plan_view.setPlaceholderText("点「导出预览」查看每条材料的状态、目标与理由。")
        box.addWidget(self.plan_view, 1)

    def _build_report_step(self) -> None:
        page = QWidget()
        self.step_pages.addWidget(page)
        box = QVBoxLayout(page)
        self.report_view = QTextEdit()
        self.report_view.setReadOnly(True)
        self.report_view.setPlaceholderText("尚未导出。执行导出后这里显示结果汇总与报告位置。")
        box.addWidget(self.report_view, 1)

    def _build_review_step(self) -> None:
        """宽屏三栏：分组与材料 | 原文预览与差异 | 属性与决定；窄窗由 ReviewWorkspace 改分区切换。"""
        # 左栏：分组树（标识名 + 成员）在上，全部材料表在下；选择在两者间同步，表格是真源。
        left = QWidget()
        left_box = QVBoxLayout(left)
        left_box.setContentsMargins(0, 0, 0, 0)
        self.tree_groups = QTreeWidget()
        self.tree_groups.setObjectName("tree_groups")
        self.tree_groups.setAccessibleName("分组列表")
        self.tree_groups.setHeaderLabels(["分组（标识 · 状态 · 代表 · 成员）"])
        self.tree_groups.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree_groups.setUniformRowHeights(True)
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setMinimumHeight(_TABLE_MIN_HEIGHT)
        for column, width in enumerate(_COLUMN_WIDTHS):
            self.table.setColumnWidth(column, width)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        columns = QSplitter(Qt.Orientation.Vertical)
        columns.setChildrenCollapsible(False)
        columns.addWidget(self.tree_groups)
        columns.addWidget(self.table)
        columns.setSizes([160, 240])
        left_box.addWidget(columns, 1)

        # 中栏：原文预览（后台按指纹提取）与差异片段，只读。
        center = QWidget()
        center_box = QVBoxLayout(center)
        center_box.setContentsMargins(0, 0, 0, 0)
        self.lbl_preview_file = QLabel("原文预览（单条，只读）· 未选择文件")
        self.lbl_preview_file.setObjectName("lbl_preview_file")
        self.lbl_preview_file.setWordWrap(True)
        center_box.addWidget(self.lbl_preview_file)
        self.preview_view = QTextEdit()
        self.preview_view.setReadOnly(True)
        self.preview_view.setMinimumHeight(90)
        self.preview_view.setPlaceholderText("选中一个文件后按指纹提取原文。")
        center_box.addWidget(self.preview_view, 3)
        center_box.addWidget(QLabel("扫描时发现的版本差异"))
        self.diff_view = QTextEdit()
        self.diff_view.setReadOnly(True)
        self.diff_view.setMinimumHeight(90)
        center_box.addWidget(self.diff_view, 2)

        # 右栏：属性与决定控件。
        right = QWidget()
        right_box = QVBoxLayout(right)
        right_box.setContentsMargins(0, 0, 0, 0)
        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMinimumHeight(_DETAIL_MIN_HEIGHT)
        self.detail.setPlaceholderText("来源、覆盖率、选择理由与元数据")
        self.lbl_decision_file = QLabel("属性与决定 · 未选择文件")
        self.lbl_decision_file.setObjectName("lbl_decision_file")
        self.lbl_decision_file.setWordWrap(True)
        right_box.addWidget(self.lbl_decision_file)
        right_box.addWidget(self.detail, 1)
        self._build_decision_controls(right_box)
        self._right_box = right_box
        self.workspace = ReviewWorkspace(
            (left, center, right), ("分组与材料", "预览与差异", "属性与决定")
        )
        self.lbl_current = self.workspace.lbl_current
        page = QWidget()
        page_box = QVBoxLayout(page)
        page_box.setContentsMargins(0, 0, 0, 0)
        page_box.addWidget(self.workspace, 1)
        self.step_pages.addWidget(page)

    def _build_decision_controls(self, right_box: QVBoxLayout) -> None:
        """决定控件纵向排布（窄右栏也放得下），作用于所选行，可多选。"""
        self._decision_controls = groups = QGroupBox("决定（作用于所选，可多选）")
        grid = QGridLayout(groups)
        grid.setColumnStretch(1, 1)
        self.btn_split = QPushButton("拆分")
        self.btn_merge = QPushButton("合并")
        self.btn_pending = QPushButton("设为待定")
        self.btn_reviewed = QPushButton("指定为代表")
        self.btn_supplement = QPushButton("设为补充协议")
        self.btn_relations = QPushButton("候选关系…")
        self.btn_relations.setObjectName("btn_relations")
        self.btn_relations.setToolTip(
            "选中两行（靠上者为 A、靠下者为 B）后比较并记录候选关系；可拆组或保留全部"
        )
        for column, button in enumerate(
            (
                self.btn_split,
                self.btn_merge,
                self.btn_pending,
                self.btn_reviewed,
                self.btn_supplement,
                self.btn_relations,
            )
        ):
            grid.addWidget(button, column // 3, column % 3)
        self.cmb_signature = QComboBox()
        self.cmb_approval = QComboBox()
        self.cmb_validity = QComboBox()
        for combo, values in (
            (self.cmb_signature, _SIGNATURES),
            (self.cmb_approval, _APPROVALS),
            (self.cmb_validity, _VALIDITIES),
        ):
            for value in values:
                combo.addItem(_LABELS[value], value)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        row = 2
        for label, combo in (
            ("人工复核·签章", self.cmb_signature),
            ("审批", self.cmb_approval),
            ("有效性", self.cmb_validity),
        ):
            caption = QLabel(label)
            caption.setBuddy(combo)
            grid.addWidget(caption, row, 0)
            grid.addWidget(combo, row, 1)
            row += 1
        self.btn_apply_review = QPushButton("应用人工复核")
        self.btn_clear_review = QPushButton("清除人工复核")
        grid.addWidget(self.btn_apply_review, row, 0, 1, 2)
        grid.addWidget(self.btn_clear_review, row + 1, 0, 1, 2)
        row += 2
        self.edt_category = QLineEdit()
        self.edt_category.setPlaceholderText("人工分类（回车设置）")
        self.btn_category = QPushButton("设置人工分类")
        self.btn_clear_category = QPushButton("清除人工分类")
        category_label = QLabel("人工分类")
        category_label.setBuddy(self.edt_category)
        # 标签单独一行，输入框占满右栏整行：窄栏里输入框不再被挤得很短。
        grid.addWidget(category_label, row, 0, 1, 2)
        grid.addWidget(self.edt_category, row + 1, 0, 1, 2)
        grid.addWidget(self.btn_category, row + 2, 0, 1, 2)
        grid.addWidget(self.btn_clear_category, row + 3, 0, 1, 2)
        # 限定滚动范围，避免窄窗下整页被决定表单撑高，滚动时丢失当前文件。
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(groups)
        scroll.setMinimumHeight(156)
        right_box.addWidget(scroll, 2)

    def _connect(self) -> None:
        self.btn_add_root.clicked.connect(self._add_root)
        self.btn_remove_root.clicked.connect(self._remove_root)
        self.edt_root.returnPressed.connect(self._add_root_text)
        self.btn_rules.clicked.connect(lambda: self._browse(self.edt_rules, "rules"))
        self.btn_export_dir.clicked.connect(lambda: self._browse(self.edt_export, "dir"))
        self.btn_config.clicked.connect(self._load_config)
        for edit in (self.edt_default, self.edt_supplement, self.edt_field):
            edit.textChanged.connect(lambda: self._changed())
        self.edt_export.textChanged.connect(lambda: self._changed())
        self.edt_report.textChanged.connect(lambda: self._changed())
        self.edt_report.returnPressed.connect(self._preview)
        # 规则路径属于绑定：改了就必须重扫，不能悄悄沿用旧决定。
        self.edt_rules.textChanged.connect(lambda: self._changed())
        self.edt_rules.editingFinished.connect(self._rules_edited)
        self.btn_scan.clicked.connect(self._scan)
        self.btn_load_decisions.clicked.connect(self._load_decisions)
        self.btn_save_decisions.clicked.connect(self._save_decisions)
        self.btn_resume.clicked.connect(self._resume)
        self.btn_preview.clicked.connect(self._preview)
        self.btn_export.clicked.connect(self._execute)
        self.btn_cancel.clicked.connect(self._task.cancel)
        for button, action in (
            (self.btn_split, "split"),
            (self.btn_merge, "merge"),
            (self.btn_pending, "pending"),
            (self.btn_reviewed, "reviewed"),
            (self.btn_supplement, "supplement"),
        ):
            button.clicked.connect(lambda _checked=False, kind=action: self._regroup(kind))
        self.btn_relations.clicked.connect(self._relations.open)
        self.btn_apply_review.clicked.connect(self._apply_review)
        self.btn_clear_review.clicked.connect(self._clear_review)
        self.btn_category.clicked.connect(self._set_category)
        self.edt_category.returnPressed.connect(self._set_category)
        self.btn_clear_category.clicked.connect(self._clear_categories)
        self.table.itemSelectionChanged.connect(self._show_detail)
        self.tree_groups.itemSelectionChanged.connect(self._tree_selected)

    # ------------------------------------------------------------- 输入变化
    def _changed(self, *, rescan: bool = False) -> None:
        """任何输入或决定变化都使预览失效；根/规则变化还要求重新扫描。"""
        self._revision += 1
        self._relations.decisions_changed(self._revision)  # 关系对话框：在途/已显示的模型建议作废
        # 原文预览只取决于所选文件与报告版本：决定变更不作废它，_sync_preview 按身份重新校验。
        if rescan:
            self._invalidate_preview()
        self.plan_view.clear()
        self._plan = None
        self._items = {}
        dropped: str | None = None
        if (
            not rescan
            and (self._suggestions is not None or self._ai_scope is not None)
            and self._category_context() != self._ai_context
        ):
            dropped = "缺省/补充协议分类、分类字段或人工分类已变更，旧 AI 建议已作废；请重新请求或加载建议。"
            self._drop_ai(dropped)
        if not rescan and (self._batch_bound is not None or self._batch_sets):
            if self._category_context() != self._batch_context:
                self._drop_batch("缺省/补充协议分类、分类字段或人工分类已变更")
            elif self._batch_bound is not None:
                # 其他决定或输入变化：在途响应作废、对话框收回授权；已载入的建议仍可逐项核对。
                self._batch_stamp += 1
                self._batch_bound = None
                if self._batch_dialog is not None:
                    self._batch_dialog.invalidate("人工决定或输入已变更")
        if rescan:
            self._input_revision += 1
            self._review = None
            self._decisions = None
            self._relations.input_changed()  # 在途按需比较作废，关系对话框关闭
            # 原始建议与发送范围绑定在旧扫描上：重扫后作废，可从建议文件重新加载。
            self._suggestions = None
            self._ai_scope = None
            self._ai_context = None
            self._ai_source = None
            self._drop_batch("输入已变更")
        if self._augment_dialog is not None or self._augment_bound is not None:
            # 本地增强绑定在扫描结果、选择与决定上：任一变化都收回授权、作废在途结果；不改本地内容。
            self._augment_invalidate("输入已变更" if rescan else "人工决定或输入已变更")
        if rescan:
            self.report_view.clear()
            self._refresh_table()
            self._refresh_ai_panel()
        if self._review is not None or rescan:
            self.lbl_status.setText(dropped or "输入或决定已变更，请重新扫描/预览。")
        self._sync_actions()

    def _add_root(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "选择来源根目录", self._last_dir())
        if directory:
            self._append_root(f"r{self.lst_roots.count() + 1}={directory}")

    def _add_root_text(self) -> None:
        self._append_root(self.edt_root.text())

    def _confirm_discard(self, what: str) -> bool:
        """会丢掉人工决定的变化前先问：保存、放弃或取消。人工分类属于导出配置，
        不随决定文件保存，也不算未保存决定；只有决定真的保存成功才继续。"""
        review, decisions = self._review, self._decisions
        dirty = (
            review is not None
            and decisions is not None
            and decisions != draft_decisions(review.report)
        )
        if self._task.busy:
            return False
        if not dirty:
            return True
        answer = QMessageBox.question(
            self,
            "先保存人工决定？",
            f"{what}会要求重新扫描，当前未保存的人工决定将丢失。是否先保存决定？",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Yes and not self._save_decisions():
            # 取消保存或写入失败：保留当前编辑状态，本次会丢决定的变更不执行。
            self.lbl_status.setText("人工决定未保存，已保留当前编辑状态；本次变更未执行。")
            return False
        return True

    def _rules_edited(self) -> None:
        if self.edt_rules.text().strip() == self._rules_text:
            return
        if not self._confirm_discard("更改命名规则"):
            self.edt_rules.setText(self._rules_text)
            return
        self._rules_text = self.edt_rules.text().strip()
        self._changed(rescan=True)

    def _append_root(self, text: str) -> None:
        root_id, separator, path = text.strip().partition("=")
        if not separator or not root_id or not path:
            QMessageBox.warning(self, "提示", "来源根须为 ID=目录")
            return
        if any(item.text().partition("=")[0] == root_id for item in self._root_items()):
            QMessageBox.warning(self, "提示", "来源根 ID 重复")
            return
        if not self._confirm_discard("添加来源根"):
            return
        self.lst_roots.addItem(f"{root_id}={Path(path)}")
        self.edt_root.clear()
        self._forget_categories()
        self._changed(rescan=True)

    def _forget_categories(self) -> None:
        """人工分类按根 ID 与相对路径引用来源：改根后旧分类不能套到新文件上。"""
        self._manual_categories = {}

    def _remove_root(self) -> None:
        selected = self.lst_roots.selectedItems()
        if not selected:
            QMessageBox.information(self, "提示", "请先在列表中选择要移除的来源根")
            return
        if not self._confirm_discard("移除来源根"):
            return
        for item in selected:
            self.lst_roots.takeItem(self.lst_roots.row(item))
        self._forget_categories()
        self._changed(rescan=True)

    def _root_items(self) -> list[QListWidgetItem]:
        return [self.lst_roots.item(row) for row in range(self.lst_roots.count())]

    def _roots(self) -> RootMap | None:
        pairs = [item.text().partition("=") for item in self._root_items()]
        if not pairs:
            QMessageBox.warning(self, "提示", "请先添加至少一个来源根")
            return None
        try:
            return RootMap({root_id: Path(path) for root_id, _, path in pairs})
        except ValueError as error:
            QMessageBox.warning(self, "来源根无效", str(error))
            return None

    def _browse(self, edit: QLineEdit, kind: str) -> None:
        if kind == "dir":
            directory = QFileDialog.getExistingDirectory(self, "选择目录", self._last_dir())
            if directory:
                edit.setText(directory)
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择文件", self._last_dir(), "JSON (*.json)")
        if path:
            edit.setText(path)
            if edit is self.edt_rules:
                # setText 只触发 textChanged（预览失效），不会失焦触发 editingFinished：浏览
                # 选定新规则同样要走保存确认与重新扫描，不能沿用旧绑定。
                self._rules_edited()

    def _load_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择导出配置", self._last_dir(), "JSON (*.json)"
        )
        if not path:
            return
        try:
            config = load_export_config(Path(path))
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "导出配置无效", str(error))
            return
        self.edt_default.setText(config.default_category)
        self.edt_supplement.setText(config.supplement_category)
        self.edt_field.setText(config.category_field or "")
        self._manual_categories = dict(config.manual)
        self.edt_config.setText(path)
        self._changed()

    def _last_dir(self) -> str:
        last = settings.get(_LAST_DIR_KEY)
        return last if isinstance(last, str) else ""

    def _config(self) -> ExportConfig | None:
        docs = (
            {doc.scan.source for doc in self._review.report.documents}
            if self._review is not None
            else set()
        )
        # 只保留当前扫描内的来源：换根后残留的旧 SourceRef 不能让预览永久失败。
        self._manual_categories = {
            source: category
            for source, category in self._manual_categories.items()
            if source in docs
        }
        try:
            return ExportConfig(
                default_category=self.edt_default.text().strip(),
                supplement_category=self.edt_supplement.text().strip(),
                category_field=self.edt_field.text().strip() or None,
                manual=dict(self._manual_categories),
            )
        except ValueError as error:
            QMessageBox.warning(self, "分类设置无效", str(error))
            return None

    # ----------------------------------------------------------------- 任务
    def _start(
        self, kind: str, revision: int, operation: str, job: Job, context: Path | None = None
    ) -> None:
        worker = DocumentBatchWorker(job, self)
        worker.progress.connect(self._on_progress)
        worker.finished_ok.connect(self._on_finished_ok)
        worker.failed.connect(self._on_failed)
        worker.warning.connect(self._on_warning)
        worker.finished.connect(self._on_worker_finished)
        self._pending = (kind, revision, context)
        self._task.track(worker, operation)
        self._sync_actions()
        # track 只是注册；线程在这里才真正启动，缺了它页面会永远 busy。
        worker.start()

    def _on_progress(self, current: int, total: int, message: str) -> None:
        self._task.report_progress(self.sender(), current, total, message)
        if not self._task.closing:
            self.lbl_status.setText(f"{message}（{current}/{total}）")

    def _on_warning(self, message: str) -> None:
        self._task.report_warning(self.sender(), message)
        if not self._task.closing:
            QMessageBox.warning(self, "警告", message)

    def _on_failed(self, message: str) -> None:
        self._task.report_result(self.sender(), message, success=False)
        if not self._task.closing:
            self.lbl_status.setText(f"失败：{message}")
            pending = self._pending[0] if self._pending is not None else None
            title = {"resume": "无法续审", "resume_apply": "续审未应用"}.get(
                pending or "", "文档整理失败"
            )
            QMessageBox.critical(self, title, message)

    def _on_worker_finished(self) -> None:
        """结果不释放线程；只消费当前 worker 的真实 finished，恢复按钮/续接关闭。"""
        sender = self.sender()
        if self._ai_confirming:
            # 此时若直接收尾，确认结果还没上报，任务中心会把这次范围构建记成“未确认结果”。
            self._ai_finished_sender = sender
            return
        self._consume_finished(sender)

    def _consume_finished(self, sender: QObject | None) -> None:
        """消费 worker 的真实 finished；已确认的 AI 发送要等到这一刻才启动（页面空闲）。"""
        if not self._task.finish(sender):
            return
        pending, self._pending = self._pending, None
        self._sync_actions()
        # 只有范围构建任务自己收尾才续接发送；关系对话框线程的 finished 不得触发 AI 发送。
        if pending is not None and pending[0] == "ai_scope" and self._ai_scope is not None:
            self._ai_send()
        elif pending is not None and pending[0] == "resume" and self._resume_ready is not None:
            # 必须先释放预览线程，再弹窗或启动第二次只读核对。
            ready, self._resume_ready = self._resume_ready, None
            self._show_resume(ready, pending[1])

    def _stale(self, kind: str, revision: int) -> bool:
        # 续审会替换草稿，预览和确认都绑定人工决定的修订号。
        current = (
            self._input_revision if kind in ("review", "ai_scope", "ai_send") else self._revision
        )
        if self._pending is None or self._pending[0] != kind or revision != current:
            self._task.report_result(self.sender(), "输入已变更，未使用本次结果。", success=False)
            if not self._task.closing:
                self.lbl_status.setText("输入或决定已变更，请重新扫描/预览。")
            return True
        return False

    def _sync_actions(self) -> None:
        idle = not self._task.busy
        self._inputs.setEnabled(idle)
        self._export_inputs.setEnabled(idle)
        self._decision_controls.setEnabled(idle)
        self._relations.host_busy_changed(not idle)
        reviewed = idle and self._review is not None and self._decisions is not None
        current = reviewed and self._plan is not None and self._plan[0] == self._revision
        self.btn_scan.setEnabled(idle)
        self.btn_load_decisions.setEnabled(reviewed)
        self.btn_save_decisions.setEnabled(reviewed)
        self.btn_resume.setEnabled(reviewed)
        self.btn_preview.setEnabled(reviewed)
        self.btn_export.setEnabled(current)
        self.btn_cancel.setVisible(not idle)
        self._actions.invalidate()  # 「取消」只在忙碌时占位
        self._sync_ai_entry(reviewed)
        self._sync_augment_entry(reviewed)
        if self._augment_dialog is not None:
            self._augment_dialog.host_busy_changed()
        if self._ai_panel is not None:
            self._ai_panel.setEnabled(idle)

    # ----------------------------------------------------------------- 扫描
    def _scan(self) -> None:
        if self._task.busy:
            return
        roots = self._roots()
        if roots is None:
            return
        rules_path = Path(self.edt_rules.text().strip()) if self.edt_rules.text().strip() else None
        try:
            rules = load_rules(rules_path) if rules_path is not None else None
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "命名规则无效", str(error))
            return
        # 再次扫描会用草稿覆盖当前人工决定：同改根/改规则一样先确认保存。
        if not self._confirm_discard("重新扫描"):
            return
        revision = self._input_revision
        self._rules_text = self.edt_rules.text().strip()

        def job(
            cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
        ) -> ReviewOutcome:
            progress(0, 0, "扫描并审阅")
            report = ReviewSession().build(
                roots,
                rules=rules,
                exclude=[rules_path] if rules_path else [],
                cancel_check=cancel_check,
                progress=lambda update: progress(
                    update.completed, update.total or 0, f"审阅：{_PHASES[update.phase]}"
                ),
            )
            return ReviewOutcome(roots, rules, report)

        self._start("review", revision, "扫描并审阅文档", job)

    def _on_reviewed(self, result: ReviewOutcome, revision: int) -> None:
        if self._stale("review", revision):
            return
        roots, rules, report = result.roots, result.rules, result.report
        self._augment_invalidate("已重新扫描")
        self._relations.input_changed()
        self._review = _Review(self._input_revision, roots, rules, report)
        self._invalidate_preview()  # 新报告：旧报告的在途读取不得回写
        self._decisions = draft_decisions(report)
        self._plan = None
        # 旧建议核对的是旧报告（规则 JSON 就地修改后文件指纹可能不变）：接受新扫描结果即作废，
        # 需要时从建议文件重新加载（加载会按新报告重新核对）或重新请求。
        stale_ai = self._suggestions is not None or self._ai_scope is not None
        if stale_ai:
            self._drop_ai("")
        known = {doc.scan.source for doc in report.documents}
        known.update(record.source for record in report.scan_issues)
        self._manual_categories = {
            source: category
            for source, category in self._manual_categories.items()
            if source in known
        }
        self.lbl_status.setText(
            f"审阅完成：{len(report.documents)} 份材料，{len(report.groups)} 个候选组"
            + (
                f"，扫描失败 {report.scan_summary.failed} 处（材料可能不完整，来源不可访问）"
                if report.scan_summary.failed
                else ""
            )
            + ("；旧 AI 建议已随重新扫描作废，可重新请求或加载建议" if stale_ai else "")
            + "；请确认分组与代表后预览导出。"
        )
        self._task.report_result(
            self.sender(),
            f"审阅完成：{len(report.documents)} 份材料，{len(report.groups)} 个候选组",
            partial=bool(report.scan_issues),
        )
        self._refresh_table()
        self._go_step(1)
        self._sync_actions()

    def _go_step(self, index: int) -> None:
        """切换步骤：离开复核步骤时丢弃过期预览；回来时按当前选择重新核对。"""
        self.steps.setCurrentIndex(index)

    def _step_changed(self, index: int) -> None:
        self.step_pages.setCurrentIndex(index)
        if index == 1:
            self._show_detail()
        else:
            self._invalidate_preview()

    # ------------------------------------------------------------- 决定编辑
    def _selected(self) -> list[SourceRef]:
        rows = {index.row() for index in self.table.selectionModel().selectedRows()}
        sources: list[SourceRef] = []
        for row, source in sorted(self._rows.items()):
            if row in rows and source not in sources:
                sources.append(source)
        return sources

    def _require_review(self, *, busy_ok: bool = False) -> tuple[_Review, ReviewDecisions] | None:
        """返回当前扫描结果与决定；页面忙时拒绝，除非调用方自己处理忙状态（批量入口）。"""
        if (self._task.busy and not busy_ok) or self._review is None or self._decisions is None:
            QMessageBox.warning(self, "提示", "请先扫描并审阅")
            return None
        assert self._decisions is not None
        return self._review, self._decisions

    def _regroup(self, kind: str) -> None:
        """拆分/合并/待定/代表/补充协议：只改人工分组，不改任何来源文件。"""
        current = self._require_review()
        if current is None:
            return
        _, decisions = current
        sources = self._selected()
        if not sources:
            QMessageBox.warning(self, "提示", "请先在表格中选择行")
            return
        members = set(sources)
        if kind == "reviewed":
            # 逐组指定代表：不同组可多选逐组各指定一个；同一组内选了多个候选则明确拒绝。
            chosen_by_group: dict[int, SourceRef] = {}
            ambiguous = False
            for index, group in enumerate(decisions.groups):
                chosen = [source for source in sources if source in group.members]
                if len(chosen) > 1:
                    ambiguous = True
                elif chosen:
                    chosen_by_group[index] = chosen[0]
            if ambiguous:
                QMessageBox.warning(
                    self,
                    "无法指定代表",
                    "同一组内有多个候选被选中，不会自动挑选；请在该组中只选一行后再指定。",
                )
                return
            groups = [
                # 补充协议保持独立可导出：只补代表，不改成已审阅。
                replace(
                    group,
                    state="supplement" if group.state == "supplement" else "reviewed",
                    representative=chosen_by_group[index],
                )
                if index in chosen_by_group
                else group
                for index, group in enumerate(decisions.groups)
            ]
        else:
            groups = []
            for group in decisions.groups:
                if not members & set(group.members):
                    groups.append(group)
                    continue
                if kind == "pending":
                    # 设为待定只改本组状态与代表，不动成员，不同组不会因此合并。
                    groups.append(replace(group, state="pending", representative=None))
                    continue
                rest = tuple(member for member in group.members if member not in members)
                if rest:
                    representative = (
                        group.representative
                        if group.representative in rest and group.state != "pending"
                        else None
                    )
                    groups.append(
                        DecisionGroup(
                            rest, group.state if representative else "pending", representative
                        )
                    )
            if kind == "split":
                groups.extend(DecisionGroup((source,), "pending") for source in sources)
            elif kind == "supplement":
                groups.extend(DecisionGroup((source,), "supplement") for source in sources)
            elif kind == "merge":
                groups.append(DecisionGroup(tuple(sources), "pending"))
        self._decisions = replace(decisions, groups=tuple(groups))
        if not self._validate():
            self._decisions = decisions
            return
        self._changed()
        self._refresh_table()

    def _validate(self) -> bool:
        """动作发生时即校验决定（如无指纹材料不能设代表），不等预览才报错。"""
        assert self._review is not None and self._decisions is not None
        try:
            validate_decisions(self._review.report, self._decisions, roots=self._roots())
        except ValueError as error:
            QMessageBox.warning(self, "人工决定无效", str(error))
            return False
        return True

    def _apply_review(self) -> None:
        current = self._require_review()
        if current is None:
            return
        _, decisions = current
        sources = self._selected()
        if not sources:
            QMessageBox.warning(self, "提示", "请先在表格中选择行")
            return
        signature, approval, validity = (
            cast(Signature, self.cmb_signature.currentData()),
            cast(Approval, self.cmb_approval.currentData()),
            cast(Validity, self.cmb_validity.currentData()),
        )
        reviews = [review for review in decisions.manual_reviews if review.source not in sources]
        reviews.extend(ManualReview(source, signature, approval, validity) for source in sources)
        self._decisions = replace(decisions, manual_reviews=tuple(reviews))
        if not self._validate():
            self._decisions = decisions
            return
        self._changed()
        self._refresh_table()

    def _clear_review(self) -> None:
        current = self._require_review()
        if current is None:
            return
        _, decisions = current
        sources = set(self._selected())
        self._decisions = replace(
            decisions,
            manual_reviews=tuple(r for r in decisions.manual_reviews if r.source not in sources),
        )
        self._changed()
        self._refresh_table()

    def _set_category(self) -> None:
        current = self._require_review()
        if current is None:
            return
        sources = self._selected()
        if not sources:
            QMessageBox.warning(self, "提示", "请先在表格中选择行")
            return
        category = self.edt_category.text().strip()
        try:
            validate_category(category)
        except ValueError as error:
            QMessageBox.warning(self, "分类无效", str(error))
            return
        for source in sources:
            self._manual_categories[source] = category
        self._changed()
        self._refresh_table()

    def _clear_categories(self) -> None:
        sources = set(self._selected())
        self._manual_categories = {
            source: category
            for source, category in self._manual_categories.items()
            if source not in sources
        }
        self._changed()
        self._refresh_table()

    def _load_decisions(self) -> None:
        current = self._require_review()
        if current is None:
            return
        review, _ = current
        path, _ = QFileDialog.getOpenFileName(
            self, "加载人工决定", self._last_dir(), "JSON (*.json)"
        )
        if not path:
            return
        try:
            decisions = load_decisions(Path(path), review.report)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "决定无效", str(error))
            return
        self._decisions = decisions
        self._changed()
        self._refresh_table()
        self.lbl_status.setText(f"已加载 {path} 的人工决定；请重新预览。")

    def _save_decisions(self) -> bool:
        """把人工决定（不含人工分类）保存到用户选择的新文件；取消或失败返回 False。"""
        current = self._require_review()
        if current is None:
            return False
        review, decisions = current
        path, _ = QFileDialog.getSaveFileName(
            self, "保存人工决定", self._last_dir(), "JSON (*.json)"
        )
        if not path:
            return False
        try:
            write_decisions(Path(path), review.report, decisions)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "保存失败", str(error))
            return False
        self.lbl_status.setText(f"人工决定已保存到 {path}。")
        return True

    # ------------------------------------------------------------- 续审
    def _resume_bound(self, review: _Review, decisions: ReviewDecisions, revision: int) -> bool:
        """续审预览及其确认只对打开时的扫描、决定与输入修订号有效：任一变化都不得套用旧预览。"""
        return (
            not self._task.closing
            and self._review is review
            and self._decisions is decisions
            and self._revision == revision
            and self.edt_rules.text().strip() == self._rules_text
            and not self._task.busy
        )

    def _resume(self) -> None:
        """补件或改动材料后，按当前扫描预览旧决定能保留多少人工选择。"""
        current = self._require_review()
        if current is None or self._rules_stale():
            return
        review, decisions = current
        revision = self._revision
        path, _ = QFileDialog.getOpenFileName(
            self, "选择要续审的旧人工决定", self._last_dir(), "JSON (*.json)"
        )
        if not path:
            return
        # 文件对话框是模态嵌套循环：期间后台任务可能已换掉扫描或决定，不再按打开时的绑定续审。
        if not self._resume_bound(review, decisions, revision):
            QMessageBox.warning(
                self,
                "续审已中止",
                "选择文件期间输入、扫描或人工决定已变更；未续审，当前工作保持不变。",
            )
            return
        self._start(
            "resume",
            revision,
            "按旧决定预览续审",
            resume_job(review.roots, review.report, Path(path)),
        )

    @staticmethod
    def _resume_notes(decisions: ReviewDecisions, review: _Review) -> list[str]:
        """当前草稿里有会被续审替换掉的内容时先说明，避免确认后才发现丢失。"""
        notes: list[str] = []
        if decisions != draft_decisions(review.report):
            notes.append("当前草稿有人工修改，应用后会被替换。如需保留，请先取消并另存决定。")
        if decisions.ai_fields or decisions.relations:
            notes.append(
                f"注意：当前草稿中已采纳的 AI 字段 {len(decisions.ai_fields)} 条、材料关系 "
                f"{len(decisions.relations)} 条不会带入续审草稿。"
            )
        return notes

    def _on_resumed(self, result: ResumeOutcome, revision: int) -> None:
        if self._stale("resume", revision):
            return
        self._resume_ready = result
        self._task.report_result(
            self.sender(),
            f"续审预览：保留 {result.plan.retained_groups} 组，{result.plan.pending_groups} 组待定",
        )

    def _show_resume(self, result: ResumeOutcome, revision: int) -> None:
        review, decisions = self._review, self._decisions
        if (
            review is None
            or decisions is None
            or review.report is not result.report
            or not self._resume_bound(review, decisions, revision)
        ):
            return
        notes = self._resume_notes(decisions, review)
        notes.append(f"旧决定文件　{visible_text(str(result.path))}")
        dialog = ResumePreviewDialog(result.plan, notes, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.lbl_status.setText("已取消续审；当前人工决定未变。")
            return
        if not self._resume_bound(review, decisions, revision):
            QMessageBox.warning(
                self,
                "续审未应用",
                "预览期间输入、扫描或人工决定已变更；未应用续审草稿，当前工作保持不变。请重新续审。",
            )
            return
        rules_path = Path(self._rules_text) if self._rules_text else None
        self._start(
            "resume_apply",
            revision,
            "确认续审草稿",
            confirm_resume_job(review.roots, review.rules, rules_path, result),
        )

    def _on_resume_checked(self, result: ResumeOutcome | ResumeConflict, revision: int) -> None:
        if self._stale("resume_apply", revision):
            return
        if self._task.closing:
            self._task.report_result(self.sender(), "未应用续审草稿", cancelled=True)
            return
        if isinstance(result, ResumeConflict):
            source = result.source
            name = visible_text(f"{source.root_id}:{source.relative_path}")
            message = f"{name} {result.reason}；请重新扫描后再续审。当前人工决定未变。"
        elif (
            self._review is None
            or self._review.report is not result.report
            or self.edt_rules.text().strip() != self._rules_text
        ):
            message = "扫描或命名规则已改变，请重新扫描后再续审。"
        else:
            self._apply_resume(result)
            return
        self._task.report_result(self.sender(), message, success=False)
        self.lbl_status.setText("续审未应用，请重新扫描。")
        QMessageBox.warning(self, "续审未应用", message.replace("<", "\\u003c"))

    def _apply_resume(self, result: ResumeOutcome) -> None:
        plan = result.plan
        self._task.report_result(self.sender(), f"已应用续审草稿，{plan.pending_groups} 组待定")
        self._decisions = plan.decisions
        self._changed()  # 和手工改组一样，原导出预览与依赖旧决定的结果失效。
        self._refresh_table()
        self.lbl_status.setText(
            f"已应用续审草稿。共 {len(plan.decisions.groups)} 组，{plan.pending_groups} 组待定。"
            "决定未自动保存。请核对后另存决定，导出前重新预览。"
        )

    # ------------------------------------------------------------ AI 建议
    def _service(self) -> ServiceConfig | None:
        """设置里已启用的文档 AI 服务；未启用、配置无效或读不到设置时为 None（不猜测、不探测）。"""
        try:
            raw = settings.get(SETTINGS_KEY, {})
        except OSError:
            return None
        if not isinstance(raw, dict):
            return None
        try:
            service = ServiceConfig.from_dict(raw)
        except ValueError:
            return None
        return service if service.enabled else None

    def _sync_ai_entry(self, reviewed: bool) -> None:
        """只在设置里启用服务后才出现入口与面板；未启用的页面上没有任何 AI 控件。"""
        service = self._service()
        if service is None:
            self._drop_batch("AI 服务已禁用")
        elif self._batch_bound is not None and service != self._batch_service:
            # 服务配置变了：旧预览不能再按旧服务发送；已载入的建议仍可在主页面核对。
            self._drop_batch("AI 服务配置已变更", keep_sets=True)
        if service is None:
            if self.btn_ai_batch is not None:
                self._actions.removeWidget(self.btn_ai_batch)
                self.btn_ai_batch.setParent(None)
                self.btn_ai_batch.deleteLater()
                self.btn_ai_batch = None
            if self.btn_ai is not None:
                self._actions.removeWidget(self.btn_ai)
                self.btn_ai.setParent(None)
                self.btn_ai.deleteLater()
                self.btn_ai = None
            if self._ai_panel is not None:
                self._ai_panel.hide()
            return
        if self.btn_ai is None:
            self.btn_ai = QPushButton("请求 AI 建议…")
            self.btn_ai.setObjectName("btn_ai")
            self.btn_ai.clicked.connect(self._ai_request)
            self._actions.addWidget(self.btn_ai)
        if self._ai_panel is None:
            self._build_ai_panel()
        assert self._ai_panel is not None
        self._ai_panel.show()
        self.btn_ai.setEnabled(reviewed)
        if self.btn_ai_batch is None:
            self.btn_ai_batch = QPushButton("批量建议…")
            self.btn_ai_batch.setObjectName("btn_ai_batch")
            self.btn_ai_batch.setToolTip(
                "为选中的每个文件各发一个请求：先看逐项预览，确认选择与预算后才发送；失败项可单独重跑"
            )
            self.btn_ai_batch.clicked.connect(self._ai_batch)
            self._actions.addWidget(self.btn_ai_batch)
        self.btn_ai_batch.setEnabled(reviewed)

    # ------------------------------------------------------------------ 本地增强
    def _sync_augment_entry(self, reviewed: bool) -> None:
        """#195 入口始终存在：不依赖普通文档 AI 服务是否启用；未审阅时禁用。"""
        if self.btn_augment is None:
            button = QPushButton("本地增强…")
            button.setObjectName("btn_augment")
            button.setToolTip(
                "MinerU 解析扫描 PDF、TEI 补充语义候选：两页各自默认关闭、自填地址，先预览再分别确认；"
                f"请先在列表中多选文件（最多 {MAX_SELECTION} 项）；结果只读"
            )
            button.clicked.connect(self._augment)
            self._actions.addWidget(button)
            self.btn_augment = button
        self.btn_augment.setEnabled(reviewed)

    def _augment(self) -> None:
        """本地增强入口：从复核表多选传入（独立于普通 AI 服务）；每次打开都按此刻的选择重新绑定。

        不自动预览：两页各自默认关闭，用户先显式启用、填自托管地址，再点“预览”、勾选同意后才发送。
        对话框自己的任务在跑时重复打开：绑定没变就只把窗口提到前面，保留在途任务。
        """
        current = self._require_review(busy_ok=True)
        if current is None:
            return
        review, _decisions = current
        sources = self._selected()
        reason = check_selection(sources)
        if reason is not None:
            QMessageBox.warning(self, "提示", reason)
            return
        dialog = self._augment_dialog
        if self._task.busy and (dialog is None or dialog._worker is None):
            QMessageBox.warning(self, "提示", "主页面的任务尚未结束：完成后再打开本地增强")
            return
        bound = (review.report, self._input_revision, tuple(sources), self._augment_stamp)
        if dialog is not None and dialog._worker is not None and bound == self._augment_bound:
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            return
        if dialog is None:
            # 与主页面共用任务句柄：任务中心看得到每次预览/发送，取消与关闭走同一入口。
            dialog = DocumentAugmentDialog(parent=self, lifecycle=self._task)
            self._augment_dialog = dialog
            dialog.busy_changed.connect(self._sync_actions)
        self._augment_bound = bound
        dialog.set_context(
            AugmentContext(
                review.roots, review.report, tuple(sources), self._augment_stale_reason(bound)
            )
        )
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _augment_stale_reason(
        self, bound: tuple[ReviewReport, int, tuple[SourceRef, ...], int]
    ) -> Callable[[], str | None]:
        """主线程核对（预览、发送前）：扫描版本、所选材料、决定或输入变了就当场作废并说明原因。"""
        report, revision, _sources, stamp = bound

        def reason() -> str | None:
            if self._augment_bound is not bound:
                return "输入、决定或所选材料已变更"
            if (
                self._review is None
                or self._review.report is not report
                or self._input_revision != revision
            ):
                text = "输入已变更"
                self._augment_invalidate(text)
                return text
            if self._augment_stamp != stamp:
                return "人工决定、输入或所选材料已变更"
            return None

        return reason

    def _augment_invalidate(self, reason: str) -> None:
        """输入、决定或选择变化：对话框收回授权、在途结果作废；重新打开会按新选择重新绑定。"""
        self._augment_stamp += 1
        self._augment_bound = None
        if self._augment_dialog is not None:
            self._augment_dialog.invalidate(reason)

    def _augment_touch(self, sources: list[SourceRef]) -> None:
        """用户换了所选材料：对话框绑定的文件集合不再对应，在途结果作废、旧预览授权收回。"""
        bound = self._augment_bound
        if bound is None or tuple(sources) == bound[2]:
            return
        self._augment_invalidate("主页面所选材料已变化")

    # ------------------------------------------------------------------ 批量建议
    def _ai_batch(self) -> None:
        """批量建议入口：打开对话框并离线准备预览；发送、复核都在对话框里由用户确认。

        对话框自己的任务在跑时重复打开：绑定（扫描版本、所选材料、决定版本、服务）没变就只把窗口
        提到前面，保留在途任务；绑定变了才重新绑定并收回旧授权。主页面的其他任务在跑则拒绝。
        """
        current = self._require_review(busy_ok=True)
        if current is None:
            return
        review, decisions = current
        sources = self._selected()
        if not sources:
            QMessageBox.warning(self, "提示", "请先在列表中显式选中要请求建议的文件")
            return
        dialog = self._batch_dialog
        if self._task.busy and (dialog is None or dialog._worker is None):
            QMessageBox.warning(self, "提示", "主页面的任务尚未结束：完成后再打开批量建议")
            return
        service = self._service()
        if service is None:
            QMessageBox.warning(self, "提示", "文档 AI 未启用：请先在设置页启用并填写服务配置")
            return
        if self._rules_stale():
            return
        if self._config() is None:  # 规则已应用且必填项齐全才打开；配置本身由对话框在准备时重新取
            return
        bound = (review.report, self._input_revision, tuple(sources), self._batch_stamp)
        if (
            dialog is not None
            and dialog._worker is not None
            and bound == self._batch_bound
            and service == self._batch_service
        ):
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            return
        if dialog is None:
            # 与主页面共用任务句柄：任务中心看得到批量预览/发送，取消与关闭走同一入口。
            dialog = DocumentAIBatchDialog(
                title="文档 AI 批量建议", parent=self, lifecycle=self._task
            )
            self._batch_dialog = dialog
            dialog.review_requested.connect(self._on_batch_review)
            # 共用任务句柄：对话框启动/结束任务时主页面重新同步，忙时锁输入、结束后解锁。
            dialog.busy_changed.connect(self._sync_actions)
        self._batch_bound = bound
        self._batch_service = service
        self._batch_context = self._category_context()
        # 关系模式的事实必须与单对分析同源（主线程、按当前人工决定），复核时才能逐项对上。
        chosen = set(sources)
        facts = {
            (one.before, one.after): _facts(review.report, decisions, one.before, one.after)
            for one in review.report.comparisons
            if one.before in chosen and one.after in chosen and one.before != one.after
        }
        dialog.set_context(
            BatchContext(
                review.roots,
                review.report,
                self._config,  # 每次准备预览都按主页面此刻的配置
                tuple(sources),
                cast(ScopeMode, self.cmb_ai_mode.currentData()),
                service,
                extra_facts=facts,
                fresh=self._bound_fresh(bound),
                stale_reason=self._batch_stale_reason(bound),
                credential_resolver=self._ai_credential or environment_credential,
            )
        )
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.prepare()

    def _batch_fresh(self) -> bool:
        """当前绑定是否仍有效（工作线程调用：只读 Python 属性，不碰控件）。"""
        bound = self._batch_bound
        return bound is not None and self._bound_fresh(bound)()

    def _bound_fresh(
        self, bound: tuple[ReviewReport, int, tuple[SourceRef, ...], int]
    ) -> Callable[[], bool]:
        """按这次打开时的绑定判断（工作线程调用）：重新打开会产生新绑定，旧任务手里的回调必须返回假，
        不能指向新授权；扫描版本、所选材料、决定版本任一变化也返回假。"""
        report, revision, _sources, stamp = bound

        def fresh() -> bool:
            return (
                self._batch_bound is bound
                and self._review is not None
                and self._review.report is report
                and self._input_revision == revision
                and self._batch_stamp == stamp
            )

        return fresh

    def _batch_stale_reason(
        self, bound: tuple[ReviewReport, int, tuple[SourceRef, ...], int]
    ) -> Callable[[], str | None]:
        """主线程核对（准备预览、发送、复核、保存前）：绑定、服务或分类上下文变了就当场作废并说明原因。"""

        def reason() -> str | None:
            if self._batch_bound is not bound:
                return "输入、决定或所选材料已变更"
            if self._service() != self._batch_service:
                self._drop_batch("AI 服务配置已变更", keep_sets=True)
                return "AI 服务配置已变更"
            if self._category_context() != self._batch_context:
                text = "缺省/补充协议分类、分类字段或人工分类已变更"
                self._drop_batch(text)
                return text
            return None

        return reason

    def _batch_touch(self, sources: list[SourceRef]) -> None:
        """用户换了所选材料：对话框绑定的文件集合不再对应，在途响应作废、旧预览授权收回。"""
        bound = self._batch_bound
        if self._batch_reviewing or bound is None or tuple(sources) == bound[2]:
            return
        self._batch_stamp += 1
        if self._batch_dialog is not None:
            self._batch_dialog.invalidate("主页面所选材料已变化")

    def _drop_batch(self, reason: str, *, keep_sets: bool = False) -> None:
        """重扫、配置或服务变化：对话框收回授权、在途响应作废；挂起的批量建议默认一起作废。"""
        self._batch_stamp += 1
        self._batch_bound = None
        if not keep_sets:
            self._batch_sets = {}
        self._batch_context = None
        if self._batch_dialog is not None:
            self._batch_dialog.invalidate(reason)

    def _on_batch_review(self, items: object) -> None:
        """对话框复核：字段结果按文件挂起并选中第一个；关系结果一次只打开当前一对，都不自动采纳。"""
        pairs = items if isinstance(items, tuple) else ()
        if not pairs:
            return
        first = pairs[0][0]
        if isinstance(first, tuple):
            service = self._batch_service
            if service is None:
                return
            for pair, result in pairs:
                if isinstance(result, RelationResult):
                    self._relations.show_batch_result(pair, result, service)
            return
        loaded: list[SourceRef] = []
        for source, one in pairs:
            if isinstance(source, SourceRef) and isinstance(one, SuggestionSet):
                self._batch_sets[source] = one
                loaded.append(source)
        if not loaded:
            return
        self._batch_context = self._category_context()  # 挂起的建议只按载入时的分类上下文有效
        row = next((r for r, s in self._rows.items() if s == loaded[0]), None)
        self._batch_reviewing = True  # 这里的换选是对话框复核的一部分，不算用户换了材料
        try:
            if row is not None:
                self.table.clearSelection()
                self.table.selectRow(row)
                self._show_detail()  # 里面按文件载入挂起的批量建议
        finally:
            self._batch_reviewing = False
        self.lbl_status.setText(
            f"已载入 {len(loaded)} 个文件的批量建议：点选文件逐项核对，采纳才写入决定。"
        )

    def _adopt_batch_set(self, source: SourceRef) -> None:
        """点选文件时载入它的批量建议；已有同一份则不动，避免打断正在核对的字段。"""
        pending = self._batch_sets.get(source)
        if pending is not None and pending is not self._suggestions:
            self._suggestions = pending
            self._ai_context = self._category_context()

    def _build_ai_panel(self) -> None:
        """右栏的 AI 建议面板：逐字段对照已有值，证据原文在下方；采纳才写入决定。"""
        self._ai_panel = panel = QGroupBox("AI 建议（逐字段核对后采纳，不自动生效）")
        panel.setObjectName("ai_panel")
        box = QVBoxLayout(panel)
        self.lbl_ai_file = QLabel("当前文件：—（未选择或选择了多个文件）")
        self.lbl_ai_file.setObjectName("lbl_ai_file")
        self.lbl_ai_file.setWordWrap(True)
        font = self.lbl_ai_file.font()
        font.setBold(True)
        self.lbl_ai_file.setFont(font)
        box.addWidget(self.lbl_ai_file)
        top = QHBoxLayout()
        self.cmb_ai_mode = QComboBox()
        self.cmb_ai_mode.setObjectName("cmb_ai_mode")
        self.cmb_ai_mode.setAccessibleName("AI 范围模式")
        for mode in ("selected", "empty", "conflict"):
            self.cmb_ai_mode.addItem(MODE_LABELS[mode], mode)
        self.cmb_ai_mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.btn_ai_save = QPushButton("保存建议…")
        self.btn_ai_save.setObjectName("btn_ai_save")
        self.btn_ai_load = QPushButton("加载建议…")
        self.btn_ai_load.setObjectName("btn_ai_load")
        top.addWidget(self.cmb_ai_mode, 1)
        top.addWidget(self.btn_ai_save)
        top.addWidget(self.btn_ai_load)
        box.addLayout(top)
        self.ai_table = QTableWidget(0, 4)
        self.ai_table.setObjectName("ai_table")
        self.ai_table.setHorizontalHeaderLabels(("字段", "已有值", "AI 建议", "状态 / 说明"))
        self.ai_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.ai_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.ai_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.ai_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.ai_table.horizontalHeader().setStretchLastSection(True)
        self.ai_table.verticalHeader().setVisible(False)
        self.ai_table.verticalHeader().setDefaultSectionSize(22)
        for column, width in enumerate((64, 110, 120, 160)):
            self.ai_table.setColumnWidth(column, width)
        self.ai_table.setMinimumHeight(96)
        box.addWidget(self.ai_table, 1)
        self.ai_evidence = QTextEdit()
        self.ai_evidence.setObjectName("ai_evidence")
        self.ai_evidence.setReadOnly(True)
        self.ai_evidence.setMinimumHeight(56)
        self.ai_evidence.setPlaceholderText("选中一行查看模型为该字段引用的证据片段。")
        box.addWidget(self.ai_evidence, 1)
        actions = QGridLayout()
        self.btn_ai_adopt = QPushButton("采纳")
        self.btn_ai_edit = QPushButton("编辑并采纳…")
        self.btn_ai_reject = QPushButton("拒绝")
        self.btn_ai_adopt_all = QPushButton("采纳本文件全部可采纳项")
        for index, button in enumerate(
            (self.btn_ai_adopt, self.btn_ai_edit, self.btn_ai_reject, self.btn_ai_adopt_all)
        ):
            button.setObjectName(
                ("btn_ai_adopt", "btn_ai_edit", "btn_ai_reject", "btn_ai_adopt_all")[index]
            )
            actions.addWidget(button, index // 2, index % 2)
        box.addLayout(actions)
        self.btn_ai_adopt.clicked.connect(self._ai_adopt)
        self.btn_ai_edit.clicked.connect(lambda: self._ai_adopt(edit=True))
        self.btn_ai_reject.clicked.connect(self._ai_reject)
        self.btn_ai_adopt_all.clicked.connect(self._ai_adopt_all)
        self.btn_ai_save.clicked.connect(self._ai_save)
        self.btn_ai_load.clicked.connect(self._ai_load)
        self.ai_table.itemSelectionChanged.connect(self._ai_show_evidence)
        self._right_box.addWidget(panel, 2)

    def _ai_request(self) -> None:
        """只为显式选中的文件构建发送范围；离线，先出预览再由用户确认是否发送。"""
        current = self._require_review()
        if current is None:
            return
        review, _ = current
        sources = self._selected()
        if not sources:
            QMessageBox.warning(self, "提示", "请先在列表中显式选中要请求建议的文件")
            return
        if self._service() is None:
            QMessageBox.warning(self, "提示", "文档 AI 未启用：请先在设置页启用并填写服务配置")
            return
        if self._rules_stale():
            return
        service = self._service()
        if service is None:
            QMessageBox.warning(self, "提示", "文档 AI 未启用：请先在设置页启用并填写服务配置")
            return
        config = self._config()
        if config is None:
            return
        self._ai_scope = None
        self._start(
            "ai_scope",
            self._input_revision,
            "构建 AI 发送范围",
            scope_job(
                review.roots,
                review.report,
                config,
                sources,
                cast(ScopeMode, self.cmb_ai_mode.currentData()),
                service,
            ),
        )

    def _on_ai_scoped(self, outcome: ScopeOutcome, revision: int) -> None:
        if self._stale("ai_scope", revision):
            return
        self._ai_scope = outcome
        self._ai_context = self._category_context()
        dialog = AiPreview(outcome.prepared.describe(outcome.preview), self)
        self._ai_confirming = True
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self._ai_confirming = False
            sender, self._ai_finished_sender = self._ai_finished_sender, None
        # 嵌套循环里 finished 多半已送到（暂存）；先上报确认结果，再按正常顺序收尾。
        worker = sender if sender is not None else self.sender()
        if accepted:
            self._task.report_result(worker, "发送预览已确认，即将请求 AI 建议。")
            if sender is not None:
                self._consume_finished(sender)  # 未送到时由真正的 finished 启动发送
            return
        self._ai_scope = None
        self._ai_context = None
        self._task.report_result(worker, "已取消发送；未发出任何请求。", cancelled=True)
        if sender is not None:
            self._consume_finished(sender)
        if self._task.closing:
            return
        self.lbl_status.setText("已取消发送；未发出任何请求。")

    def _ai_send(self) -> None:
        outcome = self._ai_scope
        if outcome is None or self._task.busy:
            return
        # 范围已被发送消费：失败（含输入变化）后不残留，重试需重新构建并确认预览。
        self._ai_scope = None
        self._ai_context = None
        self._start(
            "ai_send",
            self._input_revision,
            "请求 AI 建议",
            send_job(
                outcome.service,
                outcome.prepared,
                outcome.preview,
                outcome.roots,
                self._ai_credential or environment_credential,
            ),
        )

    def _on_ai_sent(self, outcome: SendOutcome, revision: int) -> None:
        if self._stale("ai_send", revision):
            return
        self._ai_scope = None
        self._batch_sets.clear()
        self._suggestions = outcome.suggestions
        self._ai_context = self._category_context()
        counts = {"valid": 0, "pending": 0, "invalid": 0, "empty": 0}
        for document in outcome.suggestions.documents:
            for name in document.requested:
                counts[document.field(name).state] += 1
        summary = (
            f"AI 建议已返回：{len(outcome.suggestions.documents)} 个文件，"
            f"可采纳 {counts['valid']}、待核实 {counts['pending']}（需逐个确认）、"
            f"无效 {counts['invalid']}、未给出 {counts['empty']}"
        )
        # 与扫描/导出回调一样上报结果；待核实/无效值是建议的正常状态，不算部分失败。
        self._task.report_result(self.sender(), summary)
        if self._task.closing:
            return
        self.lbl_status.setText(f"{summary}；建议不会自动生效，请逐字段核对证据后采纳。")
        self._refresh_ai_panel()

    def _ai_status(self, source: SourceRef, name: str, document: DocumentSuggestion | None) -> str:
        decisions = self._decisions
        adopted = accepted_map(decisions.ai_fields, source).get(name) if decisions else None
        if adopted is not None:
            if name == "category" and source in self._manual_categories:
                return "已采纳（人工分类优先）"
            return "已采纳（编辑）" if adopted.edited else "已采纳"
        if document is None:
            return "尚未请求建议"
        if name not in document.requested:
            return "未请求（按模式已有值或无冲突）"
        if self._suggestions is not None and self._suggestions.is_rejected(source, name):
            return "已拒绝（人工）"
        one = document.field(name)
        return f"{one.state_label}：{one.reason}" if one.reason else one.state_label

    def _category_context(self) -> tuple[str, ...]:
        """建议所依赖的分类上下文：缺省/补充协议分类、分类字段与全部人工分类。"""
        manual = tuple(
            sorted(
                f"{source.root_id}:{source.relative_path}={category}"
                for source, category in self._manual_categories.items()
            )
        )
        return (
            self.edt_default.text().strip(),
            self.edt_supplement.text().strip(),
            self.edt_field.text().strip(),
            *manual,
        )

    def _drop_ai(self, message: str) -> None:
        """分类上下文变了：旧建议不能按修改前的状态采纳，连同未发送的范围一起作废。"""
        self._suggestions = None
        self._ai_scope = None
        self._ai_context = None
        self._drop_batch("分类上下文已变更")
        self._refresh_ai_panel()

    def _refresh_ai_panel(self) -> None:
        if self._ai_panel is None:
            return
        source = self._ai_source
        suggestions = self._suggestions
        document = suggestions.for_source(source) if suggestions is not None and source else None
        if self.lbl_ai_file is not None:
            hint = (
                f"当前文件：{source.root_id}:{source.relative_path}"
                if source is not None
                else "当前文件：—（未选择或选择了多个文件）"
            )
            self.lbl_ai_file.setText(hint)
            self.lbl_ai_file.setToolTip(hint)
        with QSignalBlocker(self.ai_table):
            previous = self.ai_table.currentRow()  # 采纳/拒绝后保持所选字段，便于连续核对
            self.ai_table.setRowCount(0)
            if source is not None:
                for name in FIELD_NAMES:
                    one = document.field(name) if document else FieldSuggestion(name, "", "empty")
                    existing = document.existing_value(name) if document else "—"
                    if name == "category" and source in self._manual_categories:
                        existing = f"{self._manual_categories[source]} [人工]"
                    row = self.ai_table.rowCount()
                    self.ai_table.insertRow(row)
                    for column, text in enumerate(
                        (
                            FIELD_LABELS.get(name, name),
                            existing,
                            one.value or "—",
                            self._ai_status(source, name, document),
                        )
                    ):
                        item = QTableWidgetItem(text)
                        item.setToolTip(
                            f"{text}  证据 {', '.join(one.evidence_ids)}"
                            if one.evidence_ids
                            else text
                        )
                        self.ai_table.setItem(row, column, item)
            if 0 <= previous < self.ai_table.rowCount():
                self.ai_table.setCurrentCell(previous, 0)
        self._ai_show_evidence()

    def _ai_show_evidence(self) -> None:
        self.ai_evidence.clear()
        row = self.ai_table.currentRow()
        source = self._ai_source
        suggestions = self._suggestions
        if row < 0 or source is None or suggestions is None:
            return
        document = suggestions.for_source(source)
        if document is None:
            return
        one = document.field(FIELD_NAMES[row])
        if not one.evidence_ids:
            return
        text = suggestions.evidence_text(one.evidence_ids)
        self.ai_evidence.setPlainText(
            f"{one.label} ← 证据 {', '.join(one.evidence_ids)}\n{text or '（未保存该证据的原文）'}"
        )

    def _ai_picked(self) -> tuple[ReviewDecisions, DocumentSuggestion, str] | None:
        current = self._require_review()
        if current is None or self._suggestions is None or self._ai_source is None:
            if current is not None:
                QMessageBox.warning(self, "提示", "当前文件还没有 AI 建议")
            return None
        document = self._suggestions.for_source(self._ai_source)
        if document is None:
            QMessageBox.warning(
                self, "提示", "当前文件没有 AI 建议（建议集来自其他文件），请重新请求"
            )
            return None
        row = self.ai_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "提示", "请先在建议表中选择一行")
            return None
        return current[1], document, FIELD_NAMES[row]

    def _ai_apply(self, decisions: ReviewDecisions, fields: tuple[AcceptedField, ...]) -> None:
        self._decisions = replace(decisions, ai_fields=adopt_fields(decisions.ai_fields, fields))
        if not self._validate():
            self._decisions = decisions
            return
        self._changed()
        self._refresh_table()
        self._show_detail()  # 详情里的“已采纳 AI …”行与建议面板一起刷新

    def _ai_adopt(self, *, edit: bool = False) -> None:
        picked = self._ai_picked()
        if picked is None:
            return
        decisions, document, name = picked
        assert self._suggestions is not None
        one = document.field(name)
        if edit:
            value, ok = QInputDialog.getText(self, "编辑并采纳", f"{one.label}：", text=one.value)
            if not ok:
                return
            try:
                field = edit_accepted(
                    document,
                    name,
                    value.strip(),
                    self._suggestions.model,
                    filename=original_name(document.source, self._roots()),
                )
            except ValueError as error:
                QMessageBox.warning(self, "值无效", str(error))
                return
            self._ai_apply(decisions, (field,))
            return
        if not one.adoptable:
            QMessageBox.warning(
                self, "提示", f"「{one.label}」没有可采纳的建议（{one.state_label}）"
            )
            return
        if (
            one.state == "pending"
            and QMessageBox.question(
                self,
                "待核实",
                f"「{one.label}」的建议值 {one.value} 待核实：{one.reason}\n仍要采纳？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        fields = to_accepted(document, self._suggestions.model, (name,), include_pending=True)
        if not fields:
            QMessageBox.warning(self, "提示", "该文件没有可核验的指纹，不能采纳")
            return
        self._ai_apply(decisions, fields)

    def _ai_adopt_all(self) -> None:
        """只采纳本文件状态为可采纳的字段；待核实、已拒绝、无效项都不动。"""
        picked = self._ai_picked()
        if picked is None:
            return
        decisions, document, _ = picked
        assert self._suggestions is not None
        names = [
            name
            for name in document.requested
            if document.field(name).state == "valid"
            and not self._suggestions.is_rejected(document.source, name)
        ]
        fields = to_accepted(document, self._suggestions.model, names)
        if not fields:
            QMessageBox.warning(self, "提示", "本文件没有可直接采纳的字段（待核实项请逐个确认）")
            return
        edited = sorted(
            name
            for name in names
            if (current := accepted_map(decisions.ai_fields, document.source).get(name)) is not None
            and current.edited
        )
        self._ai_apply(decisions, fields)
        if edited:
            self.lbl_status.setText(
                f"已采纳本文件可直接采纳的字段；人工编辑过的值保持不变：{'、'.join(edited)}"
            )

    def _ai_reject(self) -> None:
        """拒绝只记录在原始建议里并撤销已采纳项；不改人工值、规则值，也不改来源文件。
        人工编辑过的采纳值不会静默删除：用户主动拒绝时另行询问（默认 No）。"""
        # 回退条件按当前文件判断：建议集属于别的文件时，已采纳值仍要能单独撤销。
        if not self._ai_has_document():
            self._ai_reject_adopted()
            return
        picked = self._ai_picked()
        if picked is None:
            return
        decisions, document, name = picked
        assert self._suggestions is not None
        previous = self._suggestions
        self._suggestions = self._suggestions.with_rejected(
            {
                *self._suggestions.rejected,
                (f"{document.source.root_id}:{document.source.relative_path}", name),
            }
        )
        if self._batch_sets.get(document.source) is previous:
            self._batch_sets[document.source] = self._suggestions
            if self._batch_dialog is not None:
                self._batch_dialog.record_rejection(document.source, previous, name)
        label = FIELD_LABELS.get(name, name)
        changed, kept = self._ai_undo_adopted(decisions, document.source, name)
        if kept:
            self.lbl_status.setText(f"已拒绝「{label}」的 AI 建议；人工编辑过的采纳值保留。")
        else:
            self.lbl_status.setText(
                f"已拒绝「{label}」的 AI 建议{'，并撤销了已采纳的值' if changed else ''}。"
            )
        self._show_detail()

    def _ai_has_document(self) -> bool:
        """当前文件在自己的原始建议里（建议集可能已被其他文件的结果替换）。"""
        source = self._ai_source
        return (
            source is not None
            and self._suggestions is not None
            and self._suggestions.for_source(source) is not None
        )

    def _ai_confirm_drop_edited(self, existing: AcceptedField, label: str) -> bool:
        """人工编辑过的采纳值：用户主动拒绝时另行询问是否连人工编辑一起撤销；默认 No。"""
        buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        return (
            QMessageBox.question(
                self,
                "撤销人工编辑？",
                f"「{label}」的采纳值 {existing.value} 经过人工编辑。\n"
                "是否连同人工编辑一起撤销？选「No」则保留当前值，不撤销。",
                buttons,
                QMessageBox.StandardButton.No,
            )
            is QMessageBox.StandardButton.Yes
        )

    def _ai_undo_adopted(
        self, decisions: ReviewDecisions, source: SourceRef, name: str
    ) -> tuple[bool, bool]:
        """撤销当前文件一个已采纳字段，返回（是否改动， 是否因人工编辑而保留）。"""
        existing = accepted_map(decisions.ai_fields, source).get(name)
        if existing is None:
            return False, False
        drop_edited = False
        if existing.edited:
            if not self._ai_confirm_drop_edited(existing, FIELD_LABELS.get(name, name)):
                return False, True
            drop_edited = True
        self._decisions = replace(
            decisions,
            ai_fields=reject_fields(
                decisions.ai_fields, ((source, name),), drop_edited=drop_edited
            ),
        )
        if not self._validate():
            self._decisions = decisions
            return False, False
        self._changed()
        self._refresh_table()
        return True, False

    def _ai_reject_adopted(self) -> None:
        """原始建议已作废（重扫、分类上下文变更、建议集来自其他文件）时，已采纳值仍可单独撤销。"""
        current = self._require_review()
        row = self.ai_table.currentRow()
        if current is None or self._ai_source is None or row < 0:
            QMessageBox.warning(self, "提示", "请先在建议表中选择一行")
            return
        source, name = self._ai_source, FIELD_NAMES[row]
        changed, kept = self._ai_undo_adopted(current[1], source, name)
        if kept:
            self.lbl_status.setText(
                f"保留了「{FIELD_LABELS.get(name, name)}」的人工编辑值；未撤销。"
            )
        elif not changed:
            QMessageBox.warning(self, "提示", "当前文件没有可撤销的 AI 采纳值")
            return
        else:
            self.lbl_status.setText(f"已撤销「{FIELD_LABELS.get(name, name)}」的 AI 采纳值。")
        self._show_detail()

    def _ai_save(self) -> None:
        if self._suggestions is None:
            QMessageBox.warning(self, "提示", "还没有可保存的 AI 建议")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "保存 AI 建议", self._last_dir(), "JSON (*.json)"
        )
        if not path:
            return
        try:
            write_suggestions(Path(path), self._suggestions)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "保存失败", str(error))
            return
        self.lbl_status.setText(f"AI 原始建议（含证据片段）已保存到 {path}。")

    def _ai_load(self) -> None:
        current = self._require_review()
        if current is None:
            return
        review, _ = current
        path, _ = QFileDialog.getOpenFileName(
            self, "加载 AI 建议", self._last_dir(), "JSON (*.json)"
        )
        if not path:
            return
        try:
            config = self._config()
            if config is None:
                raise ValueError("请先修正导出配置")
            loaded = load_for_review(Path(path), review.report, config)
            if not loaded:
                raise ValueError("批次没有可复核的成功项")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "建议无效", str(error))
            return
        self._batch_sets.clear()
        if isinstance(loaded, tuple):
            self._on_batch_review(loaded)
            return
        self._suggestions = loaded
        self._ai_context = self._category_context()
        self._refresh_ai_panel()
        self.lbl_status.setText(
            "已加载 AI 原始建议并按当前人工分类与规则重新核对；文件内容有变化的建议不会沿用。"
        )

    # ----------------------------------------------------------------- 导出
    def _rules_stale(self) -> bool:
        """规则输入已改但尚未重新扫描（输入后未失焦，或浏览后放弃了变更）：旧扫描绑定不能
        用于预览。"""
        if self.edt_rules.text().strip() == self._rules_text:
            return False
        QMessageBox.warning(
            self,
            "命名规则已变更",
            "命名规则已更改但尚未重新扫描；请先点「扫描并审阅」，再预览或执行。",
        )
        return True

    def _preview(self) -> None:
        current = self._require_review()
        if current is None or self._rules_stale():
            return
        review, decisions = current
        config = self._config()
        export_dir = self.edt_export.text().strip()
        if config is None:
            return
        if not export_dir:
            QMessageBox.warning(self, "提示", "请先填写导出目录")
            return
        revision = self._revision

        def job(
            cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
        ) -> ExportPlan:
            progress(0, 0, "生成导出预览")
            return plan_export(
                review.roots,
                review.report,
                decisions,
                config,
                Path(export_dir),
                cancel_check=cancel_check,
            )

        self._start("plan", revision, "预览导出计划", job)

    def _on_planned(self, plan: ExportPlan, revision: int) -> None:
        if self._stale("plan", revision):
            return
        self._plan = (self._revision, plan)
        self._items = {item.source: item for item in plan.items}
        summary = self._summary(plan.items, "预览")
        self._task.report_result(
            self.sender(),
            summary,
            success=not plan.items
            or all(item.status not in ("conflict", "unprocessed", "failed") for item in plan.items),
            partial=any(item.status == "conflict" for item in plan.items),
        )
        if self._task.closing:
            return
        self.lbl_status.setText(
            f"{summary}；目标 {plan.export_dir / 'publish'}。确认无误后点「执行导出」。"
        )
        self._render_plan(plan.items, f"导出预览 · {summary}", plan.export_dir / "publish")
        self._refresh_table()
        self._go_step(2)
        self._sync_actions()

    def _execute(self) -> None:
        current = self._require_review()
        if current is None:
            return
        review, _ = current
        if self._plan is None or self._plan[0] != self._revision:
            QMessageBox.warning(self, "预览已失效", "输入或决定已变更，请重新预览后再执行。")
            return
        plan = self._plan[1]
        if not plan.has_selection:
            QMessageBox.information(
                self, "无可导出项", "没有人工确认的代表项；请先确认分组与代表。"
            )
            return
        report_name = self.edt_report.text().strip() or DEFAULT_REPORT_NAME
        # 确认框是模态的，但期间仍可能有程序性改动（路径、报告名、新预览）：先快照，
        # 返回 Yes 后逐项复查，任何变化都拒绝并要求重新预览。
        token = self._plan
        revision = self._revision
        export_text = self.edt_export.text().strip()
        report_text = report_name
        summary = self._summary(plan.items, "将导出")
        answer = QMessageBox.question(
            self,
            "确认导出",
            f"{summary}。\n只复制到 {plan.export_dir / 'publish'}，不覆盖已有文件；"
            "报告写入 reports/。确认执行？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if (
            self._plan is not token
            or self._plan is None
            or self._revision != revision
            or self.edt_export.text().strip() != export_text
            or (self.edt_report.text().strip() or DEFAULT_REPORT_NAME) != report_text
        ):
            QMessageBox.warning(
                self,
                "预览已失效",
                "确认期间导出目录、报告名、输入或预览已变更，未执行；请重新预览后再执行。",
            )
            return

        def job(
            cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
        ) -> ExportResult:
            return execute_export(
                plan,
                review.roots,
                report_name=report_name,
                progress=progress,
                cancel_check=cancel_check,
            )

        self._start("execute", revision, "执行文档导出", job, plan.export_dir)

    def _on_executed(self, result: ExportResult, revision: int) -> None:
        sender = self.sender()
        export_dir = self._pending[2] if self._pending is not None else None
        plan_dir = (export_dir or Path(".")) / "publish"
        # 执行已真实发生：输入变更不丢弃结果，但预览一律失效。
        summary = self._summary(result.items, "导出")
        if result.report_reused:
            summary += "；同一批次与已有报告一致，沿用旧报告"
        elif result.report is not None:
            summary += "；报告已写入"
        self._task.report_result(
            sender,
            summary,
            success=not result.cancelled and not result.failed and not result.cleanup_errors,
            partial=(result.count("published") > 0 or result.report_reused)
            and (result.failed or result.cancelled),
            cancelled=result.cancelled,
        )
        # 先失效预览（会清空旧结果），再挂上本次结果，表格才能看到 published/conflict。
        self._changed()
        self._items = {item.source: item for item in result.items}
        if not self._task.closing:
            self.lbl_status.setText(summary + "。")
            self._render_plan(result.items, f"导出结果 · {summary}", plan_dir)
            self._render_report(result, summary, export_dir)
            self._go_step(3)
            for message in result.cleanup_errors:
                QMessageBox.warning(self, "暂存清理失败", message)
            box = QMessageBox.warning if result.failed else QMessageBox.information
            title = "导出已取消" if result.cancelled else "导出结果"
            box(self, title, summary)
        self._refresh_table()
        try:
            self._history.add_record(
                "document_batch",
                {
                    "published": result.count("published"),
                    "exists_same": result.count("exists_same"),
                    "conflict": result.count("conflict"),
                    "skip": result.count("skip"),
                    "unprocessed": result.count("unprocessed"),
                    "failed": result.count("failed"),
                    "cancelled": result.cancelled,
                    "report_reused": result.report_reused,
                    "export_dir": str(export_dir or ""),
                    "report": result.report.name if result.report is not None else None,
                },
            )
        except Exception as error:  # noqa: BLE001 - 历史失败不影响导出结果
            _logger.warning("文档整理历史保存失败: %s", error)
            self._task.report_warning(sender, f"历史保存失败：{error}")

    def _render_plan(self, items: tuple[ExportItem, ...], headline: str, target: Path) -> None:
        """导出步骤的逐项清单：来源 → 状态/目标/分类/理由；只读，供复核后确认。"""
        lines = [headline, f"目标目录：{target}", ""]
        for item in items:
            name = _source_cell(item.source)[1]
            lines.append(
                f"{name} → {item.status} {item.target or ''} [{item.category or '—'}] {item.reason}"
            )
            if item.error:
                lines.append(f"    错误：{item.error}")
        self.plan_view.setPlainText("\n".join(lines))

    def _render_report(self, result: ExportResult, summary: str, export_dir: Path | None) -> None:
        """报告步骤：上次导出的结果汇总与报告位置；正文与差异不入历史，这里也不复述。"""
        lines = [summary]
        if export_dir is not None:
            lines.append(f"导出目录：{export_dir / 'publish'}")
        if result.report is not None:
            lines.append(
                f"报告：{result.report}（{'沿用同批次旧报告' if result.report_reused else '本次写入'}）"
            )
        for message in result.cleanup_errors:
            lines.append(f"暂存清理失败：{message}")
        lines.append("")
        for item in result.items:
            if item.status in ("failed", "conflict", "unprocessed"):
                lines.append(f"{_source_cell(item.source)[1]} → {item.error or item.reason}")
        lines.append("可在「导出」查看逐项结果。重新预览前请先核对分组与代表。")
        self.report_view.setPlainText("\n".join(lines))

    @staticmethod
    def _summary(items: tuple[ExportItem, ...], action: str) -> str:
        counts = dict.fromkeys(
            ("publish", "published", "exists_same", "conflict", "skip", "unprocessed", "failed"), 0
        )
        for item in items:
            counts[item.status] = counts.get(item.status, 0) + 1
        new = counts["publish"] or counts["published"]
        return (
            f"{action}：新增 {new}，已存在同哈希 {counts['exists_same']}，"
            f"目标冲突 {counts['conflict']}，待定/未选跳过 {counts['skip']}，"
            f"未处理 {counts['unprocessed']}，失败 {counts['failed']}"
        )

    def _on_cancelled(self, kind: str) -> None:
        """worker 在检查点抛出 ScanCancelled：扫描/预览纯只读；执行结果按未确认上报。"""
        if kind == "execute":
            # 取消在提交阶段之外抛出时，核心已提交多少不得而知：按结果未确认上报。
            self._task.report_result(
                self.sender(), "导出取消结果未确认；请重新预览核对", cancel_uncertain=True
            )
            self._plan = None
            message = "导出被取消，已提交的文件可能存在；请重新预览核对。"
        else:
            self._task.report_result(self.sender(), "任务已取消", cancelled=True)
            message = {
                "review": "扫描已取消；可修正输入后重新扫描。",
                "ai_scope": "已取消构建 AI 发送范围；未发出任何请求。",
                "ai_send": "AI 请求已取消；未采纳任何建议，可重新请求。",
                "resume": "续审预览已取消；当前人工决定未变。",
                "resume_apply": "已取消核对，未应用续审草稿。当前人工决定未变。",
            }.get(kind, "预览已取消。")
        if not self._task.closing:
            self.lbl_status.setText(message)

    def _on_finished_ok(self, result: object) -> None:
        sender = self.sender()
        if self._pending is None or not self._task.accepts(sender):
            return
        kind, revision, _ = self._pending
        # 续审仍未提交，接受取消后不能消费排队的预览或替换人工决定。
        if result is None or (
            kind in ("resume", "resume_apply")
            and isinstance(sender, DocumentBatchWorker)
            and sender.cancel_requested
        ):
            self._on_cancelled(kind)
        elif kind == "review" and isinstance(result, ReviewOutcome):
            self._on_reviewed(result, revision)
        elif kind == "plan" and isinstance(result, ExportPlan):
            self._on_planned(result, revision)
        elif kind == "ai_scope" and isinstance(result, ScopeOutcome):
            self._on_ai_scoped(result, revision)
        elif kind == "ai_send" and isinstance(result, SendOutcome):
            self._on_ai_sent(result, revision)
        elif kind == "resume" and isinstance(result, ResumeOutcome):
            self._on_resumed(result, revision)
        elif kind == "resume_apply" and isinstance(result, (ResumeOutcome, ResumeConflict)):
            self._on_resume_checked(result, revision)
        elif kind == COMPARE_KIND:
            # 由页面槽以 self.sender() 上报任务中心：Coordinator 自己不是信号接收者。
            self._relations.compared(result, revision, sender)
        elif kind == "execute" and isinstance(result, ExportResult):
            self._on_executed(result, revision)
        else:
            self._task.report_result(sender, "后台结果与任务类型不符", success=False)
        self._sync_actions()

    # ----------------------------------------------------------- 结果展示
    def _refresh_table(self) -> None:
        self._reselect = self._selected()  # 刷新后恢复所选，当前文件与决定保持对应
        self._rows = {}
        self._row_data = None  # 任何未完成的分批立即过期
        self._batch_timer.stop()
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
        self._refresh_groups()
        if self._review is None:
            self._reselect = None
            self._show_detail()
            return
        decisions = self._decisions
        group_of = (
            {s: (g, index) for index, g in enumerate(decisions.groups) for s in g.members}
            if decisions
            else {}
        )
        reviews = {r.source: r for r in decisions.manual_reviews} if decisions else {}
        rows: list[_Row] = []
        for doc in self._review.report.documents:
            source = doc.scan.source
            item = self._items.get(source)
            group, group_index = group_of.get(source, (None, -1))
            if group is None:
                decision = "—"
            else:
                decision = _LABELS[group.state]
                if group.state == "reviewed":
                    decision += "·代表" if group.representative == source else "·非代表"
            review = reviews.get(source)
            review_text = (
                "—"
                if review is None
                else f"签章{_LABELS[review.signature]} 确认{_LABELS[review.approval]} "
                f"有效{_LABELS[review.validity]}"
            )
            status_text: str = (
                item.status if item else ("就绪" if doc.scan.status == "ok" else doc.scan.status)
            )
            reason = item.reason if item else ("" if doc.scan.status == "ok" else "扫描异常")
            if doc.scan.sha256 is None:
                # 无可核验指纹的材料只能待定，提前在表格里说明。
                status_text = f"{status_text}·无可核验指纹"
                reason = reason or "无可核验的扫描指纹，只能待定"
            adopted_category = (
                accepted_map(decisions.ai_fields, source).get("category") if decisions else None
            )
            category = (
                (item.category if item else None)
                or self._manual_categories.get(source)
                or (adopted_category.value if adopted_category else "")
                or ""
            )
            attention = item is not None and item.status in ("conflict", "unprocessed", "failed")
            name, tooltip = _source_cell(source)
            rows.append(
                _Row(
                    source,
                    (
                        name,
                        f"G{group_index + 1}" if group is not None else "—",  # 与分组树 G1… 一致
                        decision,
                        review_text,
                        category,
                        status_text,
                        reason,
                        (doc.scan.sha256 or "")[:12],
                        doc.scan.format or "—",
                        str(doc.scan.size) if doc.scan.size is not None else "—",
                        f"{doc.extraction.coverage} {doc.extraction.status}",
                    ),
                    tooltip,
                    attention,
                )
            )
        # unavailable/changed 文件已在 documents 里有一行，scan_issues 不再重复。
        listed = {doc.scan.source for doc in self._review.report.documents}
        for record in self._review.report.scan_issues:
            if record.source in listed:
                continue
            message = record.issue.message if record.issue else record.status
            name, tooltip = _source_cell(record.source)
            rows.append(
                _Row(
                    record.source,
                    (
                        name,
                        "—",
                        "—",
                        "—",
                        "",
                        record.status,
                        message,
                        "",
                        record.format or "—",
                        "—",
                        "—",
                    ),
                    tooltip,
                    True,
                )
            )
        self._row_data = rows
        self._row_cursor = 0
        self._flush_rows()

    def _restore_selection(self) -> None:
        """仅当用户未作新选择时恢复刷新前的选择。"""
        wanted = set(self._reselect or ())
        self._reselect = None
        if not wanted:
            self._show_detail()
            return
        selection = self.table.selectionModel()
        self.table.blockSignals(True)  # 恢复选择不是用户操作：统一在最后重绘一次详情
        for row, source in sorted(self._rows.items()):
            if source in wanted:
                selection.select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
        self.table.blockSignals(False)
        self._show_detail()

    def _flush_rows(self) -> None:
        """渲染下一批（约 _BATCH_ROWS 行）；大批经事件循环续渲染，小批一次完成。"""
        rows = self._row_data
        if rows is None:
            return  # 过期回调：已被新的刷新、重扫或关窗丢弃
        end = min(self._row_cursor + _BATCH_ROWS, len(rows))
        if end > self.table.rowCount():
            self.table.setRowCount(end)
        for row in range(self._row_cursor, end):
            data = rows[row]
            self._rows[row] = data.source
            for column, text in enumerate(data.texts):
                cell = QTableWidgetItem(text)
                if column == 0:
                    cell.setToolTip(data.tooltip)
                if data.attention:
                    cell.setBackground(QColor("#fff3c4"))
                self.table.setItem(row, column, cell)
        self._row_cursor = end
        if end < len(rows):
            self._batch_timer.start(0)
        else:
            self._row_data = None
            self._restore_selection()

    def _show_detail(self) -> None:
        """选择变化：先清过时属性/差异/预览，再只按当前报告与决定重绘，并校验预览身份。"""
        sources = self._selected()
        if sources:
            self._reselect = None
        self._batch_touch(sources)
        self._augment_touch(sources)
        self.detail.clear()
        self.diff_view.clear()
        self._sync_tree(sources)
        if self._review is None or len(sources) != 1:
            self._invalidate_preview()
            self._ai_source = None
            self._refresh_ai_panel()
            self._set_current("当前文件：—（未选择或选择了多个文件）")
            return
        source = sources[0]
        if self.steps.currentIndex() == 1:
            self._sync_preview(source)
        self._ai_source = source
        self._adopt_batch_set(source)
        self._refresh_ai_panel()
        report = self._review.report
        doc = next((d for d in report.documents if d.scan.source == source), None)
        lines = [f"来源：{source.root_id}:{source.relative_path}"]
        if doc is None:
            record = next((r for r in report.scan_issues if r.source == source), None)
            lines.append(
                f"扫描问题：{record.issue.message if record and record.issue else '未在扫描中'}"
            )
            self.detail.setPlainText("\n".join(lines))
            self._set_current(" · 未在扫描中", source)
            return
        scan = doc.scan
        info = doc.extraction
        lines.append(
            f"扫描：{_text(scan.status)}  格式：{_text(scan.format)}  大小：{_text(scan.size)}  SHA-256：{_text(scan.sha256)}"
        )
        lines.append(
            f"提取：{info.extractor} {info.status} 覆盖率 {info.coverage} 块 {info.blocks}"
        )
        if info.issues:
            lines.append("提取问题：" + "；".join(info.issues))
        for field_name, field in scan.fields.items():
            conflict = "（冲突）" if field.conflict else ""
            value = _text(field.selected.value)
            lines.append(f"字段 {field_name}：{value} [{field.selected.source}]{conflict}")
        decisions = self._decisions
        indexed = (
            next(
                ((i, g) for i, g in enumerate(decisions.groups) if source in g.members),
                None,
            )
            if decisions
            else None
        )
        caption = ""
        if indexed is not None:
            index, group = indexed
            others = [m.relative_path.rpartition("/")[2] for m in group.members if m != source]
            representative = group.representative
            representative_name = (
                representative.relative_path.rpartition("/")[2]
                if representative is not None
                else "未选代表"
            )
            lines.append(
                f"分组：G{index + 1} {_LABELS[group.state]}，代表：{representative_name}，同组：{', '.join(others) or '—'}"
            )
            caption = f" · G{index + 1} · {_LABELS[group.state]} · {member_role(group, source)}"
        self._set_current(caption, source)
        review = (
            next((r for r in decisions.manual_reviews if r.source == source), None)
            if decisions
            else None
        )
        if review is not None:
            lines.append(
                f"人工复核：签章{_LABELS[review.signature]} 确认{_LABELS[review.approval]} 有效{_LABELS[review.validity]}"
            )
        for relation in relations_of(decisions, source) if decisions else ():
            # 已记录的候选关系离线可读（随人工决定保存），不依赖 AI 状态。
            direction = "→" if relation.before == source else "←"
            other = relation.after if relation.before == source else relation.before
            lines.append(
                f"候选关系 {direction} {other.relative_path}：{RELATION_LABELS.get(relation.relation, relation.relation)}"
                f"（{'模型建议' if relation.source == 'model' else '人工判断'}）{relation.basis}"
            )
        self._ai_source = source
        self._refresh_ai_panel()
        adopted = accepted_map(decisions.ai_fields, source) if decisions else {}
        for accepted_name, accepted in adopted.items():
            lines.append(
                f"已采纳 AI {FIELD_LABELS.get(accepted_name, accepted_name)}：{accepted.value}"
                f"[{'编辑' if accepted.edited else accepted.model}]"
            )
        if doc.supplement_hint:
            lines.append("文件名提示可能为补充协议，仅供人工参考。")
        item = self._items.get(source)
        if item is not None:
            lines.append(
                f"导出：{item.status} → {item.target or '—'}  分类：{item.category or '—'}"
            )
            lines.append(f"理由：{item.reason}" + (f"（{item.error}）" if item.error else ""))
        diff: list[str] = []
        for comparison in report.comparisons:
            if source not in (comparison.before, comparison.after):
                continue
            other = comparison.after if comparison.before == source else comparison.before
            diff.append(
                f"对比 {other.root_id}:{other.relative_path}：{comparison.kind} 相似度 {comparison.similarity} 片段 {len(comparison.fragments)}"
            )
            for fragment in comparison.fragments[:5]:
                before, after = (
                    (fragment.before.text, fragment.after.text)
                    if comparison.before == source
                    else (fragment.after.text, fragment.before.text)
                )
                diff.append(f"  - {before[:160]!r}\n    → {after[:160]!r}")
        self.diff_view.setPlainText("\n".join(diff) or "扫描时未发现可比对的差异片段。")
        self.detail.setPlainText("\n".join(lines))

    def _set_current(self, caption: str, source: SourceRef | None = None) -> None:
        """当前文件标识：页面顶部、预览标题与决定标题同步，窄窗滚动后也能看清正在处理哪个文件。"""
        if source is None:
            short = caption.removeprefix("当前文件：")
            self.workspace.set_current(caption)
        else:
            short = source.relative_path.rpartition("/")[2] + caption
            self.workspace.set_current(
                f"当前文件：{source.root_id}:{source.relative_path}{caption}"
            )
        self.lbl_preview_file.setText(f"原文预览 · {short}")
        self.lbl_decision_file.setText(f"属性与决定 · {short}")

    # ------------------------------------------------------------- 分组树
    def _refresh_groups(self) -> None:
        """按当前决定重建分组树：每个组带标识名与成员，成员行显示角色。"""
        tree = self.tree_groups
        tree.blockSignals(True)
        tree.clear()
        self._member_items = {}
        decisions = self._decisions
        if decisions is not None:
            for index, group in enumerate(decisions.groups):
                head = QTreeWidgetItem([group_caption(index, group, _LABELS)])
                head.setData(0, Qt.ItemDataRole.UserRole, ("group", index))
                for member in group.members:
                    name = member.relative_path.rpartition("/")[2]
                    child = QTreeWidgetItem([member_caption(name, group, member, _LABELS)])
                    child.setToolTip(0, _source_cell(member)[1])
                    child.setData(0, Qt.ItemDataRole.UserRole, ("member", member))
                    head.addChild(child)
                    self._member_items[member] = child
                tree.addTopLevelItem(head)
                head.setExpanded(True)
        tree.blockSignals(False)
        if self._review is not None:
            self._sync_tree(self._selected())

    def _sync_tree(self, sources: list[SourceRef]) -> None:
        """表格是真源：把表格所选同步到树的成员行（阻塞信号避免回环）。"""
        tree = self.tree_groups
        tree.blockSignals(True)
        tree.clearSelection()
        for source in sources:
            item = self._member_items.get(source)
            if item is not None:
                item.setSelected(True)
                if len(sources) == 1:
                    tree.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        tree.blockSignals(False)

    def _tree_sources(self) -> list[SourceRef]:
        return [
            item.data(0, Qt.ItemDataRole.UserRole)[1]
            for item in self.tree_groups.selectedItems()
            if item.data(0, Qt.ItemDataRole.UserRole)[0] == "member"
        ]

    def _render_all_rows(self) -> None:
        """树里点到尚未渲染的成员：立即渲染剩余行，不让选择落在不存在的行上。"""
        self._batch_timer.stop()
        while self._row_data is not None and len(self._rows) < len(self._row_data):
            self._flush_rows()

    def _tree_selected(self) -> None:
        """树里选了成员 → 同步表格行选择；不在当前材料里的成员忽略。"""
        if self._review is None:
            return
        sources = set(self._tree_sources())
        self._reselect = None
        if not sources.issubset(self._rows.values()):
            self._render_all_rows()
        if sources == set(self._selected()):
            return
        selection = self.table.selectionModel()
        # 批量更新结束后只同步一次，避免中间的单选状态改写树并启动错误的预览。
        with QSignalBlocker(self.table):
            selection.clearSelection()
            for row, source in self._rows.items():
                if source in sources:
                    selection.select(
                        self.table.model().index(row, 0),
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
        self._show_detail()

    # ------------------------------------------------------------- 原文预览
    def _sync_preview(self, source: SourceRef) -> None:
        """同一时刻最多一个在途读取。只有令牌仍有效、同来源且同报告的在途读取才保留；令牌一旦
        失效（切走、重扫、作废）永不重新认领，只记下最后想要的选择，等旧线程真正结束再读。"""
        worker = self._preview_worker
        if worker is not None:
            if (
                self._preview_worker_token == self._preview_token
                and self._preview_worker_source == source
                and self._preview_worker_report is self._review
            ):
                self._preview_pending = None
                return
            self._preview_token += 1  # 只前进：旧线程之后回传的结果一律过期
            self._preview_pending = source
            worker.cancel()
            name = source.relative_path.rpartition("/")[2]
            self.preview_view.setPlainText(f"正在结束上一次读取，随后按指纹读取 {name} …")
            return
        if (
            self._preview_source == source
            and self._review is not None
            and self._preview_revision == self._review.revision
        ):
            return  # 已显示且未过期
        self._start_preview(source)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (
            event.type() == QEvent.Type.EnabledChange
            and self.isEnabled()
            and self._preview_pending is not None
            and self._preview_worker is None
            and self.steps.currentIndex() == 1
        ):
            self._show_detail()

    def _start_preview(self, source: SourceRef) -> None:
        self._preview_pending = None
        self._preview_source = None
        self._preview_token += 1
        if self._review is None or self._task.closing or self._preview_closing:
            return
        if not self.isEnabled():
            self._preview_pending = source
            self.preview_view.setPlainText("页面已暂停，恢复后读取当前文件。")
            return
        name = source.relative_path.rpartition("/")[2]
        doc = next((d for d in self._review.report.documents if d.scan.source == source), None)
        if doc is None or doc.scan.sha256 is None:
            self.preview_view.setPlainText(
                f"{name}：没有可核验的扫描指纹或不在本次扫描中，无法预览。"
            )
            self._preview_source = source
            self._preview_revision = self._review.revision
            return
        roots, record = self._review.roots, doc.scan
        token = self._preview_token
        self.preview_view.setPlainText(f"正在按指纹读取并提取 {name} …")

        def job(
            cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
        ) -> ExtractedText:
            return extract_text(roots, record, cancel_check=cancel_check)

        worker = PreviewWorker(job, self)
        worker.finished_ok.connect(
            lambda result, token=token, source=source: self._on_preview(token, source, result)
        )
        worker.failed.connect(
            lambda message, token=token, source=source: self._on_preview(token, source, message)
        )
        worker.finished.connect(self._on_preview_finished)
        self._preview_worker = worker
        self._preview_worker_source = source
        self._preview_worker_token = token
        self._preview_worker_report = self._review
        worker.start()

    def _invalidate_preview(self, *, cancel: bool = True) -> None:
        """令牌递增，过期回传一律丢弃，面板立即清空；cancel=False 只作废显示，在途读取保留。"""
        self._preview_token += 1
        self._preview_source = None
        if cancel:
            self._preview_pending = None
            if self._preview_worker is not None:
                self._preview_worker.cancel()
        self.preview_view.clear()

    def _on_preview(self, token: int, source: SourceRef, payload: object) -> None:
        if (
            token != self._preview_token
            or self._task.closing
            or self._preview_closing
            or self.steps.currentIndex() != 1
            or self._selected() != [source]
        ):
            return  # 过期、关闭中、不在复核步骤或已不是当前选择：不得覆盖
        self._preview_source = source
        self._preview_revision = self._review.revision if self._review else -1
        name = source.relative_path.rpartition("/")[2]
        if isinstance(payload, ExtractedText):
            info = payload.info
            lines = [f"{block.location}: {block.text}" for block in payload.blocks[:_PREVIEW_LINES]]
            if payload.blocks and not any(block.text.strip() for block in payload.blocks):
                lines.append("（未提取到文字）")
            if info.issues:
                lines.append(f"提取问题：{'、'.join(info.issues)}")
            if len(payload.blocks) > _PREVIEW_LINES:
                lines.append(f"…仅显示前 {_PREVIEW_LINES} 块")
            lines.append(f"[{info.extractor} {info.status} 覆盖率 {info.coverage}]")
            self.preview_view.setPlainText("\n".join(lines))
            return
        if payload is None:
            self.preview_view.setPlainText(f"{name}：预览已取消。")
            return
        self.preview_view.setPlainText(f"{name} 预览失败：{payload}")
        self.lbl_status.setText("原文预览失败；分组与决定未变，可重新选择文件重试。")

    def _on_preview_finished(self) -> None:
        worker = self.sender()
        if worker is self._preview_worker:
            self._preview_worker = None
            self._preview_worker_report = None
            self._preview_worker_source = None
        if isinstance(worker, QObject):
            worker.deleteLater()  # 不保留已结束线程
        if self._preview_closing:
            self._preview_closing = False
            if self.isWindow():
                self.close()
            return
        if self._task.closing or self.steps.currentIndex() != 1:
            return  # 关闭中或不在复核步骤：不启动新读取；回到步骤时由 _step_changed 重新请求
        wanted, self._preview_pending = self._preview_pending, None
        selected = self._selected()
        if wanted is not None and selected == [wanted]:
            self._start_preview(wanted)

    def closeEvent(self, event: QCloseEvent) -> None:
        """协作取消后异步等待 finished，保留窗口及正在写入的线程。"""
        self._relations.close_dialog()  # 先关关系对话框：其线程已由 TaskLifecycle 跟踪，关闭会被一起延迟
        if self._batch_dialog is not None:
            self._batch_dialog.close()  # 有任务在跑时先协作取消，完成后由父窗口关闭过滤器放行
        if self._augment_dialog is not None:
            self._augment_dialog.close()  # 同上：其 worker 由同一 TaskLifecycle 跟踪，关闭会被一起延迟
        if self._task.defer_close(event):
            self.lbl_status.setText("正在等待后台任务安全结束，完成后自动关闭…")
            return
        if self._preview_worker is not None and (
            self.isWindow() or not self._preview_worker.isFinished()
        ):
            self._preview_closing = True
            self._invalidate_preview()
            self.lbl_status.setText("正在等待原文预览结束…")
            event.ignore()
            return
        # 内嵌页的线程已退出时，主窗口不会再收到关闭重试；作废排队的结果即可。
        self._invalidate_preview()
        self._row_data = None
        self._batch_timer.stop()
        event.accept()
