"""formulas 模式:同一来源内的直接跨工作表引用按合并后实际分配的表名重定向。

全部基于程序化生成的虚构 xlsx。不做公式计算:除核对输出中的公式文本外,用「公式
指向的明细表里是哪个来源的金额」证明各归其主,相当于人工检查引用链。
"""

import re
from contextlib import closing

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.formula import ArrayFormula
from openpyxl.worksheet.table import Table

from file_toolbox.core.excel_merge import (
    MODE_FORMULAS,
    MODE_VALUES,
    NAMING_KEEP,
    ExcelMergeService,
    MergeOptions,
)
from file_toolbox.core.excel_merge.formulas import FormulaRedirector
from file_toolbox.core.excel_merge.types import FormulaRedirectError

LONG_TITLE = "明细" * 15 + "表"  # 31 字符,已是工作表名上限
FORMULAS = MergeOptions(mode=MODE_FORMULAS)


def _detail(amount):
    """明细表:B2 为本月金额,B3 为固定 7。"""
    return [["项目", "金额"], ["甲", amount], ["乙", 7]]


def _detail_of(formula: str) -> str:
    """从 ='X'!$B$2 / =X!$B$2 / =SUM('X'!B2:B3) 这类引用里取出工作表名。"""
    assert formula.startswith("=")
    name, mark, address = formula[1:].removeprefix("SUM(").rpartition("!")
    assert name and mark and address, formula
    if name.startswith("'"):
        assert name.endswith("'")
        return name[1:-1].replace("''", "'")
    return name


# ==================== AC1:直接引用按实际分配的名称重定向 ====================


@pytest.mark.parametrize("naming", [NAMING_KEEP, "prefix"])
@pytest.mark.parametrize("swapped", [False, True])
def test_summary_keeps_pointing_at_its_own_detail(make_xlsx, tmp_path, naming, swapped):
    """东区/西区同模板:汇总 A1 =明细!$B$2、B1 =SUM('明细'!B2:B3),合并后各归其主。"""
    sheets = {"汇总": [["=明细!$B$2", "=SUM('明细'!B2:B3)"]], "明细": _detail(120)}
    east = make_xlsx("东区.xlsx", sheets)
    west = make_xlsx("西区.xlsx", {**sheets, "明细": _detail(980)})
    order = [west, east] if swapped else [east, west]

    result = ExcelMergeService().merge(
        order, tmp_path / "汇总.xlsx", MergeOptions(naming=naming, mode=MODE_FORMULAS)
    )

    assert result.success and result.failed == []
    wb = load_workbook(result.output)
    try:
        expected = {"东区.xlsx": (120, 127), "西区.xlsx": (980, 987)}
        for merged in result.sheets:
            if merged.sheet != "汇总":
                continue
            ws = wb[merged.target_name]
            amount, total = expected[merged.file]
            assert wb[_detail_of(ws["A1"].value)]["B2"].value == amount
            summed = wb[_detail_of(ws["B1"].value)]
            assert summed["B2"].value + summed["B3"].value == total
            assert ws["A1"].data_type == "f" and ws["B1"].data_type == "f"
        if naming == NAMING_KEEP:  # 原名与 ~2 后缀与输入顺序无关
            assert (wb["汇总"]["A1"].value, wb["汇总"]["B1"].value) == (
                "=明细!$B$2",
                "=SUM('明细'!B2:B3)",
            )
            assert (wb["汇总~2"]["A1"].value, wb["汇总~2"]["B1"].value) == (
                "='明细~2'!$B$2",
                "=SUM('明细~2'!B2:B3)",
            )
        else:
            assert (wb["东区-汇总"]["A1"].value, wb["东区-汇总"]["B1"].value) == (
                "='东区-明细'!$B$2",
                "=SUM('东区-明细'!B2:B3)",
            )
            assert (wb["西区-汇总"]["A1"].value, wb["西区-汇总"]["B1"].value) == (
                "='西区-明细'!$B$2",
                "=SUM('西区-明细'!B2:B3)",
            )
    finally:
        wb.close()


def test_redirect_handles_spaces_apostrophes_ranges_case_and_directions(make_xlsx, tmp_path):
    """含空格与单引号的表名、绝对/区间/多引用、大小写不同、前向与反向引用。"""
    src = make_xlsx(
        "a.xlsx",
        {
            "汇总": [["=SUM('My Sheet'!$A$1:$B$2)+'It''s'!C3+汇总!A1+'my sheet'!B2"]],
            "My Sheet": [[1, 2], [3, 4], ["=汇总!A1+1"]],  # 反向引用前面的工作表
            "It's": [[7]],
        },
    )

    result = ExcelMergeService().merge([src], tmp_path / "o.xlsx", FORMULAS)

    wb = load_workbook(result.output)
    try:
        assert wb["a-汇总"]["A1"].value == (
            "=SUM('a-My Sheet'!$A$1:$B$2)+'a-It''s'!C3+'a-汇总'!A1+'a-My Sheet'!B2"
        )
        assert wb["a-My Sheet"]["A3"].value == "='a-汇总'!A1+1"
    finally:
        wb.close()


def test_two_endpoint_range_on_same_sheet_is_redirected(make_xlsx, tmp_path):
    """Sheet!A1:Sheet!B2 形式两端都要改,不能只改一半留下旧表名。"""
    src = make_xlsx("a.xlsx", {"汇总": [["=SUM(明细!A1:明细!B2)"]], "明细": [[1]]})

    result = ExcelMergeService().merge([src], tmp_path / "o.xlsx", FORMULAS)

    wb = load_workbook(result.output)
    try:
        assert wb["a-汇总"]["A1"].value == "=SUM('a-明细'!A1:'a-明细'!B2)"
    finally:
        wb.close()


def test_redirect_uses_truncated_and_numbered_names(make_xlsx, tmp_path):
    """超长表名截断后相同时追加 ~n,公式必须用实际分配的名称。"""
    first, second = LONG_TITLE, "明细" * 15 + "单"  # 仅最后一字不同
    src = make_xlsx(
        "a.xlsx",
        {"汇总": [[f"={first}!A1+{second}!A1"]], first: [[1]], second: [[2]]},
    )

    result = ExcelMergeService().merge([src], tmp_path / "o.xlsx", FORMULAS)

    truncated = ("a-" + first)[:31]
    assert [m.target_name for m in result.sheets] == [
        "a-汇总",
        truncated,
        truncated[:-2] + "~2",
    ]
    wb = load_workbook(result.output)
    try:
        assert wb["a-汇总"]["A1"].value == f"='{truncated}'!A1+'{truncated[:-2]}~2'!A1"
        assert (wb[truncated]["A1"].value, wb[truncated[:-2] + "~2"]["A1"].value) == (1, 2)
    finally:
        wb.close()


