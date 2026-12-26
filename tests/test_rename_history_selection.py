"""通过真实历史对话框验证撤销后打开的改名清单。"""

from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import dispose_test_windows, wait_page
from PySide6.QtWidgets import QApplication, QMessageBox

from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy
from file_toolbox.core.batch_rename import FileRenameService
from file_toolbox.gui.dialogs.history_dialog import HistoryDialog
from file_toolbox.gui.main_window import MainWindow


@pytest.fixture
def session(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.chdir(tmp_path)
    with use_data_root_policy(GuiDataRootPolicy(tmp_path / "data")):
        window = MainWindow()
        assert window.navigate_to("rename")
        page = window._rename_tab
        page.operations = [{"type": "add_prefix", "params": {"text": "归档-"}}]
        page._refresh_operation_list()
        notices, dialogs = [], []

        def opened(dialog):
            dialogs.append(dialog)
            return 0

        monkeypatch.setattr(HistoryDialog, "exec", opened)
        monkeypatch.setattr(QMessageBox, "information", lambda _, title, msg: notices.append(msg))
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)

        def history():
            window._open_history_for_tool("rename")
            return dialogs[-1]

        try:
            yield window, page, history, notices
        finally:
            wait_page(page)
            window.close()
            app.processEvents()
            dispose_test_windows([window])


def _preview(page, files):
    page.selected_files = files
    page.ui.btn_refresh_preview.click()
    wait_page(page)


def _undo(dialog, index=0):
    dialog.list_widget.setCurrentRow(index)
    dialog.btn_undo.click()


def _archive(window, *names):
    sources = [Path(name).absolute() for name in names]
    for path in sources:
        path.write_text(path.stem, encoding="utf-8")
    mapping = {p: p.with_name("归档-" + p.name) for p in sources}
    assert FileRenameService(window._history).execute_rename(mapping) == (len(sources), [])
    return sources, list(mapping.values())


@pytest.mark.parametrize("relative", [False, True])
def test_undo_detaches_the_prior_plan_and_never_selects_a_new_arrival(session, relative):
    window, page, history, notices = session
    original = Path("原件.txt")
    original.write_bytes(b"740")
    previous = Path("归档-原件.txt")
    other = Path("乙.txt")
    other.write_bytes(b"230")
    _preview(page, [original if relative else original.absolute()])
    page.ui.btn_execute.click()
    wait_page(page)
    assert previous.read_bytes() == b"740"
    # 预览自动刷新过，原计划会再加一次前缀。
    assert page.ui.btn_execute.isEnabled()
    window.btn_history.click()
    dialog = window.findChildren(HistoryDialog)[-1]
    _undo(dialog)
    assert list(map(Path.absolute, page.selected_files)) == [original.absolute()]
    assert not page.ui.btn_execute.isEnabled() and not page._preview_plan
    assert "撤销" in page.ui.preview_hint.text()
    assert original.read_bytes() == b"740" and not previous.exists()

    previous.write_bytes(b"new")
    _preview(page, [*page.selected_files, other])
    assert page._ready_count == 1
    page.ui.btn_execute.click()
    wait_page(page)
    assert previous.read_bytes() == b"new" and original.read_bytes() == b"740"
    assert not Path("归档-归档-原件.txt").exists()
    assert Path("归档-乙.txt").read_bytes() == b"230"


