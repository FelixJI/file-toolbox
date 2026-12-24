"""生成 PDF 的最终文件、真实页面和失败后可继续的范围。"""

import stat
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, NameObject, NullObject, NumberObject
from typer.testing import CliRunner

from file_toolbox.cli.main import app
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core import output_file
from file_toolbox.core.batch_pdf import PDFGeneratorService


def pages(path):
    with path.open("rb") as stream:
        return [page.extract_text().strip() for page in PdfReader(stream).pages]


@pytest.mark.parametrize("mode", ["separate", "merge"])
def test_collision_during_conversion_keeps_both_documents_and_reports_real_path(
    mode, make_text_pdf, tmp_path, monkeypatch
):
    source = make_text_pdf("扫描.pdf", ["our page"])
    out = tmp_path / "归档"
    out.mkdir()
    config = {
        "output_mode": mode,
        "merge_filename": source.name,
        "same_as_source": False,
        "output_dir": out,
    }
    service = PDFGeneratorService()
    method = "generate_pdf" if mode == "separate" else "merge_pdfs"
    convert = getattr(service, method)
    target = out / source.name
    notifications = []

    def race(*args, **kwargs):
        if not target.exists():
            make_text_pdf("归档/扫描.pdf", ["other user"])
        return convert(*args, **kwargs)

    def on_output(path, rows):
        notifications.append((path, rows, pages(path)))

    monkeypatch.setattr(service, method, race)
    try:
        for number in (1, 2):
            results = service.batch_generate([source], config, on_output=on_output)
            expected = out / f"扫描_{number}.pdf"
            assert pages(target) == ["other user"]
            assert results[0]["success"] and results[0]["output"] == expected
            assert notifications[-1] == (expected, (0,), ["our page"])
    finally:
        service.close(strict=True)
    assert len(notifications) == 2
    assert pages(source) == pages(out / "扫描_1.pdf") == ["our page"]
    assert sorted(p.name for p in out.iterdir()) == ["扫描.pdf", "扫描_1.pdf", "扫描_2.pdf"]


@pytest.mark.parametrize("mode", ["separate", "merge"])
@pytest.mark.parametrize("failure", ["partial", "missing", "truncated"])
def test_incomplete_result_is_not_a_generated_document(
    mode, failure, make_text_pdf, tmp_path, monkeypatch
):
    source = make_text_pdf("original.pdf", ["keep"])
    service = PDFGeneratorService()
    notifications = []

    def fail(inputs, output, *args, **kwargs):
        if failure == "missing":
            return True, ""
        output.write_bytes(b"unfinished")
        if failure == "truncated":
            return True, ""
        return False, "disk full"

    monkeypatch.setattr(service, "generate_pdf" if mode == "separate" else "merge_pdfs", fail)
    try:
        results = service.batch_generate(
            [source],
            {"output_mode": mode, "merge_filename": "out.pdf"},
            on_output=lambda *args: notifications.append(args),
        )
    finally:
        service.close(strict=True)
    assert not results[0]["success"] and results[0]["error"]
    assert not notifications
    assert list(tmp_path.iterdir()) == [source]
    assert pages(source) == ["keep"]


def test_one_commit_failure_keeps_other_outputs_and_can_be_retried(
    tmp_path, monkeypatch, make_text_pdf
):
    monkeypatch.chdir(tmp_path)
    files = [make_text_pdf(f"{name}.pdf", [name]) for name in ("first", "bad", "last")]
    history = JsonHistoryStore()
    service = PDFGeneratorService(history)
    commit = output_file.rename_no_replace
    outputs = []

    def deny_second(staging, target):
        if target.name == "bad_1.pdf":
            raise PermissionError("write denied")
        commit(staging, target)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(output_file, "rename_no_replace", deny_second)
            rows = service.batch_generate(
                files, {}, on_output=lambda path, ids: outputs.append((path.name, ids))
            )
        assert [r["success"] for r in rows] == [True, False, True]
        assert "write denied" in rows[1]["error"]
        assert not (tmp_path / "bad_1.pdf").exists()
        assert outputs == [("first_1.pdf", (0,)), ("last_1.pdf", (2,))]
        data = history.get_records("pdf")[-1]["data"]
        assert (data["success"], data["failed"]) == (2, 1)
        retry = service.batch_generate([rows[1]["source"]], {})
        assert retry[0]["success"]
        assert pages(retry[0]["output"]) == ["bad"]
    finally:
        service.close(strict=True)
    assert pages(tmp_path / "first_1.pdf") == ["first"]
    assert pages(tmp_path / "last_1.pdf") == ["last"]
    assert len(list(tmp_path.glob("*.pdf"))) == 6


