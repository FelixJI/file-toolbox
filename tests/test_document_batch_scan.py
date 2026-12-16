"""文档扫描契约：只使用临时目录、字节占位和模拟文件系统错误。"""

import errno
import hashlib
import os
import re
import stat
import subprocess
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter
from reportlab.pdfgen.canvas import Canvas

from file_toolbox.core.document_batch import (
    NamingRule,
    NamingRules,
    RootMap,
    ScanCancelled,
    ScanSummary,
    ScanTally,
    SourceRef,
    group_by_content,
    iter_scan,
    scanner,
)


def _put(path, data=b"abc"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _directory_link(link, target):
    if os.name == "nt":
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert link.is_junction()
    else:
        link.symlink_to(target, target_is_directory=True)


def test_relative_parent_directory_keeps_normal_cli_usage(tmp_path, monkeypatch):
    document = _put(tmp_path / "输入" / "协议.pdf")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    roots = RootMap({"r": Path("../输入")})
    (record,) = iter_scan(roots)
    assert record.status == "ok" and roots.path_for(record.source).samefile(document)
    (skipped,) = iter_scan(roots, exclude=[Path("../输入/协议.pdf")])
    assert skipped.issue.code == "excluded"


@pytest.mark.skipif(os.name != "posix", reason="POSIX 在解释 .. 前解析符号链接")
def test_posix_parent_after_symlink_uses_actual_directory_for_root_and_exclude(tmp_path):
    lexical = _put(tmp_path / "work" / "docs" / "lexical.pdf", b"wrong root")
    actual = _put(tmp_path / "archive" / "docs" / "actual.pdf", b"actual root")
    excluded = _put(actual.parent / "output" / "old.pdf", b"old output")
    link = lexical.parent.parent / "link"
    target = actual.parent.parent / "sub"
    target.mkdir()
    _directory_link(link, target)
    requested = link / ".." / "docs"

    roots = RootMap({"r": requested})
    records = list(iter_scan(roots, exclude=[requested / "output"]))
    assert [(r.source.relative_path, r.status) for r in records] == [
        ("actual.pdf", "ok"),
        ("output", "skipped"),
    ]
    assert roots.path_for(records[0].source).samefile(actual)
    assert records[0].sha256 == hashlib.sha256(b"actual root").hexdigest()
    assert records[1].issue.code == "excluded"
    assert excluded.is_file() and lexical.is_file()

    # 解析到最后一个 ..，但不能把末级的根链接解引用为可扫描目录。
    subdir = actual.parent / "subdir"
    subdir.mkdir()
    _directory_link(actual.parent / "leaf", lexical.parent)
    (linked_root,) = iter_scan(RootMap({"r": requested / "subdir" / ".." / "leaf"}))
    assert linked_root.source.relative_path == "." and linked_root.issue.code == "link"


@pytest.mark.skipif(os.name != "posix", reason="POSIX 路径别名与 .. 的混合匹配")
@pytest.mark.parametrize("parent_in_root", [True, False])
def test_posix_exclude_matches_alias_even_when_only_one_path_contains_parent(
    tmp_path, parent_in_root
):
    physical = tmp_path / "archive"
    (physical / "sub").mkdir(parents=True)
    kept = _put(physical / "docs" / "keep.pdf")
    _put(physical / "docs" / "output" / "must-not-read.pdf")
    alias = tmp_path / "alias"
    _directory_link(alias, physical)
    direct = alias / "docs"
    via_parent = alias / "sub" / ".." / "docs"
    root, exclusion = (via_parent, direct) if parent_in_root else (direct, via_parent)

    records = list(iter_scan(RootMap({"r": root}), exclude=[exclusion / "output"]))
    assert [(r.source.relative_path, r.status) for r in records] == [
        ("keep.pdf", "ok"),
        ("output", "skipped"),
    ]
    assert records[0].sha256 == hashlib.sha256(kept.read_bytes()).hexdigest()
    assert records[1].issue.code == "excluded"


@pytest.mark.skipif(os.name != "nt", reason="使用 Windows 原生 junction 检查排除匹配")
@pytest.mark.parametrize(
    ("root_path", "exclude_path", "whole_root"),
    [
        ("alias/docs", "physical", True),  # 审阅复现：排除的是物理祖先。
        ("alias/docs", "physical/docs/output", False),
        ("physical/docs", "alias/docs/output", False),
        ("physical/docs", "alias/docs", True),
        ("alias/docs", "alias", True),
        ("alias", "alias", True),  # 排除项就是显式根本身（一个 junction）。
    ],
)
def test_windows_junction_matches_exclusion_without_opening_excluded_files(
    tmp_path, monkeypatch, root_path, exclude_path, whole_root
):
    physical = tmp_path / "physical"
    _put(physical / "docs" / "keep.pdf", b"allowed")
    _put(physical / "docs" / "output" / "must-not-read.pdf", b"excluded")
    alias = tmp_path / "alias"
    _directory_link(alias, physical)
    original_open = scanner._open_readonly
    opened = []

    def opener(path, flags):
        opened.append(Path(path).name)
        return original_open(path, flags)

    monkeypatch.setattr(scanner, "_open_readonly", opener)
    root = RootMap({"r": tmp_path / root_path})
    records = list(iter_scan(root, exclude=[tmp_path / exclude_path]))
    if whole_root:
        (skipped,) = records
        assert skipped.source == SourceRef("r", ".")
        assert opened == []
    else:
        kept, skipped = records
        assert kept.source == SourceRef("r", "keep.pdf")
        assert kept.sha256 == hashlib.sha256(b"allowed").hexdigest()
        assert skipped.source == SourceRef("r", "output")
        assert opened == ["keep.pdf"]
    assert skipped.status == "skipped" and skipped.issue.code == "excluded"
    assert skipped.sha256 is None

    opened.clear()
    # 父目录解析只用于比较，末级 junction 未排除时也仍是链接，不会打开目标文档。
    (linked_root,) = iter_scan(RootMap({"link": alias}))
    assert linked_root.source == SourceRef("link", ".")
    assert linked_root.status == "skipped" and linked_root.issue.code == "link"
    assert opened == []


def test_ordinary_inaccessible_root_with_missing_parent_is_a_record(tmp_path):
    roots = RootMap({"missing": tmp_path / "absent" / "root"})
    (record,) = iter_scan(roots)
    assert record.source == SourceRef("missing", ".")
    assert record.status == "unavailable" and record.issue.code == "stat_failed"


@pytest.mark.skipif(os.name != "posix", reason="仅 POSIX 对歧义 .. 前缀执行物理解析")
@pytest.mark.parametrize("bad_prefix", ["missing", "regular.pdf"])
def test_posix_inaccessible_parent_prefix_errors_without_using_lexical_fallback(
    tmp_path, bad_prefix
):
    _put(tmp_path / "regular.pdf")
    existing = _put(tmp_path / "docs" / "should-not-redirect.pdf").parent
    ambiguous = tmp_path / bad_prefix / ".." / "docs"
    with pytest.raises(ValueError, match=r"无法确认.*\.\."):
        RootMap({"r": ambiguous})
    with pytest.raises(ValueError, match=r"无法确认.*\.\."):
        list(iter_scan(RootMap({"r": existing}), exclude=[ambiguous]))


def test_roots_overlap_names_and_content_have_independent_identity(tmp_path):
    first = _put(tmp_path / "甲" / "同名.PDF")
    same = _put(tmp_path / "乙" / "异名.docx")
    second = _put(tmp_path / "乙" / "同名.PDF", b"different")
    roots = RootMap({"B": second.parent, "A": first.parent, "All": tmp_path})
    rules = NamingRules(
        (NamingRule("project", "relative_path", re.compile(r"^(?P<project>[^/]+)/")),),
        {SourceRef("A", "同名.PDF"): {"project": "独立人工值"}},
    )
    records = list(iter_scan(roots, rules=rules))
    expect = [
        ("A", "同名.PDF", first),
        ("All", "乙/同名.PDF", second),
        ("All", "乙/异名.docx", same),
        ("All", "甲/同名.PDF", first),
        ("B", "同名.PDF", second),
        ("B", "异名.docx", same),
    ]
    assert [(r.source.root_id, r.source.relative_path) for r in records] == [
        (root_id, relative) for root_id, relative, _ in expect
    ]
    for record, (_, _, file) in zip(records, expect, strict=True):
        assert record.status == "ok" and record.issue is None
        assert roots.path_for(record.source) == file
        assert record.size == file.stat().st_size
        assert record.mtime_ns == file.stat().st_mtime_ns
        assert record.format == file.suffix.lower()[1:]
        assert record.sha256 == hashlib.sha256(file.read_bytes()).hexdigest()
    assert records[0].fields["project"].selected.value == "独立人工值"
    assert records[3].fields["project"].selected.value == "甲"
    assert records[4].fields == {}
    assert roots.path_for(SourceRef("B", ".")) == second.parent
    groups = group_by_content(records)
    assert list(groups.values()) == [
        (records[0], records[2], records[3], records[5]),
        (records[1], records[4]),
    ]
    tally = ScanTally()
    for record in records:
        tally.add(record)
    assert tally.summary() == ScanSummary(6, 6, 0, 0, 0, 2, 2)
    assert list(iter_scan(roots, rules=rules)) == records


def test_prunes_internal_temporary_and_output_before_open(tmp_path, monkeypatch):
    for name in (".file_toolbox", ".ft-original-test", "export"):
        _put(tmp_path / name / "不应读取.docx")
    names = ("~$临时.docx", "lock.tmp.xlsx", ".file-toolbox-part", "earlier.jsonl", "x.bin")
    for name in names:
        _put(tmp_path / name)
    kept = _put(tmp_path / "技术协议.pdf", b"")
    original = scanner._fingerprint
    checked = []

    def fingerprint(path, *args):
        checked.append(path)
        return original(path, *args)

    monkeypatch.setattr(scanner, "_fingerprint", fingerprint)
    records = list(iter_scan(RootMap({"main": tmp_path}), exclude=[tmp_path / "export"]))
    issues = {r.source.relative_path: r.issue.code for r in records if r.issue is not None}
    assert issues == {
        ".file_toolbox": "internal",
        ".ft-original-test": "internal",
        "export": "excluded",
        "~$临时.docx": "temporary",
        "lock.tmp.xlsx": "temporary",
        ".file-toolbox-part": "internal",
        "earlier.jsonl": "unsupported_format",
        "x.bin": "unsupported_format",
    }
    assert checked == [kept]
    assert len(group_by_content(records)) == 1


def test_nested_explicit_roots_cannot_bypass_excluded_or_internal_ancestors(tmp_path):
    export = _put(tmp_path / "output" / "project" / "export.pdf")
    internal = _put(tmp_path / ".ft-original-123" / "deep" / "backup.pdf")
    temporary = _put(tmp_path / "work.tmp" / "deep" / "partial.pdf")
    kept = _put(tmp_path / "docs" / "valid.pdf")
    roots = RootMap(
        {
            "outer": tmp_path,
            "outputs": export.parent,
            "internal": internal.parent,
            "temporary": temporary.parent,
            "kept": kept.parent,
        }
    )
    records = list(iter_scan(roots, exclude=[export.parent.parent]))
    by_source = {(r.source.root_id, r.source.relative_path): r for r in records}
    assert [r.source for r in records if r.status == "ok"] == [
        SourceRef("kept", "valid.pdf"),
        SourceRef("outer", "docs/valid.pdf"),
    ]
    for nested, relative, reason in (
        ("outputs", "output", "excluded"),
        ("internal", ".ft-original-123", "internal"),
        ("temporary", "work.tmp", "temporary"),
    ):
        assert (
            by_source[nested, "."].issue.code == by_source["outer", relative].issue.code == reason
        )
    assert len(by_source) == 8


def test_inaccessible_roots_partial_directory_listing_and_denied_files(tmp_path, monkeypatch):
    blocked = _put(tmp_path / "open-denied.pdf")
    unstatable = _put(tmp_path / "stat-denied.pdf")
    kept = _put(tmp_path / "partial" / "kept.pdf")
    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    offline = tmp_path / "mock-offline-share"
    actual_lstat = Path.lstat
    actual_scandir = os.scandir
    actual_open = scanner._open_readonly

    def lstat(path):
        if path == offline:
            raise OSError(errno.ENETUNREACH, "private remote endpoint", str(path))
        if path == unstatable:
            raise PermissionError(errno.EACCES, "private ACL", str(path))
        return actual_lstat(path)

    @contextmanager
    def scandir(path):
        if path == unreadable:
            raise PermissionError(errno.EACCES, "private ACL", str(path))
        if path == kept.parent:

            def partial():
                yield SimpleNamespace(name=kept.name)
                raise PermissionError(errno.EACCES, "lost share", str(path))

            yield partial()
        else:
            with actual_scandir(path) as items:
                yield items

    def opener(path, flags):
        if Path(path) == blocked:
            raise PermissionError(errno.EACCES, "private ACL", path)
        return actual_open(path, flags)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", lstat)
        patch.setattr(os, "scandir", scandir)
        patch.setattr(scanner, "_open_readonly", opener)
        records = list(iter_scan(RootMap({"scan": tmp_path, "remote": offline, "wrong": kept})))
    issues = {
        (r.source.root_id, r.source.relative_path): (r.issue.code, r.issue.errno)
        for r in records
        if r.issue is not None
    }
    assert issues == {
        ("remote", "."): ("stat_failed", errno.ENETUNREACH),
        ("scan", "open-denied.pdf"): ("read_failed", errno.EACCES),
        ("scan", "partial"): ("list_failed", errno.EACCES),
        ("scan", "stat-denied.pdf"): ("stat_failed", errno.EACCES),
        ("scan", "unreadable"): ("list_failed", errno.EACCES),
        ("wrong", "."): ("not_directory", None),
    }
    assert [r.source.relative_path for r in records if r.status == "ok"] == ["partial/kept.pdf"]
    assert all(r.sha256 is None for r in records if r.status == "unavailable")
    assert str(tmp_path) not in repr(records) and "private" not in repr(records)


@pytest.mark.parametrize("action", ["grow", "touch", "vanish", "loop", "changed_before_read"])
def test_change_is_not_grouped_and_other_files_continue(tmp_path, monkeypatch, action):
    volatile = _put(tmp_path / "a.pdf", b"abcdefgh")
    _put(tmp_path / "b.pdf", b"safe")
    actual_sha256 = hashlib.sha256
    actual_open = scanner._open_readonly
    actual_lstat = Path.lstat
    chunks = []

    def opener(path, flags):
        if Path(path) == volatile:
            if action == "vanish":
                raise FileNotFoundError(errno.ENOENT, "vanished", path)
            if action == "loop":
                raise OSError(errno.ELOOP, "now a symlink", path)
            if action == "changed_before_read":
                volatile.write_bytes(b"replaced before open")
        return actual_open(path, flags)

    class Digest:
        def __init__(self):
            self.inner = actual_sha256()

        def update(self, block):
            self.inner.update(block)
            chunks.append(block)
            if block == b"abcd":
                if action == "grow":
                    with volatile.open("ab") as stream:
                        stream.write(b"more")
                if action == "touch":
                    before = actual_lstat(volatile)
                    os.utime(volatile, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))

        def hexdigest(self):
            return self.inner.hexdigest()

    monkeypatch.setattr(scanner, "_CHUNK_SIZE", 4)
    monkeypatch.setattr(scanner.hashlib, "sha256", Digest)
    monkeypatch.setattr(scanner, "_open_readonly", opener)
    changed, good = iter_scan(RootMap({"r": tmp_path}))
    assert changed.status == "changed"
    assert changed.issue.code == "file_changed" and changed.sha256 is None
    assert good.sha256 == actual_sha256(b"safe").hexdigest()
    assert group_by_content([changed, good]) == {good.sha256: (good,)}
    assert all(len(chunk) <= 4 for chunk in chunks)