def test_array_formulas_are_redirected_without_mutating_source(make_xlsx, tmp_path, monkeypatch):
    """数组公式只改 text、保留 ref;源工作簿对象不被改写。"""
    src = tmp_path / "a.xlsx"
    wb = Workbook()
    summary = wb.active
    summary.title = "汇总"
    wb.create_sheet("明细")["A1"] = 1
    summary["A1"] = ArrayFormula("A1", "=SUM(明细!A1:A2)")
    wb.save(src)
    kept = load_workbook(src)
    svc = ExcelMergeService()
    monkeypatch.setattr(svc, "_load_workbook", lambda path, mode: kept)

    result = svc.merge([src], tmp_path / "o.xlsx", FORMULAS)

    out = load_workbook(result.output)
    try:
        assert out["a-汇总"]["A1"].value.text == "=SUM('a-明细'!A1:A2)"
        assert out["a-汇总"]["A1"].value.ref == "A1"
        assert out["a-汇总"]["A1"].data_type == "f"
    finally:
        out.close()
    assert kept["汇总"]["A1"].value.text == "=SUM(明细!A1:A2)"


def test_copy_failure_after_redirect_keeps_next_source_names_clean(
    make_xlsx, tmp_path, monkeypatch
):
    """前一来源在复制中途失败:撤回其工作表,后一来源沿用原名且公式指向自己的表。"""
    bad = make_xlsx("bad.xlsx", {"汇总": [["=明细!A1"]], "明细": [[1]]})
    good = make_xlsx("good.xlsx", {"汇总": [["=明细!A1"]], "明细": [[2]]})
    svc = ExcelMergeService()
    real_copy = svc._copy_worksheet

    def copy(src, dest, title):
        if title == "bad-明细":
            raise ValueError("injected copy failure")
        return real_copy(src, dest, title)

    monkeypatch.setattr(svc, "_copy_worksheet", copy)

    result = svc.merge([bad, good], tmp_path / "o.xlsx", FORMULAS)

    assert result.success and result.failed[0].file == "bad.xlsx"
    assert "无法复制工作表" in result.failed[0].error
    wb = load_workbook(result.output)
    try:
        assert wb.sheetnames == ["good-汇总", "good-明细"]
        assert wb["good-汇总"]["A1"].value == "='good-明细'!A1"
    finally:
        wb.close()


# ==================== AC2:字符串、公式形文本与普通公式不动 ====================


def test_strings_formula_shaped_text_and_local_formulas_are_untouched(make_xlsx, tmp_path):
    """=""明细!$B$2""、含 ! 的文字、INDIRECT 单表拼接、溢出运算符与公式形文本原样保留。"""
    rows = [
        [
            '="明细!$B$2"',
            '=IF("明细!B2"=A1,1,0)',
            '=INDIRECT("A"&ROW())',
            "=SUM(A1:B2)",
            "=SUM(A1#)",
            '=HYPERLINK("http://x/a!b","x")',
        ]
    ]
    src = make_xlsx("a.xlsx", {"汇总": rows, "明细": [[1]]})
    wb = load_workbook(src)
    wb["汇总"]["G1"] = "=明细!$B$2"
    wb["汇总"]["G1"].data_type = "s"  # 公式形文本:不是公式
    wb.save(src)
    wb.close()

    result = ExcelMergeService().merge([src], tmp_path / "o.xlsx", FORMULAS)

    out = load_workbook(result.output)
    try:
        assert [(c.value, c.data_type) for c in out["a-汇总"][1]] == [
            ('="明细!$B$2"', "f"),
            ('=IF("明细!B2"=A1,1,0)', "f"),
            ('=INDIRECT("A"&ROW())', "f"),
            ("=SUM(A1:B2)", "f"),
            ("=SUM(A1#)", "f"),
            ('=HYPERLINK("http://x/a!b","x")', "f"),
            ("=明细!$B$2", "s"),
        ]
    finally:
        out.close()


@pytest.mark.parametrize(
    ("targets", "source", "expected"),
    [
        ({"Sheet1": "a-Sheet1"}, "=Sheet1!A1", "='a-Sheet1'!A1"),  # 含特殊字符必须加引号
        ({"明细": "明细"}, "='明细'!A1", "='明细'!A1"),  # 原本带引号则保持带引号
        ({"明细": "明细~2"}, "=明细!A1", "='明细~2'!A1"),
        ({"Sheet1": "Data_1"}, "=sheet1!A1", "=Data_1!A1"),  # 引用大小写与表名不同也能匹配
        ({"2024": "2024"}, "='2024'!A1", "='2024'!A1"),  # 数字开头
        ({"R": "R1"}, "=R!A1", "='R1'!A1"),  # 形似单元格地址
    ],
)
def test_redirect_quotes_target_only_when_needed(targets, source, expected):
    assert FormulaRedirector(targets).redirect(source, "S!A1") == expected


@pytest.mark.parametrize(
    ("formula", "fragments"),
    [
        ("=明细!!A1", ["无法识别的跨工作表引用 明细!!A1"]),  # 两个 ! 又不是区间
        ("='Sheet 1:Sheet 2'!A1", ["三维引用"]),  # 带引号的三维引用
        ('=SUM(A1#)&"x!y"', []),  # ! 只在文字里:原样保留
        ('=SUM(A1#)&"a""b!c"', []),  # 文字里的转义引号也不算引用
        ("=" + "1+" * 40 + "不存在!A1", ["..."]),  # 长公式只显示前 80 字符
    ],
)
def test_redirect_edge_cases(formula, fragments):
    redirector = FormulaRedirector({"明细": "a-明细"})
    # 非字符串、非数组公式的值(如数据表公式)原样返回
    assert redirector.redirect_value(42, "S!A1") == 42

    if not fragments:  # 无需改写也不报错
        assert redirector.redirect(formula, "S!A1") == formula
        return

    with pytest.raises(FormulaRedirectError) as caught:
        redirector.redirect(formula, "S!A1")
    message = str(caught.value)
    assert message.startswith("S!A1 (")
    if fragments == ["..."]:
        assert f"({formula[:79]}…)" in message
    else:
        assert fragments[0] in message


# ==================== AC3:不安全引用定位到文件/工作表/单元格 ====================


