"""发票去重待核对反例:同号异额、空号、同额异方不得静默选票或移除。

对照组:真正转发件,以及数值相等、精度写法不同的金额,仍按原优先级去重。
"""

import json
from contextlib import closing
from pathlib import Path

import pytest
from openpyxl import load_workbook
from typer.testing import CliRunner

from file_toolbox.cli.main import app
from file_toolbox.core.invoice.dedupe import DEDUPE, MARK, dedupe_invoices
from file_toolbox.core.invoice.exporters.excel_exporter import export_excel
from file_toolbox.core.invoice.exporters.json_exporter import export_json
from file_toolbox.core.invoice.service import InvoiceService
from file_toolbox.core.invoice.types import Invoice

NUMBER = "99990000000000000001"
SOURCES = ["甲.xml", "甲-转发.xml", "乙.xml"]


def _xml(
    path: Path,
    number: str = NUMBER,
    *,
    total: str = "1130.00",
    without: str = "1000.00",
    tax: str = "130.00",
    seller: str = "91SELLERTAXID00000X",
    buyer: str = "91BUYERTAXID00000Y",
    date: str = "2026-05-19",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><EInvoice>'
        "<Header><InherentLabel><GeneralOrSpecialVAT><LabelName>增值税专用发票</LabelName>"
        "</GeneralOrSpecialVAT></InherentLabel></Header><EInvoiceData>"
        f"<SellerInformation><SellerName>测试销售方有限公司</SellerName>"
        f"<SellerIdNum>{seller}</SellerIdNum></SellerInformation>"
        f"<BuyerInformation><BuyerName>测试购买方有限公司</BuyerName>"
        f"<BuyerIdNum>{buyer}</BuyerIdNum></BuyerInformation><BasicInformation>"
        f"<TotalAmWithoutTax>{without}</TotalAmWithoutTax><TotalTaxAm>{tax}</TotalTaxAm>"
        f"<TotalTax-includedAmount>{total}</TotalTax-includedAmount>"
        "<TotalTax-includedAmountInChinese>壹仟壹佰叁拾圆整</TotalTax-includedAmountInChinese>"
        "<Drawer>测试开票人</Drawer></BasicInformation></EInvoiceData>"
        f"<TaxSupervisionInfo><InvoiceNumber>{number}</InvoiceNumber>"
        f"<IssueTime>{date}</IssueTime></TaxSupervisionInfo></EInvoice>",
        encoding="utf-8",
    )
    return path


def _batch(
    folder: Path,
    *,
    number: str = NUMBER,
    totals: tuple[str, str, str] = ("1130.00", "1130.00", "2260.00"),
    **fields: str,
) -> list[Path]:
    return [
        _xml(folder / name, number, total=total, **fields)
        for name, total in zip(SOURCES, totals, strict=True)
    ]


def _inv(number: str, method: str = "xml", source: str = "a.xml", **changes: str) -> Invoice:
    base = {
        "invoice_number": number,
        "invoice_type": "",
        "issue_date": "2026-05-19",
        "seller_name": "",
        "seller_tax_id": "91SELLERTAXID00000X",
        "seller_addr": "",
        "seller_tel": "",
        "seller_bank": "",
        "seller_account": "",
        "buyer_name": "",
        "buyer_tax_id": "91BUYERTAXID00000Y",
        "buyer_addr": "",
        "buyer_tel": "",
        "buyer_bank": "",
        "buyer_account": "",
        "amount_without_tax": "1000.00",
        "tax_amount": "130.00",
        "amount_with_tax": "1130.00",
        "amount_chinese": "",
        "drawer": "",
        "remark": "",
        "source_file": source,
        "parse_method": method,
    }
    return Invoice(**{**base, **changes})


# ---------------------------------------------------------------------------
# dedupe:同号冲突与空号 → 整组待核对
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reverse", [False, True])
def test_same_number_different_amount_moves_whole_group_to_pending(tmp_path, reverse):
    """甲、甲转发件 1130.00,乙 2260.00:调序前后都不得只留其一。"""
    files = _batch(tmp_path)
    if reverse:
        files.reverse()
    result = InvoiceService().parse_files(files, dedupe_strategy=DEDUPE)
    assert result.invoices == [] and result.duplicates == []
    assert sorted(i.source_file for i in result.pending) == sorted(SOURCES)
    assert [i.source_file for i in result.pending] == [f.name for f in files]  # 保持输入顺序
    for inv in result.pending:
        assert inv.invoice_number == NUMBER and inv.is_duplicate is False
        assert "价税合计" in inv.review_reason
        assert "甲.xml=1130.00" in inv.review_reason and "乙.xml=2260.00" in inv.review_reason


