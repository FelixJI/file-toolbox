"""更新面板(UpdateTab,内嵌关于页)行为与跨入口集成测试(#129)。

覆盖:面板状态展示(检查/新版/失败/不支持/下载/应用/取消)、代理设置、
横幅导航仅定位不下载(AC1)、懒构造回放(AC3)、下载期间业务页锁定而
更新面板可操作(AC4)。
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable

from file_toolbox.updater.coordinator import UpdateRequest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QLineEdit,
    QListWidget,
    QMessageBox,
)

from file_toolbox.gui.dialogs.update_tab import UpdateTab  # noqa: E402
from file_toolbox.gui.main_window import MainWindow  # noqa: E402
from file_toolbox.updater import (  # noqa: E402
    UpdateApplyResult,
    UpdateApplyStatus,
    UpdateCheckResult,
    UpdateCheckStatus,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _available(version: str = "9.9.9", notes: str = "") -> UpdateCheckResult:
    return UpdateCheckResult(UpdateCheckStatus.AVAILABLE, version=version, release_notes=notes)


# ---------------------------------------------------------------------------
# 检查动作与结果展示
# ---------------------------------------------------------------------------


def test_check_button_emits_signal(app):
    tab = UpdateTab()
    received: list = []
    tab.check_requested.connect(lambda: received.append(1))
    tab.btn_check_update.click()
    assert received == [1]


def test_check_button_disables_during_check(app):
    tab = UpdateTab()
    tab.btn_check_update.click()
    assert tab.btn_check_update.isEnabled() is False
    assert "检查更新中" in tab._status_lbl.text()
    assert tab._target_version_lbl.text() == "目标版本 —"


def test_display_available_shows_action_and_notes(app):
    tab = UpdateTab()
    tab.display_check_result(_available("9.9.9", notes="## 9.9.9\n\n- 新功能 A"))
    assert "9.9.9" in tab._status_lbl.text()
    assert "#0969da" in tab._status_lbl.styleSheet()
    assert tab._target_version_lbl.text() == "目标版本 v9.9.9"
    assert tab.btn_download_update.isHidden() is False
    assert tab._notes_lbl.isHidden() is False
    assert "新功能 A" in tab._notes_view.toPlainText()
    assert tab.btn_check_update.isEnabled() is True


def test_display_available_without_notes_hides_notes(app):
    tab = UpdateTab()
    tab.display_check_result(_available("9.9.9"))
    assert tab.btn_download_update.isHidden() is False
    assert tab._notes_view.isHidden() is True


def test_display_latest_hides_action(app):
    tab = UpdateTab()
    tab.display_check_result(_available("9.9.9"))
    tab.display_check_result(UpdateCheckResult(UpdateCheckStatus.LATEST, current_version="0.3.5"))
    assert tab.btn_download_update.isHidden() is True
    assert tab._target_version_lbl.text() == "目标版本 —"
    assert "最新" in tab._status_lbl.text()
    assert tab._status_lbl.styleSheet() == ""


def test_display_failed_colored_and_hides_action(app):
    tab = UpdateTab()
    tab.display_check_result(UpdateCheckResult(UpdateCheckStatus.FAILED, message="无法连接更新源"))
    assert "#d1242f" in tab._status_lbl.styleSheet()
    assert tab.btn_download_update.isHidden() is True
    assert "无法连接更新源" in tab._status_lbl.text()


def test_display_unsupported_shows_reason(app):
    tab = UpdateTab()
    tab.display_check_result(
        UpdateCheckResult(
            UpdateCheckStatus.UNSUPPORTED, message="当前运行形态未检测到有效的 Velopack 安装布局"
        )
    )
    assert "安装布局" in tab._status_lbl.text()
    assert tab.btn_download_update.isHidden() is True


def test_check_again_clears_previous_state(app):
    tab = UpdateTab()
    tab.display_check_result(_available("9.9.9", notes="- 新功能"))
    tab.btn_check_update.click()
    assert tab.btn_download_update.isHidden() is True
    assert tab._notes_view.isHidden() is True
    assert "检查更新中" in tab._status_lbl.text()


def test_download_button_emits_signal(app):
    tab = UpdateTab()
    received: list = []
    tab.download_requested.connect(lambda: received.append(1))
    tab.display_check_result(_available("9.9.9"))
    tab.btn_download_update.click()
    assert received == [1]


def test_cancel_button_emits_signal(app):
    tab = UpdateTab()
    received: list = []
    tab.cancel_requested.connect(lambda: received.append(1))
    tab.btn_cancel_update.click()
    assert received == [1]


def test_startup_outcome_displayed_and_cleared(app):
    tab = UpdateTab()
    assert tab._outcome_lbl.isHidden() is True
    tab.set_startup_outcome("已成功更新到 v0.3.7")
    assert tab._outcome_lbl.isHidden() is False
    assert "v0.3.7" in tab._outcome_lbl.text()
    tab.set_startup_outcome("")
    assert tab._outcome_lbl.isHidden() is True


# ---------------------------------------------------------------------------
# 下载事务的页面状态机
# ---------------------------------------------------------------------------


def test_begin_progress_apply_finish_lifecycle(app):
    tab = UpdateTab()
    tab.display_check_result(_available("9.9.9"))
    tab.begin_download("9.9.9")
    assert tab.btn_check_update.isEnabled() is False
    assert tab.btn_download_update.isEnabled() is False
    assert tab.btn_cancel_update.isHidden() is False
    assert tab._progress.isHidden() is False
    tab.set_download_progress(50)
    assert tab._progress.value() == 50
    tab.set_download_progress(100)
    assert "校验" in tab._status_lbl.text()
    tab.enter_apply_phase()
    assert tab.btn_cancel_update.isHidden() is True
    assert "无法取消" in tab._status_lbl.text()
    tab.finish_download(restored=True)
    assert tab._progress.isHidden() is True
    assert tab.btn_check_update.isEnabled() is True
    assert tab.btn_download_update.isEnabled() is True
    assert tab.btn_download_update.text() == "下载并更新"


def test_finish_without_pending_collapses_action(app):
    """候选已过期(restore=False)时收起主动作,不能继续下载旧目标。"""
    tab = UpdateTab()
    tab.display_check_result(_available("9.9.9"))
    tab.begin_download("9.9.9")
    tab.finish_download(restored=False)
    assert tab.btn_download_update.isHidden() is True
    assert tab._target_version_lbl.text() == "目标版本 —"


# ---------------------------------------------------------------------------
# 代理设置(自关于页迁移,语义不变;默认折叠)
# ---------------------------------------------------------------------------


def test_proxy_group_collapsed_by_default(app):
    """折叠是真隐藏而非仅禁用:checkable QGroupBox 未勾选时内容仍会显示。"""
    from PySide6.QtWidgets import QWidget

    tab = UpdateTab()
    tab.show()
    app.processEvents()
    visible = [c for c in tab._proxy_box.findChildren(QWidget) if c.isVisible()]
    assert visible == []
    tab._proxy_box.setChecked(True)
    app.processEvents()
    assert [c for c in tab._proxy_box.findChildren(QWidget) if c.isVisible()] != []


def _expand_proxy(tab: UpdateTab) -> None:
    """折叠组内的控件在展开前是禁用的;测试先按用户路径展开。"""
    tab._proxy_box.setChecked(True)


def test_proxy_edit_exists(app):
    assert isinstance(UpdateTab()._proxy_edit, QLineEdit)


def test_proxy_list_has_defaults(app):
    from file_toolbox.updater.proxy import DEFAULT_PROXIES

    tab = UpdateTab()
    _expand_proxy(tab)
    lst = tab.findChild(QListWidget)
    assert lst is not None
    texts = [lst.item(i).text() for i in range(lst.count())]
    for proxy in DEFAULT_PROXIES:
        assert any(proxy in t for t in texts), f"默认代理 {proxy} 未出现在列表"


def test_proxy_select_all_and_none(app):
    from PySide6.QtCore import Qt

    tab = UpdateTab()
    _expand_proxy(tab)
    lst = tab.findChild(QListWidget)
    tab.btn_proxy_select_none.click()
    for i in range(lst.count()):
        assert lst.item(i).checkState() == Qt.CheckState.Unchecked
    tab.btn_proxy_select_all.click()
    for i in range(lst.count()):
        assert lst.item(i).checkState() == Qt.CheckState.Checked


def test_proxy_add_custom_and_duplicate(app):
    from PySide6.QtCore import Qt

    tab = UpdateTab()
    _expand_proxy(tab)
    custom = "https://my-proxy.example"
    tab._proxy_edit.setText(custom)
    tab.btn_proxy_add.click()
    lst = tab.findChild(QListWidget)
    urls = [lst.item(i).data(Qt.ItemDataRole.UserRole) for i in range(lst.count())]
    assert urls.count(custom) == 1
    assert tab._proxy_edit.text() == ""
    # 重复添加 → 不重复,仅勾选
    tab._proxy_edit.setText(custom)
    tab.btn_proxy_add.click()
    urls = [lst.item(i).data(Qt.ItemDataRole.UserRole) for i in range(lst.count())]
    assert urls.count(custom) == 1


def test_proxy_save_writes_checked_and_forward(app, monkeypatch, tmp_path):
    from PySide6.QtCore import Qt

    monkeypatch.chdir(tmp_path)
    from file_toolbox.common import settings

    tab = UpdateTab()
    _expand_proxy(tab)
    tab.btn_proxy_select_none.click()
    lst = tab.findChild(QListWidget)
    first_url = lst.item(0).data(Qt.ItemDataRole.UserRole)
    lst.item(0).setCheckState(Qt.CheckState.Checked)
    tab._forward_proxy_edit.setText("http://127.0.0.1:8899")
    tab.btn_proxy_save.click()
    assert settings.get("gh_proxies") == [first_url]
    assert settings.get("forward_proxy") == "http://127.0.0.1:8899"


def test_proxy_save_none_means_direct(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    from file_toolbox.common import settings

    tab = UpdateTab()
    _expand_proxy(tab)
    tab.btn_proxy_select_none.click()
    tab.btn_proxy_save.click()
    assert settings.get("gh_proxies") == []


def test_proxy_remove_custom_keeps_defaults(app):
    tab = UpdateTab()
    _expand_proxy(tab)
    custom = "https://removable.example"
    tab._proxy_edit.setText(custom)
    tab.btn_proxy_add.click()
    lst = tab.findChild(QListWidget)
    custom_row = next(
        i for i in range(lst.count()) if lst.item(i).data(Qt.ItemDataRole.UserRole) == custom
    )
    lst.setCurrentRow(custom_row)
    tab.btn_proxy_remove.click()
    urls = [lst.item(i).data(Qt.ItemDataRole.UserRole) for i in range(lst.count())]
    assert urls.count(custom) == 0
    # 默认项不可移除:选中第一个默认项移除 → 仅取消勾选,数量不变
    count_before = lst.count()
    lst.setCurrentRow(0)
    first_url = lst.item(0).data(Qt.ItemDataRole.UserRole)
    tab.btn_proxy_remove.click()
    urls = [lst.item(i).data(Qt.ItemDataRole.UserRole) for i in range(lst.count())]
    assert first_url in urls
    assert lst.count() == count_before


# ---------------------------------------------------------------------------
# 主窗口集成:入口收敛 / 回放 / 业务保护
# ---------------------------------------------------------------------------


class CountingCoordinator:
    """记录 download_and_apply 调用次数的假 coordinator(AC1:导航 0 次调用)。"""

    def __init__(self, check_result: UpdateCheckResult | None = None) -> None:
        self.check_result = check_result or UpdateCheckResult(UpdateCheckStatus.LATEST)
        self.download_calls = 0

    def check(self) -> UpdateCheckResult:
        return self.check_result

    def download_and_apply(
        self,
        progress: Callable[[int], None] | None = None,
        *,
        request: UpdateRequest | None = None,
        before_apply: Callable[[], None] | None = None,
        expected_version: str | None = None,
    ) -> UpdateApplyResult:
        self.download_calls += 1
        return UpdateApplyResult(UpdateApplyStatus.APPLY_STARTED)


def _window_with_available(app, monkeypatch, tmp_path) -> tuple[MainWindow, CountingCoordinator]:
    monkeypatch.chdir(tmp_path)
    coordinator = CountingCoordinator(_available("8.0.0"))
    win = MainWindow(coordinator)
    return win, coordinator


def test_banner_click_navigates_without_download(app, monkeypatch, tmp_path):
    """右下角横幅点击 → 仅导航到关于页更新面板;SDK 下载/apply 调用次数为 0(AC1)。"""
    win, coordinator = _window_with_available(app, monkeypatch, tmp_path)
    win._on_update_checked(_available("8.0.0"))
    win._update_banner.click()
    assert win._current_tool_id == "about"
    assert coordinator.download_calls == 0
    assert win._download_request is None


def test_banner_click_scrolls_update_panel_into_view(app, monkeypatch, tmp_path):
    """横幅导航把更新面板滚入视野:切页与同页停留两种情形都立即可见(AC1)。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QGroupBox

    win, coordinator = _window_with_available(app, monkeypatch, tmp_path)
    win.resize(1000, 460)
    win.show()
    app.processEvents()
    win._on_update_checked(_available("8.0.0"))
    win.navigate_to("about")  # 关于页
    about = win._about_tab
    assert about is not None
    boxes = {b.title(): b for b in about.findChildren(QGroupBox)}
    boxes["更新日志(点击展开)"].setChecked(True)  # 展开后页面下方内容高于视口
    app.processEvents()
    scroll = about._scroll
    bar = scroll.verticalScrollBar()
    assert bar.maximum() > 0  # 关于页内容超出视口

    def _panel_top_in_view() -> bool:
        top = about.update_panel.mapTo(scroll.viewport(), QPoint(0, 0)).y()
        return 0 <= top <= scroll.viewport().height()

    bar.setValue(bar.maximum())  # 停在页面底部(更新日志/快捷方式区)
    assert not _panel_top_in_view()
    win._update_banner.click()  # 情形一:横幅切页导航
    app.processEvents()
    assert _panel_top_in_view()

    bar.setValue(bar.maximum())  # 已在关于页、再次停留底部
    win._update_banner.click()  # 情形二:同页点击横幅仍有滚动反馈
    app.processEvents()
    assert _panel_top_in_view()
    assert coordinator.download_calls == 0  # 导航绝不触发下载