@pytest.mark.parametrize(
    ("formula", "fragments"),
    [
        ("=SUM(明细:汇总!B2)", ["三维引用"]),
        ("=[1]明细!$B$2", ["外部工作簿", "断开链接"]),
        ('=INDIRECT("明细!B2")', ["INDIRECT", "直接引用"]),
        ("='明细!A1", ["无法解析", "修正公式"]),
        ("=不存在!A1", ["不存在的工作表「不存在」", "修正该引用"]),
        ("=SUM(明细!A1:其他!B2)", ["跨越两个工作表", "直接引用"]),
    ],
)
def test_unsafe_reference_fails_only_that_source_in_plan_and_merge(
    make_xlsx, tmp_path, formula, fragments
):
    """预览与执行都定位到 汇总!A1 并给出纠正方式;失败源不残留工作表、不占名。"""
    bad = make_xlsx("bad.xlsx", {"汇总": [[formula]], "明细": [[1]], "其他": [[2]]})
    good = make_xlsx("good.xlsx", {"汇总": [["=明细!A1"]], "明细": [[3]]})
    svc = ExcelMergeService()
    options = MergeOptions(naming=NAMING_KEEP, mode=MODE_FORMULAS)

    plans, failed = svc.plan_sheets([bad, good], options)

    assert len(failed) == 1 and failed[0].file == "bad.xlsx"
    error = failed[0].error
    for part in ["无法重定向公式", "汇总!A1", formula, "values 模式", *fragments]:
        assert part in error
    assert [p.target_name for p in plans] == ["汇总", "明细"]  # 失败源不占名
    assert not (tmp_path / "out.xlsx").exists()

    result = svc.merge([bad, good], tmp_path / "out.xlsx", options)

    assert result.success and [f.error for f in result.failed] == [error]
    wb = load_workbook(result.output)
    try:
        assert wb.sheetnames == ["汇总", "明细"]  # 失败源不残留部分表
        assert wb["汇总"]["A1"].value == "=明细!A1"
    finally:
        wb.close()


def test_hidden_sheet_reference_requires_include_hidden(make_xlsx, tmp_path):
    """引用未包含的隐藏表:预览与执行都报位置与 --include-hidden;包含后引用直接可用。"""
    src = make_xlsx("a.xlsx", {"汇总": [["=隐藏!A1"]]}, extra_sheets={"隐藏": "hidden"})
    svc = ExcelMergeService()
    options = MergeOptions(mode=MODE_FORMULAS)

    plans, failed = svc.plan_sheets([src], options)

    assert plans == [] and len(failed) == 1
    assert "未进入输出的隐藏工作表「隐藏」" in failed[0].error
    assert "--include-hidden" in failed[0].error
    result = svc.merge([src], tmp_path / "o.xlsx", options)
    assert not result.success and result.output is None

    included = MergeOptions(mode=MODE_FORMULAS, include_hidden=True)
    plans, failed = svc.plan_sheets([src], included)
    assert failed == []
    assert [(p.sheet, p.target_name, p.note) for p in plans] == [
        ("汇总", "a-汇总", "重定向 1 处跨表公式"),
        ("隐藏", "a-隐藏", ""),
    ]
    result = svc.merge([src], tmp_path / "o.xlsx", included)
    wb = load_workbook(result.output)
    try:
        assert wb.sheetnames == ["a-汇总", "a-隐藏"]
        assert wb["a-汇总"]["A1"].value == "='a-隐藏'!A1"
    finally:
        wb.close()


def test_all_sources_failing_redirect_write_nothing(make_xlsx, tmp_path):
    bad1 = make_xlsx("bad1.xlsx", {"汇总": [["=不存在!A1"]]})
    bad2 = make_xlsx("bad2.xlsx", {"汇总": [['=INDIRECT("明细!A1")']]})

    result = ExcelMergeService().merge([bad1, bad2], tmp_path / "o.xlsx", FORMULAS)

    assert not result.success and result.output is None
    assert result.error_message == "全部源文件处理失败"
    assert not (tmp_path / "o.xlsx").exists()


def test_values_mode_never_scans_formulas(make_xlsx, tmp_path):
    """values 模式取缓存值,不核对公式;同样的文件在 values 模式下正常合并。"""
    src = make_xlsx("a.xlsx", {"汇总": [["=不存在!A1", "=明细!B2"]], "明细": [[1]]})

    plans, failed = ExcelMergeService().plan_sheets([src], MergeOptions(mode=MODE_VALUES))

    assert failed == [] and [p.note for p in plans] == ["", ""]
    result = ExcelMergeService().merge([src], tmp_path / "o.xlsx", MergeOptions(mode=MODE_VALUES))
    assert result.success


def test_plan_notes_how_many_formulas_change_per_sheet(make_xlsx):
    src = make_xlsx("a.xlsx", {"汇总": [["=明细!A1", "=明细!B1+B2", "=A1"]], "明细": [[1]]})

    plans, failed = ExcelMergeService().plan_sheets([src], FORMULAS)

    assert failed == []
    assert [(p.sheet, p.target_name, p.note) for p in plans] == [
        ("汇总", "a-汇总", "重定向 2 处跨表公式"),
        ("明细", "a-明细", ""),
    ]
    # keep 下表名未变:引用经核对但无需改写,不提示
    plans, failed = ExcelMergeService().plan_sheets(
        [src], MergeOptions(naming=NAMING_KEEP, mode=MODE_FORMULAS)
    )
    assert failed == [] and [p.note for p in plans] == ["", ""]


# ---- 合成反例:主代理核验后补充 ----


@pytest.mark.parametrize(
    ("formula", "reason"),
    [
        ("=INDIRECT(A1)", "引用了单元格 A1"),
        ("=SUM(C1:INDIRECT(A1))", "引用了单元格 A1"),
        ('=INDIRECT("明细"&A1)', "引用了单元格 A1"),
        ('=INDIRECT(ADDRESS(1,1,1,TRUE,"明细"))', "由函数 ADDRESS 动态生成"),
    ],
)
def test_indirect_by_cell_or_dynamic_argument_fails_with_location(
    make_xlsx, tmp_path, formula, reason
):
    """A1 是文字 明细!B2、B1 =INDIRECT(A1):合并后两份都成 120,不能靠猜;须定位并给纠正方式。"""
    bad = make_xlsx("bad.xlsx", {"汇总": [["明细!B2", formula]], "明细": _detail(120)})
    good = make_xlsx("good.xlsx", {"汇总": [["=明细!$B$2"]], "明细": _detail(980)})

    plans, failed = ExcelMergeService().plan_sheets(
        [bad, good], MergeOptions(mode=MODE_FORMULAS, naming=NAMING_KEEP)
    )

    assert [(p.sheet, p.target_name) for p in plans] == [("汇总", "汇总"), ("明细", "明细")]
    assert len(failed) == 1 and failed[0].file.endswith("bad.xlsx")
    assert "无法重定向公式: 汇总!B1 (" in failed[0].error and reason in failed[0].error
    assert "直接引用" in failed[0].error and "values" in failed[0].error
    result = ExcelMergeService().merge(
        [bad, good], tmp_path / "out.xlsx", MergeOptions(mode=MODE_FORMULAS)
    )
    assert result.output and [s.sheet for s in result.sheets] == ["汇总", "明细"]


