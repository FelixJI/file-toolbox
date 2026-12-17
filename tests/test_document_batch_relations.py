"""#193 关系分析核心：方向固定的证据、预算截断、本地复核与不可采纳情形；仅用本机模拟端点。"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from file_toolbox.core.document_ai import (
    InvalidResponse,
    NotAuthorized,
    NotEnabled,
    RequestCancelled,
    ServiceConfig,
    Suggestions,
)
from file_toolbox.core.document_ai.validation import Suggestion
from file_toolbox.core.document_batch import (
    Comparison,
    ExtractionInfo,
    ReviewSession,
    RootMap,
    SourceRef,
)
from file_toolbox.core.document_batch import (
    comparison as comparison_module,
)
from file_toolbox.core.document_batch.relations import (
    RelationError,
    body_size,
    build_relation_request,
    fit_budget,
    input_guard,
    local_changes,
    prepare_relation,
)
from file_toolbox.core.document_batch.relations_result import (
    ModelChange,
    analyze,
    analyze_pair,
)
from file_toolbox.core.document_batch.relations_result import (
    review as review_suggestions,
)

TEXT = "Supplier shall respond within 24 hours; fee USD 500 per day at 15%."
REVISED = TEXT.replace("24", "2").replace("500", "700").replace("shall", "shall not")
A = SourceRef("r", "合同_V1.txt")
B = SourceRef("r", "合同_V2.txt")


# ---------------------------------------------------------------- 本机模拟端点
class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self):
        state = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        state["requests"].append((self.command, self.path, self.rfile.read(length)))
        status, body = state["chat"]() if callable(state["chat"]) else state["chat"]
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = _reply


@pytest.fixture
def endpoint():
    state = {"requests": [], "chat": (200, b"{}")}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.state = state
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", state
    finally:
        server.shutdown()
        server.server_close()


def config(base, **changes):
    values = {
        "enabled": True,
        "endpoint": base,
        "model": "fake-model",
        "allow_plain_http": True,
        "timeout_seconds": 5.0,
    }
    values.update(changes)
    return ServiceConfig(**values)


def reply(**suggestion):
    payload = {
        "relation": "revision_replacement_candidate",
        "confidence": "supported",
        "basis": "两侧文本高度相似且关键数值变化。",
        "changes": [],
        "representative": "none",
        "keep_together": ["A", "B"],
        "to_verify": [],
    }
    payload.update(suggestion)
    content = json.dumps(
        {"suggestions": [{"item_id": "pair", "evidence_ids": ["A0", "B0"], **payload}]}
    )
    return 200, json.dumps(
        {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
    ).encode()


def change(aspect, before, after, note="说明"):
    return {"aspect": aspect, "before_evidence": before, "after_evidence": after, "note": note}


def resolver(calls):
    return lambda name: calls.append(name) or "fake-token"


# ---------------------------------------------------------------- 样本与构造
def write_pair(tmp_path):
    (tmp_path / "合同_V1.txt").write_text(TEXT, encoding="utf-8")
    (tmp_path / "合同_V2.txt").write_text(REVISED, encoding="utf-8")
    (tmp_path / "独立.txt").write_text("无关的独立内容。", encoding="utf-8")


def scan_pair(tmp_path, **kwargs):
    write_pair(tmp_path)
    report = ReviewSession().build(RootMap({"r": tmp_path}), **kwargs)
    return next(p for p in report.comparisons if {p.before, p.after} == {A, B})


def slice_of(text, *, categories=()):
    start = comparison_module.Position("line:1", 10)
    end = comparison_module.Position("line:1", 10 + len(text))
    highlights = tuple(
        comparison_module.Highlight(category, text, 0, len(text)) for category in categories
    )
    return comparison_module.OriginalSlice(start, end, "前文", text, "后文", highlights, (), False)


def fragment(
    index, before_text, after_text, before_categories, after_categories, *, after_format="pdf"
):
    version = comparison_module.InputVersion(A, "a" * 64, "txt", "ok", {})
    after_version = comparison_module.InputVersion(B, "b" * 64, after_format, "ok", {})
    info = ExtractionInfo("text/1", "plain_source_lines", "complete", (), 1)
    return comparison_module.DifferenceFragment(
        json.dumps(["id", index]),
        comparison_module.RULE_VERSION,
        version,
        after_version,
        info,
        info,
        slice_of(before_text, categories=before_categories),
        slice_of(after_text, categories=after_categories),
        "token_diff",
    )


def make_comparison(kind="near_revision", fragments=(), issues=(), similarity=0.9, coverage=None):
    info = coverage or ExtractionInfo("text/1", "plain_source_lines", "complete", (), 1)
    return Comparison(kind, A, B, similarity, tuple(issues), tuple(fragments), info, info)


# ---------------------------------------------------------------- 请求构造
def test_request_keeps_direction_pair_only_and_local_list(tmp_path):
    diff = scan_pair(tmp_path)
    request = build_relation_request(diff)
    assert [c.index for c in request.local_changes] == [1, 2, 3]
    assert {"duration", "negation", "money"} <= {
        a for c in request.local_changes for a in c.aspects
    }
    # “shall → shall not”是插入：A 侧为零宽锚点（无原文），B 侧有“not”。
    assert all(c.after.text is not None for c in request.local_changes)
    inserted = [c for c in request.local_changes if not c.before.text]
    assert len(inserted) == 1 and "negation" in inserted[0].aspects
    assert "锚点" in request.evidence[f"A{inserted[0].index}"]
    assert "not" in request.evidence[f"B{inserted[0].index}"]
    sides = dict(request.evidence_sides)
    assert set(sides) == {"A0", "B0", *(f"{s}{i}" for i in (1, 2, 3) for s in "AB")}
    assert all(side == key[0] for key, side in sides.items())
    item = request.scope.items[0]
    assert item.fields["A"].endswith("合同_V1.txt") and item.fields["B"].endswith("合同_V2.txt")
    body = json.dumps(dict(item.fields), ensure_ascii=False)
    assert "独立.txt" not in body and "A → B" in item.fields["direction"]
    assert request.evidence["A1"].startswith("位置 line:1") and "24" in request.evidence["A1"]
    assert request.truncations == () and request.excluded_evidence == ()
    assert not request.warnings  # 完整正文、无截断


def scan_pair_and_more():
    """构造 40 个长片段的比较，逼近 #188 的片段上限。"""
    filler = "补充说明条款" * 30  # 约 180 字符，超过第 4 级的 60 字符上限
    fragments = [
        fragment(
            i,
            f"条款{i}付款 100 元。{filler}",
            f"条款{i}付款 200 元。{filler}",
            ("money", "number"),
            ("money", "number"),
        )
        for i in range(1, 41)
    ]
    return make_comparison(fragments=fragments)


