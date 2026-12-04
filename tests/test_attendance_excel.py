"""Microsoft Excel COM adapter 控制流测试，不启动真实 Excel。"""

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from file_toolbox.core.attendance.excel import (
    ANOMALY_HIGHLIGHT_COLOR,
    ExcelComAdapter,
    _copy_worksheet,
    _order_roster_group_sheets,
    _prepare_group_sheets,
    _write_column,
)
from file_toolbox.core.attendance.types import (
    AttendanceAnomaly,
    AttendancePlan,
    AttendancePreview,
    CellMapping,
    CellRef,
    EmployeeAttendance,
    GroupSheetConfig,
    PreparedAttendance,
    PreparedGroup,
    PreparedPostAction,
    RosterConfig,
    RosterEmployee,
    RosterLayout,
    SourceAttendance,
    SourceLayout,
    TargetLayout,
)


@pytest.fixture(autouse=True)
def _reset_office_kind_evidence():
    """隔离 EngineManager 类级 kind 证据/双套件 memo。

    会话成功会登记能力证据(P5),不重置会泄入其它文件的预筛/展示断言。
    """
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager

    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}
    yield
    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}


def _plan() -> AttendancePlan:
    return AttendancePlan(
        name="市场部",
        template_path=Path("template.xlsx"),
        source=SourceLayout(
            "Sheet1", CellRef.parse("A2"), CellRef.parse("C2"), CellRef.parse("G2")
        ),
        target=TargetLayout(
            "出勤明细", CellRef.parse("C7"), CellRef.parse("D7"), "考勤汇总表", CellRef.parse("C8")
        ),
        mappings=(CellMapping("出勤明细", CellRef.parse("A3"), "x"),),
    )


def _cell(*, value=None, formula="", merged=False):
    cell = MagicMock()
    cell.Value = value
    cell.Formula = formula
    cell.MergeCells = merged
    cell.MergeArea.Row = 1
    cell.MergeArea.Column = 1
    return cell


def _patch_excel(monkeypatch, workbook):
    # Workbooks.Count = 0:Task142 后 Quit 由 dispose_office_app 门控,只有空集合的
    # 专属应用才退出;fake 必须显式声明“本次工作簿已 Close、集合已清空”。
    app = MagicMock()
    app.Workbooks.Count = 0
    app.Workbooks.Open.return_value = workbook
    monkeypatch.setattr(
        "file_toolbox.core.attendance.excel.init_isolated_office_app", lambda prog_id: app
    )
    return app


def test_excel_session_success_records_office_evidence(monkeypatch, tmp_path):
    """P5 回归:隔离 Excel 会话 Dispatch 成功 → 能力层登记 kind=excel 已验证。"""
    from file_toolbox.core.attendance import excel as excel_module
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager

    _patch_excel(monkeypatch, MagicMock())
    book = tmp_path / "source.xlsx"
    book.write_bytes(b"fixture")
    with excel_module._excel_workbook(book, read_only=True):
        assert EngineManager._verified_kinds == {"excel": "office"}


def _prepared(
    source: SourceAttendance,
    symbols: tuple[tuple[str, ...], ...],
    day_count: int,
    mappings: tuple[tuple[str, CellRef, str], ...] = (),
    anomalies: tuple[AttendanceAnomaly, ...] = (),
    post_actions: tuple[PreparedPostAction, ...] = (),
) -> PreparedAttendance:
    return PreparedAttendance(
        groups=(
            PreparedGroup(
                "",
                source,
                symbols,
                "出勤明细",
                "考勤汇总表",
                mappings,
                anomalies,
                post_actions,
            ),
        ),
        preview=AttendancePreview(
            len(source.employees),
            day_count,
            max(0, len(source.employees) - 15),
            day_count - 30,
            {},
            (),
        ),
        global_mapping_values=(),
    )


def test_validate_template_checks_target_sheets_and_formula(monkeypatch, tmp_path):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail.Cells.return_value = _cell(value=1)
    summary.Cells.return_value = _cell(formula='=COUNTIF(出勤明细!D7:AG7,"√")')
    workbook = MagicMock()
    sheets = {"出勤明细": detail, "考勤汇总表": summary, 1: detail, 2: summary}
    detail.Name = "出勤明细"
    summary.Name = "考勤汇总表"
    workbook.Worksheets.Count = 2
    workbook.Worksheets.side_effect = sheets.__getitem__
    app = _patch_excel(monkeypatch, workbook)

    ExcelComAdapter().validate_template(tmp_path / "template.xlsx", plan)

    app.Workbooks.Open.assert_called_once()
    workbook.Close.assert_called_once_with(SaveChanges=False)
    app.Quit.assert_called_once_with()


