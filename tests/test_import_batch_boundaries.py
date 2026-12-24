"""本批创建的目录或成品不能把原来缺失的输入变成可处理的源文件。"""

from contextlib import closing
from pathlib import Path

import pytest
from openpyxl import load_workbook
from reportlab.pdfgen.canvas import Canvas

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy
from file_toolbox.core.markdown_convert import MarkdownConvertService
from file_toolbox.core.pdf_sort import PdfSortService, SortOptions


def test_history_does_not_activate_missing_reference_before_first_read(tmp_path):
    root = tmp_path / "新用户"
    with use_data_root_policy(GuiDataRootPolicy(root)):
        store = JsonHistoryStore()
        assert not root.exists()
    store.add_record("excel_merge", {"file_count": 1})
    assert (root / ".file_toolbox/history/excel_merge.jsonl").is_file()


def test_markdown_creation_of_output_directory_does_not_repeat_input(tmp_path, monkeypatch):
    source = tmp_path / "甲.md"
    source.write_text("|编号|金额|\n|---|---|\n|0002|740|\n", encoding="utf-8")
    out = tmp_path / "首次交付"
    missing = out / ".." / source.name
    original_stat, original_read = Path.stat, Path.read_text

    # Windows 会直接折叠不存在的中间目录。模拟 POSIX 的查找规则。
    def check(path):
        if path == missing and not out.exists():
            raise FileNotFoundError(missing)

    def stat(path, *args, **kwargs):
        check(path)
        return original_stat(path, *args, **kwargs)

    def read(path, *args, **kwargs):
        check(path)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(Path, "read_text", read)
    result = MarkdownConvertService().convert([source, missing], out, target="xlsx")
    assert list(out.iterdir()) == [out / "甲.xlsx"]
    assert result.items[1].error and result.items[1].source == missing
    assert not result.items[1].skipped and result.items[1].output is None
    with closing(load_workbook(out / "甲.xlsx", read_only=True)) as workbook:
        assert ("0002", "740") in list(workbook.active.values)


def test_sort_does_not_take_its_own_new_output_as_a_second_original(tmp_path):
    source = tmp_path / "甲.pdf"
    doc = Canvas(str(source))
    for n in (7, 2):
        doc.drawString(70, 650, f"No: {n}")
        doc.showPage()
    doc.save()
    history = JsonHistoryStore(tmp_path / "history")
    out = tmp_path / "交付"
    missing = out / "甲_排序.pdf"
    svc = PdfSortService(history)
    options = SortOptions(pattern=r"No: (\d+)")
    plans, failed = svc.plan_pages([source, missing], options)
    assert len(plans) == len(failed) == 1 and not out.exists()
    result = svc.sort([source, missing], options, output=out)
    assert [r.output for r in result.sorted_files] == [missing]
    assert len(result.failed) == 1 and result.failed[0].file == missing.name
    (record,) = history.get_records("pdf_sort")
    assert record["data"]["page_count"] == 2
    assert record["data"]["outputs"] == [str(missing)]
    assert list(out.iterdir()) == [missing]


@pytest.mark.parametrize("kind", ["pdf", "md"])
def test_preflight_cancellation_before_first_file_keeps_outputs_empty(
    tmp_path, monkeypatch, make_text_pdf, kind
):
    if kind == "pdf":
        source = make_text_pdf("待排序.pdf", ["No: 7", "No: 2"])
    else:
        source = tmp_path / "待转换.md"
        source.write_text("|金额|\n|---|\n|740|\n", encoding="utf-8")
    stat = Path.stat
    other = source.with_name(f"补件{source.suffix}")
    other.write_bytes(source.read_bytes())
    cancelled = False
    progress = []
    out = tmp_path / "交付"

    def check(path, *args, **kwargs):
        nonlocal cancelled
        value = stat(path, *args, **kwargs)
        if path == other:
            cancelled = True
        return value

    history = JsonHistoryStore(tmp_path / "history")
    with monkeypatch.context() as probe:
        probe.setattr(Path, "stat", check)
        kwargs = {
            "cancel_check": lambda: cancelled,
            "progress_callback": lambda *a: progress.append(a),
        }
        if kind == "pdf":
            result = PdfSortService(history).sort(
                [source, other], SortOptions(pattern=r"No: (\d+)"), output=out, **kwargs
            )
        else:
            result = MarkdownConvertService(history).convert(
                [source, other], out, target="xlsx", **kwargs
            )
    assert cancelled and result.cancelled and not progress
    assert not out.exists() and not history.get_records("pdf_sort")
    assert not history.get_records("markdown_convert")


def test_merge_skips_missing_input_even_if_it_arrives_after_first_file(tmp_path, make_xlsx):
    from file_toolbox.core.excel_merge import ExcelMergeService

    first = make_xlsx("甲.xlsx", {"月报": [[740]]})
    last = make_xlsx("乙.xlsx", {"月报": [[230]]})
    source = [first, tmp_path / "补件.xlsx", last]
    service = ExcelMergeService()

    def arrived(current, *_):
        if current == 2:
            source[1].write_bytes(first.read_bytes())

    result = service.merge(source, tmp_path / "全部.xlsx", progress_callback=arrived)
    assert len(result.failed) == 1 and "补件.xlsx" in result.failed[0].error
    with closing(load_workbook(result.output, read_only=True)) as workbook:
        assert [sheet["A1"].value for sheet in workbook] == [740, 230]
    # 明确开启下一批时，独立补回的同内容文件仍能处理。
    plans, errors = service.plan_sheets(source)
    assert len(plans) == 3 and not errors
