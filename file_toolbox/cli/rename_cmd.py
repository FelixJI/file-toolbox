"""rename 命令:批量重命名,默认预览,--yes 执行。"""

from pathlib import Path

import typer

from file_toolbox.cli.op_parser import parse_ops
from file_toolbox.common.file_utils import expand_files
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.batch_rename import FileRenameService
from file_toolbox.core.rename_execution import PlanState


def rename(
    files: list[Path] = typer.Argument(None, help="要重命名的文件"),
    op: list[str] = typer.Option([], "--op", help="操作,格式 type:key=value,可多次"),
    directory: Path | None = typer.Option(None, "--dir", help="目录(批量加入)"),
    recursive: bool = typer.Option(False, "--recursive", help="递归子目录"),
    yes: bool = typer.Option(False, "--yes", help="跳过确认直接执行(默认仅预览)"),
) -> None:
    """批量重命名文件。"""
    operations = parse_ops(op)
    if not operations:
        typer.secho("错误:至少需要一个 --op 操作", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    unresolved: set[str] = set()
    all_files = expand_files(
        files or [], directory, recursive, follow_file_links=False, unresolved=unresolved
    )
    if not all_files:
        typer.secho("错误:未选择任何文件", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    svc = FileRenameService(history_store=JsonHistoryStore() if yes else None)
    valid, msg = svc.validate_operations(operations)
    if not valid:
        typer.secho(f"错误:{msg}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    result = svc.plan_operations(all_files, operations, unresolved=unresolved)

    typer.echo("预览:")
    for old, entry in result.items():
        disk_name = f"（磁盘原名 {entry.disk_source.name}）" if entry.disk_source else ""
        typer.echo(f"  {old}{disk_name}  ->  {entry.target.name}   [{entry.message}]")

    ready = sum(entry.state == PlanState.READY for entry in result.values())
    conflict = sum(entry.state == PlanState.CONFLICT for entry in result.values())
    error = sum(entry.state == PlanState.INVALID for entry in result.values())
    typer.echo(f"\n共 {len(result)} 个文件: 就绪 {ready}, 冲突 {conflict}, 错误 {error}")

    if not yes:
        typer.echo("\n(预览模式,加 --yes 执行)")
        return

    rename_map = PathMap(
        (old, entry.target) for old, entry in result.items() if entry.state == PlanState.READY
    )
    preview_stats = PathMap(
        (path, entry.source_stat)
        for path, entry in result.items()
        if entry.state == PlanState.READY and entry.source_stat is not None
    )
    executed = svc.execute_rename_result(rename_map, preview_stats=preview_stats)
    typer.secho(f"\n已重命名 {executed.count} 个文件", fg=typer.colors.GREEN)
    for e in executed.messages:
        typer.secho(f"  失败: {e}", fg=typer.colors.YELLOW)

    if executed.messages or conflict or error:
        raise typer.Exit(1)
