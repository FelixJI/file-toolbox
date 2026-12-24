"""计划排布数据类型(纯数据,不依赖 openpyxl/Qt,便于单测)。"""

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from file_toolbox.core.plan_schedule.constants import CELL_INDEX


@dataclass(frozen=True)
class PlanItem:
    """一个项点:名称 + 起止日期(含端点)。"""

    name: str
    start: date
    end: date
    row: int = 0  # 输入文件中的行号(1-based,供错误定位与预览展示)

    @property
    def days(self) -> int:
        """项点总天数(含首尾)。"""
        return (self.end - self.start).days + 1


@dataclass(frozen=True)
class InvalidRow:
    """解析失败的输入行(记录原因,不中断其余行)。"""

    row: int
    error: str
    values: tuple[str, str, str] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ScheduleOptions:
    """生成选项(与 CLI 参数 / GUI 控件一一对应)。"""

    default_year: int | None = None  # 日期串缺年份时使用的年份;None 表示当前年份
    cell_mode: str = CELL_INDEX  # 日期格内容:index=第几天 / name=项点名称
    sheet: str | None = None  # 未指定时保留首个工作表
    name_col: str | None = None
    start_col: str | None = None
    end_col: str | None = None


@dataclass(frozen=True)
class ScheduleField:
    """一个业务字段对应的候选列(列字母、实际表头)和确认的列字母。"""

    title: str
    choices: tuple[tuple[str, str], ...]
    selected: str | None


@dataclass(frozen=True)
class SchedulePreview:
    """一次读取的取数依据和业务结果。即使当前表不可用，也保留可改选的来源。"""

    sheets: tuple[str, ...]
    sheet: str
    header_row: int = 0
    fields: tuple[ScheduleField, ...] = ()
    items: tuple[PlanItem, ...] = ()
    invalid: tuple[InvalidRow, ...] = ()
    error_message: str = ""
    has_formulas: bool = False


@dataclass(frozen=True)
class MonthPlan:
    """排布后的一个月块(纯计算结果,渲染只读它)。

    items: 该月活跃的项点及其逐日格子 [(项点, [(几号, 项点内第几天)])],
    按开始日期、名称排序;"项点内第几天"跨月连续编号。
    parallel: 几号 -> 并行项点数(仅保留 >=1 的日子)。
    """

    year: int
    month: int
    days: int  # 该月天数
    weekends: frozenset[int]  # 周末的"几号"集合
    items: list[tuple[PlanItem, list[tuple[int, int]]]] = field(default_factory=list)
    parallel: dict[int, int] = field(default_factory=dict)


@dataclass
class ScheduleResult:
    """生成结果。

    output 已写出即 success(允许部分输入行无效);
    全部行无效/文件不可读/输出失败时 output 为 None 并给出 error_message。
    """

    output: Path | None = None
    items: list[PlanItem] = field(default_factory=list)
    invalid: list[InvalidRow] = field(default_factory=list)
    error_message: str = ""
    warning_message: str = ""  # 输出已完成,历史等附属记录失败

    @property
    def success(self) -> bool:
        """已写出输出文件即成功(部分行无效不影响)。"""
        return self.output is not None
