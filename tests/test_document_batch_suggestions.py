"""#192 文档 AI 建议：逐字段范围、逐字段证据、真实核对、采纳进计划与分开持久化。"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Sequence
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from file_toolbox.core.document_ai import (
    NotEnabled,
    ServiceConfig,
    Suggestion,
    Suggestions,
    prepare_preview,
    request_suggestions,
)
from file_toolbox.core.document_batch import (
    FIELD_NAMES,
    PUBLISH_DIR,
    AcceptedField,
    DecisionGroup,
    ExportConfig,
    InputsChanged,
    NamingRule,
    NamingRules,
    ReviewDecisions,
    ReviewSession,
    RootMap,
    ScanCancelled,
    SourceRef,
    SuggestionSet,
    adopt_fields,
    build_scope,
    changed_input,
    draft_decisions,
    edit_accepted,
    execute_export,
    load_decisions,
    load_suggestions,
    parse_suggestions,
    plan_export,
    plan_selection,
    reject_fields,
    request_checked,
    suggestions,
    to_accepted,
    validate_decisions,
    write_decisions,
    write_suggestions,
)
from file_toolbox.core.document_batch.ai_fields import validate_accepted_value
from file_toolbox.core.document_batch.suggestions import (
    load_preview,
    request_chars,
    requested_fields,
    write_preview,
)

DOCS = {
    "甲项目/甲项目_2023_REF-123_V1.txt": (
        "甲项目采购合同\n"
        "项目：甲项目\n"
        "文件编号：REF-123\n"
        "版本：V1\n"
        "签订日期：2023年5月\n"
        "目录\n"
        "第一条 范围\n"
        "第二条 付款\n"
        "本协议引用其他文件 REF-888 作为附件。\n"
        "甲方：某某公司\n"
        "乙方：某某单位\n"
        "2023年5月10日\n"
    ),
    "甲项目/乙项目_2024_REF-222_V2.txt": (
        "乙项目服务协议\n编号：REF-222\n版本 V2\n二〇二四年\n联系人：张三\n"
    ),
    "乙项目/说明.txt": "说明文件，无编号信息。\n正文路径 C:\\Users\\someone\\secret.txt 不应发送。\n",
    "补充协议.txt": "补充条款：付款期限延长至 60 天。",
}
RULES = NamingRules(
    rules=(NamingRule("names", "filename", re.compile(r"(?P<project>.+?)_(?P<year>\d{4})_")),)
)


def _write(root: Path, mapping: dict[str, str]) -> None:
    for name, body in mapping.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


@pytest.fixture
def batch(tmp_path: Path) -> SimpleNamespace:
    src = tmp_path / "src"
    _write(src, DOCS)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots, rules=RULES)
    return SimpleNamespace(
        roots=roots,
        report=report,
        out=tmp_path / "out",
        config=ExportConfig(),
        service=ServiceConfig(
            enabled=True,
            endpoint="http://127.0.0.1:9/v1",
            model="fake-model",
            allow_plain_http=True,
        ),
    )


def _source(name: str) -> SourceRef:
    return SourceRef("r", name)


CONTRACT = _source("甲项目/甲项目_2023_REF-123_V1.txt")
SERVICE = _source("甲项目/乙项目_2024_REF-222_V2.txt")
NOTE = _source("乙项目/说明.txt")


def _all(docs=DOCS, rules=RULES, **service):
    return SimpleNamespace


@pytest.fixture
def scoped(batch: SimpleNamespace) -> SimpleNamespace:
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT, SERVICE], "selected", batch.service
    )
    return SimpleNamespace(batch=batch, prepared=prepared)


# ------------------------------------------------------------------ 逐字段范围


def _planned(report, sources, mode, config) -> dict[SourceRef, tuple[str, ...]]:
    return {doc.scan.source: names for doc, names in plan_selection(report, sources, mode, config)}


def test_empty_mode_requests_only_missing_fields_per_file(batch: SimpleNamespace) -> None:
    """已有项目、年度的文件仍可只补编号：逐字段过滤，而不是整份文件排除。"""
    planned = _planned(batch.report, [CONTRACT, SERVICE, NOTE], "empty", batch.config)
    assert set(planned[CONTRACT]) == {
        "category",
        "document_number",
        "version",
        "name",
        "target_dir",
    }
    assert set(planned[SERVICE]) == {"category", "document_number", "version", "name", "target_dir"}
    # 说明.txt 没有任何字段：全部字段都请求
    assert set(planned[NOTE]) == set(FIELD_NAMES)


def test_conflict_mode_requests_only_conflicting_fields(batch: SimpleNamespace) -> None:
    rules = NamingRules(
        rules=(NamingRule("a", "filename", re.compile(r"(?P<version>V\d)")),),
        manual={CONTRACT: {"version": "V9", "project": "甲项目"}},
    )
    report = ReviewSession().build(batch.roots, rules=rules)
    planned = _planned(report, [CONTRACT, SERVICE], "conflict", batch.config)
    assert planned[CONTRACT] == ("version",)  # 项目有 manual + rule 一致，不算冲突
    assert SERVICE not in planned  # 没有任何冲突字段的文件不发送


def test_selected_mode_and_scope_errors(batch: SimpleNamespace) -> None:
    planned = plan_selection(batch.report, [CONTRACT, CONTRACT, SERVICE], "selected", batch.config)
    assert [doc.scan.source for doc, _ in planned] == [CONTRACT, SERVICE]
    with pytest.raises(ValueError, match="显式选中"):
        plan_selection(batch.report, [], "selected", batch.config)
    with pytest.raises(ValueError, match="不在当前扫描中"):
        plan_selection(batch.report, [SourceRef("r", "不存在.txt")], "selected", batch.config)
    with pytest.raises(ValueError, match="没有符合"):
        plan_selection(batch.report, [NOTE], "conflict", batch.config)


def test_scope_samples_title_page_toc_signature_and_skips_absolute_paths(
    scoped: SimpleNamespace,
) -> None:
    prepared = scoped.prepared
    item = prepared.items[0]
    sections = {section.section: section for section in item.sections}
    assert set(sections) == {"title", "first_page", "toc", "signature"}
    assert sections["title"].first_location == "line:1"
    assert item.evidence_ids and all(one.startswith("d1-b") for one in item.evidence_ids)
    assert "REF-123" in " ".join(evidence.text for evidence in prepared.scope.evidence)
    analysis = prepared.scope.items[0]
    assert analysis.fields["requested_fields"].split(",") == list(FIELD_NAMES)
    assert "project=甲项目[rule:names]" in analysis.fields["existing_fields"]
    # 说明.txt 的绝对路径片段不发送，且在采样范围里明示
    prepared_note = build_scope(
        scoped.batch.roots,
        scoped.batch.report,
        scoped.batch.config,
        [NOTE],
        "selected",
        scoped.batch.service,
    )
    note = prepared_note.items[0]
    assert note.skipped_blocks == 1
    assert "含绝对路径未发送" in note.describe()
    assert not any("secret.txt" in evidence.text for evidence in prepared_note.scope.evidence)


def test_disabled_service_refuses_scope_without_network(batch: SimpleNamespace) -> None:
    with pytest.raises(NotEnabled):
        build_scope(
            batch.roots,
            batch.report,
            batch.config,
            [CONTRACT],
            "selected",
            replace(batch.service, enabled=False),
        )


def test_preview_describes_actual_sampling_range(scoped: SimpleNamespace) -> None:
    preview = prepare_preview(scoped.batch.service, scoped.prepared.scope)
    lines = scoped.prepared.describe(preview)
    text = "\n".join(lines)
    assert "目标服务：http://127.0.0.1:9/v1" in text
    assert "模型：fake-model" in text
    assert "处理选中项的全部字段" in text
    assert "标题（1 块" in text and "落款（" in text and "目录（" in text
    assert "请求字段：分类、项目、年度、文件编号、版本、名称、目标相对目录" in text
    assert text.rstrip().endswith(preview.body_json.rstrip())
    assert "REF-123" in preview.body_json and "secret" not in preview.body_json


# ------------------------------------------------------------------ 逐字段证据核对


def _suggest(item_id: str, data: dict[str, object], evidence_ids=()) -> Suggestion:
    return Suggestion(item_id, tuple(evidence_ids), data)


def _parse(prepared, *suggestions):
    return parse_suggestions(
        Suggestions(prepared.scope.batch_id, tuple(suggestions)), prepared, None
    )


def _data(**values) -> dict[str, object]:
    data: dict[str, object] = dict.fromkeys(FIELD_NAMES)
    data.update({"pending": [], "field_evidence": {name: [] for name in FIELD_NAMES}})
    for key, value in values.items():
        if key in FIELD_NAMES:
            data[key] = value
        else:
            data[key] = value
    return data


@pytest.fixture
def scoped_one(batch: SimpleNamespace) -> SimpleNamespace:
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT], "selected", batch.service
    )
    return SimpleNamespace(batch=batch, prepared=prepared)


def _block_of(prepared, needle: str, index: int = 0) -> str:
    item = prepared.items[index]
    for block, evidence_id in zip(item.blocks, item.evidence_ids, strict=True):
        if needle in block.text:
            return evidence_id
    raise AssertionError(f"采样中没有 {needle}")


def test_valid_suggestion_requires_value_in_cited_evidence(scoped_one: SimpleNamespace) -> None:
    prepared = scoped_one.prepared
    number = _block_of(prepared, "文件编号：REF-123")
    version = _block_of(prepared, "版本：V1")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                document_number="REF-123",
                field_evidence={"document_number": [number], "version": [version]},
                version="V1",
            ),
            [number, version],
        ),
    )
    field = parsed.documents[0].field("document_number")
    assert field.state == "valid" and field.value == "REF-123"
    assert field.evidence_ids == (number,)
    assert parsed.documents[0].field("version").state == "valid"


def test_value_in_other_block_but_not_cited_is_pending(scoped_one: SimpleNamespace) -> None:
    prepared = scoped_one.prepared
    title = _block_of(prepared, "采购合同")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(document_number="REF-123", field_evidence={"document_number": [title]}),
            [title],
        ),
    )
    field = parsed.documents[0].field("document_number")
    assert field.state == "pending" and "引用的证据片段中未找到该值" in field.reason


def test_reference_to_other_document_is_pending(scoped_one: SimpleNamespace) -> None:
    """“本协议引用其他文件 REF-888”不能当成本文件编号，即使模型引用了这一块。"""
    prepared = scoped_one.prepared
    ref_block = _block_of(prepared, "REF-888")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(document_number="REF-888", field_evidence={"document_number": [ref_block]}),
            [ref_block],
        ),
    )
    field = parsed.documents[0].field("document_number")
    assert field.state == "pending" and "引用其他文件" in field.reason


def test_self_declared_number_passes_even_with_reference_elsewhere(
    scoped_one: SimpleNamespace,
) -> None:
    prepared = scoped_one.prepared
    number = _block_of(prepared, "文件编号：REF-123")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(document_number="REF-123", field_evidence={"document_number": [number]}),
            [number],
        ),
    )
    assert parsed.documents[0].field("document_number").state == "valid"


def test_missing_citation_or_fabricated_value_is_pending(scoped_one: SimpleNamespace) -> None:
    prepared = scoped_one.prepared
    no_citation = _parse(prepared, _suggest("d1", _data(document_number="REF-123")))
    field = no_citation.documents[0].field("document_number")
    assert field.state == "pending" and "未引用" in field.reason
    fabricated = _parse(prepared, _suggest("d1", _data(year="2099")))
    assert fabricated.documents[0].field("year").state == "pending"
    assert "未在所给证据" in fabricated.documents[0].field("year").reason


def test_model_pending_known_conflict_and_unknown_category(batch: SimpleNamespace) -> None:
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT, SERVICE], "selected", batch.service
    )
    number = _block_of(prepared, "文件编号：REF-123")
    title = _block_of(prepared, "服务协议", 1)
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                document_number="REF-123",
                category="全新分类",  # 同一条目不能出现两次：三个场景合并进 d1
                field_evidence={"document_number": [number]},
                pending=["document_number"],
            ),
            [number],
        ),
        # 规则从文件名给出乙项目，模型却建议“服务协议”：与已有值不同，待核实
        _suggest("d2", _data(project="服务协议", field_evidence={"project": [title]}), [title]),
    )
    doc, service = (one.field for one in parsed.documents)
    assert doc("document_number").state == "pending"
    assert "模型标记" in doc("document_number").reason
    assert service("project").state == "pending"
    assert "与已有值「乙项目」" in service("project").reason
    assert doc("category").state == "pending"
    assert "不在已有分类" in doc("category").reason


def test_extension_change_escape_and_reserved_names_are_rejected(
    scoped_one: SimpleNamespace,
) -> None:
    prepared = scoped_one.prepared
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                name="REF-123.pdf",
                target_dir="../乙项目",
            ),
        ),
    )
    doc = parsed.documents[0]
    assert doc.field("name").state == "invalid" and "扩展名" in doc.field("name").reason
    assert (
        doc.field("target_dir").state == "invalid"
        and "不允许的片段" in doc.field("target_dir").reason
    )
    if os.name == "nt":
        reserved = _parse(prepared, _suggest("d1", _data(name="CON.txt")))
        assert reserved.documents[0].field("name").state == "invalid"


def test_unrequested_fields_are_dropped_per_field(scoped_one: SimpleNamespace) -> None:
    prepared = build_scope(
        scoped_one.batch.roots,
        scoped_one.batch.report,
        scoped_one.batch.config,
        [CONTRACT],
        "empty",
        scoped_one.batch.service,
    )
    assert set(prepared.items[0].requested) == {
        "category",
        "document_number",
        "version",
        "name",
        "target_dir",
    }
    number = _block_of(prepared, "文件编号：REF-123")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                project="乙项目",
                document_number="REF-123",
                field_evidence={"document_number": [number]},
            ),
            [number],
        ),
    )
    doc = parsed.documents[0]
    assert doc.field("project").state == "empty" and doc.field("project").value == ""
    assert doc.field("document_number").state == "valid"


def test_same_suggested_target_across_files_is_flagged(scoped: SimpleNamespace) -> None:
    prepared = build_scope(
        scoped.batch.roots,
        scoped.batch.report,
        scoped.batch.config,
        [CONTRACT, SERVICE],
        "selected",
        scoped.batch.service,
    )
    parsed = _parse(
        prepared,
        _suggest("d1", _data(category="未分类", name="合同_V1.txt")),
        _suggest("d2", _data(category="未分类", name="合同_V1.txt")),
    )
    names = [parsed.documents[index].field("name") for index in (0, 1)]
    assert all(one.state == "pending" and "同名" in one.reason for one in names)


def test_name_tokens_must_come_from_evidence(scoped_one: SimpleNamespace) -> None:
    """名称的每个片段都要出现在模型引用的证据里；不引用或引用别处都不能“可采纳”。"""
    prepared = scoped_one.prepared
    cited = [
        _block_of(prepared, "采购合同"),
        _block_of(prepared, "签订日期"),
        _block_of(prepared, "文件编号：REF-123"),
        _block_of(prepared, "版本：V1"),
    ]
    uncited = _parse(prepared, _suggest("d1", _data(name="甲项目_2023_REF-123_V1.txt")))
    assert uncited.documents[0].field("name").state == "pending"
    assert "未引用" in uncited.documents[0].field("name").reason
    good = _parse(
        prepared,
        _suggest(
            "d1", _data(name="甲项目_2023_REF-123_V1.txt", field_evidence={"name": cited}), cited
        ),
    )
    assert good.documents[0].field("name").state == "valid"
    odd = _parse(prepared, _suggest("d1", _data(name="凭空产生_2023.txt")))
    assert odd.documents[0].field("name").state == "pending"


def test_name_borrowing_referenced_number_is_pending(scoped_one: SimpleNamespace) -> None:
    """编号片段来自“引用其他文件 REF-888”：即使引用了那一块也不能进文件名。"""
    prepared = scoped_one.prepared
    ref_block = _block_of(prepared, "REF-888")
    version = _block_of(prepared, "版本：V1")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(name="甲项目_REF-888_V1.txt", field_evidence={"name": [ref_block, version]}),
            [ref_block, version],
        ),
    )
    field = parsed.documents[0].field("name")
    assert field.state == "pending" and "引用其他文件" in field.reason


def test_single_character_name_tokens_are_not_adoptable(scoped_one: SimpleNamespace) -> None:
    """无意义文件名：单字符片段被丢弃后没有任何有意义的片段，不能“可采纳”。"""
    prepared = scoped_one.prepared
    title = _block_of(prepared, "采购合同")
    for junk in ("合.txt", "a_b.txt", "x.txt"):
        parsed = _parse(
            prepared, _suggest("d1", _data(name=junk, field_evidence={"name": [title]}), [title])
        )
        field = parsed.documents[0].field("name")
        assert field.state == "pending", junk


# ------------------------------------------------------------------ 采纳与计划


def _reviewed(report, *sources: SourceRef) -> ReviewDecisions:
    groups = []
    for group in draft_decisions(report).groups:
        members = set(group.members)
        if members & set(sources):
            groups.append(DecisionGroup(group.members, "reviewed", next(iter(members))))
        else:
            groups.append(group)
    return ReviewDecisions(report.binding, tuple(groups))


def test_plan_uses_adopted_category_dir_and_name_but_never_manual(batch: SimpleNamespace) -> None:
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT, SERVICE], "selected", batch.service
    )
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(category="合同", target_dir="甲项目/2023", name="甲项目_2023_REF-123_V1.txt"),
        ),
        _suggest("d2", _data(category="合同", name="乙项目_2024_REF-222_V2.txt")),
    )
    # “合同”不在已有分类里：只能作为待核实项由用户显式采纳
    assert parsed.documents[0].field("category").state == "pending"
    accepted = to_accepted(parsed.documents[0], parsed.model, include_pending=True) + to_accepted(
        parsed.documents[1], parsed.model, include_pending=True
    )
    config = replace(batch.config, manual={SERVICE: "人工分类"})
    decisions = replace(_reviewed(batch.report, CONTRACT, SERVICE), ai_fields=accepted)
    plan = plan_export(batch.roots, batch.report, decisions, config, batch.out)
    items = {item.source: item for item in plan.items}
    contract = items[CONTRACT]
    assert contract.category == "合同" and contract.reason_code == "ai_category"
    assert contract.target == f"{PUBLISH_DIR}/合同/甲项目/2023/甲项目_2023_REF-123_V1.txt"
    service = items[SERVICE]
    # 人工分类永远优先于 AI 分类；但采纳的名称仍生效
    assert service.category == "人工分类" and service.reason_code == "manual_category"
    assert service.target == f"{PUBLISH_DIR}/人工分类/甲项目/乙项目_2024_REF-222_V2.txt"


def test_rejecting_everything_yields_the_same_plan_as_without_ai(batch: SimpleNamespace) -> None:
    base = plan_export(
        batch.roots, batch.report, _reviewed(batch.report, CONTRACT), batch.config, batch.out
    )
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT], "selected", batch.service
    )
    parsed = _parse(prepared, _suggest("d1", _data(category="合同", name="新名字.txt")))
    rejected = replace(
        parsed,
        rejected=frozenset(
            {
                ("r:甲项目/甲项目_2023_REF-123_V1.txt", "category"),
                ("r:甲项目/甲项目_2023_REF-123_V1.txt", "name"),
            }
        ),
    )
    kept = tuple(
        one
        for one in to_accepted(parsed.documents[0], parsed.model)
        if not rejected.is_rejected(one.source, one.name)
    )
    assert kept == ()
    decisions = replace(_reviewed(batch.report, CONTRACT), ai_fields=kept)
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    assert [(i.source, i.target, i.reason_code) for i in plan.items] == [
        (i.source, i.target, i.reason_code) for i in base.items
    ]


def test_same_target_collision_is_conflict_not_overwrite(batch: SimpleNamespace) -> None:
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT, SERVICE], "selected", batch.service
    )
    parsed = _parse(
        prepared,
        _suggest("d1", _data(name="相同.txt")),
        _suggest("d2", _data(name="相同.txt")),
    )
    accepted = to_accepted(
        parsed.documents[0], parsed.model, ("name",), include_pending=True
    ) + to_accepted(parsed.documents[1], parsed.model, ("name",), include_pending=True)
    decisions = replace(_reviewed(batch.report, CONTRACT, SERVICE), ai_fields=accepted)
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    flagged = [item for item in plan.items if item.status == "conflict"]
    assert {item.source for item in flagged} == {CONTRACT, SERVICE}
    assert all(item.reason_code == "target_collision" for item in flagged)
    assert not batch.out.exists()


def test_decisions_round_trip_with_ai_fields_and_stale_rejected(
    batch: SimpleNamespace, tmp_path: Path
) -> None:
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT], "selected", batch.service
    )
    number = _block_of(prepared, "文件编号：REF-123")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(document_number="REF-123", field_evidence={"document_number": [number]}),
            [number],
        ),
    )
    accepted = to_accepted(parsed.documents[0], parsed.model)
    decisions = replace(_reviewed(batch.report, CONTRACT), ai_fields=accepted)
    path = tmp_path / "decisions.json"
    write_decisions(path, batch.report, decisions)
    raw = json.loads(path.read_text("utf-8"))
    assert (
        raw["ai_fields"][0]["value"] == "REF-123" and raw["ai_fields"][0]["model"] == "fake-model"
    )
    loaded = load_decisions(path, batch.report)
    assert loaded.ai_fields == accepted
    # 旧版决定文件（无 ai_fields 键）照常载入
    legacy = dict(raw)
    legacy.pop("ai_fields")
    (tmp_path / "legacy.json").write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    assert load_decisions(tmp_path / "legacy.json", batch.report).ai_fields == ()
    # 文件变化后旧采纳不能复用
    stale = replace(decisions, ai_fields=(replace(accepted[0], sha256="0" * 64),))
    with pytest.raises(ValueError, match="内容已变化"):
        plan_export(batch.roots, batch.report, stale, batch.config, batch.out)


def test_stale_fingerprint_is_rejected_at_decision_validation(batch: SimpleNamespace) -> None:
    stale = replace(
        _reviewed(batch.report, CONTRACT),
        ai_fields=(AcceptedField(CONTRACT, "category", "合同", "0" * 64, "m"),),
    )
    with pytest.raises(ValueError, match="内容已变化"):
        plan_export(batch.roots, batch.report, stale, batch.config, batch.out)


def test_adopt_and_reject_helpers_replace_per_source_and_name(batch: SimpleNamespace) -> None:
    accepted = (
        AcceptedField(CONTRACT, "category", "合同", "a" * 64, "m"),
        AcceptedField(CONTRACT, "name", "甲项目_2023_REF-123_V1.txt", "a" * 64, "m"),
    )
    merged = adopt_fields(accepted, (AcceptedField(CONTRACT, "category", "协议", "a" * 64, "m"),))
    assert [one.value for one in merged] == ["协议", "甲项目_2023_REF-123_V1.txt"]
    from file_toolbox.core.document_batch import reject_fields

    assert reject_fields(merged, ((CONTRACT, "category"),)) == (accepted[1],)


def _digest(report, source: SourceRef) -> str:
    return next(doc.scan.sha256 or "" for doc in report.documents if doc.scan.source == source)


def test_report_records_ai_fields_and_rerun_detects_change(
    batch: SimpleNamespace, tmp_path: Path
) -> None:
    digest = _digest(batch.report, CONTRACT)
    accepted = (AcceptedField(CONTRACT, "category", "合同", digest or "x", "m"),)
    decisions = replace(_reviewed(batch.report, CONTRACT), ai_fields=accepted)
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    result = execute_export(plan, batch.roots)
    assert result.report is not None
    rows = [json.loads(line) for line in result.report.read_text("utf-8").splitlines()]
    entry = next(
        row
        for row in rows
        if row.get("type") == "export_entry"
        and row["source"]["relative_path"] == CONTRACT.relative_path
    )
    assert entry["ai_fields"] == {
        "category": {
            "value": "合同",
            "source": "ai",
            "model": "m",
            "evidence_ids": [],
            "edited": False,
        }
    }
    # 改了采纳值再跑：旧报告不再代表当前结果，拒绝沿用
    changed = replace(
        decisions, ai_fields=(AcceptedField(CONTRACT, "category", "协议", digest, "m"),)
    )
    plan2 = plan_export(batch.roots, batch.report, changed, batch.config, batch.out)
    with pytest.raises(ValueError, match="已变化"):
        execute_export(plan2, batch.roots)


# ------------------------------------------------------------------ 建议文件


def test_suggestions_file_round_trip_and_stale(batch: SimpleNamespace, tmp_path: Path) -> None:
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT], "selected", batch.service
    )
    number = _block_of(prepared, "文件编号：REF-123")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(document_number="REF-123", field_evidence={"document_number": [number]}),
            [number],
        ),
    )
    rejected = parsed.with_rejected({("r:甲项目/甲项目_2023_REF-123_V1.txt", "version")})
    path = tmp_path / "suggestions.json"
    write_suggestions(path, rejected)
    assert json.loads(path.read_text("utf-8"))["type"] == "document_ai_suggestions"
    loaded = load_suggestions(path, batch.report, batch.config)
    assert loaded.documents[0].field("document_number").state == "valid"
    assert loaded.rejected == rejected.rejected
    assert loaded.evidence[number] == parsed.evidence[number]  # 被引用的证据片段一并保存
    with pytest.raises(FileExistsError):
        write_suggestions(path, parsed)
    # 文件变化 → 指纹不符 → 整份失效
    target = batch.roots.paths["r"] / CONTRACT.relative_path
    target.write_text(DOCS[CONTRACT.relative_path] + "\n", encoding="utf-8")
    changed = ReviewSession().build(batch.roots, rules=RULES)
    with pytest.raises(ValueError, match="已变化"):
        load_suggestions(path, changed, batch.config)


# ------------------------------------------------------------------ 单次请求闭环（本机模拟端点）


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.state.append(json.loads(body))
        request = json.loads(body)
        schema = request["response_format"]["json_schema"]["schema"]["properties"]["suggestions"][
            "items"
        ]["properties"]
        assert set(schema["field_evidence"]["properties"]) == set(FIELD_NAMES)
        assert schema["field_evidence"]["required"] == list(FIELD_NAMES)
        content = json.dumps(
            {
                "suggestions": [
                    {
                        "item_id": "d1",
                        "evidence_ids": ["d1-b2"],
                        "category": None,
                        "project": None,
                        "year": None,
                        "document_number": "REF-123",
                        "version": None,
                        "name": None,
                        "target_dir": None,
                        "pending": [],
                        "field_evidence": {
                            "category": [],
                            "project": [],
                            "year": [],
                            "document_number": ["d1-b2"],
                            "version": [],
                            "name": [],
                            "target_dir": [],
                        },
                    }
                ]
            }
        )
        message = {"finish_reason": "stop", "message": {"content": content}}
        payload = json.dumps({"choices": [message]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def test_single_request_round_trip_with_local_endpoint(batch: SimpleNamespace) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.state = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        service = replace(
            batch.service,
            endpoint=f"http://127.0.0.1:{server.server_address[1]}/v1",
            timeout_seconds=5.0,
        )
        prepared = build_scope(
            batch.roots, batch.report, batch.config, [CONTRACT], "selected", service
        )
        preview = prepare_preview(service, prepared.scope)
        result = request_suggestions(service, prepared.scope, preview)
    finally:
        server.shutdown()
        server.server_close()
    assert len(server.state) == 1  # 单次批次请求
    parsed = parse_suggestions(result, prepared, batch.roots)
    field = parsed.documents[0].field("document_number")
    assert field.state == "valid" and field.evidence_ids == ("d1-b2",)


# ---------------------------------------------------------- 独立审阅回归（主审）


def _service(**overrides) -> ServiceConfig:
    base = ServiceConfig(
        enabled=True,
        endpoint="http://127.0.0.1:9/v1",
        model="fake-model",
        allow_plain_http=True,
    )
    return replace(base, **overrides) if overrides else base


def _scope_for(
    tmp_path: Path,
    docs: dict[str, str],
    *,
    rules: NamingRules | None = RULES,
    config: ExportConfig | None = None,
    sources: Sequence[SourceRef] | None = None,
    service: ServiceConfig | None = None,
):
    src = tmp_path / "src"
    _write(src, docs)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots, rules=rules)
    selected = list(sources) if sources is not None else [SourceRef("r", next(iter(docs)))]
    return build_scope(
        roots, report, config or ExportConfig(), selected, "selected", service or _service()
    )


def _service_for(tmp_path: Path, path: Path, sample_budget: int) -> ServiceConfig:
    """服务上限 = 该文件不带正文时的实际请求体长度 + sample_budget：精确控制单文件的采样预算。"""
    prepared = _scope_for(
        tmp_path, {}, sources=[SourceRef("r", path.name)], service=_service(max_input_chars=200_000)
    )
    bare = replace(
        prepared.scope,
        evidence=(),
        items=tuple(replace(one, evidence_ids=()) for one in prepared.scope.items),
    )
    return _service(max_input_chars=request_chars(_service(), bare) + sample_budget)


def test_reference_and_number_in_one_clause_stay_pending(tmp_path: Path) -> None:
    """“引用编号 REF-888 的附件”“依据主合同（编号：HT-2023-001）”：引用与编号同句一律待核实。"""
    body = (
        "甲项目采购合同\n项目：甲项目\n"
        "本协议引用编号 REF-888 的附件。\n"
        "依据主合同（编号：HT-2023-001）执行。\n甲方：某某公司\n"
    )
    prepared = _scope_for(tmp_path, {CONTRACT.relative_path: body})
    for value in ("REF-888", "HT-2023-001"):
        block = _block_of(prepared, value)
        parsed = _parse(
            prepared,
            _suggest(
                "d1",
                _data(document_number=value, field_evidence={"document_number": [block]}),
                [block],
            ),
        )
        field = parsed.documents[0].field("document_number")
        assert field.state == "pending" and "引用其他文件" in field.reason


def test_category_differing_from_rule_or_manual_category_is_pending(tmp_path: Path) -> None:
    """规则/人工已确定分类时，AI 给出不同分类只能待核实，不能让文件进入别的目录。"""
    config = ExportConfig(category_field="project")
    prepared = _scope_for(tmp_path, DOCS, config=config, sources=[CONTRACT])
    title = _block_of(prepared, "采购合同")
    parsed = _parse(
        prepared,
        _suggest("d1", _data(category="乙项目", field_evidence={"category": [title]}), [title]),
    )
    field = parsed.documents[0].field("category")
    assert field.state == "pending" and "规则" in field.reason and "甲项目" in field.reason
    manual = replace(config, manual={CONTRACT: "合同"})
    prepared = _scope_for(tmp_path, DOCS, config=manual, sources=[CONTRACT])
    parsed = _parse(
        prepared,
        _suggest("d1", _data(category="甲项目", field_evidence={"category": [title]}), [title]),
    )
    field = parsed.documents[0].field("category")
    assert field.state == "pending" and "人工" in field.reason


def test_target_dir_conflicting_with_directory_project_is_pending(tmp_path: Path) -> None:
    """目录在项目甲、正文写项目乙：目标目录指向乙只能待核实；与所在目录一致的可采纳。"""
    docs = {
        "甲项目/合同_2023_REF-1_V1.txt": (
            "甲项目采购合同\n项目：乙项目\n文件编号：REF-1\n版本：V1\n签订日期：2023年\n"
        )
    }
    rules = NamingRules(
        rules=(NamingRule("dir", "relative_path", re.compile(r"^(?P<project>[^/]+)/")),)
    )
    prepared = _scope_for(tmp_path, docs, rules=rules)
    body = _block_of(prepared, "项目：乙项目")
    date = _block_of(prepared, "签订日期")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(target_dir="乙项目/2023", field_evidence={"target_dir": [body, date]}),
            [body, date],
        ),
    )
    field = parsed.documents[0].field("target_dir")
    assert field.state == "pending" and "当前目录对应的项目" in field.reason
    # 各段只出现在相对路径里（未引用证据）也不能可采纳
    parsed = _parse(prepared, _suggest("d1", _data(target_dir="甲项目/2023")))
    assert parsed.documents[0].field("target_dir").state == "pending"
    parsed = _parse(
        prepared,
        _suggest(
            "d1", _data(target_dir="甲项目/2023", field_evidence={"target_dir": [date]}), [date]
        ),
    )
    assert parsed.documents[0].field("target_dir").state == "valid"


def test_year_is_never_inferred_from_file_mtime(tmp_path: Path) -> None:
    """正文与文件名都没有年份：年度保持缺失，不从文件修改时间推断；空值模式仍会请求年度。"""
    docs = {"乙项目/说明_无日期.txt": "说明文件，没有年份。\n"}
    src = tmp_path / "src"
    _write(src, docs)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots, rules=None)
    source = SourceRef("r", "乙项目/说明_无日期.txt")
    prepared = build_scope(roots, report, ExportConfig(), [source], "selected", _service())
    item = prepared.items[0]
    assert "year" not in item.fields  # 没有规则能提取年度，也不从文件修改时间推断
    assert "year=" not in prepared.scope.items[0].fields["existing_fields"]
    planned = {
        doc.scan.source: names
        for doc, names in plan_selection(report, [source], "empty", ExportConfig())
    }
    assert "year" in planned[source]  # 缺失的年度仍会被请求


def _make_pdf(path: Path, pages: list[list[str]]) -> None:
    # reportlab 是仓库已有的 dev 依赖（pyproject dev extra），不是新增 skip。
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    c = canvas.Canvas(str(path), pagesize=A4)
    _, height = A4
    for lines in pages:
        c.setFont("STSong-Light", 9)
        y = height - 40
        for line in lines:
            c.drawString(40, y, line)
            y -= 12
        c.showPage()
    c.save()


def test_single_page_pdf_uses_budget_for_body_and_signature(tmp_path: Path) -> None:
    """一页长 PDF：标题不再认领整页，首页与落款预算用起来，落款取块尾而不是块头。"""
    clause = "付款期限延长至三十天，双方另行协商后确定，本条款自签字之日起生效。"
    lines = ["甲项目采购合同", "文件编号：REF-123", "版本：V1"]
    lines += [f"第{i:02d}条 {clause}" for i in range(1, 41)]
    lines += ["甲方：某某公司", "签署日期：2023年5月10日"]
    path = tmp_path / "src" / "甲项目_2023_REF-123_V1.pdf"
    path.parent.mkdir(parents=True)
    _make_pdf(path, [lines])
    service = _service_for(tmp_path, path, 1_800)  # 正文采样约 1400 字符，放不下整页
    prepared = _scope_for(tmp_path, {}, sources=[SourceRef("r", path.name)], service=service)
    item = prepared.items[0]
    text = "\n".join(block.text for block in item.blocks)
    sections = {section.section: section for section in item.sections}
    assert sections["title"].chars <= 200
    assert sections["signature"].chars > 0 and "签署日期：2023年5月10日" in text
    assert "甲方：某某公司" in text
    assert "第20条" in text or "第25条" in text  # 正文不再是盲区
    assert item.chars >= 1_000
    assert all(block.location == "page:1" for block in item.blocks)


def test_multi_page_pdf_sends_middle_pages_and_tail_of_last_page(tmp_path: Path) -> None:
    pages = [
        [
            f"页{page}条款{index:02d}：双方另行协商后确定，自签字之日起生效。"
            for index in range(1, 9)
        ]
        for page in range(1, 11)
    ]
    pages[9].append("签署日期：2023年5月10日")
    path = tmp_path / "src" / "甲项目_2023_REF-123_V1.pdf"
    path.parent.mkdir(parents=True)
    _make_pdf(path, pages)
    prepared = _scope_for(
        tmp_path,
        {},
        sources=[SourceRef("r", path.name)],
        service=_service_for(tmp_path, path, 1_800),
    )
    item = prepared.items[0]
    text = "\n".join(block.text for block in item.blocks)
    signature = "".join(block.text for block in item.blocks if block.section == "signature")
    assert "页2条款" in text  # 第二页不再整页丢失
    assert signature.rstrip().endswith("签署日期：2023年5月10日")  # 落款取末页结尾
    assert "页1条款01" in text  # 标题（首页开头）
    assert all(block.location.startswith("page:") for block in item.blocks)


def test_adopt_all_keeps_edited_values_and_reject_keeps_them_too(
    scoped_one: SimpleNamespace, batch: SimpleNamespace
) -> None:
    """编辑采纳后：批量采纳不覆盖人工编辑值，拒绝新建议也不撤销它。"""
    prepared = scoped_one.prepared
    cited = [
        _block_of(prepared, "采购合同"),
        _block_of(prepared, "签订日期"),
        _block_of(prepared, "文件编号：REF-123"),
        _block_of(prepared, "版本：V1"),
    ]
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                name="甲项目_2023_REF-123_V1.txt",
                version="V1",
                field_evidence={"name": cited, "version": [cited[3]]},
            ),
            cited,
        ),
    )
    document = parsed.documents[0]
    edited = replace(edit_accepted(document, "name", "甲项目合同_V1.txt", "m"), edited=True)
    raw = to_accepted(document, "m", ("name", "version"))
    assert all(one.name == "name" and one.edited is False for one in raw if one.name == "name")
    merged = adopt_fields((edited,), raw)
    by_name = {one.name: one for one in merged}
    assert by_name["name"].value == "甲项目合同_V1.txt" and by_name["name"].edited
    assert by_name["version"].value == "V1"  # 其他字段照常采纳
    kept = reject_fields(merged, ((CONTRACT, "name"),))
    assert {one.name for one in kept} == {"name", "version"}
    dropped = reject_fields(merged, ((CONTRACT, "name"),), drop_edited=True)
    assert {one.name for one in dropped} == {"version"}


def test_load_suggestions_rejects_tampering_and_rechecks_valid_states(
    batch: SimpleNamespace, tmp_path: Path
) -> None:
    """建议文件不信任保存的结论：结构/证据串项整份拒绝；“可采纳”按当前人工与规则重新核对。"""
    prepared = build_scope(
        batch.roots, batch.report, batch.config, [CONTRACT], "selected", batch.service
    )
    number = _block_of(prepared, "文件编号：REF-123")
    title = _block_of(prepared, "采购合同")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                document_number="REF-123",
                category="未分类",
                field_evidence={"document_number": [number], "category": [title]},
            ),
            [number, title],
        ),
    )
    counter = iter(range(1000))

    def fresh(parsed_set: SuggestionSet) -> Path:
        """建议文件不覆盖已有文件：每次写入新文件。"""
        target = tmp_path / f"suggestions-{next(counter)}.json"
        write_suggestions(target, parsed_set)
        return target

    path = fresh(parsed)
    good = load_suggestions(path, batch.report, batch.config)
    assert good.documents[0].field("document_number").state == "valid"

    def tampered(mutate) -> None:
        target = fresh(parsed)
        data = json.loads(target.read_text("utf-8"))
        mutate(data)
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError):
            load_suggestions(target, batch.report, batch.config)

    def drop_evidence(data) -> None:
        data["items"][0]["fields"]["document_number"]["evidence_ids"] = []

    def cite_missing(data) -> None:
        data["items"][0]["fields"]["document_number"]["evidence_ids"] = ["d1-b99"]

    def cite_other_item(data) -> None:
        data["items"][0]["evidence"]["d9-b0"] = data["items"][0]["evidence"].pop("d1-b0")
        ids = data["items"][0]["fields"]["category"]["evidence_ids"]
        data["items"][0]["fields"]["category"]["evidence_ids"] = [
            "d9-b0" if one == "d1-b0" else one for one in ids
        ]

    def drop_field(data) -> None:
        data["items"][0]["fields"].pop("year")

    def smuggle_evidence(data) -> None:
        data["items"][0]["evidence"]["d1-b77"] = "凭空出现的编号 REF-999"

    for mutate in (drop_evidence, cite_missing, cite_other_item, drop_field, smuggle_evidence):
        tampered(mutate)
    # 伪造 valid：值不在引用证据里 → 载入时降为待核实
    path = fresh(parsed)
    data = json.loads(path.read_text("utf-8"))
    data["items"][0]["fields"]["document_number"]["value"] = "REF-888"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    loaded = load_suggestions(path, batch.report, batch.config)
    field = loaded.documents[0].field("document_number")
    assert field.state == "pending"
    # 上下文随建议保存：人工分类或规则结果变了，旧建议整份失效，不按新值悄悄套用
    path = fresh(parsed)
    manual = replace(batch.config, manual={CONTRACT: "合同"})
    with pytest.raises(ValueError, match="当前分类已变化"):
        load_suggestions(path, batch.report, manual)
    extra_rule = replace(
        RULES,
        rules=RULES.rules + (NamingRule("extra", "filename", re.compile(r"(?P<version>V\d+)")),),
    )
    changed = ReviewSession().build(batch.roots, rules=extra_rule)
    with pytest.raises(ValueError, match="规则结果已变化"):
        load_suggestions(path, changed, batch.config)
    # 缺少/篡改 existing_fields 记录同样拒绝
    path = fresh(parsed)
    data = json.loads(path.read_text("utf-8"))
    data["items"][0].pop("existing_fields")
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        load_suggestions(path, batch.report, batch.config)


def test_request_checked_discards_results_when_inputs_change(
    scoped_one: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """发送前后都按扫描快照（大小/修改时间）核对输入；任一文件被改写即作废，不重复算 hash。"""
    prepared = scoped_one.prepared
    item = prepared.items[0]
    assert item.size is not None and item.mtime_ns is not None
    target = scoped_one.batch.roots.paths["r"] / CONTRACT.relative_path
    original = target.read_text("utf-8")
    service = scoped_one.batch.service
    preview = prepare_preview(service, prepared.scope)
    calls: list[int] = []
    result = Suggestions(prepared.scope.batch_id, ())

    def fake(*args, **kwargs) -> Suggestions:
        calls.append(1)
        return result

    monkeypatch.setattr("file_toolbox.core.document_batch.suggestions.request_suggestions", fake)
    assert changed_input(scoped_one.batch.roots, prepared) is None
    assert request_checked(service, prepared, preview, scoped_one.batch.roots) is result

    # 请求期间被改写（模拟服务在处理时改了文件）：结果作废
    def rewriting(*args, **kwargs) -> Suggestions:
        calls.append(1)
        target.write_text(original + "（服务改写）", encoding="utf-8")
        return result

    monkeypatch.setattr(
        "file_toolbox.core.document_batch.suggestions.request_suggestions", rewriting
    )
    with pytest.raises(InputsChanged, match="请求期间已变化"):
        request_checked(service, prepared, preview, scoped_one.batch.roots)
    assert calls == [1, 1]
    # 文件已是改写后的状态：发送前就拦下，不再发出请求
    with pytest.raises(InputsChanged, match="发送前已变化"):
        request_checked(service, prepared, preview, scoped_one.batch.roots)
    assert calls == [1, 1]
    # 文件被删除同样视为变化
    target.unlink()
    assert changed_input(scoped_one.batch.roots, prepared) is not None


def test_validate_decisions_with_roots_rejects_extension_change_early(
    batch: SimpleNamespace,
) -> None:
    """保存/校验决定时就可传入根映射拦下改扩展名的名称建议，不必等到导出预览。"""
    digest = _digest(batch.report, CONTRACT)
    bad = AcceptedField(CONTRACT, "name", "甲项目_2023_REF-123_V1.md", digest, "m")
    decisions = replace(_reviewed(batch.report, CONTRACT), ai_fields=(bad,))
    with pytest.raises(ValueError, match="扩展名"):
        validate_decisions(batch.report, decisions, roots=batch.roots)
    with pytest.raises(ValueError, match="扩展名"):
        validate_decisions(batch.report, decisions)  # 不传根映射时同样能从相对路径得知扩展名
    good = AcceptedField(CONTRACT, "name", "甲项目合同_V1.txt", digest, "m")
    validate_decisions(
        batch.report,
        replace(_reviewed(batch.report, CONTRACT), ai_fields=(good,)),
        roots=batch.roots,
    )


# ---------------------------------------------------------- #214 追加修订回归


def test_saved_invalid_field_with_empty_value_reloads(tmp_path: Path) -> None:
    """改扩展名的名称建议解析为 value=""、state=invalid；自己保存的建议文件必须能重新加载。"""
    src = tmp_path / "src"
    _write(src, {"a.txt": "a 文档\n编号：REF-1\n版本：V1\n"})
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots, rules=RULES)
    config = ExportConfig()
    prepared = build_scope(roots, report, config, [SourceRef("r", "a.txt")], "selected", _service())
    number = _block_of(prepared, "编号：REF-1")
    title = _block_of(prepared, "a 文档")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                document_number="REF-1",
                name="a.pdf",
                field_evidence={"document_number": [number], "name": [title]},
            ),
            [number, title],
        ),
    )
    field = parsed.documents[0].field("name")
    assert field.state == "invalid" and field.value == ""
    assert parsed.documents[0].field("document_number").state == "valid"
    path = tmp_path / "suggestions.json"
    write_suggestions(path, parsed)
    loaded = load_suggestions(path, report, config)
    assert loaded.documents[0].field("name").state == "invalid"
    assert loaded.documents[0].field("document_number").state == "valid"


def test_rule_category_is_valid_regardless_of_candidate_cap_and_no_leak_from_unselected(
    tmp_path: Path,
) -> None:
    """已有分类的合法性直接按文件校验；数量上限只作用于发给模型的候选清单，且清单不含未选文件的值。"""
    docs = {f"C{index:02d}.txt": f"C{index:02d} 文档\n编号：REF-{index}\n" for index in range(41)}
    docs["C40.txt"] = "C40 文档\n编号：REF-40\n关联：C00\n"
    src = tmp_path / "src"
    _write(src, docs)
    roots = RootMap({"r": src})
    rules = NamingRules(rules=(NamingRule("kind", "filename", re.compile(r"^(?P<kind>C\d{2})")),))
    report = ReviewSession().build(roots, rules=rules)
    # 未选文件（C01）的人工分类同样不外发
    config = ExportConfig(category_field="kind", manual={SourceRef("r", "C01.txt"): "人工类"})
    c40 = SourceRef("r", "C40.txt")
    # 仅选 C40：缺省/补充协议始终在前，再是它自己的分类；未选文件（C00…）的值不外发
    alone = build_scope(roots, report, config, [c40], "selected", _service())
    assert alone.known_categories == ("未分类", "补充协议", "C40")
    assert "C00" not in alone.scope.task and "人工类" not in alone.scope.task
    assert "C40" in alone.scope.task
    # “仅补空字段”：排在候选清单之外的合法分类仍算已有，不再请求分类
    assert "category" not in requested_fields(report.documents[40], "empty", config)
    # 选中全部 41 个：清单截断到 40 个，但 C40 文件的当前分类与依据不受影响
    everyone = [SourceRef("r", name) for name in sorted(docs)]
    prepared = build_scope(
        roots, report, config, everyone, "selected", _service(max_input_chars=200_000)
    )
    assert len(prepared.known_categories) == 40 and "C40" not in prepared.known_categories
    assert "人工类" in prepared.known_categories  # 选中后它自己的人工分类才进入清单
    last = prepared.items[-1]
    assert last.current_category == "C40" and last.category_source == "rule"
    # 模型引用正文里的 C00：与规则分类不同只能待核实，不能批量采纳
    cited = _block_of(prepared, "关联：C00", index=len(prepared.items) - 1)
    parsed = _parse(
        prepared,
        _suggest(
            last.item_id, _data(category="C00", field_evidence={"category": [cited]}), [cited]
        ),
    )
    field = parsed.for_source(c40).field("category")
    assert field.state == "pending" and "与已有分类「C40」（规则）不同" in field.reason
    # 其他 40 个未作答的条目按“未给出”补齐，而不是被这条建议顶掉
    assert (
        len(parsed.documents) == 41
        and parsed.for_source(SourceRef("r", "C00.txt")).field("category").state == "empty"
    )
    # 保存后重新加载也按同样的口径核对
    path = tmp_path / "suggestions.json"
    write_suggestions(path, parsed)
    loaded = load_suggestions(path, report, config)
    assert loaded.for_source(c40).field("category").state == "pending"


def test_year_must_be_four_ascii_digits_before_evidence_or_adoption(tmp_path: Path) -> None:
    """正文里的天数、金额等短串不是年度：进入证据核对与可采纳前就按无效处理，批量采纳也拿不到它。"""
    prepared = _scope_for(tmp_path, {"a.txt": "a 文档\n付款期限为60天。\n签订于2023年5月\n"})
    days = _block_of(prepared, "60天")
    year = _block_of(prepared, "2023年")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(year="60", field_evidence={"year": [days]}),
            [days],
        ),
    )
    field = parsed.documents[0].field("year")
    assert field.state == "invalid" and field.value == "" and "四位 ASCII 数字" in field.reason
    assert to_accepted(parsed.documents[0], "m") == ()
    with pytest.raises(ValueError, match="四位 ASCII 数字"):
        validate_accepted_value("year", "60", SourceRef("r", "a.txt"))
    with pytest.raises(ValueError, match="四位 ASCII 数字"):
        validate_accepted_value("year", "２０２３", SourceRef("r", "a.txt"))  # 全角不是 ASCII
    # 四位数字仍须有证据：未引用即待核实，引用了才可采纳
    uncited = _parse(prepared, _suggest("d1", _data(year="2023"), [year]))
    assert uncited.documents[0].field("year").state == "pending"
    cited = _parse(
        prepared, _suggest("d1", _data(year="2023", field_evidence={"year": [year]}), [year])
    )
    assert cited.documents[0].field("year").state == "valid"


def test_malformed_responses_are_rejected_or_degraded_never_uncaught(tmp_path: Path) -> None:
    """重复条目整份拒绝并给出明确错误；漏答条目按未给出补齐；非字符串值按无效处理。"""
    first, second = SourceRef("r", "a.txt"), SourceRef("r", "b.txt")
    prepared = _scope_for(
        tmp_path,
        {"a.txt": "a 文档\n编号：REF-1\n", "b.txt": "b 文档\n编号：REF-2\n"},
        sources=[first, second],
    )
    one = _suggest("d1", _data(document_number="REF-1"))
    with pytest.raises(ValueError, match="出现了两条建议"):
        _parse(prepared, one, one)
    # 模型只答了 a：b 不能凭空消失，各字段按未给出
    parsed = _parse(prepared, one)
    assert [document.source for document in parsed.documents] == [first, second]
    missing = parsed.for_source(second)
    assert missing is not None and all(missing.field(name).state == "empty" for name in FIELD_NAMES)
    assert parsed.for_source(first) is not None
    # 结构畸形的值与不存在的证据引用：降级为无效/待核实，不冒泡异常
    broken = _parse(
        prepared,
        _suggest("d1", _data(document_number=60, year="REF-1"), ["no-such-block"]),
    )
    fields = broken.for_source(first)
    assert fields is not None
    assert fields.field("document_number").state == "invalid"
    assert fields.field("year").state == "invalid"


# ---------------------------------------------------------- #214 第四轮回归


def test_reference_words_after_the_value_stay_pending(tmp_path: Path) -> None:
    """“REF-888 是附件中的文件编号，参见附件原文”：说明在值之后，同样只能待核实。"""
    body = (
        "甲项目采购合同\n文件编号：REF-123。\n"
        "REF-888 是附件中的文件编号，参见附件原文。\n"
        "版本 V2，详见附件三。\n甲方：某某公司\n"
    )
    prepared = _scope_for(tmp_path, {CONTRACT.relative_path: body})
    own = _block_of(prepared, "文件编号：REF-123")
    attached = _block_of(prepared, "REF-888")
    detail = _block_of(prepared, "版本 V2")
    parsed = _parse(
        prepared,
        _suggest(
            "d1",
            _data(
                document_number="REF-123",
                field_evidence={"document_number": [own]},
            ),
            [own],
        ),
    )
    assert parsed.documents[0].field("document_number").state == "valid"
    for name, value, cited in (
        ("document_number", "REF-888", attached),
        ("version", "V2", detail),
    ):
        parsed = _parse(
            prepared,
            _suggest("d1", _data(**{name: value, "field_evidence": {name: [cited]}}), [cited]),
        )
        field = parsed.documents[0].field(name)
        assert field.state == "pending" and "引用其他文件" in field.reason
        assert name not in {one.name for one in to_accepted(parsed.documents[0], "m")}


def test_same_name_in_different_directories_is_not_a_target_conflict(tmp_path: Path) -> None:
    """没有目标目录建议时导出保留来源父目录：A/old.txt 与 B/old.txt 改同名不冲突，同目录才冲突。"""
    docs = {
        "A/old.txt": "合同说明\n正文。\n",
        "B/old.txt": "合同说明\n正文。\n",
        "A/other.txt": "合同说明\n正文。\n",
    }
    a, b, other = (SourceRef("r", name) for name in docs)
    prepared = _scope_for(tmp_path, docs, sources=[a, b])

    def renamed(scope, source: SourceRef) -> Suggestion:
        index = [one.source for one in scope.items].index(source)
        cited = _block_of(scope, "合同说明", index)
        return _suggest(
            f"d{index + 1}", _data(name="合同说明.txt", field_evidence={"name": [cited]}), [cited]
        )

    parsed = _parse(prepared, renamed(prepared, a), renamed(prepared, b))
    assert parsed.for_source(a).field("name").state == "valid"  # type: ignore[union-attr]
    assert parsed.for_source(b).field("name").state == "valid"  # type: ignore[union-attr]
    assert len(to_accepted(parsed.documents[0], "m", ("name",))) == 1
    # 同一目录下两个文件改成同名才是真冲突；目标目录建议相同（覆盖来源目录）时同样冲突
    same_dir = _scope_for(tmp_path, docs, sources=[a, other])
    parsed = _parse(same_dir, renamed(same_dir, a), renamed(same_dir, other))
    for document in parsed.documents:
        assert document.field("name").state == "pending"
        assert "建议目标同名" in document.field("name").reason


def test_budget_follows_the_real_serialized_request_and_preview_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预算按实际请求体算（两份 schema、转义、包装）：采样缩减后 prepare_preview 必须放得下。"""
    docs = {
        f"甲项目_2023_REF-{100 + index}_V1.txt": "\n".join(
            f"第 {line} 行：甲方应在收到通知后 {line} 日内付款，乙方应按约定交付。"
            for line in range(100)
        )
        for index in range(5)
    }
    src = tmp_path / "src"
    _write(src, docs)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots, rules=RULES)
    everyone = [SourceRef("r", one) for one in docs]
    service = _service()
    prepared = build_scope(roots, report, ExportConfig(), everyone, "selected", service)
    preview = prepare_preview(service, prepared.scope)  # 不再因超限失败
    assert len(preview.body_json) <= service.max_input_chars
    assert request_chars(service, prepared.scope) == len(preview.body_json)
    sampled = sum(len(block.text) for item in prepared.items for block in item.blocks)
    assert 0 < sampled < len(preview.body_json)
    assert all(item.sections for item in prepared.items)  # 每个文件都保留了采样
    # 构建确定：同样的输入重建出的发送内容一致，预览文件才能与重建结果比对
    again = build_scope(roots, report, ExportConfig(), everyone, "selected", service)
    assert again.scope == prepared.scope
    path = tmp_path / "preview.json"
    write_preview(path, prepared, preview)
    assert load_preview(path).matches(preview)
    # 上限连基本请求信息（schema + 条目包装）都放不下：在读任何文件之前就报错
    bare = replace(
        prepared.scope,
        evidence=(),
        items=tuple(replace(one, evidence_ids=()) for one in prepared.scope.items),
    )
    floor = request_chars(service, bare)
    extracted: list[object] = []
    real_extract = suggestions.extract_text

    def counting(*args, **kwargs):
        extracted.append(args[1])
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(suggestions, "extract_text", counting)
    with pytest.raises(ValueError, match="基本请求信息"):
        build_scope(
            roots, report, ExportConfig(), everyone, "selected", _service(max_input_chars=floor - 1)
        )
    assert extracted == []  # 全选很多份时不会先把全部文件提取进内存
    # 放得下条目却放不下每个文件最少的正文采样：同样明确报错（此时已提取）
    with pytest.raises(ValueError, match="至少 200 字符的正文采样"):
        build_scope(
            roots,
            report,
            ExportConfig(),
            everyone,
            "selected",
            _service(max_input_chars=floor + 100),
        )
    assert len(extracted) == len(docs)

    # 二分缩减期间同样响应取消：提取全部完成后的第一次检查即停
    def cancel_check() -> bool:
        return len(extracted) >= len(docs)

    with pytest.raises(ScanCancelled):
        build_scope(
            roots,
            report,
            ExportConfig(),
            everyone,
            "selected",
            service,
            cancel_check=cancel_check,
        )


