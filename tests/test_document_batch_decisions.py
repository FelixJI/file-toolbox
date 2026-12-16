"""Decision files must bind to an independent scan, not editable paths or hashes."""

import json
import re
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from file_toolbox.cli.document_batch_review import visible_json
from file_toolbox.cli.main import app
from file_toolbox.core.document_batch import (
    DecisionGroup,
    ManualReview,
    NamingRule,
    NamingRules,
    ReviewSession,
    RootMap,
    ScanCancelled,
    SourceRef,
    draft_decisions,
    load_decisions,
    scanner,
    validate_decisions,
    write_decisions,
    write_review,
)
from file_toolbox.core.document_batch import decisions as codec

runner = CliRunner()


def sample(root):
    root.mkdir()
    (root / "contract-a.txt").write_text(
        "SECRET synthetic customer must respond within 24 hours", encoding="utf-8"
    )
    (root / "contract-b.txt").write_text(
        "SECRET synthetic customer must not respond within 2 hours", encoding="utf-8"
    )
    (root / "scan.pdf").write_bytes(b"fake scanned data")
    (root / "supplement.doc").write_bytes(b"legacy supplement")
    return RootMap({"r": root})


def rules():
    return NamingRules(
        (NamingRule("filename", "filename", re.compile(r"^(?P<title>contract)-")),),
        {SourceRef("r", "contract-a.txt"): {"project": "Example"}},
    )


def test_split_merge_representative_supplement_and_staleness(tmp_path):
    roots = sample(tmp_path / "input")
    session = ReviewSession()
    report = session.build(roots, rules=rules())
    a, b, scan, supplement = (doc.scan.source for doc in report.documents)
    assert len(report.suggested_groups) == 3
    draft = draft_decisions(report)
    path = tmp_path / "decisions.json"
    # Split the original connected component, merge selected members manually, keep
    # the unparsed scan and legacy supplement as independently retained records.
    chosen = replace(
        draft,
        groups=(
            DecisionGroup((a,), "pending"),
            DecisionGroup((b, scan), "reviewed", scan),
            DecisionGroup((supplement,), "supplement", supplement),
        ),
        manual_reviews=(
            ManualReview(scan, "present", "unconfirmed", "unconfirmed"),
            ManualReview(b, "absent", "approved", "not_valid"),
        ),
    )
    write_decisions(path, report, chosen)
    raw = path.read_text(encoding="utf-8")
    assert "SECRET" not in raw and "fake scanned data" not in raw and str(tmp_path) not in raw
    assert load_decisions(path, session.build(roots, rules=rules())) == chosen
    with pytest.raises(FileExistsError, match="不覆盖"):
        write_decisions(path, report, chosen)
    assert path.read_text(encoding="utf-8") == raw
    with pytest.raises(ValueError, match="当前输入"):
        load_decisions(path, session.build(roots))
    altered = NamingRules(rules().rules, {a: {"project": "New"}})
    with pytest.raises(ValueError, match="当前输入"):
        load_decisions(path, session.build(roots, rules=altered))
    previous_frag = report.comparisons[0].fragments[0]
    alternate = NamingRules(rules().rules, {a: {"project": "Example", "version": "human"}})
    rebind = session.build(roots, rules=alternate)
    rebound = rebind.comparisons[0].fragments[0]
    assert (
        rebind.stats.comparison_cache_hits == 1 and rebound.fragment_id == previous_frag.fragment_id
    )
    assert rebound.before_input.fields["version"].selected.value == "human"
    roots.path_for(scan).write_bytes(b"FAKE scanned data")  # Same length; old choice must fail.
    with pytest.raises(ValueError, match="当前输入"):
        load_decisions(path, session.build(roots, rules=rules()))
    other = sample(tmp_path / "copy")
    assert load_decisions(path, session.build(other, rules=rules())) == chosen
    with pytest.raises(ValueError, match="当前输入"):
        validate_decisions(session.build(roots, rules=rules()), chosen)


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("schema", "类型或版本"),
        ("schema_bool", "类型或版本"),
        ("unknown_key", "未知键"),
        ("rule", "当前输入"),
        ("fingerprint", "当前输入"),
        ("field_value", "当前输入"),
        ("field_type", "当前输入"),
        ("path", "不存在的来源"),
        ("not_string", "非空字符串"),
        ("bad_members", "须为数组"),
        ("state", "状态无效"),
        ("review", "人工值无效"),
    ],
)
def test_decision_tampering_fails_closed_without_treating_references_as_paths(
    tmp_path, field, reason
):
    roots = sample(tmp_path / "input")
    report = ReviewSession().build(roots, rules=rules())
    path = tmp_path / "draft.json"
    write_decisions(path, report, draft_decisions(report))
    data = json.loads(path.read_text(encoding="utf-8"))
    member = data["groups"][0]["members"][0]
    entry = data["binding"]["documents"][0]
    if field == "schema":
        data["schema_version"] = 99
    elif field == "schema_bool":
        data["schema_version"] = True
    elif field == "unknown_key":
        data["unexpected"] = {}
    elif field == "rule":
        data["binding"]["rule_version"] = "document-review/900"
    elif field == "fingerprint":
        entry["sha256"] = "0" * 64
    elif field == "field_value":
        entry["fields"]["title"]["selected"]["value"] = "spoofed"
    elif field == "field_type":
        entry["fields"]["title"]["conflict"] = 0
    elif field == "path":
        member["relative_path"] = "../do-not-open-private.txt"
    elif field == "not_string":
        member["relative_path"] = []
    elif field == "bad_members":
        data["groups"][0]["members"] = None
    elif field == "state":
        data["groups"][0]["state"] = "delete"
    else:
        data["manual_reviews"] = [
            {
                "source": member,
                "signature": "forged value",
                "approval": "approved",
                "validity": "valid",
            }
        ]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match=reason) as caught:
        load_decisions(path, report)
    assert "do-not-open-private" not in str(caught.value)


