"""计划排布核心:项点清单(名称+起止日期)-> 按月分块的排布工作簿。

纯 openpyxl 实现,跨平台、不依赖 Office/WPS COM。openpyxl 在方法内延迟导入,
避免 CLI 入口与 GUI 启动链为 `--help`/首屏付出导入成本(与 excel_merge 同策略)。

输出布局参照交付计划模板:A 列项点名称,每月一个块 —— MONTH 合并行("2026年9月")
+ DATE 行(1..N)+ 项点行 + 并行数行。项点行在活动日期写"项点内第几天"
(跨月连续编号)并按项点循环填色;周末整列浅灰底、DATE 表头红字;并行数行给出
每天并行的项点数。输出文件已存在时自动加序号,绝不覆盖。
"""

from __future__ import annotations

import calendar
import math
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.core.output_file import OutputPreview, write_numbered_output
from file_toolbox.core.plan_schedule.constants import (
    CELL_NAME,
    DATE_FORMATS_FULL,
    DATE_FORMATS_NO_YEAR,
    DAY_COLUMN_WIDTH,
    ITEM_FILLS,
    NAME_COLUMN_WIDTH,
    NAME_MODE_DAY_WIDTH_MAX,
    SHEET_NAME,
    WEEKEND_FILL,
    WEEKEND_HEADER_FONT,
)
from file_toolbox.core.plan_schedule.source import CellIssue, read_source
from file_toolbox.core.plan_schedule.types import (
    InvalidRow,
    MonthPlan,
    PlanItem,
    ScheduleOptions,
    SchedulePreview,
    ScheduleResult,
)

if TYPE_CHECKING:
    from openpyxl.worksheet.worksheet import Worksheet

ProgressCallback = Callable[[int, int, str], None]


