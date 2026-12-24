"""Only independent, unchanged choices may survive a new document scan."""

import json
import re
from dataclasses import replace

import pytest
from typer.testing import CliRunner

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
    validate_decisions,
    write_decisions,
)
from file_toolbox.core.document_batch.resume import resume_decisions

ORDER = "Delivery to the warehouse must take place within seven days after payment."
A = SourceRef("a", "order.txt")
B = SourceRef("b", "copy.txt")
C = SourceRef("b", "培训.txt")
D = SourceRef("a", "附件.txt")
E = SourceRef("a", "未审.txt")


def _batch(tmp_path):
    roots = RootMap({"a": tmp_path / "收件", "b": tmp_path / "转交"})
    for root in roots.paths.values():
        root.mkdir()
    for source, text in [
        (A, ORDER),
        (B, ORDER),
        (C, "下学期骨干教师培训计划，第一批开班"),
        (D, "温室养护另行约定灌溉设备"),
        (E, "宽带网络接入公示"),
    ]:
        roots.path_for(source).write_text(text, encoding="utf-8")
    report = ReviewSession().build(roots)
    chosen = replace(
        draft_decisions(report),
        groups=(
            DecisionGroup((A, B), "reviewed", B),
            DecisionGroup((C,), "reviewed", C),
            DecisionGroup((D,), "supplement", D),
            DecisionGroup((E,)),
        ),
        manual_reviews=(ManualReview(A, "present"), ManualReview(D, validity="valid")),
    )
    path = tmp_path / "已核对.json"
    write_decisions(path, report, chosen)
    return roots, path, chosen


def test_resume_preserves_manual_split_and_does_not_upgrade_pending(tmp_path):
    roots, path, original = _batch(tmp_path)
    report = ReviewSession().build(roots)
    chosen = replace(
        original,
        groups=(DecisionGroup((B,), "reviewed", B), DecisionGroup((A,)), *original.groups[1:]),
    )
    path = tmp_path / "拆分.json"
    write_decisions(path, report, chosen)
    added = SourceRef("b", "财务.txt")
    roots.path_for(added).write_text("奖金发放清单，本次共十人。", encoding="utf-8")
    fresh = ReviewSession().build(roots)
    assert (A, B) in fresh.suggested_groups
    with pytest.raises(ValueError, match="当前输入"):
        load_decisions(path, fresh)
    plan = resume_decisions(path, fresh)
    assert plan.retained_groups == 5 and plan.pending_groups == 3
    assert [change.source for change in plan.changes] == [added]
    assert plan.decisions.groups == (*chosen.groups, DecisionGroup((added,)))
    assert plan.decisions.manual_reviews == chosen.manual_reviews
    assert plan.cleared_reviews == 0
    assert all(group.state == "pending" for group in draft_decisions(fresh).groups)


@pytest.mark.parametrize("change", ["replace", "delete", "move", "copy", "same_name", "revision"])
def test_affected_group_cannot_lend_representative_or_confirmation(tmp_path, change):
    roots, path, original = _batch(tmp_path)
    old = roots.path_for(B)
    added = SourceRef("b", "order.txt" if change == "same_name" else "another.txt")
    new = roots.path_for(added)
    if change == "replace":
        old.write_text("取消订购，作废原件", encoding="utf-8")
    elif change == "delete":
        old.unlink()
    elif change == "move":
        old.rename(new)
    elif change == "copy":
        new.write_text(ORDER, encoding="utf-8")
    elif change == "same_name":
        new.write_text("另一个项目的合同", encoding="utf-8")
    else:
        new.write_text(ORDER.replace("seven", "sixty"), encoding="utf-8")
    report = ReviewSession().build(roots)
    if change == "revision":
        assert any(added in (pair.before, pair.after) for pair in report.comparisons)
    plan = resume_decisions(path, report)
    validate_decisions(report, plan.decisions)
    members = (A,) if change in {"delete", "move"} else (A, B)
    expected = (DecisionGroup(members), *original.groups[1:])
    if new.exists():
        expected += (DecisionGroup((added,)),)
    assert plan.decisions.groups == expected
    assert plan.decisions.manual_reviews == original.manual_reviews[1:]
    assert plan.cleared_reviews == 1 and plan.retained_groups == 3
    if change == "same_name":
        # “另一个项目的合同”和“温室养护另行约定灌溉设备”只共享一个字。
        assert plan.weak_matches == ((D, added),)
    assert {c.source for c in plan.changes if c.reason} == (
        {A, B, added} if new.exists() else {A, B}
    )


