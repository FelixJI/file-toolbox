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
@pytest.mark.parametrize("when", ["confirmed", "lookup", "selected", "folders", "shared_link"])
def test_independent_archives_keep_their_selection_after_outer_directory_changes(
    tmp_path, monkeypatch, reverse, when
):
    monkeypatch.chdir(tmp_path)
    a, b = Path("四月"), Path("五月")
    for folder in (a, b):
        (folder / "原始").mkdir(parents=True)
        _directory_link(folder / "档案", (folder / "原始").absolute())
    entry, next_month = Path("本月"), Path("下月")
    _directory_link(entry, a.absolute())
    report = Path("档案/日报.txt")
    left, right, selected = a / report, b / report, entry / report
    if when == "shared_link":
        # 收件→本月→四月变为收件→本月→五月；用户也直接选了五月。
        inbox, may = Path("收件"), Path("五月入口")
        _directory_link(inbox, entry.absolute())
        _directory_link(may, b.absolute())
        _directory_link(next_month, may.absolute())
        selected, right = inbox / report.name, may / report.name
        left = a / report.name
    else:
        _directory_link(next_month, b.absolute())
    left.write_bytes(b"old A")
    right.write_bytes(b"old B old")
    files = [right, selected] if reverse else [selected, right]
    history = Mock()
    service = ContentReplaceService(history)
    versions = None

    def switch():
        entry.rename("原入口")
        next_month.rename(entry)

    if when == "confirmed":
        preview = service.preview_replace(files, _RULES)
        assert [str(p) for p in preview] == list(map(str, files))
        versions = PathMap((p, row["source_stat"]) for p, row in preview.items())
        switch()
    elif when in {"folders", "shared_link"}:
        resolve_folder = Path.resolve

        def last_folder(path, *args, **kwargs):
            directory = resolve_folder(path, *args, **kwargs)
            if path == files[-1].parent and next_month.exists():
                switch()
            return directory

        monkeypatch.setattr(Path, "resolve", last_folder)
    elif when == "selected":
        stat = Path.stat
        seen = 0

        def arrive(path, *args, **kwargs):
            nonlocal seen
            info = stat(path, *args, **kwargs)
            if path.name == report.name:
                seen += 1
                if seen == 2:
                    switch()
            return info

        monkeypatch.setattr(Path, "stat", arrive)
    else:
        resolve = file_utils.resolved_input

        def redirect(path):
            if path == selected and next_month.exists():
                switch()
            return resolve(path)

        monkeypatch.setattr(file_utils, "resolved_input", redirect)

    result = service.execute_replace(files, _RULES, preview_stats=versions)
    assert not next_month.exists()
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


@pytest.mark.skipif(os.name != "nt", reason="Windows 目录改大小写")
@pytest.mark.parametrize("recreate", [True, False])
def test_fixed_entry_rejects_replacement_across_folder_case_change(tmp_path, monkeypatch, recreate):
    monkeypatch.chdir(tmp_path)
    source = Path("Reports/月报.txt")
    source.parent.mkdir()
    source.write_bytes(b"old A")
    alias = Path("入口") / source.name
    _directory_link(alias.parent, source.parent.absolute())
    stat = Path.stat
    moved = False

    def arrive(path, *args, **kwargs):
        nonlocal moved
        info = stat(path, *args, **kwargs)
        if path.name == source.name and not moved:
            moved = True
            source.rename("原件.txt")
            if recreate:
                source.parent.rename("已存档")
                Path("REPORTS").mkdir()
            else:
                source.parent.rename("REPORTS")
            source.write_bytes(b"old C")
        return info

    history = Mock()
    service = ContentReplaceService(history)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", arrive)
        result = service.execute_replace([alias, source], _RULES)
    assert moved and source.parent.resolve().name == "REPORTS"
    assert source.read_bytes() == b"old C" and Path("原件.txt").read_bytes() == b"old A"
    assert result[:2] == (0, 0)
    assert len(result[2]) == 1 and str(alias) in result[2][0] and "变化" in result[2][0]
    assert history.add_record.call_args.args[1]["files"] == [str(alias)]
    assert not list(service._backup_dir.iterdir())


