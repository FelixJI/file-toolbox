"""重复目标只在本批向前找空位，提交和读回均走真实转换。"""

import sys
from contextlib import closing
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook
from pypdf import PdfReader

from file_toolbox.core import output_file
from file_toolbox.core.batch_pdf import PDFGeneratorService
from file_toolbox.core.markdown_convert import MarkdownConvertService


@pytest.mark.parametrize("target", ["pdf", "xlsx", "docx"])
def test_batch_tries_each_occupied_name_once_and_preserves_order(
    target, tmp_path, make_text_pdf, monkeypatch
):
    folder = tmp_path / "交付"
    folder.mkdir()
    old = folder / f"日报.{target}"
    old.write_bytes(b"existing")
    sources = []
    for i in range(4):
        root = tmp_path / f"部门{i}"
        root.mkdir()
        if target == "pdf":
            path = make_text_pdf(f"部门{i}/日报.pdf", [f"line{i}"])
        else:
            path = root / "日报.md"
            path.write_text(f"| code |\n|---|\n| line{i} |\n", encoding="utf-8")
        sources.append(path)

    attempts = []
    commit = output_file.rename_no_replace

    def counted(staging, path):
        attempts.append(path)
        commit(staging, path)

    monkeypatch.setattr(output_file, "rename_no_replace", counted)
    expected = [folder / f"日报_{i + 1}.{target}" for i in range(len(sources))]
    if target == "pdf":
        service = PDFGeneratorService()
        delivered = []
        try:
            rows = service.batch_generate(
                sources,
                {"same_as_source": False, "output_dir": folder},
                on_output=lambda path, indexes: delivered.append((path, indexes)),
            )
        finally:
            service.close(strict=True)
        assert [r["output"] for r in rows if r["success"]] == expected
        assert delivered == [(path, (i,)) for i, path in enumerate(expected)]
    else:
        result = MarkdownConvertService().convert(sources, folder, target)
        assert [item.output for item in result.items] == expected
    assert old.read_bytes() == b"existing"
    for i, path in enumerate(expected):
        if target == "pdf":
            with path.open("rb") as stream:
                assert PdfReader(stream).pages[0].extract_text().strip() == f"line{i}"
        elif target == "docx":
            with ZipFile(path) as document:
                assert f"line{i}" in document.read("word/document.xml").decode()
        else:
            with closing(load_workbook(path)) as book:
                assert book.active["A2"].value == f"line{i}"
    assert len(attempts) <= len(sources) + 1


def test_failed_commit_and_table_skip_leave_the_slot_for_the_next_item(tmp_path, monkeypatch):
    out = tmp_path / "交付"
    entries = ["甲", "无表格", "被拒", "乙", "丙"]
    files = []
    for item in entries:
        path = tmp_path / item / "日报.md"
        path.parent.mkdir()
        text = "只有正文" if item == "无表格" else f"| 客户 |\n|---|\n| {item} |\n"
        path.write_text(text, encoding="utf-8")
        files.append(path)

    raw = output_file.rename_no_replace
    refused = False

    def competition(staging, path):
        nonlocal refused
        if path.name == "日报_1.xlsx" and not refused:
            refused = True
            raise PermissionError("无法提交")
        if path.name == "日报_2.xlsx" and not path.exists():
            path.write_bytes(b"other batch")
        raw(staging, path)

    monkeypatch.setattr(output_file, "rename_no_replace", competition)
    service = MarkdownConvertService()
    rows = service.convert(files, out, "xlsx").items
    assert rows[1].skipped and "无法提交" in rows[2].error
    assert [row.output for row in rows] == [
        out / "日报.xlsx",
        None,
        None,
        out / "日报_1.xlsx",
        out / "日报_3.xlsx",
    ]
    with closing(load_workbook(rows[3].output)) as workbook:
        assert workbook.active["A2"].value == "乙"
    assert (out / "日报_2.xlsx").read_bytes() == b"other batch"
    assert len(list(out.iterdir())) == 4
    # 另起一批时，前次已交付后移走的原名仍然可用。
    (out / "日报.xlsx").rename(tmp_path / "上期.xlsx")
    retry = service.convert([files[2]], out, "xlsx")
    assert retry.items[0].output == out / "日报.xlsx"
    with closing(load_workbook(retry.items[0].output)) as workbook:
        assert workbook.active["A2"].value == "被拒"


def test_preview_and_commit_keep_original_names_and_fill_gaps_per_folder(tmp_path):
    a, b = tmp_path / "甲", tmp_path / "乙"
    a.mkdir()
    (a / "回单.pdf").write_bytes(b"old")
    (a / "回单_2.pdf").write_bytes(b"old2")
    requests = [a / "回单.pdf", a / "回单_1.pdf", b / "回单.pdf", a / "回单.pdf"]
    expected = [a / "回单_1.pdf", a / "回单_1_1.pdf", b / "回单.pdf", a / "回单_3.pdf"]
    preview = output_file.OutputPreview()
    assert [preview.reserve(p) for p in requests] == expected
    assert len(list(a.iterdir())) == 2 and not b.exists()
    numbers = output_file.OutputNumbers()
    actual = [
        output_file.write_numbered_output(p, lambda stream: stream.write(b"new"), numbers=numbers)
        for p in requests
    ]
    assert actual == expected and all(p.read_bytes() == b"new" for p in actual)
    assert (a / "回单.pdf").read_bytes() == b"old"
    assert (a / "回单_2.pdf").read_bytes() == b"old2"


def test_independent_directories_do_not_share_progress_even_with_similar_spelling(tmp_path):
    left, right = (
        tmp_path / name for name in (("İ", "i\u0307") if sys.platform == "win32" else ("甲", "乙"))
    )
    paths = [root / "日报.xlsx" for root in (left, right)]
    for root in (left, right):
        root.mkdir()
    preview = output_file.OutputPreview()
    numbers = output_file.OutputNumbers()
    for i, path in enumerate(paths):
        expected = str(path)
        assert str(preview.reserve(path)) == expected
        actual = output_file.write_numbered_output(
            path, lambda stream, data=bytes([i]): stream.write(data), numbers=numbers
        )
        assert str(actual) == expected
    assert [p.read_bytes() for p in paths] == [b"\x00", b"\x01"]
