"""来源第一次出现的位置、实际路径和逐行结果在多个入口之间保持一致。"""

import os
from pathlib import Path

import pytest

from file_toolbox.common.file_utils import expand_files, unique_paths
from file_toolbox.core.batch_replace import ContentReplaceService
from file_toolbox.core.excel_merge.service import ExcelMergeService


def _pair(tmp_path, suffix):
    files = [tmp_path / parent / ("附件" + suffix) for parent in ("İ", "i\u0307")]
    for path in files:
        path.parent.mkdir()
    return files


def test_import_keeps_first_alias_and_other_folder_in_recursive_input(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first, second = _pair(tmp_path, ".txt")
    for path in first, second:
        path.write_text("same")
    relative = second.relative_to(tmp_path)
    paths = [relative, first, second, relative]
    result = expand_files(paths, tmp_path, True)
    assert list(map(str, result)) == [str(relative), str(first)]


def test_import_reports_duplicates_against_the_first_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first, second = _pair(tmp_path, ".txt")
    for path in first, second:
        path.write_text("same")
    relative = first.relative_to(tmp_path)
    duplicates = []
    paths = [relative, second, first, relative, second]
    kept = list(
        unique_paths(paths, on_duplicate=lambda p, prev: duplicates.append((str(p), str(prev))))
    )
    assert list(map(str, kept)) == [str(relative), str(second)]
    assert duplicates == [
        (str(first), str(relative)),
        (str(relative), str(relative)),
        (str(second), str(second)),
    ]


def test_import_unresolved_paths_remain_visible_and_cancel_stops_resolution(tmp_path, monkeypatch):
    first, second = _pair(tmp_path, ".txt")
    visited = []

    def unavailable(path, *, strict=False):
        visited.append(str(path))
        raise OSError("离线")

    os_realpath = os.path.realpath
    late_reads = []
    cancelled = False

    def cancel():
        nonlocal cancelled
        cancelled = len(visited) == 3
        return cancelled

    def checked(path, **kwargs):
        if cancelled:
            late_reads.append(str(path))
        return os_realpath(path, **kwargs)

    monkeypatch.setattr(Path, "resolve", unavailable)
    monkeypatch.setattr(os.path, "realpath", checked)
    kept = unique_paths([first, first, second, tmp_path / "未访问.txt"], cancel)
    assert list(map(str, kept)) == [str(first), str(second)]
    assert visited == list(map(str, (first, first, second)))
    assert not late_reads


def test_import_labels_bad_workbooks_with_their_own_folder(tmp_path):
    files = _pair(tmp_path, ".xlsx")
    for path in files:
        path.write_bytes(b"bad")
    plans, failed = ExcelMergeService().plan_sheets(files)
    assert not plans
    assert [item.file for item in failed] == list(map(str, files))


@pytest.mark.parametrize("suffix", [".docx", ".xlsx"])
def test_import_office_preparation_forwards_each_source_version(tmp_path, monkeypatch, suffix):
    monkeypatch.chdir(tmp_path)
    files = _pair(tmp_path, suffix)
    for size, path in enumerate(files, 1):
        path.write_bytes(b"x" * size)
    svc = ContentReplaceService()
    handler = svc._word_handler if suffix == ".docx" else svc._excel_handler
    received = []

    def check(paths, *args, source_stats):
        received.extend((str(path), source_stats[path].st_size) for path in paths)
        return {"success_count": 0, "total_replacements": 0, "errors": []}

    monkeypatch.setattr(handler, "batch_replace", check)
    rules = [{"type": "simple_replace", "params": {"find": "x", "replace": "xx"}}]
    assert svc.execute_replace(files, rules, keep_backup=False) == (0, 0, [])
    assert received == [(str(files[0]), 1), (str(files[1]), 2)]


@pytest.mark.parametrize("fail_at", [1, 2])
def test_import_resolution_recovers_without_replacing_twice(tmp_path, monkeypatch, fail_at):
    monkeypatch.chdir(tmp_path)
    source = Path("Combo.txt")
    source.write_text("old", encoding="utf-8")
    alias = Path("COMBO.txt") if os.name == "nt" else source
    original = Path.resolve
    calls = 0

    def offline_once(path, *args, **kwargs):
        nonlocal calls
        if path.name.lower() == "combo.txt":
            calls += 1
            if calls == fail_at:
                raise OSError("临时离线")
        return original(path, *args, **kwargs)

    svc = ContentReplaceService()
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    monkeypatch.setattr(Path, "resolve", offline_once)
    inputs = [alias, source.absolute(), alias]
    duplicates = []
    kept = unique_paths(inputs, on_duplicate=lambda p, first: duplicates.append(str(first)))
    assert list(map(str, kept)) == [str(alias)] and duplicates == [str(alias), str(alias)]
    calls = 0
    assert svc.execute_replace(inputs, rules) == (1, 1, [])
    assert source.read_text(encoding="utf-8") == "old-new"
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old"]


@pytest.mark.skipif(os.name != "nt", reason="Windows 绝对路径的扩展拼写与大小写折叠")
@pytest.mark.parametrize("variant", ["restore", "extended_first", "extended_last"])
def test_import_windows_alias_writes_and_backs_up_only_once(tmp_path, monkeypatch, variant):
    monkeypatch.chdir(tmp_path)
    source = Path("Combo.txt")
    extended = Path("\\\\?\\" + str(source.absolute()))
    calls = 0

    def resume():
        nonlocal calls
        calls += 1
        if calls == 2 and variant == "restore":
            source.write_text("old", encoding="utf-8")
        return False

    if variant == "restore":
        paths = [Path("COMBO.txt"), source.absolute()]
    else:
        source.write_text("old", encoding="utf-8")
        paths = [extended, source.absolute()]
        if variant == "extended_last":
            paths.reverse()
        duplicates = []
        kept = unique_paths(paths, on_duplicate=lambda p, first: duplicates.append(str(first)))
        assert list(map(str, kept)) == [str(paths[0])]
        assert duplicates == [str(paths[0])]

    svc = ContentReplaceService()
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    assert svc.execute_replace(paths, rules, cancel_check=resume) == (1, 1, [])
    assert source.read_text(encoding="utf-8") == "old-new"
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old"]


@pytest.mark.parametrize("reversed_order", [True, False])
def test_import_missing_leaf_under_resolved_parent_recovers_once(
    tmp_path, monkeypatch, reversed_order
):
    monkeypatch.chdir(tmp_path)
    nested = Path("原件") / "子目录"
    nested.mkdir(parents=True)
    alias = nested / ".." / "月报" / "Combo.txt"
    source = tmp_path / "原件" / "月报" / "Combo.txt"
    paths = [alias, source]
    if reversed_order:
        paths.reverse()
    calls = 0

    def restore():
        nonlocal calls
        calls += 1
        if calls == 2:
            source.parent.mkdir()
            source.write_text("old", encoding="utf-8")
        return False

    svc = ContentReplaceService()
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    assert svc.execute_replace(paths, rules, cancel_check=restore) == (1, 1, [])
    assert source.read_text(encoding="utf-8") == "old-new"
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old"]


@pytest.mark.parametrize("alias", ["docs/a.txt", "Docs/A.txt", "docs/A.txt"])
def test_macos_aliases_point_to_first_file_without_changing_content_twice(
    tmp_path, monkeypatch, alias
):
    from types import SimpleNamespace

    from file_toolbox.common import file_utils

    monkeypatch.chdir(tmp_path)
    first = Path("Docs/a.txt")
    first.parent.mkdir()
    first.write_text("old", encoding="utf-8")
    second = Path(alias)
    # POSIX realpath 会保留用户的拼写。将两种拼写的查询指向同一真实文件。
    paths = {
        str(second.absolute()): first.absolute(),
        str(second.absolute().parent): first.absolute().parent,
    }
    stat = Path.stat

    def mapped_stat(path, *args, **kwargs):
        return stat(paths.get(str(path.absolute()), path), *args, **kwargs)

    # 仅模拟来源判定平台，实际写回和备份仍使用测试机的排他提交。
    monkeypatch.setattr(file_utils, "sys", SimpleNamespace(platform="darwin"), raising=False)
    missing = Path("缺件.txt")

    def as_spelt(path, **kwargs):
        if path.name == missing.name:
            raise FileNotFoundError(path)
        return path.absolute()

    monkeypatch.setattr(Path, "resolve", as_spelt)
    monkeypatch.setattr(Path, "stat", mapped_stat)
    duplicates = []
    kept = unique_paths(
        [first, second, second.absolute()],
        on_duplicate=lambda path, original: duplicates.append(str(original)),
    )
    assert list(map(str, kept)) == [str(first)]
    assert duplicates == [str(first), str(first)]
    duplicates.clear()
    kept = unique_paths(
        [first, missing, second, second.absolute()],
        on_duplicate=lambda path, original: duplicates.append(str(original)),
    )
    assert list(map(str, kept)) == [str(first), str(missing)]
    assert duplicates == [str(first), str(first)]

    svc = ContentReplaceService()
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    assert svc.execute_replace([first, second], rules) == (1, 1, [])
    assert first.read_text(encoding="utf-8") == "old-new"
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old"]


@pytest.mark.parametrize("linked", [False, True])
def test_macos_similar_actual_entries_remain_independent(tmp_path, monkeypatch, linked):
    import sys

    first = tmp_path / "Straße.txt"
    other = tmp_path / "Strasse.txt"
    first.write_text("old", encoding="utf-8")
    if linked:
        other.hardlink_to(first)
    else:
        other.write_text("old", encoding="utf-8")
    assert first.name.casefold() == other.name.casefold()
    monkeypatch.setattr(sys, "platform", "darwin")
    assert list(map(str, unique_paths([first, other]))) == [str(first), str(other)]


@pytest.mark.parametrize("reverse", [False, True])
def test_import_restores_macos_alias_before_second_selection(tmp_path, monkeypatch, reverse):
    import posixpath
    from types import SimpleNamespace

    from file_toolbox.common import file_utils

    monkeypatch.chdir(tmp_path)
    source = Path("Docs/a.txt")
    source.parent.mkdir()
    alias = Path("docs/A.txt")
    files = [alias, source] if reverse else [source, alias]
    original_stat = Path.stat
    original_resolve = Path.resolve

    def restored_stat(path, *args, **kwargs):
        if str(path.absolute()) == str(alias.absolute()):
            path = source
        return original_stat(path, *args, **kwargs)

    def as_spelt(path, **kwargs):
        if path.name.casefold() == "a.txt":
            if not path.exists():
                raise FileNotFoundError(path)
            return path.absolute()
        return original_resolve(path, **kwargs)

    monkeypatch.setattr(file_utils, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(os.path, "normcase", posixpath.normcase)
    monkeypatch.setattr(os.path, "realpath", lambda path, **kw: str(Path(path).absolute()))
    monkeypatch.setattr(Path, "resolve", as_spelt)
    monkeypatch.setattr(Path, "stat", restored_stat)

    def selection():
        yield files[0]
        source.write_text("old", encoding="utf-8")
        yield files[1]

    repeats = []
    kept = unique_paths(
        selection(), on_duplicate=lambda path, first: repeats.append((str(path), str(first)))
    )
    assert list(map(str, kept)) == [str(files[0])]
    assert repeats == [(str(files[1]), str(files[0]))]


@pytest.mark.parametrize("reverse", [False, True])
def test_unresolved_intermediate_directory_does_not_hide_a_valid_file(
    tmp_path, monkeypatch, reverse
):
    monkeypatch.chdir(tmp_path)
    valid = Path("原件.txt")
    valid.write_text("old", encoding="utf-8")
    missing = Path("缺件/../原件.txt")
    inputs = [valid, missing] if reverse else [missing, valid]
    resolve, stat = Path.resolve, Path.stat

    def strict(path, **kwargs):
        if "缺件" in path.parts:
            raise FileNotFoundError(path)
        return resolve(path, **kwargs)

    def as_posix(path, *args, **kwargs):
        if "缺件" in path.parts:
            raise FileNotFoundError(path)
        return stat(path, *args, **kwargs)

    # POSIX 下这个引用无法打开，但非严格 realpath 会消去不存在的中间目录。
    monkeypatch.setattr(Path, "resolve", strict)
    monkeypatch.setattr(Path, "stat", as_posix)
    monkeypatch.setattr(os.path, "realpath", lambda path, **kw: str(valid.absolute()))
    assert list(map(str, unique_paths(inputs))) == list(map(str, inputs))


@pytest.mark.parametrize("when", ["last_input", "preparation"])
@pytest.mark.parametrize("suffix", [".txt", ".xlsx"])
def test_recovered_aliases_share_one_write_progress_and_history(
    tmp_path, monkeypatch, when, suffix
):
    from unittest.mock import Mock

    monkeypatch.chdir(tmp_path)
    nested = Path("已存在")
    nested.mkdir()
    source = Path("Combo" + suffix)
    first = nested / ".." / source
    inputs = [first, source, source.absolute()]
    history = Mock()
    svc = ContentReplaceService(history)
    calls = 0
    progress = []
    office_inputs = []

    def restore():
        nonlocal calls
        calls += 1
        if calls == len(inputs) + (when == "preparation"):
            source.write_bytes(b"old")
        return False

    def replace(paths, *args, source_stats):
        office_inputs.extend(map(str, paths))
        return {"success_count": len(paths), "total_replacements": len(paths), "errors": []}

    monkeypatch.setattr(svc._excel_handler, "batch_replace", replace)
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    result = svc.execute_replace(
        inputs, rules, cancel_check=restore, progress_callback=lambda *n: progress.append(n)
    )
    assert result == (1, 1, [])
    assert progress == [(1, 1)]
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old"]
    assert history.add_record.call_args.args[1]["files"] == [str(first)]
    if suffix == ".txt":
        assert source.read_bytes() == b"old-new"
    else:
        assert office_inputs == [str(first)]


@pytest.mark.parametrize("report", [True, False])
@pytest.mark.parametrize("deliver_at", [3, 6, None])
def test_expand_finishes_pending_sources_before_reporting_first_path(
    tmp_path, monkeypatch, deliver_at, report
):
    from file_toolbox.common import file_utils

    monkeypatch.chdir(tmp_path)
    source = Path("月报.xlsx")
    folder = Path("入口")
    folder.mkdir()
    alias = folder / ".." / source
    other = Path("补充.xlsx")
    other.write_bytes(b"230")
    events = []
    resolve = file_utils.resolved_input
    visited = []

    def deliver(path):
        visited.append(str(path))
        if deliver_at and sum(name != str(other) for name in visited) == deliver_at:
            source.write_bytes(b"740")
        return resolve(path)

    monkeypatch.setattr(file_utils, "resolved_input", deliver)

    def duplicate(path, original):
        events.append((str(path), str(original)))

    missing = set()
    result = expand_files(
        [source, alias, alias, other],
        None,
        False,
        on_duplicate=duplicate if report else None,
        unresolved=missing,
    )
    if deliver_at:
        assert list(map(str, result)) == [str(source), str(other)]
        assert not missing
        assert events == ([(str(alias), str(source))] * 2 if report else [])
    else:
        assert list(map(str, result)) == list(map(str, (source, alias, other)))
        assert missing == {str(source), str(alias)}
        assert events == ([(str(alias), str(alias))] if report else [])


def test_expand_does_not_count_twice_after_another_duplicate_is_reported(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first = Path("甲.xlsx")
    folder = Path("子目录")
    folder.mkdir()
    second = folder / ".." / first
    other = Path("乙.xlsx")
    other.write_bytes(b"230")
    events = []

    def report(path, original):
        events.append((str(path), str(original)))
        if path == other:
            first.write_bytes(b"740")

    result = expand_files(
        [first, second, other, other, second.absolute()], None, False, on_duplicate=report
    )
    assert list(map(str, result)) == [str(first), str(other)]
    assert sum(int(p.read_bytes()) for p in result) == 970
    assert sorted(events) == sorted(
        [(str(second), str(first)), (str(other), str(other)), (str(second.absolute()), str(first))]
    )


def test_late_import_cancel_stops_preview_before_next_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sources = [Path("未到.txt"), Path("次日.txt"), Path("末日.txt")]
    for p in sources[1:]:
        p.write_text("old")
    service = ContentReplaceService()
    observed = []
    preview = service._preview_file

    def cancel_after_first(path, *args):
        observed.append(path)
        return preview(path, *args)

    monkeypatch.setattr(service, "_preview_file", cancel_after_first)
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]
    result = service.preview_replace(sources, rules, cancel_check=lambda: bool(observed))
    assert observed == list(result) == sources[:1]
    assert result[sources[0]]["failed"]


@pytest.mark.parametrize("suffix", [".txt", ".xlsx"])
@pytest.mark.parametrize("scenario", ["unchanged", "changed", "different_previews"])
def test_rejoining_alias_keeps_every_successful_preview(tmp_path, monkeypatch, suffix, scenario):
    from file_toolbox.common.path_map import PathMap

    monkeypatch.chdir(tmp_path)
    source = Path("甲" + suffix)
    source.write_bytes(b"old")
    folder = Path("入口")
    alias = folder / ".." / source
    service = ContentReplaceService()
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]
    versions = PathMap([(source, source.stat())])
    folder.mkdir()
    if scenario != "unchanged":
        source.write_bytes(b"old changed")
    if scenario == "different_previews":
        versions[alias] = alias.stat()

    office = []

    def replace(paths, *args, source_stats):
        office.extend(paths)
        return {"success_count": len(paths), "total_replacements": len(paths), "errors": []}

    monkeypatch.setattr(service._excel_handler, "batch_replace", replace)
    result = service.execute_replace([alias, source], rules, preview_stats=versions)
    backups = [p.read_bytes() for p in service._backup_dir.iterdir()]
    if scenario == "unchanged":
        assert result == (1, 1, []) and backups == [b"old"]
        if suffix == ".txt":
            assert source.read_bytes() == b"new"
        else:
            assert office == [alias]
    else:
        assert result[:2] == (0, 0)
        assert len(result[2]) == 1 and "重新预览" in result[2][0]
        assert not office and not backups and source.read_bytes() == b"old changed"


@pytest.mark.parametrize("restore", ["end", "retry", "callback", "never"])
def test_duplicate_points_to_actual_first_after_missing_directory_returns(
    tmp_path, monkeypatch, restore
):
    monkeypatch.chdir(tmp_path)
    source = Path("甲.xlsx")
    source.write_bytes(b"740")
    folder = Path("子目录")
    first = folder / ".." / source
    resolve, stat = Path.resolve, Path.stat
    attempts = 0

    # 模拟 POSIX 对尚未存在的中间目录的处理。其余为真实路径和文件。
    def strict(path, **kwargs):
        nonlocal attempts
        if path == first:
            attempts += 1
            if attempts == 2 and restore == "retry":
                folder.mkdir()
            if not folder.exists():
                raise FileNotFoundError(path)
        return resolve(path, **kwargs)

    def as_posix(path, *args, **kwargs):
        if path == first and not folder.exists():
            raise FileNotFoundError(path)
        return stat(path, *args, **kwargs)

    def inputs():
        yield first
        yield source
        yield source.absolute()
        if restore == "end":
            folder.mkdir()
        if restore == "callback":
            yield other
            yield other

    monkeypatch.setattr(Path, "stat", as_posix)
    monkeypatch.setattr(Path, "resolve", strict)
    events = []
    other = Path("乙.xlsx")
    other.write_bytes(b"230")

    def report(path, origin):
        events.append((str(path), str(origin)))
        if path == other:
            folder.mkdir()

    result = unique_paths(inputs(), on_duplicate=report)
    if restore == "callback":
        assert list(result) == [first, other]
        assert sorted(events) == sorted(
            [
                (str(other), str(other)),
                (str(source), str(first)),
                (str(source.absolute()), str(first)),
            ]
        )
    elif restore == "never":
        assert list(result) == [first, source]
        assert events == [(str(source.absolute()), str(source))]
    else:
        assert list(result) == [first]
        assert events == [(str(source), str(first)), (str(source.absolute()), str(first))]


def test_cancel_after_a_resolved_path_goes_offline_returns_it_only_once(tmp_path, monkeypatch):
    from file_toolbox.common import file_utils

    source = tmp_path / "月报.txt"
    source.write_bytes(b"740")
    resolve = file_utils.resolved_input
    probed = []

    def sometimes_offline(path):
        probed.append(path)
        if len(probed) == 2:
            raise OSError("目录临时离线")
        return resolve(path)

    monkeypatch.setattr(file_utils, "resolved_input", sometimes_offline)
    paths = [source, source, tmp_path / "未访问.txt"]
    assert list(unique_paths(paths, lambda: len(probed) >= 2)) == [source]
    assert probed == [source, source]


@pytest.mark.parametrize("suffix", [".txt", ".xlsx"])
def test_replace_requires_coverage_and_can_retry_an_explicit_preview_failure(
    tmp_path, monkeypatch, suffix
):
    monkeypatch.chdir(tmp_path)
    original, dropped, failed = [tmp_path / (name + suffix) for name in ("甲", "乙", "丙")]
    original.write_bytes(b"old one")
    dropped.write_bytes(b"old changed")
    failed.write_bytes(b"old recovered")
    versions = {original: original.stat(), failed: None}
    service = ContentReplaceService()
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]
    office = []

    def replace(paths, *args, source_stats):
        office.extend(paths)
        return {"success_count": len(paths), "total_replacements": len(paths), "errors": []}

    monkeypatch.setattr(service._excel_handler, "batch_replace", replace)
    result = service.execute_replace([original, dropped, failed], rules, preview_stats=versions)
    assert result[:2] == (2, 2)
    assert len(result[2]) == 1 and dropped.name in result[2][0] and "重新预览" in result[2][0]
    assert dropped.read_bytes() == b"old changed"
    assert sorted(p.read_bytes() for p in service._backup_dir.iterdir()) == [
        b"old one",
        b"old recovered",
    ]
    if suffix == ".txt":
        assert original.read_bytes() == b"new one" and failed.read_bytes() == b"new recovered"
    else:
        assert office == [original, failed]