# ---------------------------------------------------------- #214 第五轮回归


def test_target_key_keeps_spaces_inside_names(tmp_path: Path) -> None:
    """ContractAB.txt 与 Contract AB.txt 的导出目标不同，不算重名；只有大小写不同才是同一目标。"""
    docs = {"a.txt": "文件 ContractAB 说明\n正文。", "b.txt": "文件 Contract AB 说明\n正文。"}
    a, b = SourceRef("r", "a.txt"), SourceRef("r", "b.txt")
    prepared = _scope_for(tmp_path, docs, sources=[a, b])

    def renamed(source: SourceRef, new: str) -> Suggestion:
        index = [one.source for one in prepared.items].index(source)
        cited = _block_of(prepared, "Contract", index)
        return _suggest(f"d{index + 1}", _data(name=new, field_evidence={"name": [cited]}), [cited])

    parsed = _parse(prepared, renamed(a, "ContractAB.txt"), renamed(b, "Contract AB.txt"))
    for source in (a, b):
        field = parsed.for_source(source).field("name")  # type: ignore[union-attr]
        assert field.state == "valid", field.reason
    # 仅大小写不同：Windows 下导出目标确实相同
    parsed = _parse(prepared, renamed(a, "ContractAB.txt"), renamed(b, "Contractab.txt"))
    for document in parsed.documents:
        assert document.field("name").state == "pending"
        assert "建议目标同名" in document.field("name").reason