def test_entire_removed_group_is_reported_and_not_exportable(tmp_path):
    roots, path, original = _batch(tmp_path)
    for ref in (A, B):
        roots.path_for(ref).unlink()
    report = ReviewSession().build(roots)
    plan = resume_decisions(path, report)
    assert plan.decisions.groups == original.groups[1:]
    assert {c.source for c in plan.changes} == {A, B}
    assert plan.decisions.manual_reviews == original.manual_reviews[1:]


def test_scan_failures_rules_and_unstable_reads_refuse_resume(tmp_path):
    roots, path, _ = _batch(tmp_path)
    report = ReviewSession().build(roots)
    first, *others = report.documents
    unreadable = replace(first, extraction=replace(first.extraction, issues=("read_failed",)))
    for stale in (
        replace(report, documents=(unreadable, *others)),
        replace(report, scan_summary=replace(report.scan_summary, unavailable=1)),
        replace(report, binding=replace(report.binding, rule_version="other")),
        replace(report, binding=replace(report.binding, root_ids=("wrong", "b"))),
        replace(
            report,
            binding=replace(report.binding, scan_coverage_issues=report.binding.documents[:1]),
        ),
    ):
        with pytest.raises(ValueError, match="扫描|规则"):
            resume_decisions(path, stale)
    with pytest.raises(ScanCancelled):
        resume_decisions(path, report, cancel_check=lambda: True)


@pytest.mark.parametrize(
    "defect",
    [
        "root",
        "duplicate_doc",
        "root_as_file",
        "malformed_fields",
        "repeated_member",
        "bad_ref",
        "foreign_rep",
        "missing_group",
        "pending_rep",
        "duplicate_review",
        "bad_version",
        "ai_fields",
        "relations",
        "duplicate_key",
    ],
)
def test_untrusted_choices_cannot_be_repaired_by_removing_an_input(tmp_path, defect):
    roots, path, _ = _batch(tmp_path)
    roots.path_for(B).unlink()
    fresh = ReviewSession().build(roots)
    data = json.loads(path.read_text(encoding="utf-8"))
    group = data["groups"][0]
    docs = data["binding"]["documents"]
    if defect == "root":
        docs[0]["source"]["root_id"] = "other"
    elif defect == "root_as_file":
        bad = {"root_id": "a", "relative_path": "."}
        docs.append({**docs[0], "source": bad})
        data["groups"].append({"members": [bad], "state": "reviewed", "representative": bad})
    elif defect == "malformed_fields":
        docs[0]["fields"] = {"title": None}
    elif defect == "duplicate_doc":
        docs.append(docs[0])
    elif defect == "repeated_member":
        group["members"].append(group["members"][1])
    elif defect == "bad_ref":
        group["members"][1]["relative_path"] = "../outside.txt"
    elif defect == "foreign_rep":
        group["representative"] = data["groups"][1]["members"][0]
    elif defect == "missing_group":
        del data["groups"][0]
    elif defect == "pending_rep":
        group["state"] = "pending"
    elif defect == "duplicate_review":
        data["manual_reviews"].append(data["manual_reviews"][0])
    elif defect == "bad_version":
        data["schema_version"] = True
    elif defect in {"ai_fields", "relations"}:
        data[defect] = [{}]
    payload = json.dumps(data)
    if defect == "duplicate_key":
        payload = '{"groups": [],' + payload[1:]
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        resume_decisions(path, fresh)


