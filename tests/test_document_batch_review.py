"""Offline review contracts using only synthetic local samples."""

import json
import logging
import re
import struct
from dataclasses import replace
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from file_toolbox.core.document_batch import (
    NamingRule,
    NamingRules,
    ReviewInputChanged,
    ReviewSession,
    RootMap,
    ScanCancelled,
    SourceRef,
    comparison,
    draft_decisions,
    extract_text,
    extraction,
    iter_scan,
    review,
    scanner,
    write_review,
)

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def para(text):
    return f"<w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p>"


def table(*cells):
    return (
        "<w:tbl><w:tr>"
        + "".join(f"<w:tc>{para(cell)}</w:tc>" for cell in cells)
        + "</w:tr></w:tbl>"
    )


def docx(path, content, *, extras=(), raw=None):
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(
            "word/document.xml",
            raw if raw is not None else f"<w:document {W}><w:body>{content}</w:body></w:document>",
        )
        for extra in extras:
            archive.writestr(extra, "not extracted")


def pdf(path, *pages, password=None, image=False):
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=250, height=250)
        if text is None:
            continue
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        resources = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        page[NameObject("/Resources")] = resources
        commands = b"BT /F1 10 Tf 10 100 Td (" + text.encode("ascii") + b") Tj ET"
        if image:
            graphic = DecodedStreamObject()
            graphic.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): NumberObject(1),
                    NameObject("/Height"): NumberObject(1),
                    NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                    NameObject("/BitsPerComponent"): NumberObject(8),
                }
            )
            graphic.set_data(b"\x00")
            resources[NameObject("/XObject")] = DictionaryObject(
                {NameObject("/Image1"): writer._add_object(graphic)}
            )
            commands += b" /Image1 Do"
        if text or image:
            stream = DecodedStreamObject()
            stream.set_data(commands)
            page[NameObject("/Contents")] = writer._add_object(stream)
    if password:
        writer.encrypt(password)
    writer.write(path)


def roots(path):
    return RootMap({"r": path})


def bind(path):
    return roots(path.parent), next(
        record
        for record in iter_scan(roots(path.parent))
        if record.source.relative_path == path.name
    )


def extract(path):
    return extract_text(*bind(path))


def test_cross_format_exact_groups_and_key_legal_changes(tmp_path):
    text = "Service provider must respond within 24 hours; fee USD 500 per day at 15%."
    docx(tmp_path / "A042_v1.docx", para(text))
    pdf(tmp_path / "A042_v2.pdf", text)
    (tmp_path / "A042_v3.txt").write_text(
        text.replace("24", "2")
        .replace("500", "700")
        .replace("must", "must not")
        .replace("15%", "5%"),
        encoding="utf-8",
    )
    (tmp_path / "copy.md").write_bytes((tmp_path / "A042_v3.txt").read_bytes())
    rule = NamingRules((NamingRule("number", "filename", re.compile(r"(?P<document_id>A\d+)_")),))
    session = ReviewSession()
    report = session.build(roots(tmp_path), rules=rule)
    assert [
        s.relative_path for g in report.groups if g.kind == "byte_identical" for s in g.members
    ] == ["A042_v3.txt", "copy.md"]
    assert any(
        g.kind == "normalized_text_identical"
        and {s.relative_path for s in g.members} == {"A042_v1.docx", "A042_v2.pdf"}
        for g in report.groups
    )
    diff = next(
        p
        for p in report.comparisons
        if p.before.relative_path == "A042_v2.pdf" and p.after.relative_path == "A042_v3.txt"
    )
    assert diff.kind == "near_revision" and not diff.issues
    assert any(f.before.text == "24" and f.after.text == "2" for f in diff.fragments)
    assert any(f.before.text == "500" and f.after.text == "700" for f in diff.fragments)
    assert any(f.after.text == "not" and not f.before.text for f in diff.fragments)
    assert any(f.before.text == "15" and f.after.text == "5" for f in diff.fragments)
    assert {"number", "money", "duration", "ratio", "negation"} <= {
        h.category for f in diff.fragments for h in (*f.before.highlights, *f.after.highlights)
    }
    assert all(
        f.before.start.location == "page:1" and f.after.start.location == "line:1"
        for f in diff.fragments
    )
    assert all(
        f.before_input.sha256 and f.before_input.fields["document_id"].selected.value == "A042"
        for f in diff.fragments
    )
    assert all(f.before.context_before and f.after.context_after for f in diff.fragments)
    assert all(
        g.state == "pending" and g.representative is None for g in draft_decisions(report).groups
    )
    replay = session.build(roots(tmp_path), rules=rule)
    assert replay.comparisons == report.comparisons
    assert (
        replay.stats.extraction_cache_hits == 4
        and replay.stats.comparison_cache_hits == report.stats.candidate_pairs
    )
    backwards = session.compare_sources(roots(tmp_path), report, diff.after, diff.before)
    assert (
        backwards.before == diff.after
        and backwards.fragments[0].fragment_id != diff.fragments[0].fragment_id
    )
    assert backwards.fragments[0].after.start.location == "page:1"
    output = tmp_path / "differences.json"
    write_review(output, report)
    saved = json.loads(output.read_text(encoding="utf-8"))
    saved_diff = next(
        x
        for x in saved["report"]["comparisons"]
        if x["before"]["relative_path"] == "A042_v2.pdf"
        and x["after"]["relative_path"] == "A042_v3.txt"
    )
    fragment = next(f for f in saved_diff["fragments"] if f["before"]["text"] == "24")
    identity = json.loads(fragment["fragment_id"])
    assert identity[:4] == [
        fragment["rule_version"],
        fragment["before_input"]["source"],
        fragment["before_input"]["sha256"],
        fragment["before_coverage"]["extractor"],
    ]
    assert str(tmp_path) not in output.read_text(encoding="utf-8")


