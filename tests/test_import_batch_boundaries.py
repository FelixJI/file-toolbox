"""本批创建的目录或成品不能把原来缺失的输入变成可处理的源文件。"""

from contextlib import closing
from pathlib import Path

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