def test_validate_template_rejects_wrong_date_header(monkeypatch, tmp_path):
    plan = _plan()
    detail = MagicMock()
    detail.Name = "出勤明细"
    summary = MagicMock()
    summary.Name = "考勤汇总表"
    detail.Cells.return_value = _cell(value="日期")
    summary.Cells.return_value = _cell(formula="=COUNTIF(A1:A2,1)")
    workbook = MagicMock()
    workbook.Worksheets.Count = 2
    workbook.Worksheets.side_effect = {
        "出勤明细": detail,
        "考勤汇总表": summary,
        1: detail,
        2: summary,
    }.__getitem__
    _patch_excel(monkeypatch, workbook)

    with pytest.raises(ValueError, match="日期区域"):
        ExcelComAdapter().validate_template(tmp_path / "template.xlsx", plan)
    workbook.Close.assert_called_once_with(SaveChanges=False)


def test_validate_template_checks_each_existing_roster_sheet_pair(monkeypatch, tmp_path):
    plan = replace(
        _plan(),
        roster=RosterConfig(
            Path("roster.xlsx"),
            RosterLayout(
                "Sheet1",
                CellRef.parse("A1"),
                CellRef.parse("B1"),
                CellRef.parse("C1"),
                CellRef.parse("D1"),
            ),
        ),
        group_sheet_configs=(
            GroupSheetConfig("盛世金源", "出勤明细-劳务", "考勤汇总表-劳务", "劳务"),
        ),
    )
    base_detail = MagicMock()
    base_summary = MagicMock()
    labor_detail = MagicMock()
    labor_summary = MagicMock()
    for detail in (base_detail, labor_detail):
        detail.Cells.return_value = _cell(value=1)
    for summary in (base_summary, labor_summary):
        summary.Cells.return_value = _cell(formula="=COUNTIF(A1:A2,1)")
    sheets = {
        "出勤明细": base_detail,
        "考勤汇总表": base_summary,
        "出勤明细-劳务": labor_detail,
        "考勤汇总表-劳务": labor_summary,
        1: base_detail,
        2: base_summary,
        3: labor_detail,
        4: labor_summary,
    }
    for name, sheet in (
        ("出勤明细", base_detail),
        ("考勤汇总表", base_summary),
        ("出勤明细-劳务", labor_detail),
        ("考勤汇总表-劳务", labor_summary),
    ):
        sheet.Name = name
    workbook = MagicMock()
    workbook.Worksheets.Count = 4
    workbook.Worksheets.side_effect = sheets.__getitem__
    _patch_excel(monkeypatch, workbook)

    ExcelComAdapter().validate_template(tmp_path / "template.xlsx", plan)

    labor_detail.Cells.assert_called_once()
    labor_summary.Cells.assert_called_once()


def test_validate_template_accepts_base_sheets_for_roster_groups(monkeypatch, tmp_path):
    plan = replace(
        _plan(),
        roster=RosterConfig(
            Path("roster.xlsx"),
            RosterLayout(
                "Sheet1",
                CellRef.parse("A1"),
                CellRef.parse("B1"),
                CellRef.parse("C1"),
                CellRef.parse("D1"),
            ),
        ),
        group_sheet_configs=(
            GroupSheetConfig("盛世金源", "出勤明细-劳务", "考勤汇总表-劳务", "劳务"),
        ),
    )
    detail = MagicMock()
    detail.Name = "出勤明细"
    detail.Cells.return_value = _cell(value=1)
    summary = MagicMock()
    summary.Name = "考勤汇总表"
    summary.Cells.return_value = _cell(formula="=COUNTIF(A1:A2,1)")
    sheets = {1: detail, 2: summary, "出勤明细": detail, "考勤汇总表": summary}

    def get_sheet(name):
        if name in sheets:
            return sheets[name]
        raise RuntimeError("工作表不存在")

    workbook = MagicMock()
    workbook.Worksheets.Count = 2
    workbook.Worksheets.side_effect = get_sheet
    _patch_excel(monkeypatch, workbook)

    sheet_names = ExcelComAdapter().validate_template(tmp_path / "template.xlsx", plan)

    assert sheet_names == ("出勤明细", "考勤汇总表")
    workbook.Close.assert_called_once_with(SaveChanges=False)