def test_partial_undo_preserves_order_and_does_not_restore_a_removed_row(session, monkeypatch):
    window, page, history, notices = session
    (a, b, c), (x, y, z) = _archive(window, "甲.txt", "乙.txt", "丙.txt")
    extra = Path("附表.txt").absolute()
    extra.write_bytes(b"extra")
    _preview(page, [y, extra, x])
    b.write_bytes(b"occupied")
    dialog = history()
    snapshot = page._preview_snapshot
    with monkeypatch.context() as decline:
        decline.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
        _undo(dialog)
    assert page._preview_snapshot is snapshot and x.exists() and y.exists() and z.exists()

    _undo(dialog)
    assert page.selected_files == [y, extra, a]
    assert c.exists() and not z.exists() and b.read_bytes() == b"occupied"
    assert "部分失败" in notices[-1] and "剩余 1 个" in dialog.list_widget.item(0).text()
    assert not page.ui.btn_execute.isEnabled()
    b.rename("占位.txt")
    _undo(dialog)
    assert page.selected_files == [b, extra, a]
    assert [p.read_text(encoding="utf-8") for p in page.selected_files] == ["乙", "extra", "甲"]
    assert Path("占位.txt").read_bytes() == b"occupied"
    assert window._history.get_records("rename")[0]["undone"]


def test_unrelated_history_leaves_preview_intact_and_two_undos_follow_the_row(session):
    window, page, history, notices = session
    (original,), (middle,) = _archive(window, "申请单.txt")
    last = middle.with_name("复核.txt")
    assert FileRenameService(window._history).execute_rename({middle: last}) == (1, [])
    _archive(window, "其他.txt")
    _preview(page, [last])
    snapshot = page._preview_snapshot
    dialog = history()
    _undo(dialog, 0)
    assert page._preview_snapshot is snapshot and page.selected_files == [last]
    _undo(dialog, 1)
    assert page.selected_files == [middle] and not page.ui.btn_execute.isEnabled()
    _undo(dialog, 2)
    assert page.selected_files == [original] and original.read_text(encoding="utf-8") == "申请单"
    assert not last.exists() and not middle.exists()


def test_undo_follows_real_move_even_when_progress_cannot_be_saved(session, monkeypatch):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "审批.txt")
    _preview(page, [current])
    store = window._history
    update = store.update_record_data

    def fail_after_rename(*args, **kwargs):
        if original.is_file():
            raise OSError("模拟落盘失败")
        return update(*args, **kwargs)

    monkeypatch.setattr(store, "update_record_data", fail_after_rename)
    dialog = history()
    _undo(dialog)
    assert original.exists() and not current.exists()
    assert page.selected_files == [original] and not page.ui.btn_execute.isEnabled()
    assert "撤销进度未保存" in notices[-1]
    _undo(dialog)
    assert page.selected_files == [original] and not store.get_records("rename")[0]["undone"]
    assert "撤销进度未保存" in notices[-1]
    monkeypatch.setattr(store, "update_record_data", update)
    _undo(dialog)
    assert page.selected_files == [original] and store.get_records("rename")[0]["undone"]


def test_conflicting_undo_does_not_leave_the_old_plan_armed(session):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "清单.txt")
    _preview(page, [current])
    assert page.ui.btn_execute.isEnabled()
    original.write_bytes(b"occupied")
    _undo(history())
    assert "原路径已存在" in notices[-1] and original.read_bytes() == b"occupied"
    assert current.read_text(encoding="utf-8") == "清单" and page.selected_files == [current]
    assert not page.ui.btn_execute.isEnabled() and not page._preview_plan


def test_recovered_file_already_in_the_list_is_not_selected_twice(session):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "表单.txt")
    extra = Path("附件.txt").absolute()
    extra.write_bytes(b"extra")
    _preview(page, [current, extra, original])
    assert len(page.selected_files) == 3
    _undo(history())
    assert page.selected_files == [original, extra]
    assert "重复" in notices[-1] and not page.ui.btn_execute.isEnabled()
    assert original.read_text(encoding="utf-8") == "表单" and extra.read_bytes() == b"extra"