def test_real_serialization_budget_truncates_with_notes(endpoint):
    diff = scan_pair_and_more()
    cfg = config(endpoint[0], max_input_chars=9_000)
    request = build_relation_request(diff)
    assert body_size(cfg, request.scope) > 9_000
    fitted = fit_budget(cfg, request)
    assert body_size(cfg, fitted.scope) <= 9_000
    assert any("只发送前" in note for note in fitted.truncations)
    assert any("只保留前" in note for note in fitted.truncations)
    assert fitted.sent_fragments < len(diff.fragments)
    assert [c.index for c in fitted.local_changes] == [c.index for c in request.local_changes]
    assert {e for e in fitted.evidence_sides if e[1:] == "1"} <= set(
        fitted.scope.items[0].evidence_ids
    )
    too_small = config(endpoint[0], max_input_chars=3_000)
    with pytest.raises(RelationError):
        fit_budget(too_small, request)


def test_disabled_or_path_like_text_never_builds_or_sends(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    with pytest.raises(NotEnabled):
        prepare_relation(config(endpoint[0], enabled=False), diff)
    assert state["requests"] == []
    planted = make_comparison(
        fragments=[fragment(1, "见 /usr/share/合同", "见 /usr/local/合同", (), ())]
    )
    request = build_relation_request(planted)
    assert "A1" not in request.evidence_sides and any(
        "疑似绝对路径" in n for n in request.excluded_evidence
    )
    assert len(request.local_changes) == 1  # 本地仍完整保留


def test_no_fragment_identical_text_has_deterministic_basis():
    diff = make_comparison("normalized_text_identical", similarity=None)
    request = build_relation_request(diff)
    assert request.local_changes == () and {"A0", "B0"} <= set(request.evidence_sides)
    assert "normalized_text_identical" in request.facts[0]
    assert "没有差异片段" in request.warnings[0]


def test_scan_without_text_hint_and_unsupported_claim(endpoint):
    _, state = endpoint
    empty = ExtractionInfo(
        "pypdf/6:1", "pdf_page_text_layer", "empty", ("pdf_page_without_text",), 0
    )
    diff = make_comparison(
        "candidate_only", issues=("missing_text",), similarity=None, coverage=empty
    )
    request = build_relation_request(diff)
    assert "证据不足" in request.warnings[0]
    state["chat"] = reply(relation="revision_replacement_candidate")
    result = analyze(
        config(endpoint[0]),
        request,
        prepare_relation(config(endpoint[0]), diff)[1],
        credential_resolver=resolver([]),
    )
    assert result.relation == "revision_replacement_candidate"
    assert not result.adoptable and not result.local_support
    assert result.to_verify and "修订替代候选" not in result.to_verify[0]


def test_same_template_different_project_and_supplement(endpoint):
    _, state = endpoint
    diff = make_comparison("same_name_conflict", issues=("different_projects",), similarity=None)
    state["chat"] = reply(relation="same_template_independent")
    cfg = config(endpoint[0])
    result = analyze(
        cfg,
        build_relation_request(diff),
        prepare_relation(cfg, diff)[1],
        credential_resolver=resolver([]),
    )
    assert result.adoptable and result.local_support
    supplement = build_relation_request(
        make_comparison("candidate_only", similarity=None),
        extra_facts=("文件名提示 B 可能为补充协议",),
    )
    state["chat"] = reply(relation="main_and_supplement")
    result = analyze(
        cfg,
        supplement,
        prepare_relation(cfg, supplement.comparison, extra_facts=("文件名提示 B 可能为补充协议",))[
            1
        ],
        credential_resolver=resolver([]),
    )
    assert result.adoptable and any("补充" in s for s in result.local_support)
    # 同版不同格式：真实后缀不同且内容相同，可采纳；后缀相同时与本地事实冲突
    same_text = replace(
        make_comparison("normalized_text_identical", similarity=None),
        after=SourceRef("r", "合同_V1.pdf"),
    )
    state["chat"] = reply(relation="same_version_different_format")
    result = analyze(
        cfg,
        build_relation_request(same_text),
        prepare_relation(cfg, same_text)[1],
        credential_resolver=resolver([]),
    )
    assert result.adoptable and any(".pdf" in s for s in result.local_support)
    same_format = make_comparison(
        "normalized_text_identical",
        [fragment(1, "相同", "相同", (), (), after_format="txt")],
        similarity=None,
    )
    request = build_relation_request(same_format)
    result = review_suggestions(
        request,
        Suggestions(
            "document-relations",
            (
                Suggestion(
                    "pair",
                    ("A0", "B0"),
                    {
                        "relation": "same_version_different_format",
                        "confidence": "supported",
                        "basis": "相同",
                        "changes": [],
                        "representative": "none",
                        "keep_together": [],
                        "to_verify": [],
                    },
                ),
            ),
        ),
    )
    assert not result.adoptable and result.conflicts


# ---------------------------------------------------------------- 模型结果复核
def test_verified_changes_and_adoptive_result(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    state["chat"] = reply(
        changes=[
            # 片段顺序：1 = 插入 not，2 = 24→2，3 = 500→700
            change("negation", "A1", "B1", "增加否定词 not"),
            change("duration", "A2", "B2", "时限 24 hours 改为 2 hours"),
            change("money", "A3", "B3", "费用 USD 500 改为 USD 700"),
        ]
    )
    cfg = config(endpoint[0])
    result = analyze(
        cfg,
        build_relation_request(diff),
        prepare_relation(cfg, diff)[1],
        credential_resolver=resolver([]),
    )
    assert result.relation == "revision_replacement_candidate" and result.adoptable
    assert [c.status for c in result.changes] == ["verified"] * 3
    assert [c.fragment for c in result.changes] == [1, 2, 3]
    assert result.notes == () and result.out_of_scope == ()
    method, path, body = state["requests"][0]
    payload = json.loads(body)
    assert method == "POST" and path == "/v1/chat/completions"
    assert payload["response_format"]["type"] == "json_schema"
    sent = json.loads(payload["messages"][1]["content"])
    assert "独立.txt" not in body.decode() and {e["evidence_id"] for e in sent["evidence"]} == {
        "A0",
        "B0",
        "A1",
        "B1",
        "A2",
        "B2",
        "A3",
        "B3",
    }
    assert sent["items"][0]["fields"]["direction"].startswith("A → B")


def test_model_missing_changes_local_list_stays_complete(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    state["chat"] = reply(changes=[change("duration", "A2", "B2", "24 小时改为 2 小时")])
    cfg = config(endpoint[0])
    result = analyze(
        cfg,
        build_relation_request(diff),
        prepare_relation(cfg, diff)[1],
        credential_resolver=resolver([]),
    )
    assert len(result.request.local_changes) == 3 and len(result.changes) == 1
    assert any("模型未解释片段 1、3" in note for note in result.notes)


def test_wrong_side_evidence_is_downgraded(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    state["chat"] = reply(changes=[change("money", "B1", "A1", "用错方向")])
    cfg = config(endpoint[0])
    result = analyze(
        cfg,
        build_relation_request(diff),
        prepare_relation(cfg, diff)[1],
        credential_resolver=resolver([]),
    )
    assert result.changes[0].status == "to_verify" and "方向" in result.changes[0].reason
    assert any("money" in item and "方向" in item for item in result.to_verify)


def test_invalid_evidence_id_rejected_by_contract(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    state["chat"] = reply(changes=[change("money", "A1", "Z9")])
    cfg = config(endpoint[0])
    # #191 只校验顶层 evidence_ids；嵌套字段里的无效 ID 由本地复核降为待核实。
    result = analyze(
        cfg,
        build_relation_request(diff),
        prepare_relation(cfg, diff)[1],
        credential_resolver=resolver([]),
    )
    assert result.changes[0].status == "to_verify" and "Z9" in result.changes[0].reason
    assert not result.adoptable or result.unresolved


def test_out_of_scope_claims_are_not_adoptable(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    state["chat"] = reply(
        basis="B 版合同已生效，签章真实，建议删除 A 版。",
        changes=[change("party", "A1", "B1", "责任主体由甲方变为乙方")],
    )
    cfg = config(endpoint[0])
    result = analyze(
        cfg,
        build_relation_request(diff),
        prepare_relation(cfg, diff)[1],
        credential_resolver=resolver([]),
    )
    assert set(result.out_of_scope) >= {"已生效", "签章真实", "建议删除"}
    assert not result.adoptable
    assert result.changes[0] == ModelChange(
        "party",
        "A1",
        "B1",
        "责任主体由甲方变为乙方",
        "model_only",
        "本地规则无法核实，请对照原文",
        1,
    )
    assert (
        any("party" in item for item in result.to_verify) is False
    )  # 责任主体只是待对照，不是缺证据


def test_no_evidence_or_insufficient_or_empty_suggestions(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    cfg = config(endpoint[0])
    request = build_relation_request(diff)
    state["chat"] = reply(confidence="insufficient", relation="revision_replacement_candidate")
    result = analyze(cfg, request, prepare_relation(cfg, diff)[1], credential_resolver=resolver([]))
    assert not result.adoptable
    state["chat"] = (
        200,
        json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"suggestions": []})},
                    }
                ]
            }
        ).encode(),
    )
    result = analyze(cfg, request, prepare_relation(cfg, diff)[1], credential_resolver=resolver([]))
    assert result.relation == "undetermined" and not result.adoptable and not result.cited
    state["chat"] = (
        200,
        json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "suggestions": [
                                        {"item_id": "pair", "evidence_ids": [], **reply_payload()}
                                    ]
                                }
                            )
                        },
                    }
                ]
            }
        ).encode(),
    )
    result = analyze(cfg, request, prepare_relation(cfg, diff)[1], credential_resolver=resolver([]))
    assert not result.adoptable and not result.cited


