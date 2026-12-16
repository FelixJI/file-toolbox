"""MainWindow 非业务分支与 Coordinator UI 集成补充测试。"""

import os
from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from file_toolbox.updater.coordinator import UpdateRequest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QMetaObject
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from file_toolbox.common.tool_registry import TOOL_SPECS, ToolCategory, ToolSpec
from file_toolbox.gui import main_window as mw_mod
from file_toolbox.gui.dialogs.mkdir_tab import BatchFolderCreatorDialog
from file_toolbox.gui.dialogs.rename_tab import FileRenamerDialog
from file_toolbox.gui.dialogs.replace_tab import ContentReplaceDialog
from file_toolbox.gui.main_window import MainWindow
from file_toolbox.updater import (
    UpdateApplyResult,
    UpdateApplyStatus,
    UpdateCheckResult,
    UpdateCheckStatus,
)


class LatestCoordinator:
    def check(self) -> UpdateCheckResult:
        return UpdateCheckResult(UpdateCheckStatus.LATEST)

    def download_and_apply(
        self,
        progress: Callable[[int], None] | None = None,
        *,
        request: UpdateRequest | None = None,
        before_apply: Callable[[], None] | None = None,
    ) -> UpdateApplyResult:
        return UpdateApplyResult(UpdateApplyStatus.FAILED, "no update")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def win(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    return MainWindow(LatestCoordinator())


def _materialize_all_pages(win):
    for spec in win._specs:
        win._ensure_page(spec.tool_id)


def test_history_button_opens_current_tab_history(win, monkeypatch):
    opened: list[str] = []

    class SpyDialog:
        def __init__(self, _history, tool, _parent=None):
            opened.append(tool)

        def exec(self):
            return 0

    monkeypatch.setattr("file_toolbox.gui.dialogs.history_dialog.HistoryDialog", SpyDialog)
    win.navigate_to("pdf")
    win._open_history_for_current_tab()
    assert opened == ["pdf"]


def test_history_button_disabled_on_about_page(win):
    win.navigate_to("about")
    assert win.btn_history.isEnabled() is False


def test_history_button_noop_on_about_page(win, monkeypatch):
    dialog = MagicMock()
    monkeypatch.setattr("file_toolbox.gui.dialogs.history_dialog.HistoryDialog", dialog)
    win.navigate_to("about")
    win._open_history_for_current_tab()
    dialog.assert_not_called()


def test_navigation_history_mapping(win):
    assert [spec.history_key for spec in win._specs] == [
        "rename",
        "mkdir",
        "pdf",
        "replace",
        "attendance",
        "invoice",
        "excel_merge",
        "pdf_sort",
        "plan_schedule",
        "markdown_convert",
        "document_batch",
        None,
    ]


def test_only_home_constructed_initially(win):
    """首屏仅有独立首页；未访问的工具不创建业务页或占位页。"""

    assert win._stack.currentWidget() is win._home
    assert win._navigation._home.isChecked() and not win.btn_history.isEnabled()
    assert win._page_containers == {} and win._rename_tab is None
    assert win._replace_tab is None
    assert win._update_tab is None
    assert win._about_tab is None
    assert win._stack.count() == 1
    labels = {item.text(0) for item in win._navigation._items.values()}
    assert labels == {
        "重命名",
        "建文件夹",
        "生成PDF",
        "内容替换",
        "考勤汇总",
        "发票识别",
        "Excel合并",
        "PDF排序",
        "计划排布",
        "Markdown转换",
        "文档整理",
    }
    assert win._navigation._about.accessibleName() == "关于与更新"


def test_lazy_tab_materialized_on_switch(win):
    """首次切换到未打开的工具才入栈，导航 ID 和高亮保持对应。"""

    assert win.navigate_to("replace")
    assert isinstance(win._replace_tab, ContentReplaceDialog)
    assert win._stack.count() == 2
    assert win._stack.currentWidget().widget() is win._replace_tab
    assert win._current_tool_id == "replace"
    assert win._navigation._items["replace"].isSelected()
    # 已构造的 Tab 不重复构造
    before = win._replace_tab
    win.navigate_to("rename")
    win.navigate_to("replace")
    assert win._replace_tab is before


def test_close_event_skips_unconstructed_lazy_tabs(win, monkeypatch):
    """存在未构造懒 Tab 时关闭主窗口:跳过未实例化 Tab,不抛错。"""

    assert win.navigate_to("rename")
    assert win._attendance_tab is None
    win.closeEvent(QCloseEvent())  # 不抛错即通过
    assert set(win._page_containers) == {"rename"}  # 关闭没有构造任何新页


def test_update_page_check_signal_wired_after_lazy_construction(win, monkeypatch):
    """更新页懒构造后 check_requested 信号正确连接到检查流程。"""

    starts: list[int] = []
    monkeypatch.setattr(win._update_worker, "start", lambda: starts.append(1))
    monkeypatch.setattr(win, "_trigger_check", lambda: None)
    win.navigate_to("about")
    assert win._update_tab is not None
    win._update_tab.btn_check_update.click()
    assert starts == [1]


def test_trigger_check_noop_when_worker_not_running(win, monkeypatch):
    invoked: list[int] = []
    monkeypatch.setattr(QMetaObject, "invokeMethod", lambda *_args: invoked.append(1))
    win._trigger_check()
    assert invoked == []


def test_on_check_requested_starts_worker(win, monkeypatch):
    starts: list[int] = []
    monkeypatch.setattr(win._update_worker, "start", lambda: starts.append(1))
    monkeypatch.setattr(win, "_trigger_check", lambda: None)
    win._on_check_requested()
    assert starts == [1]


def test_progress_clamps_to_percentage(win):
    _materialize_all_pages(win)
    win._download_request = UpdateRequest()
    win._on_update_progress(win._download_request, 140)
    assert win._update_tab._progress.value() == 100
    assert "校验" in win._update_tab._status_lbl.text()


def test_cancel_requests_worker_stop(win):
    _materialize_all_pages(win)
    win._update_worker = MagicMock()
    win._download_request = UpdateRequest()
    win._on_download_cancel()
    assert win._download_request is not None
    assert win._update_tab.btn_cancel_update.isEnabled() is False  # 等待结果期间禁用
    win._update_worker.cancel_download.assert_called_once_with(win._download_request)


def test_apply_started_quits_after_sdk_schedules_update(win, app, monkeypatch):
    """APPLY_STARTED 经真实 QThread.finished 后保存几何并退出。"""
    from PySide6.QtCore import QThread

    quits, settings_calls = [], []
    worker = QThread()
    win._update_worker = worker
    monkeypatch.setattr(QApplication, "quit", lambda: quits.append(1))
    monkeypatch.setattr("file_toolbox.common.settings.set", lambda k, v: settings_calls.append(k))
    worker.start()
    try:
        win._download_request = UpdateRequest()
        win._on_update_applied(
            win._download_request, UpdateApplyResult(UpdateApplyStatus.APPLY_STARTED)
        )
        assert quits == []
        assert worker.wait(2000)
        app.processEvents()
        app.processEvents()
        assert worker.isFinished()
        assert quits == [1]
        assert settings_calls == ["window/geometry"]
    finally:
        worker.quit()
        assert worker.wait(2000)


def test_apply_failure_warns_without_quitting(win, monkeypatch):
    warned: list[str] = []
    quit_calls: list[int] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, _title, message: warned.append(message),
    )
    monkeypatch.setattr(QApplication, "quit", lambda: quit_calls.append(1))
    win._download_request = UpdateRequest()
    win._on_update_applied(
        win._download_request, UpdateApplyResult(UpdateApplyStatus.FAILED, "network")
    )
    assert warned and quit_calls == []