def test_tables_preserve_row_and_cell_boundaries_with_original_positions(tmp_path):
    docx(
        tmp_path / "agreement-a.docx",
        para("付款与验收条款") + table("付款不得超过24小时", "金额￥500元；管径5 mm"),
    )
    docx(
        tmp_path / "agreement-b.docx",
        para("付款与验收条款") + table("付款得超过2小时", "金额￥700元；管径5 cm"),
    )
    docx(
        tmp_path / "agreement-c.docx",
        para("付款与验收条款") + table("付款不得超过24小时 金额￥500元；管径5 mm", ""),
    )
    session = ReviewSession()
    report = session.build(roots(tmp_path))
    a, b, c = (doc.scan.source for doc in report.documents)
    diff = session.compare_sources(roots(tmp_path), report, a, b)
    assert not report.groups
    assert any(
        f.before.text == "不" and any(h.category == "negation" for h in f.before.highlights)
        for f in diff.fragments
    )
    assert any(
        f.before.text == "mm"
        and f.after.text == "cm"
        and any(h.category == "unit" for h in f.after.highlights)
        for f in diff.fragments
    )
    assert any(
        f.before.start.location == "table:1/row:1/cell:2/paragraph:1" for f in diff.fragments
    )
    moved = session.compare_sources(roots(tmp_path), report, a, c)
    assert any(f.before.boundaries or f.after.boundaries for f in moved.fragments)


def test_same_name_cross_project_scan_and_supplement_remain_independent(tmp_path):
    sources = {name: tmp_path / name for name in ["ProjectA", "ProjectB"]}
    for path in sources.values():
        path.mkdir()
    a, b = sources.values()
    first = "合同模板 本条款适用于工程 A，不得延迟 24 小时。"
    (a / "同名.txt").write_text(first, encoding="utf-8")
    (b / "同名.txt").write_text(first.replace(" A", " B"), encoding="utf-8")
    (b / "相同模板.txt").write_text(first, encoding="utf-8")
    (a / "补充协议.txt").write_text(first, encoding="utf-8")
    pdf(a / "盖章扫描.pdf", "", image=True)
    rule = NamingRules((NamingRule("p", "relative_path", re.compile(r"^(?P<project>[^/]+)/")),))
    report = ReviewSession().build(roots(tmp_path), rules=rule)
    assert len(report.documents) == 5
    assert all(
        len({s.relative_path.split("/")[0] for s in group}) == 1
        for group in report.suggested_groups
    )
    conflicts = next(g for g in report.groups if g.kind == "same_name_conflict")
    assert {s.relative_path for s in conflicts.members} == {
        "ProjectA/同名.txt",
        "ProjectB/同名.txt",
    }
    pair = next(p for p in report.comparisons if p.kind == "same_name_conflict")
    assert "different_projects" in pair.issues and pair.fragments
    scan = next(doc for doc in report.documents if doc.scan.source.relative_path.endswith(".pdf"))
    assert (
        scan.extraction.status == "not_extracted"
        and "pdf_page_without_text" in scan.extraction.issues
    )
    assert scan.extraction.limited_locations == ("page:1",)
    assert next(
        doc for doc in report.documents if "补充协议" in doc.scan.source.relative_path
    ).supplement_hint