def reply_payload():
    return {
        "relation": "revision_replacement_candidate",
        "confidence": "supported",
        "basis": "相似",
        "changes": [],
        "representative": "none",
        "keep_together": [],
        "to_verify": [],
    }


def test_analyze_pair_requires_explicit_confirmation(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    state["chat"] = reply()
    with pytest.raises(NotAuthorized):
        analyze_pair(
            config(endpoint[0]),
            diff,
            confirm=lambda preview, request: False,
            credential_resolver=resolver([]),
        )
    assert state["requests"] == []
    seen = []
    result = analyze_pair(
        config(endpoint[0]),
        diff,
        confirm=lambda preview, request: seen.append((preview.url, request.key)) or True,
        credential_resolver=resolver([]),
    )
    assert result.relation == "revision_replacement_candidate"
    assert seen and seen[0][0].endswith("/chat/completions")


def test_cancel_and_invalid_structure(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    cfg = config(endpoint[0])
    request = build_relation_request(diff)
    with pytest.raises(RequestCancelled):
        analyze(
            cfg,
            request,
            prepare_relation(cfg, diff)[1],
            cancel=lambda: True,
            credential_resolver=resolver([]),
        )
    assert state["requests"] == []
    state["chat"] = (
        200,
        b'{"choices": [{"finish_reason": "stop", "message": {"content": "{"suggestions": [{"item_id": "pair", "evidence_ids": [], "relation": "merged"}]"}}]}',
    )
    with pytest.raises(InvalidResponse):
        analyze(cfg, request, prepare_relation(cfg, diff)[1], credential_resolver=resolver([]))
    assert local_changes(diff)  # 本地结果不受影响


def _review_direct(diff, payload, evidence=("A0", "B0")):
    request = build_relation_request(diff)
    return review_suggestions(request, Suggestions("b", (Suggestion("pair", evidence, payload),)))


def test_relation_requires_both_sides_and_aligned_local_evidence(tmp_path):
    diff = scan_pair(tmp_path)
    assert not _review_direct(diff, reply_payload(), ("A0",)).adoptable
    for a, b in [("A1", "B2"), ("A0", "B0"), ("A²", "B1")]:
        result = _review_direct(diff, {**reply_payload(), "changes": [change("other", a, b)]})
        assert not result.adoptable and result.unresolved == 1
    unrelated = replace(diff, kind="same_name_conflict", issues=("different_projects",))
    assert not _review_direct(unrelated, reply_payload()).adoptable


def test_relation_with_pending_prerequisite_cannot_be_adopted(tmp_path):
    diff = scan_pair(tmp_path)
    assert _review_direct(diff, reply_payload()).adoptable
    pending = {**reply_payload(), "to_verify": ["无法确认是否属于同一业务，请先核实合同编号"]}
    assert not _review_direct(diff, pending).adoptable


@pytest.mark.parametrize("suffix", ["万元", "亿元", "万美元"])
def test_scale_in_context_is_part_of_currency(suffix):
    part = fragment(1, "100", "200", (), ())
    part = replace(
        part,
        before=replace(part.before, context_after=suffix),
        after=replace(part.after, context_after=suffix),
    )
    note = change("money", "A1", "B1", f"违约金从100{suffix}改为200{suffix}")
    result = _review_direct(
        make_comparison(fragments=[part]), {**reply_payload(), "changes": [note]}
    )
    assert result.changes[0].status == "verified"


@pytest.mark.parametrize(
    ("aspect", "unit", "note"),
    [
        ("duration", "小时", "响应时限由24天缩短为2年"),
        ("money", "万元", "金额由24元改为2元"),
        ("ratio", "%", "比例由24%改为2个百分点"),
        ("duration", "小时", "时限24小时改为2小时，另有24小时"),
        ("duration", "小时", "时限由24小时改为-2小时"),
    ],
)
def test_number_order_alone_does_not_verify_units(aspect, unit, note):
    part = fragment(1, "24", "2", (), ())
    part = replace(
        part,
        before=replace(part.before, context_after=unit),
        after=replace(part.after, context_after=unit),
    )
    diff = make_comparison(fragments=[part])

    def status(text):
        changes = [change(aspect, "A1", "B1", text)]
        return _review_direct(diff, {**reply_payload(), "changes": changes}).changes[0].status

    assert status(f"24{unit}改为2{unit}") == "verified"
    assert status(note) == "model_only"


def test_reverse_explanation_of_multiplier_insertion_is_not_verified():
    part = fragment(1, "", "万", (), ())
    after = replace(
        part.after,
        context_before="100",
        context_after="元",
        highlights=(comparison_module.Highlight("money", "100万元", 0, 5),),
    )
    diff = make_comparison(fragments=[replace(part, after=after)])
    note = change("money", "A1", "B1", "违约金从100万元降低为100元")
    result = _review_direct(diff, {**reply_payload(), "changes": [note]})
    assert result.changes[0].status == "model_only"


def test_note_inconsistent_with_evidence_is_not_verified(tmp_path):
    """A1=12000 → B1=15000：说明声称反向或提到 99999 时最多“定位证据可查”。"""
    diff = make_comparison(
        fragments=[fragment(1, "金额 12000 元", "金额 15000 元", ("money",), ("money",))]
    )
    good = change("money", "A1", "B1", "12000 元改为 15000 元")
    assert (
        _review_direct(diff, {**reply_payload(), "changes": [good]}).changes[0].status == "verified"
    )
    for bad in (
        change("money", "A1", "B1", "15000 元改为 12000 元"),
        change("money", "A1", "B1", "金额变为 99999"),
        change("money", "A1", "B1", "金额发生变化"),
    ):
        result = _review_direct(diff, {**reply_payload(), "changes": [bad]})
        assert result.changes[0].status == "model_only" and "请对照原文" in result.changes[0].reason
    assert _review_direct(diff, {**reply_payload(), "changes": [bad]}).unresolved == 0


def test_duplicate_weak_and_invalid_changes_block_adoption(tmp_path):
    diff = scan_pair(tmp_path)
    payload = {**reply_payload(), "changes": [change("money", "A1", "Z9")]}
    result = _review_direct(diff, payload)
    assert result.unresolved == 1 and not result.adoptable
    assert any("模型未解释片段 1" in n for n in result.notes)  # 无效引用不算解释
    weak = _review_direct(diff, {**reply_payload(), "confidence": "weak"})
    assert not weak.adoptable and any("证据较弱" in v for v in weak.to_verify)
    duplicated = review_suggestions(
        build_relation_request(diff),
        Suggestions(
            "b",
            (
                Suggestion("pair", ("A0",), reply_payload()),
                Suggestion("pair", ("B0",), reply_payload()),
            ),
        ),
    )
    assert duplicated.relation == "undetermined" and not duplicated.adoptable
    assert any("重复" in n for n in duplicated.notes)


def test_out_of_scope_variants_and_safe_wording(tmp_path):
    diff = scan_pair(tmp_path)
    for basis in ("B 版已失效，可予作废。", "建议删除 A 版。", "签章属实。", "需要排除旧文件"):
        assert _review_direct(diff, {**reply_payload(), "basis": basis}).out_of_scope, basis
    safe = _review_direct(
        diff, {**reply_payload(), "basis": "两份文件对应合并后内容相同，不应删除旧版"}
    )
    assert safe.out_of_scope == () and "不应删除" not in " ".join(safe.out_of_scope)


def test_body_omits_hash_and_targets_only_selected_pair(endpoint, tmp_path):
    _, state = endpoint
    diff = scan_pair(tmp_path)
    state["chat"] = reply()
    cfg = config(endpoint[0])
    analyze(
        cfg,
        build_relation_request(diff),
        prepare_relation(cfg, diff)[1],
        credential_resolver=resolver([]),
    )
    body = state["requests"][0][2].decode()
    assert "sha256" not in body.lower() and "a" * 64 not in body and "独立.txt" not in body


def test_input_guard_rejects_changed_unreadable_and_unverifiable_inputs(tmp_path):
    """发送前/返回后复核 A、B 物理指纹：与扫描记录不符即拒绝，不读取正文。"""
    write_pair(tmp_path)
    roots = RootMap({"r": tmp_path})
    report = ReviewSession().build(roots)
    a, b = SourceRef("r", "合同_V1.txt"), SourceRef("r", "合同_V2.txt")
    check = input_guard(roots, report, a, b)
    assert check() is None
    (tmp_path / "合同_V2.txt").write_text("扫描后被改动的正文。", encoding="utf-8")
    changed = check()
    assert (
        changed is not None
        and "B" in changed
        and "合同_V2.txt" in changed
        and "重新扫描" in changed
    )
    (tmp_path / "合同_V2.txt").unlink()
    missing = check()
    assert missing is not None and "无法读取" in missing
    # 没有状态快照（如扫描失败）的来源同样不能放行；全程只 lstat，不重算 hash
    stripped = replace(
        report,
        documents=tuple(replace(d, scan=replace(d.scan, size=None)) for d in report.documents),
    )
    assert "没有可核验" in input_guard(roots, stripped, a, b)()
    (tmp_path / "合同_V2.txt").write_text("x" * 4096, encoding="utf-8")
    assert "已被修改" in input_guard(roots, report, a, b)()