def test_close_event_stops_update_worker(win, monkeypatch):
    worker = MagicMock()
    worker.isRunning.return_value = True
    win._update_worker = worker
    _materialize_all_pages(win)
    for tab in (
        win._rename_tab,
        win._mkdir_tab,
        win._pdf_tab,
        win._replace_tab,
        win._attendance_tab,
        win._invoice_tab,
        win._excel_merge_tab,
        win._pdf_sort_tab,
        win._plan_schedule_tab,
        win._markdown_tab,
        win._document_batch_tab,
        win._about_tab,
    ):
        monkeypatch.setattr(type(tab), "closeEvent", lambda self, event: None, raising=False)
    win.closeEvent(QCloseEvent())
    worker.quit.assert_called_once()
    worker.wait.assert_not_called()
    assert worker in win._closing_workers


def test_close_event_respects_attendance_pending_state(win, monkeypatch):
    _materialize_all_pages(win)
    for tab in (
        win._rename_tab,
        win._mkdir_tab,
        win._pdf_tab,
        win._replace_tab,
        win._excel_merge_tab,
        win._pdf_sort_tab,
        win._plan_schedule_tab,
        win._markdown_tab,
        win._document_batch_tab,
        win._invoice_tab,
        win._about_tab,
    ):
        monkeypatch.setattr(type(tab), "closeEvent", lambda self, event: None, raising=False)
    monkeypatch.setattr(type(win._attendance_tab), "closeEvent", lambda self, event: None)
    win._attendance_tab._task.close_pending = True
    event = QCloseEvent()
    win.closeEvent(event)
    assert event.isAccepted() is False
    win._attendance_tab._task.close_pending = False


def test_main_window_import_stays_light(tmp_path):
    """启动导入契约:构造首页后启动链不得拉入任何工具页及其重依赖。

    回归:dialogs 包 __init__ 曾顶层导入全部 8 个 Tab,首屏 Tab 构造会连带把
    pypdfium2+pypdf+chardet+cattrs(~440ms dev)全部带入启动链。子进程隔离
    验证,避免本会话已导入模块干扰。
    """
    import subprocess
    import sys
    from pathlib import Path

    import file_toolbox

    repo_root = Path(file_toolbox.__file__).resolve().parents[1]
    code = (
        "import os, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('FILE_TOOLBOX_NO_COM_DETECT', '1')\n"
        "from PySide6.QtWidgets import QApplication\n"
        "app = QApplication([])\n"
        "from file_toolbox.gui.main_window import MainWindow\n"
        "MainWindow()\n"
        "mods = sys.modules\n"
        "leaked = {m for m in mods\n"
        "          if m.split('.')[0] in {'pypdfium2', 'pypdf', 'chardet', 'cattrs', 'attr', 'PIL'}}\n"
        "leaked |= {m for m in mods\n"
        "           if m.startswith('file_toolbox.gui.dialogs.')}\n"
        "print(','.join(sorted(leaked)))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        check=True,
    )
    assert proc.stdout.strip() == "", f"启动链被污染: {proc.stdout.strip()}"