def test_closed_zip_docx_and_pdfs_written_over_time_are_stable(tmp_path):
    docx = tmp_path / "分段写入.docx"
    with zipfile.ZipFile(docx, "w") as package:
        package.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        time.sleep(0.03)
        package.writestr("word/document.xml", "<document/>")
    pdf = tmp_path / "两页.pdf"
    with pdf.open("wb") as stream, PdfWriter() as writer:
        writer.add_blank_page(300, 200)
        time.sleep(0.03)
        writer.add_blank_page(300, 200)
        writer.write(stream)
    report = tmp_path / "排版.pdf"
    with report.open("wb") as stream:
        canvas = Canvas(stream)
        canvas.drawString(100, 100, "Synthetic report")
        time.sleep(0.03)
        canvas.save()
    records = list(iter_scan(RootMap({"r": tmp_path})))
    assert len(records) == 3 and all(r.status == "ok" for r in records), records
    for record in records:
        file = tmp_path / record.source.relative_path
        assert record.sha256 == hashlib.sha256(file.read_bytes()).hexdigest()


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径和句柄 ctime 来源不同")
@pytest.mark.parametrize("changed_source", [None, "handle", "path"])
def test_windows_uses_comparable_ctime_only_within_each_stat_source(
    tmp_path, monkeypatch, changed_source
):
    source = _put(tmp_path / "windows.pdf")
    actual_fstat, actual_lstat = os.fstat, Path.lstat
    identity = actual_lstat(source).st_ino
    path_ctime, handle_ctime = 1_000_000_000, 2_000_000_000
    handle_calls, path_calls = 0, 0

    def with_ctime(info, ctime):
        return SimpleNamespace(
            st_dev=info.st_dev,
            st_ino=info.st_ino,
            st_size=info.st_size,
            st_mode=info.st_mode,
            st_mtime_ns=info.st_mtime_ns,
            st_ctime_ns=ctime,
        )

    def fstat(fd):
        nonlocal handle_calls
        info = actual_fstat(fd)
        if info.st_ino != identity:
            return info
        handle_calls += 1
        return with_ctime(info, handle_ctime + (handle_calls if changed_source == "handle" else 0))

    def lstat(path):
        nonlocal path_calls
        info = actual_lstat(path)
        if path != source:
            return info
        path_calls += 1
        return with_ctime(info, path_ctime + (path_calls if changed_source == "path" else 0))

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", fstat)
        patch.setattr(Path, "lstat", lstat)
        (record,) = iter_scan(RootMap({"r": tmp_path}))
    assert record.status == ("changed" if changed_source else "ok")
    assert handle_calls == 2