def test_cli_distinguishes_duplicate_inputs_failed_sources_and_the_real_file(
    tmp_path, monkeypatch, make_text_pdf
):
    monkeypatch.chdir(tmp_path)
    for name in ("东", "西"):
        (tmp_path / name).mkdir()
    make_text_pdf("东/单据.pdf", ["east"])
    make_text_pdf("西/单据.pdf", ["west"])
    make_text_pdf("东/月报.pdf", ["previous"])
    Path("西/缺页.png").write_bytes(b"broken image")
    args = ["pdf", "东/单据.pdf", "西/缺页.png", "西/单据.pdf", "东/单据.pdf"]
    args.extend(["--output-mode", "merge", "--merge-name", "月报.pdf"])
    runner = CliRunner()
    preview = runner.invoke(app, args)
    actual = Path("东/月报_1.pdf")
    assert preview.exit_code == 0 and str(actual) in preview.output
    assert "重复" in preview.output and not actual.exists()
    assert not JsonHistoryStore().get_records("pdf")

    done = runner.invoke(app, [*args, "--yes"])
    assert done.exit_code == 1 and str(actual) in done.output
    assert str(Path("西/缺页.png")) in done.output and "缺页_1.pdf" not in done.output
    assert "无法识别图片" in done.output and "重新扫描" in done.output
    assert pages(actual) == ["east", "west", "east"]
    assert pages(Path("东/月报.pdf")) == ["previous"]
    assert sorted(p.name for p in Path("东").iterdir()) == ["单据.pdf", "月报.pdf", "月报_1.pdf"]


def test_separate_preview_accounts_for_names_in_this_batch(tmp_path, monkeypatch, make_text_pdf):
    monkeypatch.chdir(tmp_path)
    make_text_pdf("账单.pdf", ["current"])
    make_text_pdf("账单_1.pdf", ["previous"])
    args = ["pdf", "账单.pdf", "./账单.pdf"]
    runner = CliRunner()
    preview = runner.invoke(app, args)
    assert "账单_2.pdf" in preview.output and "账单_3.pdf" in preview.output
    assert "重复" in preview.output and len(list(tmp_path.iterdir())) == 2
    done = runner.invoke(app, [*args, "--yes"])
    assert done.exit_code == 0
    assert pages(tmp_path / "账单_2.pdf") == pages(tmp_path / "账单_3.pdf") == ["current"]
    assert pages(tmp_path / "账单_1.pdf") == ["previous"]


@pytest.mark.parametrize("mode", ["separate", "merge"])
def test_existing_number_and_new_collision_still_share_one_sequence(
    mode, make_text_pdf, tmp_path, monkeypatch
):
    source = make_text_pdf("票.pdf", ["source"])
    config = {"output_mode": mode, "merge_filename": source.name}
    service = PDFGeneratorService()
    convert = service.generate_pdf

    def another_batch(path, destination, options):
        make_text_pdf("票_1.pdf", ["other"])
        return convert(path, destination, options)

    monkeypatch.setattr(service, "generate_pdf", another_batch)
    try:
        result = service.batch_generate([source], config)
    finally:
        service.close(strict=True)
    assert result[0]["output"] == tmp_path / "票_2.pdf"
    assert [pages(tmp_path / name) for name in ("票.pdf", "票_1.pdf", "票_2.pdf")] == [
        ["source"],
        ["other"],
        ["source"],
    ]


def test_merge_excludes_a_missing_intermediate_from_counts_and_callback(
    make_text_pdf, tmp_path, monkeypatch
):
    good = make_text_pdf("first.pdf", ["first"])
    missing = tmp_path / "broken.docx"
    service = PDFGeneratorService()
    convert = service.generate_pdf
    ready = []

    def convert_one(source, output, config):
        return (True, "") if source == missing else convert(source, output, config)

    monkeypatch.setattr(service, "generate_pdf", convert_one)
    try:
        results = service.batch_generate(
            [missing, good],
            {"output_mode": "merge"},
            on_output=lambda path, rows: ready.append((path, rows)),
        )
    finally:
        service.close(strict=True)
    output = tmp_path / "合并文档.pdf"
    assert ready == [(output, (1,))]
    assert [r["success"] for r in results] == [False, True]
    assert "未生成 PDF" in results[0]["error"]
    assert pages(output) == ["first"]