def test_tab_materialize_import_boundaries():
    """全页物化导入契约:构造十个 Tab 后不得拉入各页的纯能力型重依赖(Issue #124)。

    回归(旧实现必红):此前打开生成 PDF 页会顶层拉入 pdf_utils(pypdfium2+pypdf+
    PIL),内容替换页拉入 chardet,考勤/workers 聚合拉入 cattrs+attr——首切卡顿的
    直接来源。这些依赖现在只在对应能力真正使用时按需导入。
    子进程隔离验证(与 test_main_window_import_stays_light 同法)。
    """
    import subprocess
    import sys
    from pathlib import Path

    import file_toolbox

    repo_root = Path(file_toolbox.__file__).resolve().parents[1]
    code = (
        "import os, sys, tempfile\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('FILE_TOOLBOX_NO_COM_DETECT', '1')\n"
        "os.chdir(tempfile.mkdtemp(prefix='ftb-import-boundary-'))\n"
        "from PySide6.QtWidgets import QApplication\n"
        "app = QApplication([])\n"
        "from file_toolbox.gui.main_window import MainWindow\n"
        "win = MainWindow()\n"
        "for spec in win._specs: assert win.navigate_to(spec.tool_id)\n"
        "app.processEvents()\n"
        "mods = sys.modules\n"
        "leaked = {m for m in mods\n"
        "          if m.split('.')[0] in {'pypdfium2', 'pypdf', 'chardet',\n"
        "                                 'cattrs', 'attr', 'PIL'}}\n"
        "print(','.join(sorted(leaked)))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        check=True,
    )
    assert proc.stdout.strip() == "", f"页面构造链被重依赖污染: {proc.stdout.strip()}"


def test_rapid_tab_toggle_constructs_each_tab_once(app, monkeypatch, tmp_path):
    """快速往返切换(A→B→A、连点):每页至多构造一次,页序与标签不变(AC5)。"""
    monkeypatch.chdir(tmp_path)
    win = MainWindow(LatestCoordinator())
    items_before = dict(win._navigation._items)

    for _ in range(3):
        for tool_id in ("rename", "pdf", "attendance", "pdf", "rename", "plan_schedule", "pdf"):
            assert win.navigate_to(tool_id)
            app.processEvents()

    # 每个被访问页恰构造一次：总栈数量不因反复切换增长，导航结构不变。
    assert win._pdf_tab is not None and win._attendance_tab is not None
    assert win._plan_schedule_tab is not None
    pdf_first = win._pdf_tab
    assert win.navigate_to("pdf")
    app.processEvents()
    assert win._pdf_tab is pdf_first
    assert win._stack.count() == 5  # 首页 + 四个已访问工具。
    assert win._navigation._items == items_before
    assert win._current_tool_id == "pdf"