def test_partition_validation_and_unknown_fingerprints(tmp_path, monkeypatch):
    roots = sample(tmp_path / "input")
    a = SourceRef("r", "contract-a.txt")
    b = SourceRef("r", "scan.pdf")
    actual = scanner._open_readonly

    def denied(path, flags):
        if str(path).endswith("scan.pdf"):
            raise PermissionError("synthetic source unavailable")
        return actual(path, flags)

    monkeypatch.setattr(scanner, "_open_readonly", denied)
    report = ReviewSession().build(roots)
    draft = draft_decisions(report)
    assert report.scan_summary.unavailable == 1
    assert next(doc for doc in report.documents if doc.scan.source == b).scan.sha256 is None
    validate_decisions(report, draft)
    assert next(g for g in draft.groups if b in g.members) == DecisionGroup((b,))
    for extra, reason in [
        (DecisionGroup(()), "非空"),
        (DecisionGroup((SourceRef("r", "outside.txt"),)), "未知来源"),
        (DecisionGroup((a,)), "重复来源"),
        (DecisionGroup((a, b), "supplement"), "单成员"),
        (DecisionGroup((b,), "reviewed", b), "可核验"),
        (DecisionGroup((b,), "pending", b), "非待定"),
        (DecisionGroup((b,), "supplement"), "必须待定"),
    ]:
        with pytest.raises(ValueError, match=reason):
            validate_decisions(
                report,
                replace(
                    draft, groups=(extra, *tuple(g for g in draft.groups if g.members != (b,)))
                ),
            )
    with pytest.raises(ValueError, match="覆盖所有"):
        validate_decisions(report, replace(draft, groups=draft.groups[:-1]))
    for reviews, reason in [
        ((ManualReview(b, "present"),), "可核验"),
        ((ManualReview(a), ManualReview(a)), "不同"),
        ((ManualReview(a, "invented"),), "人工值无效"),
    ]:
        with pytest.raises(ValueError, match=reason):
            validate_decisions(report, replace(draft, manual_reviews=reviews))
    path = tmp_path / "pending.json"
    write_decisions(path, report, draft)
    invalid_path = tmp_path / "invalid.json"
    other_groups = tuple(g for g in draft.groups if a not in g.members and b not in g.members)
    reviewed = replace(draft, groups=(DecisionGroup((a, b), "reviewed", a), *other_groups))
    with pytest.raises(ValueError, match="必须待定"):
        write_decisions(invalid_path, report, reviewed)
    assert not invalid_path.exists()
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["groups"] = [
        {
            "members": [{"root_id": "r", "relative_path": ref.relative_path} for ref in g.members],
            "state": g.state,
            "representative": {"root_id": "r", "relative_path": a.relative_path}
            if g.representative
            else None,
        }
        for g in reviewed.groups
    ]
    invalid_path.write_text(json.dumps(raw), encoding="utf-8")
    roots.path_for(b).write_bytes(b"different, still unreadable by the scanner")
    fresh = ReviewSession().build(roots)
    assert load_decisions(path, fresh) == draft  # Pending does not assert a current version.
    with pytest.raises(ValueError, match="必须待定"):
        load_decisions(invalid_path, fresh)
    result = runner.invoke(
        app,
        [
            "document-batch",
            "--review",
            "--root",
            f"r={roots.paths['r']}",
            "--decisions",
            str(invalid_path),
            "--decision-output",
            str(tmp_path / "refused.json"),
            "--yes",
        ],
    )
    assert result.exit_code == 1 and "必须待定" in result.output and "已校验" not in result.output
    assert not (tmp_path / "refused.json").exists()
    monkeypatch.setattr(scanner, "_open_readonly", actual)
    with pytest.raises(ValueError, match="当前输入"):
        load_decisions(path, ReviewSession().build(roots))