@pytest.mark.parametrize("fixed", [False, True])
def test_replacement_through_file_link_protects_only_its_original(tmp_path, monkeypatch, fixed):
    import stat

    monkeypatch.chdir(tmp_path)
    source, other, alias = (tmp_path / f"{name}.txt" for name in ("甲", "乙", "入口"))
    source.write_bytes(b"old A")
    other.write_bytes(b"old B old")
    alias.write_bytes(b"link")
    target = source
    moved = False
    inspect, resolve = Path.stat, Path.resolve

    # 无需 Windows 创建文件链接权限，只模拟入口的 lstat、stat 与解析，真实读回其余文件。
    def linked(path, *args, **kwargs):
        nonlocal moved, target
        if path == alias:
            if not kwargs.get("follow_symlinks", True):
                return os.stat_result((stat.S_IFLNK | 0o777, *inspect(alias)[1:]))
            path = target
        info = inspect(path, *args, **kwargs)
        if path == source and not moved:
            moved = True
            if fixed:
                source.rename("原件.txt")
                source.write_bytes(b"old C")
            else:
                target = other
        return info

    history = Mock()
    service = ContentReplaceService(history)
    files = [alias, source if fixed else other]
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", linked)
        patch.setattr(
            Path, "resolve", lambda p, *a, **kw: target if p == alias else resolve(p, *a, **kw)
        )
        result = service.execute_replace(files, _RULES)
    assert moved and alias.read_bytes() == b"link"
    assert result[:2] == ((0, 0) if fixed else (1, 2))
    assert len(result[2]) == 1 and str(alias) in result[2][0] and "变化" in result[2][0]
    if fixed:
        assert Path("原件.txt").read_bytes() == b"old A"
    assert source.read_bytes() == (b"old C" if fixed else b"old A")
    assert other.read_bytes() == (b"old B old" if fixed else b"old-new B old-new")
    assert history.add_record.call_args.args[1]["files"] == list(
        map(str, files[:1] if fixed else files)
    )
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == (
        [] if fixed else [b"old B old"]
    )