def test_read_source_uses_configured_offsets_and_stops_at_blank_name(monkeypatch, tmp_path):
    plan = replace(
        _plan(),
        source=replace(_plan().source, attendance_group_start=CellRef.parse("B2")),
    )
    values = {
        (2, 1): "张三",
        (2, 2): "售后组",
        (2, 3): "市场部",
        (2, 4): 1.5,
        (2, 5): 2,
        (2, 6): None,
        (2, 7): "正常",
        (2, 8): "出差",
        (3, 1): "",
    }
    sheet = MagicMock()
    sheet.Cells.side_effect = lambda row, col: _cell(value=values.get((row, col)))
    workbook = MagicMock()
    workbook.Worksheets.return_value = sheet
    app = _patch_excel(monkeypatch, workbook)

    source = ExcelComAdapter().read_source(tmp_path / "source.xlsx", plan.source, 2)

    assert source.department == "市场部"
    assert source.employees[0].records == ("正常", "出差")
    assert source.employees[0].overtime_hours == (1.5, 2, "")
    assert source.employees[0].attendance_group == "售后组"
    workbook.Worksheets.assert_called_once_with("Sheet1")
    workbook.Close.assert_called_once_with(SaveChanges=False)
    app.Quit.assert_called_once_with()


def test_read_source_preserves_multiple_departments_for_roster_reconciliation(
    monkeypatch, tmp_path
):
    plan = _plan()
    values = {(2, 1): "张三", (2, 3): "A", (3, 1): "李四", (3, 3): "B", (4, 1): ""}
    sheet = MagicMock()
    sheet.Cells.side_effect = lambda row, col: _cell(value=values.get((row, col)))
    workbook = MagicMock()
    workbook.Worksheets.return_value = sheet
    _patch_excel(monkeypatch, workbook)

    source = ExcelComAdapter().read_source(tmp_path / "source.xlsx", plan.source, 1)

    assert [employee.department for employee in source.employees] == ["A", "B"]


def test_read_roster_skips_fully_blank_rows_and_preserves_source_rows(monkeypatch, tmp_path):
    layout = RosterLayout(
        "Sheet1",
        CellRef.parse("A1"),
        CellRef.parse("B1"),
        CellRef.parse("C1"),
        CellRef.parse("D1"),
    )
    values = {
        (1, 1): "徐州中车",
        (1, 2): "市场部",
        (1, 3): "张三",
        (1, 4): "001",
        (3, 1): "盛世金源",
        (3, 2): "市场部",
        (3, 3): "李四",
        (3, 4): "wb002",
    }
    sheet = MagicMock()
    sheet.UsedRange.Row = 1
    sheet.UsedRange.Rows.Count = 3
    sheet.Cells.side_effect = lambda row, col: _cell(value=values.get((row, col)))
    workbook = MagicMock()
    workbook.Worksheets.return_value = sheet
    _patch_excel(monkeypatch, workbook)

    roster = ExcelComAdapter().read_roster(tmp_path / "roster.xlsx", layout)

    assert [employee.source_row for employee in roster.employees] == [1, 3]
    assert [employee.employee_id for employee in roster.employees] == ["001", "wb002"]


def test_read_roster_reports_partial_row(monkeypatch, tmp_path):
    layout = RosterLayout(
        "Sheet1",
        CellRef.parse("A1"),
        CellRef.parse("B1"),
        CellRef.parse("C1"),
        CellRef.parse("D1"),
    )
    sheet = MagicMock()
    sheet.UsedRange.Row = 1
    sheet.UsedRange.Rows.Count = 1
    sheet.Cells.side_effect = lambda row, col: _cell(
        value={(1, 1): "徐州中车", (1, 2): "市场部", (1, 3): "张三"}.get((row, col))
    )
    workbook = MagicMock()
    workbook.Worksheets.return_value = sheet
    _patch_excel(monkeypatch, workbook)

    with pytest.raises(ValueError, match="第 1 行缺少字段: 工号"):
        ExcelComAdapter().read_roster(tmp_path / "roster.xlsx", layout)


