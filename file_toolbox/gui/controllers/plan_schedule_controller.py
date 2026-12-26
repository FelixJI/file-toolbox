"""计划排布 Tab 业务编排:控件值→选项映射、结果行构造、汇总文案(无 Qt 依赖)。

与 excel_merge controller 同范式:View 把 Qt 控件值读成纯 Python 快照,
controller 做纯 Python 编排,可无 Qt 单测。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from file_toolbox.core.plan_schedule import (
    CELL_INDEX,
    CELL_NAME,
    ScheduleOptions,
    SchedulePreview,
    ScheduleResult,
)

# ---- 展示常量(自 generated/ui_plan_schedule_dialog.py 迁入;布局文本的权威源是
# forms/plan_schedule_dialog.ui,此处常量与其保持一致并由生成契约测试校验) ----

# 结果表格列头(与解析结果字段一一对应)
HEADERS = ["项点", "开始", "结束", "天数", "状态"]

# 年份选择范围(日期串缺年份时补全用;对应 .ui 中 spin_year 的 min/max)
YEAR_MIN = 2000
YEAR_MAX = 2100

# 日期格内容下拉框文案(索引顺序与 _CELL_BY_INDEX 一一对应)
CELL_LABELS = ["第几天(1,2,3…)", "项点名称(第x列/批次)"]

# 下拉框索引 -> 常量值(顺序与 CELL_LABELS 一致)
_CELL_BY_INDEX = (CELL_INDEX, CELL_NAME)


def _clamp_index(index: int, size: int) -> int:
    """下拉框索引越界时夹回有效范围(防御性,Qt 索引正常不会越界)。"""
    return max(0, min(index, size - 1))


class PlanScheduleController:
    """计划排布 Tab 的业务编排(无 Qt 依赖)。"""

    @staticmethod
    def build_options(year: int | None, cell_index: int = 0) -> ScheduleOptions:
        """年份/格子内容控件值 -> ScheduleOptions(年份 None 表示用当前年份)。"""
        cell = _CELL_BY_INDEX[_clamp_index(cell_index, len(_CELL_BY_INDEX))]
        return ScheduleOptions(default_year=year, cell_mode=cell)

    @staticmethod
    def format_progress(cur: int, total: int, msg: str) -> str:
        """进度文案:"[cur/total] msg"。"""
        return f"[{cur}/{total}] {msg}"

    @staticmethod
    def result_rows(
        result: ScheduleResult | SchedulePreview,
    ) -> list[tuple[list[str], bool]]:
        """结果表格行:项点行 + 无效行(无效行标记失败底色)。"""
        state = "待排布"
        if isinstance(result, ScheduleResult):
            state = "已排布" if result.success else "未生成"
        rows: list[tuple[list[str], bool]] = [
            (
                [
                    item.name,
                    str(item.start),
                    str(item.end),
                    f"{item.days}天",
                    state,
                ],
                False,
            )
            for item in result.items
        ]
        for inv in result.invalid:
            values = inv.values or (f"第{inv.row}行", "", "")
            rows.append(([*values, "", f"无效:{inv.error}"], True))
        return rows

    @staticmethod
    def summarize(result: ScheduleResult) -> str:
        """生成结束后的状态栏一行摘要。"""
        if not result.success:
            return f"失败:{result.error_message or '未生成输出'}"
        assert result.output is not None
        invalid = f",{len(result.invalid)} 行无效" if result.invalid else ""
        summary = f"已排布 {len(result.items)} 个项点{invalid} -> {result.output}"
        return f"{summary}\n{result.warning_message}" if result.warning_message else summary

    @staticmethod
    def summarize_preview(
        preview: SchedulePreview, output: Path, peak: tuple[int, date] | None
    ) -> str:
        """把实际影响与预计去向分行展示，桌面上的歧义提示指向对应的下拉框。"""
        parts = [f"工作表「{preview.sheet}」"]
        if preview.error_message:
            missing = [
                field.title
                + "可选"
                + "、".join(f"{col}{preview.header_row}" for col, _ in field.choices)
                for field in preview.fields
                if field.selected is None
            ]
            if missing:
                return " · ".join(parts + missing) + "。请在上方选列后重新预览。"
            return f"{parts[0]} · {preview.error_message}"
        parts += [f"有效 {len(preview.items)} 项", f"异常 {len(preview.invalid)} 行"]
        if preview.items and peak:
            first = min(item.start for item in preview.items)
            last = max(item.end for item in preview.items)
            parts += [f"{first} 至 {last}", f"最大并行 {peak[0]} 项（{peak[1]}）"]
        lines = [" · ".join(parts)]
        if preview.has_formulas:
            lines.append("公式仅读取已保存的结果，请确认已重算并保存。")
        if preview.items:
            lines.append(f"预计写入 {output}（重名时另存）")
        else:
            lines.append("没有可排布的项点，请检查清单后重新预览。")
        return "\n".join(lines)