def test_decision_codec_limits_cancel_and_concurrent_publication(tmp_path, monkeypatch):
    roots = sample(tmp_path / "input")
    report = ReviewSession().build(roots)
    draft = draft_decisions(report)
    with pytest.raises(ValueError, match="文件名"):
        write_review(tmp_path / "bad.jsonl", report)
    with pytest.raises(ValueError, match="目录必须"):
        write_review(tmp_path / "missing" / "review.json", report)
    path = tmp_path / "review.json"
    checks = 0

    def cancel():
        nonlocal checks
        checks += 1
        return checks >= 2

    with pytest.raises(ScanCancelled):
        write_review(path, report, cancel_check=cancel)
    assert not path.exists() and not list(tmp_path.glob(".file-toolbox-*"))
    with monkeypatch.context() as patch:
        orig = codec.rename_no_replace

        def race(source, destination):
            destination.write_text("winner", encoding="utf-8")
            orig(source, destination)

        patch.setattr(codec, "rename_no_replace", race)
        with pytest.raises(FileExistsError):
            write_review(path, report)
        assert path.read_text(encoding="utf-8") == "winner"
        assert not list(tmp_path.glob(".file-toolbox-*"))
    path.unlink()
    with monkeypatch.context() as patch:
        patch.setattr(codec, "_MAX_DECISION_BYTES", 5)
        with pytest.raises(ValueError, match="大小上限"):
            write_decisions(path, report, draft)
        assert not path.exists() and not list(tmp_path.glob(".file-toolbox-*"))
        path.write_bytes(b"123456")
        with pytest.raises(ValueError, match="大小上限"):
            load_decisions(path, report)
    for invalid in (b'{"a":0,"a":1}', b"\xff", b"[" * 2100):
        path.write_bytes(invalid)
        with pytest.raises(ValueError, match="无重复键"):
            load_decisions(path, report)