def test_cli_resume_preview_exclusion_write_and_strict_reload(tmp_path):
    roots, path, original = _batch(tmp_path)
    new = roots.paths["a"] / "晚到.txt"
    new.write_text("OFFLINE_SECRET", encoding="utf-8")
    output = tmp_path / "续审.json"
    cmd = [
        "document-batch",
        "--root",
        f"a={roots.paths['a']}",
        "--root",
        f"b={roots.paths['b']}",
        "--resume-decisions",
        str(path),
    ]
    runner = CliRunner()

    def snapshot():
        return {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = snapshot()
    assert runner.invoke(app, cmd).exit_code != 0
    cmd.append("--review")
    for options in (
        ["--yes"],
        ["--decisions", str(path)],
        ["--output", str(output), "--yes"],
        ["--compare", "a:order.txt", "--compare", "b:copy.txt"],
        ["--export-dir", str(tmp_path / "out"), "--yes"],
        ["--ai-preview", str(output), "--yes"],
        ["--decision-output", str(path), "--yes"],
    ):
        assert runner.invoke(app, [*cmd, *options]).exit_code != 0
    cmd.extend(["--decision-output", str(output)])
    preview = runner.invoke(app, cmd)
    assert preview.exit_code == 0
    assert "保留原分组 4" in preview.output and "2 组待定" in preview.output
    assert "已选代表 2 组" in preview.output and "补充协议 1 组" in preview.output
    assert 'a:"晚到.txt"' in preview.output and "新增" in preview.output
    assert "OFFLINE_SECRET" not in preview.output
    assert snapshot() == before
    cmd.append("--yes")
    assert runner.invoke(app, cmd).exit_code == 0
    assert runner.invoke(app, cmd).exit_code != 0
    assert snapshot() == {**before, output: output.read_bytes()}
    decoded = load_decisions(output, ReviewSession().build(roots))
    assert decoded.groups[:-1] == original.groups
    assert decoded.groups[-1] == DecisionGroup((SourceRef("a", new.name),))
    assert decoded.manual_reviews == original.manual_reviews
    assert b"OFFLINE_SECRET" not in output.read_bytes()


def test_matching_title_without_extractable_text_still_undoes_choice(tmp_path):
    roots, path, _ = _batch(tmp_path)
    (roots.paths["b"] / "附件.doc").write_bytes(b"legacy")
    report = ReviewSession().build(roots)
    plan = resume_decisions(path, report)
    assert not report.comparisons
    assert plan.decisions.groups[2] == DecisionGroup((D,))
    assert plan.cleared_reviews == 1
    assert any(c.source == D and "标题" in c.reason for c in plan.changes)


def test_missing_members_must_have_fields_from_the_same_rules(tmp_path):
    roots, _, original = _batch(tmp_path)
    rules = NamingRules((NamingRule("stem", "filename", re.compile(r"(?P<title>.+)\.txt")),))
    report = ReviewSession().build(roots, rules=rules)
    path = tmp_path / "分类.json"
    write_decisions(path, report, replace(original, binding=report.binding))
    roots.path_for(B).unlink()
    fresh = ReviewSession().build(roots, rules=rules)
    assert resume_decisions(path, fresh).decisions.groups[0] == DecisionGroup((A,))
    data = json.loads(path.read_text(encoding="utf-8"))
    old = next(
        d for d in data["binding"]["documents"] if d["source"]["relative_path"] == "copy.txt"
    )
    old["fields"]["title"]["conflict"] = 0  # 不能把数字 0 当成 JSON 的 false
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="命名字段"):
        resume_decisions(path, fresh)


