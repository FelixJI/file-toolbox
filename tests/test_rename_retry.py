"""桌面批量改名。按原计划继续，写入前仍需审阅当前来源。"""

from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import cell, dispose_test_windows, wait_page
from PySide6.QtWidgets import QApplication, QMessageBox

from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy
from file_toolbox.core import rename_execution
from file_toolbox.gui.dialogs.rename_tab import FileRenamerDialog


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def page(app, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *_: QMessageBox.StandardButton.Ok)
    with use_data_root_policy(GuiDataRootPolicy(tmp_path)):
        dialog = FileRenamerDialog()
        dialog.show()
        try:
            yield dialog
        finally:
            dialog.close()
            dispose_test_windows([dialog])


def prepare(page, sources, rules):
    page.selected_files = sources
    page.operations = rules
    page._refresh_operation_list()
    page._do_refresh_preview()
    wait_page(page)


def apply(page):
    assert page.ui.btn_execute.isEnabled()
    page.ui.btn_execute.click()
    wait_page(page)


def refresh(page):
    assert page.ui.btn_refresh_preview.isEnabled()
    page.ui.btn_refresh_preview.click()
    wait_page(page)


def numbered_batch(page):
    sources = [Path(f"{letter}.txt") for letter in "甲乙丙丁"]
    targets = [Path(f"核-{letter}[{i:03d}].txt") for i, letter in enumerate("甲乙丙丁", 1)]
    for path in sources:
        path.write_text(path.stem, encoding="utf-8")
    targets[1].write_bytes(b"old")
    prepare(
        page,
        sources,
        [
            {"type": "add_prefix", "params": {"text": "核-"}},
            {"type": "add_number", "params": {"start": 1, "digits": 3}},
        ],
    )
    apply(page)
    assert targets[1].read_bytes() == b"old"
    assert "已完成 3 个" in page.ui.preview_hint.text()
    assert cell(page.ui.table_preview, 0, 0) == "乙.txt"
    assert "冲突" in cell(page.ui.table_preview, 0, 4)
    targets[1].rename("旧件.txt")
    refresh(page)
    return sources, targets


def test_only_retry_unfinished_keep_sequence_and_undo_separately(page, monkeypatch):
    sources, targets = numbered_batch(page)
    assert page.ui.table_preview.model().rowCount() == 1
    assert cell(page.ui.table_preview, 0, 1) == "核-乙[002].txt"
    questions = []
    with monkeypatch.context() as trial:
        trial.setattr(
            QMessageBox,
            "question",
            lambda *args: questions.append(args) or QMessageBox.StandardButton.No,
        )
        apply(page)
    assert "未完成的 1 个" in questions[0][2]
    assert questions[0][-1] == QMessageBox.StandardButton.No
    assert sources[1].exists() and not targets[1].exists()
    apply(page)
    assert [p.read_text(encoding="utf-8") for p in targets] == list("甲乙丙丁")
    assert not page.ui.btn_execute.isEnabled()
    assert list(page.selected_files) == targets
    first, last = sorted(page._history.get_records("rename"), key=lambda record: record["id"])
    assert page._svc.undo_record(last["id"]).count == 1
    assert sources[1].read_text(encoding="utf-8") == "乙"
    assert page._svc.undo_record(first["id"]).count == 3
    assert [p.read_text(encoding="utf-8") for p in sources] == list("甲乙丙丁")
    assert Path("旧件.txt").read_bytes() == b"old"


@pytest.mark.parametrize("change", ["remove", "append", "rules"])
def test_changed_selection_or_rule_in_confirm_requires_new_plan(page, monkeypatch, change):
    sources, targets = numbered_batch(page)
    extra = Path("另一件.txt")
    extra.write_bytes(b"unrelated")

    def alter(*_):
        if change == "rules":
            page.operations[0]["params"]["text"] = "待核-"
            page._refresh_operation_list()
            page._refresh_preview()
        elif change == "append":
            page.selected_files = [*page.selected_files, extra]
        else:
            page.selected_files = page.selected_files[1:]
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", alter)
    apply(page)
    assert not page.ui.btn_execute.isEnabled()
    assert "补做已暂停" in page.ui.preview_hint.text()
    assert sources[1].exists() and not targets[1].exists()
    current = list(page.selected_files)
    page.ui.btn_replan.click()
    wait_page(page)
    assert list(page._preview_plan) == current
    assert page.ui.btn_execute.isEnabled()
    assert len(page._history.get_records("rename")) == 1
    assert extra.read_bytes() == b"unrelated"


