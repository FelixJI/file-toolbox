"""#195 批次接入：MinerU 只上传显式选中且核验通过的 PDF；TEI 只用本地文本补充候选，不改写本地结果。"""

import json
import os
from dataclasses import replace

import pytest
from document_batch_gui_helpers import TEXT, write_pdf
from test_document_ai_local_services import endpoint as endpoint
from test_document_ai_local_services import mineru, tei

from file_toolbox.core.document_ai import (
    NotAuthorized,
    NotEnabled,
    ServiceUnavailable,
    parse_content_list,
)
from file_toolbox.core.document_ai import tei as tei_module
from file_toolbox.core.document_batch import (
    FieldCandidate,
    InputVersion,
    NamedField,
    ReviewSession,
    RootMap,
    SourceRef,
)
from file_toolbox.core.document_batch import semantic as semantic_module
from file_toolbox.core.document_batch.comparison import compare_pair, prepare_text
from file_toolbox.core.document_batch.derived_compare import derived_candidates
from file_toolbox.core.document_batch.mineru_batch import derived_text, plan_mineru, run_mineru
from file_toolbox.core.document_batch.semantic import (
    plan_semantic,
    run_semantic,
    semantic_texts,
)

SCAN = SourceRef("r", "扫描件.pdf")
SCAN_B = SourceRef("r", "扫描件_B.pdf")
NOTE = SourceRef("r", "说明.txt")
V1 = SourceRef("r", "合同_V1.txt")
V2 = SourceRef("r", "合同_V2.txt")
ALONE = SourceRef("r", "独立.txt")


def _write(tmp_path) -> RootMap:
    write_pdf(tmp_path / "扫描件.pdf", "")  # 无文字层的扫描件：本地提取为空
    write_pdf(tmp_path / "扫描件_B.pdf", "")
    (tmp_path / "说明.txt").write_text("说明文字", encoding="utf-8")
    (tmp_path / "合同_V1.txt").write_text("同一份合同的第一版。" + TEXT, encoding="utf-8")
    (tmp_path / "合同_V2.txt").write_text(
        "同一份合同的第二版。" + TEXT.replace("24", "36"), encoding="utf-8"
    )
    (tmp_path / "独立.txt").write_text(
        "与其他材料无关的独立内容，没有任何共通条款。", encoding="utf-8"
    )
    return RootMap({"r": tmp_path})


def _content(*texts: str) -> bytes:
    """官方 3.4.5 回环：content_list 为整份文件的 JSON 字符串（对象数组）。"""
    return json.dumps(
        {
            "version": "3.4.5",
            "backend": "pipeline",
            "results": {
                "document": {
                    "content_list": json.dumps(
                        [
                            {"type": "text", "page_idx": i, "text": text}
                            for i, text in enumerate(texts)
                        ],
                        ensure_ascii=False,
                    )
                }
            },
        }
    ).encode()