def test_year_must_be_its_own_number_in_a_single_non_reference_fragment(tmp_path: Path) -> None:
    """附件里的年度、2020123 的一部分、2000元 的金额、两个片段拼出来的数字都不能直接采纳。"""
    body = (
        "参见附件《2020年度报告》，本协议未注明签订年度。\n"
        "合同编号：HT-2020123，总金额 2000元。\n\n"
        "编号 20\n\n20 签订\n"
    )
    prepared = _scope_for(tmp_path, {"说明.txt": body}, sources=[SourceRef("r", "说明.txt")])
    attachment = _block_of(prepared, "2020年度报告")
    embedded = _block_of(prepared, "HT-2020123")
    amount = _block_of(prepared, "2000元")
    head, tail = _block_of(prepared, "编号 20"), _block_of(prepared, "20 签订")
    assert head != tail
    for value, cited, reason in (
        ("2020", attachment, "引用其他文件"),
        ("2020", embedded, "与其他数字连在一起"),
        ("2000", amount, "金额/数量"),
        ("2020", (head, tail), "未找到该值"),  # 拼接两个片段会凑出 2020：按单片段核验
    ):
        ids = list(cited) if isinstance(cited, tuple) else [cited]
        parsed = _parse(
            prepared, _suggest("d1", _data(year=value, field_evidence={"year": ids}), ids)
        )
        field = parsed.documents[0].field("year")
        assert field.state == "pending" and reason in field.reason, (value, cited)
        assert "year" not in {one.name for one in to_accepted(parsed.documents[0], "m")}
    # 本文件自述的签订年度（独立数字、日期上下文）仍可采纳
    own = _scope_for(tmp_path, {"说明.txt": "签订日期：2020年3月5日\n正文。"})
    cited = _block_of(own, "2020年")
    parsed = _parse(
        own, _suggest("d1", _data(year="2020", field_evidence={"year": [cited]}), [cited])
    )
    assert parsed.documents[0].field("year").state == "valid"