def test_retry_rechecks_version_and_flags_new_content_for_confirmation(page, monkeypatch):
    sources, targets = numbered_batch(page)

    def external_save(*_):
        sources[1].write_bytes(b"external edit")
        return QMessageBox.StandardButton.Yes

    with monkeypatch.context() as trial:
        trial.setattr(QMessageBox, "question", external_save)
        apply(page)
    assert sources[1].read_bytes() == b"external edit"
    assert not targets[1].exists()
    assert "来源已变化" in cell(page.ui.table_preview, 0, 4)
    page.ui.btn_next_issue.click()
    assert page.ui.list_files.currentIndex().row() == 1
    questions = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a: questions.append(a[2]) or QMessageBox.StandardButton.Yes
    )
    apply(page)
    assert "来源已变化" in questions[0] and sources[1].name in questions[0]
    assert targets[1].read_bytes() == b"external edit"


def test_first_output_cannot_become_another_missing_original(page):
    source, missing = Path("回执.txt"), Path("核-回执.txt")
    source.write_bytes(b"source")
    prepare(page, [source, missing], [{"type": "add_prefix", "params": {"text": "核-"}}])
    apply(page)
    refresh(page)
    assert missing.read_bytes() == b"source"
    assert "同一来源" in cell(page.ui.table_preview, 0, 4)
    assert not page.ui.btn_execute.isEnabled()
    assert not Path("核-核-回执.txt").exists()
    assert len(page._history.get_records("rename")) == 1


def test_cancel_then_failure_only_retries_remaining_in_original_positions(page, monkeypatch):
    sources = [Path(f"{n}.txt") for n in range(3)]
    for n, source in enumerate(sources):
        source.write_bytes(bytes([n]))
    prepare(page, sources, [{"type": "add_number", "params": {"start": 8, "digits": 2}}])
    move = rename_execution.rename_no_replace

    def pause_after_first(old, new):
        move(old, new)
        page.worker.cancel()

    def locked(old, new):
        if old == sources[1]:
            raise PermissionError("已占用")
        move(old, new)

    with monkeypatch.context() as cancel:
        cancel.setattr(rename_execution, "rename_no_replace", pause_after_first)
        apply(page)
    assert Path("0[08].txt").read_bytes() == bytes([0])
    assert page._preview_snapshot is None and not page._preview_timer.isActive()
    assert not page.ui.btn_execute.isEnabled()
    refresh(page)
    assert list(page._preview_plan) == sources[1:]
    with monkeypatch.context() as attempt:
        attempt.setattr(rename_execution, "rename_no_replace", locked)
        apply(page)
    assert Path("2[10].txt").read_bytes() == bytes([2])
    assert list(page._preview_plan) == [sources[1]]
    apply(page)
    assert Path("1[09].txt").read_bytes() == bytes([1])
    records = page._history.get_records("rename")
    assert [len(record["data"]["rename_map"]) for record in records] == [1, 1, 1]
    assert not page.ui.btn_execute.isEnabled()


def test_recovery_keeps_known_date_and_reserves_number_for_absent_source(page, monkeypatch):
    from datetime import datetime

    from file_toolbox.core import batch_rename

    class Midnight(datetime):
        day_number = 4

        @classmethod
        def now(cls):
            return cls(2029, 1, cls.day_number)

    monkeypatch.setattr(batch_rename, "datetime", Midnight)
    a, b, c = Path("甲.txt"), Path("乙.txt"), Path("丙.txt")
    b.write_bytes(b"B")
    c.write_bytes(b"C")
    old = Path("乙20290104[002].txt")
    old.write_bytes(b"old")
    prepare(
        page,
        [a, b, c],
        [
            {"type": "add_date", "params": {"format": "%Y%m%d"}},
            {"type": "add_number", "params": {"start": 1, "digits": 3}},
        ],
    )
    apply(page)
    assert Path("丙20290104[003].txt").read_bytes() == b"C"
    b.rename("暂时离线.txt")
    refresh(page)
    Midnight.day_number = 5
    Path("暂时离线.txt").rename(b)
    old.rename("保留.txt")
    a.write_bytes(b"A")
    refresh(page)
    assert page._preview_plan[a].target == Path("甲20290105[001].txt")
    assert page._preview_plan[b].target == old
    apply(page)
    assert Path("甲20290105[001].txt").read_bytes() == b"A"
    assert old.read_bytes() == b"B"
    assert Path("保留.txt").read_bytes() == b"old"