def test_tab_switch_responsive_during_slow_engine_probe(app, monkeypatch, tmp_path):
    """慢引擎探测(注入 2s)期间切页可用、心跳最大间隔≤250ms(AC3)。

    真实事件循环 + 真实探测线程(仅替换注册表探测边界);期间用户应能切至
    其它可用页,GUI 心跳不出现 >250ms 的空窗;探测完成后 PDF 页引擎 label
    到达终态(#123 信号桥语义)。
    """
    import threading
    import time

    from PySide6.QtCore import QTimer

    from file_toolbox.core.batch_pdf.engine_manager import (
        EngineManager,
        KindAvailability,
        ProbeState,
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FILE_TOOLBOX_NO_COM_DETECT", raising=False)
    EngineManager._cached_engines = None
    EngineManager._cache_source = None
    EngineManager._flight_subscribers = None

    release = threading.Event()

    def slow_probe(prog_id: str) -> bool:
        release.wait(timeout=10)
        return prog_id == "Word.Application"

    monkeypatch.setattr(EngineManager, "_probe_registry", staticmethod(slow_probe))
    # 按类型的结论固定为 MS Office 三类可用:真实注册表随机器而异,终态文案须确定
    monkeypatch.setattr(
        EngineManager,
        "kind_availability",
        lambda self, kind, refresh=False, engines=None: KindAvailability(
            kind, ProbeState.AVAILABLE, "office"
        ),
    )

    win = MainWindow(LatestCoordinator())
    heartbeats: list[float] = []

    def _beat() -> None:
        heartbeats.append(time.monotonic())

    beat = QTimer()
    beat.setInterval(50)
    beat.timeout.connect(_beat)
    beat.start()

    # 切到 PDF 页(触发构造 + 异步探测被阻塞 2s),随后立即切走再切回
    assert win.navigate_to("pdf")
    app.processEvents()
    assert win._current_tool_id == "pdf"
    switch_costs = []
    for tool_id in ("rename", "attendance", "rename", "pdf"):
        s0 = time.monotonic()
        assert win.navigate_to(tool_id)
        app.processEvents()
        switch_costs.append(time.monotonic() - s0)
        assert win._current_tool_id == tool_id, f"探测期间应能切至页 {tool_id}"

    # 阻塞期间持续运转事件循环约 2s,收心跳样本
    blocked_deadline = time.monotonic() + 2.0
    while time.monotonic() < blocked_deadline:
        app.processEvents()
        time.sleep(0.01)

    release.set()
    done_deadline = time.monotonic() + 5
    while time.monotonic() < done_deadline:
        app.processEvents()
        label = win._pdf_tab.ui.label_engine_info.text()
        if label != "正在检测可用引擎...":
            break
        time.sleep(0.01)

    gaps = [b - a for a, b in zip(heartbeats, heartbeats[1:], strict=False)]
    max_gap_ms = max(gaps) * 1000 if gaps else 0.0
    assert max_gap_ms <= 250.0, f"GUI 心跳最大间隔 {max_gap_ms:.0f}ms 超过 250ms 预算"
    assert max(switch_costs) <= 0.25, "探测期间单次切页应在 250ms 内完成"
    assert win._pdf_tab.ui.label_engine_info.text() == (
        "已检测到 MS Office: Word/Excel/PowerPoint；预检结论,实际以执行结果为准"
    )

    beat.stop()
    EngineManager._cached_engines = None
    EngineManager._cache_source = None
    EngineManager._flight_subscribers = None


def test_geometry_roundtrip_persists_across_sessions(app, monkeypatch, tmp_path):
    """关闭主窗口保存几何,下次启动恢复同一尺寸。"""
    monkeypatch.chdir(tmp_path)
    from file_toolbox.common import settings

    win = MainWindow(LatestCoordinator())
    win.resize(640, 480)
    win.closeEvent(QCloseEvent())
    blob = settings.get("window/geometry")
    assert isinstance(blob, str) and blob

    win2 = MainWindow(LatestCoordinator())
    assert (win2.width(), win2.height()) == (640, 480)


def test_default_geometry_fits_screen_without_settings(app, monkeypatch, tmp_path):
    """无保存记录时按屏幕可视区自适应,高度不超过默认上限 640。"""
    monkeypatch.chdir(tmp_path)
    win = MainWindow(LatestCoordinator())
    avail = win._available_geometry()
    assert win.width() <= avail.width()
    assert win.height() <= min(640, avail.height())


def test_corrupt_geometry_falls_back_to_default(app, monkeypatch, tmp_path):
    """损坏的几何记录按无记录处理,不抛错并回退默认尺寸。"""
    monkeypatch.chdir(tmp_path)
    from file_toolbox.common import settings

    settings.set("window/geometry", "!!!这不是合法的base64###")
    win = MainWindow(LatestCoordinator())
    assert win.height() <= 640


def test_window_min_height_not_pinned_by_tabs(app, monkeypatch, tmp_path):
    """布局回归:全部 Tab 构造后主窗口最小高度不再被钉到 ~963px。

    曾由 PDF 页显式 setMinimumSize(800×600) 与关于页 886px 最小高度叠加导致,
    小屏/高分屏缩放下窗口无法缩小到屏幕内。
    """
    win = MainWindow(LatestCoordinator())
    _materialize_all_pages(win)
    assert win._pdf_tab is not None and win._pdf_tab.minimumSize().isEmpty()
    assert win.minimumSizeHint().height() < 700


def test_about_tab_content_scrollable(app):
    """关于页内容包在 QScrollArea 中:页最小尺寸由滚动区而非内容总高度决定。"""
    from PySide6.QtWidgets import QScrollArea

    from file_toolbox.gui.dialogs.about_tab import AboutTab

    tab = AboutTab()
    assert tab.findChild(QScrollArea) is not None
    assert tab.minimumSizeHint().height() < 300


def test_run_gui_creates_and_shows_window(monkeypatch, tmp_path):
    import sys

    from file_toolbox.gui.single_instance import SingleInstanceGuard

    # 恒为主实例:本机若恰有同数据根的 GUI 在跑,真实守卫会把本测试导向
    # secondary 早退分支,窗口断言随之失败 —— 单例行为另由 test_single_instance 覆盖。
    monkeypatch.setattr(SingleInstanceGuard, "acquire", lambda self: True)
    modes: list[str] = []
    shown: list[int] = []
    fake_window = MagicMock()
    fake_window.show.side_effect = lambda: shown.append(1)
    monkeypatch.setattr(mw_mod, "MainWindow", lambda: fake_window)
    monkeypatch.setattr(
        mw_mod, "configure_logging", lambda *, mode: modes.append(mode) or tmp_path / "log"
    )
    real_app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(real_app, "exec", lambda: 0)
    exited: list[int] = []
    monkeypatch.setattr(sys, "exit", lambda code=0: exited.append(code))
    mw_mod.run_gui()
    assert modes == ["gui"]
    assert shown == [1]
    assert exited == [0]


# ---------------------------------------------------------------------------
# 更新检查回显与下载发起(关于页手动检查 → banner → 进度对话框)
# ---------------------------------------------------------------------------


class _FakeMetaObject:
    invoke_calls: list[tuple] = []

    @staticmethod
    def invokeMethod(*args, **kwargs):
        _FakeMetaObject.invoke_calls.append(args)


def _materialize_about(win):
    _materialize_all_pages(win)
    assert win._about_tab is not None
    return win._about_tab


def _materialize_update_page(win):
    win.navigate_to("about")
    assert win._update_tab is not None
    return win._update_tab


def test_on_update_checked_auto_result_reaches_update_page(win):
    """自动/手动统一状态:自动检查结果同样回显已构造的更新页(#128 AC2)。"""
    page = _materialize_update_page(win)

    win._on_update_checked(UpdateCheckResult(UpdateCheckStatus.AVAILABLE, version="9.9.9"))

    assert "9.9.9" in page._status_lbl.text()
    assert page.btn_download_update.isHidden() is False


def test_on_update_checked_requires_constructed_update_page(win):
    win._update_tab = None

    win._on_update_checked(UpdateCheckResult(UpdateCheckStatus.LATEST))  # 防御路径不抛异常


@pytest.mark.parametrize(
    ("status", "version", "expected_kind"),
    [
        (UpdateCheckStatus.AVAILABLE, "9.9.9", "available"),
        (UpdateCheckStatus.FAILED, None, "failed"),
        (UpdateCheckStatus.LATEST, None, "latest"),
    ],
)
def test_on_update_checked_displays_manual_results(win, status, version, expected_kind):
    displayed: list[UpdateCheckResult] = []
    page = _materialize_update_page(win)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(page, "display_check_result", lambda r: displayed.append(r))
        win._on_update_checked(UpdateCheckResult(status, version=version))

    # 更新页统一以完整结果对象驱动展示(#128 单一状态入口)
    assert [r.status for r in displayed] == [status]
    assert displayed[0].version == version


def test_start_download_without_pending_update_is_noop(win, monkeypatch):
    win._pending_update = None
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: (_ for _ in ()).throw(AssertionError("无待更新版本不应弹确认")),
    )

    win._start_download()