def test_mineru_plan_filters_selection_and_uploads_only_verified_pdfs(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    docs = {doc.scan.source: doc for doc in report.documents}
    baseline = docs[SCAN].extraction.status
    assert baseline != "complete"  # 基线：空白扫描件本地没有正文
    with pytest.raises(NotEnabled):
        plan_mineru(mineru(url, enabled=False), roots, report, [SCAN])
    plan = plan_mineru(mineru(url), roots, report, [SCAN, NOTE, SCAN, V1])
    assert [item.source for item in plan.items] == [SCAN]  # 只有 PDF 上传；重复选择只保留一份
    assert [(s, why) for s, why in plan.excluded] == [(NOTE, "仅支持 PDF"), (V1, "仅支持 PDF")]
    described = "\n".join(plan.describe())
    assert (
        "明文 HTTP" in described
        and "超时" in described
        and "表单字段" in described
        and "document.pdf" in described
    )
    assert "r:扫描件.pdf" in described and "r:说明.txt" in described  # 根 ID + 相对路径可区分
    state["mineru"] = (200, _content("扫描件识别文本", "第二页"))
    progress = []
    result = run_mineru(plan, progress=lambda done, total: progress.append((done, total)))
    assert [o.status for o in result.outcomes] == ["success"]
    assert result.counts() == {"success": 1} and progress[-1] == (1, 1)
    assert all(o.attempts == 1 for o in result.outcomes)
    assert len(state["requests"]) == 1
    body = state["requests"][0][3].decode("latin-1")
    assert "扫描件" not in body and 'filename="document.pdf"' in body  # 不上传文件名
    assert "return_content_list" in body and "true" in body and "pipeline" in body
    derived = derived_text(result.outcomes[0])
    assert derived is not None and derived.info.extractor == "mineru/3.4.5/pipeline"
    assert derived.info.status == "complete" and [b.location for b in derived.blocks] == [
        "page 1",
        "page 2",
    ]
    assert docs[SCAN].extraction.status == baseline  # 本地报告不被改写


def test_mineru_changed_or_oversized_original_is_never_uploaded(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    plan = plan_mineru(mineru(url), roots, report, [SCAN])
    path = tmp_path / "扫描件.pdf"
    before = path.stat()
    write_pdf(path, "%PDF-1.4 replaced")  # 扫描后被改动
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    result = run_mineru(plan)
    assert result.outcomes[0].status == "failed" and "扫描后" in result.outcomes[0].error_text
    assert state["requests"] == []
    small = plan_mineru(mineru(url, max_upload_bytes=10), roots, report, [SCAN])
    assert small.items == () and "上限" in small.excluded[0][1]


def test_mineru_same_size_and_mtime_replacement_is_refused_by_fingerprint(endpoint, tmp_path):
    """同大小、同 mtime 的原件替换：状态快照看不出，必须由 #187 指纹核验拦下，零上传。"""
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    plan = plan_mineru(mineru(url), roots, report, [SCAN])
    path = tmp_path / "扫描件.pdf"
    original = path.read_bytes()
    stat = path.stat()
    forged = original[:-1] + bytes([original[-1] ^ 0x01])  # 同长度、不同内容
    path.write_bytes(forged)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.stat().st_size == stat.st_size and path.stat().st_mtime_ns == stat.st_mtime_ns
    assert input_guard_ok(plan)  # 状态快照相同：pair_guard 看不出
    result = run_mineru(plan)
    assert result.outcomes[0].status == "failed" and "扫描后" in result.outcomes[0].error_text
    assert state["requests"] == []


def input_guard_ok(plan) -> bool:
    from file_toolbox.core.document_batch.mineru_batch import input_guard

    return input_guard(plan.roots, plan.items[0].record)() is None


def test_mineru_timeout_empty_plan_and_local_failures_are_classified(
    endpoint, tmp_path, monkeypatch
):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    assert run_mineru(plan_mineru(mineru(url), roots, report, [])).outcomes == ()  # 空计划零请求
    plan = plan_mineru(mineru(url, timeout_seconds=1), roots, report, [SCAN, SCAN_B])
    state["mineru"] = lambda handler, body: (200, _content("ok"), 5.0)
    timed = run_mineru(plan)
    assert all(o.status == "failed" and "超时" in o.error_text for o in timed.outcomes)
    state["mineru"] = (200, _content("ok"))
    calls = []

    def flaky_cancel():
        calls.append(1)
        return len(calls) > 1  # 第一次检查通过，读取期间取消

    cancelled = run_mineru(plan, cancel=flaky_cancel)
    first, rest = cancelled.outcomes[0], cancelled.outcomes[1:]
    assert first.status == "cancelled" and not first.ok  # 读取期间取消：不发请求
    assert all(o.status in ("skipped", "cancelled", "failed") for o in rest)  # 其后不再发送
    monkeypatch.setattr(
        "file_toolbox.core.document_batch.mineru_batch.read_scan_bytes",
        lambda *a, **k: (_ for _ in ()).throw(OSError("locked")),
    )
    broken = run_mineru(plan)
    assert all(
        o.error == "local_read_failed" and "本地读取" in o.error_text for o in broken.outcomes
    )


def test_mineru_failure_keeps_reason_and_never_retries(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    plan = plan_mineru(mineru(url), roots, report, [SCAN, SCAN_B])
    state["mineru"] = (500, b"")
    result = run_mineru(plan)
    assert [o.status for o in result.outcomes] == ["failed", "failed"]
    assert all("不可用" in o.error_text for o in result.outcomes)
    assert len(state["requests"]) == 2 and all(o.attempts == 1 for o in result.outcomes)
    assert derived_text(result.outcomes[0]) is None


def test_mineru_truncated_or_mismatched_results_are_not_complete(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    document = parse_content_list(_content("文本"))
    assert derived_text_from(document).info.status == "complete"
    for issues in (("truncated",), ("skipped_elements:3",), ("backend_mismatch:vlm",)):
        limited = derived_text_from(replace(document, issues=issues))
        assert limited.info.status == "partial"
        docs = {doc.scan.source: doc.scan for doc in report.documents}
        comparison = compare_pair(
            InputVersion.from_scan(docs[SCAN]),
            InputVersion.from_scan(docs[SCAN_B]),
            prepare_text(limited, None),
            prepare_text(limited, None),
        )
        assert "extraction_not_complete" in comparison.issues
        assert comparison.kind not in ("normalized_text_identical", "near_revision")


def derived_text_from(document):
    from file_toolbox.core.document_batch.mineru_batch import ParseOutcome

    return derived_text(ParseOutcome(SCAN, "success", 1, None, document))


def test_empty_pdf_does_not_block_other_selected_files(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    empty = SourceRef("r", "空文件.pdf")
    (tmp_path / empty.relative_path).write_bytes(b"")
    report = ReviewSession().build(roots)
    plan = plan_mineru(mineru(url), roots, report, [empty, SCAN])
    assert [item.source for item in plan.items] == [SCAN]
    assert plan.excluded[0][0] == empty and "空文件" in plan.excluded[0][1]
    assert not state["requests"]
    assert run_mineru(plan).outcomes[0].ok and len(state["requests"]) == 1


def test_local_group_does_not_displace_new_semantic_pair(endpoint, tmp_path, monkeypatch):
    url, state = endpoint
    roots = _write(tmp_path)
    copy = SourceRef("r", "异名副本.txt")
    (tmp_path / copy.relative_path).write_bytes((tmp_path / V1.relative_path).read_bytes())
    report = ReviewSession().build(roots)
    assert any({V1, copy}.issubset(group.members) for group in report.groups)
    texts = semantic_texts(roots, report, [copy, V1, ALONE])
    state["embed"] = (200, b"[[1,0],[1,0],[0.95,0.1]]")
    monkeypatch.setattr(semantic_module, "MAX_CANDIDATES", 1)
    result = run_semantic(plan_semantic(tei(url), report, texts, roots=roots))
    (fresh,) = result.fresh
    assert ALONE in (fresh.before, fresh.after)


def test_tei_semantic_candidates_use_local_texts_and_show_both_sides(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    selection = [V1, V2, ALONE, SCAN]
    texts = semantic_texts(roots, report, selection)
    assert set(texts) == {V1, V2, ALONE}  # 扫描件没有本地文本：不进入 TEI
    with pytest.raises(NotEnabled):
        plan_semantic(tei(url, enabled=False), report, texts)
    plan = plan_semantic(tei(url), report, texts, roots=roots)
    assert [t.label for t in plan.texts] == ["r:合同_V1.txt", "r:合同_V2.txt", "r:独立.txt"]
    described = "\n".join(plan.describe())
    assert json.loads(plan.preview.groups[0].body_json)["inputs"][0] == texts[V1]
    assert texts[V1][:60] in described and "明文 HTTP" in described  # 展示实际正文与风险
    assert "合同_V1.txt" not in plan.preview.groups[0].body_json  # 文件名不发送
    result = run_semantic(plan)
    assert result.texts == 3 and result.dimension == 2
    assert [(c.before, c.after) for c in result.candidates] == [(V1, V2)]
    candidate = result.candidates[0]
    assert candidate.score == 1.0 and candidate.before_text and candidate.after_text
    assert candidate.existing == any({c.before, c.after} == {V1, V2} for c in report.comparisons)
    assert len(state["requests"]) == 1
    sent = json.loads(state["requests"][0][3])
    assert "合同_V1.txt" not in state["requests"][0][3].decode() and len(sent["inputs"]) == 3
    assert sent["truncate"] is False


def test_tei_marks_project_conflict_and_does_not_rewrite_local_results(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    texts = semantic_texts(roots, report, [V1, V2])
    plan = plan_semantic(tei(url), report, texts, roots=roots)
    records = {
        source: replace(
            record,
            fields={
                **record.fields,
                "project": NamedField(FieldCandidate(f"P{i}", "manual"), (), False),
            },
        )
        for i, (source, record) in enumerate(plan.records.items())
    }
    conflicted = run_semantic(replace(plan, records=records))
    assert conflicted.candidates[0].project_conflict and "不同项目" in conflicted.candidates[0].risk
    assert report.comparisons == ReviewSession().build(roots).comparisons  # 本地结果未被改写
    assert (
        len(
            run_semantic(
                plan_semantic(tei(url), report, texts, roots=roots, threshold=1.0)
            ).candidates
        )
        == 1
    )
    with pytest.raises(ValueError):
        plan_semantic(tei(url), report, texts, roots=roots, threshold=0)
    unknown = {replace(V1, relative_path=f"f{i}.txt"): "同义改写文本" for i in range(250)}
    excluded = plan_semantic(tei(url), report, unknown, roots=roots)
    assert excluded.texts == () and len(excluded.excluded) == 250  # 未知来源逐项排除
    monkey = pytest.MonkeyPatch()
    monkey.setattr(semantic_module, "MAX_TEXTS", 2)
    try:
        capped = plan_semantic(
            tei(url),
            report,
            texts | {ALONE: semantic_texts(roots, report, [ALONE])[ALONE]},
            roots=roots,
        )
    finally:
        monkey.undo()
    assert len(capped.texts) == 2 and len(capped.excluded) == 1 and "上限" in capped.excluded[0][1]


def test_tei_stops_at_first_failure_and_refuses_stale_inputs(endpoint, tmp_path, monkeypatch):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    monkeypatch.setattr(tei_module, "MAX_INPUTS_PER_REQUEST", 1)  # 3 条文本 → 3 组串行请求
    texts = semantic_texts(roots, report, [V1, V2, ALONE])
    plan = plan_semantic(tei(url), report, texts, roots=roots)
    state["embed"] = (200, b"[[1.0, 0.0]]")  # 每组 1 条
    assert run_semantic(plan).texts == 3 and len(state["requests"]) == 3
    unknown = plan_semantic(tei(url), report, texts | {replace(V1, relative_path="x.txt"): "x"})
    assert unknown.texts == plan.texts  # 未知来源不进入正文
    state["requests"].clear()
    state["embed"] = (503, b"")
    with pytest.raises(ServiceUnavailable):
        run_semantic(plan)
    assert len(state["requests"]) == 1  # 首败即停：后续分组不再发送

    def change_input(_handler, _body):
        (tmp_path / "合同_V2.txt").write_text("首组在途时被改写的内容。", encoding="utf-8")
        return 200, b"[[1.0, 0.0]]"

    state["embed"] = change_input
    state["requests"].clear()
    with pytest.raises(NotAuthorized, match="修改"):
        run_semantic(plan)
    assert len(state["requests"]) == 1  # 在途变化后不再发送其余分组
    state["requests"].clear()
    with pytest.raises(NotAuthorized, match="修改"):
        run_semantic(plan)
    assert state["requests"] == []  # 预览后输入变化：未发送
    assert run_semantic(plan_semantic(tei(url), report, {}, roots=roots)).candidates == ()


def test_mineru_results_are_not_fed_to_tei_automatically(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    state["mineru"] = (200, _content("扫描件识别文本，包含供应商条款。"))
    plan = plan_mineru(mineru(url), roots, report, [SCAN, SCAN_B])
    state["embed"] = (200, b"[]")
    result = run_mineru(plan)
    assert all(o.ok for o in result.outcomes)
    before = len(state["requests"])
    texts = semantic_texts(roots, report, [SCAN, SCAN_B])
    assert texts == {}  # 启用 TEI 也不会自动拿到 MinerU 结果
    empty = plan_semantic(tei(url), report, texts, roots=roots)
    assert empty.preview.groups == () and empty.preview.describe() == ["没有可发送的文本片段。"]
    assert len(state["requests"]) == before


def test_augmented_comparison_covers_scanned_pair_missing_locally(endpoint, tmp_path):
    """基准对比：本地对扫描件对只能报 missing_text；MinerU 派生文本经同一比较器可得到候选。"""
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    local = next((c for c in report.comparisons if {c.before, c.after} == {SCAN, SCAN_B}), None)
    # 基线：本地对空白扫描件对要么没有候选，要么只能报 missing_text
    assert local is None or "missing_text" in local.issues
    state["mineru"] = (200, _content("供应商应在 24 小时内响应；费用 USD 500/天。"))
    plan = plan_mineru(mineru(url), roots, report, [SCAN, SCAN_B])
    result = run_mineru(plan)
    (derived,) = derived_candidates(roots, report, result, [SCAN, SCAN_B]).candidates
    assert (derived.before, derived.after) == (SCAN, SCAN_B)
    assert derived.evidence
    assert derived.kind in ("byte_identical", "normalized_text_identical")  # 同字节或同文
    assert "missing_text" not in derived.issues
    assert parse_content_list(_content("x")).blocks[0].page == 1


def test_visible_text_match_with_skipped_image_is_only_a_hint(endpoint, tmp_path):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    state["mineru"] = (200, _content((tmp_path / "合同_V1.txt").read_text(encoding="utf8")))
    result = run_mineru(plan_mineru(mineru(url), roots, report, [SCAN]))
    item = result.outcomes[0]
    partial = replace(item.document, issues=("skipped_elements:1",))
    result = replace(result, outcomes=(replace(item, document=partial),))
    (pair,) = derived_candidates(roots, report, result, [SCAN, V1]).candidates
    assert pair.kind == "candidate_only" and pair.evidence and "不完整" in pair.risk


def test_derived_candidates_filter_ungrounded_pairs_and_fallback_to_first_paragraph(
    endpoint, tmp_path
):
    """2 份解析 PDF + 6 份本地文本：只保留有依据的对；相同的 PDF↔TXT 用双方首段兜底。"""
    url, state = endpoint
    roots = _write(tmp_path)
    extra = [f"附件_{i}.txt" for i in range(4)]
    for i, name in enumerate(extra):
        (tmp_path / name).write_text(f"附件 {i} 的独立说明文字，与其他材料无关。", encoding="utf-8")
    report = ReviewSession().build(roots)
    v1_text = (tmp_path / "合同_V1.txt").read_text(encoding="utf-8")
    state["mineru"] = (200, _content(v1_text))
    selection = [SCAN, SCAN_B, NOTE, V1, V2, ALONE, *(SourceRef("r", n) for n in extra)]
    plan = plan_mineru(mineru(url), roots, report, [SCAN, SCAN_B])
    result = run_mineru(plan)
    assert len(state["requests"]) == 2
    before = len(state["requests"])
    derived = derived_candidates(roots, report, result, selection)
    assert len(state["requests"]) == before  # 非 PDF 不上传
    assert {c.after for c in derived.candidates} <= {SCAN_B, V1, V2}  # 过滤无依据对
    same = [c for c in derived.candidates if c.after == V1]
    assert {c.before for c in same} == {SCAN, SCAN_B}
    assert all(c.kind == "normalized_text_identical" and c.evidence for c in same)
    assert same[0].evidence[0].before_text.startswith("同一份合同")  # 无差异时首段兜底
    assert same[0].evidence[0].after_text.startswith("同一份合同")
    assert "只读" in derived.describe()[0]


def test_derived_candidates_cap_pairs_before_reading(endpoint, tmp_path, monkeypatch):
    url, state = endpoint
    roots = _write(tmp_path)
    report = ReviewSession().build(roots)
    state["mineru"] = (200, _content("文本"))
    plan = plan_mineru(mineru(url), roots, report, [SCAN])
    result = run_mineru(plan)
    fake = [replace(NOTE, relative_path=f"n{i}.txt") for i in range(5)]
    reads = []
    real_extract = semantic_module.extract_text

    def counting(*args, **kwargs):
        reads.append(args[1].source)
        return real_extract(*args, **kwargs)

    monkeypatch.setattr("file_toolbox.core.document_batch.derived_compare.extract_text", counting)
    monkeypatch.setattr("file_toolbox.core.document_batch.derived_compare.MAX_DERIVED_PAIRS", 3)
    derived = derived_candidates(roots, report, result, [SCAN, *fake])
    assert derived.skipped == ()  # 未知来源不在扫描结果中，直接忽略
    real = [SourceRef("r", n) for n in ("说明.txt", "合同_V1.txt", "合同_V2.txt", "独立.txt")]
    derived = derived_candidates(roots, report, result, [SCAN, *real])
    assert set(reads) == set(real[:3]) and len(derived.skipped) == 1  # 上限在提取前约束