def test_history_warning_does_not_make_a_delivered_file_retryable(page, monkeypatch):
    def full_disk(*_):
        raise OSError("保存历史失败")

    notices = []
    monkeypatch.setattr(page._history, "add_record", full_disk)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: notices.append(a[2]))
    _, targets = numbered_batch(page)
    assert any("请勿重复执行" in text for text in notices)
    assert len(page._preview_plan) == 1
    apply(page)
    assert all(p.is_file() for p in targets)
    assert not page.ui.btn_execute.isEnabled()
    assert not list(Path(".").glob("核-核-*"))


def test_retry_does_not_approve_new_version_of_another_conflicting_row(page, monkeypatch):
    sources = [Path(f"{n}.txt") for n in range(1, 4)]
    for path in sources:
        path.write_bytes(b"original")
    second, third = Path("2[002].txt"), Path("3[003].txt")
    for target in second, third:
        target.write_bytes(b"occupied")
    prepare(page, sources, [{"type": "add_number", "params": {"start": 1, "digits": 3}}])
    apply(page)
    sources[1].write_bytes(b"new version")
    third.rename("old-3.txt")
    refresh(page)
    assert page._ready_count == 1
    apply(page)
    assert third.read_bytes() == b"original" and second.read_bytes() == b"occupied"

    second.rename("old-2.txt")
    refresh(page)
    assert cell(page.ui.table_preview, 0, 1) == second.name
    assert "来源已变化" in cell(page.ui.table_preview, 0, 4)
    questions = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a: questions.append(a[2]) or QMessageBox.StandardButton.No
    )
    apply(page)
    assert "来源已变化" in questions[0] and sources[1].name in questions[0]
    assert sources[1].read_bytes() == b"new version" and not second.exists()


@pytest.mark.parametrize("extra", [False, True])
def test_recovered_unchanged_counts_once_even_if_nothing_to_write(page, extra):
    first, same, last = Path("草稿甲.txt"), Path("乙.txt"), Path("草稿丙.txt")
    first.write_bytes(b"A")
    prepare(
        page,
        [first, same, last] if extra else [first, same],
        [{"type": "replace_text", "params": {"find": "草稿", "replace": "定稿"}}],
    )
    apply(page)
    assert Path("定稿甲.txt").read_bytes() == b"A"
    same.write_bytes(b"B")
    if extra:
        last.write_bytes(b"C")
    refresh(page)
    status = page.ui.preview_hint.text()
    assert "无变化 1 个" in status and f"未完成 {int(extra)} 个" in status
    assert page.ui.btn_execute.isEnabled() == extra
    if extra:
        apply(page)
        assert Path("定稿丙.txt").read_bytes() == b"C"
        assert "无变化 1 个" in page.ui.preview_hint.text()
    assert not page.ui.btn_refresh_preview.isEnabled() and page.ui.btn_replan.isEnabled()
    assert not page.ui.btn_execute.isEnabled()
    assert same.read_bytes() == b"B"
    assert len(page._history.get_records("rename")) == 1 + int(extra)
    page.ui.btn_replan.click()
    wait_page(page)
    assert len(page._preview_plan) == 2 + int(extra)