@pytest.mark.skipif(os.name != "nt", reason="Windows 8.3 短名与长名")
@pytest.mark.parametrize("lookup", ["short", "denied"])
def test_short_name_recovery_does_not_report_a_discarded_source(tmp_path, monkeypatch, lookup):
    import win32api

    monkeypatch.chdir(tmp_path)
    source = Path("VAT-March.TxT")
    alias = Path("入口") / "VAT-MA~1.TXT"
    other = Path("补件.txt")
    source.write_bytes(b"740")
    other.write_bytes(b"230")
    restored = False
    realpath, stat = os.path.realpath, Path.stat

    # 模拟目录在另一条提示时恢复，卷可能不允许查询短名。
    def resolve(path, **kwargs):
        if str(path) == str(alias):
            if restored:
                path = source
            elif kwargs.get("strict"):
                raise FileNotFoundError(alias)
        return realpath(path, **kwargs)

    def read(path, *args, **kwargs):
        return stat(source if path == alias and restored else path, *args, **kwargs)

    def short_name(path):
        if Path(path).name == source.name:
            if lookup == "denied":
                raise win32api.error(5, "GetShortPathName", "拒绝访问")
            return str(Path(path).with_name(alias.name))
        return path

    events = []

    def report(path, first):
        nonlocal restored
        events.append((str(path), str(first)))
        if path == other:
            restored = True

    monkeypatch.setattr(os.path, "realpath", resolve)
    monkeypatch.setattr(Path, "stat", read)
    monkeypatch.setattr(win32api, "GetShortPathName", short_name)
    kept = expand_files(
        [alias, source, source.absolute(), other, other], None, False, on_duplicate=report
    )
    assert kept == [alias, other]
    assert sorted(events) == sorted(
        [(str(other), str(other)), (str(source), str(alias)), (str(source.absolute()), str(alias))]
    )