def test_same_amount_different_party_is_not_a_forward(tmp_path):
    a = _xml(tmp_path / "a.xml", seller="91SELLERTAXID00000X")
    b = _xml(tmp_path / "b.xml", seller="91SELLERTAXID00000Y")
    result = InvoiceService().parse_files([a, b], dedupe_strategy=DEDUPE)
    assert result.invoices == [] and result.duplicates == []
    assert [i.source_file for i in result.pending] == ["a.xml", "b.xml"]
    assert "销售方税号" in result.pending[0].review_reason


@pytest.mark.parametrize("strategy", [DEDUPE, MARK])
def test_blank_numbers_are_never_merged_or_dropped(tmp_path, strategy):
    """旧实现把空号折叠成一组并去重;现在每张都待核对。"""
    files = _batch(tmp_path, number="", totals=("1130.00", "2260.00", "2260.00"))
    result = InvoiceService().parse_files(files, dedupe_strategy=strategy)
    assert [i.source_file for i in result.pending] == SOURCES
    assert result.duplicates == []
    assert all(i.review_reason == "缺少发票号码，无法核对是否重复" for i in result.pending)
    assert all(not i.is_duplicate for i in result.pending)
    # mark 保留全部;dedupe 不混入可用汇总
    assert len(result.invoices) == (3 if strategy == MARK else 0)


def test_conflict_between_later_invoices_is_detected():
    """首票缺税号、后两张税号不同:不能只与第一张比较。"""
    group = [
        _inv("1", "pdf", "p.pdf", seller_tax_id=""),
        _inv("1", "xml", "x.xml"),
        _inv("1", "ofd", "o.ofd", seller_tax_id="91B"),
    ]
    kept, dups = dedupe_invoices(group, DEDUPE)
    assert dups == [] and len(kept) == 3
    assert all("销售方税号" in i.review_reason for i in kept)


def test_two_of_three_identical_still_waits_for_review():
    """三份中两份相同、一份不同:不自动选票。"""
    group = [
        _inv("1", source="a.xml", amount_with_tax="1130.00"),
        _inv("1", source="b.xml", amount_with_tax="2260.00"),
        _inv("1", source="c.xml", amount_with_tax="1130.00"),
    ]
    kept, dups = dedupe_invoices(group, DEDUPE)
    assert dups == [] and len(kept) == 3
    assert all("2260.00" in i.review_reason for i in kept)


@pytest.mark.parametrize("strategy", [DEDUPE, MARK])
def test_public_two_tuple_never_drops_invoices(strategy):
    """直接调用旧二元接口:待核对整组留在保留列表,不静默丢票。"""
    invoices = [
        _inv("", "pdf", "p.pdf"),
        _inv("", "pdf", "q.pdf"),
        _inv("2", "xml", "a.xml"),
        _inv("2", "xml", "b.xml", amount_with_tax="9.00"),
        _inv("3", "xml", "c.xml"),
        _inv("3", "ofd", "c.ofd"),
    ]
    kept, dups = dedupe_invoices(invoices, strategy)
    assert len(kept) + len(dups) == len(invoices)
    assert {id(i) for i in kept + dups} == {id(i) for i in invoices}


# ---------------------------------------------------------------------------
# dedupe:对照组 —— 真正转发件与等值写法
# ---------------------------------------------------------------------------


def test_true_forward_keeps_priority_and_first_on_tie(tmp_path):
    files = _batch(tmp_path, totals=("1130.00", "1130.00", "1130.00"))
    result = InvoiceService().parse_files(files, dedupe_strategy=DEDUPE)
    assert [i.source_file for i in result.invoices] == ["甲.xml"]
    assert [d.source_file for d in result.duplicates] == ["甲-转发.xml", "乙.xml"]
    assert result.pending == []