def test_path_identity_rechecked_even_when_open_handle_unchanged(tmp_path, monkeypatch):
    source = _put(tmp_path / "a.pdf")
    replacement = _put(tmp_path / "b.pdf")
    actual_lstat = Path.lstat
    visits = 0

    def lstat(path):
        nonlocal visits
        if path == source:
            visits += 1
            if visits == 2:
                return actual_lstat(replacement)
        return actual_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    first, second = iter_scan(RootMap({"r": tmp_path}))
    assert first.status == "changed" and second.status == "ok"


def test_cancel_between_chunks_closes_handle_and_keeps_prior_records(tmp_path, monkeypatch):
    _put(tmp_path / "a.pdf", b"")
    source = _put(tmp_path / "b.pdf", b"abcdefgh")
    _put(tmp_path / "c.pdf", b"later")
    chunks = []

    class CancellingDigest:
        def update(self, block):
            chunks.append(block)

        def hexdigest(self):
            assert not chunks, "取消后不应完成指纹"
            return "0" * 64

    monkeypatch.setattr(scanner, "_CHUNK_SIZE", 4)
    monkeypatch.setattr(scanner.hashlib, "sha256", CancellingDigest)
    records = iter_scan(RootMap({"r": tmp_path}), cancel_check=lambda: bool(chunks))
    assert next(records).source.relative_path == "a.pdf"
    with pytest.raises(ScanCancelled):
        next(records)
    assert chunks == [b"abcd"]
    assert list(records) == []
    source.rename(source.with_name("moved.pdf"))