def test_start_download_declined_does_not_dispatch(win, monkeypatch):
    _materialize_update_page(win)
    win._pending_update = UpdateCheckResult(UpdateCheckStatus.AVAILABLE, version="9.9.9")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)

    win._start_download()

    assert win._download_request is None
    assert win._update_worker._active_request is None
    assert win._update_tab._progress.isHidden() is True


def test_start_download_confirmed_dispatches_to_update_page(win, monkeypatch):
    assert win.navigate_to("rename")
    _materialize_update_page(win)
    win._pending_update = UpdateCheckResult(UpdateCheckStatus.AVAILABLE, version="9.9.9")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Apply)

    try:
        win._start_download()

        assert win._update_worker._active_request is win._download_request
        assert win._download_request is not None
        # 进度与取消承载在更新页内,业务页锁定而更新页可用
        assert win._update_tab._progress.isHidden() is False
        assert win._update_tab.btn_cancel_update.isHidden() is False
        assert "下载" in win._update_tab._status_lbl.text()
        assert win._rename_tab.isEnabled() is False
        assert win._update_tab.isEnabled() is True
    finally:
        if win._download_request is not None:
            win._update_worker._active_request = None
            win._download_request = None
            win._set_business_tabs_locked(False)


def test_on_download_requested_ensures_worker_and_starts_download(win, monkeypatch):
    """关于页"立即更新":worker 未运行时启动,并复用 _start_download。"""
    starts: list[int] = []
    downloads: list[int] = []
    monkeypatch.setattr(win._update_worker, "start", lambda: starts.append(1))
    monkeypatch.setattr(win._update_worker, "isRunning", lambda: False)
    monkeypatch.setattr(win, "_start_download", lambda: downloads.append(1))

    win._on_download_requested()

    assert starts == [1]
    assert downloads == [1]


def test_update_page_lazy_construction_receives_pending_update(win):
    """自动检查先发现新版、用户之后才打开更新页 → 构造后补显新版提示。"""
    win._on_update_checked(
        UpdateCheckResult(UpdateCheckStatus.AVAILABLE, version="9.9.9", release_notes="- 新功能")
    )
    page = _materialize_update_page(win)
    assert page.btn_download_update.isHidden() is False
    assert "9.9.9" in page._status_lbl.text()
    assert "新功能" in page._notes_view.toPlainText()


def test_download_cancel_restores_retry_only_after_result(win):
    """已接受取消后等待请求结束,不能立刻排入第二轮下载。"""
    win._pending_update = UpdateCheckResult(UpdateCheckStatus.AVAILABLE, version="9.9.9")
    page = _materialize_update_page(win)
    win._update_banner.hide()
    win._update_worker = MagicMock()

    win._download_request = UpdateRequest()
    win._on_download_cancel()

    assert win._download_request is not None
    assert page.btn_cancel_update.isEnabled() is False  # 等待结果期间不可重复取消
    assert win._update_banner.isHidden() is True
    win._on_update_applied(win._download_request, UpdateApplyResult(UpdateApplyStatus.CANCELLED))
    assert win._update_banner.isHidden() is False
    assert page.btn_download_update.isEnabled() is True
    assert page.btn_check_update.isEnabled() is True