@pytest.mark.parametrize("executing", [False, True])
def test_undo_waits_for_real_completion_even_if_cancel_was_requested(
    session, monkeypatch, executing
):
    import threading

    window, page, history, notices = session
    (original,), (current,) = _archive(window, "清单.txt")
    _preview(page, [current])
    dialog = history()
    started, release = threading.Event(), threading.Event()
    method = "execute_rename_result" if executing else "plan_operations"
    call = getattr(page._svc, method)

    def held(*args, **kwargs):
        started.set()
        if not release.wait(5):
            raise TimeoutError("未收到测试放行")
        return call(*args, **kwargs)

    monkeypatch.setattr(page._svc, method, held)
    button = page.ui.btn_execute if executing else page.ui.btn_refresh_preview
    button.click()
    try:
        assert started.wait(3)
        _undo(dialog)
        assert "任务结束" in notices[-1] and current.is_file()
        page._on_cancel()
        _undo(dialog)
        assert page._task.busy and current.exists() and not original.exists()
    finally:
        release.set()
        wait_page(page)
    _undo(dialog)
    wait_page(page)
    assert original.exists() and not current.exists() and page.selected_files == [original]
    assert not page.ui.btn_execute.isEnabled() and not page._preview_plan


def test_undo_during_confirmation_invalidates_the_unfinished_request(session, monkeypatch):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "交接.txt")
    _preview(page, [current])
    dialog = history()

    def nested_question(parent, *args):
        if parent is page:
            _undo(dialog)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", nested_question)
    page.ui.btn_execute.click()
    wait_page(page)
    assert page.selected_files == [original] and not page.ui.btn_execute.isEnabled()
    assert len(window._history.get_records("rename")) == 1
    assert original.read_text(encoding="utf-8") == "交接" and not current.exists()


def test_undo_never_claims_an_independent_hard_link_with_the_same_leaf(session):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "交接.txt")
    other = Path("其他") / current.name
    other.parent.mkdir()
    other.hardlink_to(current)
    _preview(page, [other, current])
    _undo(history())
    assert list(map(str, page.selected_files)) == [str(other), str(original)]
    assert other.read_text(encoding="utf-8") == original.read_text(encoding="utf-8") == "交接"
    assert not current.exists() and not page.ui.btn_execute.isEnabled()


def test_undo_matches_a_relative_alias_and_collapses_the_old_missing_path(session):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "账单.txt")
    Path("中转").mkdir()
    current_alias = Path("中转") / ".." / current.name
    old_alias = Path("中转") / ".." / original.name
    _preview(page, [old_alias, current_alias])
    _undo(history())
    assert len(page.selected_files) == 1 and page.selected_files[0].resolve() == original
    assert "重复" in notices[-1] and not page.ui.btn_execute.isEnabled()


def test_missing_entry_during_undo_requires_removal_and_reselection(session, monkeypatch):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "复函.txt")
    Path("中转").mkdir()
    alias = Path("中转") / ".." / current.name
    other = Path("其他.txt")
    other.write_bytes(b"230")
    _preview(page, [alias, other])
    resolve = Path.resolve

    def offline(path, *args, **kwargs):
        if str(path) == str(alias):
            raise FileNotFoundError("目录暂时离线")
        return resolve(path, *args, **kwargs)

    with monkeypatch.context() as missing:
        missing.setattr(Path, "resolve", offline)
        _undo(history())
    assert original.read_text(encoding="utf-8") == "复函" and not current.exists()
    assert not page.ui.btn_execute.isEnabled()
    current.write_bytes(b"new")
    page.operations = [{"type": "add_number", "params": {"digits": 3}}]
    page._rules_changed(0)
    wait_page(page)
    assert page._ready_count == 1 and page.selected_files == [alias, other]
    assert "移除后重新选择" in page._preview_plan[alias].message
    page.ui.btn_execute.click()
    wait_page(page)
    assert current.read_bytes() == b"new" and Path("其他[002].txt").read_bytes() == b"230"
    assert "移除后重新选择" in page._preview_plan[alias].message

    page.ui.list_files.setCurrentIndex(page._file_model.index(0, 0))
    page.ui.btn_remove_files.click()
    wait_page(page)
    assert alias not in page.selected_files
    page._import_dropped([alias])
    wait_page(page)
    # 已交付的另一份仍在清单中。重选改变顺序后，须明确要求重新规划，不能自动重做。
    assert not page.ui.btn_execute.isEnabled() and page.ui.btn_replan.isEnabled()
    assert "补做已暂停" in page.ui.preview_hint.text()
    page.ui.btn_replan.click()
    wait_page(page)
    assert page.selected_files == [Path("其他[002].txt"), alias]
    assert Path("其他[002].txt").read_bytes() == b"230"
    assert page._preview_plan[alias].source_stat is not None
    assert page._ready_count == 2 and current.read_bytes() == b"new"


