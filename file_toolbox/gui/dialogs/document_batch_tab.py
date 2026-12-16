"""文档整理 Tab（手写 PySide6 页）：扫描/审阅 → 人工分组与代表 → 导出预览 → 确认执行。

与 CLI 共用 ReviewSession 与导出计划/执行器；本页只负责输入、决定编辑、预览失效与
TaskLifecycle 接线。预览只读；任何输入或决定变化都使预览失效，执行前必须重新预览并
明确确认。待定/未选是正常跳过；只有人工指定的代表会被复制，冲突绝不覆盖。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common import settings
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.document_batch import (
    DEFAULT_REPORT_NAME,
    DecisionGroup,
    ExportConfig,
    ExportItem,
    ExportPlan,
    ExportResult,
    ManualReview,
    NamingRules,
    ReviewDecisions,
    ReviewReport,
    ReviewSession,
    RootMap,
    SourceRef,
    draft_decisions,
    execute_export,
    load_decisions,
    load_export_config,
    load_rules,
    plan_export,
    validate_category,
    validate_decisions,
    write_decisions,
)
from file_toolbox.core.document_batch.decisions import Approval, Signature, Validity
from file_toolbox.gui.task_lifecycle import TaskLifecycle
from file_toolbox.gui.workers.document_batch_worker import DocumentBatchWorker, Job, ReviewOutcome

_LAST_DIR_KEY = "document_batch/last_dir"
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
    "btn_preview",
    "btn_export",
    "btn_cancel",
    "btn_split",
    "btn_merge",
    "btn_pending",
    "btn_reviewed",
    "btn_supplement",
    "btn_apply_review",
    "btn_clear_review",
    "btn_category",
    "btn_clear_category",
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
        self._rules_text = ""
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
        root = QVBoxLayout(self)
        self._inputs = inputs = QGroupBox("输入与导出位置")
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
        grid.addWidget(QLabel("导出目录（同步范围外）"), 4, 0)
        self.edt_export = QLineEdit()
        self.btn_export_dir = QPushButton("浏览…")
        grid.addWidget(self.edt_export, 4, 1)
        grid.addWidget(self.btn_export_dir, 4, 2)
        grid.addWidget(QLabel("导出配置"), 5, 0)
        self.edt_config = QLineEdit()
        self.btn_config = QPushButton("加载配置…")
        grid.addWidget(self.edt_config, 5, 1)
        grid.addWidget(self.btn_config, 5, 2)
        grid.addWidget(QLabel("缺省分类"), 6, 0)
        self.edt_default = QLineEdit(ExportConfig().default_category)
        grid.addWidget(self.edt_default, 6, 1)
        grid.addWidget(QLabel("补充协议分类"), 7, 0)
        self.edt_supplement = QLineEdit(ExportConfig().supplement_category)
        grid.addWidget(self.edt_supplement, 7, 1)
        grid.addWidget(QLabel("分类字段（可选）"), 8, 0)
        self.edt_field = QLineEdit()
        grid.addWidget(self.edt_field, 8, 1)
        grid.addWidget(QLabel("报告文件名"), 9, 0)
        self.edt_report = QLineEdit("export.jsonl")
        grid.addWidget(self.edt_report, 9, 1)
        root.addWidget(inputs)

        actions = QHBoxLayout()
        self.btn_scan = QPushButton("扫描并审阅")
        self.btn_load_decisions = QPushButton("加载决定…")
        self.btn_save_decisions = QPushButton("保存决定…")
        self.btn_preview = QPushButton("导出预览")
        self.btn_export = QPushButton("执行导出")
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setVisible(False)
        for button in (
            self.btn_scan,
            self.btn_load_decisions,
            self.btn_save_decisions,
            self.btn_preview,
            self.btn_export,
            self.btn_cancel,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        root.addLayout(actions)

        groups = QGroupBox("分组与人工决定（作用于所选行，可多选）")
        # 三行网格而非一行：窄窗下不撑开页面最小宽度，操作靠纵向滚动到达。
        group_grid = QGridLayout(groups)
        self.btn_split = QPushButton("拆分")
        self.btn_merge = QPushButton("合并")
        self.btn_pending = QPushButton("设为待定")
        self.btn_reviewed = QPushButton("指定为代表")
        self.btn_supplement = QPushButton("设为补充协议")
        for column, button in enumerate(
            (
                self.btn_split,
                self.btn_merge,
                self.btn_pending,
                self.btn_reviewed,
                self.btn_supplement,
            )
        ):
            group_grid.addWidget(button, 0, column)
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
        for column, (label, combo) in enumerate(
            (
                ("人工复核·签章", self.cmb_signature),
                ("审批", self.cmb_approval),
                ("有效性", self.cmb_validity),
            )
        ):
            caption = QLabel(label)
            caption.setBuddy(combo)
            group_grid.addWidget(caption, 1, column * 2)
            group_grid.addWidget(combo, 1, column * 2 + 1)
        self.btn_apply_review = QPushButton("应用人工复核")
        self.btn_clear_review = QPushButton("清除人工复核")
        self.edt_category = QLineEdit()
        self.edt_category.setPlaceholderText("人工分类（回车设置）")
        self.btn_category = QPushButton("设置人工分类")
        self.btn_clear_category = QPushButton("清除人工分类")
        group_grid.addWidget(self.btn_apply_review, 2, 0, 1, 3)
        group_grid.addWidget(self.btn_clear_review, 2, 3, 1, 3)
        category_label = QLabel("人工分类")
        category_label.setBuddy(self.edt_category)
        group_grid.addWidget(category_label, 3, 0)
        group_grid.addWidget(self.edt_category, 3, 1, 1, 3)
        group_grid.addWidget(self.btn_category, 3, 4)
        group_grid.addWidget(self.btn_clear_category, 3, 5)
        group_grid.setColumnStretch(3, 1)
        self._decision_controls = groups
        root.addWidget(groups)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(_TABLE_MIN_HEIGHT)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        for column, width in enumerate(_COLUMN_WIDTHS):
            self.table.setColumnWidth(column, width)
        self.table.verticalHeader().setVisible(False)
        splitter.addWidget(self.table)
        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMinimumHeight(_DETAIL_MIN_HEIGHT)
        self.detail.setPlaceholderText("选择一行查看来源、覆盖率、差异、选择理由与元数据")
        splitter.addWidget(self.detail)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)
        self.lbl_status = QLabel("先添加来源根并扫描；导出前必须预览并确认。")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)
        for button in self.findChildren(QPushButton):
            button.setObjectName(
                next(name for name in _WIDGET_NAMES if getattr(self, name, None) is button)
            )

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
        self.btn_apply_review.clicked.connect(self._apply_review)
        self.btn_clear_review.clicked.connect(self._clear_review)
        self.btn_category.clicked.connect(self._set_category)
        self.edt_category.returnPressed.connect(self._set_category)
        self.btn_clear_category.clicked.connect(self._clear_categories)
        self.table.itemSelectionChanged.connect(self._show_detail)

    # ------------------------------------------------------------- 输入变化
    def _changed(self, *, rescan: bool = False) -> None:
        """任何输入或决定变化都使预览失效；根/规则变化还要求重新扫描。"""
        self._revision += 1
        self._plan = None
        self._items = {}
        if rescan:
            self._input_revision += 1
            self._review = None
            self._decisions = None
        if self._review is not None or rescan:
            self.lbl_status.setText("输入或决定已变更，请重新扫描/预览。")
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
            QMessageBox.critical(self, "文档整理失败", message)

    def _on_worker_finished(self) -> None:
        """结果不释放线程；只消费当前 worker 的真实 finished，恢复按钮/续接关闭。"""
        if not self._task.finish(self.sender()):
            return
        self._pending = None
        self._sync_actions()

    def _stale(self, kind: str, revision: int) -> bool:
        current = self._input_revision if kind == "review" else self._revision
        if self._pending is None or self._pending[0] != kind or revision != current:
            self._task.report_result(self.sender(), "输入已变更，未使用本次结果。", success=False)
            if not self._task.closing:
                self.lbl_status.setText("输入或决定已变更，请重新扫描/预览。")
            return True
        return False

    def _sync_actions(self) -> None:
        idle = not self._task.busy
        self._inputs.setEnabled(idle)
        self._decision_controls.setEnabled(idle)
        reviewed = idle and self._review is not None and self._decisions is not None
        current = reviewed and self._plan is not None and self._plan[0] == self._revision
        self.btn_scan.setEnabled(idle)
        self.btn_load_decisions.setEnabled(reviewed)
        self.btn_save_decisions.setEnabled(reviewed)
        self.btn_preview.setEnabled(reviewed)
        self.btn_export.setEnabled(current)
        self.btn_cancel.setVisible(not idle)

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
        self._review = _Review(self._input_revision, roots, rules, report)
        self._decisions = draft_decisions(report)
        self._plan = None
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
            + "；请确认分组与代表后预览导出。"
        )
        self._task.report_result(
            self.sender(),
            f"审阅完成：{len(report.documents)} 份材料，{len(report.groups)} 个候选组",
            partial=bool(report.scan_issues),
        )
        self._refresh_table()
        self._sync_actions()

    # ------------------------------------------------------------- 决定编辑
    def _selected(self) -> list[SourceRef]:
        rows = {index.row() for index in self.table.selectionModel().selectedRows()}
        sources: list[SourceRef] = []
        for row, source in sorted(self._rows.items()):
            if row in rows and source not in sources:
                sources.append(source)
        return sources

    def _require_review(self) -> tuple[_Review, ReviewDecisions] | None:
        if self._task.busy or self._review is None or self._decisions is None:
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
        self._decisions = ReviewDecisions(
            decisions.binding, tuple(groups), decisions.manual_reviews
        )
        if not self._validate():
            self._decisions = decisions
            return
        self._changed()
        self._refresh_table()

    def _validate(self) -> bool:
        """动作发生时即校验决定（如无指纹材料不能设代表），不等预览才报错。"""
        assert self._review is not None and self._decisions is not None
        try:
            validate_decisions(self._review.report, self._decisions)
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
        self._refresh_table()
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
        if not plan.candidates and not plan.conflicts:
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
            for message in result.cleanup_errors:
                QMessageBox.warning(self, "暂存清理失败", message)
            box = QMessageBox.warning if result.failed else QMessageBox.information
            box(self, "导出完成", summary)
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
            message = "扫描已取消；可修正输入后重新扫描。" if kind == "review" else "预览已取消。"
        if not self._task.closing:
            self.lbl_status.setText(message)

    def _on_finished_ok(self, result: object) -> None:
        sender = self.sender()
        if self._pending is None or not self._task.accepts(sender):
            return
        kind, revision, _ = self._pending
        if result is None:
            self._on_cancelled(kind)
        elif kind == "review" and isinstance(result, ReviewOutcome):
            self._on_reviewed(result, revision)
        elif kind == "plan" and isinstance(result, ExportPlan):
            self._on_planned(result, revision)
        elif kind == "execute" and isinstance(result, ExportResult):
            self._on_executed(result, revision)
        else:
            self._task.report_result(sender, "后台结果与任务类型不符", success=False)
        self._sync_actions()

    # ----------------------------------------------------------- 结果展示
    def _refresh_table(self) -> None:
        self._rows = {}
        self._row_data = None  # 任何未完成的分批立即过期
        self._batch_timer.stop()
        self.table.setRowCount(0)
        if self._review is None:
            return
        decisions = self._decisions
        group_of = {s: g for g in decisions.groups for s in g.members} if decisions else {}
        reviews = {r.source: r for r in decisions.manual_reviews} if decisions else {}
        rows: list[_Row] = []
        for doc in self._review.report.documents:
            source = doc.scan.source
            item = self._items.get(source)
            group = group_of.get(source)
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
            category = (item.category if item else None) or self._manual_categories.get(source, "")
            attention = item is not None and item.status in ("conflict", "unprocessed", "failed")
            name, tooltip = _source_cell(source)
            rows.append(
                _Row(
                    source,
                    (
                        name,
                        f"{len(group.members)}" if group is not None else "—",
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

    def _show_detail(self) -> None:
        if self._review is None:
            return
        sources = self._selected()
        if len(sources) != 1:
            self.detail.setPlainText("")
            return
        source = sources[0]
        report = self._review.report
        doc = next((d for d in report.documents if d.scan.source == source), None)
        lines = [f"来源：{source.root_id}:{source.relative_path}"]
        if doc is None:
            record = next((r for r in report.scan_issues if r.source == source), None)
            lines.append(
                f"扫描问题：{record.issue.message if record and record.issue else '未在扫描中'}"
            )
            self.detail.setPlainText("\n".join(lines))
            return
        scan = doc.scan
        info = doc.extraction
        lines.append(
            f"扫描：{scan.status}  格式：{scan.format or '—'}  大小：{scan.size if scan.size is not None else '—'}  SHA-256：{scan.sha256 or '—'}"
        )
        lines.append(
            f"提取：{info.extractor} {info.status} 覆盖率 {info.coverage} 块 {info.blocks}"
        )
        if info.issues:
            lines.append("提取问题：" + "；".join(info.issues))
        for name, field in scan.fields.items():
            conflict = "（冲突）" if field.conflict else ""
            lines.append(f"字段 {name}：{field.selected.value} [{field.selected.source}]{conflict}")
        decisions = self._decisions
        group = (
            next((g for g in decisions.groups if source in g.members), None) if decisions else None
        )
        if group is not None:
            others = [f"{m.root_id}:{m.relative_path}" for m in group.members if m != source]
            lines.append(
                f"分组：{_LABELS[group.state]}，代表：{group.representative}，同组：{', '.join(others) or '—'}"
            )
        review = (
            next((r for r in decisions.manual_reviews if r.source == source), None)
            if decisions
            else None
        )
        if review is not None:
            lines.append(
                f"人工复核：签章{_LABELS[review.signature]} 确认{_LABELS[review.approval]} 有效{_LABELS[review.validity]}"
            )
        if doc.supplement_hint:
            lines.append("建议位：文件名提示可能为补充协议（仅供人工参考）")
        item = self._items.get(source)
        if item is not None:
            lines.append(
                f"导出：{item.status} → {item.target or '—'}  分类：{item.category or '—'}"
            )
            lines.append(f"理由：{item.reason}" + (f"（{item.error}）" if item.error else ""))
        for comparison in report.comparisons:
            if source not in (comparison.before, comparison.after):
                continue
            other = comparison.after if comparison.before == source else comparison.before
            lines.append(
                f"对比 {other.root_id}:{other.relative_path}：{comparison.kind} 相似度 {comparison.similarity} 片段 {len(comparison.fragments)}"
            )
            for fragment in comparison.fragments[:3]:
                before, after = (
                    (fragment.before.text, fragment.after.text)
                    if comparison.before == source
                    else (fragment.after.text, fragment.before.text)
                )
                lines.append(f"  - {before[:120]!r}\n    → {after[:120]!r}")
        self.detail.setPlainText("\n".join(lines))

    def closeEvent(self, event: QCloseEvent) -> None:
        """协作取消后异步等待 finished，保留窗口及正在写入的线程。"""
        if self._task.defer_close(event):
            self.lbl_status.setText("正在等待后台任务安全结束，完成后自动关闭…")
            return
        self._row_data = None
        self._batch_timer.stop()
        event.accept()