def test_apply_cancelled_result_neither_warns_nor_quits(win, monkeypatch):
    warned: list[str] = []
    quits: list[int] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, message="": warned.append(message))
    monkeypatch.setattr(QApplication, "quit", lambda: quits.append(1))

    win._download_request = UpdateRequest()
    win._on_update_applied(win._download_request, UpdateApplyResult(UpdateApplyStatus.CANCELLED))

    assert warned == [] and quits == []


def test_shutdown_survives_update_worker_close_failure(win, monkeypatch):
    quits: list[int] = []

    class BrokenWorkerStub:
        def isRunning(self) -> bool:
            raise RuntimeError("worker already gone")

        def quit(self) -> None:
            raise AssertionError("isRunning 失败后不应继续操作 worker")

    monkeypatch.setattr(QApplication, "quit", lambda: quits.append(1))
    monkeypatch.setattr("file_toolbox.common.settings.set", lambda key, value: None)
    win._update_worker = BrokenWorkerStub()  # type: ignore[assignment]

    win._download_request = UpdateRequest()
    win._on_update_applied(
        win._download_request, UpdateApplyResult(UpdateApplyStatus.APPLY_STARTED)
    )

    assert quits == []  # 未能确认线程状态时不能直接退出


def test_update_progress_from_stale_request_is_noop(win):
    """旧请求的进度不得触碰当前更新页展示。"""
    page = _materialize_update_page(win)
    win._download_request = UpdateRequest()
    stale = UpdateRequest()
    win._on_update_progress(stale, 90)
    assert page._progress.value() == -1  # Qt 进度条初值;未被旧请求触碰
    assert "校验" not in page._status_lbl.text()


def test_update_progress_partial_value_keeps_download_label(win):
    page = _materialize_update_page(win)

    win._download_request = UpdateRequest()
    win._on_update_progress(win._download_request, 45)

    assert page._progress.value() == 45
    assert "校验" not in page._status_lbl.text()  # 未到 100% 不切换为校验提示


def test_close_event_survives_update_worker_quit_failure(win):
    worker = MagicMock()
    worker.isRunning.return_value = True
    worker.quit.side_effect = RuntimeError("quit failed")
    win._update_worker = worker
    event = QCloseEvent()

    win.closeEvent(event)

    worker.quit.assert_called_once()
    assert event.isAccepted() is False


def test_main_window_preserves_pending_schedule_worker(win, monkeypatch):
    from PySide6.QtWidgets import QWidget

    class PendingSchedule(QWidget):
        close_pending = False

        def closeEvent(self, event):
            self.close_pending = True
            event.ignore()

    tab = PendingSchedule(win)
    win._plan_schedule_tab = tab
    monkeypatch.setattr(win, "_persist_window_geometry", lambda: None)
    event = QCloseEvent()
    win.closeEvent(event)
    assert not event.isAccepted()
    assert tab.close_pending


@pytest.mark.parametrize("failures", [1, 2])
def test_lazy_factory_failure_keeps_registration_and_allows_retry(win, monkeypatch, failures):
    assert win.navigate_to("rename")
    calls = []
    prior = win._stack.currentWidget()
    original = mw_mod.create_tab

    def factory(spec):
        assert spec.tool_id == "mkdir"
        calls.append(spec.tool_id)
        if len(calls) <= failures:
            raise RuntimeError("temporary tab failure")
        return original(spec)

    monkeypatch.setattr(mw_mod, "create_tab", factory)
    for _ in range(failures):
        assert not win.navigate_to("mkdir")
        assert "temporary tab failure" in win.statusBar().currentMessage()
        assert "mkdir" not in win._page_containers and win._mkdir_tab is None
        assert win._stack.currentWidget() is prior and win._stack.count() == 2
        assert win._navigation._items["rename"].isSelected()
        assert not win._navigation._items["mkdir"].isSelected()
    assert win.navigate_to("mkdir")
    tab = win._mkdir_tab
    assert tab is not None and win._stack.currentWidget().widget() is tab
    assert win._navigation._items["mkdir"].isSelected()
    assert win.navigate_to("mkdir")
    assert calls == ["mkdir"] * (failures + 1) and win._mkdir_tab is tab


def test_failed_navigation_keeps_current_history_then_switches_on_retry(win, monkeypatch):
    assert win.navigate_to("rename")
    original = mw_mod.create_tab
    opened = []

    def broken(spec):
        raise RuntimeError("temporary tab failure")

    class SpyDialog:
        def __init__(self, _history, tool, _parent):
            opened.append(tool)

        def exec(self):
            return 0

    monkeypatch.setattr(mw_mod, "create_tab", broken)
    monkeypatch.setattr("file_toolbox.gui.dialogs.history_dialog.HistoryDialog", SpyDialog)
    assert not win.navigate_to("mkdir")
    assert "temporary tab failure" in win.statusBar().currentMessage()
    assert win.btn_history.isEnabled() and win._mkdir_tab is None
    win.btn_history.click()
    monkeypatch.setattr(mw_mod, "create_tab", original)
    assert win.navigate_to("mkdir")
    assert win.btn_history.isEnabled() and win._mkdir_tab is not None
    win.btn_history.click()
    assert opened == ["rename", "mkdir"]
    assert "temporary tab failure" not in win.statusBar().currentMessage()