@pytest.mark.parametrize("replaced", [True, False])
def test_undo_rejection_does_not_authorize_another_file_under_the_same_name(session, replaced):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "结算.txt")
    _preview(page, [current])
    held = current.rename("暂存.txt")
    if replaced:
        current.write_bytes(b"230")
    _undo(history())
    if not replaced:
        current.write_bytes(b"230")
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert not page.ui.btn_execute.isEnabled() and page._ready_count == 0
    assert "移除后重新选择" in page._preview_plan[current].message
    assert not original.exists() and held.read_text(encoding="utf-8") == "结算"
    assert current.read_bytes() == b"230"


def test_undo_when_history_name_cannot_be_confirmed_preserves_an_independent_file(
    session, monkeypatch
):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "交货单.txt")
    Path("中转").mkdir()
    alias = Path("中转") / ".." / current.name
    other = Path("其他") / current.name
    other.parent.mkdir()
    other.write_bytes(b"230")
    _preview(page, [alias, other])
    resolve = Path.resolve

    def unavailable(path, *args, **kwargs):
        if str(path) == str(current) and kwargs.get("strict"):
            raise PermissionError("历史路径暂时无法规范化")
        return resolve(path, *args, **kwargs)

    with monkeypatch.context() as restricted:
        restricted.setattr(Path, "resolve", unavailable)
        _undo(history())
    assert original.read_text(encoding="utf-8") == "交货单" and not current.exists()
    assert not page.ui.btn_execute.isEnabled()
    current.write_bytes(b"new")
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert "移除后重新选择" in page._preview_plan[alias].message
    assert page._ready_count == 1 and page._preview_plan[other].source_stat is not None
    page.ui.btn_execute.click()
    wait_page(page)
    assert current.read_bytes() == b"new" and not other.exists()
    assert other.with_name("归档-" + other.name).read_bytes() == b"230"


def test_three_undos_cannot_transfer_an_unverified_row_to_another_original(session, monkeypatch):
    window, page, history, notices = session
    (a,), (shared,) = _archive(window, "甲.txt")
    y, b = Path("已复核.txt").absolute(), Path("乙.txt").absolute()
    b.write_bytes(b"230")
    svc = FileRenameService(window._history)
    assert svc.execute_rename({shared: y}) == (1, [])
    assert svc.execute_rename({b: shared}) == (1, [])
    Path("中转").mkdir()
    alias = Path("中转") / ".." / shared.name
    _preview(page, [alias])
    dialog = history()
    resolve = Path.resolve

    def offline(path, *args, **kwargs):
        if str(path) == str(alias):
            raise FileNotFoundError("入口中断")
        return resolve(path, *args, **kwargs)

    with monkeypatch.context() as missing:
        missing.setattr(Path, "resolve", offline)
        _undo(dialog, 0)
    assert b.read_bytes() == b"230" and not shared.exists()
    _undo(dialog, 1)
    assert shared.read_text(encoding="utf-8") == "甲" and not y.exists()
    _undo(dialog, 2)
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert page.selected_files == [alias] and not page.ui.btn_execute.isEnabled()
    assert "移除后重新选择" in page._preview_plan[alias].message
    assert a.read_text(encoding="utf-8") == "甲" and not shared.exists()