def test_read_roster_supports_independent_start_rows(monkeypatch, tmp_path):
    layout = RosterLayout(
        "Sheet1",
        CellRef.parse("A1"),
        CellRef.parse("B2"),
        CellRef.parse("C3"),
        CellRef.parse("D4"),
    )
    values = {
        (1, 1): "徐州中车",
        (2, 2): "市场部",
        (3, 3): "张三",
        (4, 4): "001",
    }
    sheet = MagicMock()
    sheet.UsedRange.Row = 1
    sheet.UsedRange.Rows.Count = 4
    sheet.Cells.side_effect = lambda row, col: _cell(value=values.get((row, col)))
    workbook = MagicMock()
    workbook.Worksheets.return_value = sheet
    _patch_excel(monkeypatch, workbook)

    roster = ExcelComAdapter().read_roster(tmp_path / "roster.xlsx", layout)

    assert roster.employees == (RosterEmployee("001", "张三", "市场部", "徐州中车", 3),)


@pytest.mark.parametrize(
    ("day_count", "column", "method", "calls"), [(31, 33, "Insert", 1), (28, 32, "Delete", 2)]
)
def test_write_output_adjusts_columns_rows_and_saves(
    monkeypatch, tmp_path, day_count, column, method, calls
):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail_cells = {}
    summary_cells = {}
    detail.Cells.side_effect = lambda row, col: detail_cells.setdefault((row, col), _cell())

    def summary_cell(row, col):
        formula = f'=COUNTIF(出勤明细!D7:{"AH" if day_count == 31 else "AE"}7,"√")'
        return summary_cells.setdefault((row, col), _cell(formula=formula))

    summary.Cells.side_effect = summary_cell
    column_mocks = {}
    detail.Columns.side_effect = lambda index: column_mocks.setdefault(index, MagicMock())
    detail.Rows.side_effect = lambda index: MagicMock()
    summary.Rows.side_effect = lambda index: MagicMock()
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    app = _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        tuple(
            EmployeeAttendance(f"张三{i}", "市场部", tuple("正常" for _ in range(day_count)))
            for i in range(16)
        ),
        "市场部",
    )
    symbols = tuple(tuple("√" for _ in range(day_count)) for _ in range(16))

    prepared = _prepared(
        source,
        symbols,
        day_count,
        (("出勤明细", CellRef.parse("A3"), "标题"),),
    )
    ExcelComAdapter().write_output(tmp_path / "staging.xlsx", plan, prepared)

    target_method = getattr(column_mocks[column], method)
    assert target_method.call_count == calls
    detail.Rows.assert_any_call(22)
    summary.Rows.assert_any_call(23)
    assert detail_cells[(3, 1)].Value == "标题"
    app.CalculateFullRebuild.assert_called_once_with()
    workbook.Save.assert_called_once_with()
    workbook.Close.assert_called_once_with(SaveChanges=False)
    app.Quit.assert_called_once_with()


def test_write_output_writes_overtime_and_removes_unused_tail_rows(monkeypatch, tmp_path):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail_cells = {}
    summary_cells = {}
    detail.Cells.side_effect = lambda row, col: detail_cells.setdefault((row, col), _cell())

    def summary_cell(row, col):
        return summary_cells.setdefault(
            (row, col),
            _cell(formula='=COUNTIF(出勤明细!D7:AG7,"√")'),
        )

    summary.Cells.side_effect = summary_cell
    overtime_range = MagicMock()

    def summary_range(start, end):
        if start is summary_cells.get((8, 18)) and end is summary_cells.get((8, 20)):
            return overtime_range
        return MagicMock()

    summary.Range.side_effect = summary_range
    detail_rows = {}
    summary_rows = {}
    detail.Rows.side_effect = lambda row: detail_rows.setdefault(row, MagicMock())
    summary.Rows.side_effect = lambda row: summary_rows.setdefault(row, MagicMock())
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        (
            EmployeeAttendance(
                "张三",
                "市场部",
                tuple("正常" for _ in range(30)),
                overtime_hours=(1.5, 2, ""),
            ),
        ),
        "市场部",
    )

    ExcelComAdapter().write_output(
        tmp_path / "staging.xlsx",
        plan,
        _prepared(source, (tuple("√" for _ in range(30)),), 30),
    )

    assert overtime_range.Value == ((1.5, 2, ""),)
    assert {row for row, mock in detail_rows.items() if mock.Delete.called} == set(range(8, 22))
    assert {row for row, mock in summary_rows.items() if mock.Delete.called} == set(range(9, 23))