@pytest.mark.parametrize("failed_tab_first", [False, True])
@pytest.mark.parametrize("update_state", ["uncertain", "cancelling", "applying"])
def test_tab_switch_preserves_update_message(win, monkeypatch, failed_tab_first, update_state):
    if failed_tab_first:

        def broken(spec):
            raise RuntimeError("temporary tab failure")

        with monkeypatch.context() as patch:
            patch.setattr(mw_mod, "create_tab", broken)
            assert not win.navigate_to("mkdir")
    request = UpdateRequest()
    win._download_request = request
    if update_state == "cancelling":
        monkeypatch.setattr(win._update_worker, "cancel_download", lambda _request: True)
        win._on_download_cancel()
        expected = "正在取消"
    else:
        request.begin_apply()
        if update_state == "uncertain":
            monkeypatch.setattr(QMessageBox, "warning", lambda *_args: None)
            win._on_update_applied(
                request, UpdateApplyResult(UpdateApplyStatus.FAILED, "apply failed")
            )
            expected = "不确定"
        else:
            win._on_update_applying(request)
            expected = "正在应用"
    message = win.statusBar().currentMessage()
    assert expected in message
    win.navigate_to("rename" if failed_tab_first else "mkdir")
    assert win.statusBar().currentMessage() == message
    assert win._download_request is request


@pytest.mark.parametrize("update_state", ["uncertain", "cancelling", "applying"])
def test_failed_tab_restores_preexisting_update_message(win, monkeypatch, update_state):
    assert win.navigate_to("rename")
    request = UpdateRequest()
    win._download_request = request
    if update_state == "cancelling":
        monkeypatch.setattr(win._update_worker, "cancel_download", lambda _request: True)
        win._on_download_cancel()
    else:
        request.begin_apply()
        if update_state == "uncertain":
            monkeypatch.setattr(QMessageBox, "warning", lambda *_args: None)
            win._on_update_applied(
                request, UpdateApplyResult(UpdateApplyStatus.FAILED, "apply failed")
            )
        else:
            win._on_update_applying(request)
    message = win.statusBar().currentMessage()

    def broken(spec):
        raise RuntimeError("temporary tab failure")

    with monkeypatch.context() as patch:
        patch.setattr(mw_mod, "create_tab", broken)
        assert not win.navigate_to("mkdir")
        assert "temporary tab failure" in win.statusBar().currentMessage()
        # 第二个页面也失败时，不能把第一次错误当成要恢复的更新状态。
        assert not win.navigate_to("pdf")
        assert win.navigate_to("rename")
        assert win.statusBar().currentMessage() == message
        assert win._download_request is request
    assert win.navigate_to("mkdir")
    assert win.statusBar().currentMessage() == message


# ---------------------------------------------------------------------------
# 统一工具登记驱动:插入/重排 fixture 工具验证导航、历史、锁定与收尾
# 不依赖数字索引或平行列表(Issue #138 AC1)
# ---------------------------------------------------------------------------


def _fixture_spec() -> ToolSpec:
    """仅测试使用的业务工具:复用轻量 mkdir 页实现,证明登记一行即可接入。"""
    return ToolSpec(
        tool_id="fixture_tool",
        label="夹具工具",
        capability="夹具工具",
        gui_module="file_toolbox.gui.dialogs.mkdir_tab",
        gui_class="BatchFolderCreatorDialog",
        attr="_fixture_tab",
        category=ToolCategory.BUSINESS,
        history_key="fixture_tool",
    )


def test_fixture_insertion_keeps_update_navigation_by_stable_id(app, monkeypatch, tmp_path):
    """插入业务工具后:关于页(内嵌更新面板)按稳定 ID 定位,历史按钮/页面顺序随登记变化。"""
    monkeypatch.chdir(tmp_path)
    specs = list(TOOL_SPECS)
    specs.insert(3, _fixture_spec())
    win = MainWindow(LatestCoordinator(), specs=specs)

    assert len(win._navigation._items) == 12
    assert win._navigation._items["fixture_tool"].text(0) == "夹具工具"
    assert win._spec_by_id["fixture_tool"].history_key == "fixture_tool"
    # 关于页被顺延，导航仍按 ID 命中。
    win._open_update_page()
    assert win._current_tool_id == "about" and win._navigation._about.isChecked()
    assert win.btn_history.isEnabled() is False
    assert win.navigate_to("fixture_tool")
    assert isinstance(win._fixture_tab, BatchFolderCreatorDialog)
    assert win.btn_history.isEnabled() is True