@pytest.mark.parametrize(
    ("name", "body", "status", "code"),
    [
        ("broken.docx", b"not ZIP", "not_extracted", "malformed_document"),
        (
            "encrypted.docx",
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
            "not_extracted",
            "docx_encrypted_or_legacy_container",
        ),
        ("broken.pdf", b"%PDF-1.4\nSECRET parsing input", "not_extracted", "malformed_document"),
        ("legacy.doc", b"not analyzed", "not_extracted", "unsupported_extractor"),
        ("binary.txt", b"A\x00B", "not_extracted", "text_encoding_or_binary"),
        ("unknown.txt", b"\xa1", "not_extracted", "text_encoding_or_binary"),
        ("empty.md", b" \t\n", "empty", None),
    ],
)
def test_nontext_or_broken_materials_are_accountable(
    tmp_path, name, body, status, code, caplog, capsys
):
    path = tmp_path / name
    path.write_bytes(body)
    result = extract(path)
    assert result.info.status == status
    assert result.info.issues == ((code,) if code else ())
    assert "SECRET" not in caplog.text + capsys.readouterr().err


def test_pdf_encryption_partial_pages_images_and_limits(tmp_path, monkeypatch):
    target = tmp_path / "encrypted.pdf"
    pdf(target, "private", password="synthetic")
    assert extract(target).info.issues == ("encrypted",)
    target = tmp_path / "mixed.pdf"
    pdf(target, "available", None, "later", image=True)
    result = extract(target)
    assert result.info.status == "partial"
    assert [block.text.strip() for block in result.blocks] == ["available", "later"]
    assert result.info.limited_locations == ("page:1", "page:2", "page:3")
    monkeypatch.setattr(extraction, "_MAX_PAGES", 1)
    assert "pdf_page_limit" in extract(target).info.issues
    pdf(tmp_path / "no_pages.pdf")
    assert extract(tmp_path / "no_pages.pdf").info.issues == ("pdf_no_pages",)


def test_pdf_inline_visual_annotations_and_config_failure(tmp_path, monkeypatch):
    import pypdf
    from pypdf.errors import LimitReachedError

    path = tmp_path / "inline.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=250, height=250)[NameObject("/Annots")] = ArrayObject()
    writer.add_blank_page(width=250, height=250)
    writer.write(path)

    def inline(_page, *, visitor_operand_before, **_kwargs):
        visitor_operand_before(b"INLINE IMAGE", [], [], [])
        return "synthetic text"

    monkeypatch.setattr(pypdf.PageObject, "extract_text", inline)
    result = extract(path)
    assert result.info.status == "partial"
    assert result.info.issues == ("pdf_annotations_not_read", "pdf_visual_content_not_verified")
    assert result.info.limited_locations == ("page:1", "page:2")

    def over_limit(_page, **_kwargs):
        from pypdf import get_configuration

        assert get_configuration().zlib_maximum_output_length == 2_000_000
        assert get_configuration().jbig2dec_binary is None
        raise LimitReachedError("parser detail must not escape")

    monkeypatch.setattr(pypdf.PageObject, "extract_text", over_limit)
    assert extract(path).info.issues == ("pdf_annotations_not_read", "pdf_parser_limit")
    monkeypatch.delattr(pypdf, "apply_configuration")
    assert extract(path).info.issues == ("pdf_scoped_limits_unavailable",)


