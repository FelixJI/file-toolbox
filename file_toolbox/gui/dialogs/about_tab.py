"""关于 Tab:应用名/版本、仓库与许可证、运行信息、更新面板与快捷方式。

更新面板内嵌在滚动区，更新日志默认折叠。
"""

import platform

from PySide6.QtCore import QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from file_toolbox.common import metadata, shortcuts
from file_toolbox.common.paths import get_log_dir
from file_toolbox.gui.dialogs.update_tab import UpdateTab


class AboutTab(QWidget):
    """关于界面 Tab(展示 + 快捷方式管理 + 内嵌完整更新面板)。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 内嵌更新面板:主窗口经 self.update_panel 接线既有更新链并推送状态。
        self.update_panel = UpdateTab(self)
        self._build_ui()

    def _build_ui(self) -> None:
        # 内容整体包进 QScrollArea:关于页是长竖排,滚动容器把页最小尺寸压到
        # 滚动区级别,窗口可自由缩小、内容滚动查看。
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(16, 12, 16, 16)
        root.setSpacing(12)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        self._scroll: QScrollArea = scroll

        # --- 标题区 ---
        title = QLabel(metadata.APP_NAME)
        f = title.font()
        f.setPointSize(14)
        f.setBold(True)
        title.setFont(f)
        root.addWidget(title)

        # --- 基本信息组 ---
        info_box = QGroupBox("基本信息")
        info_layout = QVBoxLayout(info_box)

        repo_row = QHBoxLayout()
        repo_row.addWidget(QLabel("开源地址："))
        repo_link = QLabel(f'<a href="{metadata.REPO_URL}">FelixJI/file-toolbox</a>')
        repo_link.setToolTip(metadata.REPO_URL)
        repo_link.setOpenExternalLinks(True)
        repo_link.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        repo_row.addWidget(repo_link, stretch=1)
        btn_copy = QPushButton("复制")
        btn_copy.clicked.connect(self._copy_repo_url)
        repo_row.addWidget(btn_copy)
        info_layout.addLayout(repo_row)

        info_layout.addWidget(QLabel(f"许可证：{metadata.LICENSE}"))
        info_layout.addWidget(QLabel(f"Python 要求：{metadata.PYTHON_REQUIREMENT}"))
        info_layout.addWidget(QLabel(f"运行环境：{platform.platform()}"))

        btn_logs = QPushButton("打开日志目录")
        btn_logs.setToolTip(str(get_log_dir()))
        btn_logs.clicked.connect(self._open_log_directory)
        info_layout.addWidget(btn_logs, alignment=Qt.AlignmentFlag.AlignLeft)
        root.addWidget(info_box)

        # --- 软件更新组:内嵌完整更新面板(检查/下载/取消) ---
        update_box = QGroupBox("软件更新")
        update_layout = QVBoxLayout(update_box)
        panel_layout = self.update_panel.layout()
        if panel_layout is not None:
            # 面板自身布局默认 9px 外边距,嵌入分组框后避免双重内缩
            panel_layout.setContentsMargins(0, 0, 0, 0)
        update_layout.addWidget(self.update_panel)
        root.addWidget(update_box)

        # --- 更新日志组(次要长内容,默认折叠) ---
        log_box = QGroupBox("更新日志")
        log_box.setCheckable(True)
        log_box.setChecked(False)
        log_layout = QVBoxLayout(log_box)
        log_body = QWidget()
        log_body_layout = QVBoxLayout(log_body)
        log_body_layout.setContentsMargins(0, 0, 0, 0)
        self._changelog = QTextBrowser()
        self._changelog.setOpenExternalLinks(True)
        self._changelog.setMarkdown(metadata.get_changelog())
        self._changelog.setMinimumHeight(240)
        log_body_layout.addWidget(self._changelog)
        log_layout.addWidget(log_body)
        log_box.toggled.connect(log_body.setVisible)
        log_body.hide()
        root.addWidget(log_box)

        # --- 快捷方式操作区 ---
        sc_box = QGroupBox("快捷方式")
        sc_layout = QVBoxLayout(sc_box)

        desk_row = QHBoxLayout()
        desk_row.addWidget(QLabel("桌面："))
        btn_desk_add = QPushButton("添加到桌面")
        btn_desk_add.clicked.connect(self._add_desktop)
        btn_desk_rm = QPushButton("从桌面移除")
        btn_desk_rm.clicked.connect(self._remove_desktop)
        desk_row.addWidget(btn_desk_add)
        desk_row.addWidget(btn_desk_rm)
        desk_row.addStretch(1)
        sc_layout.addLayout(desk_row)

        start_row = QHBoxLayout()
        start_row.addWidget(QLabel("开始菜单："))
        btn_start_add = QPushButton("添加到开始菜单")
        btn_start_add.clicked.connect(self._add_start_menu)
        btn_start_rm = QPushButton("从开始菜单移除")
        btn_start_rm.clicked.connect(self._remove_start_menu)
        start_row.addWidget(btn_start_add)
        start_row.addWidget(btn_start_rm)
        start_row.addStretch(1)
        sc_layout.addLayout(start_row)

        self._status_lbl = QLabel("")
        sc_layout.addWidget(self._status_lbl)
        root.addWidget(sc_box)
        root.addStretch(1)

    # --- 快捷方式操作 ---
    def _copy_repo_url(self) -> None:
        QGuiApplication.clipboard().setText(metadata.REPO_URL)
        self._status_lbl.setText("已复制开源地址到剪贴板")

    # --- 更新面板导航定位 ---
    def ensure_update_visible(self) -> None:
        """把内嵌更新面板滚入可视区域(横幅等导航入口在切页后调用)。

        延迟到下一轮事件循环:切页时 QScrollArea 的内容尺寸/滚动范围要等
        布局激活才确定,同步滚动会被 clamp 到旧范围。已在可视区域时同样
        顶对齐,让主动作行(检查/下载)最先进入视野。
        """
        QTimer.singleShot(0, self, self._scroll_update_into_view)

    def _scroll_update_into_view(self) -> None:
        content = self._scroll.widget()
        if content is None:
            return
        target = self.update_panel.mapTo(content, QPoint(0, 0)).y()
        self._scroll.verticalScrollBar().setValue(max(0, target - 12))

    @staticmethod
    def _open_log_directory() -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(get_log_dir())))

    def _add_desktop(self) -> None:
        r = shortcuts.create_desktop_shortcut()
        self._status_lbl.setText(r.message)

    def _remove_desktop(self) -> None:
        r = shortcuts.remove_desktop_shortcut()
        self._status_lbl.setText(r.message)

    def _add_start_menu(self) -> None:
        r = shortcuts.create_start_menu_shortcut()
        self._status_lbl.setText(r.message)

    def _remove_start_menu(self) -> None:
        r = shortcuts.remove_start_menu_shortcut()
        self._status_lbl.setText(r.message)