def test_reload_rebuilds_candidate_categories_from_the_whole_batch(tmp_path: Path) -> None:
    """A 无规则分类但正文有“合同”，B 的规则分类为“合同”：保存后重新加载不应把可采纳降为待核实。"""
    docs = {"说明.txt": "本文件为合同\n正文。", "合同_2023.txt": "正文。"}
    rules = NamingRules(rules=(NamingRule("kind", "filename", re.compile(r"^(?P<kind>[^_]+)_")),))
    config = ExportConfig(category_field="kind")
    a, b = SourceRef("r", "说明.txt"), SourceRef("r", "合同_2023.txt")
    src = tmp_path / "src"
    _write(src, docs)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots, rules=rules)
    prepared = build_scope(roots, report, config, [a, b], "selected", _service())
    cited = _block_of(prepared, "合同", 0)
    parsed = _parse(
        prepared,
        _suggest("d1", _data(category="合同", field_evidence={"category": [cited]}), [cited]),
    )
    assert parsed.for_source(a).field("category").state == "valid"  # type: ignore[union-attr]
    path = tmp_path / "suggestions.json"
    write_suggestions(path, parsed)
    loaded = load_suggestions(path, report, config)
    field = loaded.for_source(a).field("category")  # type: ignore[union-attr]
    assert field.state == "valid", field.reason
    # 真正不在整批候选里的分类仍然只能待确认
    parsed = _parse(
        prepared,
        _suggest("d1", _data(category="协议", field_evidence={"category": [cited]}), [cited]),
    )
    write_suggestions(tmp_path / "other.json", parsed)
    field = (
        load_suggestions(tmp_path / "other.json", report, config).for_source(a).field("category")
    )  # type: ignore[union-attr]
    assert field.state == "pending" and "不在已有分类中" in field.reason


