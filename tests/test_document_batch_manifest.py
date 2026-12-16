"""命名来源、清单格式与排他提交契约。"""

import errno
import json
import os
from pathlib import Path

import pytest

from file_toolbox.core.document_batch import (
    RootMap,
    ScanCancelled,
    ScanSummary,
    SourceRef,
    iter_scan,
    load_rules,
    manifest,
    write_manifest,
)

DOCS = Path(__file__).resolve().parents[1] / "docs"


def test_manifest_reproduces_redacted_sample_and_matches_schema(tmp_path):
    roots = RootMap({"demo-b": tmp_path / "乙", "demo-a": tmp_path / "甲"})
    stamp = 1767225600000000000
    for root_id, relative in (
        ("demo-a", "项目甲/6号线/2026/技术协议_V2.pdf"),
        ("demo-b", "项目乙/备查副本.pdf"),
    ):
        path = roots.path_for(SourceRef(root_id, relative))
        path.parent.mkdir(parents=True)
        path.write_bytes(b"abc")
        os.utime(path, ns=(stamp, stamp))
    rules = load_rules(DOCS / "document_batch_rules.example.json")
    output = tmp_path / "manifest.jsonl"
    summary = write_manifest(output, roots, iter_scan(roots, rules=rules))
    assert summary == ScanSummary(2, 2, 0, 0, 0, 1, 1)
    raw = output.read_bytes()
    assert raw == (DOCS / "document_batch_manifest.example.jsonl").read_text(
        encoding="utf-8"
    ).encode("utf-8")
    assert "技术协议" in raw.decode("utf-8")
    assert str(tmp_path) not in raw.decode("utf-8") and b'"abc"' not in raw
    schema = json.loads((DOCS / "document_batch_manifest.schema.json").read_text(encoding="utf-8"))
    for row in map(json.loads, raw.splitlines()):
        shape = schema["$defs"][row["type"]]
        assert set(shape["required"]) == row.keys()
        assert row["schema_version"] == shape["properties"]["schema_version"]["const"]


def test_rules_resolve_first_nonempty_candidate_and_track_equal_values(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text(
        json.dumps(
            {
                "rules": [
                    {"id": "one", "target": "filename", "pattern": "(?P<line>线)(?P<year>2099)?"},
                    {"id": "two", "target": "relative_path", "pattern": "(?P<line>线)/"},
                    {"id": "three", "target": "relative_path", "pattern": "(?P<line>线路)/"},
                ]
            }
        ),
        encoding="utf-8-sig",
    )
    rules = load_rules(path)
    fields = rules.extract(SourceRef("r", "线路/线/技术协议.pdf"))
    assert list(fields) == ["line"]
    assert fields["line"].selected.value == "线"
    assert fields["line"].selected.source == "rule:two"
    assert [(v.value, v.source) for v in fields["line"].candidates] == [
        ("线", "rule:two"),
        ("线路", "rule:three"),
    ]
    assert fields["line"].conflict
    equal = rules.extract(SourceRef("r", "线/6号线.pdf"))["line"]
    assert not equal.conflict and len(equal.candidates) == 2
    assert "year" not in rules.extract(SourceRef("r", "线.pdf"))


def _rule(**overrides):
    return {"id": "r", "target": "filename", "pattern": "(?P<x>x)", **overrides}


def _manual(**overrides):
    return {"root_id": "one", "relative_path": "x.pdf", "fields": {"version": "V1"}, **overrides}


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ('{"rules":[],"rules":[]}', "重复"),
        ('{"rule":[]}', "未知"),
        ('{"rules":{}}', "数组"),
        (json.dumps({"rules": [1]}), "对象"),
        (json.dumps({"rules": [_rule(id="")]}), "非空"),
        (json.dumps({"rules": [_rule(id="bad id")]}), "root_id"),
        (json.dumps({"rules": [_rule(target="content")]}), "target"),
        (json.dumps({"rules": [_rule(pattern="[")]}), "正则无效"),
        (json.dumps({"rules": [_rule(pattern="(x)")]}), "命名捕获"),
        (json.dumps({"rules": [_rule(), _rule()]}), "重复"),
        (json.dumps({"manual": [{}]}), "root_id"),
        (json.dumps({"manual": [_manual(relative_path=".")]}), "不同的文件"),
        (json.dumps({"manual": [_manual(), _manual()]}), "不同的文件"),
        (json.dumps({"manual": [_manual(fields={})]}), "非空对象"),
        (json.dumps({"manual": [_manual(fields={"bad-key": "V2"})]}), "标识符"),
        (json.dumps({"manual": [_manual(fields={"year": 2026})]}), "字符串"),
        (json.dumps({"manual": [_manual(fields={"year": ""})]}), "字符串"),
    ],
)
def test_invalid_rules_fail_before_scanning(tmp_path, config, message):
    rules = tmp_path / "rules.json"
    rules.write_text(config, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_rules(rules)


@pytest.mark.parametrize("relative", ["", "../a.pdf", "/a.pdf", "a//x.pdf", "a/./x.pdf", "\x00"])
def test_source_ref_rejects_non_normal_paths(relative):
    with pytest.raises(ValueError, match="relative_path"):
        SourceRef("r", relative)


def test_rebinding_does_not_interpret_windows_path_syntax(tmp_path):
    roots = RootMap({"r": tmp_path})
    if os.name == "nt":
        for relative in (r"..\x.pdf", r"\x.pdf", "C:x.pdf", "x.pdf:stream", "NUL"):
            with pytest.raises(ValueError, match="Windows"):
                roots.path_for(SourceRef("r", relative))
    with pytest.raises(KeyError):
        roots.path_for(SourceRef("not-bound", "x.pdf"))


@pytest.mark.parametrize("relative", [r"项目甲\技术协议_V2.pdf", "C:/项目甲/技术协议_V2.pdf"])
def test_manual_config_rejects_nonportable_windows_paths_instead_of_ignoring_values(
    tmp_path, relative
):
    config = tmp_path / "rules.json"
    doc = tmp_path / "项目甲" / "技术协议_V2.pdf"
    doc.parent.mkdir()
    doc.write_bytes(b"test bytes")
    root_map = RootMap({"one": tmp_path})
    data = {
        "rules": [_rule(pattern="_(?P<version>V[0-9]+)")],
        "manual": [_manual(relative_path=relative, fields={"version": "V3"})],
    }
    config.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="使用 / 分隔"):
        load_rules(config)
    data["manual"][0]["relative_path"] = "项目甲/技术协议_V2.pdf"
    config.write_text(json.dumps(data), encoding="utf-8")
    (record,) = (r for r in iter_scan(root_map, rules=load_rules(config)) if r.status == "ok")
    decision = record.fields["version"]
    assert decision.selected.value == "V3" and decision.selected.source == "manual"
    assert decision.conflict and [c.value for c in decision.candidates] == ["V3", "V2"]