def test_write_output_highlights_anomaly_cells(monkeypatch, tmp_path):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail_cells = {}
    summary_cells = {}
    detail.Cells.side_effect = lambda row, col: detail_cells.setdefault((row, col), _cell())

    def summary_cell(row, col):
        return summary_cells.setdefault((row, col), _cell(formula='=COUNTIF(出勤明细!D7:AG7,"√")'))

    summary.Cells.side_effect = summary_cell
    detail.Rows.side_effect = lambda row: MagicMock()
    summary.Rows.side_effect = lambda row: MagicMock()
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        (EmployeeAttendance("张三", "市场部", tuple("正常" for _ in range(30))),),
        "市场部",
    )
    anomalies = (
        AttendanceAnomaly("张三", 5, "节假日加班未计算：无法识别上下班时间"),
        AttendanceAnomaly("张三", 0, "原有节假日加班不是有效时长，未累计"),
    )

    ExcelComAdapter().write_output(
        tmp_path / "staging.xlsx",
        plan,
        _prepared(
            source,
            (tuple("√" for _ in range(30)),),
            30,
            anomalies=anomalies,
        ),
    )

    # 明细矩阵 D7 起:员工首行第 5 日 → (7, 8)。
    assert detail_cells[(7, 8)].Interior.Color == ANOMALY_HIGHLIGHT_COLOR
    # 汇总 C8 起:加班三列偏移 15,节假日加班是第 3 列 → (8, 20)。
    assert summary_cells[(8, 20)].Interior.Color == ANOMALY_HIGHLIGHT_COLOR
    assert detail_cells[(7, 4)].Interior.Color != ANOMALY_HIGHLIGHT_COLOR
    assert summary_cells[(8, 18)].Interior.Color != ANOMALY_HIGHLIGHT_COLOR


def test_write_output_uses_configured_summary_overtime_anchor(monkeypatch, tmp_path):
    """自定义左上角 P8 后,加班三列的写入范围与节假日异常标黄都跟随该左上角。"""
    plan = replace(
        _plan(), target=replace(_plan().target, summary_overtime_start=CellRef.parse("P8"))
    )
    detail = MagicMock()
    summary = MagicMock()
    detail_cells = {}
    summary_cells = {}
    detail.Cells.side_effect = lambda row, col: detail_cells.setdefault((row, col), _cell())

    def summary_cell(row, col):
        return summary_cells.setdefault(
            (row, col),
            _cell(formula='=COUNTIF(出勤明细!D7:AG7,"√")'),
        )

    summary.Cells.side_effect = summary_cell
    overtime_range = MagicMock()

    def summary_range(start, end):
        # P8 起三列:第一行 P8(8, 16) 到 R8(8, 18)
        if start is summary_cells.get((8, 16)) and end is summary_cells.get((8, 18)):
            return overtime_range
        return MagicMock()

    summary.Range.side_effect = summary_range
    detail.Rows.side_effect = lambda row: MagicMock()
    summary.Rows.side_effect = lambda row: MagicMock()
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        (
            EmployeeAttendance(
                "张三",
                "市场部",
                tuple("正常" for _ in range(30)),
                overtime_hours=(1.5, 2, ""),
            ),
        ),
        "市场部",
    )

    ExcelComAdapter().write_output(
        tmp_path / "staging.xlsx",
        plan,
        _prepared(
            source,
            (tuple("√" for _ in range(30)),),
            30,
            anomalies=(AttendanceAnomaly("张三", 0, "原有节假日加班不是有效时长，未累计"),),
        ),
    )

    assert overtime_range.Value == ((1.5, 2, ""),)
    # 节假日加班是左上角起第 3 列 → R8(8, 18);历史默认位置的 T8(8, 20) 不再被标黄
    assert summary_cells[(8, 18)].Interior.Color == ANOMALY_HIGHLIGHT_COLOR
    legacy_cell = summary_cells.get((8, 20))
    assert legacy_cell is None or legacy_cell.Interior.Color != ANOMALY_HIGHLIGHT_COLOR