def test_indirect_without_bang_still_fails_but_provably_local_one_passes(make_xlsx, tmp_path):
    """公式没有 ! 也要检查 INDIRECT;INDIRECT("A"&ROW()) 与 INDIRECT("A1") 可证明是本表,保留。"""
    sheets = {"汇总": [["=INDIRECT(A1)"]], "明细": _detail(1)}
    bad = make_xlsx("bad.xlsx", sheets)
    plans, failed = ExcelMergeService().plan_sheets([bad], MergeOptions(mode=MODE_FORMULAS))
    assert plans == [] and "INDIRECT" in failed[0].error
    fine = make_xlsx(
        "fine.xlsx", {"汇总": [['=INDIRECT("A"&ROW())+INDIRECT("A1")']], "明细": _detail(1)}
    )
    result = ExcelMergeService().merge(
        [fine],
        tmp_path / "fine.xlsx",
        MergeOptions(mode=MODE_FORMULAS, naming=NAMING_KEEP),
    )
    assert (
        result.success
        and load_workbook(result.output)["汇总"]["A1"].value
        == '=INDIRECT("A"&ROW())+INDIRECT("A1")'
    )


@pytest.mark.parametrize(
    ("formula", "fragment"),
    [
        ("=#REF!B2", "引用已失效(#REF!B2)"),
        ("=明细!本月", "明细!本月 的 本月 不是直接的单元格引用"),
    ],
)
def test_broken_and_defined_name_references_are_not_rewritten(
    make_xlsx, tmp_path, formula, fragment
):
    bad = make_xlsx("bad.xlsx", {"汇总": [[formula]], "明细": _detail(120)})
    plans, failed = ExcelMergeService().plan_sheets([bad], MergeOptions(mode=MODE_FORMULAS))
    assert plans == [] and "汇总!A1" in failed[0].error and fragment in failed[0].error
    assert "values" in failed[0].error
    result = ExcelMergeService().merge(
        [bad], tmp_path / "out.xlsx", MergeOptions(mode=MODE_FORMULAS)
    )
    assert result.output is None and not (tmp_path / "out.xlsx").exists()


def test_every_direct_reference_shape_is_redirected(make_xlsx, tmp_path):
    """绝对、整行、整列、区间与两端区间都是直接坐标;只换表名,其余原字面。"""
    formulas = [
        "=明细!$B$2",
        "=明细!B:B",
        "=明细!2:2",
        "=明细!A1:B2",
        "=明细!A1:明细!B2",
        "=SUM(明细!B2:B3)  +   7",
        "=明细!B2\n+1",
        '=1  +   3 & "通过!"',
    ]
    src = make_xlsx("src.xlsx", {"汇总": [[f] for f in formulas], "明细": _detail(120)})
    result = ExcelMergeService().merge(
        [src], tmp_path / "o.xlsx", MergeOptions(naming="prefix", mode=MODE_FORMULAS)
    )
    wb = load_workbook(result.output)
    try:
        got = [wb["src-汇总"].cell(row=i, column=1).value for i in range(1, len(formulas) + 1)]
        assert got == [
            "='src-明细'!$B$2",
            "='src-明细'!B:B",
            "='src-明细'!2:2",
            "='src-明细'!A1:B2",
            "='src-明细'!A1:'src-明细'!B2",
            "=SUM('src-明细'!B2:B3)  +   7",
            "='src-明细'!B2\n+1",
            '=1  +   3 & "通过!"',
        ]
        plan = ExcelMergeService().plan_sheets(
            [src], MergeOptions(naming="prefix", mode=MODE_FORMULAS)
        )[0]
        assert plan[0].note == "重定向 7 处跨表公式"  # 没有引用的公式不计
    finally:
        wb.close()


def test_unbalanced_parenthesis_reports_location_not_raw_error(make_xlsx, tmp_path):
    bad = make_xlsx("bad.xlsx", {"汇总": [["=明细!B2)", "=SUM(A1))"]], "明细": _detail(1)})
    plans, failed = ExcelMergeService().plan_sheets([bad], MergeOptions(mode=MODE_FORMULAS))
    assert plans == []
    assert "汇总!A1 (=明细!B2)" in failed[0].error and "无法解析" in failed[0].error
    assert "pop from" not in failed[0].error and "IndexError" not in failed[0].error
    fine = make_xlsx("fine.xlsx", {"汇总": [["=SUM(A1))"]], "明细": _detail(1)})
    result = ExcelMergeService().merge(
        [fine], tmp_path / "f.xlsx", MergeOptions(mode=MODE_FORMULAS)
    )
    assert result.success


def test_strasse_and_strasse_are_distinct_sheets_even_when_hidden(make_xlsx, tmp_path):
    """Straße 与 Strasse 同在:精确原名各归其主;仅大小写不同且无歧义才回退;隐藏表同理。"""
    sheets = {
        "汇总": [["='Straße'!B2+'Strasse'!B2+STRASSE!C2"]],
        "Straße": _detail(120),
        "Strasse": _detail(620),
    }
    for naming in (NAMING_KEEP, "prefix"):
        src = make_xlsx("f.xlsx", sheets)
        plans, _ = ExcelMergeService().plan_sheets(
            [src], MergeOptions(naming=naming, mode=MODE_FORMULAS)
        )
        assigned = {p.sheet: p.target_name for p in plans}
        assert len(set(assigned.values())) == 3  # 两张表各自独立占名
        ss, se = assigned["Straße"], assigned["Strasse"]
        result = ExcelMergeService().merge(
            [src], tmp_path / f"{naming}.xlsx", MergeOptions(naming=naming, mode=MODE_FORMULAS)
        )
        wb = load_workbook(result.output)
        try:
            ws = wb[assigned["汇总"]]
            assert (
                ws["A1"].value == f"='{ss}'!B2+'{se}'!B2+'{se}'!C2"
            )  # STRASSE 回退到唯一的 Strasse
            first = ws["A1"].value.split("+", 1)[0]
            assert wb[_detail_of(first)]["B2"].value == 120
        finally:
            wb.close()
    hidden = make_xlsx("h.xlsx", sheets)
    wb = load_workbook(hidden)
    wb["Straße"].sheet_state = "hidden"
    wb.save(hidden)
    wb.close()
    plans, failed = ExcelMergeService().plan_sheets([hidden], MergeOptions(mode=MODE_FORMULAS))
    assert plans == [] and "隐藏工作表「Straße」" in failed[0].error
    result = ExcelMergeService().merge(
        [hidden], tmp_path / "inc.xlsx", MergeOptions(mode=MODE_FORMULAS, include_hidden=True)
    )
    assert result.success


