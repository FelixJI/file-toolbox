"""invoice 命令:电子发票识别,导出 Excel/JSON。默认预览,--yes 执行。"""

from pathlib import Path

import typer

from file_toolbox.cli.resources import run_reported
from file_toolbox.common.file_utils import expand_files
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.invoice.dedupe import KEEP_ALL, MARK
from file_toolbox.core.invoice.service import InvoiceService, plan_exports

_DEFAULT_OUTPUT = "发票结果.xlsx"
_YELLOW = typer.colors.YELLOW


def invoice(
    files: list[Path] = typer.Argument(None, help="发票文件(zip/xml/ofd/pdf)"),
    directory: Path | None = typer.Option(None, "--dir", help="目录批量加入"),
    recursive: bool = typer.Option(False, "--recursive", help="递归子目录"),
    fmt: str = typer.Option("excel", "--format", help="excel|json|both"),
    output: Path = typer.Option(_DEFAULT_OUTPUT, "--output", "-o", help="输出路径"),
    dedupe: str = typer.Option(KEEP_ALL, "--dedupe", help="keep_all|dedupe|mark"),
    yes: bool = typer.Option(False, "--yes", help="跳过预览直接导出(默认仅预览)"),
) -> None:
    """识别电子发票(PDF/OFD/XML),导出 Excel 或 JSON。"""
    unresolved: set[str] = set()
    all_files = expand_files(files or [], directory, recursive, unresolved=unresolved)
    if not all_files:
        typer.secho("错误:未选择任何文件", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    valid_dedupe = InvoiceService.supported_dedupe_strategies()
    if dedupe not in valid_dedupe:
        typer.secho(
            f"错误:无效的 --dedupe 策略: {dedupe}(可选: {', '.join(valid_dedupe)})",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    valid_fmt = InvoiceService.supported_formats()
    if fmt not in valid_fmt:
        typer.secho(
            f"错误:无效的 --format: {fmt}(可选: {', '.join(valid_fmt)})",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    svc = InvoiceService(history_store=JsonHistoryStore() if yes else None)
    result = svc.parse_files(all_files, dedupe_strategy=dedupe, unresolved=unresolved)
    marked = sum(1 for inv in result.invoices if inv.is_duplicate)

    # 预览输出:写入前区分 可导出 / 已标记或拟移除 / 待核对 / 解析失败
    typer.echo("预览:")
    for inv in result.invoices:
        mark = " [重复]" if inv.is_duplicate else ""
        typer.echo(
            f"  {inv.invoice_number} | {inv.amount_with_tax} | "
            f"{inv.parse_method} | {inv.source_file}{mark}"
        )
    if result.duplicates:
        typer.echo(f"\n去重移除 {len(result.duplicates)} 条:")
        for d in result.duplicates:
            typer.echo(f"  {d.invoice_number} | {d.parse_method} | {d.source_file}")
    if result.pending:
        scope = "仅标记，仍在汇总内" if dedupe == MARK else "去重时不计入汇总"
        typer.secho(f"\n待核对 {len(result.pending)} 条（{scope}，请核对原件）:", fg=_YELLOW)
        for p in result.pending:
            typer.secho(
                f"  {p.invoice_number or '无票号'} | {p.amount_with_tax} | {p.parse_method} | "
                f"{p.source_file} | {p.review_reason}",
                fg=_YELLOW,
            )
    if result.failed:
        typer.echo(f"\n失败 {len(result.failed)} 条:")
        for f in result.failed:
            typer.secho(f"  {f.file}: {f.reason}", fg=_YELLOW)
    typer.echo(
        f"\n共 {len(all_files)} 个文件: 可导出 {len(result.invoices)}, 重复标记 {marked}, "
        f"去重移除 {len(result.duplicates)}, 待核对 {len(result.pending)}, 失败 {len(result.failed)}"
    )

    if not result.invoices:
        if result.pending:
            typer.secho(
                f"去重未全部完成：{len(result.pending)} 条待核对未按重复处理，"
                "没有可导出的发票，未生成汇总。",
                fg=_YELLOW,
            )
        else:
            typer.secho("没有可导出的发票，请检查解析失败的文件。未生成汇总。", fg=_YELLOW)
        if yes:
            raise typer.Exit(1)
        return
    if not yes:
        try:
            targets = plan_exports(output, fmt)
        except (ValueError, OSError) as error:
            typer.secho(f"无法规划导出路径：{error}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from error
        for path in targets:
            if path.is_dir():
                typer.secho(f"无法导出，目标为目录: {path}", fg=_YELLOW)
                break
            typer.echo(f"  预计导出到 {path}")
        typer.echo("(预览模式，加 --yes 导出。重名自动编号，不覆盖已有文件，以实际导出路径为准)")
        return

    try:
        written, export_failed = run_reported(
            lambda: svc.export(
                result,
                output,
                fmt=fmt,
                dedupe_strategy=dedupe,
                file_count=len(all_files),
                invoice_count=len(result.invoices),
            )
        )
    except KeyboardInterrupt as interrupt:
        for note in getattr(interrupt, "__notes__", ()):
            typer.secho(note, fg=_YELLOW, err=True)
        raise
    typer.secho(f"\n已导出 {len(written)} 个文件:", fg=typer.colors.GREEN)
    for w in written:
        typer.echo(f"  {w}")

    if result.pending:
        typer.secho(
            f"\n核对未全部完成：{len(result.pending)} 条待核对，请按待核对清单检查原件。",
            fg=_YELLOW,
        )
    if result.failed or export_failed or result.pending:
        raise typer.Exit(1)
