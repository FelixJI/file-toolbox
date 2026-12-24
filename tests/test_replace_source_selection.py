"""批量替换遇到切换中的目录或重新接入的入口时，核对实际原件、备份和历史。"""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_document_batch_scan import _directory_link

from file_toolbox.common import file_utils
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.batch_replace import ContentReplaceService

_RULES = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("stable", ["first", "last", "none"])
def test_repeated_link_through_another_parent_cannot_select_a_new_file(
    tmp_path, monkeypatch, reverse, stable
):
    monkeypatch.chdir(tmp_path)
    left = Path("甲/日报.txt")
    right = Path("乙/日报.txt")
    for source in (left, right):
        source.parent.mkdir()
    left.write_bytes(b"old A")
    right.write_bytes(b"old B old")
    parent, outer = Path("实收"), Path("收件箱")
    parent.mkdir()
    _directory_link(outer, parent.absolute())
    current, later = parent / "本月", Path("下月")
    _directory_link(current, left.parent.absolute())
    _directory_link(later, right.parent.absolute())
    selected, again = current / left.name, outer / current.name / left.name
    if reverse:
        selected, again = again, selected
    files = [selected, again]
    if stable != "none":
        files.insert(0 if stable == "first" else 2, right)
    changed = False
    stat = Path.stat

    def redirect(path, *args, **kwargs):
        nonlocal changed
        info = stat(path, *args, **kwargs)
        if str(path) == str(selected) and not changed:
            changed = True
            current.rename("原入口")
            later.rename(current)
        return info

    history = Mock()
    service = ContentReplaceService(history)
    steps = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", redirect)
        result = service.execute_replace(
            files, _RULES, progress_callback=lambda *n: steps.append(n)
        )
    expected = [str(path) for path in files if path != again]
    count = int(stable != "none")
    assert changed and left.read_bytes() == b"old A"
    assert right.read_bytes() == (b"old-new B old-new" if count else b"old B old")
    assert result[:2] == (count, count * 2)
    assert len(result[2]) == 1 and str(selected) in result[2][0] and "变化" in result[2][0]
    assert history.add_record.call_args.args[1]["files"] == expected
    assert steps == [(n + 1, len(expected)) for n in range(len(expected))]
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == [b"old B old"] * count


@pytest.mark.parametrize("previewed", [True, False])
@pytest.mark.parametrize("when", ["prepared", "retry", "checking"])
def test_recovered_alias_keeps_version_before_on_prepared(tmp_path, monkeypatch, previewed, when):
    monkeypatch.chdir(tmp_path)
    source = Path("本月/甲.txt")
    source.parent.mkdir()
    source.write_bytes(b"old A")
    alias = Path("入口") / source.name
    _directory_link(alias.parent, source.parent.absolute())
    stat, resolve = Path.stat, file_utils.resolved_input
    lookups = 0

    def offline(path, *args, **kwargs):
        if path == alias and not lookups:
            raise FileNotFoundError
        return stat(path, *args, **kwargs)

    def resolve_later(path):
        nonlocal lookups
        if path == alias and lookups < 2:
            lookups += 1
            if when == "retry" and lookups == 2:
                arrive()
            else:
                raise FileNotFoundError
        return resolve(path)

    def arrive():
        source.rename("首件.txt")
        source.write_bytes(b"old C")

    history = Mock()
    service = ContentReplaceService(history)
    source_error = service._source_error

    def checking(path):
        if path == alias and when == "checking" and not Path("首件.txt").exists():
            arrive()
        return source_error(path)

    def replace(files):
        assert list(map(str, files)) == [str(alias)]
        if when == "prepared":
            arrive()

    with monkeypatch.context() as patch:
        patch.setattr(service, "_source_error", checking)
        patch.setattr(Path, "stat", offline)
        patch.setattr(file_utils, "resolved_input", resolve_later)
        result = service.execute_replace(
            [alias, source],
            _RULES,
            preview_stats={alias: None, source: None} if previewed else None,
            on_prepared=replace,
        )
    assert source.read_bytes() == b"old C"
    assert Path("首件.txt").read_bytes() == b"old A"
    assert result[:2] == (0, 0)
    assert len(result[2]) == 1 and str(alias) in result[2][0] and "变化" in result[2][0]
    assert not list(service._backup_dir.iterdir())
    assert history.add_record.call_args.args[1]["files"] == [str(alias)]


