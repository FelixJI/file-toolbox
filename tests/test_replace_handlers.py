"""Word/Excel 替换处理器纯逻辑方法的单元测试。

覆盖文本匹配计数和 Excel 查找/替换的调用参数，在未安装 Office 的环境也可运行。
Task142 后构造函数无参(不再注入 PID 回调),直接构造不触发任何 COM/
Office 依赖。
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from file_toolbox.core.batch_replace.handlers.excel_handler import ExcelHandler
from file_toolbox.core.batch_replace.handlers.word_handler import WordHandler
from file_toolbox.core.batch_replace.types import count_text_matches

SIMPLE = "simple_replace"
REGEX = "regex_replace"


def _word() -> WordHandler:
    """构造 WordHandler(无参构造,无 COM 副作用)。"""
    return WordHandler()


def _excel() -> ExcelHandler:
    """构造 ExcelHandler(无参构造,无 COM 副作用)。"""
    return ExcelHandler()


# ---------------------------------------------------------------------------
# 简单文本匹配计数
# ---------------------------------------------------------------------------


def test_word_count_simple_multiple_matches():
    h = _word()
    n = h._count_matches_in_text(
        "hello hello world",
        [{"type": SIMPLE, "params": {"find": "hello"}}],
    )
    assert n == 2


def test_word_count_simple_single_match():
    h = _word()
    assert h._count_matches_in_text("abc", [{"type": SIMPLE, "params": {"find": "b"}}]) == 1


def test_word_count_simple_no_match():
    h = _word()
    assert (
        h._count_matches_in_text("nothing here", [{"type": SIMPLE, "params": {"find": "zzz"}}]) == 0
    )


# ---------------------------------------------------------------------------
# 大小写敏感 / 不敏感
# ---------------------------------------------------------------------------


def test_word_count_case_insensitive_default():
    """默认 case_sensitive=False:大小写不敏感。"""
    h = _word()
    n = h._count_matches_in_text(
        "Hello HELLO hello",
        [{"type": SIMPLE, "params": {"find": "hello"}}],
    )
    assert n == 3


def test_word_count_case_sensitive():
    """case_sensitive=True:只计精确大小写匹配。"""
    h = _word()
    n = h._count_matches_in_text(
        "Hello HELLO hello",
        [{"type": SIMPLE, "params": {"find": "Hello", "case_sensitive": True}}],
    )
    assert n == 1


# ---------------------------------------------------------------------------
# 正则模式
# ---------------------------------------------------------------------------


def test_word_count_regex_digits():
    h = _word()
    n = h._count_matches_in_text(
        "a1 b2 c3",
        [{"type": REGEX, "params": {"pattern": r"\d"}}],
    )
    assert n == 3


def test_word_count_regex_year_pattern():
    h = _word()
    n = h._count_matches_in_text(
        "2023 2024 2025",
        [{"type": REGEX, "params": {"pattern": r"\d{4}"}}],
    )
    assert n == 3


def test_word_count_regex_ignore_case():
    """ignore_case=True:正则带 IGNORECASE 标志。"""
    h = _word()
    n = h._count_matches_in_text(
        "Foo FOO foo",
        [{"type": REGEX, "params": {"pattern": "foo", "ignore_case": True}}],
    )
    assert n == 3


def test_word_count_regex_case_sensitive_default():
    """默认 ignore_case=False:正则区分大小写。"""
    h = _word()
    n = h._count_matches_in_text(
        "Foo FOO foo",
        [{"type": REGEX, "params": {"pattern": "foo"}}],
    )
    assert n == 1


def test_word_count_regex_no_match():
    h = _word()
    assert h._count_matches_in_text("abc", [{"type": REGEX, "params": {"pattern": r"\d"}}]) == 0


# ---------------------------------------------------------------------------
# 边界情况:空 find / 坏正则 / 未知类型(与源码行为一致)
# ---------------------------------------------------------------------------


def test_word_count_empty_find_skipped():
    """空 find 字符串 → find_text 为假 → 该操作跳过,贡献 0。"""
    h = _word()
    assert h._count_matches_in_text("hello", [{"type": SIMPLE, "params": {"find": ""}}]) == 0


def test_word_count_empty_pattern_skipped():
    """空正则 pattern → 跳过,贡献 0。"""
    h = _word()
    assert h._count_matches_in_text("hello", [{"type": REGEX, "params": {"pattern": ""}}]) == 0


def test_word_count_bad_regex_returns_zero():
    """无效正则触发 re.error → 被 except 捕获,贡献 0(不抛异常)。"""
    h = _word()
    assert h._count_matches_in_text("abc", [{"type": REGEX, "params": {"pattern": "("}}]) == 0


def test_word_count_bad_regex_ignore_case_returns_zero():
    """无效正则 + ignore_case 同样被吞掉,返回 0。"""
    h = _word()
    assert (
        h._count_matches_in_text(
            "abc", [{"type": REGEX, "params": {"pattern": "(", "ignore_case": True}}]
        )
        == 0
    )


def test_word_count_unknown_op_type_ignored():
    """未知操作类型 → 两分支都不命中,贡献 0。"""
    h = _word()
    assert h._count_matches_in_text("hello", [{"type": "bogus", "params": {"find": "x"}}]) == 0


def test_word_count_missing_params_key():
    """操作 dict 缺 params 键 → params={},find 默认 '' → 贡献 0。"""
    h = _word()
    assert h._count_matches_in_text("hello", [{"type": SIMPLE}]) == 0


def test_word_count_empty_operations():
    """空操作列表 → 0。"""
    h = _word()
    assert h._count_matches_in_text("hello", []) == 0


# ---------------------------------------------------------------------------
# 多操作累加
# ---------------------------------------------------------------------------


def test_word_count_multiple_operations_summed():
    """多个操作的总匹配数应累加。"""
    h = _word()
    n = h._count_matches_in_text(
        "hello world 2024",
        [
            {"type": SIMPLE, "params": {"find": "hello"}},
            {"type": SIMPLE, "params": {"find": "o"}},  # 出现在 hello & world = 2
            {"type": REGEX, "params": {"pattern": r"\d{4}"}},
        ],
    )
    assert n == 1 + 2 + 1


# ===========================================================================
# ExcelHandler:同样覆盖(其 _count_matches_in_text 逻辑与 Word 完全一致,
# 但属独立实现,需分别测试以防止回归漂移)
# ===========================================================================


def test_excel_simple_replace_uses_literal_text_in_preview_cells_and_headers():
    replacement = r"C:\data\1"
    operation = {"type": SIMPLE, "params": {"find": "A~*?", "replace": replacement}}
    handler = _excel()
    assert handler._count_matches_in_text("A~*? 和 a~*?，保留 A~xyz", [operation]) == 2

    sheet = Mock()
    sheet.UsedRange.HasFormula = False
    sheet.UsedRange.Value = (("A~*? / A~xyz", "a~*? A~*?"), (None, 42))
    sheet.PageSetup = SimpleNamespace(LeftHeader="A~*? / A~xyz")
    assert handler._execute_operation(SimpleNamespace(Worksheets=[sheet]), operation) == 3
    sheet.UsedRange.FindNext.assert_not_called()
    assert sheet.Cells.Replace.call_args.kwargs["What"] == "A~~~*~?"
    assert sheet.Cells.Replace.call_args.kwargs["Replacement"] == replacement
    assert sheet.PageSetup.LeftHeader == replacement + " / A~xyz"


def test_excel_count_case_insensitive_default():
    h = _excel()
    n = h._count_matches_in_text(
        "Hello HELLO hello",
        [{"type": SIMPLE, "params": {"find": "hello"}}],
    )
    assert n == 3


def test_excel_count_case_sensitive():
    h = _excel()
    n = h._count_matches_in_text(
        "Hello HELLO hello",
        [{"type": SIMPLE, "params": {"find": "Hello", "case_sensitive": True}}],
    )
    assert n == 1


def test_excel_count_regex_digits():
    h = _excel()
    assert h._count_matches_in_text("a1 b2", [{"type": REGEX, "params": {"pattern": r"\d"}}]) == 2


def test_excel_count_regex_ignore_case():
    h = _excel()
    n = h._count_matches_in_text(
        "Foo FOO foo",
        [{"type": REGEX, "params": {"pattern": "foo", "ignore_case": True}}],
    )
    assert n == 3


def test_excel_count_empty_find_skipped():
    h = _excel()
    assert h._count_matches_in_text("hello", [{"type": SIMPLE, "params": {"find": ""}}]) == 0


def test_excel_count_bad_regex_returns_zero():
    h = _excel()
    assert h._count_matches_in_text("abc", [{"type": REGEX, "params": {"pattern": "("}}]) == 0


def test_excel_count_unknown_op_type_ignored():
    h = _excel()
    assert h._count_matches_in_text("hello", [{"type": "bogus", "params": {"find": "x"}}]) == 0


def test_excel_count_empty_operations():
    h = _excel()
    assert h._count_matches_in_text("hello", []) == 0


def test_excel_count_multiple_operations_summed():
    h = _excel()
    n = h._count_matches_in_text(
        "hello world 2024",
        [
            {"type": SIMPLE, "params": {"find": "hello"}},
            {"type": REGEX, "params": {"pattern": r"\d{4}"}},
        ],
    )
    assert n == 2  # 1 + 1


# ===========================================================================
# count_text_matches:共享函数(types.py)直接单测。
# 三个 handler 委托至此,故这里覆盖核心口径 + 边界,保证去重后行为不变。
# ===========================================================================


def test_count_text_matches_empty_operations():
    """空操作列表 → 0。"""
    assert count_text_matches("anything", []) == 0


def test_count_text_matches_empty_content():
    """空文本 → 0。"""
    assert count_text_matches("", [{"type": SIMPLE, "params": {"find": "x"}}]) == 0


def test_count_text_matches_simple_case_sensitive():
    """simple_replace + case_sensitive=True:只计精确大小写命中,多次累加。"""
    n = count_text_matches(
        "Foo foo Foo",
        [{"type": SIMPLE, "params": {"find": "Foo", "case_sensitive": True}}],
    )
    assert n == 2


def test_count_text_matches_simple_case_insensitive():
    """simple_replace 默认 case_sensitive=False:lower() 后计数,跨大小写命中。"""
    n = count_text_matches(
        "Hello HELLO hello",
        [{"type": SIMPLE, "params": {"find": "hello"}}],
    )
    assert n == 3


def test_count_text_matches_simple_empty_find_skipped():
    """simple_replace 空 find → 跳过,贡献 0。"""
    assert count_text_matches("hello", [{"type": SIMPLE, "params": {"find": ""}}]) == 0


def test_count_text_matches_regex_multiple():
    """regex_replace:re.finditer 多次命中。"""
    assert count_text_matches("a1 b2 c3", [{"type": REGEX, "params": {"pattern": r"\d"}}]) == 3


def test_count_text_matches_regex_ignore_case():
    """regex_replace + ignore_case=True:re.IGNORECASE 跨大小写命中。"""
    n = count_text_matches(
        "Foo FOO foo",
        [{"type": REGEX, "params": {"pattern": "foo", "ignore_case": True}}],
    )
    assert n == 3


def test_count_text_matches_regex_case_sensitive_default():
    """regex_replace 默认 ignore_case=False:正则区分大小写。"""
    assert (
        count_text_matches(
            "Foo FOO foo",
            [{"type": REGEX, "params": {"pattern": "foo"}}],
        )
        == 1
    )


def test_count_text_matches_regex_empty_pattern_skipped():
    """regex_replace 空 pattern → 跳过,贡献 0。"""
    assert count_text_matches("hello", [{"type": REGEX, "params": {"pattern": ""}}]) == 0


def test_count_text_matches_bad_regex_returns_zero():
    """非法正则触发 re.error → 被 except 捕获,贡献 0(不抛异常)。"""
    assert count_text_matches("abc", [{"type": REGEX, "params": {"pattern": "("}}]) == 0


def test_count_text_matches_bad_regex_ignore_case_returns_zero():
    """非法正则 + ignore_case 同样被吞掉,返回 0。"""
    assert (
        count_text_matches(
            "abc",
            [{"type": REGEX, "params": {"pattern": "(", "ignore_case": True}}],
        )
        == 0
    )


def test_count_text_matches_unknown_op_type_ignored():
    """未知操作类型 → 两分支都不命中,贡献 0。"""
    assert count_text_matches("hello", [{"type": "bogus", "params": {"find": "x"}}]) == 0


def test_count_text_matches_simple_find_with_regex_metachars_is_literal():
    """simple_replace 的 find 含正则元字符时按字面量计数(锁定 simple vs regex 语义边界)。

    simple_replace 用 str.count(find)(字面量),regex_replace 用 re.finditer(正则)。
    find="." 应作字面量计 2(出现两次),而非正则"任意字符";find="(" 同样字面量
    (若误用 re.findall(find) 会抛 re.error)。锁定此差异:一旦有人"优化"把 simple
    也改成 re.escape+finditer 或反向误用,计数口径会静默偏移,影响 word/excel/text
    三个 handler 的一致性契约。
    """
    # find="." → 字面量计 2,而非正则的 5(任意字符)
    assert count_text_matches("a.b.c", [{"type": SIMPLE, "params": {"find": "."}}]) == 2
    # find="(" → 字面量计 2(正则下 "(" 会 re.error)
    assert count_text_matches("a(b(", [{"type": SIMPLE, "params": {"find": "("}}]) == 2


def test_count_text_matches_regex_dot_matches_any_char():
    """regex_replace 的 pattern="." 当元字符(任意字符)计 5(与上一条 simple 形成对比)。

    同一内容 "a.b.c" 下:simple find="." 字面量计 2,regex pattern="." 计 5。
    两条测试共同锁定 simple/regex 对元字符的不同语义。
    """
    assert count_text_matches("a.b.c", [{"type": REGEX, "params": {"pattern": "."}}]) == 5


def test_count_text_matches_missing_params_key():
    """操作 dict 缺 params 键 → params={},find 默认 '' → 贡献 0。"""
    assert count_text_matches("hello", [{"type": SIMPLE}]) == 0


def test_count_text_matches_mixed_operations_summed():
    """多操作混合(simple + simple + regex)总匹配数应累加。"""
    n = count_text_matches(
        "hello world 2024",
        [
            {"type": SIMPLE, "params": {"find": "hello"}},
            {"type": SIMPLE, "params": {"find": "o"}},  # 出现在 hello & world = 2
            {"type": REGEX, "params": {"pattern": r"\d{4}"}},
        ],
    )
    assert n == 1 + 2 + 1


def _mock_batch_session(monkeypatch):
    from file_toolbox.core.batch_replace import office_rules

    monkeypatch.setattr(office_rules, "ComSession", MagicMock)
    monkeypatch.setattr(office_rules, "disable_screen_updating", lambda *a: None)
    monkeypatch.setattr(office_rules, "dispose_office_app", lambda *a, **kw: None)


@pytest.mark.parametrize("kind", ["word", "excel"])
def test_failed_rule_closes_without_saving_then_continues_the_next_file(
    kind, monkeypatch, tmp_path
):
    from file_toolbox.core.batch_replace.handlers import excel_handler, word_handler

    module = word_handler if kind == "word" else excel_handler
    suffix = ".docx" if kind == "word" else ".xlsx"
    handler = _word() if kind == "word" else _excel()
    first, second = tmp_path / f"第一份{suffix}", tmp_path / f"第二份{suffix}"
    for path in (first, second):
        path.touch()
    preview, failed, good = MagicMock(), MagicMock(), MagicMock()
    opened = iter((preview, failed, preview, good))
    monkeypatch.setattr(module, "init_office_app", lambda _id: MagicMock())
    _mock_batch_session(monkeypatch)
    if kind == "word":
        monkeypatch.setattr(word_handler, "open_office_document", lambda *a, **kw: next(opened))
        monkeypatch.setattr(handler, "_extract_all_text", lambda _: "甲")
    else:
        monkeypatch.setattr(excel_handler, "open_batch_workbook", lambda *a, **kw: next(opened))
        monkeypatch.setattr(excel_handler, "_workbook_cells", lambda _: ["甲"])

    def apply(document, op, *args, **kwargs):
        if document is failed and op["params"]["find"] == "乙":
            raise RuntimeError("无法替换该区域")
        return 1

    monkeypatch.setattr(handler, "_execute_operation", apply)
    rules = [
        {"type": SIMPLE, "params": {"find": "甲", "replace": "乙"}},
        {"type": SIMPLE, "params": {"find": "乙", "replace": "丙"}},
    ]
    result = handler.batch_replace([first, second], rules)
    failed.Save.assert_not_called()
    failed.Close.assert_called_once_with(False)
    good.Save.assert_called_once_with()
    assert result["success_count"] == 1 and result["total_replacements"] == 2
    assert len(result["errors"]) == 1
    issue = result["errors"][0]
    assert str(first) in issue and "第 2 条" in issue and "无法替换该区域" in issue


def test_word_story_write_failure_reaches_the_batch_instead_of_saving_partial_results():
    document = MagicMock()
    document.Content.Text = "甲"
    document.Content.Find.Execute.side_effect = RuntimeError("只读区域")
    with pytest.raises(RuntimeError, match="只读区域"):
        _word()._execute_operation(
            document, {"type": SIMPLE, "params": {"find": "甲", "replace": "乙"}}
        )


@pytest.mark.parametrize("kind", [SIMPLE, REGEX])
def test_excel_edits_only_matching_text_constants_in_mixed_ranges(kind):
    formula = SimpleNamespace(Value="甲", HasFormula=True)
    text = SimpleNamespace(Value="甲", HasFormula=False)
    plain = SimpleNamespace(Value="其他", HasFormula=False)
    cells = [formula, text, plain]
    area = Mock()
    area.Rows.Count, area.Columns.Count = 1, len(cells)
    area.HasFormula = None
    area.Value = (tuple(cell.Value for cell in cells),)
    area.Cells.side_effect = lambda row, col: cells[col - 1]
    sheet = SimpleNamespace(UsedRange=area, Cells=Mock(), PageSetup=SimpleNamespace())
    key = "find" if kind == SIMPLE else "pattern"
    operation = {"type": kind, "params": {key: "甲", "replace": "乙"}}
    count = _excel()._execute_operation(SimpleNamespace(Worksheets=[sheet]), operation)
    assert [cell.Value for cell in cells] == ["甲", "乙", "其他"]
    assert count == 1
    sheet.Cells.Replace.assert_not_called()
    assert area.Cells.call_count == 2  # 未命中的单元格无需跨进程取对象。


@pytest.mark.parametrize("value", [2024.0, Decimal("2024.0000")])
def test_excel_simple_replace_targets_numeric_constant_but_skips_numeric_formula(value):
    number = Mock(HasFormula=False)
    formula = Mock(HasFormula=True)
    area = Mock(HasFormula=None, Value=((value, 2024.0, 42.0),))
    area.Cells.side_effect = lambda row, col: (number, formula)[col - 1]
    sheet = SimpleNamespace(UsedRange=area, Cells=Mock(), PageSetup=SimpleNamespace())
    operation = {"type": SIMPLE, "params": {"find": "2024", "replace": "2025"}}
    count = _excel()._execute_operation(SimpleNamespace(Worksheets=[sheet]), operation)
    assert count == 1
    number.Replace.assert_called_once()
    formula.Replace.assert_not_called()
    sheet.Cells.Replace.assert_not_called()


def _workbook(monkeypatch, sheet):
    from file_toolbox.core.batch_replace.handlers import excel_handler

    book = MagicMock()
    book.Worksheets = [sheet]
    monkeypatch.setattr(excel_handler, "ComSession", MagicMock)
    monkeypatch.setattr(excel_handler, "init_office_app", lambda _: MagicMock())
    monkeypatch.setattr(excel_handler, "open_batch_workbook", lambda *a, **kw: book)
    _mock_batch_session(monkeypatch)
    monkeypatch.setattr(excel_handler, "dispose_office_app", lambda *a, **kw: None)
    return book


@pytest.mark.parametrize(
    ("pattern", "estimate"),
    [(r"^甲$", 1), (r"甲\n乙", 0), (r"^季度$", 0), (r"^多\n行$", 1)],
)
def test_excel_preview_and_execution_match_within_each_cell(
    tmp_path, monkeypatch, pattern, estimate
):
    from file_toolbox.core.batch_replace.service import ContentReplaceService

    path = tmp_path / "明细.xlsx"
    path.touch()
    values = ("其他", "甲", "乙", "多\n行")
    cells = [SimpleNamespace(Value=value, HasFormula=False) for value in values]
    area = Mock(HasFormula=False, Value=(values,))
    area.Cells.side_effect = lambda row, col: cells[col - 1]
    layout = SimpleNamespace(LeftHeader="季度")
    book = _workbook(monkeypatch, SimpleNamespace(UsedRange=area, PageSetup=layout))
    rules = [{"type": REGEX, "params": {"pattern": pattern, "replace": "已改"}}]
    service = ContentReplaceService()
    try:
        row = service.preview_replace([path], rules)[path]
        result = service.execute_replace([path], rules, keep_backup=False)
    finally:
        service.close(strict=True)

    assert row["estimated"] and not row["failed"]
    assert (row["match_count"], result) == (estimate, (estimate, estimate, []))
    assert [cell.Value for cell in cells].count("已改") == estimate
    # Excel 以单元格筛选整份工作簿，普通页眉页脚只随正文处理。
    assert layout.LeftHeader == "季度"
    assert book.Save.call_count == estimate


def test_formula_result_without_editable_match_does_not_save_or_upgrade(tmp_path, monkeypatch):
    source = tmp_path / "公式.xls"
    source.write_bytes(b"original")
    area = Mock(HasFormula=True, Value="甲")
    area.Cells.return_value.HasFormula = True
    sheet = SimpleNamespace(Name="表1", UsedRange=area, PageSetup=SimpleNamespace(LeftHeader="甲"))
    book = _workbook(monkeypatch, sheet)
    book.FileFormat = 56
    book.Saved = False  # 打开时重算了公式，不能用这个标志判断正文已写入。
    book.ReadOnly = book.MultiUserEditing = book.HasPassword = book.WriteReserved = False
    rules = [{"type": SIMPLE, "params": {"find": "甲", "replace": "乙"}}]
    result = _excel().batch_replace([source], rules, upgrade_format=True)
    assert result == {"success_count": 0, "total_replacements": 0, "errors": []}
    book.Save.assert_not_called()
    book.SaveCopyAs.assert_not_called()
    book.SaveAs.assert_not_called()
    assert source.read_bytes() == b"original" and not source.with_suffix(".xlsx").exists()


def test_excel_does_not_count_rejected_native_matches_as_replacements():
    sheet = MagicMock()
    sheet.UsedRange.HasFormula = False
    sheet.UsedRange.Value = "ABC ABC"
    sheet.Cells.Replace.return_value = False
    sheet.Application.ExecuteExcel4Macro.return_value = ""
    op = {"type": SIMPLE, "params": {"find": "ABC", "replace": "XYZ"}}
    assert _excel()._execute_operation(SimpleNamespace(Worksheets=[sheet]), op) == 0