def test_cli_preview_explicit_report_decision_output_and_load(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample(tmp_path / "input")
    args = ["document-batch", "--review", "--root", "r=input"]
    ab = ["--compare", "r:contract-b.txt", "--compare", "r:contract-a.txt"]
    report_path = tmp_path / "input" / "review.json"
    decision_path = tmp_path / "input" / "draft.json"
    for options in ([], ["--output", str(report_path)], ["--decision-output", str(decision_path)]):
        result = runner.invoke(app, [*args, *ab, *options])
        assert result.exit_code == 0, result.output
        assert "审阅预览" in result.output and "显式 A/B" in result.output
        assert "line:1" in result.output and "SECRET" not in result.output
        assert not report_path.exists() and not decision_path.exists()
    written = runner.invoke(app, [*args, *ab, "--output", str(report_path), "--yes"])
    assert written.exit_code == 0, written.output
    assert "SECRET" not in written.output
    record = json.loads(report_path.read_text(encoding="utf-8"))["report"]["requested_comparison"]
    assert record["before"]["relative_path"] == "contract-b.txt"
    assert record["after"]["relative_path"] == "contract-a.txt" and record["fragments"]
    created = runner.invoke(app, [*args, "--decision-output", str(decision_path), "--yes"])
    assert created.exit_code == 0, created.output
    validated = runner.invoke(app, [*args, "--decisions", str(decision_path)])
    assert (
        validated.exit_code == 0
        and "已校验" in validated.output
        and "SECRET" not in validated.output
    )
    copy = tmp_path / "copy.json"
    cloned = runner.invoke(
        app, [*args, "--decisions", str(decision_path), "--decision-output", str(copy), "--yes"]
    )
    assert cloned.exit_code == 0 and copy.read_bytes() == decision_path.read_bytes()
    refused = runner.invoke(app, [*args, "--output", str(report_path), "--yes"])
    assert refused.exit_code == 1 and "不覆盖" in refused.output
    (tmp_path / "input" / "contract-a.txt").write_text("changed source", encoding="utf-8")
    stale = runner.invoke(app, [*args, "--decisions", str(decision_path)])
    assert stale.exit_code == 1 and "重新审阅" in stale.output and "SECRET" not in stale.output
    assert not (tmp_path / ".file_toolbox").exists()


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (["--yes"], "须同时指定"),
        (["--output", "report.json", "--decision-output", "decisions.json"], "请分次"),
        (["--compare", "r:contract-a.txt"], "须按"),
        (["--compare", "bad", "--compare", "r:contract-a.txt"], "须为"),
        (["--compare", "x:invented.txt", "--compare", "r:contract-a.txt"], "不在该报告"),
        (["--decisions", "missing.json"], "无法读写"),
    ],
)
def test_review_cli_option_errors_are_read_only(tmp_path, monkeypatch, options, error):
    monkeypatch.chdir(tmp_path)
    sample(tmp_path / "input")
    result = runner.invoke(app, ["document-batch", "--root", "r=input", "--review", *options])
    assert result.exit_code == 1 and error in result.output and "SECRET" not in result.output
    assert [path.name for path in tmp_path.iterdir()] == ["input"]
    if options[:1] in (["--compare"], ["--decisions"]):
        result = runner.invoke(app, ["document-batch", "--root", "r=input", *options])
        assert result.exit_code == 1 and "须指定 --review" in result.output