def test_priority_xml_over_ofd_over_pdf_for_true_forwards():
    group = [_inv("1", "pdf", "p.pdf"), _inv("1", "ofd", "o.ofd"), _inv("1", "xml", "x.xml")]
    kept, dups = dedupe_invoices(group, DEDUPE)
    assert [i.parse_method for i in kept] == ["xml"] and len(dups) == 2


def test_equal_decimals_and_leading_zeros_are_not_conflicts(tmp_path):
    files = _batch(tmp_path, number="00123", totals=("1130.0", "1130.00", "1130.00"))
    result = InvoiceService().parse_files(files, dedupe_strategy=DEDUPE)
    assert [i.invoice_number for i in result.invoices] == ["00123"]
    assert len(result.duplicates) == 2 and result.pending == []


def test_missing_field_in_one_source_is_not_a_conflict():
    """PDF 弱解析未取到税号,不能据此推定与 XML 矛盾。"""
    pdf = _inv("1", "pdf", "p.pdf", seller_tax_id="", buyer_tax_id="")
    xml = _inv("1", "xml", "x.xml")
    kept, dups = dedupe_invoices([pdf, xml], DEDUPE)
    assert [i.parse_method for i in kept] == ["xml"] and dups == [pdf]
    assert kept[0].review_reason == ""


def test_date_written_differently_across_formats_is_still_a_forward():
    """OFD 带时分秒、PDF 已归一、XML 原文:同一天的真正转发件不能被误判。"""
    group = [
        _inv("1", "ofd", "o.ofd", issue_date="2026-05-19 10:00:00"),
        _inv("1", "pdf", "p.pdf", issue_date="2026-05-19"),
        _inv("1", "xml", "x.xml", issue_date="2026年05月19日"),
    ]
    kept, dups = dedupe_invoices(group, DEDUPE)
    assert [i.parse_method for i in kept] == ["xml"] and len(dups) == 2
    assert kept[0].review_reason == ""


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("20250519 10:08:01", "20260519 10:08:02", False),
        ("20260519 10:08:01", "2026年5月19日", True),
        ("2026-05-19T14:00:00+08:00", "2026/5/19", True),
        ("2026-05-19至6月", "2026-05-19至7月", False),
        ("20260229", "2026-02-29", False),
    ],
)
def test_only_complete_calendar_dates_ignore_issue_time(tmp_path, first, second, same):
    files = [_xml(tmp_path / "甲.xml", date=first), _xml(tmp_path / "乙.xml", date=second)]
    for strategy in (DEDUPE, MARK):
        result = InvoiceService().parse_files(files, strategy)
        assert not result.failed
        if same:
            assert not result.pending
            assert len(result.duplicates) + sum(i.is_duplicate for i in result.invoices) == 1
        else:
            assert [i.issue_date for i in result.pending] == [first, second]
            assert not result.duplicates and not any(i.is_duplicate for i in result.pending)
            assert all("开票日期不一致" in i.review_reason for i in result.pending)


def test_different_issue_dates_wait_for_review():
    group = [
        _inv("1", "xml", "x.xml", issue_date="2026-05-19"),
        _inv("1", "ofd", issue_date="2026-05-20"),
    ]
    kept, dups = dedupe_invoices(group, DEDUPE)
    assert dups == [] and len(kept) == 2
    assert "开票日期不一致" in kept[0].review_reason


def test_mark_keeps_all_and_only_flags_clear_duplicates():
    conflict = [_inv("2", "xml", "a.xml"), _inv("2", "xml", "b.xml", amount_with_tax="2260.00")]
    clear = [_inv("1", "xml", "c.xml"), _inv("1", "ofd", "c.ofd")]
    kept, dups = dedupe_invoices([*conflict, *clear], MARK)
    assert dups == [] and len(kept) == 4
    assert [i.is_duplicate for i in kept] == [False, False, False, True]
    assert all(i.review_reason for i in kept[:2]) and not any(i.review_reason for i in kept[2:])


# ---------------------------------------------------------------------------
# service:来源同名区分
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("number", ["&#x200B;", "---"])
def test_number_placeholder_is_not_a_duplicate_key(tmp_path, number):
    files = [_xml(tmp_path / name, number) for name in SOURCES[:2]]
    for strategy in (DEDUPE, MARK):
        result = InvoiceService().parse_files(files, strategy)
        assert [inv.source_file for inv in result.pending] == SOURCES[:2]
        assert not result.duplicates and not result.failed
        assert not any(inv.is_duplicate for inv in result.pending)
        assert result.invoices == (result.pending if strategy == MARK else [])