def test_docx_malformed_archive_metadata_and_nonrendered_markup(tmp_path):
    target = tmp_path / "archive.docx"
    tagged = "<w:smartTag>" * 130 + "<w:r><w:t>不</w:t></w:r>" + "</w:smartTag>" * 130
    docx(
        target,
        "<w:p><w:pPr><w:numPr/></w:pPr>"
        + tagged
        + "<w:r><w:t>允许\ufffd</w:t><w:unknown/></w:r></w:p>"
        "<w:tbl><w:unknown/><w:tr><w:unknown/><w:tc><w:tcPr><w:vAlign/></w:tcPr>"
        + para("值")
        + "</w:tc></w:tr></w:tbl><w:sectPr/>",
    )
    issues = extract(target).info.issues
    assert set(issues) == {
        "docx_inline_depth_limit",
        "docx_numbering_not_reconstructed",
        "docx_unhandled_markup",
        "docx_unhandled_table_content",
        "unreliable_characters",
    }
    buffer = bytearray(target.read_bytes())
    central = buffer.index(b"PK\x01\x02")
    struct.pack_into("<H", buffer, central + 8, 1)  # Encrypted ZIP member flag.
    target.write_bytes(buffer)
    assert extract(target).info.issues == ("encrypted",)
    struct.pack_into("<H", buffer, central + 8, 0)
    end = buffer.index(b"PK\x05\x06", central)
    struct.pack_into("<HH", buffer, end + 8, 2049, 2049)
    target.write_bytes(buffer)
    assert extract(target).info.issues == ("docx_archive_limit",)
    struct.pack_into("<HH", buffer, end + 8, 1, 1)
    target.write_bytes(buffer + b"trailing junk")
    assert extract(target).info.issues == ("malformed_document",)


def test_parser_logging_is_scoped_and_no_sensitive_parse_data_escapes(
    tmp_path, monkeypatch, caplog
):
    from pypdf import PageObject

    target = tmp_path / "example.pdf"
    pdf(target, "text")
    actual = PageObject.extract_text
    logger = logging.getLogger("pypdf._page")

    def warned(*args, **kwargs):
        logger.warning("SECRET PDF operand")
        return actual(*args, **kwargs)

    monkeypatch.setattr(PageObject, "extract_text", warned)
    assert "pdf_parser_warning" in extract(target).info.issues
    assert "SECRET PDF operand" not in caplog.text
    logger.warning("ordinary log after extraction")
    assert "ordinary log after extraction" in caplog.text


def test_docx_coverage_features_and_zip_xml_limits(tmp_path, monkeypatch):
    target = tmp_path / "revisions.docx"
    docx(
        target,
        para("正文")
        + "<w:p><w:ins><w:r><w:t>未采用文字</w:t></w:r></w:ins><w:hyperlink><w:r><w:t>合同</w:t><w:tab/><w:t>金额</w:t><w:br/><w:t>500</w:t><w:noBreakHyphen/></w:r></w:hyperlink></w:p><w:altChunk/>"
        + '<w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'
        + para("合并单元格")
        + "<w:tbl/></w:tc></w:tr></w:tbl>",
        extras=("word/header1.xml",),
    )
    result = extract(target)
    assert result.info.status == "partial"
    assert set(result.info.issues) == {
        "docx_complex_or_visual_content",
        "docx_extra_parts_not_read",
        "docx_merged_cells",
        "docx_unhandled_table_content",
        "docx_unhandled_body_content",
    }
    assert result.blocks[1].text == "合同\t金额\n500‑"
    target = tmp_path / "bad.docx"
    docx(target, "", raw='<!DOCTYPE document [<!ENTITY x "expand">]><document>&x;</document>')
    assert extract(target).info.issues == ("docx_xml_unsupported",)
    docx(target, "", raw="<broken")
    assert extract(target).info.issues == ("malformed_document",)
    docx(target, "", raw=f"<w:document {W}/>")
    assert extract(target).info.issues == ("docx_missing_or_duplicate_body",)
    with ZipFile(target, "w") as archive:
        archive.writestr("not-a-body", "example")
    assert extract(target).info.issues == ("docx_missing_or_duplicate_body",)
    docx(target, para("x" * 200_000))
    assert extract(target).info.issues == ("docx_archive_limit",)
    docx(target, para("normal"))
    monkeypatch.setattr(extraction, "_MAX_XML", 75)
    assert extract(target).info.issues == ("docx_archive_limit",)