@pytest.mark.parametrize("alias", ["docs/É.txt", "Docs/E\u0301.txt"])
def test_macos_history_alias_requires_the_same_directory_entry(tmp_path, monkeypatch, alias):
    from types import SimpleNamespace

    from file_toolbox.common import file_utils
    from file_toolbox.gui.rename_undo import match_selection

    monkeypatch.chdir(tmp_path)
    target = Path("Docs/é.txt").absolute()
    target.parent.mkdir()
    target.write_bytes(b"740")
    entry = Path(alias)
    independent = Path("other") / entry.name
    independent.parent.mkdir()
    independent.write_bytes(b"230")
    paths = {str(entry.absolute()): target, str(entry.absolute().parent): target.parent}
    stat = Path.stat

    def mapped_stat(path, *args, **kwargs):
        return stat(paths.get(str(path.absolute()), path), *args, **kwargs)

    # 模拟 realpath 保留同一项的用户拼写。独立的另一份不能被归入历史记录。
    monkeypatch.setattr(file_utils, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(Path, "resolve", lambda path, **kwargs: path.absolute())
    monkeypatch.setattr(Path, "stat", mapped_stat)
    result = match_selection([entry, independent], [target])
    assert list(result.matched.items()) == [(entry, target)] and not result.uncertain


@pytest.mark.parametrize("alias", [False, True])
def test_undo_does_not_transfer_a_placeholder_selection_to_a_removed_original(session, alias):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "归档单.txt")
    _preview(page, [current])
    page.ui.btn_clear_files.click()
    wait_page(page)
    original.write_bytes(b"held")
    Path("中转").mkdir()
    selection = Path("中转") / ".." / original.name if alias else original
    page.operations = [{"type": "add_prefix", "params": {"text": "交接-"}}]
    page._refresh_operation_list()
    _preview(page, [selection])
    assert page.ui.btn_execute.isEnabled()
    dialog = history()
    _undo(dialog)
    assert original.read_bytes() == b"held" and current.exists()
    assert page.ui.btn_execute.isEnabled()
    held = original.rename("另存.txt")
    _undo(dialog)
    assert not current.exists() and original.read_text(encoding="utf-8") == "归档单"
    assert not page.ui.btn_execute.isEnabled()
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert "移除后重新选择" in page._preview_plan[selection].message
    assert page._ready_count == 0 and held.read_bytes() == b"held"


@pytest.mark.parametrize("fail_after_first", [False, True])
def test_aborted_progress_save_does_not_leave_an_unverified_arrival_ready(
    session, monkeypatch, fail_after_first
):
    window, page, history, notices = session
    originals, targets = _archive(window, "甲.txt", "乙.txt", "丙.txt")
    _preview(page, targets)
    held = targets[1].rename("暂存.txt")
    targets[1].write_bytes(b"new")
    update = window._history.update_record_data

    def full(*args, **kwargs):
        if not fail_after_first or originals[0].exists():
            raise OSError("模拟历史存储已满")
        return update(*args, **kwargs)

    dialog = history()
    with monkeypatch.context() as fault:
        fault.setattr(window._history, "update_record_data", full)
        _undo(dialog)
    assert "撤销进度未保存" in notices[-1] and not page.ui.btn_execute.isEnabled()
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert "移除后重新选择" in page._preview_plan[targets[1]].message
    assert page._ready_count == 2 and targets[1].read_bytes() == b"new"
    assert held.read_text(encoding="utf-8") == "乙"
    _undo(dialog)
    assert page.selected_files == [originals[0], targets[1], originals[2]]
    assert [p.read_text(encoding="utf-8") for p in page.selected_files] == ["甲", "new", "丙"]