def test_case_fallback_refuses_ambiguous_sheets():
    redirector = FormulaRedirector({"Data": "a-Data", "DATA": "a-DATA"})
    with pytest.raises(FormulaRedirectError, match="可能指 「Data」、「DATA」"):
        redirector.redirect("=data!B2", "汇总!A1")
    hidden_only = FormulaRedirector({"汇总": "a-汇总"}, hidden=["Strasse"])
    with pytest.raises(FormulaRedirectError, match="隐藏工作表「Strasse」"):
        hidden_only.redirect("=STRASSE!B2", "A1")  # 大小写回退无歧义:指向隐藏的 Strasse,而非其他表


# ---- 第二轮合成反例:位置游标、两端区间、直接引用范围 ----


def test_text_before_and_between_references_is_preserved_in_workbook(make_xlsx, tmp_path):
    """IF(A1="明细!B2",明细!B2,0):前方与引用之间的相同文字不动,只改引用;两份各归其主。"""
    sheets = {
        "汇总": [
            ["明细!B2"],
            ['=IF(A1="明细!B2",明细!B2,0)'],
            ['="明细!B2"&明细!B2&"明细!B2"&明细!B2'],
        ],
        "明细": _detail(120),
    }
    first = make_xlsx("一分部.xlsx", sheets)
    second = make_xlsx("二分部.xlsx", {**sheets, "明细": _detail(980)})
    options = MergeOptions(naming=NAMING_KEEP, mode=MODE_FORMULAS)

    result = ExcelMergeService().merge([first, second], tmp_path / "合计.xlsx", options)

    assert result.success
    wb = load_workbook(result.output)
    try:
        assert (wb["汇总"]["A2"].value, wb["汇总"]["A3"].value) == (
            '=IF(A1="明细!B2",明细!B2,0)',
            '="明细!B2"&明细!B2&"明细!B2"&明细!B2',
        )
        assert (wb["汇总~2"]["A2"].value, wb["汇总~2"]["A3"].value) == (
            "=IF(A1=\"明细!B2\",'明细~2'!B2,0)",
            "=\"明细!B2\"&'明细~2'!B2&\"明细!B2\"&'明细~2'!B2",
        )
        assert wb["明细~2"]["B2"].value == 980 and wb["汇总~2"]["A1"].value == "明细!B2"
    finally:
        wb.close()


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=SUM('Q1!数据'!A1:'Q1!数据'!A2)", "=SUM('Q1!数据~2'!A1:'Q1!数据~2'!A2)"),
        ("=SUM(title!a1:Title!a2)", "=SUM('Title~2'!a1:'Title~2'!a2)"),
        ("=明细!A1:明细!#REF!", "引用已失效(明细!A1:明细!#REF!)"),
        ("=明细!#REF!", "引用已失效(明细!#REF!)"),
        ("=明细!JPY", "明细!JPY 的 JPY 不是直接的单元格引用"),
        ("=明细!123", "明细!123 的 123 不是直接的单元格引用"),
        ("=#REF!", "引用已失效(#REF!)"),
        ("=_xlfn.INDIRECT(A1)", "INDIRECT 的参数(引用了单元格 A1)"),
        ("=SUM(title!B:Title!D)", "=SUM('Title~2'!B:'Title~2'!D)"),
        ("=SUM(title!$1:Title!$8)", "=SUM('Title~2'!$1:'Title~2'!$8)"),
        ('="#REF!"', '="#REF!"'),
        ('="INDIRECT(A1)"', '="INDIRECT(A1)"'),
        ("=INDIRECT(A1#)", "INDIRECT 的参数(引用了单元格 A1)"),
        ("=SUM(@INDIRECT(A1))", "INDIRECT 的参数(引用了单元格 A1)"),
        (
            "=SUM(明细!$B$2,明细!B:B,明细!2:2,明细!A1:B2)",
            "=SUM('明细~2'!$B$2,'明细~2'!B:B,'明细~2'!2:2,'明细~2'!A1:B2)",
        ),
    ],
)
def test_position_cursor_ranges_and_direct_reference_scope(formula, expected):
    redirector = FormulaRedirector({"明细": "明细~2", "Q1!数据": "Q1!数据~2", "Title": "Title~2"})
    if any(mark in expected for mark in ("不是直接", "INDIRECT 的参数", "引用已失效")):
        with pytest.raises(FormulaRedirectError, match=re.escape(expected)):
            redirector.redirect(formula, "汇总!C2")
    else:
        assert redirector.redirect(formula, "汇总!C2") == expected


def test_plain_local_formulas_skip_the_tokenizer(monkeypatch):
    """不含 ! 也不含 INDIRECT 的本表公式不付 Tokenizer 成本,原样返回。"""
    from file_toolbox.core.excel_merge import formulas

    def boom(formula):
        raise AssertionError(f"不应解析: {formula}")

    monkeypatch.setattr(formulas, "Tokenizer", boom)
    redirector = FormulaRedirector({"汇总": "汇总"})
    assert redirector.redirect("=SUM(A1:B2)  +   1", "A1") == "=SUM(A1:B2)  +   1"
    assert redirector.redirect("=SUM(A1))", "A1") == "=SUM(A1))"
    assert redirector.redirect('="INDIRECT(A1)"', "A1") == '="INDIRECT(A1)"'


def test_line_breaks_and_literal_error_labels_are_not_operators():
    redirector = FormulaRedirector({"备注#REF!": "已改", "明细": "明细~2"})
    formula = "=\"明细!A1\n第二行\"&\n明细!A1\n&'备注#REF!'!A1"
    expected = "=\"明细!A1\n第二行\"&\n'明细~2'!A1\n&'已改'!A1"
    assert redirector.redirect(formula, "汇总!A1") == expected


