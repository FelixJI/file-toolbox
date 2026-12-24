"""mkdir_tab 未覆盖分支补充测试。

覆盖:_browse_root、_refresh_preview 分支、_fix_special_chars、_make_skip_callback、
_create_folders 各路径、_open_root、closeEvent。
"""

import pytest

pytest.importorskip("PySide6.QtWidgets")

from pathlib import Path

from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.gui.dialogs.mkdir_tab import BatchFolderCreatorDialog


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def dlg(app, tmp_path):
    d = BatchFolderCreatorDialog()
    d._history = JsonHistoryStore(tmp_path)
    return d


def _fill_row(dlg, row, *values):
    """填充一行单元格。"""
    dlg.ui.table_paste.setRowCount(max(dlg.ui.table_paste.rowCount(), row + 1))
    for col, val in enumerate(values):
        from PySide6.QtWidgets import QTableWidgetItem

        dlg.ui.table_paste.setItem(row, col, QTableWidgetItem(val))


# ---------------------------------------------------------------------------
# _browse_root(行 115-118)
# ---------------------------------------------------------------------------


def test_browse_root_sets_path(dlg, monkeypatch, tmp_path):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(tmp_path))
    dlg._browse_root()
    assert dlg.ui.line_edit_root_path.text() == str(tmp_path)


def test_browse_root_cancelled(dlg, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    dlg._browse_root()
    assert dlg.ui.line_edit_root_path.text() == ""


# ---------------------------------------------------------------------------
# _show_error(行 109-111,已部分覆盖)
# ---------------------------------------------------------------------------


def test_show_error_empty_hides(dlg):
    dlg._show_error("")
    assert dlg.ui.label_error.isHidden()


# ---------------------------------------------------------------------------
# _refresh_preview 分支(行 150-156)
# ---------------------------------------------------------------------------


def test_refresh_preview_empty_no_tree(dlg):
    """无结构 → 不填充树(行 139-140)。"""
    dlg._refresh_preview()
    assert dlg.ui.tree_preview.topLevelItemCount() == 0


def test_refresh_preview_builds_tree(dlg, tmp_path):
    """有结构 → 构建预览树,含已存在节点灰显(行 145-163)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    (tmp_path / "exists").mkdir()  # 已存在 → 灰显分支
    _fill_row(dlg, 0, "exists", "sub")
    dlg._refresh_preview()
    assert dlg.ui.tree_preview.topLevelItemCount() >= 1


def test_refresh_preview_shared_prefix_dedup(dlg, tmp_path):
    """共享前缀的节点不重复创建(行 150-152 continue 分支)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    _fill_row(dlg, 0, "a", "b")
    _fill_row(dlg, 1, "a", "c")  # 'a' 共享
    dlg._refresh_preview()
    # 顶层只有 'a' 一个
    assert dlg.ui.tree_preview.topLevelItemCount() == 1


# ---------------------------------------------------------------------------
# _fix_special_chars(行 167-202)
# ---------------------------------------------------------------------------


def test_fix_special_chars_replace(dlg, monkeypatch):
    """选'替换为下划线' → 替换非法字符(行 172-202)。"""
    _fill_row(dlg, 0, "a*b")
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: ("替换为下划线", True))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    dlg._fix_special_chars()
    assert dlg.ui.table_paste.item(0, 0).text() == "a_b"


def test_fix_special_chars_delete(dlg, monkeypatch):
    """选'删除' → 删除非法字符。"""
    _fill_row(dlg, 0, "a*b")
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: ("删除", True))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    dlg._fix_special_chars()
    assert dlg.ui.table_paste.item(0, 0).text() == "ab"


def test_fix_special_chars_cancelled(dlg, monkeypatch):
    """取消 → 不处理(行 180-181)。"""
    _fill_row(dlg, 0, "a*b")
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: ("替换为下划线", False))
    dlg._fix_special_chars()
    assert dlg.ui.table_paste.item(0, 0).text() == "a*b"