def test_about_page_hosts_update_panel(app, monkeypatch, tmp_path):
    """关于页直接内嵌更新面板:进入关于页即可用更新功能,无需二次导航(AC1)。"""
    win, coordinator = _window_with_available(app, monkeypatch, tmp_path)
    win.navigate_to("about")  # 关于页(内嵌更新面板)
    about = win._about_tab
    assert about is not None
    assert win._update_tab is about.update_panel
    assert about.update_panel.btn_check_update.isEnabled() is True
    assert coordinator.download_calls == 0


def test_update_page_reachable_without_new_version(app, monkeypatch, tmp_path):
    """无新版/未检查时关于页更新面板仍可正常进入(AC1)。"""
    monkeypatch.chdir(tmp_path)
    win = MainWindow(CountingCoordinator(UpdateCheckResult(UpdateCheckStatus.LATEST)))
    win.navigate_to("about")
    assert win._update_tab is not None
    assert win._update_tab.btn_download_update.isHidden() is True


def test_check_result_displays_on_constructed_page(app, monkeypatch, tmp_path):
    win, _ = _window_with_available(app, monkeypatch, tmp_path)
    win.navigate_to("about")
    win._update_worker.do_check()  # coordinator 注入 → AVAILABLE 8.0.0
    app.processEvents()
    assert "8.0.0" in win._update_tab._status_lbl.text()
    assert win._update_tab.btn_download_update.isHidden() is False


