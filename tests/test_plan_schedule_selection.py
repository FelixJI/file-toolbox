"""交接清单中的真实取数位置、单元格类型和例外。"""

from contextlib import closing
from datetime import date
from xml.etree import ElementTree
from zipfile import ZipFile

import openpyxl
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, to_excel
from typer.testing import CliRunner

from file_toolbox.cli.main import app
from file_toolbox.core.plan_schedule import PlanScheduleService

HEADER = ["项点名称", "起始日期", "终止日期"]
FIRST = date(2028, 3, 1)
LAST = date(2028, 3, 6)
runner = CliRunner()


@pytest.mark.parametrize(("early", "late", "choice"), [("3-1", "3-5", "B"), ("3-5", "3-1", "C")])
def test_ambiguous_dates_require_explicit_valid_column(
    tmp_path, make_xlsx, monkeypatch, early, late, choice
):
    monkeypatch.chdir(tmp_path)
    source = make_xlsx(
        "交接.xlsx",
        {"安排": [["标题"], [*HEADER[:2], "开 始 日 期", HEADER[2]], ["东线", early, late, "3-6"]]},
    )
    args = ["plan-schedule", str(source), "--year", "2028"]
    output = tmp_path / "计划排布.xlsx"
    for flags in ([], ["--yes"], ["--start-col", "D", "--yes"]):
        result = runner.invoke(app, [*args, *flags])
        assert result.exit_code == 1
        assert all(x in result.output for x in ("安排", "起始日期", "B2", "C2", "--start-col"))
        assert not output.exists()
    plan = [*args, "--start-col", choice.lower()]
    preview = runner.invoke(app, plan)
    assert preview.exit_code == 0, preview.output
    assert f"{choice}2" in preview.output and "(6天)" in preview.output
    assert not output.exists() and not (tmp_path / ".file_toolbox" / "history").exists()
    done = runner.invoke(app, [*plan, "--yes"])
    assert done.exit_code == 0 and f"{choice}2" in done.output
    with closing(load_workbook(output)) as book:
        assert [book.active.cell(3, c).value for c in range(2, 8)] == list(range(1, 7))


def test_select_sheet_and_correct_each_role_in_place(tmp_path, monkeypatch, make_xlsx):
    monkeypatch.chdir(tmp_path)
    source = make_xlsx(
        "月报.xlsx",
        {
            "旧月": [HEADER, ["上月", FIRST, FIRST]],
            "本月": [
                ["名称", "开始", "结束", "结束", "任务", "备注"],
                ["旧稿", FIRST, FIRST, LAST, "南段", "=B2"],
            ],
        },
    )
    args = ["plan-schedule", str(source)]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0
    assert all(t in preview.output for t in ("旧月", "本月", "上月", "--sheet"))
    assert "南段" not in preview.output
    missing = runner.invoke(app, [*args, "--sheet", "下月", "--yes"])
    assert missing.exit_code == 1
    assert all(t in missing.output for t in ("下月", "旧月", "本月"))
    selected = [*args, "--sheet", "本月"]
    ambiguous = runner.invoke(app, selected)
    assert ambiguous.exit_code == 1
    assert all(t in ambiguous.output for t in ("A1", "E1", "C1", "D1", "--name-col", "--end-col"))
    assert not (tmp_path / "计划排布.xlsx").exists()
    chosen = [*selected, "--name-col", "E", "--end-col", "D"]
    result = runner.invoke(app, chosen)
    assert result.exit_code == 0 and "南段" in result.output and "(6天)" in result.output
    assert "上月" not in result.output
    assert runner.invoke(app, [*chosen, "--yes"]).exit_code == 0
    with closing(load_workbook(tmp_path / "计划排布.xlsx")) as book:
        assert book.active["A3"].value == "南段" and book.active["G3"].value == 6


def test_worksheet_without_header_offers_the_other_sheets(make_xlsx):
    source = make_xlsx("含封面.xlsx", {"封面": [["计划"]], "交付": [HEADER, ["新线", FIRST, LAST]]})
    args = ["plan-schedule", str(source)]
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert all(s in result.output for s in ("未找到表头", "封面", "交付", "--sheet"))
    preview = runner.invoke(app, [*args, "--sheet", "交付"])
    assert preview.exit_code == 0 and "新线" in preview.output


