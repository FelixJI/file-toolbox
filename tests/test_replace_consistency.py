"""以实际文本和文件验证预览、备份、替换结果的对应关系。"""

from pathlib import Path

import pytest

from file_toolbox.core.batch_replace import ContentReplaceService


def _simple(find, replacement):
    return {"type": "simple_replace", "params": {"find": find, "replace": replacement}}


def _regex(pattern, replacement):
    return {"type": "regex_replace", "params": {"pattern": pattern, "replace": replacement}}


@pytest.mark.parametrize(
    "text, rules, expected, count",
    [
        ("甲方", [_simple("甲", "乙"), _simple("乙", "丙")], "丙方", 2),
        ("甲方", [_simple("甲", "乙"), _simple("甲", "丙")], "乙方", 1),
        ("v12", [_regex(r"v(\d+)", r"第\1版"), _simple("版", "期")], "第12期", 2),
        ("a\u200bbc", [_simple("abc", "def")], "a\u200bbc", 0),
        ("İstanbul", [_simple("istanbul", r"\1")], r"\1", 1),
        ("abc abc", [_simple("ABC", "xy"), _simple("XY", "甲")], "甲 甲", 4),
        ("ABC-ABC", [_simple("abc", r"\1")], r"\1-\1", 2),
        ("Aaa", [_simple("aa", "X")], "Xa", 1),
        ("KKk", [_simple("k", "甲")], "甲甲甲", 3),
        ("表2026·表2026", [_simple("表2026", "文档")], "文档·文档", 2),
        ("aa", [_regex("a", ""), _regex("^$", "空白")], "空白", 3),
    ],
)
def test_plain_text_preview_matches_sequential_writes(
    tmp_path, monkeypatch, text, rules, expected, count
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "说明.md"
    path.write_text(text, encoding="utf-8")
    svc = ContentReplaceService()
    preview = svc.preview_replace([path], rules)[path]
    assert path.read_text(encoding="utf-8") == text
    assert preview["match_count"] == count
    assert svc.execute_replace([path], rules, keep_backup=False) == (int(count > 0), count, [])
    assert path.read_text(encoding="utf-8") == expected


def test_invalid_group_reference_rejected_before_any_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "内容.txt"
    path.write_text("甲方", encoding="utf-8")
    svc = ContentReplaceService()
    rules = [_simple("甲", "乙"), _regex("(乙)", r"\2")]
    success, count, errors = svc.execute_replace([path], rules, keep_backup=False)
    assert path.read_text(encoding="utf-8") == "甲方"
    assert (success, count) == (0, 0)
    assert errors and "2" in errors[0] and "替换" in errors[0]


def test_duplicate_paths_are_treated_as_one_preview_write_and_backup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path("一份.txt")
    path.write_text("a", encoding="utf-8")
    svc = ContentReplaceService()
    paths = [path, path, path.absolute()]
    rules = [_simple("a", "aa")]
    assert list(svc.preview_replace(paths, rules)) == [path]
    progress = []
    assert svc.execute_replace(paths, rules, progress_callback=lambda *n: progress.append(n)) == (
        1,
        1,
        [],
    )
    assert path.read_text(encoding="utf-8") == "aa"
    assert progress == [(1, 1)]
    assert [p.read_bytes() for p in svc._backup_dir.iterdir()] == [b"a"]


def test_no_match_skips_backup_and_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("不变.txt")
    source.write_bytes(b"untouched")
    svc = ContentReplaceService()
    assert svc.execute_replace([source], [_simple("other", "new")]) == (0, 0, [])
    assert not list(svc._backup_dir.iterdir())
    assert source.read_bytes() == b"untouched"


def test_text_write_error_does_not_truncate_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("原始.txt")
    source.write_bytes(b"old")
    before = set(tmp_path.iterdir())
    svc = ContentReplaceService()

    def partial_write(path, data):
        with path.open("wb") as stream:
            stream.write(data[:1])
            raise OSError("磁盘空间不足")

    monkeypatch.setattr(Path, "write_bytes", partial_write)
    successes, count, errors = svc.execute_replace(
        [source], [_simple("old", "new")], keep_backup=False
    )
    assert source.read_bytes() == b"old"
    assert (successes, count) == (0, 0) and "磁盘空间不足" in errors[0]
    assert set(tmp_path.iterdir()) - before <= {tmp_path / ".file_toolbox"}


def test_concurrent_save_while_replacing_does_not_overwrite_newer_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("外部修改.txt")
    source.write_bytes(b"old")
    svc = ContentReplaceService()
    apply = svc._text_handler._apply_rules

    def save_elsewhere(original, rules):
        source.write_bytes(b"another writer")
        return apply(original, rules)

    monkeypatch.setattr(svc._text_handler, "_apply_rules", save_elsewhere)
    success, count, errors = svc.execute_replace(
        [source], [_simple("old", "new")], keep_backup=False
    )
    assert source.read_bytes() == b"another writer"
    assert not success and not count and "变化" in errors[0]
    assert not list(tmp_path.glob(".ft-*"))


def test_cancel_during_text_backup_never_publishes_or_reports_completion(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("取消.txt")
    source.write_bytes(b"old")
    svc = ContentReplaceService()
    backed, progress = [], []
    monkeypatch.setattr(svc, "_create_backup", lambda path: backed.append(path))
    result = svc.execute_replace(
        [source],
        [_simple("old", "new")],
        cancel_check=lambda: bool(backed),
        progress_callback=lambda *n: progress.append(n),
    )
    assert source.read_bytes() == b"old"
    assert result == (0, 0, []) and backed and not progress
    assert not list(tmp_path.glob(".ft-*"))


@pytest.mark.parametrize(
    "encoding", ["utf-8-sig", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"]
)
def test_replace_keeps_unicode_signature_and_byte_order(tmp_path, monkeypatch, encoding):
    monkeypatch.chdir(tmp_path)
    source = Path("编码.md")
    prefix = "" if encoding == "utf-8-sig" else "\ufeff"
    source.write_bytes((prefix + "甲\r\n乙\n").encode(encoding))
    rules = [_simple("甲", "丙")]
    svc = ContentReplaceService()
    assert svc.preview_replace([source], rules)[source]["match_count"] == 1
    assert svc.execute_replace([source], rules, keep_backup=False) == (1, 1, [])
    assert source.read_bytes() == (prefix + "丙\r\n乙\n").encode(encoding)


def test_preflight_cancel_does_not_open_remaining_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    files = [Path(f"{n}.txt") for n in range(20)]
    inspected = []
    svc = ContentReplaceService()
    monkeypatch.setattr(svc, "is_file_locked", lambda p: (inspected.append(p) or False, ""))
    result = svc.execute_replace(
        files, [_simple("a", "b")], cancel_check=lambda: len(inspected) == 2
    )
    assert result == (0, 0, []) and inspected == files[:2]


def test_unreadable_size_does_not_mask_file_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("占用.txt")
    source.write_bytes(b"test")
    svc = ContentReplaceService()
    monkeypatch.setattr(svc, "is_file_locked", lambda path: (True, "正在使用"))
    original = Path.stat

    def locked(path, *args, **kwargs):
        if path == source:
            raise PermissionError("无法读取属性")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", locked)
    info = svc.preview_replace([source], [_simple("test", "ok")])[source]
    assert info["failed"] and "正在使用" in info["status"] and info["file_size"] == "未知"


def test_cannot_split_hard_links_and_no_backup_is_created(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source, alias = Path("原文.txt"), Path("同一份.md")
    source.write_bytes(b"old")
    alias.hardlink_to(source)
    svc = ContentReplaceService()
    rules = [_simple("old", "new")]
    info = svc.preview_replace([source], rules)[source]
    assert info["failed"] and "硬链接" in info["status"]
    success, matches, errors = svc.execute_replace([source], rules)
    assert (success, matches) == (0, 0) and "硬链接" in errors[0]
    assert not list(svc._backup_dir.iterdir())
    assert source.samefile(alias) and alias.read_bytes() == b"old"


def test_hard_link_created_during_backup_keeps_both_files_intact(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source, alias = Path("原文.txt"), Path("新链接.txt")
    source.write_bytes(b"old")
    svc = ContentReplaceService()
    monkeypatch.setattr(svc, "_create_backup", lambda path: alias.hardlink_to(path))
    success, count, errors = svc.execute_replace([source], [_simple("old", "new")])
    assert not success and not count and "变化" in errors[0]
    assert alias.samefile(source) and source.read_bytes() == b"old"
    assert not list(tmp_path.glob(".ft-*"))


def test_unencodable_replacement_preserves_legacy_document(tmp_path, monkeypatch):
    import chardet

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(chardet, "detect", lambda _: {"encoding": "cp1252", "confidence": 0.99})
    source = Path("说明.txt")
    original = "café".encode("cp1252")
    source.write_bytes(original)
    svc = ContentReplaceService()
    rules = [_simple("café", "茶")]
    row = svc.preview_replace([source], rules)[source]
    assert row["failed"] and "cp1252" in row["status"]
    success, count, errors = svc.execute_replace([source], rules)
    assert not success and not count and "cp1252" in errors[0] and "UTF-8" in errors[0]
    assert source.read_bytes() == original and not list(svc._backup_dir.iterdir())


def test_backup_error_preserves_source_and_other_files_continue(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source, other = tmp_path / "预算.txt", tmp_path / "清单.md"
    for path in (source, other):
        path.write_bytes(b"old")
    svc = ContentReplaceService()
    backup = svc._create_backup

    def protect(path):
        if path == source:
            raise PermissionError("无目录权限")
        return backup(path)

    monkeypatch.setattr(svc, "_create_backup", protect)
    n, count, errors = svc.execute_replace([source, other], [_simple("old", "new")])
    assert (n, count) == (1, 1) and "预算.txt" in errors[0] and "备份失败" in errors[0]
    assert source.read_bytes() == b"old" and other.read_bytes() == b"new"
    assert not list(tmp_path.glob(".ft-*"))


def test_immediate_cancellation_does_not_create_empty_history(tmp_path, monkeypatch):
    from file_toolbox.common.history import JsonHistoryStore

    monkeypatch.chdir(tmp_path)
    history = JsonHistoryStore()
    svc = ContentReplaceService(history_store=history)
    source = Path("取消.txt")
    source.write_bytes(b"old")
    result = svc.execute_replace([source], [_simple("old", "new")], cancel_check=lambda: True)
    assert result == (0, 0, []) and not history.get_records("replace")
    assert source.read_bytes() == b"old"


def test_changed_path_cannot_back_up_a_different_file_and_commit_the_first(tmp_path, monkeypatch):
    first, second = tmp_path / "初始", tmp_path / "切换"
    for folder in (first, second):
        folder.mkdir()
    name = Path("报告.txt")
    (first / name).write_bytes(b"old")
    (second / name).write_bytes(b"other document")
    monkeypatch.chdir(first)
    svc = ContentReplaceService()
    original = svc._text_handler._apply_rules

    def change_base(content, rules):
        monkeypatch.chdir(second)
        return original(content, rules)

    monkeypatch.setattr(svc._text_handler, "_apply_rules", change_base)
    count, replacements, errors = svc.execute_replace([name], [_simple("old", "new")])
    assert not count and not replacements and "路径" in errors[0]
    assert (first / name).read_bytes() == b"old"
    assert (second / name).read_bytes() == b"other document"
    assert [path.read_bytes() for path in svc._backup_dir.iterdir()] == [b"old"]
    assert not list(first.glob(".ft-*"))


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize(
    "rules",
    [
        [_simple("a", "b"), _simple("b", "a")],
        [_simple("a", "a")],
        [_regex("(a)", r"\1")],
    ],
)
def test_matches_without_net_changes_are_not_writes(tmp_path, monkeypatch, linked, rules):
    monkeypatch.chdir(tmp_path)
    source = Path("保持原样.txt")
    source.write_bytes(b"a")
    if linked:
        Path("另一份.txt").hardlink_to(source)
    svc = ContentReplaceService()
    row = svc.preview_replace([source], rules)[source]
    assert row["match_count"] == len(rules) and not row["failed"] and row["unchanged"]
    assert svc.execute_replace([source], rules) == (0, 0, [])
    assert source.read_bytes() == b"a" and not list(svc._backup_dir.iterdir())


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_ambiguous_nul_bytes_without_bom_are_not_rewritten(tmp_path, monkeypatch, encoding):
    monkeypatch.chdir(tmp_path)
    source = Path("无签名.txt")
    original = "ab".encode(encoding)
    source.write_bytes(original)
    svc = ContentReplaceService()
    rules = [_simple("a", "aa")]
    row = svc.preview_replace([source], rules)[source]
    assert row["failed"] and "BOM" in row["status"]
    n, count, errors = svc.execute_replace([source], rules)
    assert not n and not count and "BOM" in errors[0]
    assert source.read_bytes() == original and not list(svc._backup_dir.iterdir())