def test_fix_special_chars_no_change(dlg, monkeypatch):
    """无非法字符 → changed=0。"""
    _fill_row(dlg, 0, "normal")
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: ("替换为下划线", True))
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(str(a)) or QMessageBox.StandardButton.Ok,
    )
    dlg._fix_special_chars()
    assert info_calls


# ---------------------------------------------------------------------------
# _make_skip_callback(行 230-246)
# ---------------------------------------------------------------------------


def test_make_skip_callback_yes(dlg, monkeypatch):
    """callback:question Yes → 返回 True(跳过)。"""
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    cb = dlg._make_skip_callback()
    from file_toolbox.core.batch_mkdir import FolderStructureItem

    assert cb(FolderStructureItem(path=Path("x"), levels=("x",))) is True


def test_make_skip_callback_no(dlg, monkeypatch):
    """callback:question No → 返回 False(保留)。"""
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    cb = dlg._make_skip_callback()
    from file_toolbox.core.batch_mkdir import FolderStructureItem

    assert cb(FolderStructureItem(path=Path("x"), levels=("x",))) is False


# ---------------------------------------------------------------------------
# _create_folders(行 248-304)
# ---------------------------------------------------------------------------


def test_create_folders_no_structures_warns(dlg, monkeypatch):
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(1) or QMessageBox.StandardButton.Ok,
    )
    dlg._create_folders()
    assert info_calls


def test_create_folders_invalid_chars_shows_error(dlg, tmp_path, monkeypatch):
    """含非法字符 → show_error(行 254-263)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    _fill_row(dlg, 0, "a*b")  # 非法 *
    dlg._create_folders()
    assert not dlg.ui.label_error.isHidden()
    assert "非法字符" in dlg.ui.label_error.text()


def test_create_folders_many_invalid_etc_suffix(dlg, tmp_path):
    """超过 5 个非法名 → 加 ' 等'(行 260)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    # 6 行,每行一个含非法字符的文件夹名
    for i in range(6):
        _fill_row(dlg, i, f"a{i}*b")
    dlg._create_folders()
    assert "等" in dlg.ui.label_error.text()


def test_create_folders_success_merge(dlg, monkeypatch, tmp_path):
    """确认 Yes + merge → 创建成功(行 266-303)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    _fill_row(dlg, 0, "newdir")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(1) or QMessageBox.StandardButton.Ok,
    )
    dlg._create_folders()
    assert (tmp_path / "newdir").exists()
    assert info_calls


def test_create_folders_declined(dlg, monkeypatch, tmp_path):
    """确认 No → 不创建(行 281-282)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    _fill_row(dlg, 0, "newdir")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    dlg._create_folders()
    assert not (tmp_path / "newdir").exists()