def test_no_cache_and_errors_are_issues_but_literal_and_blank_values_are_not(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "月报.xlsx"
    with closing(Workbook()) as book:
        ws = book.active
        ws.title = "线路"
        ws.append(HEADER)
        ws.append(["东线", FIRST, LAST])
        ws.append([None, " ", None, "=A2"])
        ws.append(["=A2", "=B2", "=C2"])
        ws.append(["#REF!", FIRST, LAST])
        ws.append(["北线", "=B2", LAST])
        ws.append(["西线", FIRST, "#N/A"])
        for name in ("#REF!", "=3+5"):
            ws.append([name, FIRST, FIRST])
            ws.cell(ws.max_row, 1).data_type = "s"
        book.save(source)
    svc = PlanScheduleService()
    items, invalid = svc.parse(source)
    assert [(p.row, p.name) for p in items] == [(2, "东线"), (8, "#REF!"), (9, "=3+5")]
    assert [i.row for i in invalid] == [4, 5, 6, 7]
    assert all(s in invalid[0].error for s in ("A4", "B4", "C4", "公式", "保存"))
    assert "A5" in invalid[1].error and "#REF!" in invalid[1].error
    assert "B6" in invalid[2].error and "公式" in invalid[2].error
    assert "C7" in invalid[3].error and "#N/A" in invalid[3].error
    args = ["plan-schedule", str(source), "--cell", "name"]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0 and "共 3 个项点" in preview.output and "A4" in preview.output
    assert not (tmp_path / "计划排布.xlsx").exists()
    result = runner.invoke(app, [*args, "--yes"])
    assert "A4" in result.output and "C7" in result.output and "3 个项点" in result.output
    with closing(load_workbook(tmp_path / "计划排布.xlsx")) as output:
        names = [output.active.cell(r, 2) for r in (3, 4, 5)]
        assert {c.value for c in names} == {"东线", "#REF!", "=3+5"}
        assert all(c.data_type == "s" for c in names)


@pytest.mark.parametrize("epoch", [MAC_EPOCH, WINDOWS_EPOCH])
def test_cached_formula_values_and_error_keep_workbook_meaning(tmp_path, epoch):
    # 在合成 OOXML 中放入已知缓存，既不调用 Office 也不让 openpyxl 计算公式。
    raw, src = tmp_path / "原始.xlsx", tmp_path / "已保存.xlsx"
    with closing(Workbook()) as book:
        book.epoch = epoch
        book.active.append(HEADER)
        book.active.append(['="南线"', "=DATE(2028,3,1)", "=B2+5"])
        book.active.append(["=1/0", FIRST, FIRST])
        book.save(raw)
    cache = {
        "A2": ("str", "南线"),
        "B2": ("n", str(to_excel(FIRST, epoch))),
        "C2": ("n", str(to_excel(LAST, epoch))),
        "A3": ("e", "#DIV/0!"),
    }
    with ZipFile(raw) as source, ZipFile(src, "w") as target:
        for path in source.namelist():
            data = source.read(path)
            if path == "xl/worksheets/sheet1.xml":
                tree = ElementTree.fromstring(data)
                for cell in tree.iterfind(".//{*}c"):
                    if cell.get("r") in cache:
                        kind, value = cache[cell.get("r")]
                        cell.set("t", kind)
                        cell.find("{*}v").text = value
                data = ElementTree.tostring(tree, encoding="utf-8")
            target.writestr(path, data)
    items, invalid = PlanScheduleService().parse(src)
    assert [(i.name, i.start, i.end) for i in items] == [("南线", FIRST, LAST)]
    assert len(invalid) == 1 and invalid[0].row == 3 and "#DIV/0!" in invalid[0].error


def test_direct_execution_reads_an_ordinary_list_once(tmp_path, monkeypatch, make_xlsx):
    monkeypatch.chdir(tmp_path)
    src = make_xlsx("交接.xlsx", {"线路": [HEADER, ["东线", FIRST, LAST]]})
    loads = []
    real_load = openpyxl.load_workbook

    def observe(*args, **kwargs):
        loads.append(1)
        return real_load(*args, **kwargs)

    monkeypatch.setattr(openpyxl, "load_workbook", observe)
    result = runner.invoke(app, ["plan-schedule", str(src), "--yes"])
    assert result.exit_code == 0 and (tmp_path / "计划排布.xlsx").exists()
    assert len(loads) == 1


def test_stale_dimensions_do_not_hide_final_rows_or_another_date_column(tmp_path, make_xlsx):
    # 导出程序保留了上个月的已用区域，新增的数据仍存在于工作表 XML。
    original = make_xlsx(
        "旧范围.xlsx",
        {"交接": [[*HEADER, "开始"], ["东线", LAST, LAST, FIRST], ["西线", LAST, LAST, FIRST]]},
    )
    source = tmp_path / "清单.xlsx"
    with ZipFile(original) as read, ZipFile(source, "w") as write:
        for path in read.namelist():
            data = read.read(path)
            if path == "xl/worksheets/sheet1.xml":
                assert b'ref="A1:D3"' in data
                data = data.replace(b'ref="A1:D3"', b'ref="A1:C2"')
            write.writestr(path, data)
    args = ["plan-schedule", str(source)]
    blocked = runner.invoke(app, [*args, "--yes"])
    assert blocked.exit_code == 1 and "D1" in blocked.output
    assert not (tmp_path / "计划排布.xlsx").exists()
    correct = runner.invoke(app, [*args, "--start-col", "D"])
    assert correct.exit_code == 0 and correct.output.count("(6天)") == 2


def test_history_directory_unavailable_cannot_block_preview_or_delivery(
    tmp_path, monkeypatch, make_xlsx
):
    monkeypatch.chdir(tmp_path)
    src = make_xlsx("清单.xlsx", {"安排": [HEADER, ["北线", FIRST, LAST]]})
    occupied = tmp_path / ".file_toolbox" / "history"
    occupied.parent.mkdir(exist_ok=True)
    occupied.write_text("需保留", encoding="utf-8")
    args = ["plan-schedule", str(src)]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0 and "(6天)" in preview.output
    assert not (tmp_path / "计划排布.xlsx").exists()
    done = runner.invoke(app, [*args, "--yes"])
    assert done.exit_code == 0 and "历史未保存" in done.output
    assert "计划排布.xlsx" in done.output
    with closing(load_workbook(tmp_path / "计划排布.xlsx")) as book:
        assert book.active["A3"].value == "北线"
    assert occupied.read_text(encoding="utf-8") == "需保留"


def test_preview_shows_effective_suffix_and_existing_numbered_result(
    tmp_path, monkeypatch, make_xlsx
):
    monkeypatch.chdir(tmp_path)
    src = make_xlsx("清单.xlsx", {"安排": [HEADER, ["北线", FIRST, LAST]]})
    old = ["签收.xls", "签收.xlsx", "签收_1.xlsx", "签收_3.xlsx"]
    for name in old:
        (tmp_path / name).write_text(name, encoding="utf-8")
    args = ["plan-schedule", str(src), "-o", old[0]]
    out = tmp_path / "签收_2.xlsx"
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0 and out.name in preview.output
    assert not out.exists()
    done = runner.invoke(app, [*args, "--yes"])
    assert done.exit_code == 0 and out.name in done.output
    with closing(load_workbook(out)) as book:
        assert book.active["A3"].value == "北线"
    assert all((tmp_path / name).read_text(encoding="utf-8") == name for name in old)


@pytest.mark.parametrize("output", ["发给客户", ".", "..", "原件/本月/清单.xlsx"])
def test_output_must_name_a_file_and_have_a_usable_parent(tmp_path, monkeypatch, make_xlsx, output):
    monkeypatch.chdir(tmp_path)
    src = make_xlsx("清单.xlsx", {"安排": [HEADER, ["南线", FIRST, LAST]]})
    (tmp_path / "发给客户").mkdir()
    (tmp_path / "原件").write_text("保留", encoding="utf-8")
    before = set(tmp_path.rglob("*"))
    for flags in ([], ["--yes"]):
        result = runner.invoke(app, ["plan-schedule", str(src), "-o", output, *flags])
        assert result.exit_code == 1 and "输出" in result.output and "文件" in result.output
        assert set(tmp_path.rglob("*")) == before
    assert (tmp_path / "原件").read_text(encoding="utf-8") == "保留"


def test_directory_occupying_an_automatic_filename_keeps_numbered_delivery(
    tmp_path, make_xlsx, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    src = make_xlsx("清单.xlsx", {"安排": [HEADER, ["南线", FIRST, LAST]]})
    reserved = tmp_path / "计划排布.xlsx"
    reserved.mkdir()
    old = reserved / "交接单.txt"
    old.write_text("旧件", encoding="utf-8")
    args = ["plan-schedule", str(src)]
    explicit = runner.invoke(app, [*args, "--yes", "-o", str(reserved)])
    assert explicit.exit_code == 1 and "文件名" in explicit.output
    preview = runner.invoke(app, args)
    expected = tmp_path / "计划排布_1.xlsx"
    assert preview.exit_code == 0 and expected.name in preview.output
    assert not expected.exists()
    done = runner.invoke(app, [*args, "--yes"])
    assert done.exit_code == 0 and expected.name in done.output
    with closing(load_workbook(expected)) as book:
        assert book.active["A3"].value == "南线"
    svc = PlanScheduleService()
    assert svc.generate(src, reserved).output == tmp_path / "计划排布_2.xlsx"
    assert svc.write_template(reserved) == tmp_path / "计划排布_3.xlsx"
    assert old.read_text(encoding="utf-8") == "旧件"
    assert list(reserved.iterdir()) == [old]