@pytest.mark.parametrize("other_first", [True, False])
def test_recovered_folder_does_not_repeat_amount_alongside_another_same_name(
    tmp_path, monkeypatch, other_first
):
    monkeypatch.chdir(tmp_path)
    source = Path("月报") / "甲.xlsx"
    independent = Path("独立") / source.name
    for path, amount in ((source, b"740"), (independent, b"230")):
        path.parent.mkdir()
        path.write_bytes(amount)
    alias = Path("入口") / source.name
    restored = False
    realpath, stat = os.path.realpath, Path.stat

    # 只模拟入口联接的恢复。磁盘中确有两份独立的同名资料。
    def resolve(path, **kwargs):
        if Path(path) == alias and restored:
            path = source
        return realpath(path, **kwargs)

    def read(path, *args, **kwargs):
        return stat(source if path == alias and restored else path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", resolve)
    monkeypatch.setattr(Path, "stat", read)
    events = []

    def report(path, first):
        nonlocal restored
        events.append((str(path), str(first)))
        if path == independent:
            restored = True

    pairs = [[independent, independent], [source, source.absolute()]]
    if not other_first:
        pairs.reverse()
    result = expand_files([alias, *pairs[0], *pairs[1]], None, False, on_duplicate=report)
    assert result == [alias, independent]
    assert sum(int(p.resolve().read_bytes()) for p in result) == 970
    assert sorted(events) == sorted(
        [
            (str(independent), str(independent)),
            (str(source), str(alias)),
            (str(source.absolute()), str(alias)),
        ]
    )


def test_cancel_returns_only_first_of_just_resolved_aliases(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("Combo.txt")
    alias = Path("入口") / ".." / source
    Path("入口").mkdir()
    checks = 0
    realpath = os.path.realpath
    late_reads = []

    def resolve(path, **kwargs):
        if checks >= 5:
            late_reads.append(str(path))
        return realpath(path, **kwargs)

    def stop():
        nonlocal checks
        checks += 1
        if checks == 3:
            source.write_bytes(b"740")
        return checks >= 5

    monkeypatch.setattr(os.path, "realpath", resolve)
    assert list(unique_paths([alias, source], stop)) == [alias]
    assert checks == 5
    assert not late_reads


@pytest.mark.parametrize("restored_group", [0, 1])
def test_confirmed_duplicates_follow_final_owner_in_either_folder(
    tmp_path, monkeypatch, restored_group
):
    from file_toolbox.common.file_utils import DuplicateInputs

    monkeypatch.chdir(tmp_path)
    a, b = Path("北区/甲.xlsx"), Path("南区/甲.xlsx")
    for source, amount in ((a, b"740"), (b, b"230")):
        source.parent.mkdir()
        source.write_bytes(amount)
    alias = Path("入口/甲.xlsx")
    delivered, independent = ((a, b), (b, a))[restored_group]
    restored = False
    realpath, stat = os.path.realpath, Path.stat

    def resolve(path, **kwargs):
        return realpath(delivered if Path(path) == alias and restored else path, **kwargs)

    def read(path, *args, **kwargs):
        return stat(delivered if path == alias and restored else path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", resolve)
    monkeypatch.setattr(Path, "stat", read)
    duplicates = DuplicateInputs()

    def report(path, first):
        nonlocal restored
        duplicates.record(path, first)
        if path == independent.absolute():
            restored = True

    result = expand_files(
        [alias, a, a.absolute(), b, b.absolute()], None, False, on_duplicate=report
    )

    assert result == [alias, independent]
    assert sum(int(p.resolve().read_bytes()) for p in result) == 970
    assert sorted((str(p), str(first)) for p, first in duplicates) == sorted(
        [
            (str(independent.absolute()), str(independent)),
            (str(delivered), str(alias)),
            (str(delivered.absolute()), str(alias)),
        ]
    )


def test_cancel_while_strict_resolution_fails_does_not_retry_realpath(tmp_path, monkeypatch):
    from file_toolbox.common import file_utils

    late = []
    original = os.path.realpath
    stopped = False
    path = tmp_path / "离线.xlsx"

    def resolve(source):
        nonlocal stopped
        stopped = True
        raise OSError("请求未完成时取消")

    def report(source, *args, **kwargs):
        if stopped:
            late.append(source)
        return original(source, *args, **kwargs)

    monkeypatch.setattr(file_utils, "resolved_input", resolve)
    monkeypatch.setattr(os.path, "realpath", report)
    assert list(unique_paths([path, tmp_path / "未访问.xlsx"], lambda: stopped)) == [path]
    assert stopped and late == []


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("failed_visit", [1, 2])
def test_cancel_does_not_reintroduce_a_known_alias_with_a_failed_lookup(
    tmp_path, monkeypatch, prefix, failed_visit
):
    from file_toolbox.common import file_utils

    monkeypatch.chdir(tmp_path)
    Path("交接").mkdir()
    source = Path("甲.txt")
    source.write_bytes(b"740")
    alias = Path("交接") / ".." / source
    resolve = file_utils.resolved_input
    misses = [Path("缺件.txt")] if prefix else []
    visits = []

    def offline(path):
        visits.append(path)
        if visits.count(alias) == failed_visit:
            raise OSError("取消时目录已离线")
        return resolve(path)

    monkeypatch.setattr(file_utils, "resolved_input", offline)
    paths = [*misses, source, alias, alias, Path("下一份.txt")]
    assert list(unique_paths(paths, lambda: visits.count(alias) == 2)) == [*misses, source]
    assert visits == paths[:-1]


def test_cancel_rename_in_lstat_avoids_another_probe(tmp_path, monkeypatch):
    first = tmp_path / "甲.txt"
    first.write_bytes(b"0001")
    stat = Path.stat
    resolve = Path.resolve
    cancelled = False
    later = []

    def stop(path, **kwargs):
        nonlocal cancelled
        result = stat(path, **kwargs)
        if path == first and not kwargs.get("follow_symlinks", True):
            cancelled = True
        return result

    def observe(path, **kwargs):
        if cancelled:
            later.append(path)
        return resolve(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stop)
    monkeypatch.setattr(Path, "resolve", observe)
    list(unique_paths([first, tmp_path / "乙.txt"], lambda: cancelled, follow_file_links=False))
    assert cancelled and later == []


def test_cancel_during_unresolved_comparison_does_not_stat_the_other_path(tmp_path, monkeypatch):
    from file_toolbox.common import file_utils

    actual = tmp_path / "样本.txt"
    actual.write_bytes(b"0001")
    first, second = tmp_path / "月报.txt", tmp_path / "入口.txt"
    stat = Path.stat
    visited = []

    def unavailable(path):
        raise OSError("离线")

    def stop(path, **kwargs):
        if path not in (first, second):
            return stat(path, **kwargs)
        visited.append(path)
        return stat(actual, **kwargs)

    # 仅非严格解析提示可能是同一件。比对第一条时取消，不能再访问第二条。
    monkeypatch.setattr(file_utils, "resolved_input", unavailable)
    realpath = os.path.realpath
    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda path, **kw: str(actual) if path in (first, second) else realpath(path, **kw),
    )
    monkeypatch.setattr(Path, "stat", stop)
    list(unique_paths([first, second], lambda: bool(visited)))
    assert visited == [first]


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("online_visit", [1, 2])
@pytest.mark.parametrize("detached", [False, True])
def test_known_alias_going_offline_still_points_to_the_original_selection(
    tmp_path, monkeypatch, prefix, online_visit, detached
):
    from file_toolbox.common import file_utils

    monkeypatch.chdir(tmp_path)
    Path("交接").mkdir()
    source = Path("甲.txt")
    source.write_bytes(b"740")
    alias = Path("离线入口") / source if detached else Path("交接") / ".." / source
    resolve = file_utils.resolved_input
    misses = [Path("缺件.txt")] if prefix else []
    visits = []
    duplicates = file_utils.DuplicateInputs()
    missing = set()

    def offline(path):
        visits.append(path)
        if path == alias:
            if visits.count(alias) != online_visit:
                raise OSError("入口断开")
            # 模拟联接短暂恢复，下一次读取时实际目录又已不在。
            return resolve(source if detached else path)
        return resolve(path)

    monkeypatch.setattr(file_utils, "resolved_input", offline)
    paths = [*misses, source, alias, alias]
    assert list(unique_paths(paths, on_duplicate=duplicates.record, unresolved=missing)) == [
        *misses,
        source,
    ]
    assert list(duplicates) == [(alias, source)] * 2
    assert missing == set(map(str, misses))


@pytest.mark.parametrize("feedback", [False, True])
@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_feedback_keeps_the_readable_first_amount_when_only_one_spelling_resolves(
    tmp_path, monkeypatch, feedback, prefix, reverse
):
    from file_toolbox.common import file_utils

    monkeypatch.chdir(tmp_path)
    Path("交接").mkdir()
    source = Path("甲.xlsx")
    alias = Path("交接") / ".." / source
    other = Path("乙.xlsx")
    source.write_bytes(b"740")
    other.write_bytes(b"230")
    resolve = file_utils.resolved_input

    def fail_first_spelling(path):
        if str(path) == str(alias):
            raise PermissionError("无法规范化首次选择的拼写")
        return resolve(path)

    monkeypatch.setattr(file_utils, "resolved_input", fail_first_spelling)
    missing = [Path("待收.xlsx")] if prefix else []
    first, second = (source, alias) if reverse else (alias, source)
    duplicates = file_utils.DuplicateInputs()
    unresolved = set()
    paths = expand_files(
        [*missing, first, second, other],
        None,
        False,
        on_duplicate=duplicates.record if feedback else None,
        unresolved=unresolved,
    )
    assert list(map(str, paths)) == list(map(str, [*missing, first, other]))
    assert unresolved == set(map(str, missing))
    assert sum(int(p.read_bytes()) for p in paths if str(p) not in unresolved) == 970
    assert list(duplicates) == ([(second, first)] if feedback else [])


@pytest.mark.skipif(os.name != "nt", reason="Windows 实际目录项拼写")
@pytest.mark.parametrize("reverse", [False, True])
def test_invalid_directory_alias_uses_a_single_number(tmp_path, monkeypatch, reverse):
    from typer.testing import CliRunner

    from file_toolbox.cli.main import app
    from file_toolbox.common.history import JsonHistoryStore
    from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy

    monkeypatch.chdir(tmp_path)
    folder = Path("附件目录.TxT")
    folder.mkdir()
    (folder / "记录.txt").write_bytes(b"original")
    actual = Path("有效件.txt")
    actual.write_bytes(b"740")
    aliases = [folder, Path("附件目录.TXT")]
    if reverse:
        aliases.reverse()
    args = ["rename", *map(str, aliases), str(actual), "--op", "add_number:digits=3"]
    runner = CliRunner()
    with use_data_root_policy(GuiDataRootPolicy(tmp_path / "history")):
        preview = runner.invoke(app, args)
        assert preview.exit_code == 0 and actual.read_bytes() == b"740"
        assert "就绪 1, 冲突 0, 错误 1" in preview.output
        assert str(aliases[0]) in preview.output and str(aliases[1]) not in preview.output
        result = runner.invoke(app, [*args, "--yes"])
        assert result.exit_code == 1 and "已重命名 1 个文件" in result.output
        assert Path("有效件[002].txt").read_bytes() == b"740" and not actual.exists()
        assert (folder / "记录.txt").read_bytes() == b"original"
        (record,) = JsonHistoryStore().get_records("rename")
        assert list(record["data"]["rename_map"].values()) == [
            str(Path("有效件[002].txt").absolute())
        ]


@pytest.mark.parametrize("kind", ["missing", "parent", "link", "cancel"])
def test_denied_resolution_needs_an_accessible_regular_entry(tmp_path, monkeypatch, kind):
    import stat
    from types import SimpleNamespace

    from file_toolbox.common import file_utils

    source = tmp_path / "待收.xml"
    if kind != "missing":
        source.write_bytes(b"740")
    stopped = False
    probes = []
    query = Path.stat
    resolve = Path.resolve

    def denied(path):
        nonlocal stopped
        stopped = kind == "cancel"
        raise PermissionError("无法规范化此路径")

    def read(path, **kwargs):
        if stopped:
            probes.append(path)
        if path == source and kind == "link" and not kwargs.get("follow_symlinks", True):
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        return query(path, **kwargs)

    def resolve_parent(path, **kwargs):
        if stopped:
            probes.append(path)
        if path == tmp_path and kind == "parent":
            raise PermissionError("无法规范化父目录")
        return resolve(path, **kwargs)

    monkeypatch.setattr(file_utils, "resolved_input", denied)
    monkeypatch.setattr(Path, "stat", read)
    monkeypatch.setattr(Path, "resolve", resolve_parent)
    unavailable = set()
    assert list(unique_paths([source], lambda: stopped, unresolved=unavailable)) == [source]
    assert unavailable == {str(source)} and not probes


@pytest.mark.skipif(os.name != "nt", reason="Windows 大小写别名")
@pytest.mark.parametrize("move_parent", [False, True])
@pytest.mark.parametrize("alias", ["same", "relative", "alternate"])
def test_replace_after_case_only_rename_is_one_operation(tmp_path, monkeypatch, alias, move_parent):
    from unittest.mock import Mock

    monkeypatch.chdir(tmp_path)
    folder = Path("Team")
    folder.mkdir()
    source = folder / "Combo.txt"
    source.write_bytes(b"old")
    renamed = source.with_name("COMBO.txt")
    second = {"same": source.absolute(), "relative": folder / ".." / source, "alternate": renamed}
    history = Mock()
    svc = ContentReplaceService(history)
    calls = 0
    progress = []

    def change_case():
        nonlocal calls
        calls += 1
        if calls == 2:
            if move_parent:
                folder.rename("TEAM")
            else:
                source.rename(renamed)
        return False

    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    result = svc.execute_replace(
        [source, second[alias]],
        rules,
        cancel_check=change_case,
        progress_callback=lambda *n: progress.append(n),
    )
    assert result == (1, 1, [])
    assert source.read_bytes() == b"old-new"
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old"]
    assert progress == [(1, 1)]
    assert history.add_record.call_args.args[1]["files"] == [str(source)]


@pytest.mark.parametrize("when", ["selected", "prepared", "backup", "progress"])
@pytest.mark.parametrize("suffix", [".txt", ".xlsx"])
def test_replace_does_not_inherit_a_new_arrival(tmp_path, monkeypatch, when, suffix):
    from unittest.mock import Mock

    monkeypatch.chdir(tmp_path)
    first = tmp_path / "甲.txt"
    second = tmp_path / ("乙" + suffix)
    original = tmp_path / "转交"
    first.write_bytes(b"old A")
    second.write_bytes(b"old B")
    history = Mock()
    svc = ContentReplaceService(history)
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    backup = svc._create_backup
    steps = []
    calls = 0

    def advance(point):
        if point == when:
            second.rename(original)
            second.write_bytes(b"old C")

    def selected():
        nonlocal calls
        calls += 1
        if calls == 3:
            advance("selected")
        return False

    def progress(done, total):
        steps.append((done, total))
        if done == 1:
            advance("progress")

    def save(path):
        result = backup(path)
        if path == first:
            advance("backup")
        return result

    office = Mock(return_value={"success_count": 1, "total_replacements": 1, "errors": []})
    monkeypatch.setattr(svc, "_create_backup", save)
    monkeypatch.setattr(svc._excel_handler, "batch_replace", office)
    files = [first, second]
    result = svc.execute_replace(
        files,
        rules,
        cancel_check=selected,
        progress_callback=progress,
        on_prepared=lambda _: advance("prepared"),
    )
    assert result[:2] == (1, 1)
    assert len(result[2]) == 1 and "变化" in result[2][0] and str(second) in result[2][0]
    assert first.read_bytes() == b"old-new A"
    assert original.read_bytes() == b"old B"
    assert second.read_bytes() == b"old C"
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old A"]
    assert steps == [(1, 2), (2, 2)]
    assert history.add_record.call_args.args[1]["files"] == list(map(str, files))
    office.assert_not_called()


@pytest.mark.parametrize("previewed", [True, False])
def test_earlier_missing_input_must_not_delay_replace_version(tmp_path, monkeypatch, previewed):
    monkeypatch.chdir(tmp_path)
    missing, source, other = Path("缺件.txt"), Path("乙.txt"), Path("甲.txt")
    source.write_bytes(b"old B")
    other.write_bytes(b"old A")
    inputs = [missing, source, other]
    versions = {p: p.stat() if p.exists() else None for p in inputs} if previewed else None
    calls = 0
    steps = []

    def deliver():
        nonlocal calls
        calls += 1
        if calls == len(inputs):
            source.rename("转交.txt")
            source.write_bytes(b"old C")
        return False

    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    svc = ContentReplaceService()
    result = svc.execute_replace(
        inputs,
        rules,
        cancel_check=deliver,
        preview_stats=versions,
        progress_callback=lambda *n: steps.append(n),
    )
    assert result[:2] == (1, 1)
    assert len(result[2]) == 2
    assert any("乙.txt" in error and "变化" in error for error in result[2])
    assert steps == [(1, 3), (2, 3), (3, 3)]
    assert not missing.exists()
    assert Path("转交.txt").read_bytes() == b"old B"
    assert source.read_bytes() == b"old C"
    assert other.read_bytes() == b"old-new A"
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"old A"]


@pytest.mark.parametrize("when", ["scan", "backup"])
@pytest.mark.parametrize("previewed", [True, False])
def test_replace_redirected_entry_never_writes_either_directory(
    tmp_path, monkeypatch, when, previewed
):
    from test_document_batch_scan import _directory_link

    monkeypatch.chdir(tmp_path)
    first, other = _pair(tmp_path, ".txt")
    first.write_bytes(b"old A")
    other.write_bytes(b"old B")
    entry, next_entry = Path("入口"), Path("新入口")
    _directory_link(entry, first.parent)
    _directory_link(next_entry, other.parent)
    selected = entry / first.name
    stats = {selected: selected.stat()} if previewed else None
    svc = ContentReplaceService()
    backup = svc._create_backup
    calls = 0
    steps = []

    def redirect():
        entry.rename("旧入口")
        next_entry.rename(entry)
        assert selected.read_bytes() == b"old B"

    def before_next():
        nonlocal calls
        calls += 1
        if calls == 2 and when == "scan":
            redirect()
        return False

    def save(path):
        result = backup(path)
        if when == "backup":
            redirect()
        return result

    monkeypatch.setattr(svc, "_create_backup", save)
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    result = svc.execute_replace(
        [selected, selected.absolute()],
        rules,
        cancel_check=before_next,
        preview_stats=stats,
        progress_callback=lambda *n: steps.append(n),
    )
    assert result[:2] == (0, 0)
    assert len(result[2]) == 1 and "变化" in result[2][0]
    assert first.read_bytes() == b"old A" and other.read_bytes() == b"old B"
    assert steps == [(1, 1)]
    copied = [p.read_bytes() for p in svc._backup_dir.iterdir()]
    assert copied == ([b"old A"] if when == "backup" else [])


@pytest.mark.parametrize("when", ["select", "retry", "prepare"])
@pytest.mark.parametrize("known", [False, True])
def test_replace_cancelled_while_resolving_never_queries_version(
    tmp_path, monkeypatch, when, known
):
    from unittest.mock import Mock

    from file_toolbox.common import file_utils
    from file_toolbox.core.batch_replace import service

    monkeypatch.chdir(tmp_path)
    path = Path("甲.txt")
    path.write_bytes(b"old")
    svc = ContentReplaceService(Mock())
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]
    resolve, stat = file_utils.resolved_input, Path.stat
    calls = 0
    cancelled = False
    after = []

    def resolving(item):
        nonlocal calls, cancelled
        calls += 1
        if calls < {"select": 1, "retry": 2, "prepare": 3}[when]:
            raise FileNotFoundError
        result = resolve(item)
        cancelled = True
        return result

    def observe(item, *args, **kwargs):
        if cancelled and item.name == path.name:
            after.append(item)
        return stat(item, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_utils, "resolved_input", resolving)
        patch.setattr(service, "resolved_input", resolving)
        patch.setattr(Path, "stat", observe)
        result = svc.execute_replace(
            [path],
            rules,
            cancel_check=lambda: cancelled,
            preview_stats={path: None} if known else None,
        )
    assert cancelled and result == (0, 0, [])
    assert not after and not list(svc._backup_dir.iterdir())
    assert path.read_bytes() == b"old"


