"""#193 独立关系复核对话框（手写 PySide6，不接入现有页面、不改决定存储）。

只处理调用方显式给出的一对 A → B 候选：逐项展示 #188 的本地差异（方向固定、带位置与上下文），
模型解释只作补充；采纳、改判、拆组、保留全部都必须经用户确认后以 ``action_decided`` 返回给主页面，
对话框本身不改任何分组或文件选择。输入或人工决定变化后，迟到的模型结果一律丢弃。
发送前先在“发送预览”页展示完整请求，由用户再次点击“确认发送”才真正发出（不用模态框遮挡预览）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.core.document_ai import (
    AnalysisPreview,
    CredentialResolver,
    DocumentAIError,
    NotEnabled,
    ServiceConfig,
    environment_credential,
)
from file_toolbox.core.document_batch import Comparison
from file_toolbox.core.document_batch.relations import (
    LocalChange,
    RelationError,
    RelationRequest,
    build_relation_request,
    comparison_facts,
    local_changes,
    prepare_relation,
)
from file_toolbox.core.document_batch.relations_result import ModelChange, RelationResult, analyze
from file_toolbox.core.document_batch.relations_schema import (
    ASPECT_LABELS,
    CONFIDENCE_LABELS,
    RELATION_LABELS,
    RELATIONS,
    SIDES,
)

_logger = logging.getLogger(__name__)
_ACTION_LABELS = {"adopt": "采纳建议", "rejudge": "改判", "split": "拆组", "keep_all": "保留全部"}
_STATUS_LABELS = {
    "verified": "原文变化项已核对",
    "model_only": "证据可定位，说明待核对",
    "to_verify": "待核实",
}
_COLUMNS = ("方面", "A 原文", "→", "B 原文", "模型说明", "状态")
_SIDE_NAMES = {"A": "A（before）", "B": "B（after）"}
_PREVIEW_EVIDENCE_SHOWN = 80
_PLAIN = Qt.TextFormat.PlainText


@dataclass(frozen=True)
class RelationAction:
    """用户确认后的动作；主页面负责据此应用（只记录关系或拆组/保留），对话框不执行。"""

    kind: Literal["adopt", "rejudge", "split", "keep_all"]
    relation: str | None
    summary: str


class RelationWorker(QThread):
    """后台执行一次关系分析；信号携带启动时的 token，协作取消沿用 #191 的 cancel 回调。"""

    cancellation_requested = Signal(int)
    finished_ok = Signal(int, object)  # token, RelationResult
    failed = Signal(int, str, str)  # token, code, message

    def __init__(
        self,
        config: ServiceConfig,
        request: RelationRequest,
        preview: AnalysisPreview,
        resolver: CredentialResolver,
        guard: Callable[[], str | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._request = request
        self._preview = preview
        self._resolver = resolver
        self._guard = guard  # 发送前与返回后重新核对 A、B 物理指纹
        self._cancel = threading.Event()
        self.cancellation_observed = False
        self.token = 0  # 启动时的输入版本：迟到的结果据此丢弃
        self.revision = 0  # 启动时的人工决定版本

    def cancel(self) -> None:
        self._cancel.set()
        self.cancellation_requested.emit(self.token)

    def _cancel_check(self) -> bool:
        self.cancellation_observed = self._cancel.is_set()
        return self._cancel.is_set()

    def run(self) -> None:  # noqa: D401 (QThread 命名)
        try:
            if self._guard is not None and (message := self._guard()) is not None:
                # 输入已变：不发请求、不花配额。
                self.failed.emit(self.token, "input_changed", message)
                return
            result = analyze(
                self._config,
                self._request,
                self._preview,
                cancel=self._cancel_check,
                credential_resolver=self._resolver,
            )
            if self._guard is not None and (message := self._guard()) is not None:
                # 返回后发现文件已变：结果不可信，整份丢弃。
                self.failed.emit(self.token, "input_changed", f"{message} 本次模型结果不可采纳。")
                return
            self.finished_ok.emit(self.token, result)
        except DocumentAIError as error:
            self.failed.emit(self.token, error.code, error.message)
        except Exception:  # noqa: BLE001 - 任意异常转 failed 信号
            _logger.exception("关系分析 worker 异常")
            self.failed.emit(self.token, "error", "关系分析失败")


def _name(source: object) -> str:
    ref = getattr(source, "source", source)  # InputVersion → SourceRef
    root_id = getattr(ref, "root_id", "")
    relative = getattr(ref, "relative_path", "")
    return f"{root_id}:{relative}" if relative != "." else str(root_id or ref)


def _position(position: object) -> str:
    if position is None:
        return "无位置"
    return f"{getattr(position, 'location', '')} 偏移 {getattr(position, 'offset', '')}"


def _slice_text(which: str, change: LocalChange) -> str:
    slice_ = change.before if which == "A" else change.after
    original = slice_.text or "（插入/删除锚点：该侧无原文）"
    lines = [
        f"{_SIDE_NAMES[which]} · 位置 {_position(slice_.start)} → {_position(slice_.end)} · {change.method}",
        f"前文：{slice_.context_before or '—'}",
        f"原文：{original}",
        f"后文：{slice_.context_after or '—'}",
    ]
    if slice_.highlights:
        lines.append("高亮：" + "、".join(dict.fromkeys(h.category for h in slice_.highlights)))
    if slice_.excerpt_truncated:
        lines.append("（原文超长，此处为截断片段；请回原文核对）")
    return "\n".join(lines)


def _plain(label: QLabel, text: str = "") -> None:
    """所有外部/模型文本一律按纯文本渲染。"""
    label.setTextFormat(_PLAIN)
    label.setText(text)


class RelationDialog(QDialog):
    """一对 A → B 候选的关系复核；所有动作都需用户确认后交由主页面执行。"""

    action_decided = Signal(object)  # RelationAction
    jump_requested = Signal(int, str)  # 片段序号, "A"/"B"：主页面可跳回其原始差异视图
    analyzed = Signal(object)  # RelationResult，供主页面/任务中心观察
    swap_requested = Signal()  # 用户要求交换 A/B：主页面重新按 B → A 比较
    analysis_started = Signal(object)  # RelationWorker：登记成功后、start 之前发射
    analysis_failed = Signal(str)
    analysis_cancelled = Signal(object)  # RelationWorker：宿主按取消口径上报任务中心

    def __init__(
        self,
        comparison: Comparison | None,
        config: ServiceConfig,
        *,
        extra_facts: Iterable[str] = (),
        credential_resolver: CredentialResolver | None = None,
        service_provider: Callable[[], ServiceConfig] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("文档关系复核")
        self.setObjectName("document_batch_relations_dialog")
        self.setMinimumSize(360, 320)
        self._config = config
        self._resolver = credential_resolver or environment_credential
        self._service_provider = service_provider  # 每次发送前重新读取：设置里禁用后不得再发请求
        self._extra_facts = tuple(extra_facts)
        self._comparison: Comparison | None = None
        self._input_key: tuple[object, ...] | None = None
        self._request: RelationRequest | None = None
        self._pending: tuple[RelationRequest, AnalysisPreview, Comparison] | None = None
        self._result: RelationResult | None = None
        self._stale = False
        self._token = 0
        self._decision_revision = 0
        self._worker: RelationWorker | None = None
        self._closing = False
        self._host_busy = False  # 主页面正忙（按需比较/导出等）：对话框不得启动分析、交换或应用动作
        self._input_guard: Callable[[], str | None] | None = None  # A、B 文件状态快照复核
        self._cancel_tracked: Callable[[RelationWorker], bool] | None = None
        self._tracker: Callable[[RelationWorker], bool] | None = None  # 宿主登记线程（先于 start）
        self._local: tuple[LocalChange, ...] = ()
        self._build_ui()
        self.set_comparison(comparison, initial=True)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._on_app_quit)  # 关闭应用时不遗留 worker

    # ------------------------------------------------------------- 对外接口
    @property
    def worker(self) -> QThread | None:
        return self._worker

    @property
    def comparison(self) -> Comparison | None:
        """当前实际展示并已本地复核的这一对；动作与跳转都绑定到它。"""
        return self._comparison

    @property
    def model_result(self) -> RelationResult | None:
        return self._result

    def _refresh_service(self) -> None:
        """发送前重新读取服务配置：已禁用或已变化时丢弃待发送预览，不会沿旧配置发送。"""
        if self._service_provider is None:
            return
        config = self._service_provider()
        if config != self._config:
            self.set_config(config)

    def set_host_busy(self, busy: bool) -> None:
        """主页面忙闲变化：忙时锁定所有会改动决定或发起请求的按钮。"""
        self._host_busy = busy
        self._sync_actions()

    def set_input_guard(self, guard: Callable[[], str | None] | None) -> None:
        """绑定当前展示这一对的文件状态快照复核：发送前、返回后与采纳前都会调用（只 lstat）。"""
        self._input_guard = guard

    def set_tracker(
        self,
        tracker: Callable[[RelationWorker], bool] | None,
        cancel: Callable[[RelationWorker], bool] | None = None,
    ) -> None:
        """宿主登记线程：返回 False 表示宿主正忙，对话框不启动该线程。"""
        self._tracker = tracker
        self._cancel_tracked = cancel

    def set_extra_facts(self, facts: Iterable[str]) -> None:
        """确定性事实（文件名提示、人工组状态）：随下一次比较一起进入本地事实与请求。"""
        self._extra_facts = tuple(facts)
        self._render_local()

    @property
    def busy(self) -> bool:
        return self._worker is not None or self._closing

    @property
    def close_pending(self) -> bool:
        return self._closing

    def handoff_block_reason(self) -> str | None:
        return "关系分析正在进行，请等待或取消。" if self.busy else None

    def set_config(self, config: ServiceConfig) -> None:
        self._config = config
        self._clear_pending("服务配置已变化：请重新开始分析。")
        self._sync_actions()

    def set_decision_revision(self, revision: int) -> None:
        """人工决定变化：已显示的模型建议不再可采纳，在途结果到达时丢弃。"""
        if revision != self._decision_revision:
            self._clear_pending("人工决定已变化，请重新预览发送范围。")
        self._decision_revision = revision
        if self._result is not None:
            self._stale = True
            self._render_result()
            self._set_status("人工决定已变化：模型建议可能过时，请重新分析或直接改判。")
        self._sync_actions()

    def set_comparison(self, comparison: Comparison | None, *, initial: bool = False) -> None:
        """输入变化：取消在途分析、丢弃模型结果与待确认预览，重建本地逐项差异。"""
        self._cancel_worker()
        self._comparison = comparison
        self._request = self._result = None
        self._pending = None
        self.txt_preview.clear()
        self._stale = False
        self._render_local()
        self._render_result()
        if not initial:
            self._set_status("输入已变化：本地差异已重建，模型建议与待发送预览已丢弃。")
        self._sync_actions()

    def start_analysis(self) -> bool:
        """第一次调用：构造并展示发送预览，不发请求；第二次调用：按预览发送。"""
        if self.busy or self._host_busy:
            return False
        self._refresh_service()
        if self._pending is None:
            self._clear_pending()
            if self._comparison is None:
                self._set_status("未选择候选对，无法分析。")
                return False
            if not self._config.enabled:
                self._set_status("文档 AI 未启用：请在设置页启用并配置后再分析；本地差异不受影响。")
                return False
            try:
                request, preview = prepare_relation(
                    self._config, self._comparison, extra_facts=self._extra_facts
                )
            except (RelationError, ValueError) as error:
                self._set_status(f"无法构造分析请求：{error}")
                return False
            self._request = request
            self._pending = (request, preview, self._comparison)
            self._render_preview(request, preview)
            self.tabs.setCurrentWidget(self.page_preview)
            self._set_status(
                "请先查看“发送预览”中的完整请求与范围，再点击“确认发送”；此时尚未发送。"
            )
            self._sync_actions()
            return False
        request, preview, comparison = self._pending
        self._pending = None
        if comparison is not self._comparison:
            self._set_status("输入已变化：旧预览作废，请重新开始分析。")
            self._sync_actions()
            return False
        self._token += 1
        worker = RelationWorker(
            self._config, request, preview, self._resolver, self._input_guard, self
        )
        worker.token = self._token
        worker.revision = self._decision_revision
        if self._tracker is not None and not self._tracker(worker):
            # 宿主正忙（按需比较、导出等）：不启动。线程从未 start，无需取消或等待；预览仍有效。
            worker.deleteLater()
            self._pending = (request, preview, comparison)
            self._set_status("主页面正在执行其他任务，请稍后再确认发送；尚未发送。")
            self._sync_actions()
            return False
        self._worker = worker
        worker.finished_ok.connect(self._on_result)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_finished)
        worker.finished.connect(worker.deleteLater)
        self._result = None
        self._stale = False
        self._render_result()
        self.tabs.setCurrentWidget(self.page_model)
        self._set_status("正在分析；可随时取消，取消不会改变原分组与文件选择。")
        self._sync_actions()
        self.analysis_started.emit(worker)  # 宿主先登记（TaskLifecycle：track 严格先于 start）
        worker.start()
        return True

    def adopt_result(self, result: RelationResult) -> bool:
        """载入批量对话框已拿到的这一对的结果（不发送）。

        ``request.key`` 只认方向与片段 ID，不含事实、证据正文与配置；所以这里按当前候选对、当前
        服务与当前人工决定重建请求，逐项核对比较对象、实际发送范围与事实，任一不同即丢弃。"""
        if self.busy or self._host_busy or self._comparison is None:
            self._set_status("对话框正忙或未绑定候选对，未载入批量结果。")
            return False
        self._refresh_service()
        if not self._config.enabled:
            self._set_status("文档 AI 未启用：未载入批量结果；本地差异不受影响。")
            return False
        if self._input_guard is not None and (changed := self._input_guard()) is not None:
            self._set_status(f"输入已变化：{changed}（批量结果未载入）")
            return False
        try:
            request, _preview = prepare_relation(
                self._config, self._comparison, extra_facts=self._extra_facts
            )
        except (NotEnabled, RelationError, ValueError) as error:
            self._set_status(f"无法核对批量结果：{error}")
            return False
        sent = result.request
        same_pair = sent.comparison is self._comparison or sent.comparison == self._comparison
        if (
            not same_pair
            or sent.scope != request.scope
            or sent.facts != request.facts
            or sent.local_changes != request.local_changes
        ):
            self._set_status(
                "批量结果与当前候选对的输入、服务配置或人工决定不一致，已丢弃；请重新请求。"
            )
            return False
        self._clear_pending()
        self._token += 1
        self._request = request
        self._input_key = request.key
        self._result = result
        self._stale = False
        self._render_result()
        self.tabs.setCurrentWidget(self.page_model)
        self._set_status(
            "已载入批量建议的结果：请对照原文核对后记录人工判断；未确认前不改任何分组。"
        )
        self.analyzed.emit(result)
        self._sync_actions()
        return True

    def _on_swap(self) -> None:
        if self.busy:
            return
        self._clear_pending()
        self._set_status("正在交换 A/B：主页面将按 B → A 重新比较。")
        self.swap_requested.emit()

    def _request_cancel(self, worker: RelationWorker) -> None:
        if self._cancel_tracked is not None:
            self._cancel_tracked(worker)
        else:
            worker.cancel()
            self.mark_cancelling(worker.token)

    def mark_cancelling(self, token: int) -> None:
        # 宿主的页面、任务中心和退出路径都可直接取消同一线程。
        if self._worker is None or token != self._token:
            return
        self._token += 1
        self._set_status("正在取消分析；原分组与文件选择不变。")
        self._sync_actions()

    def cancel_analysis(self) -> None:
        self._clear_pending()
        if self._worker is not None:
            self._request_cancel(self._worker)

    def reject_suggestion(self) -> None:
        """拒绝模型建议：只清模型解释，不改任何分组或选择。"""
        self.cancel_analysis()
        self._result = None
        self._stale = False
        self._render_result()
        self._set_status("已拒绝模型建议；原分组与文件选择不变，本地差异仍完整显示。")
        self._sync_actions()

    def reject(self) -> None:  # Esc：与关闭同样处理（运行中先取消再关闭）
        self.close()

    # ------------------------------------------------------------- 界面构建
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self.lbl_pair = QLabel()
        self.lbl_pair.setWordWrap(True)
        self.lbl_pair.setMaximumHeight(64)
        self.lbl_pair.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_pair)
        self.txt_facts = QTextEdit()
        self.txt_facts.setReadOnly(True)
        self.txt_facts.setMaximumHeight(72)
        self.txt_facts.setObjectName("relation_facts")
        layout.addWidget(self.txt_facts)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.page_local = self._build_local_tab()
        self.page_model = self._build_model_tab()
        self.page_preview = self._build_preview_tab()
        self.tabs.addTab(self.page_local, "逐项差异（本地）")
        self.tabs.addTab(self.page_model, "关系建议")
        self.tabs.addTab(self.page_preview, "发送预览")

        self.lbl_status = QLabel()
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setMaximumHeight(64)
        self.lbl_status.setObjectName("relation_status")
        layout.addWidget(self.lbl_status)

        buttons = QGridLayout()
        self.btn_start = QPushButton("开始分析")
        self.btn_start.clicked.connect(self._on_start_clicked)
        self.btn_cancel = QPushButton("取消分析")
        self.btn_cancel.clicked.connect(self.cancel_analysis)
        self.btn_reject = QPushButton("拒绝建议")
        self.btn_reject.clicked.connect(self.reject_suggestion)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.close)
        self.btn_swap = QPushButton("交换 A/B")
        self.btn_swap.setObjectName("btn_relation_swap")
        self.btn_swap.setToolTip("交换后 A=原 B、B=原 A，重新比较；方向始终显示在上方")
        self.btn_swap.clicked.connect(self._on_swap)
        for index, button in enumerate(
            (self.btn_start, self.btn_cancel, self.btn_reject, self.btn_swap, self.btn_close)
        ):
            buttons.addWidget(button, index // 3, index % 3)
        layout.addLayout(buttons)

    def _build_local_tab(self) -> QWidget:
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(4, 4, 4, 4)
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setObjectName("relation_local_table")
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.itemSelectionChanged.connect(self._on_row_selected)
        box.addWidget(self.table, 3)
        detail = QHBoxLayout()
        self.txt_a = QTextEdit()
        self.txt_a.setReadOnly(True)
        self.txt_a.setObjectName("relation_detail_a")
        self.txt_b = QTextEdit()
        self.txt_b.setReadOnly(True)
        self.txt_b.setObjectName("relation_detail_b")
        detail.addWidget(self.txt_a, 1)
        detail.addWidget(self.txt_b, 1)
        box.addLayout(detail, 2)
        jump = QHBoxLayout()
        self.btn_jump_a = QPushButton("跳回 A 原始差异")
        self.btn_jump_a.clicked.connect(self._jump_a)
        self.btn_jump_b = QPushButton("跳回 B 原始差异")
        self.btn_jump_b.clicked.connect(self._jump_b)
        jump.addWidget(self.btn_jump_a)
        jump.addWidget(self.btn_jump_b)
        jump.addStretch(1)
        box.addLayout(jump)
        return page

    def _build_model_tab(self) -> QWidget:
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(4, 4, 4, 4)
        self.lbl_relation = QLabel()
        self.lbl_relation.setWordWrap(True)
        self.lbl_relation.setMaximumHeight(48)
        self.lbl_relation.setObjectName("relation_summary")
        box.addWidget(self.lbl_relation)
        self.lst_changes = QListWidget()
        self.lst_changes.setObjectName("relation_changes")
        self.lst_changes.setToolTip("双击或按回车查看对应的本地原文")
        self.lst_changes.itemActivated.connect(self._locate_change)
        box.addWidget(self.lst_changes, 2)
        self.lst_verify = QListWidget()
        self.lst_verify.setObjectName("relation_verify")
        box.addWidget(self.lst_verify, 1)
        self.txt_support = QTextEdit()
        self.txt_support.setReadOnly(True)
        self.txt_support.setMaximumHeight(120)
        self.txt_support.setObjectName("relation_support")
        box.addWidget(self.txt_support)

        rejudge = QGridLayout()
        rejudge.addWidget(QLabel("改判为"), 0, 0)
        self.cmb_relation = QComboBox()
        self.cmb_relation.addItem("— 请选择 —", None)
        for relation in RELATIONS:
            self.cmb_relation.addItem(RELATION_LABELS[relation], relation)
        rejudge.addWidget(self.cmb_relation, 0, 1)
        box.addLayout(rejudge)

        actions = QGridLayout()
        self.btn_adopt = QPushButton("采纳建议")
        self.btn_adopt.clicked.connect(self._on_adopt)
        self.btn_rejudge = QPushButton("确认改判")
        self.btn_rejudge.clicked.connect(self._on_rejudge)
        self.btn_split = QPushButton("拆组")
        self.btn_split.clicked.connect(self._on_split)
        self.btn_keep_all = QPushButton("保留全部")
        self.btn_keep_all.clicked.connect(self._on_keep_all)
        for index, button in enumerate(
            (self.btn_adopt, self.btn_rejudge, self.btn_split, self.btn_keep_all)
        ):
            actions.addWidget(button, index // 2, index % 2)
        box.addLayout(actions)
        return page

    def _build_preview_tab(self) -> QWidget:
        page = QWidget()
        box = QVBoxLayout(page)
        self.txt_preview = QTextEdit()
        self.txt_preview.setReadOnly(True)
        self.txt_preview.setObjectName("relation_preview")
        box.addWidget(self.txt_preview)
        hint = QLabel("预览为完整发送内容；确认前不会发送。配置或输入变化后需重新开始。")
        _plain(hint, hint.text())
        hint.setWordWrap(True)
        box.addWidget(hint)
        return page

    # ------------------------------------------------------------- 渲染
    def _render_local(self) -> None:
        comparison = self._comparison
        self.table.setRowCount(0)
        self.txt_a.clear()
        self.txt_b.clear()
        self._local = ()
        self._input_key = None
        if comparison is None:
            _plain(self.lbl_pair, "未选择候选对。")
            self.txt_facts.clear()
            return
        _plain(
            self.lbl_pair,
            f"A → B：{_name(comparison.before)} → {_name(comparison.after)}\n"
            "方向由用户指定，不代表新旧；A=before，B=after。",
        )
        warnings: tuple[str, ...]
        try:
            request = build_relation_request(comparison, extra_facts=self._extra_facts)
            changes, facts, warnings = request.local_changes, request.facts, request.warnings
            self._request = request  # 仅用于展示；真正发送前会重新构造并展示预览
            self._input_key = request.key
        except (RelationError, ValueError):
            changes = local_changes(comparison)
            facts = comparison_facts(comparison)
            warnings = ("请求构造失败：以下仅为本地差异，不能发送给模型。",)
        self._local = changes
        by_fragment: dict[int, list[ModelChange]] = {}
        if self._result:
            for note in self._result.changes:
                if note.fragment is not None:
                    by_fragment.setdefault(note.fragment, []).append(note)
        for row, change in enumerate(changes):
            summaries = by_fragment.get(change.index, [])
            cells = (
                "、".join(ASPECT_LABELS.get(a, a) for a in change.aspects),
                change.before.text or "（锚点）",
                "→",
                change.after.text or "（锚点）",
                "；".join(f"{s.note}（{_STATUS_LABELS[s.status]}）" for s in summaries)
                if summaries
                else "（模型未解释）",
                "、".join(dict.fromkeys(_STATUS_LABELS[s.status] for s in summaries)) or "—",
            )
            self.table.insertRow(row)
            self.table.setVerticalHeaderItem(
                row, QTableWidgetItem(str(change.index))
            )  # 序号只显示一次
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column in (1, 3):
                    item.setToolTip(_slice_text("A" if column == 1 else "B", change))
                self.table.setItem(row, column, item)
        parts = [*facts, *warnings]
        if changes:
            parts.append(f"共 {len(changes)} 个片段，全部逐项列出（不受界面条数限制）。")
        else:
            parts.append("没有差异片段；判断依据见上方事实。")
        self.txt_facts.setPlainText("\n".join(parts))
        if changes:
            self.table.selectRow(0)  # 默认选中第一条：直接显示两侧上下文与位置

    def _selected(self) -> LocalChange | None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return self._local[rows[0].row()] if rows and self._local else None

    def _on_row_selected(self) -> None:
        change = self._selected()
        self.txt_a.setPlainText(_slice_text("A", change) if change else "")
        self.txt_b.setPlainText(_slice_text("B", change) if change else "")
        self.btn_jump_a.setEnabled(change is not None)
        self.btn_jump_b.setEnabled(change is not None)

    def _jump(self, side: str) -> None:
        change = self._selected()
        if change is not None:
            self.jump_requested.emit(change.index, side)

    def _jump_a(self) -> None:
        self._jump("A")

    def _jump_b(self) -> None:
        self._jump("B")

    def _locate_change(self) -> None:
        row = self.lst_changes.currentRow()
        if self._result is None or row < 0:
            return
        fragment = self._result.changes[row].fragment
        for index, change in enumerate(self._local):
            if change.index == fragment:
                self.tabs.setCurrentWidget(self.page_local)
                self.table.selectRow(index)
                return
        self._set_status("这条说明没有可定位的原文，请核对证据编号。")

    def _render_result(self) -> None:
        result = self._result
        self.lst_changes.clear()
        self.lst_verify.clear()
        if result is None:
            _plain(self.lbl_relation, "尚未分析；本地差异不依赖模型。")
            self.txt_support.clear()
            self._render_local()
            return
        flags = []
        if self._stale:
            flags.append("可能过时")
        if not result.adoptable:
            flags.append("不可采纳")
        label = RELATION_LABELS.get(result.relation, result.relation)
        _plain(
            self.lbl_relation,
            f"模型建议：{label}（{CONFIDENCE_LABELS.get(result.confidence, result.confidence)}）"
            + (f" · {'、'.join(flags)}" if flags else ""),
        )
        for change in result.changes:
            self.lst_changes.addItem(
                f"[{ASPECT_LABELS.get(change.aspect, change.aspect)}] {change.note}"
                f" — {_STATUS_LABELS[change.status]}"
                f"（{change.before_evidence or '无'} → {change.after_evidence or '无'}；{change.reason}）"
            )
        for item in result.to_verify:
            self.lst_verify.addItem(item)
        support = [
            f"模型依据：{result.basis}",
            *(f"本地支持：{item}" for item in result.local_support),
            *(f"与本地不一致：{item}" for item in result.conflicts),
            *(f"越界表述（不可采纳）：{item}" for item in result.out_of_scope),
            *result.notes,
        ]
        if result.representative in SIDES:
            support.append(f"模型倾向代表件：{result.representative}（仅供参考，需人工确认）")
        if result.keep_together:
            support.append("模型建议共同保留：" + "、".join(dict.fromkeys(result.keep_together)))
        support.append("模型只给建议，不改任何分组或文件；是否合并由用户决定。")
        self.txt_support.setPlainText("\n".join(support))
        self._render_local()

    def _render_preview(self, request: RelationRequest, preview: AnalysisPreview) -> None:
        lines = [
            f"目标服务：{preview.url}",
            f"模型：{preview.model} · 输出模式：{preview.output_mode}",
            "⚠ 允许明文 HTTP（未加密传输）" if preview.plaintext_http else "传输：HTTPS",
            f"凭据来源：{preview.credential_env or '（未配置）'}（不在正文中）",
            f"发送字符数：{len(preview.body_json)} / 上限 {self._config.max_input_chars}",
            "只包含这一对候选；不发送其他文件，不含文件哈希。",
            "条目字段：",
            *(f"  {key}: {value}" for key, value in request.scope.items[0].fields.items()),
            f"证据（共 {len(request.evidence)} 条，此处最多显示 {_PREVIEW_EVIDENCE_SHOWN} 条）：",
        ]
        for evidence_id, text in list(request.evidence.items())[:_PREVIEW_EVIDENCE_SHOWN]:
            lines.append(f"  [{evidence_id}] {text}")
        if request.truncations:
            lines.append("截断说明：" + "；".join(request.truncations))
        if request.excluded_evidence:
            lines.append("未发送的证据：" + "；".join(request.excluded_evidence))
        lines.extend(("实际请求正文（JSON）", preview.body_json))
        self.txt_preview.setPlainText("\n".join(lines))

    def _set_status(self, text: str) -> None:
        _plain(self.lbl_status, text)

    def _clear_pending(self, message: str | None = None) -> None:
        if self._pending is not None:
            self._pending = None
            self.txt_preview.clear()
            if message:
                self._set_status(message)
        self._sync_actions()

    def _sync_actions(self) -> None:
        has_pair = self._comparison is not None
        pending = self._pending is not None
        blocked = self.busy or self._host_busy
        self.btn_start.setEnabled(not blocked and (pending or (has_pair and self._config.enabled)))
        self.btn_start.setToolTip(
            "主页面正在执行其他任务，请稍候…"
            if self._host_busy
            else (
                "" if self._config.enabled else "文档 AI 未启用：可在设置页启用；本地差异不依赖模型"
            )
        )
        self.btn_swap.setEnabled(not blocked and has_pair)
        if pending:
            size = len(self._pending[1].body_json) if self._pending else 0
            self.btn_start.setText(f"确认发送（{size} 字符）")
        else:
            self.btn_start.setText("分析中…" if self._worker is not None else "开始分析")
        self.btn_cancel.setEnabled(
            pending or (self._worker is not None and self._worker.token == self._token)
        )
        self.btn_reject.setEnabled(self._result is not None or self._worker is not None)
        result = self._result
        self.btn_adopt.setEnabled(
            not blocked and not self._stale and result is not None and result.adoptable
        )
        for button in (self.btn_rejudge, self.btn_split, self.btn_keep_all):
            button.setEnabled(not blocked and has_pair)

    # ------------------------------------------------------------- worker 槽（Qt 接收器）
    def _current(self, token: int) -> bool:
        """只接受当前 worker 且输入、人工决定都未变化的迟到结果。"""
        if self._worker is None or token != self._token:
            return False
        if self._worker.revision != self._decision_revision:
            self._set_status("人工决定已变化：已丢弃迟到的模型结果。")
            return False
        return True

    def _discarded_after_cancel(self, token: int) -> bool:
        # 只读分析可能在取消前已返回，信号仍在队列里。仅丢弃本次分析的结果。
        worker = self._worker
        return (
            worker is not None
            and self.sender() is worker
            and token == worker.token
            and token != self._token
        )

    def _on_result(self, token: int, result: object) -> None:
        if self._discarded_after_cancel(token):
            self._on_failed(token, "cancelled", "已取消分析")
            return
        if not self._current(token):
            return
        if not isinstance(result, RelationResult) or result.request.key != self._input_key:
            self._set_status("输入已变化：已丢弃与当前候选不匹配的模型结果。")
            return
        self._result = result
        self._stale = False
        self._render_result()
        self.tabs.setCurrentWidget(self.page_model)
        self._set_status("分析完成：可采纳、改判、拆组、保留全部或拒绝建议；未确认前不改任何分组。")
        self.analyzed.emit(result)

    def _on_failed(self, token: int, code: str, message: str) -> None:
        if code == "cancelled" or self._discarded_after_cancel(token):
            # 取消口径（对话框取消或任务中心取消）：带线程身份上报，宿主只认当前登记的线程。
            worker = self.sender()
            self.analysis_cancelled.emit(worker)
            if worker is not None and worker is not self._worker:
                return  # 已被等待并清理的旧线程（如关闭时取消）：不再改界面
            self._result = None
            self._render_result()
            self._set_status("已取消分析；本地差异不受影响，原分组与文件选择不变。")
            return
        if not self._current(token):
            return
        self._result = None
        self._render_result()
        self.tabs.setCurrentWidget(self.page_local)
        self._set_status(f"分析失败（{code}）：{message}；本地差异不受影响。")
        self.analysis_failed.emit(f"{code}：{message}")

    def _on_start_clicked(self) -> None:
        self.start_analysis()

    def _on_finished(self) -> None:
        worker = self.sender()
        if worker is not None and worker is not self._worker:
            return  # 旧线程迟到的 finished：不影响当前线程（Qt 先发 finished 再清 running，故不看 isRunning）
        if self._worker is None:
            return
        self._worker = None
        self._sync_actions()
        if self._closing:
            self._closing = False
            super().close()

    def _stop_worker(self) -> bool:
        """取消并等待；线程未结束则保留引用，返回是否已结束。"""
        worker = self._worker
        if worker is None:
            return True
        self._request_cancel(worker)
        if not worker.wait(5_000):
            self._set_status("后台线程尚未结束，仍在取消；请稍候再关闭。")
            self._sync_actions()
            return False
        self._worker = None
        self._sync_actions()
        return True

    def _cancel_worker(self) -> bool:
        return self._stop_worker()

    def _on_app_quit(self) -> None:
        worker = self._worker
        if worker is not None:
            self._request_cancel(worker)
            worker.wait(5_000)

    # ------------------------------------------------------------- 用户动作
    def _confirm(self, title: str, text: str) -> bool:
        return (
            QMessageBox.question(
                self,
                title,
                text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _decide(self, action: RelationAction) -> None:
        self._stale = True  # 同一建议不能重复采纳；主页面应用后应推进 decision_revision
        self._render_result()
        # 执行结果（已应用/已取消/失败）由主页面按实际结果提示；这里不覆盖式显示“等待应用”。
        self.action_decided.emit(action)
        self._sync_actions()

    def _on_adopt(self) -> None:
        result = self._result
        if result is None or self.busy or self._stale or not result.adoptable:
            return
        label = RELATION_LABELS.get(result.relation, result.relation)
        if self._confirm(
            "确认采纳",
            f"采纳为「{label}」？\n"
            "仅记录候选关系与本地依据，不采纳模型的逐项说明。"
            "请对照原文检查遗漏或待核对的变化。不会自动合并、排除或删除任何文件。",
        ):
            self._decide(RelationAction("adopt", result.relation, result.basis))

    def _on_rejudge(self) -> None:
        if self.busy or self._comparison is None:
            return
        relation = self.cmb_relation.currentData()
        if relation not in RELATIONS:
            self._set_status("请先在“改判为”中选择关系。")
            return
        label = RELATION_LABELS[relation]
        if self._confirm(
            "确认改判",
            f"改判为「{label}」？\n只记录人工判断并交由主页面应用；不改动任何文件。",
        ):
            self._decide(RelationAction("rejudge", relation, "人工改判"))

    def _on_split(self) -> None:
        if self.busy or self._comparison is None:
            return
        if self._confirm("确认拆组", "A 与 B 将各自成为独立组；不改动任何文件。确认拆组？"):
            self._decide(RelationAction("split", None, "人工拆组"))

    def _on_keep_all(self) -> None:
        if self.busy or self._comparison is None:
            return
        if self._confirm(
            "确认保留全部",
            "将 A 和 B 分别设为单独一组的检索代表，两份都会进入导出计划。确认保留这两份文件？",
        ):
            self._decide(RelationAction("keep_all", None, "人工保留全部"))

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt 命名)
        self._pending = None
        if self._stop_worker():
            self._closing = False
            event.accept()
            return
        self._closing = True
        event.ignore()