def test_auto_result_replayed_on_lazy_construction(app, monkeypatch, tmp_path):
    """自动检查先于页面创建 → 构造后回放完整状态(AC3)。"""
    win, _ = _window_with_available(app, monkeypatch, tmp_path)
    win._on_update_checked(_available("8.0.0", notes="- 内容"))
    win.navigate_to("about")
    assert "8.0.0" in win._update_tab._status_lbl.text()
    assert win._update_tab.btn_download_update.isHidden() is False
    assert "内容" in win._update_tab._notes_view.toPlainText()


class GatedCoordinator(CountingCoordinator):
    """download_and_apply 阻塞在门上:让测试在真实 worker 线程下载期间观察 UI。"""

    def __init__(self, check_result: UpdateCheckResult | None = None) -> None:
        super().__init__(check_result or _available("8.0.0"))
        self.gate = threading.Event()

    def download_and_apply(
        self,
        progress: Callable[[int], None] | None = None,
        *,
        request: UpdateRequest | None = None,
        before_apply: Callable[[], None] | None = None,
        expected_version: str | None = None,
    ) -> UpdateApplyResult:
        self.download_calls += 1
        assert self.gate.wait(10), "下载门 10s 内未放行"
        if progress is not None:
            progress(40)
        return UpdateApplyResult(UpdateApplyStatus.CANCELLED)


