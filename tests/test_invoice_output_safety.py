"""用实际目录与工作簿检查发票导出、并发占用和失败后的可用结果。"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from xml.etree import ElementTree

import pytest
from openpyxl import Workbook, load_workbook
from typer.testing import CliRunner

from file_toolbox.cli.main import app
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.operation_errors import OperationResultError
from file_toolbox.core import output_file
from file_toolbox.core.invoice.service import InvoiceService

_SAMPLE = Path(__file__).parent / "fixtures/invoice/sample_einvoice.xml"


def invoice(tmp_path, number):
    source = tmp_path / f"{number}.xml"
    xml = _SAMPLE.read_text(encoding="utf-8")
    source.write_text(xml.replace("99990000000000000001", number), encoding="utf-8")
    return source


def read_pair(xlsx, report):
    with closing(load_workbook(xlsx)) as book:
        number = book["发票汇总"]["A2"].value
        assert book["明细清单"]["A2"].value == number
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["invoices"][0]["invoice_number"] == number
    return number


def test_preview_then_export_protects_source_and_prior_batches(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = invoice(tmp_path, "00123")
    args = ["invoice", str(source), "--format", "both", "-o", str(source)]
    old = tmp_path / "00123.json"
    old.write_text("旧报表", encoding="utf-8")
    runner = CliRunner()
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "00123_1.xlsx" in preview.output and "00123_1.json" in preview.output
    assert not list(tmp_path.glob("*.xlsx"))
    assert not (tmp_path / ".file_toolbox/history/invoice.jsonl").exists()

    # 预览不保留文件名，其他批次可在确认前占用其中一侧。
    rival = tmp_path / "00123_1.xlsx"
    rival.write_text("他人输出", encoding="utf-8")
    for suffix in ("_2", "_3"):
        result = runner.invoke(app, [*args, "--yes"])
        assert result.exit_code == 0, result.output
        paths = [tmp_path / f"00123{suffix}.{ext}" for ext in ("xlsx", "json")]
        assert all(str(p) in result.output for p in paths)
        assert read_pair(*paths) == "00123"
        records = JsonHistoryStore().get_records("invoice")
        assert records[-1]["data"]["outputs"] == [str(p) for p in paths]
    assert ElementTree.parse(source).getroot().tag == "EInvoice"
    assert old.read_text(encoding="utf-8") == "旧报表"
    assert rival.read_text(encoding="utf-8") == "他人输出"
    assert not list(tmp_path.glob(".file-toolbox-*"))


def test_no_valid_invoice_is_not_a_successful_empty_export(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bad = tmp_path / "缺页.xml"
    bad.write_text("<bad>", encoding="utf-8")
    result = CliRunner().invoke(app, ["invoice", str(bad), "--format", "both", "--yes"])
    assert result.exit_code == 1 and bad.name in result.output
    assert not list(tmp_path.glob("发票结果*"))
    assert not (tmp_path / ".file_toolbox/history/invoice.jsonl").exists()


def test_concurrent_pairs_do_not_mix_invoices(tmp_path, monkeypatch):
    service = InvoiceService()
    output = tmp_path / "发票结果.xlsx"
    barrier = Barrier(2, timeout=10)
    save = Workbook.save

    def simultaneous_save(book, stream):
        barrier.wait()
        return save(book, stream)

    monkeypatch.setattr(Workbook, "save", simultaneous_save)
    batches = [service.parse_files([invoice(tmp_path, n)]) for n in ("001", "002")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(service.export, batch, output, "both") for batch in batches]
        pairs = [job.result(timeout=20) for job in jobs]
    assert {pair[0] for pair in pairs} == {output, output.with_stem("发票结果_1")}
    assert all(xlsx.stem == report.stem for xlsx, report in pairs)
    assert [read_pair(*pair) for pair in pairs] == ["001", "002"]


def test_json_commit_collision_reports_completed_excel_only(tmp_path, monkeypatch):
    service = InvoiceService()
    parsed = service.parse_files([invoice(tmp_path, "003")])
    excel = tmp_path / "export.xlsx"
    report = excel.with_suffix(".json")
    commit = output_file.rename_no_replace

    def competing_commit(staging, target):
        if target == report:
            report.write_text("其他批次", encoding="utf-8")
        return commit(staging, target)

    monkeypatch.setattr(output_file, "rename_no_replace", competing_commit)
    with pytest.raises(OperationResultError) as caught:
        service.export(parsed, excel, "both")
    assert caught.value.result == [excel] and str(report) in str(caught.value)
    assert "单独导出 JSON" in str(caught.value)
    assert report.read_text(encoding="utf-8") == "其他批次"
    with closing(load_workbook(excel)) as book:
        assert book.active["A2"].value == "003"
    assert not list(tmp_path.glob(".file-toolbox-*"))


def test_incomplete_excel_is_not_published(tmp_path, monkeypatch):
    service = InvoiceService()
    source = invoice(tmp_path, "004")
    parsed = service.parse_files([source])
    target = tmp_path / "out.xlsx"
    target.write_bytes(b"previous")

    def fail_save(book, stream):
        if isinstance(stream, Path):
            stream.write_bytes(b"partial")
        else:
            stream.write(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(Workbook, "save", fail_save)
    with pytest.raises(OperationResultError, match="disk full") as caught:
        service.export(parsed, target)
    assert caught.value.result == []
    assert set(tmp_path.iterdir()) == {source, target}
    assert target.read_bytes() == b"previous"


def test_retry_while_json_directory_still_blocks_the_requested_report(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = invoice(tmp_path, "005")
    (tmp_path / "out.json").mkdir()
    args = ["invoice", str(source), "--format", "both", "-o", "out.xlsx"]
    runner = CliRunner()
    first = runner.invoke(app, [*args, "--yes"])
    assert first.exit_code == 1
    preview = runner.invoke(app, args)
    assert "out_1.xlsx" in preview.output and "out.json" in preview.output
    second = runner.invoke(app, [*args, "--yes"])
    assert second.exit_code == 1
    assert "out_1.xlsx" in second.output and "导出失败" in second.output
    assert (tmp_path / "out.json").is_dir()
    assert not (tmp_path / "out_1.json").exists()
    assert not (tmp_path / ".file_toolbox/history/invoice.jsonl").exists()


def test_public_service_uses_format_suffix_for_source_paths(tmp_path):
    service = InvoiceService()
    first = invoice(tmp_path, "101")
    second = invoice(tmp_path, "102")
    inputs = service.parse_files([first, second])
    excel, report = service.export(inputs, first, fmt="both", json_path=second)
    assert (excel, report) == (first.with_suffix(".xlsx"), second.with_suffix(".json"))
    assert read_pair(excel, report) == "101"
    assert sorted(tmp_path.glob("*.xml")) == [first, second]
    assert len(service.parse_files([first, second]).invoices) == 2


def test_interrupted_invoice_write_cleans_staging_and_propagates(tmp_path, monkeypatch):
    service = InvoiceService()
    source = invoice(tmp_path, "006")
    parsed = service.parse_files([source])

    def interrupt(book, stream):
        stream.write(b"partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(Workbook, "save", interrupt)
    with pytest.raises(KeyboardInterrupt):
        service.export(parsed, tmp_path / "old.xlsx")
    assert list(tmp_path.iterdir()) == [source]


def test_interrupt_at_second_output_reports_excel_and_keeps_interrupt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = invoice(tmp_path, "007")
    commit = output_file.rename_no_replace

    def interrupt_json(staging, target):
        if target.suffix == ".json":
            raise KeyboardInterrupt
        return commit(staging, target)

    monkeypatch.setattr(output_file, "rename_no_replace", interrupt_json)
    cmd = ["invoice", str(source), "--format", "both", "-o", "a.xlsx", "--yes"]
    result = CliRunner().invoke(app, cmd)
    assert result.exit_code != 0 and "a.xlsx" in result.output
    assert not (tmp_path / "a.json").exists()
    assert not list(tmp_path.glob(".file-toolbox-*"))
    with closing(load_workbook(tmp_path / "a.xlsx")) as book:
        assert book.active["A2"].value == "007"
    assert not (tmp_path / ".file_toolbox/history/invoice.jsonl").exists()


@pytest.mark.parametrize(
    ("fmt", "output_args", "blocked", "generated", "exit_code"),
    [
        ("json", [], "发票结果.xlsx", "发票结果.json", 0),
        ("excel", ["-o", "out.json"], "out.json", "out.xlsx", 0),
        ("both", ["-o", "out.json"], "out.json", "out.xlsx", 1),
    ],
)
def test_export_checks_the_selected_format_when_a_directory_exists(
    tmp_path, monkeypatch, fmt, output_args, blocked, generated, exit_code
):
    monkeypatch.chdir(tmp_path)
    source = invoice(tmp_path, "008")
    (tmp_path / blocked).mkdir()
    args = ["invoice", str(source), "--format", fmt, *output_args]
    runner = CliRunner()
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0 and generated in preview.output
    assert not (tmp_path / generated).exists()

    result = runner.invoke(app, [*args, "--yes"])
    assert result.exit_code == exit_code and generated in result.output
    assert (tmp_path / blocked).is_dir()
    if fmt == "json":
        data = json.loads((tmp_path / generated).read_text(encoding="utf-8"))
        assert data["invoices"][0]["invoice_number"] == "008"
    else:
        with closing(load_workbook(tmp_path / generated)) as book:
            assert book.active["A2"].value == "008"
    if fmt == "both":
        assert blocked in preview.output and "单独导出 JSON" in result.output


def test_history_interrupt_reports_both_numbered_outputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = invoice(tmp_path, "009")
    previous = tmp_path / "out.xlsx"
    previous.write_text("上期", encoding="utf-8")

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(JsonHistoryStore, "add_record", interrupt)
    args = ["invoice", str(source), "--format", "both", "-o", "out.xlsx", "--yes"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 130
    assert "out_1.xlsx" in result.output and "out_1.json" in result.output
    assert read_pair(tmp_path / "out_1.xlsx", tmp_path / "out_1.json") == "009"
    assert previous.read_text(encoding="utf-8") == "上期"


def test_invalid_explicit_report_does_not_blame_unused_excel_path(tmp_path):
    service = InvoiceService()
    parsed = service.parse_files([invoice(tmp_path, "010")])
    report = tmp_path / "reports"
    report.mkdir()
    unused = tmp_path / "unused.xlsx"
    with pytest.raises(OperationResultError) as caught:
        service.export(parsed, unused, fmt="json", json_path=report)
    assert str(report) in str(caught.value) and str(unused) not in str(caught.value)
    assert caught.value.result == [] and not unused.exists()