@pytest.mark.parametrize("mode", ["separate", "merge"])
def test_broken_pdf_between_valid_sources_can_be_replaced_and_retried(
    mode, tmp_path, make_text_pdf
):
    east = make_text_pdf("东.pdf", ["east"])
    west = make_text_pdf("西.pdf", ["west"])
    broken = tmp_path / "漏页.pdf"
    broken.write_bytes(b"%PDF-1.7\ntruncated")
    ready = []
    service = PDFGeneratorService()
    try:
        rows = service.batch_generate(
            [east, broken, west],
            {"output_mode": mode},
            on_output=lambda path, ids: ready.append((ids, path)),
        )
        assert [row["success"] for row in rows] == [True, False, True]
        assert "PDF" in rows[1]["error"] and "打开" in rows[1]["error"]
        assert [(ids, pages(path)) for ids, path in ready] == (
            [((0, 2), ["east", "west"])]
            if mode == "merge"
            else [((0,), ["east"]), ((2,), ["west"])]
        )
        assert not (tmp_path / "漏页_1.pdf").exists()
        assert broken.read_bytes() == b"%PDF-1.7\ntruncated"
        replacement = make_text_pdf("补扫.pdf", ["middle"])
        retry = service.batch_generate([replacement], {})
        assert pages(retry[0]["output"]) == ["middle"]
        assert pages(rows[0]["output"]) == (["east", "west"] if mode == "merge" else ["east"])
    finally:
        service.close(strict=True)


def test_password_protected_pdf_can_be_copied_but_does_not_block_other_pages(
    tmp_path, make_text_pdf
):
    private = tmp_path / "受保护.pdf"
    writer = PdfWriter()
    try:
        writer.add_blank_page(width=240, height=300)
        writer.encrypt("example")
        writer.write(private)
    finally:
        writer.close()
    public = make_text_pdf("普通.pdf", ["readable"])
    service = PDFGeneratorService()
    try:
        copy = service.batch_generate([private], {})[0]
        assert copy["success"] and copy["output"] != private
        with copy["output"].open("rb") as stream:
            assert PdfReader(stream).is_encrypted
        rows = service.batch_generate([private, public], {"output_mode": "merge"})
        assert not rows[0]["success"] and "密码" in rows[0]["error"]
        assert rows[1]["success"] and pages(rows[1]["output"]) == ["readable"]
    finally:
        service.close(strict=True)


@pytest.mark.parametrize("name, first", [("joined", 0), ("final.data", 1)])
def test_custom_merge_name_keeps_pdf_numbering_when_taken_during_merge(
    name, first, make_text_pdf, tmp_path, monkeypatch
):
    source = make_text_pdf("source.pdf", ["current"])
    request = tmp_path / name
    race = request
    if first:
        request.write_bytes(b"archive")
        race = request.with_name(f"{request.stem}_1.pdf")
    service = PDFGeneratorService()
    merge = service.merge_pdfs

    def during_merge(*args, **kwargs):
        race.write_bytes(b"other")
        return merge(*args, **kwargs)

    monkeypatch.setattr(service, "merge_pdfs", during_merge)
    try:
        row = service.batch_generate([source], {"output_mode": "merge", "merge_filename": name})[0]
    finally:
        service.close(strict=True)
    assert race.read_bytes() == b"other"
    if first:
        assert request.read_bytes() == b"archive"
    assert row["output"] == request.with_name(f"{request.stem}_{first + 1}.pdf")
    assert pages(row["output"]) == ["current"]