def _wait_until(predicate, timeout: float = 5.0, pump: QApplication | None = None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pump is not None:
            pump.processEvents()  # queued 信号送达主线程后谓词才可能翻转
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError("condition not met")


@pytest.mark.parametrize(
    "timing", ["already_checking", "confirmation_inflight", "confirmation_completed"]
)
def test_download_uses_only_the_version_from_current_check(app, monkeypatch, tmp_path, timing):
    from file_toolbox.gui import main_window as mw

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mw, "is_packaged_runtime", lambda: True)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    first_entered, first_release = threading.Event(), threading.Event()
    second_entered, second_release = threading.Event(), threading.Event()

    class TwoChecks(CountingCoordinator):
        check_calls = 0
        cached_version = None

        def check(self):
            self.check_calls += 1
            if self.check_calls == 1:
                first_entered.set()
                assert first_release.wait(5)
                self.cached_version = "8.0.0"
            else:
                second_entered.set()
                assert second_release.wait(5)
                self.cached_version = "8.1.0"
            return _available(self.cached_version)

        def download_and_apply(
            self, progress=None, *, request=None, before_apply=None, expected_version=None
        ):
            expected_versions.append((expected_version, self.cached_version))
            if expected_version is None or expected_version != self.cached_version:
                return UpdateApplyResult(UpdateApplyStatus.FAILED, "候选版本已变化")
            if len(expected_versions) == 1:
                return UpdateApplyResult(UpdateApplyStatus.FAILED, "注入临时下载失败")
            return UpdateApplyResult(UpdateApplyStatus.CANCELLED)

    expected_versions = []
    questions = []
    coordinator = TwoChecks()
    win = MainWindow(coordinator)
    try:
        _wait_until(first_entered.is_set, pump=app)
        win.navigate_to("about")
        panel = win._update_tab
        assert not panel.btn_check_update.isEnabled()
        win._on_check_requested()  # 模拟已经进入事件队列的手动请求：合并到自动检查。
        first_release.set()
        _wait_until(lambda: win._pending_update is not None, pump=app)
        assert win._pending_update.version == "8.0.0" and not second_entered.is_set()

        def begin_second_check():
            panel.btn_check_update.click()
            _wait_until(second_entered.is_set, pump=app)
            assert win._pending_update is None and win._update_banner.isHidden()
            assert panel.btn_download_update.isHidden()

        def question(_parent, _title, prompt, _choices):
            questions.append(prompt)
            if len(questions) == 1 and timing != "already_checking":
                begin_second_check()
                if timing == "confirmation_completed":
                    second_release.set()
                    _wait_until(lambda: win._pending_update is not None, pump=app)
            return QMessageBox.StandardButton.Apply

        monkeypatch.setattr(QMessageBox, "question", question)
        if timing == "already_checking":
            begin_second_check()
        win._start_download()  # 即使旧下载信号已在队列中，或旧确认框返回 Apply，也不能启动。
        assert win._download_request is None and expected_versions == []
        if timing == "already_checking":
            assert questions == []
        else:
            assert len(questions) == 1 and "8.0.0" in questions[0]
        second_release.set()
        _wait_until(lambda: win._pending_update is not None, pump=app)
        assert win._pending_update.version == "8.1.0"
        for attempt in (1, 2):
            panel.btn_download_update.click()
            _wait_until(
                lambda attempt=attempt: (
                    len(expected_versions) == attempt and win._download_request is None
                ),
                pump=app,
            )
            assert win._pending_update.version == "8.1.0" and panel.btn_download_update.isEnabled()
        assert expected_versions == [("8.1.0", "8.1.0")] * 2
        assert all("8.1.0" in prompt for prompt in questions[-2:]) and coordinator.check_calls == 2
    finally:
        first_release.set()
        second_release.set()
        win.close()
        _wait_until(lambda: win._close_finished, pump=app)


