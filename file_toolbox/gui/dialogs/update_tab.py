"""更新面板:承载检查、下载/应用进度与取消的控件组(内嵌于关于页)。

本面板是纯视图:不持有第二份更新状态、不创建 worker/coordinator,全部展示
由主窗口按 #128 的单一更新状态推送;面板信号(检查/下载/取消)只是请求,
由主窗口复用既有更新链执行。更新源由协调器自动选择。
"""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common import metadata
from file_toolbox.updater.models import UpdateCheckResult, UpdateCheckStatus

_STATUS_COLORS = {"available": "#0969da", "failed": "#d1242f"}


class UpdateTab(QWidget):
    """更新面板(状态视图;主动作只有"下载并更新"),内嵌于关于页。"""

    check_requested = Signal()
    download_requested = Signal()
    cancel_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # --- 版本行:当前运行版本与目标版本分开展示(有新版时展示目标)---
        version_row = QHBoxLayout()
        self._current_version_lbl = QLabel(f"当前运行版本 v{metadata.runtime_version()}")
        version_row.addWidget(self._current_version_lbl)
        version_row.addStretch(1)
        self._target_version_lbl = QLabel("目标版本 —")
        self._target_version_lbl.hide()
        version_row.addWidget(self._target_version_lbl)
        layout.addLayout(version_row)

        # --- 动作行:检查更新 / 下载并更新 / 取消 ---
        action_row = QHBoxLayout()
        self.btn_check_update = QPushButton("检查更新")
        self.btn_check_update.clicked.connect(self._on_check_clicked)
        action_row.addWidget(self.btn_check_update)
        self.btn_download_update = QPushButton("下载并更新")
        self.btn_download_update.setToolTip("下载新版本,准备完成后自动退出并重启应用")
        self.btn_download_update.clicked.connect(self._on_download_clicked)
        self.btn_download_update.hide()
        action_row.addWidget(self.btn_download_update)
        self.btn_cancel_update = QPushButton("取消")
        self.btn_cancel_update.setToolTip("取消本次下载(进入应用阶段后无法取消)")
        self.btn_cancel_update.clicked.connect(self._on_cancel_clicked)
        self.btn_cancel_update.hide()
        action_row.addWidget(self.btn_cancel_update)
        action_row.addStretch(1)
        layout.addLayout(action_row)

        self._status_lbl = QLabel("尚未检查更新")
        self._status_lbl.setWordWrap(True)
        layout.addWidget(self._status_lbl)

        # 启动对账结果(上次更新是否真正完成,#128 AC5)持久展示位
        self._outcome_lbl = QLabel("")
        self._outcome_lbl.setWordWrap(True)
        self._outcome_lbl.hide()
        layout.addWidget(self._outcome_lbl)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.hide()
        layout.addWidget(self._progress)

        # --- 新版本更新内容(有 release notes 时显示) ---
        self._notes_lbl = QLabel("新版本更新内容：")
        self._notes_lbl.hide()
        layout.addWidget(self._notes_lbl)
        self._notes_view = QTextBrowser()
        self._notes_view.setOpenExternalLinks(True)
        self._notes_view.setMaximumHeight(180)
        self._notes_view.hide()
        layout.addWidget(self._notes_view, stretch=1)

    # --- 动作信号 ---
    def _on_check_clicked(self) -> None:
        self.set_checking()
        self.check_requested.emit()

    def _on_download_clicked(self) -> None:
        self.download_requested.emit()

    def _on_cancel_clicked(self) -> None:
        self.cancel_requested.emit()

    # --- 主窗口推送的展示状态 ---
    def _set_status(self, text: str, kind: str = "") -> None:
        color = _STATUS_COLORS.get(kind)
        self._status_lbl.setStyleSheet(f"color: {color}; font-weight: 600;" if color else "")
        self._status_lbl.setText(text)

    def set_checking(self) -> None:
        self.btn_check_update.setEnabled(False)
        self._target_version_lbl.setText("目标版本 —")
        self._hide_update_affordances()
        self._set_status("检查更新中…")

    def display_check_result(self, result: UpdateCheckResult) -> None:
        """任何检查结果(自动/手动)的完整展示;状态语义来自 #128 契约。"""
        self.btn_check_update.setEnabled(True)
        self._current_version_lbl.setText(
            f"当前运行版本 v{result.current_version or metadata.runtime_version()}"
        )
        if result.status is UpdateCheckStatus.AVAILABLE:
            self._target_version_lbl.show()
            self._target_version_lbl.setText(f"目标版本 v{result.version}")
            self._set_status(f"发现新版本 v{result.version}，更新完成后将自动重启。", "available")
            notes = result.release_notes.strip()
            if notes:
                self._notes_view.setMarkdown(notes)
                self._notes_lbl.show()
                self._notes_view.show()
            else:
                self._notes_lbl.hide()
                self._notes_view.hide()
            self.btn_download_update.show()
        else:
            self._target_version_lbl.setText("目标版本 —")
            self._hide_update_affordances()
            if result.status is UpdateCheckStatus.UNSUPPORTED:
                self._set_status(f"⚠ {result.message or '当前运行形态不支持应用内更新'}", "failed")
            elif result.status is UpdateCheckStatus.FAILED:
                self._set_status(f"⚠ {result.message or '检查更新失败，请检查网络连接'}", "failed")
            else:  # latest
                self._set_status("✓ 当前为最新版本,无需更新")

    def set_startup_outcome(self, message: str) -> None:
        """上次更新跨启动对账结果(#128 AC5);为空则隐藏。"""
        if message:
            self._outcome_lbl.setText(message)
            self._outcome_lbl.show()
        else:
            self._outcome_lbl.hide()

    def begin_download(self, version: str) -> None:
        """下载开始:进度与取消就位,主动作与检查禁用。"""
        self.btn_check_update.setEnabled(False)
        self.btn_download_update.setEnabled(False)
        self.btn_download_update.setText("下载中…")
        self.btn_cancel_update.show()
        self.btn_cancel_update.setEnabled(True)
        self._progress.setValue(0)
        self._progress.show()
        self._set_status(f"正在下载 v{version}…")

    def set_download_progress(self, value: int) -> None:
        clamped = max(0, min(100, value))
        self._progress.setValue(clamped)
        if clamped >= 100:
            self._set_status("已下载完成,正在校验并准备更新…")

    def set_cancelling(self) -> None:
        self.btn_cancel_update.setEnabled(False)
        self._set_status("正在取消更新,请等待当前请求结束…")

    def enter_apply_phase(self) -> None:
        """已跨过不可取消边界:隐藏取消,明确重启语义。"""
        self.btn_cancel_update.hide()
        self._set_status("正在应用更新,已无法取消;完成后应用将自动重启。")

    def set_uncertain(self, message: str) -> None:
        """apply 提交后结果不确定:如实呈现,保持动作禁用以防重复提交。"""
        self.btn_cancel_update.hide()
        self._set_status(f"⚠ {message}", "failed")

    def finish_download(self, *, restored: bool) -> None:
        """下载事务结束(取消/失败);恢复可重试入口。"""
        self._progress.hide()
        self.btn_cancel_update.hide()
        self.btn_cancel_update.setEnabled(True)
        self.btn_check_update.setEnabled(True)
        self.btn_download_update.setEnabled(True)
        self.btn_download_update.setText("下载并更新")
        if not restored:
            # 过期候选已被后续检查清除:收起主动作
            self._hide_update_affordances()
            self._target_version_lbl.setText("目标版本 —")

    def set_status_message(self, text: str, kind: str = "") -> None:
        """下载事务结束后的结果性提示(已取消/失败等)。"""
        self._set_status(text, kind)

    def _hide_update_affordances(self) -> None:
        self._target_version_lbl.hide()
        self.btn_download_update.hide()
        self._notes_lbl.hide()
        self._notes_view.hide()