def test_extraction_rechecks_fingerprint_size_and_failures_without_cache_poison(
    tmp_path, monkeypatch
):
    target = tmp_path / "report.txt"
    target.write_text("first", encoding="utf-8")
    bound_roots, scan = bind(target)
    target.write_text("later", encoding="utf-8")
    assert extract_text(bound_roots, scan).info.issues == ("input_changed",)
    with pytest.raises(ValueError, match="普通文件"):
        scanner.read_scan_bytes(bound_roots, replace(scan, status="unavailable"), max_bytes=100)
    with pytest.raises(ValueError, match="大小上限"):
        scanner.read_scan_bytes(bound_roots, scan, max_bytes=1)
    assert extract_text(bound_roots, replace(scan, sha256=None)).info.issues == (
        "scan_not_verified",
    )
    read = extraction.read_scan_bytes

    def denied(*args, **kwargs):
        raise PermissionError("never show path or contents")

    with monkeypatch.context() as patch:
        patch.setattr(extraction, "read_scan_bytes", denied)
        session = ReviewSession()
        report = session.build(bound_roots)
        assert report.documents[0].extraction.issues == ("read_failed",)
    assert extraction.read_scan_bytes is read
    restarted = session.build(bound_roots)
    assert (
        restarted.stats.extraction_cache_hits == 0
        and restarted.documents[0].extraction.status == "complete"
    )
    target.unlink()
    assert extract_text(bound_roots, scan).info.issues == ("input_changed",)


def test_text_limits_diff_limits_and_explicit_unparsed_pair(tmp_path, monkeypatch):
    a = tmp_path / "A.txt"
    a.write_text("first\nsecond\nthird", encoding="utf-16")
    with monkeypatch.context() as patch:
        patch.setattr(extraction, "_MAX_BLOCKS", 2)
        result = extract(a)
        assert result.info.status == "partial" and result.info.issues == ("text_limit",)
        assert result.info.limited_locations == ("line:3",)
        patch.setattr(extraction, "MAX_INPUT_BYTES", 2)
        assert extract(a).info.issues == ("input_size_limit",)
    b = tmp_path / "B.txt"
    a.write_text("left " * 300 + "shared limit 24 hours", encoding="utf-8")
    b.write_text("right " * 300 + "shared limit 2 hours", encoding="utf-8")
    empty = tmp_path / "empty.md"
    empty.write_text(" \n", encoding="utf-8")
    session = ReviewSession()
    report = session.build(roots(tmp_path))
    x, y, z = (doc.scan.source for doc in report.documents)
    monkeypatch.setattr(comparison, "_MAX_DIFF_WORK", 4)
    limited = session.compare_sources(roots(tmp_path), report, x, y)
    assert {"diff_work_limit", "excerpt_limit"} <= set(limited.issues)
    assert (
        limited.fragments[0].method == "bounded_region"
        and limited.fragments[0].before.excerpt_truncated
    )
    no_text = session.compare_sources(roots(tmp_path), report, x, z)
    assert no_text.similarity is None and not no_text.fragments and "missing_text" in no_text.issues
    with pytest.raises(ValueError, match="两个不同"):
        session.compare_sources(roots(tmp_path), report, x, x)
    with pytest.raises(ValueError, match="不在该报告"):
        session.compare_sources(roots(tmp_path), report, x, SourceRef("r", "invented.txt"))
    a.write_text("changed since report", encoding="utf-8")
    with pytest.raises(ReviewInputChanged, match="旧人工决定") as changed:
        session.compare_sources(roots(tmp_path), report, x, y)
    assert not changed.value.comparison.fragments
    assert changed.value.comparison.before_coverage.issues == ("input_changed",)
    monkeypatch.setattr(comparison, "MAX_TOKENS", 3)
    monkeypatch.setattr(review, "_TEXT_BUDGET", 4)
    fresh = ReviewSession().build(roots(tmp_path))
    assert fresh.stats.text_budget_deferred >= 1
    assert any("token_limit" in doc.extraction.issues for doc in fresh.documents)