def test_write_output_highlights_only_indexed_duplicate_name_row(monkeypatch, tmp_path):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail_cells = {}
    summary_cells = {}
    detail.Cells.side_effect = lambda row, col: detail_cells.setdefault((row, col), _cell())

    def summary_cell(row, col):
        return summary_cells.setdefault((row, col), _cell(formula='=COUNTIF(出勤明细!D7:AG7,"√")'))

    summary.Cells.side_effect = summary_cell
    detail.Rows.side_effect = lambda row: MagicMock()
    summary.Rows.side_effect = lambda row: MagicMock()
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        (
            EmployeeAttendance("张三", "市场部", tuple("正常" for _ in range(30))),
            EmployeeAttendance("张三", "市场部", tuple("正常" for _ in range(30))),
        ),
        "市场部",
    )
    anomalies = (AttendanceAnomaly("张三", 5, "节假日加班未计算：无法识别上下班时间", 1),)

    ExcelComAdapter().write_output(
        tmp_path / "staging.xlsx",
        plan,
        _prepared(
            source,
            (tuple("√" for _ in range(30)),) * 2,
            30,
            anomalies=anomalies,
        ),
    )

    # 行号盖章(employee_index=1)只标黄第二名同名员工;第一行不受牵连。
    assert detail_cells[(8, 8)].Interior.Color == ANOMALY_HIGHLIGHT_COLOR
    first_row_cell = detail_cells.get((7, 8))
    assert first_row_cell is None or first_row_cell.Interior.Color != ANOMALY_HIGHLIGHT_COLOR


def test_write_output_applies_post_actions_after_group_writes(monkeypatch, tmp_path):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail_cells = {}
    summary_cells = {}
    detail.Cells.side_effect = lambda row, col: detail_cells.setdefault((row, col), _cell())

    def summary_cell(row, col):
        return summary_cells.setdefault((row, col), _cell(formula='=COUNTIF(出勤明细!D7:AG7,"√")'))

    summary.Cells.side_effect = summary_cell
    log: list[str] = []

    def make_row(label: str, row: int) -> MagicMock:
        row_mock = MagicMock()
        row_mock.Insert.side_effect = lambda **kwargs: log.append(f"{label}:insert:{row}")
        row_mock.Delete.side_effect = lambda: log.append(f"{label}:delete:{row}")
        return row_mock

    detail.Rows.side_effect = lambda row: make_row("detail", row)
    summary.Rows.side_effect = lambda row: make_row("summary", row)
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        (EmployeeAttendance("张三", "市场部", tuple("正常" for _ in range(30))),),
        "市场部",
    )
    post_actions = (
        PreparedPostAction("insert_rows", "detail", CellRef(22, 1), 2, ""),
        PreparedPostAction("delete_rows", "summary", CellRef(9, 1), 1, ""),
        PreparedPostAction("write", "detail", CellRef.parse("D2"), 1, "2026年7月备注"),
    )

    ExcelComAdapter().write_output(
        tmp_path / "staging.xlsx",
        plan,
        _prepared(
            source,
            (tuple("√" for _ in range(30)),),
            30,
            post_actions=post_actions,
        ),
    )

    # 尾部序列即后处理:员工行调整(删除多余模板行)先发生,后处理随后按列表顺序执行。
    assert log[-3:] == ["detail:insert:22", "detail:insert:22", "summary:delete:9"]
    assert detail_cells[(2, 4)].Value == "2026年7月备注"


def test_write_output_save_failure_still_closes_excel(monkeypatch, tmp_path):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail.Cells.side_effect = lambda row, col: _cell()
    summary.Cells.side_effect = lambda row, col: _cell(formula='=COUNTIF(出勤明细!D7:AG7,"√")')
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    workbook.Save.side_effect = RuntimeError("save failed")
    app = _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        (EmployeeAttendance("张三", "市场部", tuple("正常" for _ in range(30))),), "市场部"
    )

    with pytest.raises(RuntimeError, match="save failed"):
        ExcelComAdapter().write_output(
            tmp_path / "staging.xlsx",
            plan,
            _prepared(source, (tuple("√" for _ in range(30)),), 30),
        )

    workbook.Close.assert_called_once_with(SaveChanges=False)
    app.Quit.assert_called_once_with()