def test_excluded_materials_never_contribute_manual_fields_to_artifacts(tmp_path):
    roots = sample(tmp_path / "input")
    excluded = roots.paths["r"] / "保密项目"
    excluded.mkdir()
    (excluded / "保密合同.docx").write_bytes(b"not analyzed")
    control = tmp_path / "rules.json"
    control.write_text(
        json.dumps(
            {
                "manual": [
                    {
                        "root_id": "r",
                        "relative_path": "保密项目/保密合同.docx",
                        "fields": {"project": "不得分享的项目"},
                    },
                    {
                        "root_id": "r",
                        "relative_path": "contract-a.txt",
                        "fields": {"project": "公开项目"},
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    args = [
        "document-batch",
        "--review",
        "--root",
        f"r={roots.paths['r']}",
        "--rules",
        str(control),
        "--exclude",
        str(excluded),
    ]
    draft = tmp_path / "draft.json"
    for flag, output in (("--output", tmp_path / "report.json"), ("--decision-output", draft)):
        result = runner.invoke(app, [*args, flag, str(output), "--yes"])
        assert result.exit_code == 0, result.output
        data = output.read_text(encoding="utf-8")
        assert (
            "公开项目" in data
            and "保密项目" not in data
            and "保密合同" not in data
            and "不得分享" not in data
        )
    control.write_text(
        control.read_text(encoding="utf-8").replace("不得分享的项目", "另一秘密"), encoding="utf-8"
    )
    assert runner.invoke(app, [*args, "--decisions", str(draft)]).exit_code == 0


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("target", ["contract-a.txt", "supplement.doc", "oversize.pdf"])
def test_explicit_change_after_build_refuses_old_decision_and_output(
    tmp_path, monkeypatch, write, target
):
    from file_toolbox.core.document_batch import extraction

    roots = sample(tmp_path / "input")
    if target == "oversize.pdf":
        monkeypatch.setattr(extraction, "MAX_INPUT_BYTES", 100)
        (roots.paths["r"] / target).write_bytes(b"x" * 101)
    report = ReviewSession().build(roots)
    decision = tmp_path / "old.json"
    write_decisions(decision, report, draft_decisions(report))
    output = tmp_path / "new.json"
    args = [
        "document-batch",
        "--review",
        "--root",
        f"r={roots.paths['r']}",
        "--decisions",
        str(decision),
        "--compare",
        f"r:{target}",
        "--compare",
        "r:contract-b.txt",
    ]
    if write:
        args.extend(("--decision-output", str(output), "--yes"))
    original = ReviewSession.compare_sources

    def race(self, roots, report, before, after, **kwargs):
        path = roots.path_for(before)
        data = path.read_bytes()
        path.write_bytes(b"!" + data[1:])  # Same size: metadata alone is not enough.
        return original(self, roots, report, before, after, **kwargs)

    monkeypatch.setattr(ReviewSession, "compare_sources", race)
    result = runner.invoke(app, args)
    assert result.exit_code == 1 and "旧人工决定不能校验" in result.output
    assert "已校验" not in result.output and not output.exists()


def test_input_change_during_extraction_rejects_decisions_but_can_write_diagnostic_report(
    tmp_path, monkeypatch
):
    from file_toolbox.core.document_batch import extraction

    roots = sample(tmp_path / "input")
    original = extraction.read_scan_bytes

    def race(roots, record, **kwargs):
        if record.source.relative_path == "contract-a.txt":
            roots.path_for(record.source).write_text("modified after batch scan", encoding="utf-8")
        return original(roots, record, **kwargs)

    monkeypatch.setattr(extraction, "read_scan_bytes", race)
    report = ReviewSession().build(roots)
    assert report.documents[0].extraction.issues == ("input_changed",)
    with pytest.raises(ValueError, match="旧人工决定不能校验"):
        write_decisions(tmp_path / "refused.json", report, draft_decisions(report))
    write_review(tmp_path / "review.json", report)
    assert "input_changed" in (tmp_path / "review.json").read_text(encoding="utf-8")


def test_explicit_ab_preview_has_readable_chinese_but_no_control_chars(tmp_path):
    for name in ("合同甲.txt", "合同乙.txt"):
        (tmp_path / name).write_text(f"虚构正文 {name}", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "document-batch",
            "--review",
            "--root",
            f"r={tmp_path}",
            "--compare",
            "r:合同甲.txt",
            "--compare",
            "r:合同乙.txt",
        ],
    )
    assert result.exit_code == 0 and 'r:"合同甲.txt" → r:"合同乙.txt"' in result.output
    assert "虚构正文" not in result.output
    assert visible_json("合同\u202e\x1b\n") == '"合同\\u202e\\u001b\\n"'