def test_cancel_after_completed_comparison_reuses_text_and_diff(tmp_path):
    text = "the recipient must respond within {} hours after delivery"
    for i in range(3):
        (tmp_path / f"agreement-{i}.txt").write_text(text.format(i + 24), encoding="utf-8")
    session = ReviewSession()
    cancelled = False

    def progress(event):
        nonlocal cancelled
        if event.phase == "compare" and event.completed == 1:
            cancelled = True

    with pytest.raises(ScanCancelled):
        session.build(roots(tmp_path), progress=progress, cancel_check=lambda: cancelled)
    assert len(list(tmp_path.iterdir())) == 3
    report = session.build(roots(tmp_path))
    assert report.stats.extraction_cache_hits == 3
    assert report.stats.comparison_cache_hits == 1 and report.stats.candidate_pairs == 3
    first = report.comparisons[0].fragments[0]
    changed = tmp_path / first.after_input.source.relative_path
    changed.write_text(text.format(72), encoding="utf-8")
    after = session.build(roots(tmp_path))
    assert after.stats.extraction_cache_hits == 2 and after.stats.comparison_cache_hits == 1
    assert after.comparisons[0].fragments[0].fragment_id != first.fragment_id


def test_frequent_terms_and_dense_postings_are_bounded(tmp_path, monkeypatch):
    for i in range(18):
        (tmp_path / f"template-{i:02}.txt").write_text(
            f"同模板通用词 shared boilerplate terms apply case {i}", encoding="utf-8"
        )
    report = ReviewSession().build(roots(tmp_path))
    assert report.stats.common_keys_skipped > 0 and report.stats.candidate_pairs == 0
    (tmp_path / "template-00.txt").write_text("unrelated text\n", encoding="utf-8")
    a = tmp_path / "near-a.md"
    b = tmp_path / "near-b.md"
    c = tmp_path / "near-c.md"
    for i, path in enumerate((a, b, c)):
        path.write_text(
            f"obligation must honor designated local commitment for {i} days", encoding="utf-8"
        )
    monkeypatch.setattr(comparison, "_PAIR_DEGREE", 1)
    monkeypatch.setattr(review, "_MAX_REPORT_FRAGMENTS", 0)
    report = ReviewSession().build(roots(tmp_path))
    assert report.stats.pair_limit_reached and report.stats.fragments_omitted_by_report_limit == 1
    assert report.comparisons[0].issues == ("report_fragment_limit",)


def test_docx_visible_smarttag_negation_and_unknown_inline_content(tmp_path):
    a, b, c = (tmp_path / f"contract-{tag}.docx" for tag in "abc")
    docx(a, para("允许转包"))
    docx(
        b,
        '<w:p><w:smartTag w:uri="urn:test" w:element="term"><w:customXml><w:r><w:t>不</w:t></w:r></w:customXml></w:smartTag><w:r><w:t>允许转包</w:t></w:r></w:p>',
    )
    docx(
        c,
        "<w:p><w:extension><w:r><w:t>不</w:t></w:r></w:extension><w:r><w:t>允许转包</w:t></w:r></w:p>",
    )
    report = ReviewSession().build(roots(tmp_path))
    assert not any(group.kind == "normalized_text_identical" for group in report.groups)
    assert report.documents[1].extraction.status == "complete"
    assert report.documents[2].extraction.issues == ("docx_unhandled_inline_content",)
    pair = next(
        p
        for p in report.comparisons
        if p.before.relative_path == a.name and p.after.relative_path == b.name
    )
    (fragment,) = pair.fragments
    assert fragment.before.text == "" and fragment.after.text == "不"
    assert fragment.after.start.location == "paragraph:1"


@pytest.mark.parametrize("extra", ["", "不"])
def test_long_repetitive_contract_finds_first_and_last_change(tmp_path, extra):
    middle = "相同条款" * 260
    a, b = tmp_path / "合同_V1.txt", tmp_path / "合同_V2.txt"
    a.write_text(f"24小时{middle}金额100元", encoding="utf-8")
    b.write_text(f"{extra}2小时{middle}金额200元", encoding="utf-8")
    session = ReviewSession()
    report = session.build(roots(tmp_path))
    pair = session.compare_sources(
        roots(tmp_path), report, *(doc.scan.source for doc in report.documents)
    )
    assert pair.kind == "near_revision" and pair.similarity > 0.99
    assert not pair.issues
    assert [(f.before.text, f.after.text) for f in pair.fragments] == [
        ("24", f"{extra}2"),
        ("100", "200"),
    ]
    assert any(h.category == "money" for h in pair.fragments[-1].after.highlights)
    assert all(f.method == "token_diff" for f in pair.fragments)


