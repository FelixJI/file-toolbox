"""#194 文档 AI 批量建议对话框：明确当前选择与预算后确认才发送；逐项状态清楚、失败项可单独重跑。

由主页面“批量建议…”打开，字段/关系两种模式共用同一布局；只依赖 ``BatchPlan`` 与两个 job 工厂。
预览准备（读文件、提取）与发送都在 ``DocumentBatchWorker`` 线程执行，任务句柄与主页面共用：
任务中心看得到每一次预览/发送，取消与关闭走同一入口（协作取消，完成后仍给出逐项统计）。
重跑只覆盖本次真正请求的项，其余项的既有结果不丢；复核信号只携带勾选项。来源、配置、服务或
人工决定一变就收回旧授权并让在途结果过期，旧预览不会“复活”。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QCloseEvent, QColor
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.core.document_ai import SuggestionCache
from file_toolbox.core.document_batch import (
    FieldBatch,
    FieldBatchOutcome,
    FieldBatchResult,
    SourceRef,
    SuggestionSet,
    write_batch_suggestions,
)
from file_toolbox.gui.dialogs.document_ai_batch_settings import (
    BatchSettings,
    BatchSettingsPanel,
)
from file_toolbox.gui.task_lifecycle import TaskLifecycle
from file_toolbox.gui.workers.document_ai_batch_worker import (
    MODE_LABELS,
    BatchContext,
    BatchMode,
    BatchOutcome,
    BatchPlan,
    BatchResult,
    SendJobFactory,
)
from file_toolbox.gui.workers.document_batch_worker import DocumentBatchWorker, Job

MINIMUM_SIZE = (600, 400)
"""150% 缩放下 950×640 物理像素约为 633×427 逻辑像素；核心控件须在此尺寸内全部可见。"""

_STATUS_LABELS = {
    "success": "成功",
    "shared": "合并共享",
    "hit": "缓存命中",
    "failed": "失败",
    "cancelled": "已取消",
    "skipped": "跳过",
}
_COLORS = {
    "success": "#1e7d32",
    "shared": "#1e7d32",
    "hit": "#1e7d32",
    "failed": "#b3261e",
    "cancelled": "#6b6b6b",
    "skipped": "#6b6b6b",
}


_OK = frozenset({"success", "shared", "hit"})


def _status_text(status: str, attempts: int, error: str) -> str:
    label = _STATUS_LABELS.get(status, status)
    detail = f"：{error}" if error else f"（请求 {attempts} 次）"
    return f"{label}{detail}"


_SHORT = {
    "success": "成功",
    "shared": "共享待定",
    "hit": "命中",
    "failed": "失败",
    "cancelled": "已取消",
    "skipped": "跳过",
}


def _short(status: str) -> str:
    return _SHORT.get(status, "待发送")


def _counts(counts: dict[str, int]) -> str:
    got = counts.get
    return (
        f"成功 {got('success', 0) + got('shared', 0)}、命中 {got('hit', 0)}、"
        f"失败 {got('failed', 0)}、取消 {got('cancelled', 0)}、跳过 {got('skipped', 0)}"
    )


def _outcome_report(kind: str, value: object) -> tuple[str, dict[str, bool]]:
    """把 job 的真实结果转成任务中心摘要与状态标志；取消、失败、过期都不记“已完成”。"""
    if kind == "plan":
        if isinstance(value, BatchPlan):
            return f"批量预览已就绪：{len(value.items)} 项可发送", {}
        return "已取消准备批量预览", {"cancelled": True}
    if isinstance(value, FieldBatchResult):
        result: BatchResult = value
    elif hasattr(value, "counts") and hasattr(value, "outcomes"):
        result = cast(BatchResult, value)  # 关系批次结果：与字段批次同形
    else:
        return "已取消批量建议", {"cancelled": True}
    counts = result.counts()
    summary = f"批量建议：{_counts(counts)}"
    if any(one.error == "stale" for one in result.outcomes):
        summary += "；输入已变更，本次响应作废"
    requested = sum(n for status, n in counts.items() if status != "skipped")
    if counts["cancelled"] and not counts["failed"]:
        return summary, {"cancelled": True}
    if counts["failed"] and counts["failed"] == requested:
        return summary, {"success": False}
    if counts["failed"] or counts["cancelled"]:
        return summary, {"partial": True}
    return summary, {}


def _no_job() -> Job:
    raise ValueError("未提供预览任务")


class DocumentAIBatchDialog(QDialog):
    """先看后发：可逐项查看实际正文与范围，明确当前选择和预算后点“确认并发送”才发送。"""

    review_requested = Signal(
        object
    )  # tuple[ReviewItem, ...]：仅勾选且已有建议的项（关系模式只带当前一对）
    batch_sent = Signal(object)  # BatchResult：合并后所有项（未请求的为跳过）
    busy_changed = Signal()  # 与主页面共用任务句柄：启动/结束时让主页面重新同步按钮锁

    def __init__(
        self,
        plan_job: Callable[[], Job] | None = None,
        send_job: SendJobFactory | None = None,
        cache: SuggestionCache | None = None,
        *,
        mode: BatchMode = BatchMode.FIELDS,
        title: str = "文档 AI 批量建议",
        context: BatchContext | None = None,
        parent: QWidget | None = None,
        lifecycle: TaskLifecycle | None = None,
    ) -> None:
        super().__init__(parent)
        self._plan_job = plan_job or _no_job
        self._send_job = send_job
        self._cache = cache
        self._context = context  # 主页面提供：按当前配置即时构造字段/关系两种 job
        self._context_stale = (
            False  # 主页面已作废这次绑定：旧上下文不能再重建预览，需回主页面重新打开
        )
        self._mode = mode
        self._settings = BatchSettings(mode=mode)
        # 与主页面共用任务句柄：任务中心因此看得到批量预览/发送，取消与关闭也走同一入口。
        # 对话框只跟踪自己启动的 worker：Esc/关闭只对它协作取消，不会去关主窗口。
        self._task = lifecycle if lifecycle is not None else TaskLifecycle(self)
        self._worker: DocumentBatchWorker | None = None
        self._close_pending = False
        self._revision = 0
        self._plan: BatchPlan | None = None
        self._outcomes: dict[int, BatchOutcome] = {}  # 行号 → 最近一次真正请求的结果
        self._keys: dict[int, tuple[str, ...]] = {}
        self._authorized = False  # 只有最新一次成功的预览才允许发送/复核/保存
        self._pending: tuple[int, str, object] | None = None
        self._seen: set[int] = set()
        self.setWindowTitle(title)
        self.setMinimumSize(*MINIMUM_SIZE)
        self.resize(950, 640)
        self._build()
        self._sync()

    # ------------------------------------------------------------------ 布局
    def _build(self) -> None:
        root = QVBoxLayout(self)
        self.heading = QLabel(f"{self.windowTitle()}：{MODE_LABELS[self._mode]}", self)
        self.heading.setWordWrap(True)
        root.addWidget(self.heading)
        self.header = QPlainTextEdit(self)
        self.header.setReadOnly(True)
        self.header.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.header.setPlaceholderText(
            "正在准备预览：并发、预算、重试、缓存时效与逐项范围将在这里列出。"
        )
        root.addWidget(self.header, 1)
        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.items = QListWidget(self)
        self.items.setAlternatingRowColors(True)
        splitter.addWidget(self.items)
        viewer = QWidget(splitter)
        box = QVBoxLayout(viewer)
        box.setContentsMargins(0, 0, 0, 0)
        self.scope = QLabel("实际发送内容：在左侧点选一项查看", viewer)
        self.scope.setWordWrap(True)
        box.addWidget(self.scope)
        self.body = QPlainTextEdit(viewer)
        self.body.setReadOnly(True)
        self.body.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        box.addWidget(self.body, 1)
        splitter.addWidget(viewer)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, 3)
        status_row = QHBoxLayout()
        self.status = QLabel("尚未开始", self)
        self.status.setWordWrap(True)
        status_row.addWidget(self.status, 1)
        self.progress = QProgressBar(self)
        self.progress.setFixedWidth(120)
        self.progress.hide()
        status_row.addWidget(self.progress, 0)
        root.addLayout(status_row)
        tools = QHBoxLayout()
        self.btn_failed = QPushButton("只选失败项", self)
        self.btn_one = QPushButton("只选当前项", self)
        self.btn_review = QPushButton("复核选中项…", self)
        self.btn_cancel = QPushButton("取消任务", self)
        for button in (self.btn_failed, self.btn_one, self.btn_review, self.btn_cancel):
            tools.addWidget(button)
        # 批次配置折叠在工具行右端（一个切换按钮）：并发、预算、重试、缓存时效与模式随下一次预览一起确认。
        settings_box = QToolButton(self)
        self.settings_box = settings_box
        settings_box.setText("批次配置…")
        settings_box.setCheckable(True)
        settings_box.setToolTip("并发上限、请求预算、重试、缓存时效与模式；更改后需重新准备预览")
        settings_box.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        host = QWidget(self)
        host.setVisible(False)
        box_layout = QVBoxLayout(host)
        box_layout.setContentsMargins(0, 0, 0, 0)
        self.panel = BatchSettingsPanel(self._settings, host)
        box_layout.addWidget(self.panel)
        settings_box.toggled.connect(host.setVisible)
        self.panel.changed.connect(self._settings_changed)
        self.panel.clear_cache_requested.connect(self._clear_cache)
        tools.addStretch(1)
        tools.addWidget(settings_box, 0)
        root.addLayout(tools)
        root.addWidget(host)
        actions = QHBoxLayout()
        self.btn_prepare = QPushButton("重新准备预览", self)
        self.btn_save = QPushButton("保存结果…", self)
        self.btn_send = QPushButton("确认并发送", self)
        self.btn_send.setDefault(True)
        for button in (self.btn_prepare, self.btn_save, self.btn_send):
            actions.addWidget(button)
        actions.addStretch(1)
        root.addLayout(actions)
        self.btn_prepare.clicked.connect(self.prepare)
        self.btn_failed.clicked.connect(self.select_failed)
        self.btn_one.clicked.connect(self.select_current_only)
        self.btn_review.clicked.connect(self._review)
        self.btn_cancel.clicked.connect(self._cancel)
        self.btn_save.clicked.connect(self._save)
        self.btn_send.clicked.connect(self._send)
        self.items.currentRowChanged.connect(self._view)
        self.items.itemChanged.connect(lambda _item: self._sync())

    # ------------------------------------------------------------------ 任务
    def prepare(self) -> None:
        """在工作线程重新读取、提取并构建预览；准备不会自动发送。

        一开始就收回旧的发送/复核/保存授权：输入可能已变，旧结果只在来源与请求内容
        完全一致时才按来源重新对上行号复用。"""
        if self._task.busy:
            self.status.setText("任务尚未结束：完成后再重新准备预览。")
            return
        self._revoke()
        self._sync()
        self._pending = None
        if self._context is None:
            self._context_stale = (
                False  # 没有主页面绑定（独立使用或测试）：按对话框自己的任务重新准备
            )
        else:  # 主页面接入：按当前配置即时构造字段/关系两种 job
            reason = (
                "输入、决定或所选材料已变更"
                if self._context_stale
                else self._context.stale_reason()
            )
            if reason is not None:
                # 主页面已作废这次绑定：不能在旧上下文上重建预览再把旧结果对回来。
                self.status.setText(f"{reason}：请回主页面重新打开“批量建议…”。")
                return
            settings = self._settings
            reason = settings.validate()
            if reason is not None:
                self.status.setText(f"配置无效：{reason}；旧的发送、复核与保存已停用。")
                return
            self._mode = settings.mode
            self.heading.setText(f"{self.windowTitle()}：{MODE_LABELS[self._mode]}")
            try:
                self._plan_job, self._send_job, self._cache = self._context.jobs(
                    self._mode, settings.limits(), settings.cache_seconds
                )
            except ValueError as error:  # 主页面配置未就绪：按主页面此刻的配置拒绝，不沿用旧配置
                self.status.setText(f"无法准备预览：{error}；旧的发送、复核与保存已停用。")
                return
        if self._send_job is None or self._cache is None:
            self.status.setText("未提供发送任务，无法准备预览；旧的发送、复核与保存已停用。")
            return
        self._start("准备批量建议预览", self._plan_job(), self._revision, "plan")

    def _revoke(self) -> None:
        """收回旧预览的授权，并让在途的预览/响应过期：来源、配置、服务或决定已变，旧结果不能用。"""
        self._revision += 1
        self._authorized = False

    def _settings_changed(self, settings: BatchSettings) -> None:
        """配置只在下一次预览时生效；已有预览的授权立即收回，在途结果按旧配置算也作废。"""
        changed = settings != self._settings
        self._settings = settings
        if changed:
            self._revoke()
            if self._plan is not None:
                self.status.setText("批次配置已更改：旧的发送、复核与保存已停用，请重新准备预览。")
        self._sync()

    def _clear_cache(self) -> None:
        """清理固定的建议缓存文件；在途请求不受影响，之后不再命中旧建议。"""
        try:
            (self._cache or SuggestionCache(1)).clear()
        except OSError as error:
            self.status.setText(f"缓存未清理：{error.strerror or error}")
            return
        self.status.setText("建议缓存已清理；已显示的结果不受影响。")

    def set_context(self, context: BatchContext) -> None:
        """主页面重新绑定输入（所选文件、模式、服务、人工决定）：旧预览授权收回、在途结果过期。"""
        self._context = context
        self._context_stale = False
        self._revoke()
        if not self._task.busy:
            self.status.setText(
                "已重新绑定所选文件、服务与配置：旧的发送、复核与保存已停用，请重新准备预览。"
            )
        self._sync()

    def invalidate(self, reason: str) -> None:
        """主页面的输入、决定或配置已变：收回授权、在途结果过期；旧上下文不能再重建预览。"""
        self._context_stale = True
        if self._plan is None and not self._task.busy:
            self._revoke()
            return
        self._revoke()
        self.status.setText(
            f"{reason}；旧的发送、复核与保存已停用，请回主页面重新打开“批量建议…”。"
        )
        self._sync()

    def _context_stale_reason(self) -> str | None:
        """发送/复核/保存前在主线程核对主页面绑定：服务、决定或输入已变就当场作废并说明原因。"""
        if self._context_stale:
            return "输入、决定或所选材料已变更"
        if self._context is None:
            return None
        reason = self._context.stale_reason()
        if reason is not None:
            self.invalidate(reason)
        return reason

    def _start(self, operation: str, job: Job, revision: int, kind: str) -> None:
        if self._task.busy:
            self.status.setText("主页面的其他任务尚未结束：完成后再准备预览或发送。")
            return
        worker = DocumentBatchWorker(job, self)
        worker.progress.connect(self._on_progress)
        worker.finished_ok.connect(self._on_ok)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_finished)
        self._pending = (revision, kind, None)
        self._worker = worker
        self._task.track(worker, operation)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.setText(operation)
        self._sync()
        self.busy_changed.emit()  # 主页面据此锁定自己的按钮（用户中途输入触发 _changed 也不会永久灰）
        worker.start()

    def _on_progress(self, current: int, total: int, message: str) -> None:
        self._task.report_progress(self.sender(), current, total, message)
        if self._task.closing:
            return
        self.status.setText(f"{message}（{current}/{total}）")
        if total:
            self.progress.setRange(0, total)
            self.progress.setValue(current)

    def _on_failed(self, message: str) -> None:
        self._task.report_result(self.sender(), message, success=False)
        if self._pending is not None:
            self._pending = (self._pending[0], self._pending[1], ValueError(message))

    def _on_ok(self, value: object) -> None:
        """按真实结果上报任务中心：取消/失败/部分失败不能记成“已完成”。"""
        if self._pending is not None:
            summary, flags = _outcome_report(self._pending[1], value)
            self._task.report_result(self.sender(), summary, **flags)
            self._pending = (self._pending[0], self._pending[1], value)

    def _on_finished(self) -> None:
        sender = self.sender()
        if not self._task.finish(sender):
            return
        self._worker = None
        closing, self._close_pending = self._close_pending, False
        pending, self._pending = self._pending, None
        self.progress.hide()
        if closing:
            self.status.setText("任务已结束：对话框随之关闭。")
        elif pending is None or pending[0] != self._revision:
            self._authorized = False  # 过期结果不得再授权
            self.status.setText(
                "输入或配置已变更，已忽略过期的结果；旧的发送、复核与保存已停用，"
                + ("请回主页面重新打开“批量建议…”。" if self._context_stale else "请重新准备预览。")
            )
        elif isinstance(pending[2], BaseException):
            self.status.setText(f"失败：{pending[2]}；请重新准备预览后再发送。")
        elif pending[2] is None:
            if pending[1] == "plan":
                self.status.setText("已取消准备；旧的发送、复核与保存已停用，请重新准备预览。")
            else:
                self.status.setText("已取消；未请求的项保持原状态，可只选失败项或当前项重跑。")
        elif pending[1] == "plan":
            self._show_plan(pending[2])
        elif not hasattr(pending[2], "counts"):
            self.status.setText(f"批量结果与任务类型不符：{pending[2]!r}")
        else:
            self._merge(cast(BatchResult, pending[2]))
        self._sync()
        self.busy_changed.emit()  # 主页面据此解锁按钮：它自己的任务结束槽不会被对话框的任务触发
        if closing:
            self.close()

    # ------------------------------------------------------------------ 查看/确认
    def _show_plan(self, plan: object) -> None:
        assert isinstance(plan, BatchPlan)
        self._plan = plan
        self._authorized = True
        self._seen = set()
        # 重新准备后来源顺序可能变化：旧结果按“来源 + 一致性键”重新对到新行号，
        # 请求体、服务、模型、指纹、配置或上下文任一不同就丢弃，不按旧行号硬套。
        old = {(one.source, self._keys[row]): one for row, one in self._outcomes.items()}
        self._keys = {row: item.key for row, item in enumerate(plan.items)}
        self._outcomes = {
            row: old[(source, item.key)]
            for row, (item, source) in enumerate(zip(plan.items, plan.sources, strict=True))
            if (source, item.key) in old
        }
        self.header.setPlainText(
            "\n".join([*plan.header, *(f"  不请求 {one}：{why}" for one, why in plan.excluded)])
        )
        self.items.blockSignals(True)
        self.items.clear()
        for item in plan.items:
            row = QListWidgetItem(f"[{item.index + 1}] {item.label}")
            row.setFlags(row.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            row.setCheckState(Qt.CheckState.Checked)
            self.items.addItem(row)
        self.items.blockSignals(False)
        self._refresh_rows()
        self.scope.setText("实际发送内容：在左侧点选一项查看")
        self.body.clear()
        unit = "对候选关系" if plan.mode is BatchMode.RELATIONS else "个文件"
        self.status.setText(f"预览已就绪：{len(plan.items)} {unit}；核对下方的选择与预算后再发送。")

    def _chosen(self) -> frozenset[int]:
        return frozenset(
            row
            for row in range(self.items.count())
            if self.items.item(row).checkState() == Qt.CheckState.Checked
        )

    def _set_only(self, rows: set[int]) -> None:
        self.items.blockSignals(True)
        for row in range(self.items.count()):
            state = Qt.CheckState.Checked if row in rows else Qt.CheckState.Unchecked
            self.items.item(row).setCheckState(state)
        self.items.blockSignals(False)
        self._sync()

    def select_failed(self) -> None:
        """只勾选状态为失败的项；取消/跳过的项不在此列（需显式勾选才会重跑）。"""
        failed = {row for row, one in self._outcomes.items() if one.status == "failed"}
        self._set_only(failed)
        self.status.setText("已只选失败项" if failed else "没有失败项")

    def select_current_only(self) -> None:
        row = self.items.currentRow()
        if row >= 0:
            self._set_only({row})
            self.status.setText(f"已只选第 {row + 1} 项；点“确认并发送”只重跑这一项")

    def _view(self, row: int) -> None:
        if self._plan is None or not 0 <= row < len(self._plan.items):
            return
        item = self._plan.items[row]
        self.scope.setText(
            f"第 {row + 1} 项 {item.label} 的实际发送内容（下方为完整正文）：{item.scope}"
        )
        self.body.setPlainText(item.body)
        self._seen.add(row)
        self._sync()

    def _refresh_rows(self) -> None:
        if self._plan is None:
            return
        for row in range(self.items.count()):
            item = self.items.item(row)
            one = self._outcomes.get(row)
            # 状态放在长路径前面，不必横向滚动就能看到。
            base = f"[{row + 1}] {_short(one.status) if one else '待发送'} {self._plan.items[row].label}"
            if one is None:
                item.setText(base)
                item.setForeground(QBrush())
                item.setToolTip("")
            else:
                text = _status_text(one.status, one.attempts, one.error)
                item.setText(base)
                item.setForeground(QBrush(QColor(_COLORS.get(one.status, "#000000"))))
                item.setToolTip(text + (f"；{one.cache_warning}" if one.cache_warning else ""))

    def _merged(self) -> BatchResult:
        """按原计划顺序补齐所有项（未请求的记为跳过），再交给模式自己的合并规则。

        字段模式在合并时重做跨项同名校验：同名目标可能只在分次结果的联合里才出现。"""
        if self._plan is None:
            return FieldBatchResult(())
        plan = self._plan
        outcomes = tuple(
            self._outcomes.get(row) or plan.make_skipped(source)
            for row, source in enumerate(plan.sources)
        )
        return plan.merge(outcomes)

    def _counts_text(self) -> str:
        if not self._outcomes:
            return ""
        return f"；已请求项：{_counts(self._merged().counts())}"

    def _cancel(self) -> None:
        """只取消对话框自己启动的任务；主页面的任务由主页面的取消入口负责。"""
        if self._worker is not None:
            self._task.cancel()

    def _sync(self) -> None:
        busy = self._task.busy  # 自己或主页面的任务在跑都不能再启动新的
        own = self._worker is not None
        ready = not busy and self._authorized  # 没有最新预览授权时，旧结果的发送/复核/保存全部停用
        relations = self._mode is BatchMode.RELATIONS
        current = self.items.currentRow()
        self.items.setEnabled(not busy)
        self.btn_prepare.setEnabled(not busy)
        self.btn_cancel.setEnabled(own and not self._task.closing)
        self.btn_cancel.setVisible(own)
        # 关系模式不持久化批次结果（用缓存与已有人工决定）；复核一次只聚焦当前一对。
        self.btn_save.setEnabled(ready and bool(self._outcomes) and not relations)
        self.btn_save.setVisible(not relations)
        self.btn_review.setText("复核当前候选对…" if relations else "复核选中项…")
        current_ok = current in self._outcomes and self._outcomes[current].suggestions is not None
        self.btn_review.setEnabled(
            ready and (current_ok if relations else bool(self._chosen() & set(self._outcomes)))
        )
        self.btn_failed.setEnabled(
            ready and any(o.status == "failed" for o in self._outcomes.values())
        )
        self.btn_one.setEnabled(not busy and self.items.currentRow() >= 0)
        chosen = self._chosen() if self._plan is not None else frozenset()
        self.btn_send.setEnabled(ready and bool(chosen))
        if self._plan is not None:
            unseen = chosen - self._seen
            note = f"；还有 {len(unseen)} 项未点开查看（也可直接确认）" if unseen else ""
            self.summary.setText(self._plan.send_summary(chosen) + note + self._counts_text())

    def _send(self) -> None:
        """只发送当前勾选项；其余跳过（不读缓存、不发送），既有结果保留。"""
        if (
            not self._authorized
            or self._plan is None
            or self._task.busy
            or self._send_job is None
            or self._cache is None
        ):
            return
        if self._context_stale_reason() is not None:  # 服务、决定或输入已变：当场作废，不发送
            return
        chosen = self._chosen()
        if not chosen:
            return
        self._revision += 1
        skip = frozenset(range(len(self._plan.items))) - chosen
        self._start(
            f"发送批量建议（{len(chosen)} 项）",
            self._send_job(self._plan, skip, self._cache),
            self._revision,
            "send",
        )

    def _merge(self, result: BatchResult) -> None:
        assert self._plan is not None
        sources = {source: row for row, source in enumerate(self._plan.sources)}
        replaced: list[int] = []
        kept = set(self._outcomes)
        for one in result.outcomes:
            row = sources.get(one.source)
            if row is None or one.status == "skipped":
                continue
            previous = self._outcomes.get(row)
            if previous is not None and previous.status in _OK and one.status not in _OK:
                replaced.append(row + 1)
            self._outcomes[row] = one
            kept.discard(row)
        self._refresh_rows()
        counts = ", ".join(
            f"{_STATUS_LABELS.get(s, s)} {n}" for s, n in sorted(result.counts().items()) if n
        )
        notes: list[str] = []
        if replaced:
            notes.append(
                f"第 {', '.join(map(str, replaced))} 项本次未成功，已取代之前的成功状态（原建议不再可用）"
            )
        if kept:
            notes.append(f"未重跑的 {len(kept)} 项保留原状态")
        if not replaced:
            notes.append("重跑请先“只选失败项”或“只选当前项”")
        self.status.setText(f"本次完成：{counts}；" + "；".join(notes) + "。")
        self.batch_sent.emit(self._merged())

    def _review(self) -> None:
        """字段：把勾选且已有建议的项交给主页面复核；关系：一次只聚焦当前这一对。都不自动采纳。"""
        if not self._authorized or self._plan is None or self._task.busy:
            return
        if self._context_stale_reason() is not None:
            return
        plan = self._plan
        if plan.mode is BatchMode.RELATIONS:
            row = self.items.currentRow()
            rows = {row} if row >= 0 else set()
        else:
            rows = set(self._chosen())
        outcomes = self._merged().outcomes  # 分次结果的跨项校验（字段模式同名目标）只认合并后的建议
        items = tuple(
            (plan.sources[row], outcomes[row].suggestions)
            for row in sorted(rows)
            if row < len(outcomes) and outcomes[row].suggestions is not None
        )
        if not items:
            self.status.setText(
                "当前候选对还没有可复核的建议。"
                if plan.mode is BatchMode.RELATIONS
                else "勾选项里还没有可复核的建议。"
            )
            return
        self.review_requested.emit(items)

    def record_rejection(self, source: SourceRef, previous: SuggestionSet, name: str) -> None:
        """只同步仍对应当前复核结果的拒绝，不覆盖已经重跑的建议。"""
        if self._plan is None or self._plan.mode != BatchMode.FIELDS:
            return
        for row, outcome in enumerate(self._merged().outcomes):
            if (
                isinstance(outcome, FieldBatchOutcome)
                and outcome.source == source
                and outcome.suggestions == previous
            ):
                original = self._outcomes.get(row)
                if isinstance(original, FieldBatchOutcome) and original.suggestions is not None:
                    old = original.suggestions
                    self._outcomes[row] = replace(
                        original,
                        suggestions=old.with_rejected(
                            {*old.rejected, (f"{source.root_id}:{source.relative_path}", name)}
                        ),
                    )
                return

    def _save(self) -> None:
        if (
            not self._authorized
            or self._task.busy
            or self._plan is None
            or not self._outcomes
            or not isinstance(self._plan.payload, FieldBatch)
        ):
            return
        if self._context_stale_reason() is not None:
            return
        merged = self._merged()
        if not isinstance(merged, FieldBatchResult):
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "保存逐项结果（含文档证据等敏感内容，请妥善保管）",
            "document-ai-batch.json",
            "JSON (*.json)",
        )
        if not path:
            return
        try:
            write_batch_suggestions(Path(path), self._plan.payload, merged)
        except (OSError, ValueError) as error:
            reason = (
                (error.strerror or str(error))
                if isinstance(error, OSError)
                else f"{error}（不会覆盖已有文件）"
            )
            self.status.setText(f"结果未保存：{reason}")
            return
        self.status.setText("结果已保存；文件含文档证据等敏感内容，请妥善保管。")

    def reject(self) -> None:
        """Esc：有自己的 worker 在跑时只请求取消，不关闭；空闲时才关闭。"""
        if self._worker is not None:
            self._task.cancel()
            self.status.setText("正在取消任务；完成后再按 Esc 关闭。")
            return
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt 命名)
        """自己的任务在跑时先协作取消，等真实 finished 后再关闭；主窗口关闭走同一句柄。"""
        if self._worker is not None:
            self._close_pending = True
            self._task.cancel()
            self.status.setText("正在取消任务，完成后关闭…")
            event.ignore()
            return
        super().closeEvent(event)