def test_close_cancels_queued_download_without_second_check(app, monkeypatch, tmp_path):
    win, coordinator = _window_with_available(app, monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Apply)
    entered, release = threading.Event(), threading.Event()

    def hold_worker_after_check(_result):
        # 检查结果已发给主窗口；独立阻塞 worker 事件循环，确保下载尚未出队。
        entered.set()
        assert release.wait(5)

    terminal = []
    win._update_worker.checked.connect(hold_worker_after_check, Qt.ConnectionType.DirectConnection)
    win._update_worker.applied.connect(
        lambda request, result: terminal.append((request, result.status)),
        Qt.ConnectionType.DirectConnection,
    )
    try:
        win.navigate_to("about")
        win._on_check_requested()
        _wait_until(lambda: entered.is_set() and win._pending_update is not None, pump=app)
        win._update_tab.btn_download_update.click()
        request = win._download_request
        assert request is not None and not win.close()
        release.set()
        _wait_until(lambda: win._close_finished, pump=app)
        assert coordinator.download_calls == 0
        assert win._finished_download is request and win._download_request is None
        assert terminal == [(request, UpdateApplyStatus.CANCELLED)]
    finally:
        release.set()
        win.close()
        _wait_until(lambda: win._close_finished, pump=app)


@pytest.mark.parametrize("phase", ["cancelling", "applying", "uncertain"])
def test_late_check_cannot_replace_inflight_update_state(app, monkeypatch, tmp_path, phase):
    win, _ = _window_with_available(app, monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Apply)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    win.navigate_to("about")
    win._on_update_checked(_available("8.0.0"))
    win._start_download()
    request = win._download_request
    panel = win._update_tab
    assert request is not None
    if phase == "cancelling":
        win._on_download_cancel()
        assert "正在取消" in panel._status_lbl.text()
    else:
        request.begin_apply()
        win._on_update_applying(request)
        assert "正在应用" in panel._status_lbl.text()
        if phase == "uncertain":
            win._on_update_applied(request, UpdateApplyResult(UpdateApplyStatus.FAILED, "未知"))
            assert "不确定" in panel._status_lbl.text()
    snapshot = (
        panel._status_lbl.text(),
        panel.btn_cancel_update.isHidden(),
        panel.btn_cancel_update.isEnabled(),
    )
    check = win._last_check
    win._update_worker.checked.emit(_available("9.1.0", notes="旧检查返回"))
    app.processEvents()
    assert (
        panel._status_lbl.text(),
        panel.btn_cancel_update.isHidden(),
        panel.btn_cancel_update.isEnabled(),
    ) == snapshot
    assert not panel.btn_check_update.isEnabled() and not panel.btn_download_update.isEnabled()
    assert (
        win._last_check is check
        and win._download_request is request
        and win._update_banner.isHidden()
    )
    win.close()