@pytest.mark.parametrize("independent", [False, True])
def test_second_parent_spelling_after_switch_does_not_grant_a_new_choice(
    tmp_path, monkeypatch, independent
):
    monkeypatch.chdir(tmp_path)
    left, right = Path("四月/档案.txt"), Path("五月/档案.txt")
    for source in (left, right):
        source.parent.mkdir()
    left.write_bytes(b"old A")
    right.write_bytes(b"old B old")
    archive = Path("归档")
    archive.mkdir()
    outer = Path("交接")
    _directory_link(outer, archive.absolute())
    folder, next_month = archive / "本月", Path("下月")
    _directory_link(folder, left.parent.absolute())
    _directory_link(next_month, right.parent.absolute())
    first = folder / left.name
    files = [first, outer / folder.name / left.name]
    if independent:
        files.append(right)
    resolve = Path.resolve

    def switch(path, *args, **kwargs):
        actual = resolve(path, *args, **kwargs)
        if path == folder and next_month.exists():
            folder.rename("旧入口")
            next_month.rename(folder)
        return actual

    history = Mock()
    service = ContentReplaceService(history)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", switch)
        result = service.execute_replace(files, _RULES)
    assert not next_month.exists()
    assert left.read_bytes() == b"old A"
    assert right.read_bytes() == (b"old-new B old-new" if independent else b"old B old")
    assert result[:2] == ((1, 2) if independent else (0, 0))
    assert len(result[2]) == 1 and str(first) in result[2][0] and "变化" in result[2][0]
    kept = [first, right] if independent else [first]
    assert history.add_record.call_args.args[1]["files"] == list(map(str, kept))
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == (
        [b"old B old"] if independent else []
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "mode", ["replaced", "redirected", "confirmed", "independent", "late", "late_confirmed"]
)
def test_unavailable_entry_cannot_override_confirmed_change(tmp_path, monkeypatch, reverse, mode):
    monkeypatch.chdir(tmp_path)
    a, b = Path("四月/日报.txt"), Path("五月/日报.txt")
    for path in (a, b):
        path.parent.mkdir()
    a.write_bytes(b"old A")
    b.write_bytes(b"old B old")
    selected, offline = Path("本月") / a.name, Path("补件") / a.name
    _directory_link(selected.parent, a.parent.absolute())
    files = [offline, selected] if reverse else [selected, offline]
    if mode in {"confirmed", "late_confirmed"}:
        files.append(b)
    history = Mock()
    service = ContentReplaceService(history)
    preview = service.preview_replace(files, _RULES)
    assert list(preview) == files
    assert preview[selected]["match_count"] == 1
    assert preview[offline]["failed"] and "source_stat" not in preview[offline]
    if mode in {"confirmed", "late_confirmed"}:
        assert preview[b]["match_count"] == 2
    versions = PathMap((p, row.get("source_stat")) for p, row in preview.items())

    if mode in {"replaced", "independent"}:
        a.rename("原件.txt")
        a.write_bytes(b"old C")
    else:

        def switch():
            selected.parent.rename("先前")
            _directory_link(selected.parent, b.parent.absolute())

        if mode.startswith("late"):
            resolve = file_utils.resolved_input

            def redirect(path):
                key = resolve(path)
                if path == selected and not Path("先前").exists():
                    switch()
                return key

            monkeypatch.setattr(file_utils, "resolved_input", redirect)
        else:
            switch()
    folder = a.parent if mode == "replaced" else b.parent
    _directory_link(offline.parent, folder.absolute())
    steps = []
    result = service.execute_replace(
        files, _RULES, preview_stats=versions, progress_callback=lambda *n: steps.append(n)
    )
    allowed = mode in {"confirmed", "late_confirmed", "independent"}
    kept = files[:2] if allowed else files[:1]
    assert result[:2] == ((1, 2) if allowed else (0, 0))
    assert len(result[2]) == 1 and "变化" in result[2][0]
    assert str(selected if allowed else kept[0]) in result[2][0]
    if mode in {"replaced", "independent"}:
        assert a.read_bytes() == b"old C" and Path("原件.txt").read_bytes() == b"old A"
    else:
        assert a.read_bytes() == b"old A"
    assert b.read_bytes() == (b"old-new B old-new" if allowed else b"old B old")
    assert history.add_record.call_args.args[1]["files"] == list(map(str, kept))
    assert steps == [(n + 1, len(kept)) for n in range(len(kept))]
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == (
        [b"old B old"] if allowed else []
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("independent", [False, True])
@pytest.mark.parametrize("when", ["first_folder", "month_withdrawn", "indirect", "shared_target"])
def test_shared_month_switch_between_archive_spellings(
    tmp_path, monkeypatch, reverse, independent, when
):
    monkeypatch.chdir(tmp_path)
    a, b = Path("四月"), Path("五月")
    for folder in (a, b):
        (folder / "原始").mkdir(parents=True)
        _directory_link(folder / "档案", (folder / "原始").absolute())
    entry, next_month = Path("本月"), Path("下月")
    _directory_link(entry, a.absolute())
    _directory_link(next_month, b.absolute())
    report = Path("原始/日报.txt")
    files = [entry / "档案" / report.name, entry / report]
    if when in {"indirect", "shared_target"}:
        report = Path("日报.txt")
        files = [Path(folder) / report for folder in ("收件", "分拣")]
        for alias in files:
            _directory_link(alias.parent, entry.absolute())
    left, right = a / report, b / report
    left.write_bytes(b"old A")
    right.write_bytes(b"old B old")
    if reverse:
        files.reverse()
    first = files[0]
    if independent:
        files.append(right)
    resolve = Path.resolve

    def switch(path, *args, **kwargs):
        directory = resolve(path, *args, **kwargs)
        observed = (
            entry.absolute() if when in {"month_withdrawn", "shared_target"} else first.parent
        )
        if path == observed and next_month.exists():
            entry.rename("原入口")
            next_month.rename(entry)
            if when == "month_withdrawn":
                left.parent.rename(a / "旧原始")
        return directory

    history = Mock()
    service = ContentReplaceService(history)
    steps = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", switch)
        result = service.execute_replace(
            files, _RULES, progress_callback=lambda *n: steps.append(n)
        )
    assert not next_month.exists()
    if when == "month_withdrawn":
        assert not left.exists()
        left = a / "旧原始" / report.name
    _assert_month_replacement(left, right, independent, first, result, history, steps, service)


def _assert_month_replacement(left, right, independent, first, result, history, steps, service):
    assert left.read_bytes() == b"old A"
    assert right.read_bytes() == (b"old-new B old-new" if independent else b"old B old")
    assert result[:2] == ((1, 2) if independent else (0, 0))
    assert len(result[2]) == 1 and str(first) in result[2][0] and "变化" in result[2][0]
    kept = [first, right] if independent else [first]
    assert history.add_record.call_args.args[1]["files"] == list(map(str, kept))
    assert steps == [(n + 1, len(kept)) for n in range(len(kept))]
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == (
        [b"old B old"] if independent else []
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("independent", [False, True])
@pytest.mark.parametrize("layout", ["case", "inbox", "nested", "flat", "before_file"])
def test_shared_month_switch_with_multiple_names(
    tmp_path, monkeypatch, reverse, independent, layout
):
    if layout in {"case", "flat"} and os.name != "nt":
        pytest.skip("Windows 同一联接的大小写别名")
    monkeypatch.chdir(tmp_path)
    entry, next_month = Path("Current"), Path("下月")
    a, b = Path("四月"), Path("五月")
    group = Path("财务/本周") if layout == "nested" else Path()
    for folder in (a / group, b / group):
        (folder / "原始").mkdir(parents=True)
        _directory_link(folder / "档案", (folder / "原始").absolute())
    _directory_link(entry, a.absolute())
    _directory_link(next_month, b.absolute())
    if layout in {"inbox", "nested"}:
        alias = Path("收件")
        _directory_link(alias, entry.absolute())
    elif layout == "before_file":
        alias = entry
    else:
        alias = Path("CURRENT")
    source = Path("日报.txt") if layout == "flat" else group / "原始/日报.txt"
    other = source if layout == "flat" else group / "档案" / source.name
    left, right = a / source, b / source
    left.write_bytes(b"old A")
    right.write_bytes(b"old B old")
    files = [entry / other, alias / source]
    if reverse:
        files.reverse()
    first = files[0]
    if independent:
        files.append(right)

    def switch():
        entry.rename("原入口")
        next_month.rename(entry)

    resolve, readlink, inspect = Path.resolve, os.readlink, Path.stat

    def after_folder(path, *args, **kwargs):
        directory = resolve(path, *args, **kwargs)
        if str(path.absolute()) == str(first.parent.parent.absolute()) and next_month.exists():
            switch()
        return directory

    def after_link(path, *args, **kwargs):
        target = readlink(path, *args, **kwargs)
        if Path(target).name == a.name and next_month.exists():
            switch()
        return target

    def before_file(path, *args, **kwargs):
        if (
            path.name == source.name
            and not kwargs.get("follow_symlinks", True)
            and next_month.exists()
        ):
            switch()
            left.parent.rename(a / "旧原始")
        return inspect(path, *args, **kwargs)

    history = Mock()
    service = ContentReplaceService(history)
    steps = []
    with monkeypatch.context() as patch:
        if layout == "flat":
            patch.setattr(os, "readlink", after_link)
        elif layout == "before_file":
            patch.setattr(Path, "stat", before_file)
        else:
            patch.setattr(Path, "resolve", after_folder)
        result = service.execute_replace(
            files, _RULES, progress_callback=lambda *n: steps.append(n)
        )
    assert not next_month.exists()
    if layout == "before_file":
        assert not left.exists()
        left = a / "旧原始" / source.name
    _assert_month_replacement(left, right, independent, first, result, history, steps, service)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("withdraw, offline", [(False, False), (True, False), (False, True)])
def test_month_change_cannot_admit_later_reports(tmp_path, monkeypatch, reverse, withdraw, offline):
    monkeypatch.chdir(tmp_path)
    april, may = Path("四月"), Path("五月")
    entry, replacement = Path("本月"), Path("下月")
    for month in (april, may):
        (month / "原始").mkdir(parents=True)
        for name in ("甲.txt", "乙.txt"):
            (month / "原始" / name).write_bytes(b"old A" if month == april else b"old B")
    _directory_link(entry, april.absolute())
    _directory_link(replacement, may.absolute())
    files = [entry / "原始" / name for name in ("甲.txt", "乙.txt")]
    if reverse:
        files.reverse()
    extra = Path("另选.txt")
    extra.write_bytes(b"old C")
    if withdraw:
        files.append(extra)
    original = Path.stat

    def turn(path, *args, **kwargs):
        if (
            path.name == files[0].name
            and not kwargs.get("follow_symlinks", True)
            and replacement.exists()
        ):
            if not withdraw:
                info = original(path, *args, **kwargs)
            entry.rename("原入口")
            replacement.rename(entry)
            if not withdraw:
                return info
            (april / "原始").rename(april / "旧原始")
        return original(path, *args, **kwargs)

    history = Mock()
    service = ContentReplaceService(history)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", turn)
        if offline:
            resolve = Path.resolve

            def temporary_failure(path, *args, **kwargs):
                if path == files[0].parent and replacement.exists():
                    raise OSError("暂时无法解析入口，但文件仍可读取")
                return resolve(path, *args, **kwargs)

            patch.setattr(Path, "resolve", temporary_failure)
        if withdraw:
            preview = service.preview_replace(files, _RULES)
            assert [row["failed"] for row in preview.values()] == [True, True, False]
            assert all("变化" in preview[p]["status"] for p in files[:2])
            versions = PathMap((p, row.get("source_stat")) for p, row in preview.items())
            result = service.execute_replace(list(preview), _RULES, preview_stats=versions)
        else:
            result = service.execute_replace(files, _RULES)
    assert not replacement.exists()
    for path in files[:2]:
        assert (may / "原始" / path.name).read_bytes() == b"old B"
        assert (april / ("旧原始" if withdraw else "原始") / path.name).read_bytes() == b"old A"
    assert extra.read_bytes() == (b"old-new C" if withdraw else b"old C")
    assert result[:2] == (int(withdraw), int(withdraw))
    assert len(result[2]) == 2 and all("变化" in error for error in result[2])
    assert history.add_record.call_args.args[1]["files"] == list(map(str, files))
    assert [p.read_bytes() for p in service._backup_dir.iterdir()] == (
        [b"old C"] if withdraw else []
    )