@pytest.mark.parametrize("name", ["~$假.txt", ".file_toolbox/假.txt", "order.txt/假.txt"])
def test_unscannable_old_representative_cannot_reset_a_real_group(tmp_path, name):
    roots, path, _ = _batch(tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    fake = {"root_id": "a", "relative_path": name}
    docs = data["binding"]["documents"]
    docs.insert(0, {**docs[0], "source": fake})
    group = data["groups"][0]
    group["members"].append(fake)
    group["representative"] = fake
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="原决定"):
        resume_decisions(path, ReviewSession().build(roots))


def test_manual_naming_override_requires_an_old_document(tmp_path):
    roots, _, original = _batch(tmp_path)
    report = ReviewSession().build(roots, rules=NamingRules(manual={C: {"title": "教师培训"}}))
    path = tmp_path / "含人工命名.json"
    chosen = replace(original, binding=report.binding)
    write_decisions(path, report, chosen)
    assert resume_decisions(path, report).decisions == chosen

    data = json.loads(path.read_text(encoding="utf-8"))
    binding = data["binding"]
    source = binding["naming_overrides"][0]["source"]
    binding["documents"] = [doc for doc in binding["documents"] if doc["source"] != source]
    del data["groups"][1]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="人工命名"):
        resume_decisions(path, report)


@pytest.mark.parametrize(("repeats", "keep"), [(50, True), (170, False)])
def test_shortened_summary_alone_does_not_reset_an_unrelated_choice(tmp_path, repeats, keep):
    roots = RootMap({"a": tmp_path / "交付"})
    roots.paths["a"].mkdir()
    old = SourceRef("a", "采购.txt")
    new = SourceRef("a", "运输.txt")
    roots.path_for(old).write_text("按要求" + "设备采购清单" * repeats, encoding="utf-8")
    report = ReviewSession().build(roots)
    reviewed = replace(
        draft_decisions(report),
        groups=(DecisionGroup((old,), "reviewed", old),),
        manual_reviews=(ManualReview(old, "present"),),
    )
    path = tmp_path / "原决定.json"
    write_decisions(path, report, reviewed)
    roots.path_for(new).write_text("按要求" + "运输合同条款" * repeats, encoding="utf-8")
    fresh = ReviewSession().build(roots)
    (pair,) = fresh.comparisons
    assert pair.kind == "candidate_only" and "excerpt_limit" in pair.issues
    assert ("diff_work_limit" in pair.issues) != keep
    plan = resume_decisions(path, fresh)
    assert plan.decisions.groups[0] == (reviewed.groups[0] if keep else DecisionGroup((old,)))
    assert plan.decisions.manual_reviews == (reviewed.manual_reviews if keep else ())
    assert plan.weak_matches == (((old, new),) if keep else ())


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("采购　合同.txt", "采购　合同"),
        ("本月.txt", "采购  合同"),
        ("采购　合同.txt", "采购合同别名"),
    ],
)
def test_resume_compares_stems_even_when_only_one_format_has_a_rule_title(tmp_path, name, title):
    roots = RootMap({"a": tmp_path / "来源"})
    roots.paths["a"].mkdir()
    old = SourceRef("a", name)
    roots.path_for(old).write_text("已签章版本", encoding="utf-8")
    rules = NamingRules(manual={old: {"title": title}})
    report = ReviewSession().build(roots, rules=rules)
    reviewed = replace(
        draft_decisions(report),
        groups=(DecisionGroup((old,), "reviewed", old),),
        manual_reviews=(ManualReview(old, "present"),),
    )
    path = tmp_path / "旧决定.json"
    write_decisions(path, report, reviewed)
    new = SourceRef("a", "采购　合同.doc")
    roots.path_for(new).write_bytes(b"legacy")
    fresh = ReviewSession().build(roots, rules=rules)
    plan = resume_decisions(path, fresh)
    assert plan.decisions.groups == (DecisionGroup((old,)), DecisionGroup((new,)))
    assert plan.cleared_reviews == 1
    assert any(change.source == old and "干名" in change.reason for change in plan.changes)