def test_download_flow_locks_business_but_not_update_page(app, monkeypatch, tmp_path):
    """下载期间:业务页禁用、更新面板可操作、取消可用;容器不禁用(AC4)。"""
    monkeypatch.chdir(tmp_path)
    coordinator = GatedCoordinator(_available("8.0.0"))
    win = MainWindow(coordinator)
    assert win.navigate_to("rename")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Apply)
    win._update_worker.start()
    try:
        win.navigate_to("about")
        win._on_update_checked(_available("8.0.0"))
        win._start_download()

        _wait_until(lambda: coordinator.download_calls == 1)

        assert win._stack.isEnabled() is True  # 容器未被整体禁用
        assert win._update_tab.isEnabled() is True
        assert win._update_tab.btn_cancel_update.isHidden() is False
        rename_tab = win._rename_tab
        assert rename_tab is not None
        assert rename_tab.isEnabled() is False  # 业务页锁定

        coordinator.gate.set()  # 放行 → CANCELLED 收尾
        _wait_until(lambda: coordinator.gate.is_set() and win._download_request is None, pump=app)
        assert rename_tab.isEnabled() is True
        assert win._update_tab.btn_check_update.isEnabled() is True
    finally:
        coordinator.gate.set()
        win._update_worker.quit()
        win._update_worker.wait(2000)


