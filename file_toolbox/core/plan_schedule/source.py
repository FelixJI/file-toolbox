"""按实际工作表和列读取排布依据，区分普通文本、Excel 错误和公式结果。"""

from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from file_toolbox.core.plan_schedule.constants import (
    END_HEADERS,
    MAX_HEADER_SCAN_ROWS,
    NAME_HEADERS,
    START_HEADERS,
    SUPPORTED_SUFFIXES,
)
from file_toolbox.core.plan_schedule.types import ScheduleField, ScheduleOptions, SchedulePreview


@dataclass(frozen=True)
class CellIssue:
    message: str


@dataclass
class InputSheet:
    preview: SchedulePreview
    epoch: datetime
    rows: list[list[object]]

    def selected_rows(self) -> Iterator[tuple[int, object, object, object]]:
        """只交付三个选定字段。忽略备注、未选中的同义列及其中的公式。"""
        from openpyxl.utils import column_index_from_string

        cols = [
            column_index_from_string(f.selected) - 1
            for f in self.preview.fields
            if f.selected is not None
        ]
        for index in range(self.preview.header_row, len(self.rows)):
            row = self.rows[index]
            name, start, end = (row[col] if col < len(row) else None for col in cols)
            yield index + 1, name, start, end


def read_source(path: Path, options: ScheduleOptions) -> InputSheet:
    if path.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise ValueError(
            f"不支持的格式 {path.suffix or '(无后缀)'},仅支持 {'/'.join(SUPPORTED_SUFFIXES)}"
        )
    if not path.is_file():
        raise ValueError(f"输入文件不存在:{path}")
    from openpyxl import load_workbook

    try:
        with path.open("rb") as stream:
            with closing(load_workbook(stream, read_only=True, data_only=False)) as book:
                sheets = tuple(ws.title for ws in book.worksheets)
                if not sheets:
                    raise ValueError("输入工作簿没有工作表")
                epoch = book.epoch
                chosen = sheets[0] if options.sheet is None else options.sheet
                if chosen not in sheets:
                    problem = f"工作表「{chosen}」不存在，请选择 {'、'.join(sheets)}"
                    return InputSheet(
                        SchedulePreview(sheets, chosen, error_message=problem), epoch, []
                    )
                ws = book[chosen]
                # 上游导出程序的已用区域可能过时，限制迭代范围会漏掉最后的行或列。
                ws.reset_dimensions()
                rows: list[list[object]] = []
                formulas: dict[int, list[int]] = {}
                for i, cells in enumerate(ws.iter_rows()):
                    values: list[object] = []
                    for j, cell in enumerate(cells):
                        if cell.data_type == "f":
                            formulas.setdefault(i, []).append(j)
                            values.append(CellIssue("公式无可用结果，请在表格软件中重算并保存"))
                        elif cell.data_type == "e":
                            values.append(CellIssue(f"Excel 错误 {cell.value}，请修正后保存"))
                        else:
                            values.append(cell.value)
                    rows.append(values)
            if formulas:
                _read_cache(stream, chosen, rows, formulas)
    except Exception as exc:
        raise ValueError(f"无法读取:{exc}") from exc
    preview = _select_columns(sheets, chosen, options, rows, bool(formulas))
    return InputSheet(preview, epoch, rows)


def _read_cache(
    stream: BinaryIO, sheet: str, rows: list[list[object]], formulas: dict[int, list[int]]
) -> None:
    """有公式才从同一文件流补取保存的结果。不计算公式，不将缺少缓存视作空白。"""
    from openpyxl import load_workbook

    stream.seek(0)
    with closing(load_workbook(stream, read_only=True, data_only=True)) as book:
        ws = book[sheet]
        ws.reset_dimensions()
        for i, cells in enumerate(ws.iter_rows()):
            for j in formulas.get(i, []):
                if j >= len(cells):
                    continue
                cell = cells[j]
                if cell.data_type == "e":
                    rows[i][j] = CellIssue(f"公式错误 {cell.value}，请修正、重算并保存")
                elif cell.value is not None and str(cell.value).strip():
                    rows[i][j] = cell.value


def _select_columns(
    sheets: tuple[str, ...],
    sheet: str,
    options: ScheduleOptions,
    rows: list[list[object]],
    has_formulas: bool,
) -> SchedulePreview:
    from openpyxl.utils import get_column_letter

    roles = (
        (NAME_HEADERS, options.name_col, "--name-col"),
        (START_HEADERS, options.start_col, "--start-col"),
        (END_HEADERS, options.end_col, "--end-col"),
    )
    for n, row in enumerate(rows[:MAX_HEADER_SCAN_ROWS], start=1):
        fields: list[ScheduleField] = []
        errors: list[str] = []
        for aliases, request, flag in roles:
            matches = tuple(
                (get_column_letter(i), value)
                for i, value in enumerate(row, start=1)
                if isinstance(value, str) and "".join(value.split()) in aliases
            )
            if not matches:
                break
            selected = None
            if request is not None:
                selected = request.strip().upper()
            elif len(matches) == 1:
                selected = matches[0][0]
            if selected not in dict(matches):
                choices = "、".join(f"{col}{n}「{title}」" for col, title in matches)
                reason = "有多个候选" if request is None else f"不能使用列「{request}」"
                errors.append(f"{aliases[0]}{reason}，请从 {choices} 中指定 {flag} 列字母")
                selected = None
            fields.append(ScheduleField(aliases[0], matches, selected))
        else:
            return SchedulePreview(
                sheets,
                sheet,
                n,
                tuple(fields),
                has_formulas=has_formulas,
                error_message="\n".join(errors),
            )
    error = (
        f"前 {MAX_HEADER_SCAN_ROWS} 行内未找到表头:"
        f"需同时包含 项点名称({'/'.join(NAME_HEADERS)})、"
        f"起始日期({'/'.join(START_HEADERS)})、终止日期({'/'.join(END_HEADERS)}) 列"
    )
    return SchedulePreview(sheets, sheet, error_message=error, has_formulas=has_formulas)