@pytest.mark.skipif(os.name != "nt", reason="Windows 联接、上层引用及扩展前缀")
@pytest.mark.parametrize("spelling", ["case", "extended", "parent"])
@pytest.mark.parametrize("stable", ["none", "first", "other", "other_first"])
def test_replace_preview_and_execution_follow_first_entry_after_redirection(
    tmp_path, monkeypatch, spelling, stable
):
    from unittest.mock import Mock

    from test_document_batch_scan import _directory_link

    from file_toolbox.common import file_utils

    monkeypatch.chdir(tmp_path)
    first = Path("一月/甲.txt")
    other = Path("二月/甲.txt")
    first.parent.mkdir()
    other.parent.mkdir()
    first.write_bytes(b"old A")
    other.write_bytes(b"old B old")
    entry, bridge = Path("入口"), Path("另一入口")
    _directory_link(entry, first.parent.absolute())
    _directory_link(bridge, other.parent.absolute())
    selected = entry / first.name
    again = {
        "case": selected.with_suffix(".TXT"),
        "extended": Path("\\\\?\\" + str(selected.absolute())),
        "parent": first.parent / ".." / selected,
    }[spelling]
    files = [selected, again]
    expected = [selected]
    if stable == "first":
        files.insert(0, first)
        expected = [first]
    elif stable == "other":
        files.append(other)
        expected.append(other)
    elif stable == "other_first":
        files.insert(0, other)
        expected.insert(0, other)

    resolve = file_utils.resolved_input

    def redirect(path):
        key = resolve(path)
        if str(path) == str(selected):
            entry.rename("原入口")
            bridge.rename(entry)
        return key

    monkeypatch.setattr(file_utils, "resolved_input", redirect)
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    history = Mock()
    svc = ContentReplaceService(history)
    count = {"none": 0, "first": 1, "other": 2, "other_first": 2}[stable]
    preview = svc.preview_replace(files, rules)
    assert list(map(str, preview)) == list(map(str, expected))
    assert sum(row["match_count"] for row in preview.values()) == count
    assert [p for p, row in preview.items() if row["failed"]] == (
        [] if stable == "first" else [selected]
    )
    assert not list(svc._backup_dir.iterdir())
    assert first.read_bytes() == b"old A" and other.read_bytes() == b"old B old"
    entry.rename(bridge)
    Path("原入口").rename(entry)
    steps = []
    result = svc.execute_replace(files, rules, progress_callback=lambda *n: steps.append(n))
    assert result[:2] == (int(count > 0), count)
    assert len(result[2]) == int(stable != "first")
    assert first.read_bytes() == (b"old-new A" if count == 1 else b"old A")
    assert other.read_bytes() == (b"old-new B old-new" if count == 2 else b"old B old")
    assert history.add_record.call_args.args[1]["files"] == list(map(str, expected))
    assert steps == [(n + 1, len(expected)) for n in range(len(expected))]
    backups = [p.read_bytes() for p in svc._backup_dir.iterdir()]
    assert backups == {0: [], 1: [b"old A"], 2: [b"old B old"]}[count]


