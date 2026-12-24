from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import (
    QAbstractListModel,
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
)
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import QTableView

_ROOT_INDEX = QModelIndex()


@dataclass(slots=True)
class _SourceLabel:
    first: int
    last: int
    text: str


class _SelectionLabels:
    """从文件名向上区分同名来源。复选共用标签，追加时只扩展遇到冲突的旧行。"""

    def __init__(self) -> None:
        self._rows: list[_SourceLabel] = []
        # 每个后缀要么对应一个来源，要么已有多个来源，须多看一级目录。
        self._tails: dict[tuple[str, ...], _SourceLabel | None] = {}

    @staticmethod
    def _parts(path: Path) -> tuple[str, ...]:
        # 空段只标记相对根，不会与实际目录重合。
        return path.parts if path.anchor else ("", *path.parts)

    @staticmethod
    def _text(path: Path, tail: tuple[str, ...]) -> str:
        if not tail[0]:
            return f"./{path.as_posix()}"
        if path.anchor and len(tail) == len(path.parts):
            return path.as_posix()
        return "/".join(tail)

    def extend(self, files: list[Path]) -> tuple[int, int] | None:
        start = len(self._rows)
        first, last = start, -1
        for row in range(start, len(files)):
            path = files[row]
            parts = self._parts(path)
            for depth in range(1, len(parts) + 1):
                tail = parts[-depth:]
                if tail not in self._tails:
                    label = _SourceLabel(row, row, self._text(path, tail))
                    self._tails[tail] = label
                    self._rows.append(label)
                    break
                other = self._tails[tail]
                if other is None:
                    continue
                previous = files[other.first]
                if str(previous) == str(path):
                    other.last = row
                    self._rows.append(other)
                    break
                self._tails[tail] = None
                longer = self._parts(previous)[-depth - 1 :]
                self._tails[longer] = other
                other.text = self._text(previous, longer)
                first = min(first, other.first)
                last = max(last, other.last)
        return (first, min(last, start - 1)) if first < start else None

    def display(self, row: int) -> str:
        label = self._rows[row]
        if label.first != row:
            return f"复选第 {label.first + 1} 行 · {label.text}"
        # 真实文件名也可能以复选提示开头。连同说明文字本身一起区分，避免二次重名。
        if label.text.startswith(("复选第 ", "文件 · ")):
            return f"文件 · {label.text}"
        return label.text


class FileListModel(QAbstractListModel):
    """文件数据为权威，GUI 线程一次通知一批插入。"""

    def __init__(self, files: list[Path], full_path: bool, parent: QObject) -> None:
        super().__init__(parent)
        self.files = files
        self.full_path = full_path
        self._labels = _SelectionLabels()
        if not full_path:
            self._labels.extend(files)

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = _ROOT_INDEX) -> int:
        return 0 if parent.isValid() else len(self.files)

    def data(
        self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        if not index.isValid() or not 0 <= index.row() < len(self.files):
            return None
        path = self.files[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return str(path) if self.full_path else self._labels.display(index.row())
        if role == Qt.ItemDataRole.ToolTipRole:
            return str(path)
        return None

    def append_paths(self, paths: list[Path]) -> None:
        if paths:
            start = len(self.files)
            self.beginInsertRows(QModelIndex(), start, start + len(paths) - 1)
            self.files.extend(paths)
            changed = None if self.full_path else self._labels.extend(self.files)
            self.endInsertRows()
            if changed:
                first, last = changed
                self.dataChanged.emit(
                    self.index(first, 0), self.index(last, 0), [Qt.ItemDataRole.DisplayRole]
                )

    def replace_paths(self, paths: list[Path]) -> None:
        self.beginResetModel()
        self.files[:] = paths
        self._labels = _SelectionLabels()
        if not self.full_path:
            self._labels.extend(self.files)
        self.endResetModel()


class FileTableModel(QAbstractTableModel):
    """预览/结果只保存数据，避免为每个单元格分配 Qt item。"""

    def __init__(self, headers: list[str], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.headers = headers
        self.rows: list[tuple[list[str], QColor | None]] = []
        self._source_paths: list[Path] = []
        self._emphasized: frozenset[int] = frozenset()
        self._bold = QFont()
        self._bold.setBold(True)

    def source_path(self, row: int) -> Path | None:
        return self._source_paths[row] if 0 <= row < len(self._source_paths) else None

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = _ROOT_INDEX) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = _ROOT_INDEX) -> int:
        return 0 if parent.isValid() else len(self.headers)

    def data(
        self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        if (
            not index.isValid()
            or not 0 <= index.row() < len(self.rows)
            or not 0 <= index.column() < len(self.headers)
        ):
            return None
        if role == Qt.ItemDataRole.ToolTipRole and index.column() == 0:
            source = self.source_path(index.row())
            if source is not None:
                return str(source)
        if role == Qt.ItemDataRole.FontRole and index.column() == len(self.headers) - 1:
            return self._bold if index.row() in self._emphasized else None
        values, color = self.rows[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return values[index.column()] if index.column() < len(values) else None
        if role == Qt.ItemDataRole.BackgroundRole:
            return color
        return None

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        if role == Qt.ItemDataRole.DisplayRole:
            if orientation == Qt.Orientation.Horizontal:
                return self.headers[section] if 0 <= section < len(self.headers) else None
            return section + 1 if 0 <= section < len(self.rows) else None
        return None

    def replace_rows(
        self,
        rows: Sequence[tuple[list[str], QColor | None]],
        *,
        paths: Sequence[Path] | None = None,
        emphasized: Sequence[int] = (),
    ) -> None:
        if paths is not None and len(paths) != len(rows):
            raise ValueError("预览行与源文件数量不一致")
        self.beginResetModel()
        self._source_paths = list(paths) if paths is not None else []
        self._emphasized = frozenset(emphasized)
        self.rows = list(rows)
        self.endResetModel()

    def append_rows(
        self, rows: Sequence[tuple[list[str], QColor | None]], *, paths: Sequence[Path]
    ) -> None:
        """导入批次的来源与行同时发布，取消或重导不依赖整表刷新。"""
        if len(paths) != len(rows) or len(self._source_paths) != len(self.rows):
            raise ValueError("预览行与源文件数量不一致")
        if rows:
            start = len(self.rows)
            self.beginInsertRows(QModelIndex(), start, start + len(rows) - 1)
            self._source_paths.extend(paths)
            self.rows.extend(rows)
            self.endInsertRows()

    def update_rows(self, rows: Sequence[tuple[list[str], QColor | None]]) -> None:
        count = min(len(rows), len(self.rows))
        if count:
            self.rows[:count] = list(rows[:count])
            self.dataChanged.emit(self.index(0, 0), self.index(count - 1, len(self.headers) - 1))


def table_model(view: QTableView) -> FileTableModel:
    model = view.model()
    assert isinstance(model, FileTableModel)
    return model
