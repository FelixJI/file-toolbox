"""plan-schedule 命令:项点清单生成按月排布表。默认预览,--yes 执行。"""

from pathlib import Path

import typer

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.plan_schedule import (
    CELL_INDEX,
    DEFAULT_OUTPUT_NAME,
    SUPPORTED_CELL_MODES,
    SUPPORTED_SUFFIXES,
    InvalidRow,
    PlanScheduleService,
    ScheduleOptions,
    SchedulePreview,
)


def plan_schedule(
    input_path: Path = typer.Argument(
        None, help="项点清单 Excel(.xlsx/.xlsm),需含 项点名称/起始日期/终止日期 列"
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help=f"输出文件(默认:输入文件目录下的 {DEFAULT_OUTPUT_NAME})"
    ),
    year: int | None = typer.Option(
        None, "--year", help="日期缺年份时使用的年份(如 9-17;默认取当前年份)"
    ),
    cell: str = typer.Option(
        CELL_INDEX,
        "--cell",
        help="日期格内容:index=项点内第几天(默认),name=项点名称(如 第x列/批次)",
    ),
    sheet: str | None = typer.Option(None, "--sheet", help="工作表名，默认读取首个工作表"),
    name_col: str | None = typer.Option(None, "--name-col", help="项点名称列字母，如 A"),
    start_col: str | None = typer.Option(None, "--start-col", help="起始日期列字母，如 B"),
    end_col: str | None = typer.Option(None, "--end-col", help="终止日期列字母，如 C"),
    yes: bool = typer.Option(False, "--yes", help="跳过预览直接生成(默认仅预览)"),
) -> None:
    """按项点起止日期生成按月排布表(标记周末、日期格写第几天或项点名称、逐日并行数)。"""
    if input_path is None:
        typer.secho("错误:缺少项点清单文件参数", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not input_path.is_file():
        typer.secho(f"错误:输入文件不存在:{input_path}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if input_path.suffix.lower() not in SUPPORTED_SUFFIXES:
        typer.secho(
            f"错误:不支持的格式 {input_path.suffix or '(无后缀)'},"
            f"仅支持 {'/'.join(SUPPORTED_SUFFIXES)}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)
    if cell not in SUPPORTED_CELL_MODES:
        typer.secho(
            f"错误:无效的 --cell: {cell}(可选: {'/'.join(SUPPORTED_CELL_MODES)})",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    if output is None:
        output = input_path.parent / DEFAULT_OUTPUT_NAME
    elif output.is_dir():
        typer.secho(
            f"请为输出指定文件名，如 {output / DEFAULT_OUTPUT_NAME}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(1)

    options = ScheduleOptions(
        default_year=year,
        cell_mode=cell,
        sheet=sheet,
        name_col=name_col,
        start_col=start_col,
        end_col=end_col,
    )
    svc = PlanScheduleService(history_factory=JsonHistoryStore)
    try:
        preview = svc.preview(input_path, options)
    except ValueError as e:
        typer.secho(f"错误:{e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from e

    _print_source(preview, sheet is None)
    if preview.error_message:
        typer.secho(f"错误:{preview.error_message}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not yes:
        items, invalid = list(preview.items), list(preview.invalid)
        if not items:
            _print_invalid(invalid)
            typer.secho("错误:没有可解析的项点", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        months = svc.plan(items)
        typer.echo(f"共 {len(items)} 个项点:")
        for it in items:
            typer.echo(f"  {it.name}  {it.start} ~ {it.end} ({it.days}天)")
        _print_invalid(invalid)
        if months:
            first, last = months[0], months[-1]
            typer.echo(
                f"覆盖 {first.year}年{first.month}月 ~ {last.year}年{last.month}月"
                f"({len(months)} 个月)"
            )
            peak = PlanScheduleService.peak_parallel(months)
            if peak is not None:
                typer.echo(f"最大并行 {peak[0]} 个项点({peak[1]})")
        try:
            destination = svc.preview_output(output)
        except (OSError, ValueError) as exc:
            typer.secho(f"输出错误：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"\n预览模式,加 --yes 预计生成 -> {destination}（同名自动编号，以完成时为准）")
        return

    result = svc.generate_preview(
        preview,
        output,
        options.cell_mode,
        progress_callback=lambda c, t, m: typer.echo(f"  [{c}/{t}] {m}"),
    )
    _print_invalid(result.invalid)
    if result.warning_message:
        typer.secho(result.warning_message, fg=typer.colors.YELLOW, err=True)
    if result.success:
        assert result.output is not None
        typer.secho(f"\n完成: {len(result.items)} 个项点 -> {result.output}", fg=typer.colors.GREEN)
    else:
        typer.secho(f"\n失败: {result.error_message}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


def _print_source(preview: SchedulePreview, default_sheet: bool) -> None:
    if len(preview.sheets) > 1:
        typer.echo(f"可用工作表（--sheet 选择）：{'、'.join(preview.sheets)}")
    if preview.sheet not in preview.sheets:
        return
    origin = "默认首表" if default_sheet else "指定工作表"
    typer.echo(f"{origin}「{preview.sheet}」")
    for field in preview.fields:
        if field.selected is not None:
            title = dict(field.choices)[field.selected]
            typer.echo(f"  {field.title} ← {field.selected}{preview.header_row}「{title}」")
    if preview.has_formulas:
        typer.echo("表内有公式，仅读取文件中已保存的结果。如已修改，请先重算并保存。")


def _print_invalid(invalid: list[InvalidRow]) -> None:
    """预览/执行输出里标出无效行(黄色,不中断)。"""
    for inv in invalid:
        typer.secho(f"  第{inv.row}行 [无效] {inv.error}", fg=typer.colors.YELLOW)
