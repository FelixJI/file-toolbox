"""#194 批次配置面板：边界校验、缓存开关（0 = 关闭）、清理信号、模式限制；只产配置不联网。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from file_toolbox.core.document_ai import BatchLimits
from file_toolbox.gui.dialogs.document_ai_batch_settings import BatchSettings, BatchSettingsPanel
from file_toolbox.gui.workers.document_ai_batch_worker import BatchMode


@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        (BatchSettings(workers=0), "并发上限"),
        (BatchSettings(workers=9), "并发上限"),
        (BatchSettings(max_requests=0), "请求预算"),
        (BatchSettings(retries=4), "重试"),
        (BatchSettings(cache_seconds=-1), "缓存时效"),
        (BatchSettings(cache_seconds=120, mode=BatchMode.RELATIONS), None),
        (BatchSettings(workers=8, max_requests=1, retries=0), None),
    ],
)
def test_settings_validate_boundaries(settings: BatchSettings, message: str | None) -> None:
    error = settings.validate()
    if message is None:
        assert error is None
    else:
        assert error is not None and message in error


def test_limits_follow_settings() -> None:
    settings = BatchSettings(workers=3, max_requests=12, retries=2, cache_seconds=600)
    assert settings.limits() == BatchLimits(3, 12, 2)
    assert settings.cache_seconds == 600


def test_panel_roundtrip_cache_toggle_and_clear(app: QApplication, tmp_path: Path) -> None:
    changes: list[BatchSettings] = []
    clears: list[int] = []
    panel = BatchSettingsPanel(
        BatchSettings(workers=3, max_requests=12, retries=2, cache_seconds=600)
    )
    panel.changed.connect(changes.append)
    panel.clear_cache_requested.connect(lambda: clears.append(1))
    assert panel.settings() == BatchSettings(3, 12, 2, 600, BatchMode.FIELDS)
    assert panel.cache_enabled.isChecked() and panel.cache_seconds.isEnabled()
    assert panel.error.text() == ""
    panel.cache_enabled.setChecked(False)  # 关闭缓存：时效归零，不再读写缓存
    assert panel.settings().cache_seconds == 0 and not panel.cache_seconds.isEnabled()
    panel.workers.setValue(9)  # 超出范围的输入被夹到上限
    assert panel.settings().workers == 8 and panel.error.text() == ""
    panel.clear_cache.click()
    assert clears == [1]
    assert changes[-1].workers == 8 and changes[-1].cache_seconds == 0
    panel.set_settings(BatchSettings(mode=BatchMode.RELATIONS))
    assert panel.error.text() == "" and panel.settings().mode is BatchMode.RELATIONS
    panel.set_settings(BatchSettings(cache_seconds=120))
    assert panel.settings() == BatchSettings(2, 20, 1, 120, BatchMode.FIELDS)
    assert panel.cache_seconds.isEnabled() and panel.error.text() == ""