def test_unknown_manual_root_is_input_error(tmp_path):
    config = tmp_path / "rules.json"
    config.write_text(json.dumps({"manual": [_manual()]}), encoding="utf-8")
    with pytest.raises(ValueError, match="未指定"):
        list(iter_scan(RootMap({"different": tmp_path}), rules=load_rules(config)))


def test_writer_never_replaces_existing_entry_or_creates_parents(tmp_path):
    roots = RootMap({"local": tmp_path})
    originals = {
        "original.pdf": b"document",
        "old.jsonl": b"existing bytes",
    }
    for name, data in originals.items():
        (tmp_path / name).write_bytes(data)
    with pytest.raises(ValueError, match=r"\.jsonl"):
        write_manifest(tmp_path / "original.pdf", roots, [])
    with pytest.raises(FileExistsError):
        write_manifest(tmp_path / "old.jsonl", roots, [])
    with pytest.raises(ValueError, match="目录"):
        write_manifest(tmp_path / "absent" / "new.jsonl", roots, [])
    if os.name == "nt":
        for file in ("NUL.jsonl", "original.pdf:stream.jsonl"):
            with pytest.raises(ValueError, match=r"\.jsonl"):
                write_manifest(tmp_path / file, roots, [])
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == originals


def test_writer_rejects_records_from_roots_not_declared_in_header(tmp_path):
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"mock document")
    bound = RootMap({"A": tmp_path})
    other = RootMap({"B": tmp_path})
    output = tmp_path / "new.jsonl"
    with pytest.raises(ValueError, match="头部未声明的 root_id"):
        write_manifest(output, bound, iter_scan(other))
    assert list(tmp_path.iterdir()) == [source]


def test_atomic_publish_rejects_concurrent_target_without_residue(tmp_path, monkeypatch):
    output = tmp_path / "new.jsonl"
    actual_rename = manifest.rename_no_replace

    def rename(staging, target):
        assert staging.parent == target.parent
        with target.open("xb") as stream:
            stream.write(b"another writer")
        actual_rename(staging, target)

    monkeypatch.setattr(manifest, "rename_no_replace", rename)
    roots = RootMap({"r": tmp_path})
    with pytest.raises(FileExistsError):
        write_manifest(output, roots, iter_scan(roots))
    assert output.read_bytes() == b"another writer"
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.parametrize("when", ["during_scan", "before_staging", "after_header", "before_rename"])
def test_cancel_never_publishes_manifest(tmp_path, when):
    source = tmp_path / "original.pdf"
    source.write_bytes(b"original")
    roots = RootMap({"r": tmp_path})
    output = tmp_path / "manifest.jsonl"
    records = list(iter_scan(roots))
    calls = 0
    stop = {"during_scan": 1, "before_staging": 2, "after_header": 3, "before_rename": 4}

    def cancelled():
        nonlocal calls
        calls += 1
        return calls == stop[when]

    with pytest.raises(ScanCancelled):
        write_manifest(output, roots, records, cancel_check=cancelled)
    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes() == b"original"


def test_write_error_does_not_publish_incomplete_manifest(tmp_path, monkeypatch):
    def full(*_args):
        raise OSError(errno.ENOSPC, "mock disk full")

    monkeypatch.setattr(manifest, "_line", full)
    with pytest.raises(OSError, match="mock disk full"):
        write_manifest(tmp_path / "new.jsonl", RootMap({"r": tmp_path}), [])
    assert list(tmp_path.iterdir()) == []
