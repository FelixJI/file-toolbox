"""#78:真实临时文件的计划、结果、无覆盖与持久化撤销契约。"""

import errno
import os
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from file_toolbox.cli.main import app
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core import rename_execution
from file_toolbox.core.batch_rename import FileRenameService
from file_toolbox.core.rename_execution import PlanState


def make_batch(tmp_path):
    store = JsonHistoryStore(tmp_path / "history")
    svc = FileRenameService(store)
    sources = [tmp_path / "a.txt", tmp_path / "b.txt"]
    targets = [tmp_path / "x.txt", tmp_path / "y.txt"]
    for i, source in enumerate(sources):
        source.write_text(str(i))
    result = svc.execute_rename_result(dict(zip(sources, targets, strict=True)))
    assert result.count == 2 and not result.messages
    return store, svc, sources, targets


def test_duplicate_plan_and_direct_execution_reject_all(tmp_path):
    a, b, x = (tmp_path / name for name in ("a.txt", "b.txt", "x.txt"))
    a.write_text("a")
    b.write_text("b")
    store = JsonHistoryStore(tmp_path / "history")
    svc = FileRenameService(store)
    ops = [{"type": "regex_replace", "params": {"pattern": ".+", "replace": "x"}}]
    plan = svc.plan_operations([a, b], ops)
    assert [entry.state for entry in plan.values()] == [PlanState.CONFLICT] * 2
    result = svc.execute_rename_result({a: x, b: x})
    assert result.count == 0 and len(result.errors) == 2
    assert a.read_text() == "a" and b.read_text() == "b" and not x.exists()
    assert store.get_records("rename") == []


@pytest.mark.parametrize("text", ["../x", "dir/x", "dir\\x", "/absolute", "bad\x00name"])
def test_output_path_is_not_a_filename(tmp_path, text):
    source = tmp_path / "a.txt"
    source.write_text("a")
    entry = FileRenameService().plan_operations(
        [source], [{"type": "add_prefix", "params": {"text": text}}]
    )[source]
    assert entry.state == PlanState.INVALID
    assert source.read_text() == "a"


def test_noop_does_not_enter_history(tmp_path):
    source = tmp_path / "a.txt"
    source.write_text("a")
    store = JsonHistoryStore(tmp_path / "history")
    svc = FileRenameService(store)
    assert svc.plan_operations([source], [])[source].state == PlanState.NOOP
    assert svc.execute_rename({source: source}) == (0, [])
    assert store.get_records("rename") == []


def test_partial_result_and_history_are_actual_successes(tmp_path):
    source, missing = tmp_path / "a.txt", tmp_path / "missing.txt"
    source.write_text("a")
    store = JsonHistoryStore(tmp_path / "history")
    result = FileRenameService(store).execute_rename_result(
        {source: tmp_path / "x.txt", missing: tmp_path / "y.txt"}
    )
    assert result.successful == {source: tmp_path / "x.txt"}
    assert len(result.errors) == 1 and str(missing) in result.errors[0]
    data = store.get_record("rename", 1)["data"]
    assert data["rename_map"] == {str(source): str(tmp_path / "x.txt")}
    assert set(data["file_ids"]) == {str(source)}


def test_target_created_after_plan_is_not_overwritten(tmp_path, monkeypatch):
    source, target = tmp_path / "a.txt", tmp_path / "x.txt"
    source.write_text("original")
    real = rename_execution.rename_no_replace

    def raced_move(src, dst):
        dst.write_text("other writer")
        real(src, dst)

    monkeypatch.setattr(rename_execution, "rename_no_replace", raced_move)
    result = FileRenameService().execute_rename_result({source: target})
    assert result.count == 0 and result.errors
    assert source.read_text() == "original" and target.read_text() == "other writer"


def test_history_failure_preserves_completed_result(tmp_path, monkeypatch):
    store = JsonHistoryStore(tmp_path / "history")
    source, target = tmp_path / "a.txt", tmp_path / "x.txt"
    source.write_text("a")
    monkeypatch.setattr(
        store, "add_record", lambda *args: (_ for _ in ()).throw(OSError("history unavailable"))
    )
    result = FileRenameService(store).execute_rename_result({source: target})
    assert result.successful == {source: target} and not result.errors
    assert "文件已操作 1 个,历史未保存" in result.history_error
    assert target.read_text() == "a" and not source.exists()


