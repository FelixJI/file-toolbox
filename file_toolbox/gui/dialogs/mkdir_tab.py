"""建文件夹 Tab:从层级或粘贴的 Excel 表格批量创建文件夹结构。"""

from collections.abc import Callable
from pathlib import Path
from typing import cast

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QCloseEvent, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.operation_errors import HistorySaveError
from file_toolbox.core.batch_mkdir import (
    ConflictStrategy,
    CreateResult,
    FolderCreatorService,
    FolderStructureItem,
)
from file_toolbox.gui.controllers.mkdir_controller import MkdirController
from file_toolbox.gui.generated.ui_mkdir_dialog import Ui_BatchFolderCreatorDialog

# 冲突策略下拉框:显示文本 -> ConflictStrategy
_CONFLICT_OPTIONS = {
    "合并(保留已存在)": ConflictStrategy.MERGE,
    "跳过已存在": ConflictStrategy.SKIP,
    "逐个确认": ConflictStrategy.CONFIRM,
}

# 粘贴表初始空行数:表格 0 行时既无法点击输入也没有粘贴落点,必须预置可编辑空行。
_INITIAL_ROWS = 8


class BatchFolderCreatorDialog(QDialog):
    """批量创建文件夹对话框(作为 Tab 嵌入)。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ui = Ui_BatchFolderCreatorDialog()
        self.ui.setupUi(self)  # type: ignore[no-untyped-call]  # generated UI code
        # history_store 先于 svc 创建并注入:CLI 与 GUI 共用同一记录路径(记录下沉 service)
        self._history = JsonHistoryStore()
        self._svc = FolderCreatorService(history_store=self._history)
        self._controller = MkdirController(self._svc)

        self.ui.btn_cancel.setVisible(False)
        # label_error 带红色边框样式,默认空内容时会显示一个空红框 -> 默认隐藏
        self.ui.label_error.setVisible(False)

        # 生成的 UI 初始 0 行:没有可点击/可粘贴的单元格,整个 Tab 无法输入。
        # 预置空行兜底手动输入;Ctrl+V 粘贴由 _paste_tsv_into_table 处理。
        self._paste_table().setRowCount(_INITIAL_ROWS)
        # QTableWidget 不自带多单元格粘贴:拦截粘贴快捷键,按 TSV 解析剪贴板
        self._paste_table().installEventFilter(self)

        self._add_conflict_selector()
        self._connect_signals()
        self._refresh_ui_state()

    # ---------- 初始化 ----------

    def _add_conflict_selector(self) -> None:
        """在特殊字符按钮所在行追加冲突策略下拉框。

        生成的 UI 没有冲突策略控件,这里以最小侵入方式补充。
        """
        self._combo_conflict = QComboBox(self)
        for label in _CONFLICT_OPTIONS:
            self._combo_conflict.addItem(label)
        layout = self.ui.verticalLayout_main
        index = layout.indexOf(self.ui.btn_fix_special_chars)
        layout.removeWidget(self.ui.btn_fix_special_chars)
        row = QHBoxLayout()
        row.addWidget(self.ui.btn_fix_special_chars)
        row.addStretch(1)
        row.addWidget(self._combo_conflict)
        layout.insertLayout(index, row)

    def _connect_signals(self) -> None:
        self.ui.btn_browse_root.clicked.connect(self._browse_root)
        self.ui.btn_clear.clicked.connect(self._clear)
        self.ui.btn_fix_special_chars.clicked.connect(self._fix_special_chars)
        self.ui.btn_create_folders.clicked.connect(self._create_folders)
        self.ui.btn_open_root.clicked.connect(self._open_root)
        self.ui.table_paste.cellChanged.connect(self._on_table_changed)
        self.ui.tree_preview.itemClicked.connect(self._locate_row)
        self.ui.tree_preview.setColumnWidth(0, 185)
        self.ui.line_edit_root_path.textChanged.connect(self._refresh_ui_state)

    # ---------- UI 状态 ----------

    def _refresh_ui_state(self) -> None:
        """根据表格/根目录内容刷新各按钮启用状态与预览树。"""
        items = self._refresh_preview()
        self.ui.btn_create_folders.setEnabled(bool(items) and not any(it.issue for it in items))
        self.ui.btn_fix_special_chars.setEnabled(bool(items))
        self.ui.btn_open_root.setEnabled(self._root_path().is_dir())

    def _on_table_changed(self, row: int, column: int) -> None:
        """cellChanged:末行有输入时追加一个空行(保证可继续向下输入),再刷新状态。"""
        tbl = self._paste_table()
        item = tbl.item(row, column)
        if row == tbl.rowCount() - 1 and item is not None and item.text():
            tbl.setRowCount(row + 2)
        self._refresh_ui_state()

    # ---------- 粘贴(Excel/单元格区域的 TSV) ----------

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """拦截粘贴表的 Ctrl+V:QTableWidget 原生不支持多单元格粘贴。"""
        if (
            obj is self.ui.table_paste
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.matches(QKeySequence.StandardKey.Paste)
            and self._paste_tsv_into_table()
        ):
            return True
        return super().eventFilter(obj, event)

    def _paste_tsv_into_table(self) -> bool:
        """把剪贴板 TSV 文本粘到当前单元格位置,按需扩行扩列。返回是否处理。

        解析委托 MkdirController.parse_tsv_grid(纯逻辑);无选中单元格时落到
        (0, 0)。填充期间阻塞 cellChanged,避免逐格触发预览重建,最后统一刷新。
        """
        clipboard = QApplication.clipboard()
        text = clipboard.text() if clipboard is not None else ""
        grid = self._controller.parse_tsv_grid(text)
        if not grid:
            return False

        tbl = self._paste_table()
        index = tbl.currentIndex()
        start_row = index.row() if index.isValid() else 0
        start_col = index.column() if index.isValid() else 0

        tbl.setRowCount(max(tbl.rowCount(), start_row + len(grid)))
        need_cols = start_col + max(len(cells) for cells in grid)
        if tbl.columnCount() < need_cols:
            tbl.setColumnCount(need_cols)
            for col in range(3, need_cols):
                if tbl.horizontalHeaderItem(col) is None:
                    tbl.setHorizontalHeaderItem(
                        col, QTableWidgetItem(self._controller.level_header(col + 1))
                    )

        tbl.blockSignals(True)
        try:
            for r, cells in enumerate(grid):
                for c, value in enumerate(cells):
                    item = tbl.item(start_row + r, start_col + c)
                    if item is None:
                        tbl.setItem(start_row + r, start_col + c, QTableWidgetItem(value))
                    else:
                        item.setText(value)
        finally:
            tbl.blockSignals(False)
        self._refresh_ui_state()
        return True

    # ---------- 错误提示 ----------

    def _show_error(self, message: str) -> None:
        self.ui.label_error.setText(message)
        self.ui.label_error.setVisible(bool(message))

    # ---------- 文件/目录 ----------

    def _browse_root(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择根目录")
        if d:
            self.ui.line_edit_root_path.setText(d)

    def _root_path(self) -> Path:
        # 选择器返回的前后空白可能是合法目录名的一部分。
        return Path(self.ui.line_edit_root_path.text() or ".")

    def _clear(self) -> None:
        self._paste_table().clearContents()
        # 清空后回到初始空行数(而非 0 行),保持可继续手动输入/粘贴
        self._paste_table().setRowCount(_INITIAL_ROWS)
        self._show_error("")
        self._refresh_ui_state()

    def _paste_table(self) -> QTableWidget:
        return self.ui.table_paste

    # ---------- 预览 ----------

    def _refresh_preview(self) -> list[FolderStructureItem]:
        """按层级合并树节点，保留每个目标的首行、重复提示和问题位置。"""
        tree: QTreeWidget = self.ui.tree_preview
        tree.clear()
        items = self._plan()
        self._displayed_plan = items
        root = self._root_path()
        nodes: dict[tuple[str, ...], QTreeWidgetItem] = {}
        repeats: dict[tuple[str, ...], int] = {}
        for item in items:
            parent: QTreeWidgetItem | None = None
            prefix: tuple[str, ...] = ()
            for level in item.levels:
                prefix += (level,)
                node = nodes.get(prefix)
                if node is None:
                    node = QTreeWidgetItem([level])
                    node.setData(0, Qt.ItemDataRole.UserRole, str(root.joinpath(*prefix)))
                    node.setData(1, Qt.ItemDataRole.UserRole, item.line)
                    node.setToolTip(0, str(root.joinpath(*prefix)))
                    if parent is None:
                        tree.addTopLevelItem(node)
                    else:
                        parent.addChild(node)
                    nodes[prefix] = node
                parent = node
            if parent is None:
                continue
            if item.destination is not None:
                parent.setToolTip(0, str(item.destination))
            if item.duplicate_of is not None:
                repeats[prefix] = repeats.get(prefix, 0) + 1
                continue
            parent.setText(1, f"{item.status} · 第 {item.line} 行")
            parent.setData(1, Qt.ItemDataRole.UserRole, item.line)
            parent.setToolTip(1, item.notice or f"点击定位到第 {item.line} 行")
            if item.notice:
                parent.setForeground(1, Qt.GlobalColor.darkRed)
            elif item.exists or item.stop_line is not None:
                parent.setForeground(1, Qt.GlobalColor.darkGray)
        for key, count in repeats.items():
            node = nodes[key]
            node.setText(1, node.text(1) + f" · 重复 {count} 行")
        tree.expandAll()
        total = len(items)
        self.ui.label_preview.setText(f"预览 {total} 行 · 点击目录定位原行" if total else "预览")
        self._show_error(self._plan_warning(items))
        return items

    @staticmethod
    def _plan_warning(items: list[FolderStructureItem]) -> str:
        invalid = [item for item in items if item.issue]
        if invalid:
            more = f"等 {len(invalid)} 行需更正。" if len(invalid) > 1 else ""
            return invalid[0].notice + more
        return next((item.notice for item in items if item.blocked_by is not None), "")

    def _locate_row(self, node: QTreeWidgetItem, column: int) -> None:
        line = node.data(1, Qt.ItemDataRole.UserRole)
        if isinstance(line, int):
            self._paste_table().setCurrentCell(line - 1, 0)
            self._paste_table().setFocus()

    # ---------- 特殊字符处理 ----------

    def _fix_special_chars(self) -> None:
        """处理粘贴表中的特殊字符:替换为下划线 或 直接删除。

        对应 service 的 replace_special_chars / remove_special_chars。
        """
        mode, ok = QInputDialog.getItem(
            self,
            "处理特殊字符",
            "选择处理方式:",
            ["替换为下划线", "删除"],
            0,
            editable=False,
        )
        if not ok:
            return
        is_delete = mode == "删除"
        process = self._svc.remove_special_chars if is_delete else self._svc.replace_special_chars
        action = "删除" if is_delete else "替换"
        plan = self._plan(lambda s: process(s.strip()).strip())
        problem = next((item for item in plan if item.issue), None)
        if problem:
            self._show_error(f"{problem.notice} 表格未更改，请先手动改名。")
            return

        tbl = self._paste_table()
        changed = 0
        # 暂时阻塞信号,避免 cellChanged 反复触发预览重建
        tbl.blockSignals(True)
        try:
            for r in range(tbl.rowCount()):
                for c in range(tbl.columnCount()):
                    item = tbl.item(r, c)
                    if item and item.text():
                        fixed = process(item.text())
                        if fixed != item.text():
                            item.setText(fixed)
                            changed += 1
        finally:
            tbl.blockSignals(False)
        self._refresh_ui_state()
        QMessageBox.information(self, "处理完成", f"已{action} {changed} 处特殊字符。")

    # ---------- 结构收集与校验 ----------

    def _table_rows(self) -> list[list[str]]:
        """从粘贴表格读取层级结构(按行,Tab 感知用列)。

        表格读取留在 View,结构构建委托给 controller(纯 Python,可单测)。
        """
        tbl = self._paste_table()
        rows: list[list[str]] = []
        for r in range(tbl.rowCount()):
            cells: list[str] = []
            for c in range(tbl.columnCount()):
                item = tbl.item(r, c)
                cells.append(item.text() if item else "")
            rows.append(cells)
        return rows

    def _collect_structures(self) -> list[tuple[str, ...]]:
        return self._controller.collect_structures(self._table_rows())

    def _plan(self, transform: Callable[[str], str] | None = None) -> list[FolderStructureItem]:
        entries = self._controller.indexed_structures(self._table_rows())
        return self._svc.build_folder_paths(
            self._root_path(),
            [levels for _, levels in entries],
            transform=transform or str.strip,
            line_numbers=[line for line, _ in entries],
        )

    def _find_invalid_names(self, structures: list[tuple[str, ...]]) -> list[str]:
        """返回含非法字符的文件夹名。"""
        return self._controller.find_invalid_names(structures)

    # ---------- 创建 ----------

    def _selected_strategy(self) -> ConflictStrategy:
        return _CONFLICT_OPTIONS.get(self._combo_conflict.currentText(), ConflictStrategy.MERGE)

    def _make_skip_callback(self) -> Callable[[FolderStructureItem], bool]:
        """构造逐个确认回调:对已存在文件夹弹窗询问,返回 True 表示跳过。

        对应 service.create_folders 的 skip_callback 参数(CONFIRM 策略)。
        """

        def _ask(item: FolderStructureItem) -> bool:
            reply = QMessageBox.question(
                self,
                "文件夹已存在",
                f"已存在:\n{item.path}\n\n是否跳过?(选「否」则保留/合并)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            return reply == QMessageBox.StandardButton.Yes

        return _ask

    def _create_folders(self) -> None:
        displayed = self._displayed_plan
        items = self._plan()
        if not items:
            QMessageBox.information(self, "提示", "请先在表格中粘贴或输入文件夹结构。")
            return
        if any(it.issue for it in items):
            self._refresh_ui_state()
            return
        if len(displayed) != len(items):
            self._refresh_ui_state()
            QMessageBox.information(self, "预览已更新", "行数已改变，请重新核对后再创建。")
            return
        for old, new in zip(displayed, items, strict=True):
            if (
                old.line != new.line
                or old.path.parts != new.path.parts
                or old.destination is None
                or new.destination is None
                or old.destination.parts != new.destination.parts
            ):
                self._refresh_ui_state()
                QMessageBox.information(
                    self,
                    "预览已更新",
                    f"第 {new.line} 行的目录指向已改变。本次未创建，请重新核对。\n"
                    f"原目标：{old.destination or old.path}\n现目标：{new.destination or new.path}",
                )
                return
        warning = self._plan_warning(items)
        self._show_error(warning)
        redirected = [
            it
            for it in items
            if it.destination is not None and it.destination.parts != it.path.absolute().parts
        ]
        root = self._root_path()
        repeats = sum(it.duplicate_of is not None for it in items)
        existing = sum(it.exists and it.duplicate_of is None for it in items)
        strategy = self._selected_strategy()
        strategy_label = {
            ConflictStrategy.MERGE: "合并",
            ConflictStrategy.SKIP: "跳过",
            ConflictStrategy.CONFIRM: "逐个确认",
        }[strategy]
        reply = QMessageBox.question(
            self,
            "确认创建",
            f"在 {root.absolute()} 下处理 {len(items)} 行。\n"
            f"已存在 {existing} 个（{strategy_label}），重复 {repeats} 行只处理一次。"
            + (
                f"\n{len(redirected)} 行的实际路径与输入不同，悬停目录名可查看。"
                f"\n第 {redirected[0].line} 行实际目标：{redirected[0].destination}"
                if redirected
                else ""
            )
            + (f"\n{warning}" if warning else ""),
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._displayed_plan is not displayed or strategy != self._selected_strategy():
            QMessageBox.information(self, "预览已更新", "表格、目录或处理方式已改变，请重新确认。")
            return
        # CONFIRM 策略:对每个已存在文件夹弹窗询问是否跳过
        skip_callback = self._make_skip_callback() if strategy == ConflictStrategy.CONFIRM else None
        history_error = ""
        try:
            result = self._svc.create_folders(
                items,
                strategy,
                skip_callback=skip_callback,
                root=str(root),
                structure_count=len(items),
            )
        except HistorySaveError as error:
            result = cast(CreateResult, error.result)
            history_error = str(error)
        # 历史记录已下沉 FolderCreatorService.create_folders(注入了 history_store)
        QMessageBox.information(
            self,
            "完成" if result.success and not history_error else "出错",
            f"新建 {result.created_count}, 跳过 {result.skipped_count}, "
            f"保留 {result.kept_count}, 重复 {result.duplicate_count}, 共 {result.total_count} 行"
            + (f"\n{result.error_message}" if result.error_message else "")
            + (f"\n{history_error}" if history_error else ""),
        )
        self._refresh_ui_state()

    def _open_root(self) -> None:
        import os
        import sys

        root = str(self._root_path())
        if sys.platform == "win32":
            os.startfile(root)
        elif sys.platform == "darwin":
            import subprocess

            subprocess.Popen(["open", root])
        else:
            import subprocess

            subprocess.Popen(["xdg-open", root])

    def closeEvent(self, event: QCloseEvent) -> None:
        super().closeEvent(event)