def test_fixture_history_opens_registered_tool(app, monkeypatch, tmp_path):
    """历史按钮对应登记的实际工具:fixture 页打开 fixture_tool 历史。"""
    monkeypatch.chdir(tmp_path)
    specs = list(TOOL_SPECS)
    specs.insert(0, _fixture_spec())
    win = MainWindow(LatestCoordinator(), specs=specs)
    opened: list[str] = []

    class SpyDialog:
        def __init__(self, _history, tool, _parent=None):
            opened.append(tool)

        def exec(self):
            return 0

    monkeypatch.setattr("file_toolbox.gui.dialogs.history_dialog.HistoryDialog", SpyDialog)
    assert win.navigate_to("fixture_tool")
    assert win._current_tool_id == "fixture_tool"
    win._open_history_for_current_tab()
    assert opened == ["fixture_tool"]


def test_fixture_tab_locked_and_lazy_locked_by_registry(app, monkeypatch, tmp_path):
    """业务锁覆盖 fixture 页:已构造页禁用,下载期间懒构造页也按锁初始化(AC4)。"""
    monkeypatch.chdir(tmp_path)
    specs = list(TOOL_SPECS)
    specs.insert(3, _fixture_spec())

    # 已构造后加锁 → 解锁
    win = MainWindow(LatestCoordinator(), specs=specs)
    assert win.navigate_to("fixture_tool")
    win._set_business_tabs_locked(True)
    assert win._fixture_tab.isEnabled() is False
    win._set_business_tabs_locked(False)
    assert win._fixture_tab.isEnabled() is True

    # 锁定期间懒构造 → 构造即禁用,系统页不受影响
    win._home.restore.setChecked(False)
    win2 = MainWindow(LatestCoordinator(), specs=specs)
    assert win2._fixture_tab is None
    win2._set_business_tabs_locked(True)
    assert win2.navigate_to("fixture_tool")
    assert win2._fixture_tab is not None and win2._fixture_tab.isEnabled() is False
    win2._open_update_page()
    assert win2._update_tab is not None and win2._update_tab.isEnabled() is True


def test_fixture_tab_participates_in_shutdown(app, monkeypatch, tmp_path):
    """关闭收尾来自登记:已实例化 fixture 页的 closeEvent 被调用(AC1)。"""
    monkeypatch.chdir(tmp_path)
    specs = list(TOOL_SPECS)
    specs.insert(3, _fixture_spec())
    win = MainWindow(LatestCoordinator(), specs=specs)
    assert win.navigate_to("fixture_tool")
    assert win._fixture_tab is not None
    calls = []
    monkeypatch.setattr(type(win._fixture_tab), "closeEvent", lambda self, event: calls.append(1))
    win.closeEvent(QCloseEvent())
    assert calls == [1]


def test_system_pages_relocated_still_wired_by_stable_id(app, monkeypatch, tmp_path):
    """关于页移到不同位置后仍按稳定 ID 接线:导航/历史/锁定/更新面板全部正确(AC1)。"""
    from file_toolbox.gui.dialogs.about_tab import AboutTab

    monkeypatch.chdir(tmp_path)
    specs = list(TOOL_SPECS)
    about = next(s for s in specs if s.tool_id == "about")
    specs.remove(about)
    specs.insert(1, about)  # 关于页(内嵌更新面板)挪到重命名登记之后
    win = MainWindow(LatestCoordinator(), specs=specs)

    # 从业务页出发，验证底部与更新入口仍可到达关于页。
    assert win.navigate_to("rename")
    assert win._current_tool_id == "rename"
    assert isinstance(win._rename_tab, FileRenamerDialog)
    assert "about" not in win._navigation._items

    win._navigation._about.click()
    assert isinstance(win._about_tab, AboutTab)
    assert win._update_tab is win._about_tab.update_panel
    assert win.btn_history.isEnabled() is False
    win.navigate_to("rename")
    win._open_update_page()
    assert win._current_tool_id == "about"

    # 业务锁分类不随位置漂移:业务页禁用,关于页(含更新面板)保持可用
    win._set_business_tabs_locked(True)
    assert win._rename_tab.isEnabled() is False
    assert win._about_tab.isEnabled() is True and win._update_tab.isEnabled() is True


def test_unopened_fixture_tab_survives_business_scan_and_close(app, monkeypatch, tmp_path):
    """未打开的 fixture 页:登记属性已初始化为 None,业务检查/关闭不抛错(AC1/AC4)。"""
    monkeypatch.chdir(tmp_path)
    specs = list(TOOL_SPECS)
    specs.insert(3, _fixture_spec())
    win = MainWindow(LatestCoordinator(), specs=specs)
    assert win._fixture_tab is None
    assert win._running_business_workers() == []
    event = QCloseEvent()
    win.closeEvent(event)  # 不抛 AttributeError,且不把未构造页当作待收尾实例
    assert event.isAccepted()


def test_default_window_uses_production_registry(win):
    """未注入 specs 时使用生产登记:属性/顺序与登记一致。"""
    assert win._specs == TOOL_SPECS
    assert {key: item.text(0) for key, item in win._navigation._items.items()} == {
        spec.tool_id: spec.label for spec in TOOL_SPECS if spec.category is ToolCategory.BUSINESS
    }
    assert win._spec_by_id["about"].category is ToolCategory.SYSTEM