def test_create_folders_confirm_strategy(dlg, monkeypatch, tmp_path):
    """CONFIRM 策略 → 用 skip_callback(行 283-285)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    (tmp_path / "exists").mkdir()  # 已存在 → 触发 callback
    _fill_row(dlg, 0, "exists")
    # 设 combo 到 CONFIRM
    dlg._combo_conflict.setCurrentText("逐个确认")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    dlg._create_folders()


def test_create_folders_failure_shown(dlg, monkeypatch, tmp_path):
    """create 失败 → information 显示错误(行 300-303)。"""
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    _fill_row(dlg, 0, "newdir")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    # mock create_folders 返回失败
    from file_toolbox.core.batch_mkdir import CreateResult

    monkeypatch.setattr(
        dlg._svc,
        "create_folders",
        lambda *a, **k: CreateResult(0, 0, 1, False, "创建失败原因"),
    )
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(str(a)) or QMessageBox.StandardButton.Ok,
    )
    dlg._create_folders()
    assert any("创建失败原因" in s for s in info_calls)


# ---------------------------------------------------------------------------
# _open_root(行 306-320)
# ---------------------------------------------------------------------------


def test_open_root_windows(dlg, monkeypatch, tmp_path):
    """win32 → os.startfile(行 311-312)。"""
    import os
    import sys

    monkeypatch.setattr(sys, "platform", "win32")
    started = []
    monkeypatch.setattr(os, "startfile", lambda p: started.append(p), raising=False)
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    dlg._open_root()
    assert started


def test_open_root_darwin(dlg, monkeypatch, tmp_path):
    """darwin → subprocess.Popen(['open', ...])(行 313-316)。"""
    import subprocess
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a))
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    dlg._open_root()
    assert calls and "open" in calls[0][0]


def test_open_root_linux(dlg, monkeypatch, tmp_path):
    """linux → subprocess.Popen(['xdg-open', ...])(行 317-320)。"""
    import subprocess
    import sys

    monkeypatch.setattr(sys, "platform", "linux")
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a))
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    dlg._open_root()
    assert calls and "xdg-open" in calls[0][0]


# ---------------------------------------------------------------------------
# closeEvent(行 322-323)
# ---------------------------------------------------------------------------


def test_close_event(dlg):
    from PySide6.QtGui import QCloseEvent

    dlg.closeEvent(QCloseEvent())  # 不抛即通过


@pytest.mark.parametrize("partial_failure", [False, True])
def test_create_folders_history_failure_keeps_result_and_refresh(
    dlg, monkeypatch, tmp_path, partial_failure
):
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    _fill_row(dlg, 0, "created", "child")
    if partial_failure:
        (tmp_path / "blocked").write_text("occupied")
        _fill_row(dlg, 1, "blocked", "child")
    calls, messages, refreshed = [], [], []

    def fail(*args, **kwargs):
        calls.append(True)
        raise OSError("history unavailable")

    monkeypatch.setattr(JsonHistoryStore, "add_record", fail)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: messages.append(a[1:]))
    monkeypatch.setattr(dlg, "_refresh_ui_state", lambda: refreshed.append(True))
    dlg._create_folders()
    assert calls == [True] and refreshed == [True]
    assert (tmp_path / "created/child").is_dir()
    assert len(messages) == 1 and messages[0][0] == "出错"
    assert "新建 1" in messages[0][1] and "history unavailable" in messages[0][1]
    if partial_failure:
        assert "创建文件夹失败" in messages[0][1] and "blocked" in messages[0][1]
        assert (tmp_path / "blocked").read_text() == "occupied"


@pytest.mark.parametrize(
    "choice,first,second,reason",
    [
        ("替换为下划线", "甲?部", "甲*部", "冲突"),
        ("删除", "A*部", "A部", "冲突"),
        ("删除", "*", "A部", "空"),
        ("删除", ".*.", "A部", ".."),
    ],
)
def test_character_fix_never_silently_combines_or_removes_levels(
    dlg, tmp_path, monkeypatch, choice, first, second, reason
):
    root = tmp_path / "本月"
    dlg.ui.line_edit_root_path.setText(str(root))
    _fill_row(dlg, 0, first, "甲组")
    _fill_row(dlg, 2, second, "乙组")
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: (choice, True))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    dlg.ui.btn_fix_special_chars.click()
    assert reason in dlg.ui.label_error.text() and "未更改" in dlg.ui.label_error.text()
    assert dlg.ui.table_paste.item(0, 0).text() == first
    assert dlg.ui.table_paste.item(2, 0).text() == second
    assert not root.exists()


def test_mkdir_preview_locates_file_and_duplicate_then_allows_repair(dlg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    (tmp_path / "原有").mkdir()
    occupied = tmp_path / "票据"
    occupied.write_text("保留", encoding="utf-8")
    _fill_row(dlg, 0, "原有")
    _fill_row(dlg, 1, "清单", "本月")
    _fill_row(dlg, 3, "票据", "明细")
    _fill_row(dlg, 4, "合同")
    _fill_row(dlg, 5, "清单", "本月")
    tree = dlg.ui.tree_preview
    assert "已存在" in tree.topLevelItem(0).text(1)
    assert "重复" in tree.topLevelItem(1).child(0).text(1)
    assert "文件占位" in tree.topLevelItem(2).child(0).text(1)
    assert "暂不创建" in tree.topLevelItem(3).text(1)
    assert "第 4 行" in dlg.ui.label_error.text()
    tree.itemClicked.emit(tree.topLevelItem(2).child(0), 1)
    assert dlg.ui.table_paste.currentRow() == 3
    questions, results = [], []

    def confirm(*args):
        questions.append(args[2])
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: results.append(args[2]))
    dlg.ui.btn_create_folders.click()
    assert "第 4 行" in questions[0] and "停止" in questions[0]
    assert "未处理 2" in results[0] and not (tmp_path / "合同").exists()
    assert (tmp_path / "清单/本月").is_dir()
    dlg.ui.table_paste.item(3, 0).setText("票据副本")
    assert dlg.ui.label_error.isHidden()
    dlg.ui.btn_create_folders.click()
    assert "新建 2" in results[1]
    assert (tmp_path / "票据副本/明细").is_dir() and (tmp_path / "合同").is_dir()
    assert occupied.read_text(encoding="utf-8") == "保留"


def test_parent_directory_cell_never_reaches_confirmation(dlg, tmp_path, monkeypatch):
    dlg.ui.line_edit_root_path.setText(str(tmp_path / "本月"))
    calls = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: calls.append(args))
    _fill_row(dlg, 1, "..", "报销")
    dlg.ui.btn_create_folders.click()
    assert not calls
    assert "第 2 行" in dlg.ui.label_error.text() and ".." in dlg.ui.label_error.text()
    assert not (tmp_path / "报销").exists()


def test_trimmed_parent_collision_requires_explicit_correction(dlg, tmp_path):
    dlg.ui.line_edit_root_path.setText(str(tmp_path / "本月"))
    _fill_row(dlg, 0, "业务部 ", "合同")
    _fill_row(dlg, 1, "业务部", "票据")
    assert not dlg.ui.btn_create_folders.isEnabled()
    assert "冲突" in dlg.ui.label_error.text()
    dlg.ui.table_paste.item(0, 0).setText("业务部")
    assert dlg.ui.btn_create_folders.isEnabled()
    assert dlg.ui.tree_preview.topLevelItemCount() == 1
    assert not (tmp_path / "本月").exists()


def test_root_picker_keeps_final_ideographic_space(dlg, tmp_path, monkeypatch):
    chosen = tmp_path / "十二月\u3000"
    other = tmp_path / "十二月"
    chosen.mkdir()
    other.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(chosen))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: None)
    dlg.ui.btn_browse_root.click()
    _fill_row(dlg, 0, "财务")
    target = chosen / "财务"
    assert Path(dlg.ui.tree_preview.topLevelItem(0).toolTip(0)) == target
    dlg.ui.btn_create_folders.click()
    assert target.is_dir() and not (other / "财务").exists()


def test_preview_redirect_requires_a_new_confirmation(dlg, tmp_path, monkeypatch):
    root = tmp_path / "十月"
    other = tmp_path / "十一月"
    root.mkdir()
    other.mkdir()
    dlg.ui.line_edit_root_path.setText(str(root))
    _fill_row(dlg, 0, "财务")
    resolve = Path.resolve

    def changed(path, *args, **kwargs):
        if path.is_relative_to(root):
            path = other / path.relative_to(root)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", changed)
    questions, notices = [], []
    monkeypatch.setattr(QMessageBox, "information", lambda *a: notices.append(a[2]))
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a: questions.append(a[2]) or QMessageBox.StandardButton.No
    )
    dlg.ui.btn_create_folders.click()
    assert not questions and "重新" in notices[0] and "十一月" in notices[0]
    assert "十一月" in dlg.ui.tree_preview.topLevelItem(0).toolTip(0)
    dlg.ui.btn_create_folders.click()
    assert "十一月" in questions[0]
    assert not list(root.iterdir()) and not list(other.iterdir())


def test_preview_edited_while_confirming_never_creates_old_rows(dlg, tmp_path, monkeypatch):
    dlg.ui.line_edit_root_path.setText(str(tmp_path))
    _fill_row(dlg, 0, "财务")
    notices = []

    def confirm(*args):
        dlg.ui.table_paste.item(0, 0).setText("法务")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: notices.append(a[2]))
    dlg.ui.btn_create_folders.click()
    assert not (tmp_path / "财务").exists() and not (tmp_path / "法务").exists()
    assert "重新" in notices[0]
