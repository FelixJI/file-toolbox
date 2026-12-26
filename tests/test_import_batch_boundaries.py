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


@pytest.mark.parametrize("missing_at", [0, 1])
def test_merge_skips_missing_input_even_if_it_arrives_during_progress(
    tmp_path, make_xlsx, missing_at
):
    from file_toolbox.core.excel_merge import ExcelMergeService

    first = make_xlsx("甲.xlsx", {"月报": [[740]]})
    last = make_xlsx("乙.xlsx", {"月报": [[230]]})
    source = [first, last]
    source.insert(missing_at, tmp_path / "补件.xlsx")
    service = ExcelMergeService()

    def arrived(current, *_):
        if current == missing_at + 1:
            source[missing_at].write_bytes(first.read_bytes())

    result = service.merge(source, tmp_path / "全部.xlsx", progress_callback=arrived)
    assert len(result.failed) == 1 and "补件.xlsx" in result.failed[0].error
    with closing(load_workbook(result.output, read_only=True)) as workbook:
        assert [sheet["A1"].value for sheet in workbook] == [740, 230]
    # 明确开启下一批时，独立补回的同内容文件仍能处理。
    plans, errors = service.plan_sheets(source)
    assert len(plans) == 3 and not errors


@pytest.mark.parametrize("execute", [False, True])
def test_excel_merge_keeps_missing_selection_until_a_new_batch(
    tmp_path, make_xlsx, monkeypatch, execute
):
    from typer.testing import CliRunner

    from file_toolbox.cli import excel_merge_cmd
    from file_toolbox.cli.main import app

    monthly = make_xlsx("月报.xlsx", {"月报": [[740]]})
    missing = tmp_path / "补交.xlsx"
    output = tmp_path / "汇总.xlsx"
    expand = excel_merge_cmd.expand_files

    def reconnect(*args, **kwargs):
        files = expand(*args, **kwargs)
        if not missing.exists():
            missing.write_bytes(monthly.read_bytes())
        return files

    monkeypatch.setattr(excel_merge_cmd, "expand_files", reconnect)
    runner = CliRunner()
    args = ["excel-merge", str(missing), str(monthly), "-o", str(output)]
    result = runner.invoke(app, args + (["--yes"] if execute else []))
    assert result.exit_code == int(execute)
    assert "补交.xlsx" in result.output and "失败" in result.output
    if execute:
        with closing(load_workbook(output, read_only=True)) as book:
            assert book.sheetnames == ["月报-月报"] and book.active["A1"].value == 740
    else:
        assert "合并 1 个工作表" in result.output and not output.exists()

    # 下一次主动选择时，补回的独立同内容原件可再处理，原有结果不参与输入。
    later = runner.invoke(app, args)
    assert later.exit_code == 0 and "合并 2 个工作表" in later.output
    assert "补交.xlsx | 月报" in later.output


@pytest.mark.parametrize("execute", [False, True])
def test_rename_late_file_must_wait_for_a_new_selection(tmp_path, monkeypatch, execute):
    from typer.testing import CliRunner

    from file_toolbox.cli import rename_cmd
    from file_toolbox.cli.main import app

    late = tmp_path / "补交.txt"
    regular = tmp_path / "月报.txt"
    regular.write_bytes(b"740")
    expand = rename_cmd.expand_files

    def reconnect(*args, **kwargs):
        files = expand(*args, **kwargs)
        if not late.exists():
            late.write_bytes(b"230")
        return files

    monkeypatch.setattr(rename_cmd, "expand_files", reconnect)
    runner = CliRunner()
    args = ["rename", str(late), str(regular), "--op", "add_number:start=1,digits=3"]
    with use_data_root_policy(GuiDataRootPolicy(tmp_path / "history")):
        result = runner.invoke(app, args + (["--yes"] if execute else []))
        assert result.exit_code == int(execute)
        assert "就绪 1, 冲突 0, 错误 1" in result.output
        assert "月报[002].txt" in result.output
        assert late.read_bytes() == b"230" and not (tmp_path / "补交[001].txt").exists()
        if execute:
            assert (tmp_path / "月报[002].txt").read_bytes() == b"740"
            history = JsonHistoryStore().get_records("rename")
            assert len(history) == 1 and len(history[0]["data"]["rename_map"]) == 1
        else:
            assert regular.read_bytes() == b"740"
            later = runner.invoke(app, args)
            assert "就绪 2" in later.output and "补交[001].txt" in later.output


@pytest.mark.parametrize("late_first", [False, True])
def test_replacement_does_not_preview_a_file_that_arrived_after_preflight(
    tmp_path, monkeypatch, late_first
):
    from file_toolbox.core.batch_replace import ContentReplaceService

    late = tmp_path / "补交.txt"
    regular = tmp_path / "月报.txt"
    regular.write_bytes(b"740")
    service = ContentReplaceService()
    preview = service._preview_file

    def reconnect(*args, **kwargs):
        if not late.exists():
            late.write_bytes(b"740 740")
        return preview(*args, **kwargs)

    monkeypatch.setattr(service, "_preview_file", reconnect)
    paths = [late, regular] if late_first else [regular, late]
    op = [{"type": "simple_replace", "params": {"find": "740", "replace": "230"}}]
    result = service.preview_replace(paths, op)
    assert result[regular]["match_count"] == 1
    assert result[late]["failed"] and not result[late]["match_count"]
    later = service.preview_replace(paths, op)
    assert later[late]["match_count"] == 2
    assert late.read_bytes() == b"740 740" and regular.read_bytes() == b"740"