def test_expanded_formula_rejected_before_copy_and_shorter_name_can_retry(make_xlsx, tmp_path):
    """原式只有 5500 字符，但带前缀达 34100，写入后会无声丢掉 43 项。"""
    original = "=" + "+".join(["A!A1"] * 1100)
    src = make_xlsx("a" * 23 + ".xlsx", {"汇总": [[original]], "A": [[1]]})
    svc = ExcelMergeService()
    plans, failed = svc.plan_sheets([src], FORMULAS)
    result = svc.merge([src], tmp_path / "monthly.xlsx", FORMULAS)
    assert not plans and not result.output and not (tmp_path / "monthly.xlsx").exists()
    assert len(failed) == 1 and failed == result.failed
    assert "汇总!A1" in failed[0].error and "8192" in failed[0].error
    retry = svc.merge(
        [src], tmp_path / "monthly.xlsx", MergeOptions(naming=NAMING_KEEP, mode=MODE_FORMULAS)
    )
    assert retry.success
    with closing(load_workbook(retry.output)) as merged:
        assert merged["汇总"]["A1"].value == original


def test_excel_formula_limit_applies_before_openpyxl_truncation():
    redirector = FormulaRedirector({"表": "新表"})
    base = "=表!B2" + "+0" * 4093
    assert len(redirector.redirect(base, "C1")) == 8192
    with pytest.raises(FormulaRedirectError, match="8192"):
        redirector.redirect(base + "+0", "C1")


@pytest.mark.parametrize(
    "coordinate", ["XFE1", "A1048577", "A0", "A1:$XFE$3", "$XFE:XFF", "$1:1048577"]
)
def test_out_of_bounds_sheet_local_names_are_not_redirected_as_cells(coordinate):
    redirector = FormulaRedirector({"明细": "本月明细"})
    with pytest.raises(FormulaRedirectError, match="定义名称"):
        redirector.redirect(f"=明细!{coordinate}", "B1")
    assert redirector.redirect("=明细!$XFD$1048576", "B1") == "=本月明细!$XFD$1048576"


def test_failure_identifies_source_directory_if_filenames_match(make_xlsx, tmp_path):
    for area in ("东区", "西区"):
        (tmp_path / area).mkdir()
    ok = make_xlsx("东区/月报.xlsx", {"汇总": [["=明细!A1"]], "明细": [[120]]})
    bad = make_xlsx("西区/月报.xlsx", {"汇总": [["=明细!A1"]]}, {"明细": "hidden"})
    svc = ExcelMergeService()
    plans, failed = svc.plan_sheets([ok, bad], FORMULAS)
    result = svc.merge([ok, bad], tmp_path / "归档.xlsx", FORMULAS)
    assert [row.file for row in plans] == [row.file for row in result.sheets] == [str(ok)] * 2
    assert len(failed) == 1 and failed == result.failed
    assert failed[0].file == str(bad) and "汇总!A1" in failed[0].error


def test_quoted_prefix_boundaries_are_legal_and_formulas_follow_assigned_titles(
    make_xlsx, tmp_path
):
    sources = [
        make_xlsx(name, {"汇总": [["='O''Brien'!B2"]], "O'Brien": _detail(120)})
        for name in ("a" * 28 + ".xlsx", "'新.xlsx")
    ]
    result = ExcelMergeService().merge(sources, tmp_path / "out.xlsx", FORMULAS)
    assert result.success
    with closing(load_workbook(result.output)) as merged:
        for name in merged.sheetnames:
            assert not name.startswith("'") and not name.endswith("'")
        for summary, detail in ((0, 1), (2, 3)):
            assert (
                _detail_of(merged.worksheets[summary]["A1"].value)
                == merged.worksheets[detail].title
            )
            assert merged.worksheets[detail]["B2"].value == 120


@pytest.mark.parametrize(
    "expression, local",
    [
        ('INDIRECT("Amount")', False),
        ('INDIRECT("Am"&"ount")', False),
        ("aMOUNT", False),
        ("Amount", True),
        ("SUM(Amount:INDEX(明细!B:B,3))", False),
        ("SUM(INDEX(明细!B:B,2):Amount)", False),
    ],
)
def test_references_to_definitions_are_not_silently_changed_to_zero(tmp_path, expression, local):
    path = tmp_path / "分部.xlsx"
    with closing(Workbook()) as source:
        ws = source.active
        ws.title = "汇总"
        ws["A1"] = f"=IFERROR({expression},0)"
        source.create_sheet("明细")["B2"] = 120
        scope = ws if local else source
        scope.defined_names.add(DefinedName("Amount", attr_text="'明细'!$B$2"))
        source.save(path)
    service = ExcelMergeService()
    plans, failed = service.plan_sheets([path], FORMULAS)
    result = service.merge([path], tmp_path / "归档.xlsx", FORMULAS)
    assert not plans and not result.output and not (tmp_path / "归档.xlsx").exists()
    assert len(failed) == 1 and failed == result.failed
    assert "汇总!A1" in failed[0].error and "定义" in failed[0].error


def test_unused_defined_name_does_not_block_unrelated_formulas(tmp_path):
    path = tmp_path / "分部.xlsx"
    with closing(Workbook()) as source:
        ws = source.active
        ws["A1"] = 120
        ws["B1"] = '=IF("Amount"="Amount",INDIRECT("A"&ROW()),0)'
        ws["C1"] = "=SUM(A1:B1)"
        source.defined_names.add(DefinedName("Amount", attr_text="'Sheet'!$A$1"))
        source.save(path)
    result = ExcelMergeService().merge([path], tmp_path / "归档.xlsx", FORMULAS)
    assert result.success and not result.failed
    with closing(load_workbook(result.output)) as merged:
        assert merged.active["B1"].value == '=IF("Amount"="Amount",INDIRECT("A"&ROW()),0)'
        assert merged.active["C1"].value == "=SUM(A1:B1)"


@pytest.mark.parametrize(
    "reference, hidden",
    [
        ("Sales[Amount]", True),
        ("Sales[Amount]", False),
        ("sALes", False),
        ("Sales:INDEX(明细!B:B,3)", False),
    ],
)
def test_summary_cannot_lose_its_excel_table(tmp_path, reference, hidden):
    path = tmp_path / "营业部.xlsx"
    with closing(Workbook()) as source:
        ws = source.active
        ws.title = "汇总"
        ws["A1"] = f"=IFERROR(SUM({reference}),0)"
        data = source.create_sheet("明细")
        data.append(["Area", "Amount"])
        data.append(["East", 120])
        data.add_table(Table(displayName="Sales", ref="A1:B2"))
        if hidden:
            data.sheet_state = "hidden"
        source.save(path)
    service = ExcelMergeService()
    plans, failures = service.plan_sheets([path], FORMULAS)
    result = service.merge([path], tmp_path / "月报.xlsx", FORMULAS)
    assert not plans and not result.output and not (tmp_path / "月报.xlsx").exists()
    assert len(failures) == 1 and failures == result.failed
    assert "汇总!A1" in failures[0].error and "表格" in failures[0].error