class PlanScheduleService(LoggableMixin):
    """计划排布服务:parse 解析清单、plan 排布计算、generate 生成工作簿。"""

    def __init__(
        self,
        history_store: JsonHistoryStore | None = None,
        *,
        history_factory: Callable[[], JsonHistoryStore] | None = None,
    ) -> None:
        """初始化服务。

        Args:
            history_store: 历史存储;传入则 generate 成功写出输出后记录一条
                plan_schedule 历史。未配置时不记录。
            history_factory: 延迟到输出完成再打开历史目录，与现有存储二选一。
        """
        if history_store is not None and history_factory is not None:
            raise ValueError("请只指定一种历史存储方式")
        self._history_store = history_store
        self._history_factory = history_factory

    # ==================== 输入解析 ====================

    def parse(
        self, input_path: Path, options: ScheduleOptions | None = None
    ) -> tuple[list[PlanItem], list[InvalidRow]]:
        """兼容现有调用。行级问题进入 invalid，表格或选择错误抛出 ValueError。"""
        preview = self.preview(input_path, options)
        if preview.error_message:
            raise ValueError(f"工作表「{preview.sheet}」：{preview.error_message}")
        return list(preview.items), list(preview.invalid)

    def preview(self, input_path: Path, options: ScheduleOptions | None = None) -> SchedulePreview:
        """只读核对当前表、实际列及排布数据。保留可供用户改选的候选。"""
        options = options or ScheduleOptions()
        source = read_source(input_path, options)
        preview = source.preview
        if preview.error_message:
            return preview
        items: list[PlanItem] = []
        invalid: list[InvalidRow] = []
        for row_no, name_v, start_v, end_v in source.selected_rows():
            values = name_v, start_v, end_v
            problems: dict[str, list[str]] = {}
            for field, value in zip(preview.fields, values, strict=True):
                if isinstance(value, CellIssue):
                    problems.setdefault(value.message, []).append(f"{field.selected}{row_no}")
            if problems:
                message = "；".join(
                    f"{'、'.join(cells)} {reason}" for reason, cells in problems.items()
                )
                invalid.append(self._invalid_row(row_no, values, message))
                continue
            if self._is_blank(name_v) and self._is_blank(start_v) and self._is_blank(end_v):
                continue  # 整行空:跳过(清单常见尾部空行)
            name = name_v if isinstance(name_v, str) else self._text(name_v)
            if not name.strip():
                invalid.append(self._invalid_row(row_no, values, "缺少项点名称"))
                continue
            start = self._parse_date(start_v, options.default_year, source.epoch)
            if start is None:
                invalid.append(
                    self._invalid_row(row_no, values, f"起始日期无法识别:{self._display(start_v)}")
                )
                continue
            end = self._parse_date(end_v, options.default_year, source.epoch)
            if end is None:
                invalid.append(
                    self._invalid_row(row_no, values, f"终止日期无法识别:{self._display(end_v)}")
                )
                continue
            if end < start:
                invalid.append(
                    self._invalid_row(row_no, values, f"终止日期 {end} 早于起始日期 {start}")
                )
                continue
            items.append(PlanItem(name=name, start=start, end=end, row=row_no))
        if invalid:
            self.logger.warning("计划排布输入有 %d 行无效: %s", len(invalid), invalid[:3])
        return replace(preview, items=tuple(items), invalid=tuple(invalid))

    # ==================== 排布计算(纯逻辑) ====================

    def plan(self, items: list[PlanItem]) -> list[MonthPlan]:
        """把项点按月分块:每月给出活跃项点、逐日"项点内第几天"与并行数。

        月份范围覆盖最早开始到最晚结束;项点按(开始日期, 名称)排序,
        编号跨月连续(9/30 的次日在 10 月块里接续编号)。
        """
        if not items:
            return []
        ordered = sorted(items, key=lambda it: (it.start, it.name))
        first = min(it.start for it in ordered)
        last = max(it.end for it in ordered)
        months: list[MonthPlan] = []
        year, month = first.year, first.month
        while (year, month) <= (last.year, last.month):
            days = calendar.monthrange(year, month)[1]
            month_start = date(year, month, 1)
            month_end = date(year, month, days)
            weekends = frozenset(
                d for d in range(1, days + 1) if date(year, month, d).weekday() >= 5
            )
            active: list[tuple[PlanItem, list[tuple[int, int]]]] = []
            parallel: dict[int, int] = {}
            for item in ordered:
                if item.start > month_end or item.end < month_start:
                    continue
                cells = [
                    (d, (date(year, month, d) - item.start).days + 1)
                    for d in range(1, days + 1)
                    if item.start <= date(year, month, d) <= item.end
                ]
                active.append((item, cells))
                for d, _ in cells:
                    parallel[d] = parallel.get(d, 0) + 1
            months.append(
                MonthPlan(
                    year=year,
                    month=month,
                    days=days,
                    weekends=weekends,
                    items=active,
                    parallel=parallel,
                )
            )
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return months

    @staticmethod
    def peak_parallel(months: list[MonthPlan]) -> tuple[int, date] | None:
        """全部月份中的最大并行数及首个达到日(供预览/摘要展示)。"""
        best: tuple[int, date] | None = None
        for mp in months:
            for d, count in mp.parallel.items():
                current = date(mp.year, mp.month, d)
                if best is None or count > best[0]:
                    best = (count, current)
        return best

    # ==================== 模板 ====================

    def write_template(self, path: Path) -> Path:
        """写出输入清单模板(表头 + 两行虚构示例),已存在时自动加序号。"""
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        assert ws is not None  # 新建工作簿必有默认表
        ws.title = "项点清单"
        ws.append(["项点名称", "起始日期", "终止日期"])
        ws.append(["示例项点A", date(2026, 9, 17), date(2026, 9, 21)])
        ws.append(["示例项点B", date(2026, 9, 21), date(2026, 9, 27)])
        output = write_numbered_output(self._normalize_output(path), wb.save)
        self.logger.info("已写出计划排布输入模板: %s", output)
        return output

    # ==================== 生成 ====================

    def generate(
        self,
        input_path: Path,
        output: Path,
        options: ScheduleOptions | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> ScheduleResult:
        """解析清单并生成按月排布工作簿。

        Args:
            input_path: 项点清单(.xlsx/.xlsm)。
            output: 输出文件(后缀强制 .xlsx;已存在时自动加序号,绝不覆盖)。
            options: 生成选项;None 用默认。
            progress_callback: (current, total, message) 进度回调(按月份粒度)。

        Returns:
            ScheduleResult:success = 输出已写出(允许部分行无效)。
        """
        if options is None:
            options = ScheduleOptions()
        try:
            preview = self.preview(input_path, options)
        except ValueError as e:
            return ScheduleResult(error_message=str(e))
        return self.generate_preview(preview, output, options.cell_mode, progress_callback)

    def generate_preview(
        self,
        preview: SchedulePreview,
        output: Path,
        cell_mode: str,
        progress_callback: ProgressCallback | None = None,
    ) -> ScheduleResult:
        """以调用方刚刚核实的同一批数据排布，不二次解析或改选来源。"""
        if preview.error_message:
            return ScheduleResult(
                error_message=f"工作表「{preview.sheet}」：{preview.error_message}"
            )
        items, invalid = list(preview.items), list(preview.invalid)
        if not items:
            reason = "没有可排布的项点" + ("(全部行无效)" if invalid else "(清单为空)")
            return ScheduleResult(invalid=invalid, error_message=reason)

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        assert ws is not None  # 新建工作簿必有默认表
        ws.title = SHEET_NAME
        months = self.plan(items)
        self._render(ws, months, progress_callback, cell_mode)

        try:
            output_path = write_numbered_output(self._normalize_output(output), wb.save)
        except Exception as e:
            self.logger.error("排布输出写出失败: %s (%s)", output, e)
            return ScheduleResult(items=items, invalid=invalid, error_message=f"输出失败: {e}")
        self.logger.info(
            "计划排布完成: %d 个项点 / %d 个月 -> %s", len(items), len(months), output_path
        )
        result = ScheduleResult(output=output_path, items=items, invalid=invalid)
        try:
            self._record_history(result, len(months))
        except Exception as e:
            self.logger.exception("排布已写出,但历史保存失败: %s", output_path)
            result.warning_message = f"输出已生成,但历史未保存: {e}"
        return result

    # ==================== 内部实现:读取与解析 ====================

    @classmethod
    def _invalid_row(
        cls, row: int, values: tuple[object, object, object], reason: str
    ) -> InvalidRow:
        """只为例外保留三列原值，以便对照清单。不能把公式文本当作业务结果。"""

        def display(value: object) -> str:
            return "待核对" if isinstance(value, CellIssue) else cls._display(value)

        name, start, end = values
        return InvalidRow(row, reason, (display(name), display(start), display(end)))

    @staticmethod
    def _is_blank(value: object) -> bool:
        """单元格是否为空(None 或纯空白字符串)。"""
        return value is None or (isinstance(value, str) and not value.strip())

    @staticmethod
    def _text(value: object) -> str:
        """单元格转展示文本:整数值浮点去掉 .0,其余 str() 后去空白。"""
        if value is None:
            return ""
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value).strip()

    @classmethod
    def _display(cls, value: object) -> str:
        """无效行错误信息里的单元格展示(空值给出占位)。"""
        return cls._text(value) or "(空)"

    def _parse_date(self, value: object, default_year: int | None, epoch: datetime) -> date | None:
        """解析日期单元格:datetime/date、Excel 序列数或常见格式字符串。

        缺年份的字符串按 default_year(未指定取当前年份)补全;
        无法识别返回 None,由调用方生成行级错误。
        """
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, (int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                return None
            serial = int(value)
            if serial <= 0:
                return None
            from openpyxl.utils.datetime import from_excel

            try:
                # 正整数序号对应日期；沿用 openpyxl 读取日期格式单元格的历法规则。
                converted: datetime = from_excel(serial, epoch)
                return converted.date()
            except OverflowError:
                # 超出 date/timedelta 可表示范围的数值(如 20260917)按行级无效处理,
                # 不按 YYYYMMDD 猜测,也不让整张清单中断
                return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            for fmt in DATE_FORMATS_FULL:
                try:
                    return datetime.strptime(text, fmt).date()
                except ValueError:
                    continue
            year = default_year if default_year is not None else date.today().year
            for fmt, sep in DATE_FORMATS_NO_YEAR:
                try:
                    return datetime.strptime(f"{year}{sep}{text}", f"%Y{sep}{fmt}").date()
                except ValueError:
                    continue  # 含 2-29 等非法日期,继续尝试下一格式
            return None
        return None

    # ==================== 内部实现:输出 ====================

    def _render(
        self,
        ws: Worksheet,
        months: list[MonthPlan],
        progress: ProgressCallback | None,
        cell_mode: str,
    ) -> None:
        """把排布月块渲染进工作表:样式先行、再写值、最后合并 MONTH 行。

        cell_mode 决定活动日期格内容:index=项点内第几天,name=项点名称
        (name 模式下日期列按最长名称自适应加宽,不超过 NAME_MODE_DAY_WIDTH_MAX)。
        """
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        base_font = Font(name="宋体", size=11)
        bold_font = Font(name="宋体", size=11, bold=True)
        weekend_font = Font(name="宋体", size=11, color=WEEKEND_HEADER_FONT)
        thin = Side(style="thin")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        center = Alignment(horizontal="center", vertical="center")
        weekend_fill = PatternFill("solid", fgColor=WEEKEND_FILL)
        item_fills = [PatternFill("solid", fgColor=color) for color in ITEM_FILLS]

        total = len(months)
        row = 1
        for idx, mp in enumerate(months, start=1):
            if progress is not None:
                progress(idx, total, f"生成 {mp.year}年{mp.month}月")
            last_col = 1 + mp.days  # A=名称,B..=1..N
            block_rows = 2 + len(mp.items) + 1  # MONTH + DATE + 项点行 + 并行数
            # 先建格并统一字体/对齐/边框(合并前完成,避免写 MergedCell)
            for r in range(row, row + block_rows):
                for c in range(1, last_col + 1):
                    cell = ws.cell(row=r, column=c)
                    cell.font = base_font
                    cell.alignment = center
                    cell.border = border

            # MONTH 行
            month_cell = ws.cell(row=row, column=1, value="MONTH")
            month_cell.font = bold_font
            ws.cell(row=row, column=2, value=f"{mp.year}年{mp.month}月")

            # DATE 行:周末表头灰底红字
            date_row = row + 1
            ws.cell(row=date_row, column=1, value="DATE")
            for d in range(1, mp.days + 1):
                cell = ws.cell(row=date_row, column=1 + d, value=d)
                if d in mp.weekends:
                    cell.fill = weekend_fill
                    cell.font = weekend_font

            # 项点行:活动日写"项点内第几天"或项点名称(按 cell_mode);周末列灰底
            # 优先(活动格也灰),非周末活动格保留项点填色
            name_mode = cell_mode == CELL_NAME
            for i, (item, cells) in enumerate(mp.items):
                r = date_row + 1 + i
                ws.cell(row=r, column=1, value=item.name).data_type = "s"
                fill = item_fills[i % len(item_fills)]
                day_index = dict(cells)
                for d in range(1, mp.days + 1):
                    cell = ws.cell(row=r, column=1 + d)
                    if d in day_index:
                        cell.value = item.name if name_mode else day_index[d]
                        if name_mode:
                            cell.data_type = "s"
                    if d in mp.weekends:
                        cell.fill = weekend_fill
                    elif d in day_index:
                        cell.fill = fill

            # 并行数行:每天并行项点数(>=1 才写);周末列灰底优先(非零并行数也灰)
            parallel_row = date_row + 1 + len(mp.items)
            label = ws.cell(row=parallel_row, column=1, value="并行数")
            label.font = bold_font
            for d in range(1, mp.days + 1):
                cell = ws.cell(row=parallel_row, column=1 + d)
                count = mp.parallel.get(d, 0)
                if count:
                    cell.value = count
                if d in mp.weekends:
                    cell.fill = weekend_fill

            # 值与样式全部就位后再合并 MONTH 行
            ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=last_col)
            row = parallel_row + 1

        ws.column_dimensions["A"].width = NAME_COLUMN_WIDTH
        day_width = DAY_COLUMN_WIDTH
        if cell_mode == CELL_NAME:
            # 名称模式:加宽日期列放下最长项点名(CJK 每字约 2 单位),封顶防 31 列过宽
            max_len = max((len(item.name) for mp in months for item, _ in mp.items), default=0)
            day_width = min(2.0 * max_len + 1.0, NAME_MODE_DAY_WIDTH_MAX)
        for c in range(2, 33):  # B..AF 覆盖最长 31 天
            ws.column_dimensions[get_column_letter(c)].width = day_width

    @staticmethod
    def _normalize_output(output: Path) -> Path:
        """输出统一为 .xlsx。目录不能被改成与它并列的文件。"""
        # 桌面与未传 -o 的 CLI 会自动拼出文件名。其同名目录和普通文件一样占号。
        if (
            not output.name
            or output.name == ".."
            or (output.suffix.lower() != ".xlsx" and output.is_dir())
        ):
            raise ValueError(f"请为输出指定文件名，如 {output / '排布.xlsx'}")
        target = output if output.suffix.lower() == ".xlsx" else output.with_suffix(".xlsx")
        for parent in target.parents:
            if os.path.lexists(parent):
                if not parent.is_dir():
                    raise ValueError(f"输出文件的上级路径不是目录：{parent}")
                break
        return target

    def preview_output(self, output: Path) -> Path:
        """预计名称不占位，最终结果由写入时的排他提交决定。"""
        return OutputPreview().reserve(self._normalize_output(output))

    def _record_history(self, result: ScheduleResult, month_count: int) -> None:
        """记录 plan_schedule 历史(若注入了 history_store 且生成成功)。"""
        if result.output is None:
            return
        store = self._history_store
        if self._history_factory is not None:
            store = self._history_factory()
        if store is None:
            return
        store.add_record(
            "plan_schedule",
            {
                "output": str(result.output),
                "item_count": len(result.items),
                "invalid_count": len(result.invalid),
                "month_count": month_count,
                "success": True,
            },
        )
