"""#194 批次配置面板：并发、预算、重试、缓存时效（0 = 关闭，不读写缓存）、清理缓存与模式。

只产出配置并发出信号，不读缓存、不联网；预览前设定，随预览一起确认，发送时原样沿用。
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QWidget,
)

from file_toolbox.core.document_ai import BatchLimits
from file_toolbox.gui.workers.document_ai_batch_worker import MODE_LABELS, BatchMode


@dataclass(frozen=True, slots=True)
class BatchSettings:
    workers: int = 2
    max_requests: int = 20
    retries: int = 1
    cache_seconds: int = 0  # 0 = 关闭缓存
    mode: BatchMode = BatchMode.FIELDS

    def limits(self) -> BatchLimits:
        return BatchLimits(self.workers, self.max_requests, self.retries)

    def validate(self) -> str | None:
        """返回中文错误说明；None 表示合法。"""
        if not 1 <= self.workers <= 8:
            return "并发上限须在 1 到 8 之间"
        if self.max_requests < 1:
            return "请求预算至少为 1"
        if not 0 <= self.retries <= 3:
            return "重试次数须在 0 到 3 之间"
        if self.cache_seconds < 0:
            return "缓存时效不能为负"
        return None  # 两种模式都已接入：字段建议与关系建议共用同一套限制


class BatchSettingsPanel(QWidget):
    changed = Signal(object)  # BatchSettings
    clear_cache_requested = Signal()

    def __init__(
        self, settings: BatchSettings | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        current = settings or BatchSettings()
        form = QFormLayout(self)
        self.workers = QSpinBox(self)
        self.workers.setRange(1, 8)
        self.max_requests = QSpinBox(self)
        self.max_requests.setRange(1, 10_000)
        self.retries = QSpinBox(self)
        self.retries.setRange(0, 3)
        self.cache_enabled = QCheckBox("启用建议缓存（时效内相同请求直接命中）", self)
        self.cache_seconds = QSpinBox(self)
        self.cache_seconds.setRange(60, 30 * 24 * 3600)
        self.cache_seconds.setSuffix(" 秒")
        self.mode = QComboBox(self)
        for one in BatchMode:
            self.mode.addItem(MODE_LABELS[one], one)
        self.clear_cache = QPushButton("清理缓存…", self)
        cache_row = QHBoxLayout()
        cache_row.addWidget(self.cache_seconds, 1)
        cache_row.addWidget(self.clear_cache)
        self.error = QLabel(self)
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #b3261e;")
        form.addRow("并发上限", self.workers)
        form.addRow("请求预算", self.max_requests)
        form.addRow("暂时性错误重试", self.retries)
        form.addRow("", self.cache_enabled)
        form.addRow("缓存时效", cache_row)
        form.addRow("模式", self.mode)
        form.addRow("", self.error)
        self.set_settings(current)
        for widget in (self.workers, self.max_requests, self.retries, self.cache_seconds):
            widget.valueChanged.connect(lambda _value: self._emit())
        self.cache_enabled.toggled.connect(self._toggled)
        self.mode.currentIndexChanged.connect(lambda _index: self._emit())
        self.clear_cache.clicked.connect(self.clear_cache_requested)

    def settings(self) -> BatchSettings:
        mode = self.mode.currentData()
        return BatchSettings(
            self.workers.value(),
            self.max_requests.value(),
            self.retries.value(),
            self.cache_seconds.value() if self.cache_enabled.isChecked() else 0,
            BatchMode(mode) if isinstance(mode, str) else BatchMode.FIELDS,
        )

    def set_settings(self, settings: BatchSettings) -> None:
        self.workers.setValue(settings.workers)
        self.max_requests.setValue(settings.max_requests)
        self.retries.setValue(settings.retries)
        self.cache_seconds.setValue(max(settings.cache_seconds, 60))
        self.cache_enabled.setChecked(settings.cache_seconds > 0)
        self.cache_seconds.setEnabled(settings.cache_seconds > 0)
        index = self.mode.findData(settings.mode)
        self.mode.setCurrentIndex(max(index, 0))
        self._emit()

    def _toggled(self, enabled: bool) -> None:
        self.cache_seconds.setEnabled(enabled)
        self._emit()

    def _emit(self) -> None:
        current = self.settings()
        self.error.setText(current.validate() or "")
        self.changed.emit(current)