def test_aligned_anchor_recovers_all_regularly_spaced_money_changes(tmp_path):
    gap = "相同条款" * 64
    for filename, initial in (("A合同.txt", 100), ("B合同.txt", 200)):
        (tmp_path / filename).write_text(
            gap.join(f"金额{i}元" for i in range(initial, initial + 5)), encoding="utf-8"
        )
    session = ReviewSession()
    report = session.build(roots(tmp_path))
    result = session.compare_sources(
        roots(tmp_path), report, *(doc.scan.source for doc in report.documents)
    )
    assert result.kind == "near_revision" and result.similarity > 0.99 and not result.issues
    assert [(f.before.text, f.after.text) for f in result.fragments] == [
        (str(i), str(i + 100)) for i in range(100, 105)
    ]


def test_explicit_unparsed_pair_streams_fingerprints_without_capturing_bytes(tmp_path, monkeypatch):
    # Exercise the real scanner at a low parse limit, without large fixture allocations.
    monkeypatch.setattr(extraction, "MAX_INPUT_BYTES", 16)
    (tmp_path / "oversize.pdf").write_bytes(b"x" * 17)
    (tmp_path / "legacy.doc").write_bytes(b"unparsed")
    session = ReviewSession()
    root = roots(tmp_path)
    report = session.build(root)
    original = scanner._fingerprint
    checked = []

    def track(path, *args, capture=None, **kwargs):
        checked.append((path.name, capture))
        return original(path, *args, capture=capture, **kwargs)

    monkeypatch.setattr(scanner, "_fingerprint", track)
    result = session.compare_sources(root, report, *(doc.scan.source for doc in report.documents))
    assert checked == [("legacy.doc", None), ("oversize.pdf", None)]
    assert result.before_coverage.issues == ("unsupported_extractor",)
    assert result.after_coverage.issues == ("input_size_limit",)
    assert not result.fragments


def test_single_initial_negation_no_longer_offsets_all_shingles(tmp_path):
    original = "允许" + "".join(chr(0x4E10 + i) for i in range(58))
    (tmp_path / "合同_V1.txt").write_text(original, encoding="utf-8")
    (tmp_path / "合同_V2.txt").write_text("不" + original, encoding="utf-8")
    report = ReviewSession().build(roots(tmp_path))
    assert report.stats.candidate_pairs == 1
    (pair,) = report.comparisons
    assert pair.kind == "near_revision" and pair.fragments[0].after.text == "不"


def test_resume_protects_late_cached_extractions_under_active_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "_TEXT_BUDGET", 110)
    for i in range(6):
        (tmp_path / f"fixture-{i}.txt").write_text("共同文本" * 10 + str(i), encoding="utf-8")
    session = ReviewSession()
    stop = False

    def progress(event):
        nonlocal stop
        stop = event.phase == "extract" and event.completed == 6

    with pytest.raises(ScanCancelled):
        session.build(roots(tmp_path), progress=progress, cancel_check=lambda: stop)
    for _ in range(2):
        replay = session.build(roots(tmp_path))
        assert replay.stats.extraction_cache_hits == 2
        assert replay.stats.text_budget_deferred == 4
        assert session._text_weight <= 110
    a, b = [
        doc.scan.source for doc in replay.documents if "batch_text_budget" in doc.extraction.issues
    ][-2:]
    explicit = session.compare_sources(roots(tmp_path), replay, a, b)
    assert (
        explicit.fragments
        and explicit.fragments[0].before.text == "4"
        and explicit.fragments[0].after.text == "5"
    )


def test_empty_body_only_has_byte_evidence_not_matching_suggestions(tmp_path):
    for name in ("合同甲.txt", "合同乙.txt"):
        (tmp_path / name).touch()
    report = ReviewSession().build(roots(tmp_path))
    assert [group.kind for group in report.groups] == ["byte_identical"]
    assert report.stats.candidate_pairs == 0 and not report.comparisons
    assert [len(group.members) for group in draft_decisions(report).groups] == [1, 1]