@pytest.mark.parametrize(
    ("failure_target", "message"), [("close", "关闭工作簿"), ("quit", "关闭 Office")]
)
def test_write_output_cleanup_failure_is_propagated(monkeypatch, tmp_path, failure_target, message):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail.Cells.side_effect = lambda row, col: _cell()
    summary.Cells.side_effect = lambda row, col: _cell(formula='=COUNTIF(出勤明细!$D$7:$AG$7,"√")')
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    app = _patch_excel(monkeypatch, workbook)
    if failure_target == "close":
        workbook.Close.side_effect = RuntimeError("close failed")
    else:
        app.Quit.side_effect = RuntimeError("quit failed")
    source = SourceAttendance(
        (EmployeeAttendance("张三", "市场部", tuple("正常" for _ in range(30))),), "市场部"
    )

    with pytest.raises(RuntimeError, match=message):
        ExcelComAdapter().write_output(
            tmp_path / "staging.xlsx",
            plan,
            _prepared(source, (tuple("√" for _ in range(30)),), 30),
        )

    workbook.Save.assert_called_once_with()
    workbook.Close.assert_called_once_with(SaveChanges=False)
    app.Quit.assert_called_once_with()


def test_write_output_rejects_final_column_only_in_unrelated_formula_position(
    monkeypatch, tmp_path
):
    plan = _plan()
    detail = MagicMock()
    summary = MagicMock()
    detail.Cells.side_effect = lambda row, col: _cell()
    summary.Cells.side_effect = lambda row, col: _cell(
        formula='=COUNTIF(出勤明细!D7:AG7,"√")+IF(AH1>0,0,0)'
    )
    workbook = MagicMock()
    workbook.ReadOnly = False
    workbook.Worksheets.side_effect = {"出勤明细": detail, "考勤汇总表": summary}.__getitem__
    _patch_excel(monkeypatch, workbook)
    source = SourceAttendance(
        (EmployeeAttendance("张三", "市场部", tuple("正常" for _ in range(31))),), "市场部"
    )

    with pytest.raises(ValueError, match="D7:AH7"):
        ExcelComAdapter().write_output(
            tmp_path / "staging.xlsx",
            plan,
            _prepared(source, (tuple("√" for _ in range(31)),), 31),
        )


def test_prepare_group_sheets_copies_pairs_rebinds_formulas_and_deletes_bases(monkeypatch):
    plan = _plan()
    base_detail = MagicMock(name="base_detail")
    base_summary = MagicMock(name="base_summary")
    group_detail_a = MagicMock(name="group_detail_a")
    group_summary_a = MagicMock(name="group_summary_a")
    group_detail_b = MagicMock(name="group_detail_b")
    group_summary_b = MagicMock(name="group_summary_b")
    workbook = MagicMock()
    workbook.Worksheets.side_effect = {
        "出勤明细": base_detail,
        "考勤汇总表": base_summary,
    }.__getitem__
    copied = {
        "出勤明细-A": group_detail_a,
        "考勤汇总表-A": group_summary_a,
        "出勤明细-B": group_detail_b,
        "考勤汇总表-B": group_summary_b,
    }
    copy_calls = []

    def fake_copy(_workbook, source, name):
        copy_calls.append((source, name))
        return copied[name]

    monkeypatch.setattr("file_toolbox.core.attendance.excel._copy_worksheet", fake_copy)
    source = SourceAttendance((EmployeeAttendance("张三", "市场部", ("正常",), "A"),), "市场部")
    groups = (
        PreparedGroup("A", source, (("√",),), "出勤明细-A", "考勤汇总表-A", ()),
        PreparedGroup("B", source, (("√",),), "出勤明细-B", "考勤汇总表-B", ()),
    )

    result = _prepare_group_sheets(workbook, plan, groups)

    assert [name for _, name in copy_calls] == [
        "出勤明细-A",
        "考勤汇总表-A",
        "出勤明细-B",
        "考勤汇总表-B",
    ]
    assert result[0] == (groups[0], group_detail_a, group_summary_a)
    assert group_summary_a.Cells.Replace.call_count == 2
    assert group_summary_b.Cells.Replace.call_count == 2
    base_summary.Delete.assert_called_once_with()
    base_detail.Delete.assert_called_once_with()