@pytest.mark.parametrize("mode, good", [("merge", True), ("merge", False), ("separate", False)])
def test_read_only_original_does_not_prevent_own_temp_cleanup(
    mode, good, tmp_path, make_text_pdf, monkeypatch
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    original = make_text_pdf("已归档.pdf", ["current"])
    if not good:
        original.write_bytes(b"%PDF-1.7\ntruncated")
    original.chmod(stat.S_IREAD)
    expected_mode = original.stat().st_mode
    service = PDFGeneratorService()
    try:
        try:
            row = service.batch_generate([original], {"output_mode": mode})[0]
        finally:
            service.close(strict=True)
        assert row["success"] == good
        assert original.stat().st_mode == expected_mode
        assert set(tmp_path.iterdir()) == ({original, row["output"]} if good else {original})
        if good:
            assert pages(row["output"]) == pages(original) == ["current"]
    finally:
        original.chmod(stat.S_IWRITE | stat.S_IREAD)


def test_cleanup_reports_unknown_files_without_removing_them(tmp_path, make_text_pdf, monkeypatch):
    source = make_text_pdf("doc.pdf", ["source"])
    service = PDFGeneratorService()
    generate = service.generate_pdf
    extra = []

    def add_file(path, output, config):
        keep = output.parent / "other.txt"
        keep.write_text("unrelated", encoding="utf-8")
        extra.append(keep)
        return generate(path, output, config)

    monkeypatch.setattr(service, "generate_pdf", add_file)
    row = service.batch_generate([source], {})[0]
    with pytest.raises(ExceptionGroup, match="资源释放失败"):
        service.close(strict=True)
    assert row["success"] and pages(row["output"]) == ["source"]
    assert extra[0].read_text(encoding="utf-8") == "unrelated"


def test_disappearing_page_during_final_merge_is_not_silently_skipped(
    tmp_path, make_text_pdf, monkeypatch
):
    sources = [make_text_pdf(name + ".pdf", [name]) for name in ("red", "blue")]
    service = PDFGeneratorService()
    original = service.merge_pdfs
    notified = []

    def lose_input(pdfs, *args, **kwargs):
        assert pdfs[0] in service.temp_files
        pdfs[0].unlink()
        return original(pdfs, *args, **kwargs)

    monkeypatch.setattr(service, "merge_pdfs", lose_input)
    try:
        rows = service.batch_generate(
            sources, {"output_mode": "merge"}, on_output=lambda *args: notified.append(args)
        )
    finally:
        service.close(strict=True)
    assert len(rows) == 2 and all(not row["success"] and "丢失" in row["error"] for row in rows)
    assert not notified and set(tmp_path.iterdir()) == set(sources)
    assert [pages(path) for path in sources] == [["red"], ["blue"]]


@pytest.mark.parametrize("kind", ["annotation", "duplex"])
def test_late_bad_pdf_does_not_change_other_pages_or_finish_as_a_success(
    kind, make_text_pdf, tmp_path, monkeypatch
):
    """读页树正常，追加批注或计算双面补白时才暴露的异常。"""
    monkeypatch.chdir(tmp_path)
    first = make_text_pdf("east.pdf", ["east"])
    last = make_text_pdf("west.pdf", ["west"])
    bad = tmp_path / "内容有误.pdf"
    writer = PdfWriter()
    try:
        page = writer.add_blank_page(width=72, height=72)
        if kind == "annotation":
            page[NameObject("/Annots")] = ArrayObject([NullObject()])
        else:
            page[NameObject("/MediaBox")] = ArrayObject([NumberObject(i) for i in (0, 0, 72)])
        writer.write(bad)
    finally:
        writer.close()
    ready = []
    history = JsonHistoryStore()
    service = PDFGeneratorService(history)
    try:
        rows = service.batch_generate(
            [first, bad, last],
            {"output_mode": "merge", "print_mode": "duplex" if kind == "duplex" else "single"},
            on_output=lambda path, ids: ready.append((path, ids)),
        )
    finally:
        service.close(strict=True)
    assert [row["success"] for row in rows] == [True, False, True]
    assert rows[1]["source"] == bad and "PDF" in rows[1]["error"]
    output = rows[0]["output"]
    assert ready == [(output, (0, 2))]
    assert pages(output) == (["east", "", "west", ""] if kind == "duplex" else ["east", "west"])
    data = history.get_records("pdf")[-1]["data"]
    assert (data["success"], data["failed"]) == (2, 1)


def test_image_document_title_does_not_expose_the_staging_name(tmp_path):
    source = tmp_path / "签收记录.png"
    with Image.new("RGB", (160, 210), "red") as image:
        image.save(source)
    service = PDFGeneratorService()
    try:
        row = service.batch_generate([source], {})[0]
    finally:
        service.close(strict=True)
    assert row["success"]
    with row["output"].open("rb") as stream:
        assert PdfReader(stream).metadata.title == source.stem


@pytest.mark.parametrize("empty_index", [0, 1])
def test_empty_intermediate_at_append_time_is_not_counted_as_a_page(
    tmp_path, make_text_pdf, monkeypatch, empty_index
):
    inputs = [make_text_pdf(name + ".pdf", [name]) for name in ("east", "west")]
    service = PDFGeneratorService()
    merge = service.merge_pdfs
    ready = []

    def lose_pages(pdfs, *args, **kwargs):
        assert pdfs[empty_index] in service.temp_files
        empty = PdfWriter()
        try:
            empty.write(pdfs[empty_index])
        finally:
            empty.close()
        return merge(pdfs, *args, **kwargs)

    monkeypatch.setattr(service, "merge_pdfs", lose_pages)
    try:
        rows = service.batch_generate(
            inputs, {"output_mode": "merge"}, on_output=lambda p, ids: ready.append((p, ids))
        )
    finally:
        service.close(strict=True)
    keep = 1 - empty_index
    assert not rows[empty_index]["success"] and "页面" in rows[empty_index]["error"]
    assert rows[keep]["success"] and ready == [(rows[keep]["output"], (keep,))]
    assert pages(rows[keep]["output"]) == [inputs[keep].stem]
    assert [pages(p) for p in inputs] == [["east"], ["west"]]


@pytest.mark.parametrize(
    "mode, options",
    [
        ("separate", {}),
        ("merge", {}),
        ("separate", {"paper_size": "A4"}),
        ("separate", {"pdf_type": "image", "dpi": 72}),
    ],
)
def test_mismatched_page_count_isolated_before_copy_or_conversion(tmp_path, mode, options):
    broken = tmp_path / "漏页.pdf"
    with closing(PdfWriter()) as writer:
        writer.add_blank_page(width=72, height=72)
        writer.add_blank_page(width=72, height=72)
        tree = writer.root_object["/Pages"]
        if options.get("pdf_type") == "image":
            # PDFium 按声明渲染，声明偏少时会无声忽略最后一页。
            tree[NameObject("/Count")] = NumberObject(1)
        else:
            tree["/Kids"][1] = NullObject()
        writer.write(broken)
    good = tmp_path / "可用.pdf"
    with closing(PdfWriter()) as writer:
        writer.add_blank_page(width=144, height=96)
        writer.write(good)
    ready = []
    service = PDFGeneratorService()
    try:
        rows = service.batch_generate(
            [broken, good],
            {"output_mode": mode, **options},
            on_output=lambda path, ids: ready.append((path, ids)),
        )
    finally:
        service.close(strict=True)
    assert [row["success"] for row in rows] == [False, True]
    assert "页" in rows[0]["error"] and rows[0]["source"] == broken
    output = rows[1]["output"]
    assert ready == [(output, (1,))]
    assert set(tmp_path.iterdir()) == {broken, good, output}
    with closing(PdfReader(output)) as reader:
        assert len(reader.pages) == 1


def test_incomplete_incremental_pdf_does_not_silently_revert_to_previous_revision(
    tmp_path, make_text_pdf
):
    original = make_text_pdf("原始.pdf", ["east"])
    current = tmp_path / "追加.pdf"
    with closing(PdfWriter(original, incremental=True)) as writer:
        writer.add_blank_page(width=144, height=96)
        writer.write(current)
    full = current.read_bytes()
    end = full.rindex(b"startxref")
    assert full.index(b"%%EOF") < end
    bad = tmp_path / "传输中断.pdf"
    bad.write_bytes(full[:end])
    # 合法的增量更新可以有多个结束标记，最后附带的空白不改变内容。
    current.write_bytes(full + b" \n\r\t")
    service = PDFGeneratorService()
    try:
        copy = service.batch_generate([bad], {})[0]
        ready = []
        rows = service.batch_generate(
            [original, bad, current],
            {"output_mode": "merge"},
            on_output=lambda path, ids: ready.append((path, ids)),
        )
    finally:
        service.close(strict=True)
    assert not copy["success"] and "重新" in copy["error"]
    assert [row["success"] for row in rows] == [True, False, True]
    assert ready == [(rows[0]["output"], (0, 2))]
    assert pages(rows[0]["output"]) == ["east", "east", ""]
    assert pages(current) == ["east", ""]
    assert set(tmp_path.iterdir()) == {original, current, bad, rows[0]["output"]}
