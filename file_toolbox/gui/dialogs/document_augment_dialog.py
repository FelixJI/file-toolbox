"""#195 本地自托管适配器对话框：MinerU（扫描 PDF 解析）与 TEI（语义补充候选）两个独立页。

- **默认都关闭**：每页各自显式勾选启用、填写自托管地址；明文 HTTP 必须单独勾选同意。配置只在本次
  界面会话有效，不读写设置、没有内置地址；与普通文档 AI 服务无关，不启用 AI 也能使用。
- **先预览再分别确认**：预览在工作线程按主页面当前多选的材料构建计划，完整展示目标、大小、范围与
  原文；预览后还要勾选“已核对，同意发送”才能点“确认并发送”——默认拒绝，什么都不发。任何配置、
  选择或决定变化都收回授权，在途结果按修订号作废，不会“复活”。
- **结果只读**：MinerU 逐份显示页码、提取器、版本、失败原因、部分状态，以及解析 PDF ↔ 同时选中的
  本地文本的双方对照证据；TEI 显示双方原文证据与项目冲突风险。不写入报告或人工决定，关闭即回
  人工复核。所有文件与模型内容都按纯文本渲染。
- 与主页面共用 ``TaskLifecycle``：任务中心看得到每次预览/发送；取消、Esc、关闭走同一入口，关闭时
  等真实 finished，没有残留 worker。大文件读取全部在工作线程。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QCloseEvent, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.core.document_ai import MinerUConfig, TeiConfig
from file_toolbox.core.document_batch.mineru_batch import ParsePlan, label
from file_toolbox.core.document_batch.semantic import SemanticPlan, SemanticResult
from file_toolbox.gui.task_lifecycle import TaskLifecycle, cancellation_observed
from file_toolbox.gui.workers.document_augment_worker import (
    MINERU_TIMEOUT_RANGE,
    TEI_TIMEOUT_RANGE,
    AugmentContext,
    MineruOutcome,
    mineru_detail,
    mineru_plan_job,
    mineru_send_job,
    mineru_short,
    mineru_status,
    mineru_summary,
    outcome_report,
    tei_pair_lines,
    tei_plan_job,
    tei_send_job,
    tei_summary,
)
from file_toolbox.gui.workers.document_batch_worker import DocumentBatchWorker, Job

MINIMUM_SIZE = (600, 400)
"""150% 缩放下 950×640 物理像素约为 633×427 逻辑像素；核心控件须在此尺寸内全部可见。"""

_COLORS = {"success": "#1e7d32", "failed": "#b3261e", "cancelled": "#6b6b6b", "skipped": "#6b6b6b"}
_ADDRESS_TIP = "自托管服务基址，例如 http://127.0.0.1:8000；只在本对话框有效，不保存"
_PLAIN_HTTP = "允许明文 HTTP（仅限本机/内网自托管）"
_CONSENT = "我已核对上方预览列出的目标、大小、范围与原文，同意按预览发送"


def reword(error: ValueError) -> ValueError:
    """把配置校验的内部文案换成用户能照做的提示。"""
    text = str(error)
    if "allow_plain_http" in text or "明文" in text:
        return ValueError(
            "明文 HTTP 会以未加密方式传输内容；请勾选“允许明文 HTTP”或改用 https:// 地址"
        )
    if "timeout_seconds" in text:
        return ValueError("超时秒数超出允许范围")
    return error


class _AdapterPage(QWidget):
    """一个适配器页：显式启用、地址、明文同意与超时；预览、结果与同意都在页内，各自独立授权。"""

    def __init__(
        self,
        name: str,
        *,
        timeout_range: tuple[int, int],
        default_timeout: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.name = name
        self.revision = 0  # 配置、选择或决定一变就推进：在途结果按它作废
        self.authorized = False  # 只有最新一次成功的预览才允许发送
        self.plan: object | None = None
        self.outcome: object | None = None
        grid = QGridLayout(self)
        grid.setColumnStretch(2, 1)
        self.chk_enabled = QCheckBox(f"启用 {name}", self)
        self.chk_enabled.setObjectName(f"chk_enabled_{name.lower()}")
        grid.addWidget(self.chk_enabled, 0, 0)
        address = QLabel("服务地址", self)
        self.edt_endpoint = QLineEdit(self)
        self.edt_endpoint.setObjectName(f"edt_endpoint_{name.lower()}")
        self.edt_endpoint.setPlaceholderText(_ADDRESS_TIP)
        self.edt_endpoint.setToolTip(_ADDRESS_TIP)
        self.edt_endpoint.setClearButtonEnabled(True)
        address.setBuddy(self.edt_endpoint)
        grid.addWidget(address, 0, 1)
        grid.addWidget(self.edt_endpoint, 0, 2, 1, -1)
        self.chk_http = QCheckBox(_PLAIN_HTTP, self)
        self.chk_http.setObjectName(f"chk_http_{name.lower()}")
        grid.addWidget(self.chk_http, 1, 0, 1, 2)
        timeout = QLabel("超时", self)
        self.spn_timeout = QSpinBox(self)
        self.spn_timeout.setObjectName(f"spn_timeout_{name.lower()}")
        self.spn_timeout.setRange(*timeout_range)
        self.spn_timeout.setValue(default_timeout)
        self.spn_timeout.setSuffix(" 秒")
        self.spn_timeout.setMinimumWidth(96)
        timeout.setBuddy(self.spn_timeout)
        tail = QHBoxLayout()
        tail.addWidget(timeout)
        tail.addWidget(self.spn_timeout)
        tail.addStretch(1)
        grid.addLayout(tail, 1, 2)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.preview = QPlainTextEdit(splitter)
        self.preview.setObjectName("preview")
        self.preview.setReadOnly(True)
        self.preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.preview.setPlaceholderText(
            "预览：勾选启用、填写地址后点“预览”，这里完整列出实际发送的目标、大小、范围与原文。"
        )
        splitter.addWidget(self.preview)
        right = QWidget(splitter)
        box = QVBoxLayout(right)
        box.setContentsMargins(0, 0, 0, 0)
        self.items = QListWidget(right)
        self.items.setObjectName("items")
        self.items.setAlternatingRowColors(True)
        self.items.setMinimumHeight(48)
        box.addWidget(self.items, 1)
        self.evidence = QPlainTextEdit(right)
        self.evidence.setObjectName("evidence")
        self.evidence.setReadOnly(True)
        self.evidence.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.evidence.setPlaceholderText("点选上方结果，查看详情与双方证据。")
        box.addWidget(self.evidence, 3)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        grid.addWidget(splitter, 2, 0, 1, -1)
        grid.setRowStretch(2, 1)
        self.chk_consent = QCheckBox(_CONSENT, self)
        self.chk_consent.setObjectName(f"chk_consent_{name.lower()}")
        self.chk_consent.setToolTip("预览后分别确认；不勾选就不会发送任何内容")
        grid.addWidget(self.chk_consent, 3, 0, 1, -1)
        for widget in (self.chk_enabled, self.chk_http):
            widget.toggled.connect(lambda _checked=False: self.settings_changed())
        self.edt_endpoint.textChanged.connect(lambda _text: self.settings_changed())
        self.spn_timeout.valueChanged.connect(lambda _value: self.settings_changed())
        self.items.currentRowChanged.connect(self._view)

    # ------------------------------------------------------------- 状态
    @property
    def consent_given(self) -> bool:
        return self.chk_consent.isChecked()

    def settings_changed(self) -> None:
        """配置只在下一次预览时生效；已有预览的授权立即收回，在途结果按旧配置算也作废。"""
        self.reset()

    def revoke(self) -> None:
        self.revision += 1
        self.authorized = False
        self.plan = None
        self.chk_consent.setChecked(False)

    def reset(self) -> None:
        """主页面绑定已变：预览、同意与结果全部作废（结果只读，不保留）。"""
        self.revoke()
        self.outcome = None
        self.preview.clear()
        self.items.clear()
        self.evidence.clear()

    def refresh_consent(self) -> None:
        self.chk_consent.setChecked(False)

    # ------------------------------------------------------------- 子类接口
    def config(self) -> object:
        raise NotImplementedError

    def plan_job(self, context: AugmentContext, config: object) -> Job:
        raise NotImplementedError

    def send_job(self, context: AugmentContext, plan: object) -> Job:
        raise NotImplementedError

    def show_plan(self, plan: object, context: AugmentContext) -> None:
        raise NotImplementedError

    def show_result(self, value: object) -> str:
        raise NotImplementedError

    def _view(self, row: int) -> None:
        raise NotImplementedError

    def _fill(self, texts: list[tuple[str, str, str]]) -> None:
        """结果列表：状态在长路径前；颜色只是辅助，tooltip 给完整说明（纯文本）。"""
        self.items.clear()
        for text, status, tip in texts:
            row = QListWidgetItem(text)
            row.setForeground(QBrush(QColor(_COLORS.get(status, "#000000"))))
            row.setToolTip(tip)
            self.items.addItem(row)


class MineruPage(_AdapterPage):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "MinerU",
            timeout_range=MINERU_TIMEOUT_RANGE,
            default_timeout=600,
            parent=parent,
        )
        self._context: AugmentContext | None = None

    def config(self) -> MinerUConfig:
        try:
            return MinerUConfig(
                enabled=self.chk_enabled.isChecked(),
                endpoint=self.edt_endpoint.text().strip(),
                allow_plain_http=self.chk_http.isChecked(),
                timeout_seconds=self.spn_timeout.value(),
            )
        except ValueError as error:
            raise reword(error) from None

    def plan_job(self, context: AugmentContext, config: object) -> Job:
        assert isinstance(config, MinerUConfig)
        return mineru_plan_job(context.roots, context.report, context.selection, config)

    def send_job(self, context: AugmentContext, plan: object) -> Job:
        assert isinstance(plan, ParsePlan)
        return mineru_send_job(plan, context.report, context.selection)

    def show_plan(self, plan: object, context: AugmentContext) -> None:
        assert isinstance(plan, ParsePlan)
        self.plan = plan
        self.outcome = None
        self._context = context
        local = [s for s in context.selection if all(item.source != s for item in plan.items)]
        lines = [
            *plan.describe(),
            "",
            (
                f"对照：同时选中的 {len(local)} 份非上传材料只在本地读取用于对照（不上传）："
                + "、".join(label(s) for s in local)
                if local
                else "没有额外的本地对照材料。"
            ),
            "选中多份 PDF 时，解析成功的 PDF 之间也会在本地对照。",
            "确认后：每份原件一次上传请求（串行、不重试）；解析结果作为派生内容只读展示，"
            "不改写本地提取、报告或人工决定，也不会交给 TEI。",
        ]
        self.preview.setPlainText("\n".join(lines))
        self.items.clear()
        self.evidence.clear()
        self.evidence.setPlaceholderText(
            "结果（只读）：发送后点选一份 PDF 查看页码、提取器、失败原因与双方对照证据。"
        )

    def show_result(self, value: object) -> str:
        assert isinstance(value, MineruOutcome)
        self.outcome = value
        self.plan = value.plan
        self._fill(
            [
                (
                    f"[{index}] {mineru_short(one)} {label(one.source)}",
                    one.status,
                    mineru_status(one),
                )
                for index, one in enumerate(value.result.outcomes, 1)
            ]
        )
        if value.result.outcomes:
            self.items.setCurrentRow(0)
        else:
            self.evidence.setPlainText("计划里没有可上传的 PDF；没有任何文件被发送。")
        return mineru_summary(value)

    def _view(self, row: int) -> None:
        if not isinstance(self.outcome, MineruOutcome) or not 0 <= row < len(
            self.outcome.result.outcomes
        ):
            return
        one = self.outcome.result.outcomes[row]
        pairs = [c for c in self.outcome.derived.candidates if one.source in (c.before, c.after)]
        self.evidence.setPlainText(mineru_detail(one, pairs))


class TeiPage(_AdapterPage):
    def __init__(self, parent: QWidget | None = None) -> None:
        self.spn_threshold: QSpinBox | None = None
        super().__init__(
            "TEI",
            timeout_range=TEI_TIMEOUT_RANGE,
            default_timeout=60,
            parent=parent,
        )
        # 阈值放在超时同一行之后：0.85 为经验值，显示为百分比避免浮点输入误差。
        threshold_label = QLabel("相似度阈值", self)
        self.spn_threshold = QSpinBox(self)
        self.spn_threshold.setObjectName("spn_threshold_tei")
        self.spn_threshold.setRange(50, 100)
        self.spn_threshold.setValue(85)
        self.spn_threshold.setSuffix(" %")
        self.spn_threshold.setMinimumWidth(96)
        threshold_label.setBuddy(self.spn_threshold)
        grid = cast(QGridLayout, self.layout())
        grid.addWidget(threshold_label, 1, 3)
        grid.addWidget(self.spn_threshold, 1, 4)
        self.spn_threshold.valueChanged.connect(lambda _value: self.settings_changed())

    def threshold(self) -> float:
        assert self.spn_threshold is not None
        return self.spn_threshold.value() / 100

    def config(self) -> TeiConfig:
        try:
            return TeiConfig(
                enabled=self.chk_enabled.isChecked(),
                endpoint=self.edt_endpoint.text().strip(),
                allow_plain_http=self.chk_http.isChecked(),
                timeout_seconds=self.spn_timeout.value(),
            )
        except ValueError as error:
            raise reword(error) from None

    def plan_job(self, context: AugmentContext, config: object) -> Job:
        assert isinstance(config, TeiConfig)
        return tei_plan_job(
            context.roots, context.report, context.selection, config, self.threshold()
        )

    def send_job(self, context: AugmentContext, plan: object) -> Job:
        assert isinstance(plan, SemanticPlan)
        return tei_send_job(plan)

    def show_plan(self, plan: object, context: AugmentContext) -> None:
        assert isinstance(plan, SemanticPlan)
        self.plan = plan
        self.outcome = None
        self.preview.setPlainText(
            "\n".join(
                [
                    *plan.describe(),
                    "",
                    "确认后：按预览分组串行向量化（不重试），相似度只在本地计算；"
                    "语义相似只说明“疑似关联”，不能判重，不改写本地结果或人工决定。",
                ]
            )
        )
        self.items.clear()
        self.evidence.clear()
        self.evidence.setPlaceholderText(
            "结果（只读）：发送后点选一对查看双方原文证据与项目冲突风险。"
        )

    def show_result(self, value: object) -> str:
        assert isinstance(value, SemanticResult)
        self.outcome = value
        self._fill(
            [
                (
                    f"[{index}] {one.score:.2f} {label(one.before)} ↔ {label(one.after)}",
                    "success" if not one.project_conflict else "failed",
                    one.risk,
                )
                for index, one in enumerate(value.candidates, 1)
            ]
        )
        if value.candidates:
            self.items.setCurrentRow(0)
        else:
            self.evidence.setPlainText("没有达到阈值的候选对；本地结果与人工决定未变化。")
        return tei_summary(value)

    def _view(self, row: int) -> None:
        if not isinstance(self.outcome, SemanticResult) or not 0 <= row < len(
            self.outcome.candidates
        ):
            return
        self.evidence.setPlainText("\n".join(tei_pair_lines(self.outcome.candidates[row])))


@dataclass
class _Pending:
    """在途任务：所属页、启动时的页修订号、类型；结果到达后填入，结束时按修订号判过期。"""

    page: _AdapterPage
    revision: int
    kind: str  # "plan" | "send"
    value: object = None
    cancelled: bool = False  # worker 真实到达过取消检查点（结果仍可能包含已完成项）


class DocumentAugmentDialog(QDialog):
    """两个独立页（MinerU / TEI）：各自默认关闭、各自预览与确认；结果只读。"""

    busy_changed = Signal()  # 与主页面共用任务句柄：启动/结束时让主页面重新同步按钮锁

    def __init__(
        self,
        parent: QWidget | None = None,
        lifecycle: TaskLifecycle | None = None,
        *,
        title: str = "本地增强候选（MinerU / TEI）",
    ) -> None:
        super().__init__(parent)
        self._task = lifecycle if lifecycle is not None else TaskLifecycle(self)
        self._worker: DocumentBatchWorker | None = None
        self._close_pending = False
        self._context: AugmentContext | None = None
        self._context_stale = False  # 主页面已作废这次绑定：需回主页面重新打开
        self._pending: _Pending | None = None
        self.setWindowTitle(title)
        self.setMinimumSize(*MINIMUM_SIZE)
        self.resize(950, 640)
        self._build()

    # ------------------------------------------------------------------ 布局
    def _build(self) -> None:
        root = QVBoxLayout(self)
        self.heading = QLabel(self)
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setWordWrap(True)
        root.addWidget(self.heading)
        self.tabs = QTabWidget(self)
        self.tabs.setUsesScrollButtons(False)
        self.mineru = MineruPage(self.tabs)
        self.tei = TeiPage(self.tabs)
        self.tabs.addTab(self.mineru, "MinerU · 扫描 PDF 解析")
        self.tabs.addTab(self.tei, "TEI · 语义补充候选")
        root.addWidget(self.tabs, 1)
        status_row = QHBoxLayout()
        self.status = QLabel("尚未开始", self)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        status_row.addWidget(self.status, 1)
        self.progress = QProgressBar(self)
        self.progress.setFixedWidth(120)
        self.progress.hide()
        status_row.addWidget(self.progress, 0)
        root.addLayout(status_row)
        actions = QHBoxLayout()
        self.btn_prepare = QPushButton("预览", self)
        self.btn_prepare.setObjectName("btn_prepare")
        self.btn_send = QPushButton("确认并发送", self)
        self.btn_send.setObjectName("btn_send")
        self.btn_send.setAutoDefault(False)
        self.btn_cancel = QPushButton("取消任务", self)
        self.btn_cancel.setObjectName("btn_cancel")
        self.btn_close = QPushButton("关闭", self)
        self.btn_close.setObjectName("btn_close")
        for button in (self.btn_prepare, self.btn_send, self.btn_cancel, self.btn_close):
            actions.addWidget(button)
        actions.addStretch(1)
        root.addLayout(actions)
        self.btn_prepare.clicked.connect(self.prepare)
        self.btn_send.clicked.connect(self._send)
        self.btn_cancel.clicked.connect(self._cancel)
        self.btn_close.clicked.connect(self.close)
        self.finished.connect(self._clear_session)
        for page in (self.mineru, self.tei):
            page.chk_consent.toggled.connect(lambda _checked=False: self._sync())
        self.tabs.currentChanged.connect(lambda _index: self._sync())
        self._sync()

    # ------------------------------------------------------------------ 绑定
    def _clear_session(self) -> None:
        for page in (self.mineru, self.tei):
            page.reset()
        self._sync()

    def _page(self) -> _AdapterPage:
        return cast(_AdapterPage, self.tabs.currentWidget())

    def set_context(self, context: AugmentContext) -> None:
        """主页面重新绑定输入（所选文件、扫描版本、决定）：两页的预览授权收回、在途结果过期。"""
        self._context = context
        self._context_stale = False
        for page in (self.mineru, self.tei):
            page.reset()
        self.heading.setText(
            f"本地增强候选：已绑定 {len(context.selection)} 份材料；两页各自默认关闭，"
            "需分别启用、预览并确认。结果只读，关闭后回主页面人工复核。"
        )
        if not self._task.busy:
            self.status.setText("已绑定所选材料：勾选启用并填写自托管地址后点“预览”。")
        self._sync()

    def invalidate(self, reason: str) -> None:
        """主页面的输入、决定或选择已变：收回授权、在途结果过期；旧上下文不能再重建预览。"""
        self._context_stale = True
        if self._worker is not None:
            self._task.cancel()
        for page in (self.mineru, self.tei):
            page.reset()
        if self._worker is None:
            self.status.setText(f"{reason}；预览与同意已收回，请回主页面重新打开“本地增强…”。")
        self._sync()

    def _context_stale_reason(self) -> str | None:
        """预览/发送前在主线程核对主页面绑定：选择、决定或输入已变就当场作废并说明原因。"""
        if self._context_stale:
            return "输入、决定或所选材料已变更"
        if self._context is None:
            return None
        reason = self._context.stale_reason()
        if reason is not None:
            self.invalidate(reason)
        return reason

    # ------------------------------------------------------------------ 任务
    def prepare(self) -> None:
        """在工作线程为当前页构建预览；不会发送任何内容。"""
        page = self._page()
        if self._task.busy:
            self.status.setText("任务尚未结束：完成后再预览。")
            return
        if self._context is None:
            self.status.setText("尚未绑定材料：请从主页面多选文件后打开。")
            return
        if self._context_stale or self._context_stale_reason() is not None:
            self.status.setText("输入、决定或所选材料已变更：请回主页面重新打开“本地增强…”。")
            return
        if not page.chk_enabled.isChecked():
            page.revoke()
            self.status.setText(f"{page.name} 未启用：勾选启用并填写自托管地址后再预览。")
            self._sync()
            return
        try:
            config = page.config()
        except ValueError as error:
            page.revoke()
            self.status.setText(f"{page.name} 未预览：{error}")
            self._sync()
            return
        page.revoke()
        self._sync()
        job = page.plan_job(self._context, config)
        self._start(page, f"准备 {page.name} 预览", job, page.revision, "plan")

    def _start(
        self, page: _AdapterPage, operation: str, job: Job, revision: int, kind: str
    ) -> None:
        if self._task.busy:
            self.status.setText("主页面的其他任务尚未结束：完成后再预览或发送。")
            return
        worker = DocumentBatchWorker(job, self)
        worker.progress.connect(self._on_progress)
        worker.finished_ok.connect(self._on_ok)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_finished)
        self._pending = _Pending(page, revision, kind)
        self._worker = worker
        self._task.track(worker, operation)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.setText(operation)
        self._sync()
        self.busy_changed.emit()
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
            self._pending.value = ValueError(message)

    def _on_ok(self, value: object) -> None:
        pending = self._pending
        if pending is None:
            return
        pending.value = value
        pending.cancelled = cancellation_observed(self.sender())
        summary, flags = outcome_report(pending.kind, value)
        if pending.cancelled and value is not None:
            flags = {**flags, "cancelled": True}  # 已完成项保留展示，但任务按取消记
        self._task.report_result(self.sender(), summary, **flags)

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
        elif pending is None or pending.revision != pending.page.revision:
            if pending is not None:
                pending.page.authorized = False  # 过期结果不得再授权
            self.status.setText(
                "输入或配置已变更，已忽略过期的结果；旧的发送已停用，"
                + ("请回主页面重新打开“本地增强…”。" if self._context_stale else "请重新预览。")
            )
        else:
            page, kind, value = pending.page, pending.kind, pending.value
            if isinstance(value, BaseException):
                page.authorized = False
                self.status.setText(f"{page.name} 失败：{value}。")
            elif value is None:
                page.authorized = False
                self.status.setText(
                    "已取消准备预览；不会发送任何内容。"
                    if kind == "plan"
                    else "已取消；没有重试，没有结果可展示。"
                )
            elif kind == "plan":
                assert self._context is not None
                page.show_plan(value, self._context)
                page.authorized = (
                    bool(value.items)
                    if isinstance(value, ParsePlan)
                    else isinstance(value, SemanticPlan) and len(value.texts) >= 2
                )
                self.status.setText(
                    f"{page.name} 预览已就绪：核对上方目标、大小、范围与原文后，"
                    "勾选同意才会启用“确认并发送”。"
                    if page.authorized
                    else "没有可上传的 PDF。"
                    if isinstance(value, ParsePlan)
                    else "至少需要两份含可用文本的材料才能比较，未发送。"
                )
            else:
                page.authorized = not pending.cancelled and not (
                    isinstance(value, MineruOutcome) and value.comparison_error
                )
                page.refresh_consent()
                summary = page.show_result(value)
                if pending.cancelled:
                    summary += "；已取消，保留已完成的解析结果，再次发送前请重新预览"
                self.status.setText(f"{summary}；结果只读，不改写本地结果或人工决定。")
        self._sync()
        self.busy_changed.emit()
        if closing:
            self.close()

    # ------------------------------------------------------------------ 发送
    def _cancel(self) -> None:
        if self._worker is not None:
            self._task.cancel()

    def host_busy_changed(self) -> None:
        self._sync()

    def _sync(self) -> None:
        busy = self._task.busy
        own = self._worker is not None
        page = self._page()
        self.tabs.setEnabled(not busy)
        self.btn_prepare.setEnabled(
            not busy and self._context is not None and not self._context_stale
        )
        self.btn_send.setEnabled(
            not busy and page.authorized and page.plan is not None and page.consent_given
        )
        self.btn_cancel.setVisible(own)
        self.btn_cancel.setEnabled(own and not self._task.closing)
        self.btn_send.setText(f"确认并发送 {page.name}" if page.authorized else "确认并发送")

    def _send(self) -> None:
        page = self._page()
        if self._task.busy or not page.authorized or page.plan is None or not page.consent_given:
            return
        if self._context_stale_reason() is not None or self._context is None:
            return
        page.revision += 1  # 在途结果按新修订号；期间配置、选择或决定一变即作废
        page.refresh_consent()  # 再次发送需再次同意
        try:
            job = page.send_job(self._context, page.plan)
        except (ValueError, TypeError) as error:
            page.authorized = False
            self.status.setText(f"无法发送：{error}；请重新预览。")
            self._sync()
            return
        count = (
            len(page.plan.items)
            if isinstance(page.plan, ParsePlan)
            else len(cast(SemanticPlan, page.plan).texts)
        )
        self._start(page, f"{page.name} 发送（{count} 项）", job, page.revision, "send")

    def reject(self) -> None:
        """Esc：有自己的 worker 在跑时只请求取消，不关闭；空闲时才关闭。"""
        if self._worker is not None:
            self._task.cancel()
            self.status.setText("正在取消任务；完成后再按 Esc 关闭。")
            return
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        """自己的任务在跑时先协作取消，等真实 finished 后再关闭；主窗口关闭走同一句柄。"""
        if self._worker is not None:
            self._close_pending = True
            self._task.cancel()
            self.status.setText("正在取消任务，完成后关闭…")
            event.ignore()
            return
        super().closeEvent(event)


__all__ = ["MINIMUM_SIZE", "DocumentAugmentDialog", "MineruPage", "TeiPage"]