@pytest.mark.parametrize("roots", [("X:/", "Y:/"), ("//甲/报销/", "//乙/报销/")])
def test_source_labels_identify_roots_without_input_order_or_parent_names(monkeypatch, roots):
    from pathlib import PureWindowsPath

    from file_toolbox.core.invoice import service

    monkeypatch.setattr(service, "Path", PureWindowsPath)
    files = [PureWindowsPath(root, "财务", "一处", "原票.xml") for root in roots]
    expected = {p: f"[{root}] 原票.xml" for p, root in zip(files, roots, strict=True)}
    assert service._source_labels(files) == service._source_labels(files[::-1]) == expected


def test_same_named_sources_are_distinguished_without_absolute_paths(tmp_path):
    a = _xml(tmp_path / "报销" / "甲.xml", total="1130.00")
    b = _xml(tmp_path / "转发" / "甲.xml", total="2260.00")
    result = InvoiceService().parse_files([a, b], dedupe_strategy=DEDUPE)
    assert [i.source_file for i in result.pending] == ["报销/甲.xml", "转发/甲.xml"]
    reason = result.pending[0].review_reason
    assert "报销/甲.xml=1130.00" in reason and "转发/甲.xml=2260.00" in reason
    assert str(tmp_path) not in reason
    assert a.name == b.name == "甲.xml"  # 原件未改名


def test_unique_names_keep_bare_file_names(tmp_path):
    files = _batch(tmp_path)
    result = InvoiceService().parse_files(files, dedupe_strategy=DEDUPE)
    assert [i.source_file for i in result.pending] == SOURCES


def test_keep_all_leaves_conflicting_invoices_untouched(tmp_path):
    files = _batch(tmp_path)
    result = InvoiceService().parse_files(files)
    assert len(result.invoices) == 3 and result.pending == [] and result.duplicates == []
    assert all(i.review_reason == "" and not i.is_duplicate for i in result.invoices)


# ---------------------------------------------------------------------------
# exporters:待核对页/列表仅在异常时出现,文本不被当作公式
# ---------------------------------------------------------------------------


def test_excel_pending_sheet_is_text_and_only_present_when_needed(tmp_path):
    conflict = [
        _inv("=1+1", "xml", "#N/A.xml", review_reason="价税合计不一致"),
        _inv("=1+1", "xml", "乙.xml", amount_with_tax="2260.00", review_reason="价税合计不一致"),
    ]
    plain = tmp_path / "plain.xlsx"
    export_excel([_inv("1")], plain)
    with closing(load_workbook(plain)) as book:
        assert book.sheetnames == ["发票汇总", "明细清单"]

    marked = export_excel([_inv("9")], tmp_path / "pending.xlsx", pending=conflict)
    with closing(load_workbook(marked)) as book:
        assert book.sheetnames == ["发票汇总", "明细清单", "待核对"]
        rows = list(book["待核对"].values)
        assert rows[0][3] == "待核对原因"
        assert [row[1] for row in rows[1:]] == ["#N/A.xml", "乙.xml"]
        for column, expected in (
            ("A", "=1+1"),
            ("B", "#N/A.xml"),
            ("D", conflict[0].review_reason),
        ):
            cell = book["待核对"][f"{column}2"]
            assert (cell.value, cell.data_type) == (expected, "s")
        assert [row[-1] for row in rows[1:]] == ["1130.00", "2260.00"]


def test_json_pending_list_only_present_when_needed(tmp_path):
    plain = tmp_path / "plain.json"
    export_json([_inv("1")], plain)
    assert "pending" not in json.loads(plain.read_text(encoding="utf-8"))

    conflict = [
        _inv("", "pdf", "p.pdf", review_reason="缺少发票号码，无法核对是否重复"),
        _inv("", "pdf", "q.pdf", review_reason="缺少发票号码，无法核对是否重复"),
    ]
    export_json([_inv("1")], tmp_path / "pending.json", DEDUPE, pending=conflict)
    data = json.loads((tmp_path / "pending.json").read_text(encoding="utf-8"))
    assert [p["source_file"] for p in data["pending"]] == ["p.pdf", "q.pdf"]
    assert all(p["review_reason"] and p["amount_with_tax"] == "1130.00" for p in data["pending"])
    assert [i["invoice_number"] for i in data["invoices"]] == ["1"]