def test_prepare_group_sheets_uses_existing_pairs_in_roster_mode():
    plan = replace(
        _plan(),
        roster=RosterConfig(
            Path("roster.xlsx"),
            RosterLayout(
                "Sheet1",
                CellRef.parse("A1"),
                CellRef.parse("B1"),
                CellRef.parse("C1"),
                CellRef.parse("D1"),
            ),
        ),
    )
    detail = MagicMock()
    summary = MagicMock()
    detail.Name = "出勤明细"
    summary.Name = "考勤汇总表"
    workbook = MagicMock()
    workbook.Worksheets.Count = 2
    workbook.Worksheets.side_effect = {
        1: detail,
        2: summary,
        "出勤明细": detail,
        "考勤汇总表": summary,
    }.__getitem__
    source = SourceAttendance((EmployeeAttendance("张三", "市场部", ("正常",)),), "市场部")
    group = PreparedGroup("徐州中车", source, (("√",),), "出勤明细", "考勤汇总表", ())

    result = _prepare_group_sheets(workbook, plan, (group,))

    assert result == ((group, detail, summary),)
    detail.Copy.assert_not_called()
    summary.Copy.assert_not_called()


def test_prepare_group_sheets_copies_missing_pairs_in_roster_mode(monkeypatch):
    plan = replace(
        _plan(),
        roster=RosterConfig(
            Path("roster.xlsx"),
            RosterLayout(
                "Sheet1",
                CellRef.parse("A1"),
                CellRef.parse("B1"),
                CellRef.parse("C1"),
                CellRef.parse("D1"),
            ),
        ),
    )
    base_detail = MagicMock(name="base_detail")
    base_summary = MagicMock(name="base_summary")
    group_detail = MagicMock(name="group_detail")
    group_summary = MagicMock(name="group_summary")
    workbook = MagicMock()
    workbook.Worksheets.Count = 2
    workbook.Worksheets.side_effect = {
        1: base_detail,
        2: base_summary,
        "出勤明细": base_detail,
        "考勤汇总表": base_summary,
    }.__getitem__
    base_detail.Name = "出勤明细"
    base_summary.Name = "考勤汇总表"
    copied = {"出勤明细-售后组": group_detail, "考勤汇总表-售后组": group_summary}

    def fake_copy(_workbook, source, name):
        return copied[name]

    monkeypatch.setattr("file_toolbox.core.attendance.excel._copy_worksheet", fake_copy)
    source = SourceAttendance(
        (EmployeeAttendance("张三", "市场部", ("正常",), "售后组"),), "市场部"
    )
    group = PreparedGroup("售后组", source, (("√",),), "出勤明细-售后组", "考勤汇总表-售后组", ())

    result = _prepare_group_sheets(workbook, plan, (group,))

    assert result == ((group, group_detail, group_summary),)
    assert group_summary.Cells.Replace.call_count == 2
    base_summary.Delete.assert_called_once_with()
    base_detail.Delete.assert_called_once_with()


def test_write_column_preserves_employee_ids_as_text():
    sheet = MagicMock()
    target = MagicMock()
    sheet.Range.return_value = target

    _write_column(sheet, CellRef.parse("B7"), ("001", "wb002"), as_text=True)

    assert target.NumberFormat == "@"
    assert target.Value == (("001",), ("wb002",))


def test_order_roster_group_sheets_uses_roster_group_order():
    first_detail = MagicMock()
    first_summary = MagicMock()
    second_detail = MagicMock()
    second_summary = MagicMock()
    first_detail.Index = 3
    first_summary.Index = 4
    second_detail.Index = 1
    second_summary.Index = 2
    source = SourceAttendance((EmployeeAttendance("张三", "市场部", ("正常",)),), "市场部")
    groups = (
        PreparedGroup("A", source, (("√",),), "明细-A", "汇总-A", ()),
        PreparedGroup("B", source, (("√",),), "明细-B", "汇总-B", ()),
    )

    _order_roster_group_sheets(
        (
            (groups[0], first_detail, first_summary),
            (groups[1], second_detail, second_summary),
        )
    )

    first_summary.Move.assert_called_once()
    first_detail.Move.assert_called_once_with(first_summary)
    second_summary.Move.assert_called_once()
    second_detail.Move.assert_called_once_with(second_summary)


def test_copy_worksheet_uses_positional_after_argument_for_dynamic_com():
    workbook = MagicMock()
    workbook.Sheets.Count = 4
    last_sheet = MagicMock(name="last_sheet")
    copied = MagicMock(name="copied")
    workbook.Sheets.side_effect = {4: last_sheet, 5: copied}.__getitem__
    source = MagicMock()
    source.Copy.side_effect = lambda *_args: setattr(workbook.Sheets, "Count", 5)

    result = _copy_worksheet(workbook, source, "分组明细")

    source.Copy.assert_called_once_with(None, last_sheet)
    assert result is copied
    assert copied.Name == "分组明细"