def test_page_switch_does_not_restart_transaction(app, monkeypatch, tmp_path):
    """下载中快速切走/返回不重建事务、不触发第二次下载(AC3)。"""
    monkeypatch.chdir(tmp_path)
    coordinator = GatedCoordinator(_available("8.0.0"))
    win = MainWindow(coordinator)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Apply)
    win._update_worker.start()
    try:
        win.navigate_to("about")
        win._on_update_checked(_available("8.0.0"))
        win._start_download()
        request = win._download_request
        assert request is not None
        _wait_until(lambda: coordinator.download_calls == 1)

        win.navigate_to("rename")
        app.processEvents()
        win.navigate_to("about")
        app.processEvents()

        assert win._download_request is request
        assert coordinator.download_calls == 1
        assert win._update_tab._progress.isHidden() is False
    finally:
        coordinator.gate.set()
        win._update_worker.quit()
        win._update_worker.wait(2000)


def test_repeated_download_clicks_single_transaction(app, monkeypatch, tmp_path):
    """下载进行中重复点击主动作不会提交第二次(仅一个有效请求,AC3)。"""
    monkeypatch.chdir(tmp_path)
    coordinator = GatedCoordinator(_available("8.0.0"))
    win = MainWindow(coordinator)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Apply)
    win._update_worker.start()
    try:
        win.navigate_to("about")
        win._on_update_checked(_available("8.0.0"))
        win._start_download()
        _wait_until(lambda: coordinator.download_calls == 1)
        win._start_download()  # 进行中重复点击

        assert coordinator.download_calls == 1
    finally:
        coordinator.gate.set()
        win._update_worker.quit()
        win._update_worker.wait(2000)


def test_lazy_constructed_business_tab_stays_locked_during_download(app, monkeypatch, tmp_path):
    """下载期间懒构造的业务页必须按锁状态禁用(审阅修复回归,#129 AC4)。"""
    monkeypatch.chdir(tmp_path)
    coordinator = GatedCoordinator(_available("8.0.0"))
    win = MainWindow(coordinator)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Apply)
    win._update_worker.start()
    try:
        win.navigate_to("about")
        win._on_update_checked(_available("8.0.0"))
        win._start_download()
        _wait_until(lambda: coordinator.download_calls == 1)

        assert win._mkdir_tab is None  # 尚未构造
        win.navigate_to("mkdir")  # 下载中切到未打开过的业务页
        app.processEvents()

        assert win._mkdir_tab is not None
        assert win._mkdir_tab.isEnabled() is False, "懒构造业务页在下载期间必须禁用"
        assert win._update_tab.isEnabled() is True
    finally:
        coordinator.gate.set()
        win._update_worker.quit()
        win._update_worker.wait(2000)


def test_uncertain_apply_result_shown_on_update_page(app, monkeypatch, tmp_path):
    """apply 阶段失败(结果不确定):页面如实呈现且不复原重试入口(审阅修复回归)。"""
    monkeypatch.chdir(tmp_path)
    coordinator = GatedCoordinator(_available("8.0.0"))
    win = MainWindow(coordinator)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Apply)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    win._update_worker.start()
    try:
        win.navigate_to("about")
        win._on_update_checked(_available("8.0.0"))
        win._start_download()
        request = win._download_request
        assert request is not None
        request.begin_apply()  # 已跨过不可取消边界
        win._on_update_applied(request, UpdateApplyResult(UpdateApplyStatus.FAILED, "接管结果未知"))

        assert "不确定" in win._update_tab._status_lbl.text()
        assert win._update_tab.btn_cancel_update.isHidden() is True
        # 不复原重试入口:防止重复提交
        assert win._update_tab.btn_check_update.isEnabled() is False
        assert win._update_tab.btn_download_update.isEnabled() is False
    finally:
        coordinator.gate.set()
        win._update_worker.quit()
        win._update_worker.wait(2000)


def test_update_page_lazy_construction_replays_active_download(app, monkeypatch, tmp_path):
    """页面晚于下载创建:构造后回放下载中状态与进度(AC3 覆盖缺口,审阅补测)。"""
    monkeypatch.chdir(tmp_path)
    win = MainWindow(CountingCoordinator(_available("8.0.0")))
    request = UpdateRequest()
    win._on_update_checked(_available("8.0.0"))
    win._download_request = request
    win._last_progress = 62
    win._set_business_tabs_locked(True)

    win.navigate_to("about")
    app.processEvents()

    assert win._update_tab._progress.isHidden() is False
    assert win._update_tab._progress.value() == 62
    assert win._update_tab.btn_cancel_update.isHidden() is False
    assert win._update_tab.btn_check_update.isEnabled() is False
    win._set_business_tabs_locked(False)