def test_undo_rechecks_the_target_after_persisting_progress(session, monkeypatch):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "待收.txt")
    _preview(page, [current])
    update = window._history.update_record_data
    held = Path("另存.txt")

    def replace_during_save(tool, rid, data):
        update(tool, rid, data)
        if data.get("undo_pending") and not held.exists():
            current.rename(held)
            current.write_bytes(b"new")

    monkeypatch.setattr(window._history, "update_record_data", replace_during_save)
    _undo(history())
    assert not original.exists() and current.read_bytes() == b"new"
    assert held.read_text(encoding="utf-8") == "待收"
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert page._ready_count == 0 and "移除后重新选择" in page._preview_plan[current].message


def test_macos_undo_cannot_treat_an_interrupted_alias_check_as_a_distinct_item(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from file_toolbox.common import file_utils
    from file_toolbox.gui.rename_undo import match_selection

    target = tmp_path / "Docs" / "A.txt"
    target.parent.mkdir()
    target.write_bytes(b"740")
    alias = tmp_path / "docs" / "a.txt"
    other = tmp_path / "其他" / target.name
    other.parent.mkdir()
    other.write_bytes(b"230")
    stat = Path.stat

    def unavailable(path, *args, **kwargs):
        if str(path) == str(alias):
            if kwargs.get("follow_symlinks", True):
                raise OSError("比对时中断")
            return stat(target, *args, **kwargs)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(file_utils, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(Path, "resolve", lambda path, **kwargs: path.absolute())
    monkeypatch.setattr(Path, "stat", unavailable)
    result = match_selection([alias, other], [target])
    assert not result.matched and list(map(str, result.uncertain)) == [str(alias)]


def test_undo_lock_timeout_cannot_authorize_an_arrival(session, monkeypatch):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "审批.txt")
    independent = Path("其他.txt").absolute()
    independent.write_bytes(b"230")
    _preview(page, [current, independent])
    held = current.rename("暂存.txt")
    current.write_bytes(b"new")

    def timeout(*args, **kwargs):
        raise TimeoutError("撤销锁超时")

    with monkeypatch.context() as locked:
        locked.setattr(window._history, "operation_lock", timeout)
        _undo(history())
    assert "撤销锁超时" in notices[-1]
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert page._ready_count == 1
    assert "移除后重新选择" in page._preview_plan[current].message
    page.ui.btn_execute.click()
    wait_page(page)
    assert current.read_bytes() == b"new" and not original.exists()
    assert held.read_text(encoding="utf-8") == "审批"
    assert Path("归档-其他.txt").read_bytes() == b"230"


def test_offline_alias_of_restored_destination_cannot_reselect_a_removed_file(session, monkeypatch):
    window, page, history, notices = session
    (original,), (current,) = _archive(window, "回单.txt")
    original.write_bytes(b"230")
    portal = Path("入口")
    portal.mkdir()
    alias = portal / ".." / original.name
    _preview(page, [current, alias])
    dialog = history()
    _undo(dialog)
    assert original.read_bytes() == b"230" and current.exists()
    held = original.rename("暂存.txt")
    resolve = Path.resolve

    def offline(path, *args, **kwargs):
        if str(path) == str(alias):
            raise FileNotFoundError("目录暂时离线")
        return resolve(path, *args, **kwargs)

    with monkeypatch.context() as missing:
        missing.setattr(Path, "resolve", offline)
        _undo(dialog)
    assert original.read_text(encoding="utf-8") == "回单" and not current.exists()
    assert page.selected_files == [original, alias]
    page.ui.list_files.setCurrentIndex(page._file_model.index(0, 0))
    page.ui.btn_remove_files.click()
    wait_page(page)
    page.ui.btn_refresh_preview.click()
    wait_page(page)
    assert page.selected_files == [alias] and alias.samefile(original)
    assert page._ready_count == 0 and not page.ui.btn_execute.isEnabled()
    assert "移除后重新选择" in page._preview_plan[alias].message
    assert held.read_bytes() == b"230"