# ---------------------------------------------------------------------------
# CLI:预览、确认与退出码
# ---------------------------------------------------------------------------


def _args(files: list[Path]) -> list[str]:
    return [
        "invoice",
        *map(str, files),
        "--format",
        "both",
        "--dedupe",
        "dedupe",
        "-o",
        "汇总.xlsx",
    ]


def test_cli_conflicting_batch_reports_pending_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    files = _batch(tmp_path)
    args = _args(files)
    preview = CliRunner().invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "待核对 3" in preview.output and "可导出 0" in preview.output
    assert "甲-转发.xml" in preview.output and "价税合计" in preview.output
    assert not list(tmp_path.glob("汇总*"))

    done = CliRunner().invoke(app, [*args, "--yes"])
    assert done.exit_code == 1, done.output
    assert "未全部完成" in done.output and "待核对 3" in done.output
    assert not list(tmp_path.glob("汇总*"))  # 仅剩待核对:不新建空汇总
    assert not (tmp_path / ".file_toolbox/history/invoice.jsonl").exists()
    assert all(f.exists() for f in files)


def test_cli_mixed_batch_exports_others_and_locates_pending(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    files = _batch(tmp_path)
    good = _xml(
        tmp_path / "丙.xml", "99990000000000000002", total="99.00", without="87.61", tax="11.39"
    )
    result = CliRunner().invoke(app, [*_args([*files, good]), "--yes"])
    assert result.exit_code == 1, result.output
    assert "可导出 1" in result.output and "待核对 3" in result.output
    assert "未全部完成" in result.output

    with closing(load_workbook(tmp_path / "汇总.xlsx")) as book:
        assert book.sheetnames == ["发票汇总", "明细清单", "待核对"]
        summary = list(book["发票汇总"].values)
        assert [row[0] for row in summary[1:]] == ["99990000000000000002"]
        pending = list(book["待核对"].values)
        assert pending[0][:4] == ("发票号码", "来源文件", "解析方式", "待核对原因")
        assert [row[1] for row in pending[1:]] == SOURCES
        assert all(row[0] == NUMBER and "价税合计" in row[3] for row in pending[1:])
        assert [row[-1] for row in pending[1:]] == ["1130.00", "1130.00", "2260.00"]
    data = json.loads((tmp_path / "汇总.json").read_text(encoding="utf-8"))
    assert [i["invoice_number"] for i in data["invoices"]] == ["99990000000000000002"]
    assert [(p["source_file"], p["amount_with_tax"]) for p in data["pending"]] == [
        ("甲.xml", "1130.00"),
        ("甲-转发.xml", "1130.00"),
        ("乙.xml", "2260.00"),
    ]
    assert all(p["review_reason"] for p in data["pending"])
    assert data["failed"] == []


def test_cli_resolved_group_exports_normally_and_keeps_previous_outputs(tmp_path, monkeypatch):
    """修正后仅补做异常组:新结果沿用原结构,旧结果与原件不被改动。"""
    monkeypatch.chdir(tmp_path)
    files = _batch(tmp_path)
    good = _xml(tmp_path / "丙.xml", "99990000000000000002")
    assert CliRunner().invoke(app, [*_args([*files, good]), "--yes"]).exit_code == 1
    xlsx_before, report_before = tmp_path / "汇总.xlsx", tmp_path / "汇总.json"
    before = (xlsx_before.read_bytes(), report_before.read_bytes())
    originals = [f.read_bytes() for f in files]

    fixed = [_xml(tmp_path / "fixed" / name, total="1130.00") for name in SOURCES]
    done = CliRunner().invoke(app, [*_args(fixed), "--yes"])
    assert done.exit_code == 0, done.output
    assert "待核对 0" in done.output and "未全部完成" not in done.output
    # 不覆盖旧结果:补做结果落在编号文件,沿用原双 Sheet 结构
    xlsx, report = tmp_path / "汇总_1.xlsx", tmp_path / "汇总_1.json"
    with closing(load_workbook(xlsx)) as book:
        assert book.sheetnames == ["发票汇总", "明细清单"]
        assert [row[0] for row in list(book["发票汇总"].values)[1:]] == [NUMBER]
    data = json.loads(report.read_text(encoding="utf-8"))
    assert "pending" not in data and len(data["invoices"]) == 1
    assert (xlsx_before.read_bytes(), report_before.read_bytes()) == before
    assert [f.read_bytes() for f in files] == originals


def test_cli_mark_counts_marked_rows_and_prompts_pending(tmp_path, monkeypatch):
    """mark 不再有"重复 0 份却标了两行";待核订单独提示,确认导出返回非零。"""
    monkeypatch.chdir(tmp_path)
    clear = _batch(tmp_path / "clear", number="99990000000000000003", totals=("1130.00",) * 3)
    conflict = _batch(tmp_path / "conflict")
    args = ["invoice", *map(str, [*clear, *conflict]), "--dedupe", "mark", "-o", "m.xlsx", "--yes"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "可导出 6" in result.output and "重复标记 2" in result.output
    assert "待核对 3" in result.output and "未全部完成" in result.output
    with closing(load_workbook(tmp_path / "m.xlsx")) as book:
        assert book.sheetnames == ["发票汇总", "明细清单", "待核对"]
        marked = [row for row in list(book["发票汇总"].values)[1:] if row[0] == NUMBER]
        assert len(marked) == 3  # 待核对整组保留在汇总,不标重复
        # 与 clear/ 目录同名,来源已用尾部目录区分
        assert [row[1] for row in list(book["待核对"].values)[1:]] == [
            f"conflict/{s}" for s in SOURCES
        ]


def test_large_conflict_group_keeps_the_late_exception_and_complete_excel_reasons(tmp_path):
    group = [_inv(NUMBER, source=f"转发-{i:04d}-{'项目' * 22}.xml") for i in range(520)]
    group[-1].amount_with_tax = "2260.00"
    kept, removed = dedupe_invoices(group, DEDUPE)
    assert not removed and len(kept) == len(group)
    assert "2260.00" in kept[0].review_reason
    path = export_excel([_inv("002")], tmp_path / "大批.xlsx", pending=kept)
    with closing(load_workbook(path, read_only=True)) as book:
        rows = list(book["待核对"].values)[1:]
    assert [r[1] for r in rows] == [i.source_file for i in kept]
    assert all(r[3] == inv.review_reason for r, inv in zip(rows, kept, strict=True))


def test_corrected_group_does_not_reuse_old_conflict_or_mark():
    left, right = _inv("001"), _inv("001", amount_with_tax="2260.00")
    kept, _ = dedupe_invoices([left, right], DEDUPE)
    assert all(i.review_reason for i in kept)
    right.amount_with_tax = left.amount_with_tax
    marked, _ = dedupe_invoices(kept, MARK)
    assert [i.is_duplicate for i in marked] == [False, True]
    assert not any(i.review_reason for i in marked)
    kept, _ = dedupe_invoices([right], DEDUPE)
    assert not kept[0].is_duplicate


@pytest.mark.parametrize("reverse", [False, True])
def test_similar_windows_folders_label_pending_invoices_and_errors(tmp_path, reverse):
    folders = ["İ", "i\u0307"]
    sources = [
        _xml(tmp_path / d / "甲.xml", total=value)
        for d, value in zip(folders, ("1130.00", "2260.00"), strict=True)
    ]
    broken = [tmp_path / d / "坏件.xml" for d in folders]
    for path in broken:
        path.write_text("损坏", encoding="utf-8")
    inputs = [*sources, *broken]
    if reverse:
        inputs.reverse()
        folders.reverse()
    result = InvoiceService().parse_files(inputs, dedupe_strategy=MARK)
    assert [i.source_file for i in result.pending] == [f"{d}/甲.xml" for d in folders]
    assert [i.file for i in result.failed] == [f"{d}/坏件.xml" for d in folders]
    reason = result.pending[0].review_reason
    assert "İ/甲.xml=1130.00" in reason and "i\u0307/甲.xml=2260.00" in reason
    assert str(tmp_path) not in reason