@pytest.mark.parametrize("name", ["INF", "NaN"])
def test_defined_name_looking_like_a_number_is_still_a_reference(tmp_path, name):
    path = tmp_path / "数据.xlsx"
    with closing(Workbook()) as source:
        source.active["A1"] = f"=IFERROR({name},0)"
        source.create_sheet("明细")["B2"] = 120
        source.defined_names.add(DefinedName(name, attr_text="'明细'!$B$2"))
        source.save(path)
    plans, failed = ExcelMergeService().plan_sheets([path], FORMULAS)
    assert not plans and len(failed) == 1 and "定义名称" in failed[0].error


def test_column_range_and_text_are_not_defined_names_or_structured_references(tmp_path):
    path = tmp_path / "数据.xlsx"
    with closing(Workbook()) as source:
        ws = source.active
        ws["A1"] = "=SUM(明细!B:B)+SUM(B:B)"
        ws["A2"] = '="Sales[Amount]"'
        source.create_sheet("明细")["B2"] = 120
        source.defined_names.add(DefinedName("B", attr_text="'明细'!$B$2"))
        source.save(path)
    result = ExcelMergeService().merge([path], tmp_path / "汇总.xlsx", FORMULAS)
    assert result.success and not result.failed
    with closing(load_workbook(result.output)) as merged:
        assert merged.active["A1"].value == "=SUM('数据-明细'!B:B)+SUM(B:B)"
        assert merged.active["A2"].value == '="Sales[Amount]"'


@pytest.mark.parametrize("formula", ["=INDIRECT (B1)", '=IFERROR(INDIRECT  ("明细!B2"),0)'])
def test_space_before_parentheses_cannot_hide_a_dynamic_reference(make_xlsx, formula):
    src = make_xlsx("分部.xlsx", {"汇总": [[formula, "明细!B2"]], "明细": _detail(120)})
    plans, failed = ExcelMergeService().plan_sheets([src], FORMULAS)
    assert not plans and len(failed) == 1
    assert "汇总!A1" in failed[0].error and "INDIRECT" in failed[0].error


def test_table_display_name_is_not_its_internal_key(tmp_path):
    src = tmp_path / "分部.xlsx"
    with closing(Workbook()) as source:
        source.active["A1"] = "=IFERROR(SUM(Sales),0)"
        data = source.create_sheet("明细")
        data.append(["Area", "Amount"])
        data.append(["East", 120])
        data.add_table(Table(name="Internal", displayName="Sales", ref="A1:B2"))
        source.save(src)
    plans, failed = ExcelMergeService().plan_sheets([src], FORMULAS)
    assert not plans and len(failed) == 1 and "表格" in failed[0].error


def test_unused_name_cannot_shadow_a_builtin_sum_call_in_an_imported_workbook(tmp_path):
    src = tmp_path / "分部.xlsx"
    with closing(Workbook()) as source:
        source.active["A1"] = "=SUM(明细!B2:B3)"
        source.create_sheet("明细")["B2"] = 120
        source.defined_names.add(DefinedName("SUM", attr_text="'明细'!$B$2"))
        source.active["A2"] = "=SUM(B2:INDEX(B:B,3))"
        source.defined_names.add(DefinedName("INDEX", attr_text="'明细'!$B$2"))
        source.save(src)
    result = ExcelMergeService().merge([src], tmp_path / "汇总.xlsx", FORMULAS)
    assert result.success
    with closing(load_workbook(result.output)) as merged:
        assert merged.active["A1"].value == "=SUM('分部-明细'!B2:B3)"
        assert merged.active["A2"].value == "=SUM(B2:INDEX(B:B,3))"


@pytest.mark.parametrize("naming", [NAMING_KEEP, "prefix"])
def test_sheet_name_and_link_target_follow_each_source_without_changing_labels(
    make_xlsx, tmp_path, naming
):
    def source(region, amount):
        return make_xlsx(
            region + ".xlsx",
            {
                "汇总": [
                    ['=IF(_xlfn.SHEET("明细")=_xlfn.SHEET(明细!B2),明细!B2,0)'],
                    ['=HYPERLINK("#明细!B2",明细!B2)'],
                    ['=HYPERLINK( "https://example.org/#明细!B2", "#明细!B2")'],
                    ['=HYPERLINK("#B2","本表")'],
                    ['=_xlfn.SHEET("明细")'],
                    ["=HYPERLINK(\"#'O''Brien!'!B2\",\"明细!B2\")"],
                ],
                "明细": _detail(amount),
                "O'Brien!": _detail(amount),
            },
        )

    files = [source("东", 120), source("西", 980)]
    options = MergeOptions(naming=naming, mode=MODE_FORMULAS)
    service = ExcelMergeService()
    plans, failed = service.plan_sheets(files, options)
    result = service.merge(files, tmp_path / "月度.xlsx", options)
    assert not failed and result.success
    assert [plan.target_name for plan in plans] == [s.target_name for s in result.sheets]
    with closing(load_workbook(result.output)) as merged:
        for group, amount in enumerate((120, 980)):
            ws, detail, other = merged.worksheets[3 * group : 3 * group + 3]
            name = detail.title
            direct = name if name == "明细" else f"'{name}'"
            escaped = other.title.replace("'", "''")
            assert ws["A1"].value == (
                f'=IF(_xlfn.SHEET("{name}")=_xlfn.SHEET({direct}!B2),{direct}!B2,0)'
            )
            assert ws["A2"].value == f'=HYPERLINK("#{direct}!B2",{direct}!B2)'
            assert ws["A3"].value == '=HYPERLINK( "https://example.org/#明细!B2", "#明细!B2")'
            assert ws["A4"].value == '=HYPERLINK("#B2","本表")'
            assert ws["A5"].value == f'=_xlfn.SHEET("{name}")'
            assert ws["A6"].value == f'=HYPERLINK("#\'{escaped}\'!B2","明细!B2")'
            assert detail["B2"].value == other["B2"].value == amount


