"""分批选件时，列表直接说明哪个部门的材料被选入、是否复选。"""

import os
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QPersistentModelIndex, Qt
from PySide6.QtWidgets import QListView

from file_toolbox.gui.file_models import FileListModel


def _read(model, role=Qt.ItemDataRole.DisplayRole):
    return [model.index(i, 0).data(role) for i in range(model.rowCount())]


def test_later_department_disambiguates_selected_row_and_earlier_repeats(app):
    view = QListView()
    east, west = (Path("资料") / name / "十二月" / "交接" / "月报.xml" for name in ("东区", "西区"))
    other = Path("资料/统计.xlsx")
    files = [east, other]
    model = FileListModel(files, False, view)
    view.setModel(model)
    view.setCurrentIndex(model.index(0, 0))
    first = QPersistentModelIndex(view.currentIndex())
    assert _read(model) == ["月报.xml", "统计.xlsx"]
    model.append_paths([east])
    assert "复选" in _read(model)[2] and "月报.xml" in _read(model)[2]
    changed = []
    model.dataChanged.connect(lambda a, b, _: changed.extend(range(a.row(), b.row() + 1)))
    model.append_paths([west])
    labels = _read(model)
    assert {0, 2} <= set(changed)
    assert first.isValid() and view.currentIndex() == first
    assert "东区" in labels[0] and "西区" in labels[3] and "东区" in labels[2]
    assert "复选" in labels[2] and "复选" not in labels[3]
    assert all("资料" not in label for label in labels)
    assert labels[1] == other.name
    assert model.files is files
    assert _read(model, Qt.ItemDataRole.ToolTipRole) == list(map(str, [east, other, east, west]))
    model.replace_paths([west, east, west])
    new = _read(model)
    assert "西区" in new[0] and "东区" in new[1] and "复选" in new[2] and "西区" in new[2]
    model.replace_paths([west])
    assert _read(model) == ["月报.xml"]
    model.replace_paths([])
    model.append_paths([east])
    assert _read(model) == ["月报.xml"]


@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_spellings_keep_a_visible_source_without_accessing_disk(app, monkeypatch, reverse):
    leaf = Path("十二月/交接/月报.xlsx")
    files = [Path(prefix) / leaf for prefix in ("İ", "i\u0307", "东北/东", "西南/东", "东", "西")]
    files += [leaf, Path("外地") / leaf, Path("月报.xlsx")]
    if os.name == "nt":
        files += [Path("C:/财务") / leaf, Path("D:/财务") / leaf]
    if reverse:
        files.reverse()

    def forbidden(*args, **kwargs):
        pytest.fail("列表展示不应重新探测磁盘")

    parent = QListView()
    model = FileListModel([], False, parent)
    with monkeypatch.context() as guard:
        for method in ("resolve", "stat", "iterdir"):
            guard.setattr(Path, method, forbidden)
        for path in files:
            model.append_paths([path])
        labels = _read(model)
    assert len(set(labels)) == len(files)
    assert all("月报.xlsx" in item and "复选" not in item for item in labels)
    assert _read(model, Qt.ItemDataRole.ToolTipRole) == list(map(str, files))


def test_unrelated_additions_do_not_refresh_or_rebuild_old_choices(app):
    class InputList(list):
        def __iter__(self):
            pytest.fail("追加一批不应重扫以前的输入")

    parent = QListView()
    files = InputList()
    model = FileListModel(files, False, parent)
    changed = []
    model.dataChanged.connect(lambda a, b, _: changed.append((a.row(), b.row())))
    for offset in range(0, 1024, 64):
        model.append_paths([Path(f"目录/文档{i}.txt") for i in range(offset, offset + 64)])
    assert not changed
    model.append_paths([Path("补充/文档17.txt")])
    assert changed == [(17, 17)]
    assert "目录" in model.index(17, 0).data()
    assert "补充" in model.index(1024, 0).data()


def test_full_path_mode_does_not_shorten_rename_or_replace_inputs(app):
    parent = QListView()
    files = [Path("东/交接/月报.txt"), Path("西/交接/月报.txt")]
    model = FileListModel(files, True, parent)
    model.append_paths([files[0]])
    assert _read(model) == _read(model, Qt.ItemDataRole.ToolTipRole) == list(map(str, files))


@pytest.mark.parametrize("as_directory", [False, True])
def test_reselection_marker_is_distinct_from_literal_source_names(app, as_directory):
    parent = QListView()
    model = FileListModel([], False, parent)
    names = [
        "东区",
        "复选第 1 行 · 东区",
        "文件 · 复选第 1 行 · 东区",
        "文件 · 文件 · 复选第 1 行 · 东区",
    ]
    sources = [Path(name, "月报.xml") if as_directory else Path(name + ".xml") for name in names]
    selected = [sources[0], *sources]
    for source in selected:
        model.append_paths([source])
    labels = _read(model)
    assert len(set(labels)) == len(selected)
    assert [i for i, label in enumerate(labels) if label.startswith("复选第 ")] == [1]
    assert all(name in label for name, label in zip(names, labels[:1] + labels[2:], strict=True))
    assert _read(model, Qt.ItemDataRole.ToolTipRole) == list(map(str, selected))
