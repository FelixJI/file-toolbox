"""File Toolbox 主窗口：侧栏导航、惰性页面工作区和应用生命周期。"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QByteArray, QEvent, QMetaObject, QObject, QRect, Qt, QThread, QTimer
from PySide6.QtGui import (
    QCloseEvent,
    QGuiApplication,
    QKeyEvent,
    QKeySequence,
    QResizeEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.logging_config import configure_logging
from file_toolbox.common.metadata import runtime_version
from file_toolbox.common.paths import current_data_root_policy, use_data_root_policy
from file_toolbox.common.runtime import is_packaged_runtime
from file_toolbox.common.tool_registry import (
    ABOUT_TOOL_ID,
    TOOL_SPECS,
    ToolCategory,
    ToolSpec,
)
from file_toolbox.gui.freeze_watchdog import FreezeWatchdog
from file_toolbox.gui.home_page import HomePage
from file_toolbox.gui.home_preferences import HomePreferences
from file_toolbox.gui.tab_factory import create_tab
from file_toolbox.gui.task_lifecycle import TaskLifecycle, TaskSnapshot
from file_toolbox.gui.tool_navigation import ToolNavigation
from file_toolbox.gui.updater_widget import UpdateBanner, UpdateWorker
from file_toolbox.updater import create_update_coordinator
from file_toolbox.updater.coordinator import UpdateCoordinator, UpdateRequest
from file_toolbox.updater.models import (
    UpdateApplyResult,
    UpdateApplyStatus,
    UpdateCheckResult,
    UpdateCheckStatus,
)

if TYPE_CHECKING:
    # QApplication 仅在 run_gui 的 selftest 驱动签名标注中使用,运行时导入仍在函数内。
    from PySide6.QtWidgets import QApplication

    # Tab 类仅在类型标注中使用;运行时导入延迟到 gui.tab_factory 懒工厂,
    # 避免 dialogs 包(及其重依赖 pypdfium2/pypdf/chardet/cattrs)进入启动链。
    from file_toolbox.core.pdf_sort.types import PdfFileVersion
    from file_toolbox.gui.dialogs.about_tab import AboutTab
    from file_toolbox.gui.dialogs.attendance_tab import AttendanceTab
    from file_toolbox.gui.dialogs.excel_merge_tab import ExcelMergeTab
    from file_toolbox.gui.dialogs.invoice_tab import InvoiceTab
    from file_toolbox.gui.dialogs.markdown_tab import MarkdownConvertTab
    from file_toolbox.gui.dialogs.mkdir_tab import BatchFolderCreatorDialog
    from file_toolbox.gui.dialogs.pdf_sort_tab import PdfSortTab
    from file_toolbox.gui.dialogs.pdf_tab import PDFGeneratorDialog
    from file_toolbox.gui.dialogs.plan_schedule_tab import PlanScheduleTab
    from file_toolbox.gui.dialogs.rename_tab import FileRenamerDialog
    from file_toolbox.gui.dialogs.replace_tab import ContentReplaceDialog
    from file_toolbox.gui.dialogs.update_tab import UpdateTab
    from file_toolbox.gui.settings_page import SettingsPage
    from file_toolbox.gui.task_center import TaskCenter

_logger = logging.getLogger(__name__)

# 窗口几何持久化 key(settings.json):base64(saveGeometry)。
_GEOMETRY_KEY = "window/geometry"
# 设置页的导航 ID:不在登记表中,不参与历史、收藏或启动恢复。
_SETTINGS_ID = "settings"


def _construct_page(spec: ToolSpec) -> QWidget:
    """维持首切构造耗时日志；重依赖仍由页面按需导入。"""
    t0 = time.perf_counter()
    page = create_tab(spec)
    _logger.debug(
        "页面构造完成 tool=%s 耗时=%.0fms", spec.tool_id, (time.perf_counter() - t0) * 1000
    )
    return page


class MainWindow(QMainWindow):
    """按 tool_id 管理页面；导航控件只负责呈现与发出请求。"""

    def __init__(
        self,
        coordinator: UpdateCoordinator | None = None,
        *,
        specs: Sequence[ToolSpec] | None = None,
    ) -> None:
        """coordinator 可注入测试替身;specs 可注入 fixture 登记(测试缝隙)。"""
        super().__init__()
        self.setWindowTitle("File Toolbox")
        self._specs = tuple(TOOL_SPECS if specs is None else specs)
        self._spec_by_id = {spec.tool_id: spec for spec in self._specs}
        self._business_ids = {
            spec.tool_id for spec in self._specs if spec.category is ToolCategory.BUSINESS
        }
        self._page_containers: dict[str, QWidget] = {}
        self._current_tool_id: str | None = None
        self._search_return_tool_id: str | None = None
        self._search_return_to_tasks = False
        self._tasks_return_tool_id: str | None = None
        self._task_center: TaskCenter | None = None
        self._session_tasks: dict[int, TaskSnapshot] = {}
        self._active_session_tasks: dict[int, TaskSnapshot] = {}
        self._home_preferences = HomePreferences()
        self._home_preferences_writable = False
        self._navigating = False
        self._history = JsonHistoryStore()
        self._tab_error_message: str | None = None
        self._status_before_tab_error = ""
        self._rename_tab: FileRenamerDialog | None = None
        self._mkdir_tab: BatchFolderCreatorDialog | None = None
        self._pdf_tab: PDFGeneratorDialog | None = None
        self._replace_tab: ContentReplaceDialog | None = None
        self._attendance_tab: AttendanceTab | None = None
        self._invoice_tab: InvoiceTab | None = None
        self._excel_merge_tab: ExcelMergeTab | None = None
        self._pdf_sort_tab: PdfSortTab | None = None
        self._plan_schedule_tab: PlanScheduleTab | None = None
        self._markdown_tab: MarkdownConvertTab | None = None
        self._update_tab: UpdateTab | None = None
        self._about_tab: AboutTab | None = None
        self._settings_page: SettingsPage | None = None
        # 登记驱动的实例槽:每个登记属性先置 None(含 fixture/新增工具),业务
        # 检查/关闭收尾按登记遍历时,未构造页面不会因缺属性抛 AttributeError;
        # 已知属性保留上方静态类型声明。
        for spec in self._specs:
            setattr(self, spec.attr, None)
        self._closing_workers: set[QThread] = set()
        self._cleaned_pages: set[QWidget] = set()
        self._restart_pending = False
        self._close_requested = False
        self._close_retry_scheduled = False
        self._close_finished = False
        self._build_workspace()
        self._restore_window_geometry()
        self._navigation.adapt_to_width(self.width())
        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("就绪")

        # --- 自更新:状态栏 banner + 后台 worker(仅便携 exe 形态启用检查) ---
        self._update_banner = UpdateBanner()
        self.statusBar().addPermanentWidget(self._update_banner)
        # 每轮检查经工厂读取更新源配置。
        # ContextVar 不随线程继承:工厂在 worker 线程执行,须用主线程捕获的
        # 数据根 policy 重新进入上下文,否则会落到 cwd 的 CLI 数据根。
        # 注入 coordinator(测试)时工厂复用注入实例,保持测试缝隙不变。
        if coordinator is None:
            data_root_policy = current_data_root_policy()

            def _fresh_coordinator() -> UpdateCoordinator:
                with use_data_root_policy(data_root_policy):
                    return create_update_coordinator()

            initial_coordinator = _fresh_coordinator()
            coordinator_factory = _fresh_coordinator
        else:
            initial_coordinator = coordinator
            coordinator_factory = lambda: coordinator  # noqa: E731 — 闭包绑定参数
        self._update_worker = UpdateWorker(
            initial_coordinator, coordinator_factory=coordinator_factory
        )
        self._update_worker.progress.connect(self._on_update_progress)
        self._update_worker.applying.connect(self._on_update_applying)
        self._update_worker.applied.connect(self._on_update_applied)
        self._update_banner.clicked.connect(self._open_update_page)
        self._pending_update: UpdateCheckResult | None = None
        self._last_check: UpdateCheckResult | None = None
        self._check_in_flight = False
        self._check_revision = 0
        self._download_request: UpdateRequest | None = None
        self._finished_download: UpdateRequest | None = None
        self._cancelling_download: UpdateRequest | None = None
        self._last_progress: int = 0
        self._startup_outcome = ""
        self._business_tabs_locked = False

        self._update_worker.checked.connect(self._on_update_checked)

        # 先完成原有的必需设置读取（几何、更新代理、对账），再读可选首页偏好。
        # 全局 I/O 故障仍在原边界传播，不重复等待设置锁，也不绕过代理设置。
        self._report_update_outcome()
        self._load_home_preferences()

        if is_packaged_runtime():
            # 仅打包产物(Nuitka/Velopack)形态自动检查;开发态仍可从关于页手动检查。
            # 不能只看 sys.frozen:Nuitka standalone 不设置它,便携包曾因此
            # 被当成开发态,自动检查从未运行。
            self._update_worker.start()
            QTimer.singleShot(0, self._trigger_check)

        self.navigate_to(None)
        last = self._home_preferences.last_tool
        if self._home_preferences.restore_last and last is not None:
            self.navigate_to(last)  # 移除或构造失败时保留首页。

    def _build_workspace(self) -> None:
        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._navigation = ToolNavigation(self._specs)
        self._navigation.tool_requested.connect(self._navigate_from_sidebar)
        self._navigation.home_requested.connect(lambda: self._navigate_from_sidebar(None))
        self._navigation.tasks_requested.connect(self._open_tasks_from_sidebar)
        self._navigation.settings_requested.connect(self._open_settings_from_sidebar)
        layout.addWidget(self._navigation)

        self._workspace = workspace = QWidget()
        workspace.setStyleSheet("""
            QGroupBox {
                background: palette(base); border: 2px solid palette(midlight);
                border-radius: 8px; margin-top: 0.6em; padding: 0.8em 4px 4px;
            }
            QGroupBox::title {
                subcontrol-origin: margin; subcontrol-position: top left;
                left: 10px; padding: 0 4px;
            }
            QPushButton {
                background: palette(button); color: palette(button-text);
                border: 1px solid palette(mid); border-radius: 6px; padding: 5px 9px;
            }
            QPushButton:enabled:hover, QPushButton:focus { border-color: palette(highlight); }
            QPushButton:pressed, QPushButton:checked {
                background: palette(highlight); color: palette(highlighted-text);
            }
        """)
        body = QVBoxLayout(workspace)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        header = QFrame()
        header.setObjectName("workspaceHeader")
        header.setStyleSheet(
            "QFrame#workspaceHeader { border-bottom: 1px solid palette(midlight); }"
        )
        header_row = QHBoxLayout(header)
        header_row.setContentsMargins(16, 10, 16, 10)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self._page_title = QLabel("工作区")
        self._page_title.setTextFormat(Qt.TextFormat.PlainText)
        font = self._page_title.font()
        font.setPointSize(14)
        font.setBold(True)
        self._page_title.setFont(font)
        titles.addWidget(self._page_title)
        self._page_description = QLabel()
        self._page_description.setTextFormat(Qt.TextFormat.PlainText)
        self._page_description.setWordWrap(True)
        self._page_description.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        titles.addWidget(self._page_description)
        header_row.addLayout(titles, stretch=1)
        self.btn_history = QToolButton()
        self.btn_history.setText("历史记录")
        self.btn_history.setMinimumSize(66, 32)
        self.btn_history.setToolTip("查看当前工具的操作历史")
        self.btn_history.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.btn_history.setEnabled(False)
        self.btn_history.clicked.connect(self._open_history_for_current_tab)
        header_row.addWidget(self.btn_history)
        body.addWidget(header)

        self._stack = QStackedWidget()
        self._stack.setAccessibleName("工具工作区")
        self._home = HomePage(self._specs, self._home_preferences)
        self._home.tool_requested.connect(self.navigate_to)
        self._home.favorite_requested.connect(self._toggle_favorite)
        self._home.restore_requested.connect(self._set_restore_last)
        self._home.tasks_requested.connect(self._open_task_center)
        self._stack.addWidget(self._home)
        search = QShortcut(QKeySequence("Ctrl+K"), self)
        search.activated.connect(self._open_search)
        self._escape_home = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._escape_home.setEnabled(False)
        self._escape_home.activated.connect(self._exit_search)
        body.addWidget(self._stack, stretch=1)
        layout.addWidget(workspace, stretch=1)
        self.setCentralWidget(central)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() != QEvent.Type.PaletteChange or self.centralWidget() is None:
            return
        # Qt 样式表会缓存 palette(...) 的解析结果。只刷新两棵控件树，不重建已打开的工具。
        for root in (self._navigation, self._workspace):
            root.setStyleSheet(root.styleSheet())
        self._navigation.refresh_icons()
        self._home.refresh_icons()
        if self._task_center is not None:
            self._task_center.refresh_palette()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._navigation.adapt_to_width(event.size().width())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        # 旧有业务视图是 QDialog；嵌入后 Esc 不应调用 QDialog.reject() 隐藏页面。
        # 只安装到这些页面本身，真正的弹窗和子控件优先处理自己的 Esc。
        if (
            isinstance(watched, QDialog)
            and not watched.isWindow()
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.matches(QKeySequence.StandardKey.Cancel)
        ):
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def _ensure_page(self, tool_id: str) -> QWidget:
        """只构造未打开的页面；构造、接线并入栈成功后才提交缓存。"""
        if (container := self._page_containers.get(tool_id)) is not None:
            return container
        spec = self._spec_by_id[tool_id]
        page = _construct_page(spec)
        container = page  # 关于页本身已有滚动区。
        try:
            panel = None
            if spec.tool_id == ABOUT_TOOL_ID:
                panel = self._connect_update_panel(cast("AboutTab", page))
            elif spec.tool_id == "pdf":
                from file_toolbox.gui.dialogs.pdf_tab import PDFGeneratorDialog

                if isinstance(page, PDFGeneratorDialog):
                    page.sort_output_requested.connect(self._open_pdf_output_in_sort)
            if spec.category is ToolCategory.BUSINESS:
                # 下载期间仍允许浏览；首次打开的页面也不能启动业务写入。
                page.setEnabled(not self._business_tabs_locked)
                task = getattr(page, "_task", None)
                if isinstance(task, TaskLifecycle):
                    task.observe_session(tool_id, self._on_session_task)
                # 小屏不由最大页面的最小尺寸撑开；内容超出时仍可滚动及键盘到达。
                scroll = QScrollArea()
                scroll.setFrameShape(QFrame.Shape.NoFrame)
                scroll.setWidgetResizable(True)
                container = scroll
                scroll.setWidget(page)
                if isinstance(page, QDialog):
                    page.installEventFilter(self)
            if self._stack.addWidget(container) < 0:
                raise RuntimeError("无法将页面加入工作区")
        except Exception:
            if self._stack.indexOf(container) >= 0:
                self._stack.removeWidget(container)
            if container is not page and page.parent() is None:
                page.deleteLater()
            container.deleteLater()
            raise
        self._page_containers[tool_id] = container
        setattr(self, spec.attr, page)
        if panel is not None:
            self._update_tab = panel
        return container

    def _connect_update_panel(self, about: AboutTab) -> UpdateTab:
        # 关于页可能晚于更新状态创建：补放检查、下载进度和启动对账。
        panel = about.update_panel
        panel.set_startup_outcome(self._startup_outcome)
        if self._check_in_flight:
            panel.set_checking()
        elif self._last_check is not None:
            panel.display_check_result(self._last_check)
        request = self._download_request
        if request is not None:
            version = self._pending_update.version if self._pending_update else ""
            panel.begin_download(version)
            panel.set_download_progress(self._last_progress)
            if request.applying:
                panel.enter_apply_phase()
        panel.check_requested.connect(self._on_check_requested)
        panel.download_requested.connect(self._start_download)
        panel.cancel_requested.connect(self._on_download_cancel)
        return panel

    def _navigate_from_sidebar(self, tool_id: str | None) -> None:
        if self.navigate_to(tool_id):
            self._navigation.dismiss_on_narrow()

    def _open_settings_from_sidebar(self) -> None:
        if self.navigate_to(_SETTINGS_ID):
            self._navigation.dismiss_on_narrow()

    def _on_session_task(self, snapshot: TaskSnapshot) -> None:
        previous = self._session_tasks.get(snapshot.sequence)
        if previous is not None and previous.finished:
            return  # 后到的进度不能让已经完成的任务重新进入活动列表。
        self._session_tasks[snapshot.sequence] = snapshot
        if snapshot.finished:
            self._active_session_tasks.pop(snapshot.sequence, None)
        else:
            self._active_session_tasks[snapshot.sequence] = snapshot
        if previous is None or snapshot.finished or previous.cancelling != snapshot.cancelling:
            active = self._active_session_tasks.values()
            self._navigation.set_task_status(len(active), sum(run.cancelling for run in active))
            self._home.show_running_tasks(
                [f"{self._spec_by_id[run.tool_id].label}（{run.operation}）" for run in active]
            )
        if self._task_center is not None:
            self._task_center.display(snapshot)

    def _open_tasks_from_sidebar(self) -> None:
        if self._open_task_center():
            self._navigation.dismiss_on_narrow()

    def _open_task_center(self, *, return_from_search: bool = False) -> bool:
        if self._close_requested or self._navigating:
            return False
        if self._task_center is None:
            from file_toolbox.gui.task_center import TaskCenter

            center = self._task_center = TaskCenter(self._spec_by_id)
            center.tool_requested.connect(self.navigate_to)
            center.back_requested.connect(self._exit_search)
            center.history_requested.connect(self._open_history_for_tool)
            center.cancel_requested.connect(self._cancel_session_task)
            for snapshot in self._session_tasks.values():
                center.display(snapshot)
            self._stack.addWidget(center)
        center = self._task_center
        select_recent = self._stack.currentWidget() is not center and not return_from_search
        if select_recent:
            self._tasks_return_tool_id = self._current_tool_id
        self._leave_settings()
        self._current_tool_id = self._search_return_tool_id = None
        self._search_return_to_tasks = False
        self._stack.setCurrentWidget(center)
        self._navigation.select_tasks()
        self._escape_home.setEnabled(True)
        self._page_title.setText("任务中心")
        self._page_description.setText("查看本次会话的后台任务。Esc 返回原页。")
        self._page_description.show()
        self._sync_history_button()
        self._clear_tab_error()
        center.focus_tasks(select_recent=select_recent)
        return True

    def _cancel_session_task(self, snapshot: TaskSnapshot) -> None:
        if self._business_actions_blocked():
            return
        spec = self._spec_by_id[snapshot.tool_id]
        task = getattr(getattr(self, spec.attr, None), "_task", None)
        if isinstance(task, TaskLifecycle):
            task.cancel_from_session(snapshot.sequence)

    def _open_search(self) -> None:
        if self._close_requested or self._navigating:
            return
        previous = self._current_tool_id
        from_tasks = self._stack.currentWidget() is self._task_center
        if (previous is not None or from_tasks) and self.navigate_to(None):
            self._search_return_tool_id = previous
            self._search_return_to_tasks = from_tasks
        self._home.focus_search()

    def _exit_search(self) -> None:
        if self._stack.currentWidget() is self._task_center:
            self.navigate_to(self._tasks_return_tool_id)
        elif self._search_return_to_tasks:
            self._open_task_center(return_from_search=True)
        else:
            self.navigate_to(self._search_return_tool_id)

    def _load_home_preferences(self) -> None:
        try:
            self._home_preferences = HomePreferences.load(self._business_ids)
        except OSError:
            _logger.exception("读取首页偏好失败；本次会话不会覆盖原偏好")
            self._home.show_preference_warning("无法读取首页偏好；本次更改不会保存或覆盖原设置。")
        else:
            self._home_preferences_writable = True
            self._home.update_preferences(self._home_preferences)

    def _update_home_preferences(self, preferences: HomePreferences) -> None:
        if preferences == self._home_preferences:
            return
        self._apply_home_preferences(preferences)
        if not self._home_preferences_writable:
            return  # 读取失败后只在内存中使用本会话偏好，不能写默认值覆盖旧记录。
        try:
            preferences.save()
        except OSError:
            _logger.exception("保存首页偏好失败")
            self._home.show_preference_warning("无法保存首页偏好，本次更改仅在当前窗口生效。")
        else:
            self._home.show_preference_warning("")

    def _apply_home_preferences(self, preferences: HomePreferences) -> None:
        """只同步内存、首页与设置页（不落盘）；设置页保存后用它避免重复写一次。"""
        if preferences == self._home_preferences:
            return
        restore_changed = preferences.restore_last != self._home_preferences.restore_last
        self._home_preferences = preferences
        self._home.update_preferences(preferences)
        if restore_changed and self._settings_page is not None:
            self._settings_page.display_preferences(preferences.restore_last)

    def _apply_restore_preference(self, enabled: bool) -> None:
        self._apply_home_preferences(replace(self._home_preferences, restore_last=enabled))

    def _toggle_favorite(self, tool_id: str) -> None:
        if not self._close_requested and tool_id in self._business_ids:
            self._update_home_preferences(self._home_preferences.toggle_favorite(tool_id))

    def _set_restore_last(self, enabled: bool) -> None:
        if not self._close_requested:
            self._update_home_preferences(replace(self._home_preferences, restore_last=enabled))

    def _clear_tab_error(self) -> None:
        if self.statusBar().currentMessage() == self._tab_error_message:
            self.statusBar().showMessage(self._status_before_tab_error)
        self._tab_error_message = None

    def navigate_to(self, tool_id: str | None) -> bool:
        """统一导航入口：None 表示首页；工具打开失败时保留原页与原历史。"""
        if self._close_requested or self._navigating:
            return False
        if tool_id is None:
            self._leave_settings()
            self._current_tool_id = self._search_return_tool_id = None
            self._search_return_to_tasks = False
            self._stack.setCurrentWidget(self._home)
            self._escape_home.setEnabled(True)
            self._navigation.select_tool(None)
            self._page_title.setText("首页")
            self._page_description.setText("搜索后按回车打开首个结果，点击星标收藏常用工具。")
            self._page_description.show()
            self._sync_history_button()
            self._clear_tab_error()
            self._home.focus_search(clear=True)
            return True
        spec = self._spec_by_id.get(tool_id)
        if spec is None:
            if tool_id == _SETTINGS_ID:
                return self._open_settings()
            return False
        self._navigating = True
        try:
            container = self._ensure_page(tool_id)
        except Exception as error:
            _logger.exception("页面加载失败 tool=%s", tool_id)
            if self.statusBar().currentMessage() != self._tab_error_message:
                self._status_before_tab_error = self.statusBar().currentMessage()
            self._tab_error_message = f"无法打开“{spec.label}”，请再次选择重试：{error}"
            self.statusBar().showMessage(self._tab_error_message)
            return False
        else:
            if self._close_requested:
                return False
            self._show_tool_page(spec, container)
            if tool_id in self._business_ids:
                self._update_home_preferences(self._home_preferences.visited(tool_id))
            return True
        finally:
            self._navigating = False
            if self._close_requested:
                self._schedule_close_retry()

    def _show_tool_page(self, spec: ToolSpec, container: QWidget) -> None:
        self._leave_settings()
        self._current_tool_id = spec.tool_id
        self._search_return_tool_id = None
        self._search_return_to_tasks = False
        self._escape_home.setEnabled(False)
        self._stack.setCurrentWidget(container)
        self._navigation.select_tool(spec.tool_id)
        self._page_title.setText(spec.label)
        self._page_description.setText(spec.description)
        self._page_description.setVisible(bool(spec.description))
        self._sync_history_button()
        self._clear_tab_error()

    def _leave_settings(self) -> None:
        """离开设置页成功时调用：在途连接测试取消，过时结果不再回显。"""
        if self._settings_page is not None and self._current_tool_id == _SETTINGS_ID:
            self._settings_page.leave()

    def _open_settings(self) -> bool:
        """设置页不是业务工具：懒构造、不记历史、不参与启动恢复，打开时也不发请求。"""
        if self._settings_page is None:
            self._navigating = True
            try:
                page = self._create_settings_page()
            except Exception as error:
                _logger.exception("设置页加载失败")
                if self.statusBar().currentMessage() != self._tab_error_message:
                    self._status_before_tab_error = self.statusBar().currentMessage()
                self._tab_error_message = (
                    f"无法打开“设置”（{type(error).__name__}），请再次选择重试"
                )
                self.statusBar().showMessage(self._tab_error_message)
                return False
            finally:
                self._navigating = False
                if self._close_requested:
                    self._schedule_close_retry()
            if self._close_requested:
                return False
            self._settings_page = page
        page = self._settings_page
        assert page is not None
        self._current_tool_id = _SETTINGS_ID
        self._search_return_tool_id = None
        self._search_return_to_tasks = False
        self._escape_home.setEnabled(False)
        self._stack.setCurrentWidget(page)
        self._navigation.select_settings()
        self._page_title.setText("设置")
        self._page_description.setText("启动偏好、环境信息与文档 AI 服务配置；保存后重新启动生效。")
        self._page_description.show()
        self._sync_history_button()
        self._clear_tab_error()
        return True

    def _create_settings_page(self) -> SettingsPage:
        from file_toolbox.gui.settings_page import SettingsPage

        page = SettingsPage()
        page.about_requested.connect(self._open_update_page)
        page.preferences_changed.connect(self._apply_restore_preference)
        page.display_preferences(self._home_preferences.restore_last)
        self._stack.addWidget(page)
        return page

    def _open_pdf_output_in_sort(self) -> None:
        source = self._pdf_tab
        if self._navigating or self._current_tool_id != "pdf" or source is None:
            return
        self._navigating = True  # 确认弹窗有嵌套事件循环；重复请求不能再打开弹窗。
        try:
            if self._business_actions_blocked():
                raise ValueError("更新锁定或窗口正在关闭，暂不能交接。")
            selection = source.selected_sort_output()
            if selection is None:
                raise ValueError("请只选中当前批次的一条成功结果。")
            _, selected_path, generated_version, batch = selection
            path, version = self._existing_pdf_output(selected_path)
            if version != generated_version:
                raise ValueError("选中的输出文件已变更，不再是本批次生成的文件。")
            spec = self._spec_by_id.get("pdf_sort")
            if spec is None:
                raise ValueError("PDF 排序页不可用。")
            container = self._ensure_page(spec.tool_id)
            target = self._pdf_sort_tab
            if target is None:
                raise ValueError("PDF 排序页不可用。")
            if reason := target.handoff_block_reason():
                raise ValueError(reason)
            revision = target.handoff_revision
            if (
                target.handoff_needs_confirmation(path, batch)
                and QMessageBox.question(
                    self,
                    "替换 PDF 排序输入？",
                    "<p>PDF 排序页已有输入。是否用以下输出替换输入并清除旧预览或结果？</p>"
                    f"<p>{escape(str(path))}</p>",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            if self._business_actions_blocked():
                raise ValueError("更新锁定或窗口正在关闭，暂不能交接。")
            if reason := target.handoff_block_reason():
                raise ValueError(reason)
            if target.handoff_revision != revision:
                raise ValueError("PDF 排序页的输入或状态已变更，请重新发起交接。")
            if source.selected_sort_output() != selection:
                raise ValueError("生成结果或选择已变更，请重新选择。")
            if self._existing_pdf_output(selected_path) != (path, version):
                raise ValueError("选中的输出文件已变更，请重新选择。")
            target.accept_handoff(path, batch)
        except (OSError, ValueError) as error:
            self.statusBar().showMessage(f"未交接：{error}", 10000)
        except Exception:
            _logger.exception("打开生成的 PDF 到排序页失败")
            self.statusBar().showMessage("未交接：无法打开 PDF 排序页，请重试。", 10000)
        else:
            # 交接只切页和预填，不保存偏好或增加历史。
            self._show_tool_page(spec, container)
            self._navigation.dismiss_on_narrow()
        finally:
            self._navigating = False
            if self._close_requested:
                self._schedule_close_retry()

    @staticmethod
    def _existing_pdf_output(path: Path) -> tuple[Path, PdfFileVersion]:
        from file_toolbox.core.pdf_sort.types import PdfFileVersion

        try:
            path = path.resolve(strict=True)
            if (version := PdfFileVersion.read(path)) is not None:
                return path, version
        except OSError as error:
            raise ValueError("选中的 PDF 已不存在或无法访问。") from error
        raise ValueError("选中的 PDF 已不存在或无法访问。")

    def _business_actions_blocked(self) -> bool:
        return (
            self._business_tabs_locked
            or self._download_request is not None
            or self._close_requested
        )

    def _history_key(self) -> str | None:
        return self._history_key_for(self._current_tool_id)

    def _history_key_for(self, tool_id: str | None) -> str | None:
        if self._business_actions_blocked():
            return None
        spec = self._spec_by_id.get(tool_id or "")
        return spec.history_key if spec is not None else None

    def _sync_history_button(self) -> None:
        spec = self._spec_by_id.get(self._current_tool_id or "")
        self.btn_history.setVisible(spec is not None and spec.history_key is not None)
        self.btn_history.setEnabled(self._history_key() is not None)
        if self._current_tool_id == "pdf":
            description = self._spec_by_id["pdf"].description
            if self._business_tabs_locked or self._download_request is not None:
                description += " 更新期间页面已锁定，不能交接到 PDF 排序。"
            self._page_description.setText(description)
            self._page_description.setVisible(bool(description))
        if self._task_center is not None:
            self._task_center.set_business_locked(self._business_actions_blocked())

    def _open_history_for_current_tab(self) -> None:
        self._open_history_for_tool(self._current_tool_id)

    def _open_history_for_tool(self, tool_id: str | None) -> None:
        """工作区和任务中心复用按工具过滤的历史；更新及关闭期间不能打开。"""
        tool = self._history_key_for(tool_id)
        if tool is None:
            return
        from file_toolbox.gui.dialogs.history_dialog import HistoryDialog

        dlg = HistoryDialog(self._history, tool, self)
        if tool == "rename":
            dlg.rename_page = self._rename_tab
        dlg.exec()

    # --- 自更新槽方法 ---

    def _can_check_updates(self) -> bool:
        return (
            not self._close_requested
            and not self._business_tabs_locked
            and self._download_request is None
        )

    def _trigger_check(self) -> None:
        """自动与手动检查共用一个在途请求；检查可能替换 worker 的下载候选。"""
        if (
            self._check_in_flight
            or not self._can_check_updates()
            or not self._update_worker.isRunning()
        ):
            return
        self._check_in_flight = True
        self._check_revision += 1
        self._pending_update = None
        self._update_banner.hide()
        if self._update_tab is not None:
            self._update_tab.set_checking()
        if not QMetaObject.invokeMethod(
            self._update_worker, "do_check", Qt.ConnectionType.QueuedConnection
        ):
            self._on_update_checked(
                UpdateCheckResult(UpdateCheckStatus.FAILED, message="无法启动更新检查，请重试。")
            )

    def _on_check_requested(self) -> None:
        """更新面板请求检查更新:确保 worker 运行并投递 do_check。"""
        if self._check_in_flight or not self._can_check_updates():
            return
        if not self._update_worker.isRunning():
            # 非便携形态(pip/dev):按需启动 worker(自动检查不会启)
            self._update_worker.start()
        self._trigger_check()

    def _on_download_requested(self) -> None:
        """确保 worker 运行后复用 _start_download(旧关于页入口移除后供测试直调)。"""
        if not self._update_worker.isRunning():
            self._update_worker.start()
        self._start_download()

    def _on_update_checked(self, result: UpdateCheckResult) -> None:
        """单一状态入口:任何检查结果(自动/手动)驱动横幅、候选与关于页同一状态。

        非 AVAILABLE 结果必须清掉旧候选并隐藏横幅:过期 banner 不能继续触发
        旧更新(coordinator 每轮检查已重置绑定候选)。关于页已构造时实时回放,
        未构造时由关于页接线逻辑用 _last_check 补放。下载锁定后不再接收
        已排队的旧检查结果，不能覆盖下载、取消、应用或不确定状态。
        """
        self._check_in_flight = False
        if not self._can_check_updates():
            return
        self._last_check = result
        if result.status is UpdateCheckStatus.AVAILABLE:
            self._pending_update = result
            self._update_banner.show_result(result)
        else:
            self._pending_update = None
            self._update_banner.hide()
        if self._update_tab is not None:
            self._update_tab.display_check_result(result)

    def _open_update_page(self) -> None:
        """横幅等入口统一导航到关于页的更新面板,绝不直接启动下载。

        关于页位置由登记中的稳定 ID 解析(插入/重排工具后自动跟随),
        不依赖固定标签序号。切换(或本就在关于页)后把更新面板滚入可视
        区域:页面停留在下方时也能立刻看到检查/下载入口。
        """
        if self.navigate_to(ABOUT_TOOL_ID) and self._about_tab is not None:
            self._about_tab.ensure_update_visible()

    def _start_download(self) -> None:
        """更新面板"下载并更新" → 确认后锁业务页并向 worker 投递下载请求。

        进度、校验提示与取消都承载在关于页更新面板内(#129),不再弹独立进度对话框。
        """
        update = self._pending_update
        if (
            update is None
            or not update.version
            or self._check_in_flight
            or not self._can_check_updates()
        ):
            return
        check_revision = self._check_revision
        if self._running_business_workers():
            QMessageBox.warning(self, "后台任务尚未结束", "请等待当前文件操作完成后再更新。")
            return
        prompt = f"将下载并应用 v{update.version}，应用会在准备完成后退出并重启。是否继续？"
        if (
            QMessageBox.question(
                self,
                "确认更新",
                prompt,
                QMessageBox.StandardButton.Apply | QMessageBox.StandardButton.Cancel,
            )
            != QMessageBox.StandardButton.Apply
        ):
            return
        # 确认对话框有嵌套事件循环。若期间重新检查，即使显示版本相同，也需要重新确认。
        if (
            not self._can_check_updates()
            or self._check_in_flight
            or self._check_revision != check_revision
            or self._pending_update is not update
        ):
            return
        if self._running_business_workers():
            QMessageBox.warning(self, "后台任务尚未结束", "请等待当前文件操作完成后再更新。")
            return
        update_tab = self._update_tab
        if update_tab is None:
            # 下载只能从更新面板发起;防御懒构造态异常路径
            return
        self._set_business_tabs_locked(True)
        self._update_banner.hide()
        # 先落对账记录再请求下载:apply 提交后跨启动才能比对目标版本;取消/
        # 未进入 apply 的失败在 _on_update_applied 清除,apply 阶段的不确定结果
        # 保留给下次启动对账。
        self._record_pending_apply(update.version)
        request = self._update_worker.start_download(expected_version=update.version)
        if request is None:
            self._clear_pending_apply_record()
            self._restore_retry_affordances()
            return
        self._download_request = request
        self._last_progress = 0
        update_tab.begin_download(update.version)

    def _on_download_cancel(self) -> None:
        """只有提交门接受取消才显示取消;等待该请求结束后开放重试。"""
        request = self._download_request
        if request is None:
            return
        if self._update_worker.cancel_download(request):
            self._cancelling_download = request
            self.statusBar().showMessage("正在取消更新，请等待当前请求结束…")
            if self._update_tab is not None:
                self._update_tab.set_cancelling()
        elif request.applying:
            self._on_update_applying(request)
        else:
            self.statusBar().showMessage("更新请求已结束，正在确认结果…")

    def _on_update_applying(self, request: UpdateRequest) -> None:
        if request is not self._download_request:
            return
        self.statusBar().showMessage("正在应用更新，已无法取消；完成后将重启。")
        if self._update_tab is not None:
            self._update_tab.enter_apply_phase()

    def _restore_retry_affordances(self) -> None:
        """下载取消/失败后恢复重试入口(状态栏横幅 + 更新面板/业务页)。"""
        if self._pending_update is not None:
            self._update_banner.show()
        if not self._close_requested:
            self._set_business_tabs_locked(False)
        if self._update_tab is not None:
            self._update_tab.finish_download(restored=self._pending_update is not None)

    def _set_business_tabs_locked(self, locked: bool) -> None:
        """下载期间锁定业务页(不能开始新的业务写入),系统页保持可用。

        业务/系统页集合来自统一登记的分类;不整体禁用 Tab 容器:页面可切换
        查看,更新面板的进度与可取消阶段的取消按钮必须保持可用。此后懒构造的
        业务页也按当前锁状态初始化。
        """
        self._business_tabs_locked = locked
        for spec in self._specs:
            if spec.category is not ToolCategory.BUSINESS:
                continue
            tab = getattr(self, spec.attr, None)
            if tab is not None:
                tab.setEnabled(not locked)
        self._sync_history_button()

    def _on_update_progress(self, request: UpdateRequest, value: int) -> None:
        if (
            request is not self._download_request
            or request is self._cancelling_download
            or request is self._finished_download
        ):
            return
        self._last_progress = value
        if self._update_tab is not None:
            self._update_tab.set_download_progress(value)

    def _on_update_applied(self, request: UpdateRequest, result: UpdateApplyResult) -> None:
        """只消费当前请求结果,旧结果不能关闭新请求或安排重复退出。"""
        if request is not self._download_request:
            return
        self._finished_download = request
        self._download_request = None
        self._cancelling_download = None
        if self._close_requested:
            self._schedule_close_retry()  # 已消费终态，现在才允许退出 worker 事件循环。
        if result.status is UpdateApplyStatus.CANCELLED:
            self._clear_pending_apply_record()
            self.statusBar().showMessage("更新已取消。")
            if self._update_tab is not None:
                self._update_tab.set_status_message("更新已取消,可重新下载。")
            self._restore_retry_affordances()
            return
        if result.status is UpdateApplyStatus.FAILED and request.applying:
            self._download_request = request
            self.statusBar().showMessage("更新应用结果不确定，请检查更新状态后重新启动应用。")
            if self._update_tab is not None:
                # 页面必须如实呈现"结果不确定":不复原重试入口(防重复提交),
                # 也不能继续宣称"正在应用,完成后将重启"。
                self._update_tab.set_uncertain(
                    "更新应用结果不确定，请检查更新状态后重新启动应用；不要重复提交更新。"
                )
            if not self._close_requested:
                QMessageBox.warning(
                    self,
                    "更新应用结果不确定",
                    f"{result.message}\n\n已进入应用阶段，无法确认更新器是否接管；"
                    "请检查更新状态后重新启动应用，不要重复提交更新。",
                )
            return
        if result.status is UpdateApplyStatus.FAILED:
            self._clear_pending_apply_record()
            if not self._close_requested:
                QMessageBox.warning(
                    self,
                    "更新失败",
                    f"{result.message}\n\n原程序未受影响,可稍后重试。",
                )
            if self._update_tab is not None:
                self._update_tab.set_status_message(f"更新失败: {result.message}", "failed")
            self._restore_retry_affordances()
            return
        self._shutdown_for_restart()

    # --- 跨启动更新对账(#128 AC5) ---

    _PENDING_APPLY_KEY = "update/pending_apply"

    def _record_pending_apply(self, version: str) -> None:
        """用户确认更新后写入预期目标版本(仅用于下次启动对账,非第二真相源)。"""
        from datetime import UTC, datetime

        from file_toolbox.common import settings

        try:
            settings.set(
                self._PENDING_APPLY_KEY,
                {
                    "target_version": version,
                    "written_at": datetime.now(UTC).isoformat(),
                },
            )
        except Exception:
            # 记录失败不阻断更新:下次启动只是无法对账,降级为不提示。
            _logger.exception("写入更新对账记录失败 target=%s", version)

    def _clear_pending_apply_record(self) -> None:
        """取消/未提交 apply 的失败:清除对账记录。"""
        from file_toolbox.common import settings

        try:
            settings.set(self._PENDING_APPLY_KEY, None)
        except Exception:
            _logger.exception("清除更新对账记录失败")

    def _report_update_outcome(self) -> None:
        """启动时对账上次 apply:以真实运行版本给出准确结果,而非依赖上次的显示状态。

        APPLY_STARTED/窗口重新出现都不代表更新成功;只有"当前运行版本 ==
        预期目标"才报成功,其余给出准确的未完成/不确定提示。记录一次性消费,
        不无限重试或重复 apply。
        """
        from file_toolbox.common import settings
        from file_toolbox.updater.runtime_support import probe_update_runtime

        record = settings.get(self._PENDING_APPLY_KEY)
        if not isinstance(record, dict):
            return
        target = str(record.get("target_version") or "")
        current = runtime_version()
        state = probe_update_runtime()
        self._clear_pending_apply_record()
        if target and current == target:
            message = f"已成功更新到 v{target}"
        elif state.available and state.pending_restart_version:
            message = f"更新已下载待应用: 当前 v{current}，待应用 v{state.pending_restart_version}"
        elif target:
            message = (
                f"上次更新未确认完成: 当前 v{current}，目标 v{target}；"
                "如仍为旧版请在“关于”页的软件更新区域重新检查更新"
            )
        else:
            message = "上次更新结果未知，请在“关于”页的软件更新区域检查更新确认当前版本"
        _logger.info("更新对账: %s (sdk_available=%s)", message, state.available)
        self._startup_outcome = message
        self.statusBar().showMessage(message, 15000)

    def _shutdown_for_restart(self) -> None:
        """更新已交给 Velopack;仍须经过与普通关闭相同的业务收尾。"""
        self._restart_pending = True
        self.close()

    # --- 窗口几何 ---

    def _restore_window_geometry(self) -> None:
        """恢复上次窗口几何;无记录/记录越界(如换了显示器)时回退屏幕自适应默认值。"""
        from file_toolbox.common import settings

        blob = settings.get(_GEOMETRY_KEY)
        restored = False
        if isinstance(blob, str) and blob:
            try:
                restored = self.restoreGeometry(QByteArray.fromBase64(blob.encode("ascii")))
            except ValueError:  # 损坏/非 base64 记录 → 当作无记录
                restored = False
        if restored and self._frame_on_some_screen():
            if not self.isMaximized():
                avail = self._available_geometry()
                self.resize(min(self.width(), avail.width()), min(self.height(), avail.height()))
            return
        self._apply_default_geometry()

    def _frame_on_some_screen(self) -> bool:
        """窗口是否与任一屏幕可视区有交集(防恢复到已拔掉的显示器上)。"""
        frame = self.frameGeometry()
        return any(frame.intersects(s.availableGeometry()) for s in QGuiApplication.screens())

    def _available_geometry(self) -> QRect:
        return (self.screen() or QGuiApplication.primaryScreen()).availableGeometry()

    def _apply_default_geometry(self) -> None:
        """默认尺寸 950×640,且不超过当前屏幕可视区(高分屏缩放/小屏自动收窄)。"""
        avail = self._available_geometry()
        self.resize(min(950, avail.width() - 40), min(640, avail.height() - 60))

    def _persist_window_geometry(self) -> None:
        """保存窗口几何(含最大化状态)到 settings。"""
        from file_toolbox.common import settings

        settings.set(_GEOMETRY_KEY, bytes(self.saveGeometry().toBase64().data()).decode("ascii"))

    def _running_business_workers(self) -> list[QThread]:
        return [
            worker
            for spec in self._specs
            if (tab := getattr(self, spec.attr)) is not None
            for worker in tab.findChildren(QThread)
            if worker.isRunning() or worker is getattr(getattr(tab, "_task", None), "worker", None)
        ]

    def _schedule_close_retry(self) -> None:
        if not self._close_finished and not self._close_retry_scheduled:
            self._close_retry_scheduled = True
            QTimer.singleShot(0, self, self._retry_close)

    def _retry_close(self) -> None:
        self._close_retry_scheduled = False
        if not self._close_finished:
            self.close()

    def _on_closing_worker_finished(self) -> None:
        worker = self.sender()
        if isinstance(worker, QThread):
            self._closing_workers.discard(worker)
        if not self._closing_workers:
            self._schedule_close_retry()

    def _await_close_workers(self, pages: Sequence[QWidget]) -> bool:
        managed: set[QThread] = set()
        waiting = False
        for page in pages:
            task = getattr(page, "_task", None)
            if isinstance(task, TaskLifecycle):
                if task.worker is not None:
                    managed.add(task.worker)
                # 任务句柄立即进入关闭状态。在页面消费 finished 前维持状态，
                # 即使 OS 线程已退出、结果与 finished 仍排在 GUI 队列中。
                waiting = task.begin_owner_close(self._schedule_close_retry) or waiting
        request = self._download_request
        if (
            request is not None
            and request is not self._finished_download
            and self._update_worker.isRunning()
        ):
            if request is not self._cancelling_download:
                # 原子取消门已提交时会拒绝；不提前 quit，确保排队的取消和终态仍被消费。
                self._update_worker.cancel_download(request)
                self._cancelling_download = request
            managed.add(self._update_worker)
            waiting = True
        settings_worker = (
            self._settings_page.begin_close() if self._settings_page is not None else None
        )
        for worker in (
            *self._running_business_workers(),
            self._update_worker,
            *([settings_worker] if settings_worker is not None else []),
        ):
            if worker in managed or worker in self._closing_workers or not worker.isRunning():
                continue
            worker.finished.connect(self._on_closing_worker_finished)
            if not worker.isRunning():  # 订阅前后都可能恰好退出，复查避免永久等待。
                continue
            self._closing_workers.add(worker)
            cancel = getattr(worker, "cancel", None)
            if callable(cancel):
                cancel()
            if worker is self._update_worker:
                worker.quit()  # 业务线程由各自取消契约结束，不请求 quit。
        return waiting or bool(self._closing_workers)

    def closeEvent(self, event: QCloseEvent) -> None:
        from PySide6.QtWidgets import QApplication

        if self._close_finished:
            super().closeEvent(event)
            return
        self._close_requested = True
        self._escape_home.setEnabled(False)
        self._navigation.setEnabled(False)
        self._stack.setEnabled(False)  # 关闭期间不再启动新的业务写入。
        self._sync_history_button()
        pages = [page for spec in self._specs if (page := getattr(self, spec.attr)) is not None]
        try:
            waiting = self._await_close_workers(pages)
        except Exception:
            _logger.exception("请求线程安全退出失败")
            event.ignore()
            return
        if waiting or self._navigating:
            # 页面构造进入嵌套事件循环时，也延迟到构造完成再清理。
            self.statusBar().showMessage("正在等待后台任务安全结束,完成后自动关闭…")
            event.ignore()
            return

        for page in pages:
            if page in self._cleaned_pages:
                continue
            page_event = QCloseEvent()
            try:
                page.closeEvent(page_event)
            except Exception:
                _logger.exception("关闭页面失败 tab=%s", type(page).__name__)
                page_event.ignore()
            if page_event.isAccepted() and not getattr(page, "close_pending", False):
                self._cleaned_pages.add(page)
        if any(page not in self._cleaned_pages for page in pages):
            event.ignore()
            return
        try:
            self._persist_window_geometry()
        except Exception:
            _logger.exception("保存窗口几何失败,继续安全关闭")
        self._close_finished = True
        super().closeEvent(event)
        if self._restart_pending:
            self._restart_pending = False
            QApplication.quit()


def _activate_window(window: QWidget) -> None:
    """把既有主窗口取消最小化并提前(单实例守卫收到重复启动请求时调用)。"""

    window.setWindowState(
        (window.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive
    )
    window.show()
    window.raise_()
    window.activateWindow()


def run_gui(*, selftest_driver: Callable[[QApplication], int] | None = None) -> None:
    """启动 GUI(供 cli gui 子命令调用)。

    selftest_driver 是成品自测(--selftest)的专用注入点:正常启动不传(默认
    None)。传入时同样走真实启动链(日志/单实例/watchdog/QApplication),由
    driver 自行运行主窗口场景并返回进程退出码;仅更新协调器在 driver 内经
    MainWindow(coordinator=...) 注入 fake,不越出既有测试缝。
    """
    import sys

    from PySide6.QtWidgets import QApplication

    from file_toolbox.common.paths import current_data_root
    from file_toolbox.gui.single_instance import SingleInstanceGuard, server_name_for

    log_file = configure_logging(mode="gui")
    _logger.info("GUI 初始化")
    # 版本身份双记录:importlib(打包态为 Nuitka 内嵌元数据)与 Velopack 安装
    # 清单(更新器比对的真实身份)。二者不一致即可从日志定位"仍旧版"故障层。
    from file_toolbox.common.metadata import VERSION
    from file_toolbox.updater.runtime_support import packaged_version

    _logger.info(
        "版本身份 importlib=%s velopack=%s exe=%s", VERSION, packaged_version(), sys.executable
    )
    watchdog = FreezeWatchdog(log_file)
    t0 = time.perf_counter()
    app = QApplication.instance() or QApplication(sys.argv)
    _logger.info("QApplication 就绪 耗时=%.0fms", (time.perf_counter() - t0) * 1000)
    try:
        watchdog.start(app)
        guard = SingleInstanceGuard(server_name_for(current_data_root()))
        if not guard.acquire():
            # 重复启动:激活既有实例窗口后本进程退出,避免两个 GUI 抢写同一份
            # settings/历史,也避免用户看到"程序打开了两次"。
            _logger.info("检测到已运行的 GUI 实例,本次启动退出")
            return
        if selftest_driver is not None:
            # 成品自测:真实 QApplication/watchdog/guard 已就绪,场景由 driver 在
            # 真实事件循环中驱动;退出码由 driver 结果决定(经 sys.exit 生效)。
            _logger.info("selftest 驱动接管主循环")
            sys.exit(selftest_driver(cast("QApplication", app)))
        t0 = time.perf_counter()
        win = MainWindow()
        guard.activateRequested.connect(lambda: _activate_window(win))
        _logger.info("主窗口构造完成 耗时=%.0fms", (time.perf_counter() - t0) * 1000)
        win.show()
        _logger.info("进入事件循环")
        sys.exit(app.exec())
    finally:
        watchdog.stop()


if __name__ == "__main__":  # pragma: no cover
    run_gui()