def test_suggestion_file_rejects_non_string_state_and_duplicate_item_ids(tmp_path: Path) -> None:
    """字段状态是列表/字典时须明确拒绝（不是 TypeError）；不同来源共用同一 item_id 会覆盖证据，整份拒绝。"""
    docs = {"a.txt": "合同\n正文。", "b.txt": "协议\n正文。"}
    a, b = SourceRef("r", "a.txt"), SourceRef("r", "b.txt")
    src = tmp_path / "src"
    _write(src, docs)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots, rules=RULES)
    prepared = build_scope(roots, report, ExportConfig(), [a, b], "selected", _service())
    parsed = _parse(
        prepared,
        *(
            _suggest(
                f"d{index + 1}",
                _data(
                    category=word, field_evidence={"category": [_block_of(prepared, word, index)]}
                ),
                [_block_of(prepared, word, index)],
            )
            for index, word in enumerate(("合同", "协议"))
        ),
    )
    path = tmp_path / "suggestions.json"
    write_suggestions(path, parsed)
    data = json.loads(path.read_text("utf-8"))
    for broken in (["valid"], {"state": "valid"}, None):
        tampered = json.loads(json.dumps(data))
        tampered["items"][0]["fields"]["year"]["state"] = broken
        path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError, match="字段状态无效"):
            load_suggestions(path, report, ExportConfig())
    # 第二个条目改用 d1（证据键也改为 d1-b*）：每个条目自身自洽，但会与第一个条目撞编号
    tampered = json.loads(json.dumps(data))
    second = tampered["items"][1]
    second["item_id"] = "d1"
    second["evidence"] = {
        f"d1-{key.split('-', 1)[1]}": text for key, text in second["evidence"].items()
    }
    for record in second["fields"].values():
        record["evidence_ids"] = [f"d1-{one.split('-', 1)[1]}" for one in record["evidence_ids"]]
    path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="条目编号重复"):
        load_suggestions(path, report, ExportConfig())