def test_cancel_during_enumeration(tmp_path, monkeypatch):
    _put(tmp_path / "a.pdf")
    actual_scandir = os.scandir
    requested = False

    @contextmanager
    def scandir(path):
        nonlocal requested
        with actual_scandir(path) as listing:
            requested = True
            yield listing

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(ScanCancelled):
        list(iter_scan(RootMap({"r": tmp_path}), cancel_check=lambda: requested))
    assert requested


def test_link_cycle_is_pruned_and_explicit_link_not_followed(tmp_path):
    kept = _put(tmp_path / "docs" / "a.pdf")
    loop = kept.parent / "loop"
    _directory_link(loop, kept.parent)
    records = list(iter_scan(RootMap({"docs": kept.parent, "link": loop})))
    assert [(r.source.relative_path, r.status) for r in records] == [
        ("a.pdf", "ok"),
        ("loop", "skipped"),
        (".", "skipped"),
    ]
    assert [r.issue.code for r in records if r.issue is not None] == ["link", "link"]


@pytest.mark.parametrize("timing", ["while_suspended", "after_file_stat"])
def test_swapped_ancestor_never_opens_outside_file(tmp_path, monkeypatch, timing):
    root = tmp_path / "root"
    parent = root / "outer"
    first = _put(parent / "inner" / "a.pdf")
    second = _put(parent / "inner" / "b.pdf", b"inside")
    sibling = _put(root / "z.pdf")
    outside = tmp_path / "outside"
    _put(outside / "inner" / "b.pdf", b"MUST NOT READ")
    _put(outside / "inner" / "hidden.pdf", b"MUST NOT ENUMERATE")
    actual_lstat = Path.lstat
    actual_open = scanner._open_readonly
    opened = []

    def swap():
        parent.rename(tmp_path / "moved")
        _directory_link(parent, outside)

    def lstat(path):
        info = actual_lstat(path)
        if path == second and timing == "after_file_stat":
            swap()
        return info

    def opener(path, flags):
        opened.append(Path(path))
        return actual_open(path, flags)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(scanner, "_open_readonly", opener)
    records = iter_scan(RootMap({"r": root}))
    assert next(records).source.relative_path == "outer/inner/a.pdf"
    if timing == "while_suspended":
        swap()
    changed, good = records
    assert changed.source.relative_path == "outer/inner/b.pdf"
    assert changed.status == "changed" and changed.issue.code == "directory_changed"
    assert changed.sha256 is None
    assert good.source.relative_path == "z.pdf" and good.status == "ok"
    assert opened == [first, sibling]


