"""设置页：启动偏好、环境信息与文档 AI 服务配置，只读写 settings.json 这一套配置。

本页不另起客户端或探测器：文档 AI 的校验与无文档连接测试全部复用
``file_toolbox.core.document_ai``（#191）的公开接口；凭据只以环境变量名引用，
打开页面、导航、启动和保存都不读取凭据、不发请求。只有明确点击“测试连接”才在
后台线程向所填地址提供凭据并执行 ``GET {endpoint}/models``。
备份、缓存、MinerU、TEI 等尚未接入的能力不在此虚构选项。
"""

from __future__ import annotations

import logging
import platform
import re
import threading
from collections.abc import Callable

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common import metadata, settings
from file_toolbox.common.runtime import is_packaged_runtime
from file_toolbox.common.tool_registry import TOOL_SPECS, ToolCategory
from file_toolbox.core.document_ai import (
    SETTINGS_KEY,
    ConnectionTestResult,
    CredentialResolver,
    ServiceConfig,
    environment_credential,
    test_connection,
)
from file_toolbox.gui.home_page import _declared_dependencies
from file_toolbox.gui.home_preferences import PREFERENCE_KEY

_logger = logging.getLogger(__name__)

SETTINGS_ID = "settings"
_CREDENTIAL_NOTE = (
    "凭据只填写环境变量名。打开和保存设置不会读取凭据；只有点击“测试连接”才会向所填地址"
    "提供凭据，且只请求模型列表、不发送文档。保存也不会授权批次发送，启用后的批次仍需单独确认。"
)
_PLAIN_HTTP = "允许明文 http://（文档片段和凭据都会以明文经网络传输）"
_STALE = "配置已更改，请重新测试连接。"
_HINTS = {
    "auth_failed": "请检查凭据环境变量；本地工具不受影响。",
    "credential_missing": "请先设置该环境变量；本地工具不受影响。",
    "timeout": "请检查服务或增大超时；本地工具不受影响。",
    "unavailable": "请检查服务地址与状态；本地工具不受影响。",
    "invalid_response": "地址须指向兼容的模型服务；本地工具不受影响。",
}


def with_restore(value: bool) -> Callable[[object], object]:
    """只替换 ``workspace/home`` 的恢复开关，其余字段在事务锁内按当前值保留。"""

    def merge(current: object) -> dict[str, object]:
        base = dict(current) if isinstance(current, dict) else {}
        base["restore_last"] = value
        return base

    return merge


def describe(result: ConnectionTestResult) -> str:
    """把 #191 的固定分类转成页面提示；只含固定文案，不含响应正文。"""
    if result.ok:
        return "连接成功：服务可用（仅请求模型列表，未发送文档）。"
    hint = _HINTS.get(result.code, "")
    return f"连接失败：{result.message}。{hint}"


def environment_lines() -> list[str]:
    """环境信息只来自版本元数据与登记的依赖声明：不检测、不联网、不含路径。"""
    form = "便携发布包" if is_packaged_runtime() else "源码运行"
    lines = [
        f"版本：v{metadata.runtime_version()}",
        f"运行形态：{form}",
        f"Python 要求：{metadata.PYTHON_REQUIREMENT}",
        f"平台：{platform.platform()}",
        "依赖声明（未检测）：",
    ]
    declared = [
        f"· {spec.label}：{_declared_dependencies(spec)}"
        for spec in TOOL_SPECS
        if spec.category is ToolCategory.BUSINESS and _declared_dependencies(spec)
    ]
    return lines + declared


def reword(error: ValueError) -> ValueError:
    """#191 的两条校验文案面向开发者；换成用户能照做的提示。"""
    text = str(error)
    if "allow_plain_http" in text:
        return ValueError(
            "明文 HTTP 会以未加密方式传输文档片段和凭据；请勾选“允许明文 http://”或改用 https:// 地址"
        )
    if "credential_env" in text:
        return ValueError("凭据只能填写环境变量名（字母、数字、下划线），不能填写密钥值")
    return error