@pytest.mark.parametrize("when", ["before", "late"])
@pytest.mark.parametrize("near", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_independent_version_survives_other_entry_returning_to_it(
    tmp_path, monkeypatch, when, near, reverse
):
    monkeypatch.chdir(tmp_path)
    first = Path("原来/甲.txt")
    other = Path("i\u0307" if near else "另一批") / first.name
    for source in (first, other):
        source.parent.mkdir()
    first.write_bytes(b"old A")
    other.write_bytes(b"old B old")
    entry, later = Path("İ" if near else "入口"), Path("后续")
    if entry.exists():
        pytest.skip("此卷不能容纳这两个不同的目录项")
    _directory_link(entry, first.parent.absolute())
    _directory_link(later, other.parent.absolute())
    selected = entry / first.name
    files = [other, selected] if reverse else [selected, other]
    history = Mock()
    service = ContentReplaceService(history)
    preview = service.preview_replace(files, _RULES)
    assert len(preview) == 2 and sum(row["match_count"] for row in preview.values()) == 3
    versions = PathMap((path, row["source_stat"]) for path, row in preview.items())
    entry.rename("原入口")
    if when == "before":
        later.rename(entry)
    else:
        source_error = service._source_error

        def restore(path):
            if str(path) == str(selected) and later.exists():
                later.rename(entry)
            return source_error(path)

        monkeypatch.setattr(service, "_source_error", restore)

    steps = []
    result = service.execute_replace(
        files, _RULES, preview_stats=versions, progress_callback=lambda *n: steps.append(n)
    )
    assert first.read_bytes() == b"old A" and other.read_bytes() == b"old-new B old-new"
    assert result[:2] == (1, 2)
    assert len(result[2]) == 1 and str(selected) in result[2][0] and "变化" in result[2][0]
    assert steps == [(1, 2), (2, 2)]
    assert history.add_record.call_args.args[1]["files"] == list(map(str, files))
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == [b"old B old"]


@pytest.mark.skipif(os.name != "nt", reason="Windows 大小写别名")
def test_cancel_in_first_prefix_stat_does_not_refresh_the_offline_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first, other = Path("Combo.txt"), Path("COMBO.txt")
    first.write_bytes(b"old A")
    resolve, stat, realpath = file_utils.resolved_input, Path.stat, os.path.realpath
    stopped = False
    after = []

    def offline(path):
        if str(path) == str(other):
            raise FileNotFoundError
        return resolve(path)

    def stop(path, *args, **kwargs):
        nonlocal stopped
        if stopped:
            after.append(path)
        result = stat(path, *args, **kwargs)
        stopped = True
        return result

    def watch(path, *args, **kwargs):
        if stopped:
            after.append(path)
        return realpath(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_utils, "resolved_input", offline)
        patch.setattr(Path, "stat", stop)
        patch.setattr(os.path, "realpath", watch)
        kept = list(file_utils.unique_paths([first, other], lambda: stopped, on_duplicate=Mock()))
    assert stopped and not after
    assert str(kept[0]) == str(first)


def test_failed_preview_keeps_older_version_when_first_row_rejoins_late(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("日报.txt")
    source.write_bytes(b"old A")
    alias = source.absolute()
    stat, resolve = Path.stat, file_utils.resolved_input
    lookups = 0

    def offline(path, *args, **kwargs):
        if path == alias and not lookups:
            raise FileNotFoundError
        return stat(path, *args, **kwargs)

    def resume(path):
        nonlocal lookups
        if path == alias:
            lookups += 1
            if lookups == 1:
                raise FileNotFoundError
            if lookups == 2:
                source.rename("已转交.txt")
                source.write_bytes(b"old C")
        return resolve(path)

    service = ContentReplaceService(Mock())
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", offline)
        patch.setattr(file_utils, "resolved_input", resume)
        preview = service.preview_replace([alias, source], _RULES)
    assert list(preview) == [alias]
    assert preview[alias]["failed"] and "变化" in preview[alias]["status"]
    result = service.execute_replace(
        list(preview), _RULES, preview_stats={alias: preview[alias]["source_stat"]}
    )
    assert result[:2] == (0, 0)
    assert len(result[2]) == 1 and "变化" in result[2][0]
    assert Path("已转交.txt").read_bytes() == b"old A"
    assert source.read_bytes() == b"old C"
    assert not list(service._backup_dir.iterdir())


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("confirmed", [True, False])
def test_independent_archives_keep_their_selection_after_outer_directory_changes(
    tmp_path, monkeypatch, reverse, confirmed
):
    monkeypatch.chdir(tmp_path)
    a, b = Path("四月"), Path("五月")
    for folder in (a, b):
        (folder / "原始").mkdir(parents=True)
        _directory_link(folder / "档案", (folder / "原始").absolute())
    entry, next_month = Path("本月"), Path("下月")
    _directory_link(entry, a.absolute())
    _directory_link(next_month, b.absolute())
    report = Path("档案/日报.txt")
    left, right, selected = a / report, b / report, entry / report
    left.write_bytes(b"old A")
    right.write_bytes(b"old B old")
    files = [right, selected] if reverse else [selected, right]
    history = Mock()
    service = ContentReplaceService(history)
    versions = None

    def switch():
        entry.rename("原入口")
        next_month.rename(entry)

    if confirmed:
        preview = service.preview_replace(files, _RULES)
        assert [str(p) for p in preview] == list(map(str, files))
        versions = PathMap((p, row["source_stat"]) for p, row in preview.items())
        switch()
    else:
        resolve = file_utils.resolved_input

        def redirect(path):
            if path == selected and next_month.exists():
                switch()
            return resolve(path)

        monkeypatch.setattr(file_utils, "resolved_input", redirect)

    result = service.execute_replace(files, _RULES, preview_stats=versions)
    assert result[:2] == (1, 2)
    assert len(result[2]) == 1 and str(selected) in result[2][0] and "变化" in result[2][0]
    assert history.add_record.call_args.args[1]["files"] == list(map(str, files))
    assert left.read_bytes() == b"old A"
    assert right.read_bytes() == b"old-new B old-new"
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == [b"old B old"]


@pytest.mark.parametrize(
    "alternate",
    [
        False,
        pytest.param(True, marks=pytest.mark.skipif(os.name != "nt", reason="Windows 大小写别名")),
    ],
)
@pytest.mark.parametrize("other_alias", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("parent_offline", [False, True])
def test_two_fixed_entries_never_accept_replacement_between_selections(
    tmp_path, monkeypatch, other_alias, reverse, alternate, parent_offline
):
    monkeypatch.chdir(tmp_path)
    source = Path("月报/日报.txt")
    source.parent.mkdir()
    source.write_bytes(b"old A")
    first = Path("入口") / source.name
    second = Path("复件") / source.name if other_alias else source
    _directory_link(first.parent, source.parent.absolute())
    if other_alias:
        _directory_link(second.parent, source.parent.absolute())
    files = [second, first] if reverse else [first, second]
    if alternate:
        files[1] = files[1].with_suffix(".TXT")
    stat = Path.stat
    moved = False

    def arrive(path, *args, **kwargs):
        nonlocal moved
        info = stat(path, *args, **kwargs)
        if path.name == source.name and not moved:
            moved = True
            source.rename("原件.txt")
            source.write_bytes(b"old C")
        return info

    history = Mock()
    service = ContentReplaceService(history)
    steps = []
    resolve = Path.resolve

    def offline(path, *args, **kwargs):
        if path == first.parent and not moved:
            raise OSError("入口暂时无法解析")
        return resolve(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if parent_offline:
            patch.setattr(Path, "resolve", offline)
        patch.setattr(Path, "stat", arrive)
        result = service.execute_replace(
            files, _RULES, progress_callback=lambda *n: steps.append(n)
        )
    assert moved
    assert source.read_bytes() == b"old C" and Path("原件.txt").read_bytes() == b"old A"
    assert result[:2] == (0, 0)
    assert len(result[2]) == 1 and str(files[0]) in result[2][0] and "变化" in result[2][0]
    assert history.add_record.call_args.args[1]["files"] == [str(files[0])]
    assert steps == [(1, 1)] and not list(service._backup_dir.iterdir())