def test_attachment_titles_and_values_spanning_blocks_stay_pending(tmp_path: Path) -> None:
    """名称取自附件标题（纯文字片段）→ 待核实；跨两个证据块拼出的编号 → 待核实；
    多片段名称可由不同块分别支撑，单字片段同样要核验。"""
    one = SourceRef("r", "说明.txt")
    attached = _scope_for(
        tmp_path, {"说明.txt": "参见附件《采购合同》。本文件是情况说明。"}, sources=[one]
    )
    cited = _block_of(attached, "采购合同")
    parsed = _parse(
        attached,
        _suggest("d1", _data(name="采购合同.txt", field_evidence={"name": [cited]}), [cited]),
    )
    field = parsed.documents[0].field("name")
    assert field.state == "pending" and "引用其他文件" in field.reason
    assert "name" not in {one.name for one in to_accepted(parsed.documents[0], "m")}

    split = _scope_for(
        tmp_path,
        {"编号.txt": "本文件编号：REF-\n\n888天后付款。"},
        sources=[SourceRef("r", "编号.txt")],
    )
    head, tail = _block_of(split, "REF-"), _block_of(split, "888天")
    assert head != tail
    parsed = _parse(
        split,
        _suggest(
            "d1",
            _data(document_number="REF-888", field_evidence={"document_number": [head, tail]}),
            [head, tail],
        ),
    )
    field = parsed.documents[0].field("document_number")
    assert field.state == "pending" and "未找到该值" in field.reason

    combined = _scope_for(
        tmp_path, {"说明.txt": "甲方采购\n\n本文件为合同说明\n\n文件 A"}, sources=[one]
    )
    buy, explain, letter = (
        _block_of(combined, needle) for needle in ("甲方采购", "合同说明", "文件 A")
    )
    parsed = _parse(
        combined,
        _suggest(
            "d1",
            _data(name="采购_合同说明.txt", field_evidence={"name": [buy, explain]}),
            [buy, explain],
        ),
    )
    assert parsed.documents[0].field("name").state == "valid"  # 不同块分别支撑两个片段
    parsed = _parse(
        combined,
        _suggest(
            "d1",
            _data(name="A_合同.txt", field_evidence={"name": [letter, explain]}),
            [letter, explain],
        ),
    )
    assert parsed.documents[0].field("name").state == "valid", (  # 单字片段在引用的证据里
        parsed.documents[0].field("name").reason
    )
    parsed = _parse(
        combined,
        _suggest("d1", _data(name="A_合同.txt", field_evidence={"name": [explain]}), [explain]),
    )
    field = parsed.documents[0].field("name")
    assert field.state == "pending" and "未找到该值" in field.reason  # 单字片段不能跳过