def test_partial_undo_retries_only_remaining_and_rejects_repeat(tmp_path):
    store, svc, sources, targets = make_batch(tmp_path)
    sources[1].write_text("collision")
    first = svc.undo_record(1)
    assert first.count == 1 and first.errors
    record = store.get_record("rename", 1)
    assert not record["undone"]
    assert record["data"]["undo_remaining"] == [str(sources[1])]
    assert sources[1].read_text() == "collision" and targets[1].read_text() == "1"
    sources[1].unlink()
    second = FileRenameService(store).undo_record(1)
    assert second.successful == {targets[1]: sources[1]}
    assert store.get_record("rename", 1)["undone"]
    third = svc.undo_record(1)
    assert third.count == 0 and "已经撤销" in third.errors[0]
    assert [p.read_text() for p in sources] == ["0", "1"]


def test_replaced_file_is_not_moved(tmp_path):
    store, svc, sources, targets = make_batch(tmp_path)
    targets[0].rename(tmp_path / "kept-original.txt")
    targets[0].write_text("replacement")
    result = svc.undo_record(1)
    assert result.count == 1 and any("被替换" in error for error in result.errors)
    assert targets[0].read_text() == "replacement" and not sources[0].exists()
    assert not store.get_record("rename", 1)["undone"]


def test_legacy_record_is_readable_but_undo_refused(tmp_path):
    store = JsonHistoryStore(tmp_path / "history")
    source, target = tmp_path / "a.txt", tmp_path / "x.txt"
    target.write_text("unknown ownership")
    store.add_record("rename", {"rename_map": {str(source): str(target)}})
    result = FileRenameService(store).undo_record(1)
    assert result.count == 0 and "旧格式" in result.errors[0]
    assert target.read_text() == "unknown ownership" and not source.exists()
    assert not store.get_record("rename", 1)["undone"]


@pytest.mark.parametrize("failure_call, expected_count", [(1, 0), (2, 0), (3, 1)])
def test_undo_history_failure_before_and_after_move_is_recoverable(
    tmp_path, monkeypatch, failure_call, expected_count
):
    store, svc, sources, targets = make_batch(tmp_path)
    real = store.update_record_data
    calls = 0

    def failing_save(*args):
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise OSError("checkpoint unavailable")
        real(*args)

    with monkeypatch.context() as m:
        m.setattr(store, "update_record_data", failing_save)
        result = svc.undo_record(1)
    assert result.count == expected_count and result.history_error
    assert targets[1].exists(), "保存失败必须停止后续文件操作"
    assert not store.get_record("rename", 1)["undone"]
    retried = svc.undo_record(1)
    assert retried.count == 2 - expected_count and not retried.messages
    assert [p.read_text() for p in sources] == ["0", "1"]
    assert store.get_record("rename", 1)["undone"]


def test_undo_target_race_is_no_clobber(tmp_path, monkeypatch):
    store, svc, sources, targets = make_batch(tmp_path)
    real = rename_execution.rename_no_replace

    def raced_move(src, dst):
        if dst == sources[0]:
            dst.write_text("new occupant")
        real(src, dst)

    monkeypatch.setattr(rename_execution, "rename_no_replace", raced_move)
    result = svc.undo_record(1)
    assert result.count == 1 and result.errors
    assert sources[0].read_text() == "new occupant" and targets[0].read_text() == "0"
    assert not store.get_record("rename", 1)["undone"]


def test_cli_dry_run_and_duplicate_targets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("a")
    b.write_text("b")
    args = ["rename", str(a), str(b), "--op", 'regex_replace:pattern=".+",replace=x']
    preview = CliRunner().invoke(app, args)
    assert preview.exit_code == 0 and "冲突 2" in preview.output
    actual = CliRunner().invoke(app, args + ["--yes"])
    assert "已重命名 0" in actual.output
    assert a.exists() and b.exists() and not (tmp_path / "x.txt").exists()


def test_cli_history_failure_describes_already_moved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a = tmp_path / "a.txt"
    a.write_text("a")
    with patch.object(JsonHistoryStore, "add_record", side_effect=OSError("history unavailable")):
        result = CliRunner().invoke(app, ["rename", str(a), "--op", "add_prefix:text=P_", "--yes"])
    assert "已重命名 1" in result.output and "历史未保存" in result.output
    assert (tmp_path / "P_a.txt").exists()


def test_missing_record_update_is_not_success(tmp_path):
    store = JsonHistoryStore(tmp_path)
    with pytest.raises(ValueError, match="不存在"):
        store.update_record_data("rename", 99, {})