def test_recheck_preserves_real_source_when_invalid_link_was_selected_first(page, monkeypatch):
    import os
    import stat

    source = Path("发票.txt")
    link = Path("链接.txt")
    old = Path("核-发票.txt")
    other = Path("先完成.txt")
    for path in (source, link, old, other):
        path.write_text(path.name, encoding="utf-8")
    inspect, resolve = Path.stat, Path.resolve

    def linked(path, *args, **kwargs):
        if path == link:
            if kwargs.get("follow_symlinks", True):
                return inspect(source, *args, **kwargs)
            info = inspect(link, *args, **kwargs)
            return os.stat_result((stat.S_IFLNK | 0o777, *info[1:]))
        return inspect(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", linked)
    monkeypatch.setattr(
        Path, "resolve", lambda p, *a, **k: resolve(source if p == link else p, *a, **k)
    )
    prepare(page, [link, source, other], [{"type": "add_prefix", "params": {"text": "核-"}}])
    apply(page)
    assert Path("核-先完成.txt").read_text(encoding="utf-8") == other.name
    old.rename("留存.txt")
    refresh(page)
    assert page._ready_count == 1
    assert page._preview_plan[source].target == old
    apply(page)
    assert old.read_text(encoding="utf-8") == source.name
    assert link.read_text(encoding="utf-8") == link.name
    assert Path("留存.txt").read_text(encoding="utf-8") == old.name


def undo_newest(page):
    from file_toolbox.gui.dialogs.history_dialog import HistoryDialog

    dialog = HistoryDialog(page._history)
    dialog.rename_page = page
    dialog.list_widget.setCurrentRow(0)
    dialog.btn_undo.click()
    dialog.close()
    wait_page(page)


@pytest.mark.parametrize("remove_before_undo", [False, True])
def test_undo_retires_the_old_retry_even_if_all_the_old_names_reappear(page, remove_before_undo):
    sources, targets = numbered_batch(page)
    before = list(page.selected_files)
    if remove_before_undo:
        page.selected_files = [sources[1]]
    undo_newest(page)
    assert [p.read_text(encoding="utf-8") for p in sources] == list("甲乙丙丁")
    assert page.selected_files == ([sources[1]] if remove_before_undo else sources)
    assert "重新规划整批" in page.ui.preview_hint.text()
    assert not page.ui.btn_execute.isEnabled() and not page.ui.btn_refresh_preview.isEnabled()

    for path in (targets[0], targets[2], targets[3]):
        path.write_bytes(b"new")
    page.selected_files = before
    page._do_refresh_preview()
    wait_page(page)
    assert not page.ui.btn_execute.isEnabled() and not page.ui.btn_refresh_preview.isEnabled()
    assert "重新规划整批" in page.ui.preview_hint.text()
    page.selected_files = sources
    page.ui.btn_replan.click()
    wait_page(page)
    assert page._ready_count == 1 and len(page._preview_plan) == 4
    apply(page)
    assert targets[1].read_text(encoding="utf-8") == "乙"
    assert [p.read_bytes() for p in (targets[0], targets[2], targets[3])] == [b"new"] * 3
    assert Path("旧件.txt").read_bytes() == b"old"


@pytest.mark.parametrize("blocked", [True, False])
def test_unrelated_history_or_occupied_original_does_not_lose_the_retry(page, blocked):
    sources, targets = numbered_batch(page)
    if blocked:
        for p in (sources[0], sources[2], sources[3]):
            p.write_bytes(b"occupied")
    else:
        other = Path("无关.txt")
        other.write_bytes(b"other")
        assert page._svc.execute_rename({other: Path("无关成品.txt")}) == (1, [])
    undo_newest(page)
    refresh(page)
    assert list(page._preview_plan) == [sources[1]] and page._ready_count == 1
    apply(page)
    assert [p.read_text(encoding="utf-8") for p in targets] == list("甲乙丙丁")
    if blocked:
        assert [p.read_bytes() for p in (sources[0], sources[2], sources[3])] == [b"occupied"] * 3
    else:
        assert Path("无关.txt").read_bytes() == b"other"


def test_unverified_entry_does_not_block_the_separate_confirmed_source_on_retry(page):
    from file_toolbox.core.rename_retry import RenameRemainder

    Path("中转").mkdir()
    first = Path("中转") / ".." / "签收.txt"
    second = Path("签收.txt")
    second.write_bytes(b"230")
    occupied = Path("签收[002].txt")
    occupied.write_bytes(b"held")
    rules = [{"type": "add_number", "params": {"digits": 3}}]
    blocked = {str(first)}
    plan = page._svc.plan_operations([first, second], rules, unresolved=blocked)
    assert plan[first].state == rename_execution.PlanState.INVALID
    assert plan[second].state == rename_execution.PlanState.CONFLICT
    remainder = RenameRemainder.after_attempt(plan, rename_execution.RenameResult())
    earlier = occupied.rename("留存.txt")
    retry = page._svc.plan_operations(
        [first, second], rules, remainder=remainder, unresolved=blocked
    )
    assert retry[first].state == rename_execution.PlanState.INVALID
    assert retry[second].state == rename_execution.PlanState.READY
    assert retry[second].target == occupied and not occupied.exists()
    assert earlier.read_bytes() == b"held" and second.read_bytes() == b"230"