class ConnectionTestWorker(QThread):
    """后台执行 #191 的连接测试；``cancel`` 由页面与主窗口关闭流程共用。"""

    result_ready = Signal(object, int)

    def __init__(
        self,
        config: ServiceConfig,
        revision: int,
        cancel: threading.Event,
        resolver: CredentialResolver,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._revision = revision
        self._cancel = cancel
        self._resolver = resolver

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        result = test_connection(
            self._config, cancel=self._cancel.is_set, credential_resolver=self._resolver
        )
        self.result_ready.emit(result, self._revision)


def _load_saved() -> tuple[ServiceConfig, str]:
    """读取已保存的文档 AI 配置；无效记录按空白显示并提示，不在此覆盖。"""
    raw = settings.get(SETTINGS_KEY)
    if raw is None:
        return ServiceConfig(), ""
    try:
        return ServiceConfig.from_dict(raw), ""
    except ValueError as error:
        return ServiceConfig(), f"已保存的文档 AI 配置无效（{error}），保存将覆盖它。"


def _label(text: str) -> QLabel:
    """整行说明：可换行，不撑宽窄窗口。"""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _caption(text: str) -> QLabel:
    """表单字段名：保持 Preferred 宽度，始终可见，不被同行的输入框挤掉。"""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class SettingsPage(QWidget):
    """设置页视图：表单 + 事务保存；不是业务工具，不记历史，不持有更新状态。"""

    about_requested = Signal()
    preferences_changed = Signal(bool)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        credential_resolver: CredentialResolver | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("settingsPage")
        self.setAccessibleName("设置")
        self._resolver_override = credential_resolver
        self._saved, warning = _load_saved()
        self._restore = True
        self._worker: ConnectionTestWorker | None = None
        self._revision = 0
        self._cancel: threading.Event | None = None
        self._cancel_requested = False
        self._closed = False
        self._build_ui()
        self._display(self._saved)
        if warning:
            self._show_save_status(warning, failed=True)

    # --- 构造 ---

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("settingsContent")
        root = QVBoxLayout(content)
        root.setContentsMargins(16, 12, 16, 16)
        root.setSpacing(12)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        self._scroll = scroll

        startup = QGroupBox("启动")
        startup_layout = QVBoxLayout(startup)
        self.chk_restore = QCheckBox("启动时恢复上次打开的工具")
        self.chk_restore.setAccessibleName("启动时恢复上次打开的工具")
        startup_layout.addWidget(self.chk_restore)
        startup_layout.addWidget(_label("与首页的开关相同；保存后下次启动生效。"))
        root.addWidget(startup)

        ai = QGroupBox("文档 AI")
        ai_layout = QVBoxLayout(ai)
        self.chk_enable = QCheckBox("启用文档 AI（默认关闭）")
        self.chk_enable.setAccessibleName("启用文档 AI")
        ai_layout.addWidget(self.chk_enable)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.edit_endpoint = self._field(grid, 0, "服务地址", "http://127.0.0.1:8000/v1")
        self.edit_model = self._field(grid, 1, "模型", "模型名称")
        self.spin_timeout = QDoubleSpinBox()
        self.spin_timeout.setAccessibleName("超时（秒）")
        self.spin_timeout.setRange(1.0, 600.0)
        self.spin_timeout.setDecimals(1)
        self.spin_timeout.setSingleStep(1.0)
        self.spin_timeout.setSuffix(" 秒")
        grid.addWidget(_caption("超时"), 2, 0)
        grid.addWidget(self.spin_timeout, 2, 1)
        self.edit_credential_env = self._field(
            grid, 3, "凭据环境变量名", "如 FILE_TOOLBOX_AI_TOKEN，不要填写密钥"
        )
        self.chk_plain_http = QCheckBox(_PLAIN_HTTP)
        self.chk_plain_http.setAccessibleName("允许明文 http")
        grid.addWidget(self.chk_plain_http, 4, 1)
        grid.setColumnStretch(1, 1)
        ai_layout.addLayout(grid)
        ai_layout.addWidget(_label(_CREDENTIAL_NOTE))
        test_row = QHBoxLayout()
        self.btn_test = QPushButton("测试连接")
        self.btn_test.setToolTip("仅请求模型列表（GET /models），不发送文档；需先启用")
        self.btn_test.clicked.connect(self.start_test)
        self.btn_cancel_test = QPushButton("取消测试")
        self.btn_cancel_test.clicked.connect(self.cancel_test)
        test_row.addWidget(self.btn_test)
        test_row.addWidget(self.btn_cancel_test)
        test_row.addStretch(1)
        ai_layout.addLayout(test_row)
        self.lbl_test = _label("")
        self.lbl_test.setObjectName("connectionTestStatus")
        ai_layout.addWidget(self.lbl_test)
        root.addWidget(ai)

        env = QGroupBox("环境信息")
        env_layout = QVBoxLayout(env)
        for text in environment_lines():
            env_layout.addWidget(_label(text))
        about_row = QHBoxLayout()
        self.btn_about = QPushButton("关于与更新")
        self.btn_about.setToolTip("打开关于页；更新检查由关于页发起")
        self.btn_about.clicked.connect(self.about_requested.emit)
        about_row.addWidget(self.btn_about)
        about_row.addStretch(1)
        env_layout.addLayout(about_row)
        root.addWidget(env)

        # 保存 / 取消 / 结果常驻底栏：不必滚过环境信息就能看到。
        bar = QFrame(self)
        bar.setObjectName("settingsActionBar")
        bar.setStyleSheet("QFrame#settingsActionBar { border-top: 1px solid palette(midlight); }")
        actions = QHBoxLayout(bar)
        actions.setContentsMargins(16, 8, 16, 8)
        self.btn_save = QPushButton("保存")
        self.btn_save.clicked.connect(self.save)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.revert)
        for btn in (self.btn_save, self.btn_cancel):
            btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        actions.addWidget(self.btn_save)
        actions.addWidget(self.btn_cancel)
        self.lbl_save = _label("")
        self.lbl_save.setObjectName("settingsSaveStatus")
        actions.addWidget(self.lbl_save, 1)
        outer.addWidget(bar)
        root.addStretch(1)
        self._set_test_status("")
        self._show_save_status("")

        # 地址、模型、启用、明文、超时、凭据引用任一改动都让旧的测试结果失效。
        for edit in (self.edit_endpoint, self.edit_model, self.edit_credential_env):
            edit.textChanged.connect(self._on_form_changed)
        self.chk_enable.toggled.connect(self._on_form_changed)
        self.chk_plain_http.toggled.connect(self._on_form_changed)
        self.spin_timeout.valueChanged.connect(self._on_form_changed)
        self._sync_test_buttons()

    def _field(self, grid: QGridLayout, row: int, name: str, placeholder: str) -> QLineEdit:
        edit = QLineEdit()
        edit.setAccessibleName(name)
        edit.setPlaceholderText(placeholder)
        edit.setClearButtonEnabled(True)
        grid.addWidget(_caption(name), row, 0)
        grid.addWidget(edit, row, 1)
        return edit

    # --- 表单读写 ---

    def _display(self, config: ServiceConfig) -> None:
        self.chk_enable.setChecked(config.enabled)
        self.edit_endpoint.setText(config.endpoint)
        self.edit_model.setText(config.model)
        self.spin_timeout.setValue(float(config.timeout_seconds))
        self.edit_credential_env.setText(config.credential_env or "")
        self.chk_plain_http.setChecked(config.allow_plain_http)

    def display_preferences(self, restore: bool) -> None:
        """首页开关变化时实时同步（只反映已保存值）。"""
        self._restore = restore
        self.chk_restore.setChecked(restore)

    def _collect(self) -> tuple[ServiceConfig, bool]:
        env = self.edit_credential_env.text().strip()
        # 只拦截新输入的明显误贴，不读取环境变量，也不改变已有引用。
        if env != self._saved.credential_env and re.fullmatch(
            r"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}|[A-Fa-f0-9]{32,}", env
        ):
            raise ValueError("疑似密钥，请填写凭据环境变量名，例如 FILE_TOOLBOX_AI_TOKEN")
        try:
            config = ServiceConfig(
                enabled=self.chk_enable.isChecked(),
                endpoint=self.edit_endpoint.text().strip(),
                model=self.edit_model.text().strip(),
                timeout_seconds=float(self.spin_timeout.value()),
                max_input_chars=self._saved.max_input_chars,
                output_mode=self._saved.output_mode,
                credential_env=env or None,
                allow_plain_http=self.chk_plain_http.isChecked(),
            )
        except ValueError as error:
            raise reword(error) from None
        return config, self.chk_restore.isChecked()

    @Slot()
    def save(self) -> bool:
        """一次事务写入文档 AI 配置与恢复开关；任一步失败时内存与落盘都不变。"""
        if self._closed:
            return False
        try:
            config, restore = self._collect()
        except ValueError as error:
            self._show_save_status(f"未保存：{error}", failed=True)
            return False
        try:
            settings.update_many(
                {
                    SETTINGS_KEY: lambda _: config.to_dict(),
                    PREFERENCE_KEY: with_restore(restore),
                }
            )
        except OSError as error:
            _logger.warning("保存设置失败（%s），原有设置未更改", type(error).__name__)
            self._show_save_status("保存失败，原有设置未更改；请稍后重试。", failed=True)
            return False
        self._saved = config
        self._restore = restore
        self.preferences_changed.emit(restore)
        self._show_save_status("已保存，重新启动后生效。")
        self._refresh_test_button()
        return True

    @Slot()
    def revert(self) -> None:
        """取消：表单回到已保存值；内存与落盘都未改动，在途测试作废。"""
        self._display(self._saved)
        self.display_preferences(self._restore)
        self._invalidate_result()
        self._set_test_status("")
        self._show_save_status("")

    # --- 连接测试（显式触发，后台执行） ---

    def _resolver(self) -> CredentialResolver:
        return (
            environment_credential if self._resolver_override is None else self._resolver_override
        )

    def _refresh_test_button(self) -> None:
        try:
            ready = self._collect()[0].enabled
        except ValueError:
            ready = False
        self.btn_test.setEnabled(ready and self._worker is None and not self._closed)

    @Slot()
    def _on_form_changed(self, *_: object) -> None:
        self._invalidate_result()
        if self.lbl_test.text():
            self._set_test_status(_STALE)
        self._refresh_test_button()

    def _invalidate_result(self) -> None:
        """使在途与排队中的结果（含取消后才到达的成功）全部作废，并请求停止线程。"""
        self._revision += 1
        self._cancel_requested = False
        if self._worker is not None:
            self._worker.cancel()

    @Slot()
    def start_test(self) -> None:
        if self._worker is not None or self._closed:
            return
        try:
            config, _ = self._collect()
        except ValueError as error:
            self._set_test_status(f"未测试：{error}")
            return
        if not config.enabled:
            self._set_test_status("先启用文档 AI 并填写服务地址和模型，再测试连接。")
            return
        self._revision += 1
        self._cancel = threading.Event()
        self._cancel_requested = False
        worker = self._worker = ConnectionTestWorker(
            config, self._revision, self._cancel, self._resolver(), self
        )
        worker.result_ready.connect(self._on_test_result)
        worker.finished.connect(self._on_test_finished)
        self._set_test_status("正在测试连接（仅请求模型列表，不发送文档）…")
        self._sync_test_buttons()
        worker.start()

    @Slot()
    def cancel_test(self) -> None:
        worker = self._worker
        if worker is None:
            return
        self._revision += 1
        self._cancel_requested = True
        worker.cancel()
        self._set_test_status("正在取消测试…")
        self.btn_cancel_test.setEnabled(False)

    @Slot()
    def leave(self) -> None:
        """离开页面：在途测试取消，过时结果不再回显。"""
        worker = self._worker
        if worker is None:
            return
        self._invalidate_result()
        worker.cancel()
        self._set_test_status("已离开设置页，测试已取消。")

    def begin_close(self) -> QThread | None:
        """窗口关闭：取消在途测试并使过时结果失效；返回仍需等待的线程。"""
        self._closed = True
        self._invalidate_result()
        self._refresh_test_button()
        return self._worker

    @Slot(object, int)
    def _on_test_result(self, result: object, revision: int) -> None:
        if (
            revision != self._revision
            or self._closed
            or not isinstance(result, ConnectionTestResult)
        ):
            return
        self._set_test_status(describe(result))

    @Slot()
    def _on_test_finished(self) -> None:
        worker = self.sender()
        if isinstance(worker, QThread) and worker is self._worker:
            self._worker = None
            if self._cancel_requested:
                self._cancel_requested = False
                self._set_test_status("已取消。")
            self._sync_test_buttons()
            worker.deleteLater()

    def _sync_test_buttons(self) -> None:
        running = self._worker is not None
        self.btn_cancel_test.setVisible(running)
        self.btn_cancel_test.setEnabled(running and not self._cancel_requested)
        self._refresh_test_button()

    def _set_test_status(self, text: str) -> None:
        self.lbl_test.setText(text)
        self.lbl_test.setVisible(bool(text))

    def _show_save_status(self, text: str, *, failed: bool = False) -> None:
        self.lbl_save.setStyleSheet("color: #d1242f;" if failed else "")
        self.lbl_save.setText(text)
        self.lbl_save.setVisible(bool(text))


__all__ = ["SETTINGS_ID", "SettingsPage", "describe", "environment_lines", "with_restore"]