def test_native_adapter_errors_do_not_fall_back_to_overwriting(tmp_path, monkeypatch):
    class FakeCall:
        def __call__(self, *args):
            return -1

    class FakeLib:
        renameat2 = FakeCall()
        renamex_np = FakeCall()

    monkeypatch.setattr(rename_execution.ctypes, "CDLL", lambda *a, **k: FakeLib())
    monkeypatch.setattr(rename_execution.ctypes, "get_errno", lambda: errno.EEXIST)
    for platform in ("linux", "darwin"):
        with monkeypatch.context() as m:
            m.setattr(rename_execution.sys, "platform", platform)
            with pytest.raises(FileExistsError):
                rename_execution.rename_no_replace(tmp_path / "a", tmp_path / "b")


def _similar_parents(tmp_path):
    # Windows 普通卷允许这两种不同的拼写，各自可以独立保存同名材料。
    left, right = ("İ", "i\u0307") if os.name == "nt" else ("甲", "乙")
    parents = tmp_path / left, tmp_path / right
    for folder in parents:
        folder.mkdir()
    return parents


def test_same_filename_in_distinct_folders_has_two_numbered_targets(tmp_path):
    folders = _similar_parents(tmp_path)
    files = [folder / "复函.txt" for folder in folders]
    for index, path in enumerate(files):
        path.write_text(f"answer {index}")
    service = FileRenameService()
    for group in (files, files[::-1]):
        result = service.apply_operations(group, [{"type": "add_number", "params": {}}])
        assert [(str(p), str(t)) for p, (t, _) in result.items()] == [
            (str(p), str(p.with_name(f"复函[{n:03}].txt"))) for n, p in enumerate(group, 1)
        ]
    assert [path.read_text() for path in files] == ["answer 0", "answer 1"]


def test_distinct_folder_mapping_cannot_move_a_file_across_parents(tmp_path):
    a, b = _similar_parents(tmp_path)
    source = a / "复函.txt"
    target = b / "已收-复函.txt"
    source.write_text("alpha")
    store = JsonHistoryStore(tmp_path / "history")
    result = FileRenameService(store).execute_rename_result({source: target})
    assert not result.count and result.errors
    assert source.read_text() == "alpha" and not target.exists()
    assert store.get_records("rename") == []


def test_distinct_folder_history_rejects_cross_parent_restore(tmp_path):
    a, b = _similar_parents(tmp_path)
    old, current = a / "复函.txt", b / "已收-复函.txt"
    current.write_text("beta")
    store = JsonHistoryStore(tmp_path / "history")
    entry = store.add_record(
        "rename",
        {
            "schema_version": 2,
            "rename_map": {str(old): str(current)},
            "file_ids": {str(old): rename_execution.file_id(current)},
        },
    )
    result = FileRenameService(store).undo_record(entry)
    assert not result.count and result.errors
    assert not old.exists() and current.read_text() == "beta"