def test_rechecks_directory_after_enumeration_and_discards_stale_children(tmp_path, monkeypatch):
    root = tmp_path / "root"
    inner = root / "inner"
    _put(inner / "stale.pdf")
    good = _put(root / "still.pdf")
    actual_scandir = os.scandir

    @contextmanager
    def scandir(path):
        with actual_scandir(path) as listing:
            yield listing
        if path == inner:
            inner.rename(tmp_path / "moved")
            inner.mkdir()  # 非链接，但已不是之前的目录身份。

    monkeypatch.setattr(os, "scandir", scandir)
    changed, ok = iter_scan(RootMap({"r": root}))
    assert changed.source.relative_path == "inner" and changed.entry_type == "directory"
    assert changed.status == "changed" and changed.issue.code == "directory_changed"
    assert ok.source.relative_path == good.name and ok.status == "ok"


def test_parent_no_longer_available_after_read_drops_the_fingerprint(tmp_path, monkeypatch):
    directory = tmp_path / "parent"
    _put(directory / "doc.pdf")
    actual_lstat = Path.lstat
    digest = hashlib.sha256()
    read = False

    class Digest:
        def update(self, block):
            nonlocal read
            read = True
            digest.update(block)

        def hexdigest(self):
            pytest.fail("目录无法复核后不应保留指纹")

    def lstat(path):
        if path == directory and read:
            raise FileNotFoundError(errno.ENOENT, "gone", str(path))
        return actual_lstat(path)

    monkeypatch.setattr(scanner.hashlib, "sha256", Digest)
    monkeypatch.setattr(Path, "lstat", lstat)
    (changed,) = iter_scan(RootMap({"r": tmp_path}))
    assert changed.status == "changed" and changed.issue.code == "directory_changed"
    assert changed.sha256 is None


def test_symlink_and_non_regular_stat_shapes_do_not_have_content(tmp_path, monkeypatch):
    regular = _put(tmp_path / "regular.pdf")
    link = tmp_path / "fake-symlink.pdf"
    special = tmp_path / "fake-special.pdf"
    link.touch()
    special.touch()
    actual = Path.lstat

    def lstat(path):
        if path == link:
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        if path == special:
            return SimpleNamespace(st_mode=stat.S_IFIFO)
        return actual(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    records = list(iter_scan(RootMap({"r": tmp_path})))
    assert {r.source.relative_path: r.issue.code for r in records if r.issue} == {
        link.name: "link",
        special.name: "not_regular",
    }
    assert [r.source.relative_path for r in records if r.sha256] == [regular.name]