@pytest.mark.parametrize(
    "formula",
    [
        '=_xlfn.SHEET("未收到")',
        '=HYPERLINK("#缺少!B2","查看")',
        '=HYPERLINK("#"&A2,"跳转")',
        '=_xlfn.SHEET("明"&"细")',
    ],
)
def test_missing_or_ambiguous_function_target_is_located_before_writing(make_xlsx, formula):
    src = make_xlsx("月报.xlsx", {"汇总": [[formula], ["明细!B2"]], "明细": _detail(120)})
    plans, failed = ExcelMergeService().plan_sheets([src], FORMULAS)
    assert not plans and len(failed) == 1
    assert "汇总!A1" in failed[0].error and "values" in failed[0].error


@pytest.mark.parametrize(
    "sheet, address",
    [
        ("明细", "明细"),
        ("明!'细", "'明!''细'"),
    ],
)
def test_range_with_a_function_at_either_end_keeps_both_references(
    make_xlsx, tmp_path, sheet, address
):
    formulas = [
        f"=SUM({address}!$B$2:INDEX({address}!B:B,3))",
        f"=SUM(INDEX({address}!B:B,2):{address}!$B$3)",
        f"=SUM(INDEX({address}!B:B,2) :{address}!$B$3)",
        f"=SUM({address}!B2: {address}!B3)",
        f"=SUM(INDEX({address}!B:B,2):INDEX({address}!B:B,3))",
    ]
    src = make_xlsx("财务.xlsx", {"汇总": [formulas], sheet: _detail(120)})
    service = ExcelMergeService()
    plans, failed = service.plan_sheets([src], FORMULAS)
    assert not failed and len(plans) == 2
    result = service.merge([src], tmp_path / "总表.xlsx", FORMULAS)
    assert result.success
    with closing(load_workbook(result.output)) as merged:
        ref = "'" + merged.worksheets[1].title.replace("'", "''") + "'"
        assert [cell.value for cell in merged.worksheets[0][1]] == [
            f"=SUM({ref}!$B$2:INDEX({ref}!B:B,3))",
            f"=SUM(INDEX({ref}!B:B,2):{ref}!$B$3)",
            f"=SUM(INDEX({ref}!B:B,2) :{ref}!$B$3)",
            f"=SUM({ref}!B2: {ref}!B3)",
            f"=SUM(INDEX({ref}!B:B,2):INDEX({ref}!B:B,3))",
        ]


def test_implicit_intersection_is_distinct_from_literal_at_in_sheet_name(tmp_path, make_xlsx):
    expressions = [
        "=@明细!B2:B10+'@明细'!B2",
        "=@'明细 数据'!B2:B10",
        "=+@'O''Brien!'!$B$2:$B$10",
        "=@'@明细'!B2:B10",
        "=_xlfn.SINGLE(明细!B2:B10)",
        '=IF(1, @明细!B2:B10, "@明细!B2")',
        "='@明细'!B2",
    ]
    source = make_xlsx(
        "月报.xlsx",
        {
            "汇总": [[None], expressions],
            "明细": _detail(120),
            "@明细": _detail(980),
            "明细 数据": _detail(248),
            "O'Brien!": _detail(631),
        },
    )
    service = ExcelMergeService()
    plans, failed = service.plan_sheets([source], FORMULAS)
    assert not failed and len(plans) == 5
    result = service.merge([source], tmp_path / "合并.xlsx", FORMULAS)
    assert result.success
    with closing(load_workbook(result.output)) as merged:
        assert [cell.value for cell in merged.worksheets[0][2]] == [
            "=@'月报-明细'!B2:B10+'月报-@明细'!B2",
            "=@'月报-明细 数据'!B2:B10",
            "=+@'月报-O''Brien!'!$B$2:$B$10",
            "=@'月报-@明细'!B2:B10",
            "=_xlfn.SINGLE('月报-明细'!B2:B10)",
            "=IF(1, @'月报-明细'!B2:B10, \"@明细!B2\")",
            "='月报-@明细'!B2",
        ]
        assert merged["月报-明细"]["B2"].value + merged["月报-@明细"]["B2"].value == 1100


def test_implicit_intersection_does_not_fall_back_to_the_at_named_sheet(tmp_path, make_xlsx):
    source = make_xlsx("西区.xlsx", {"汇总": [["=@明细!B2:B10"]], "@明细": _detail(980)})
    result = ExcelMergeService().merge([source], tmp_path / "归档.xlsx", FORMULAS)
    assert not result.output and "明细" in result.failed[0].error


def test_spill_references_keep_the_operator_and_ignore_unused_names(tmp_path):
    path = tmp_path / "月报.xlsx"
    with closing(Workbook()) as source:
        sheet = source.active
        sheet.title = "汇总"
        sheet.append([7])
        sheet.append(
            [
                "=SUM(A1#)",
                "=SUM(A1#)+明细!B2",
                "=SUM('单#'!$B$2#)+@明细!B2#",
                '=IFERROR(SUM(明细!B2#),"@明细!B2#")',
                "=SUM(_xlfn.ANCHORARRAY(明细!B2))",
                "=IFERROR(明细!B2#, #N/A)",
            ]
        )
        source.create_sheet("明细")["B2"] = 120
        source.create_sheet("单#")["B2"] = 980
        source.defined_names.add(DefinedName("Amount", attr_text="'明细'!$B$2"))
        source.save(path)
    service = ExcelMergeService()
    plans, failed = service.plan_sheets([path], FORMULAS)
    assert not failed and len(plans) == 3
    result = service.merge([path], tmp_path / "归档.xlsx", FORMULAS)
    assert result.success
    with closing(load_workbook(result.output)) as merged:
        assert [cell.value for cell in merged.worksheets[0][2]] == [
            "=SUM(A1#)",
            "=SUM(A1#)+'月报-明细'!B2",
            "=SUM('月报-单#'!$B$2#)+@'月报-明细'!B2#",
            "=IFERROR(SUM('月报-明细'!B2#),\"@明细!B2#\")",
            "=SUM(_xlfn.ANCHORARRAY('月报-明细'!B2))",
            "=IFERROR('月报-明细'!B2#, #N/A)",
        ]


@pytest.mark.parametrize(
    ("formula", "reason"),
    [
        ("=SUM(明细!B2#)+#REF!", "引用已失效"),
        ("=SUM(A1#)+Amount", "定义名称"),
        ("=SUM(缺失!B2#)", "不存在的工作表「缺失」"),
    ],
)
def test_spill_does_not_hide_invalid_references(formula, reason):
    with pytest.raises(FormulaRedirectError, match=reason):
        FormulaRedirector({"明细": "月报-明细"}).redirect(formula, "汇总!A2", frozenset({"amount"}))