def test_cli_checks_each_source_against_printed_plan(tmp_path, monkeypatch):
    from file_toolbox.cli import rename_cmd

    monkeypatch.chdir(tmp_path)
    store = JsonHistoryStore(tmp_path / "history")
    monkeypatch.setattr(rename_cmd, "JsonHistoryStore", lambda: store)
    changed, kept = tmp_path / "设备.txt", tmp_path / "账目.txt"
    changed.write_text("draft", encoding="utf-8")
    kept.write_text("original", encoding="utf-8")
    echo = rename_cmd.typer.echo

    def edit_on_summary(message, *args, **kwargs):
        echo(message, *args, **kwargs)
        if "就绪 2" in str(message):
            changed.write_text("corrected after plan", encoding="utf-8")

    monkeypatch.setattr(rename_cmd.typer, "echo", edit_on_summary)
    args = ["rename", str(changed), str(kept), "--op", "add_prefix:text=P_", "--yes"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1 and "已重命名 1" in result.output and "设备" in result.output
    assert changed.read_text(encoding="utf-8") == "corrected after plan"
    assert not changed.with_name("P_设备.txt").exists()
    target = kept.with_name("P_账目.txt")
    assert target.read_text(encoding="utf-8") == "original" and not kept.exists()
    assert store.get_record("rename", 1)["data"]["rename_map"] == {str(kept): str(target)}


def test_noop_requires_same_resolved_parent(tmp_path, monkeypatch):
    source = tmp_path / "a.txt"
    source.write_text("original")
    target = tmp_path / "link" / ".." / source.name
    assert rename_execution.path_key(source) == rename_execution.path_key(target)
    # 模拟 POSIX 上 link 指向另一目录的子目录，随后 .. 回到另一目录。
    resolve = type(source).resolve

    def resolve_link(path, *args, **kwargs):
        return tmp_path / "other" if path == target.parent else resolve(path, *args, **kwargs)

    monkeypatch.setattr(type(source), "resolve", resolve_link)
    entry = rename_execution.plan_mapping({source: target})[source]
    assert entry.state is PlanState.INVALID
    assert source.read_text() == "original"


@pytest.mark.skipif(os.name != "nt", reason="Windows 不区分大小写的实际文件名")
@pytest.mark.parametrize("explicit", [True, False])
def test_rename_restores_exact_disk_name_after_case_alias(tmp_path, explicit):
    source = tmp_path / "VAT-March.TxT"
    source.write_bytes(b"original")
    alias = tmp_path / "vat-MARCH.TXT"
    assert alias.samefile(source)
    store = JsonHistoryStore(tmp_path / "history")
    svc = FileRenameService(store)
    target = tmp_path / ("Chosen.TXT" if explicit else "P_VAT-March.TxT")
    if not explicit:
        plan = svc.plan_operations([alias], [{"type": "add_prefix", "params": {"text": "P_"}}])
        assert list(map(str, plan)) == [str(alias)]
        assert plan[alias].target.name == target.name and plan[alias].state == PlanState.READY
        assert plan[alias].disk_source.name == source.name
        assert [p.name for p in tmp_path.iterdir() if p.is_file()] == [source.name]
    moved = svc.execute_rename_result({alias: target})
    assert moved.count == 1 and not moved.messages
    assert list(map(str, moved.successful)) == [str(alias)]
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == [target.name]
    (record,) = store.get_records("rename")
    assert record["data"]["rename_map"] == {str(source): str(target)}
    assert list(record["data"]["file_ids"]) == [str(source)]

    alias.write_bytes(b"occupied")
    first = svc.undo_record(record["id"])
    assert not first.count and first.errors
    assert target.read_bytes() == b"original" and alias.read_bytes() == b"occupied"
    alias.rename(tmp_path / "other.txt")
    undone = svc.undo_record(record["id"])
    assert undone.count == 1 and not undone.messages
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == {
        "VAT-March.TxT": b"original",
        "other.txt": b"occupied",
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows 磁盘原名与大小写别名")
@pytest.mark.parametrize("mode", ["sparse", "denied", "cancel"])
def test_batch_spelling_limits_directory_reads_and_falls_back_to_files(tmp_path, monkeypatch, mode):
    from contextlib import contextmanager

    for name in ("无关一", "无关二", "Report.TXT", "note.txt"):
        (tmp_path / name).write_text(name)
    chosen = [tmp_path / "report.txt", tmp_path / "note.txt"]
    seen = []
    scan = os.scandir

    @contextmanager
    def bounded(folder):
        if mode == "denied":
            raise PermissionError("仅能打开已有文件")
        with scan(folder) as entries:
            unrelated_first = sorted(
                entries, key=lambda entry: entry.name.endswith((".TXT", ".txt"))
            )

        def enumerate_entries():
            for entry in unrelated_first:
                seen.append(entry.name)
                yield entry

        yield enumerate_entries()

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "scandir", bounded)
        plan = FileRenameService().plan_operations(
            chosen,
            [{"type": "add_prefix", "params": {"text": "P_"}}],
            cancel_check=lambda: mode == "cancel" and bool(seen),
        )
    if mode == "cancel":
        assert not plan and len(seen) == 1
    else:
        assert [item.target.name for item in plan.values()] == ["P_Report.TXT", "P_note.txt"]
        assert all(item.state == PlanState.READY for item in plan.values())
        assert len(seen) == (0 if mode == "denied" else len(chosen))
    assert not list(tmp_path.glob("P_*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows 扩展路径和真实大小写")
@pytest.mark.parametrize("reverse", [False, True])
def test_rename_previews_alias_directory_collision_before_moving(tmp_path, reverse):
    from pathlib import Path

    first, second, last = (tmp_path / name for name in ("A-1.txt", "A-2.txt", "Y.txt"))
    first.write_bytes(b"alpha")
    second.write_bytes(b"beta")
    last.write_bytes(b"good")
    sources = [tmp_path / "a-1.txt", Path("\\\\?\\" + str(second)), last]
    if reverse:
        sources.reverse()
    store = JsonHistoryStore(tmp_path / "history")
    svc = FileRenameService(store)
    plan = svc.plan_operations(
        sources,
        [
            {"type": "regex_replace", "params": {"pattern": "^A-[12]$", "replace": "X"}},
            {"type": "regex_replace", "params": {"pattern": "^Y$", "replace": "Z"}},
        ],
    )
    assert [p.state for source, p in plan.items() if source != last] == [PlanState.CONFLICT] * 2
    assert plan[last].state == PlanState.READY
    assert all(path.exists() for path in (first, second, last))
    result = svc.execute_rename_result({p: row.target for p, row in plan.items()})
    assert result.count == 1 and len(result.errors) == 2
    assert first.read_bytes() == b"alpha" and second.read_bytes() == b"beta"
    assert not (tmp_path / "X.txt").exists()
    assert (tmp_path / "Z.txt").read_bytes() == b"good"
    (record,) = store.get_records("rename")
    assert record["data"]["rename_map"] == {str(last): str(tmp_path / "Z.txt")}


def test_undo_rejects_two_paths_back_to_one_original(tmp_path):
    source = tmp_path / "原件.txt"
    alias = tmp_path / "子目录" / ".." / source.name
    (tmp_path / "子目录").mkdir()
    first, second = tmp_path / "甲.txt", tmp_path / "乙.txt"
    first.write_bytes(b"alpha")
    second.write_bytes(b"beta")
    store = JsonHistoryStore(tmp_path / "history")
    record = store.add_record(
        "rename",
        {
            "schema_version": 2,
            "rename_map": {str(source): str(first), str(alias): str(second)},
            "file_ids": {
                str(source): rename_execution.file_id(first),
                str(alias): rename_execution.file_id(second),
            },
        },
    )
    result = FileRenameService(store).undo_record(record)
    assert result.count == 0 and result.errors
    assert not source.exists()
    assert first.read_bytes() == b"alpha" and second.read_bytes() == b"beta"
    assert "undo_remaining" not in store.get_record("rename", record)["data"]


def test_multiple_targets_in_independent_folders_keep_same_output_name(tmp_path):
    from file_toolbox.common.path_map import PathMap

    left, right = _similar_parents(tmp_path)
    pairs = PathMap()
    for folder, data in [(left, b"alpha"), (right, b"beta")]:
        old = folder / "A.txt"
        old.write_bytes(data)
        pairs[old] = folder / "X.txt"
    store = JsonHistoryStore(tmp_path / "history")
    service = FileRenameService(store)
    result = service.execute_rename_result(pairs)
    assert result.count == 2 and not result.errors
    assert [(d / "X.txt").read_bytes() for d in (left, right)] == [b"alpha", b"beta"]
    (record,) = store.get_records("rename")
    assert service.undo_record(record["id"]).count == 2
    assert [(d / "A.txt").read_bytes() for d in (left, right)] == [b"alpha", b"beta"]


def test_original_disk_name_is_not_a_collision_for_an_unchanged_short_name(tmp_path, monkeypatch):
    from file_toolbox.core import batch_rename

    # 模拟支持短名的卷，其余预览逻辑及同目录已有目标检查均使用真实文件。
    source = tmp_path / "VAT-March.TxT"
    source.write_bytes(b"original")
    alias = tmp_path / "VAT-MA~1.TXT"
    occupied = tmp_path / "VAT-April.TxT"
    occupied.hardlink_to(source)
    stat = type(source).stat

    def read_entry(path, *args, **kwargs):
        return stat(source if str(path) == str(alias) else path, *args, **kwargs)

    monkeypatch.setattr(type(source), "stat", read_entry)
    monkeypatch.setattr(batch_rename, "source_spelling", lambda p: source if p == alias else p)
    monkeypatch.setattr(rename_execution, "source_spelling", batch_rename.source_spelling)
    service = FileRenameService()
    for replacement, state in [
        ("March", PlanState.NOOP),
        ("April", PlanState.CONFLICT),
        ("June", PlanState.READY),
    ]:
        rule = {"type": "regex_replace", "params": {"pattern": "March", "replace": replacement}}
        plan = service.plan_operations([alias], [rule])
        assert list(map(str, plan)) == [str(alias)]
        assert plan[alias].target.name == f"VAT-{replacement}.TxT"
        assert plan[alias].state == state
        assert plan[alias].disk_source.name == source.name
        if state != PlanState.READY:
            count, errors = service.execute_rename({alias: plan[alias].target})
            assert count == 0
            if state == PlanState.NOOP:
                assert errors == []
            else:
                assert len(errors) == 1 and "目标已存在" in errors[0]
    if os.name == "nt":
        rule = {"type": "regex_replace", "params": {"pattern": "March", "replace": "march"}}
        for path in (source, alias):
            unchanged = service.plan_operations([path], [rule])
            assert unchanged[path].state == PlanState.NOOP
            assert service.execute_rename({path: unchanged[path].target}) == (0, [])

    # 别的输入争用同一目标不应让原本无需改名的一行变成冲突。
    rule = {"type": "regex_replace", "params": {"pattern": "April", "replace": "March"}}
    for paths in ([alias, occupied], [occupied, alias]):
        mixed = service.plan_operations(paths, [rule])
        assert mixed[alias].state == PlanState.NOOP
        assert mixed[occupied].state == PlanState.CONFLICT
        count, errors = service.execute_rename({p: item.target for p, item in mixed.items()})
        assert count == 0 and len(errors) == 1 and occupied.name in errors[0]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["VAT-April.TxT", "VAT-March.TxT"]
    assert source.read_bytes() == occupied.read_bytes() == b"original"


@pytest.mark.skipif(os.name != "nt", reason="Windows 默认卷允许的两个独立 Unicode 原名")
def test_undo_distinguishes_same_folder_unicode_names_after_numbering(tmp_path):
    from file_toolbox.common.path_map import PathMap

    originals = {"İ.txt": b"alpha", "i\u0307.txt": b"beta"}
    sources = [tmp_path / name for name in originals]
    for source in sources:
        source.write_bytes(originals[source.name])
    store = JsonHistoryStore(tmp_path / "history")
    service = FileRenameService(store)
    plan = service.plan_operations(sources, [{"type": "add_number", "params": {}}])
    mapping = PathMap((p, item.target) for p, item in plan.items())
    assert service.execute_rename(mapping) == (2, [])
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.txt")} == {
        "İ[001].txt": b"alpha",
        "i\u0307[002].txt": b"beta",
    }
    (record,) = store.get_records("rename")
    undone = service.undo_record(record["id"])
    assert undone.count == 2 and not undone.messages
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.txt")} == originals


def test_non_regular_source_does_not_borrow_another_name_or_block_it(tmp_path, monkeypatch):
    from file_toolbox.core import batch_rename

    # 文件链接是否可创建取决于宿主权限。目录也应当在解析名称之前被拒绝。
    invalid = tmp_path / "Link.txt"
    invalid.mkdir()
    other = tmp_path / "其它"
    other.mkdir()
    foreign = other / "Actual.txt"
    foreign.write_bytes(b"foreign")
    source = tmp_path / "Actual.txt"
    source.write_bytes(b"original")
    target = tmp_path / "P_Actual.txt"
    store = JsonHistoryStore(tmp_path / "history")
    service = FileRenameService(store)
    operations = [{"type": "add_prefix", "params": {"text": "P_"}}]
    lookups = []
    reads = []
    stat = type(source).stat

    def read(path, *args, **kwargs):
        if path in (invalid, source):
            reads.append((path, kwargs.get("follow_symlinks", True)))
        return stat(path, *args, **kwargs)

    def disk_name(path):
        lookups.append(path)
        return path.with_name(foreign.name) if path == invalid else path

    with monkeypatch.context() as scoped:
        scoped.setattr(type(source), "stat", read)
        scoped.setattr(batch_rename, "_confirmed_spellings", lambda *_: set())
        scoped.setattr(batch_rename, "source_spelling", disk_name)
        for paths in ([source, invalid], [invalid, source]):
            reads.clear()
            plan = service.plan_operations(paths, operations)
            assert list(plan) == paths
            assert plan[invalid].state == PlanState.INVALID
            assert plan[invalid].disk_source is None and plan[invalid].target == invalid
            assert plan[source].state == PlanState.READY and plan[source].target == target
            assert reads == [(p, False) for p in paths]
        assert lookups == [source, source]
    assert source.read_bytes() == b"original" and not target.exists()
    result = service.execute_rename_result({invalid: target, source: target})
    assert result.count == 1 and len(result.errors) == 1 and invalid.name in result.errors[0]
    assert invalid.is_dir() and target.read_bytes() == b"original"
    (record,) = store.get_records("rename")
    assert record["data"]["rename_map"] == {str(source): str(target)}
    assert service.undo_record(record["id"]).count == 1
    assert source.read_bytes() == b"original" and foreign.read_bytes() == b"foreign"
