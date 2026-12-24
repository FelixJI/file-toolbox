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

    monkeypatch.setattr(Path, "resolve", unavailable)
    kept = unique_paths([first, first, second, tmp_path / "未访问.txt"], lambda: len(visited) == 3)
    assert list(map(str, kept)) == [str(first), str(second)]
    assert visited == list(map(str, (first, first, second)))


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
