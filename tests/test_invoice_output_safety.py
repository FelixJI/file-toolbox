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