@pytest.mark.parametrize("when", ["lookup", "resolved", "confirmed"])
@pytest.mark.parametrize("stable", ["same", "other", "independent"])
def test_confirmed_replace_does_not_give_a_failed_row_the_new_target(
    tmp_path, monkeypatch, when, stable
):
    from unittest.mock import Mock

    from test_document_batch_scan import _directory_link

    from file_toolbox.common import file_utils
    from file_toolbox.common.path_map import PathMap

    monkeypatch.chdir(tmp_path)
    first = Path("一月/甲.txt")
    other = Path("二月/甲.txt")
    independent = Path("丙.txt")
    first.parent.mkdir()
    other.parent.mkdir()
    first.write_bytes(b"old A")
    other.write_bytes(b"old B old")
    independent.write_bytes(b"old C")
    entry, bridge = Path("入口"), Path("下一期")
    _directory_link(entry, first.parent.absolute())
    _directory_link(bridge, other.parent.absolute())
    selected = entry / first.name
    files = [selected]
    if stable == "same":
        files.extend([selected.with_suffix(".TXT"), first])
    files.append(other if stable == "other" else independent)
    resolve = file_utils.resolved_input

    def switch():
        entry.rename("原入口")
        bridge.rename(entry)

    def redirect(path):
        if str(path) != str(selected) or not bridge.exists():
            return resolve(path)
        if when == "lookup":
            switch()
        key = resolve(path)
        if when == "resolved":
            switch()
        return key

    history = Mock()
    svc = ContentReplaceService(history)
    rules = [{"type": "simple_replace", "params": {"find": "old", "replace": "old-new"}}]
    with monkeypatch.context() as patch:
        patch.setattr(file_utils, "resolved_input", redirect)
        preview = svc.preview_replace(files, rules)
    if when == "confirmed":
        switch()

    assert list(map(str, preview)) == [str(selected), str(files[-1])]
    assert preview[selected]["failed"] == (when != "confirmed")
    assert preview[selected]["match_count"] == int(when == "confirmed")
    assert not list(svc._backup_dir.iterdir())
    versions = PathMap((path, row.get("source_stat")) for path, row in preview.items())
    steps = []
    result = svc.execute_replace(
        list(preview), rules, preview_stats=versions, progress_callback=lambda *n: steps.append(n)
    )
    assert result[:2] == (1, 2 if stable == "other" else 1)
    assert len(result[2]) == 1 and "变化" in result[2][0] and str(selected) in result[2][0]
    assert steps == [(1, 2), (2, 2)]
    assert history.add_record.call_args.args[1]["files"] == list(map(str, preview))
    assert first.read_bytes() == b"old A"
    assert other.read_bytes() == (b"old-new B old-new" if stable == "other" else b"old B old")
    assert independent.read_bytes() == (b"old C" if stable == "other" else b"old-new C")
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [
        b"old B old" if stable == "other" else b"old C"
    ]
