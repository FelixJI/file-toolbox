"""replace 命令:批量内容替换。"""

from pathlib import Path

import typer

from file_toolbox.cli.op_parser import parse_ops
from file_toolbox.cli.resources import close_on_exit, run_reported
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.batch_replace import ContentReplaceService


def replace(
    files: list[Path] = typer.Argument(None, help="要处理的文件"),
    op: list[str] = typer.Option([], "--op", help="操作,格式 type:key=value,可多次"),
    yes: bool = typer.Option(False, "--yes", help="跳过预览直接执行"),
    keep_backup: bool = typer.Option(True, "--keep-backup/--no-backup", help="保留备份"),
) -> None:
    """按规则顺序批量替换 TXT、Markdown、Word 和 Excel 文件内容。"""
    operations = parse_ops(op)
    if not operations:
        typer.secho("错误:至少需要一个 --op 操作", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not files:
        typer.secho("错误:未提供文件", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    svc = ContentReplaceService(history_store=JsonHistoryStore() if yes else None)
    with close_on_exit(lambda: svc.close(strict=True)):
        valid, msg = svc.validate_operations(operations)
        if not valid:
            typer.secho(f"错误:{msg}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)

        if not yes:
            typer.echo("匹配预览")
            result = svc.preview_replace(files, operations)
            matched = failed = 0
            for f, info in result.items():
                if info["failed"]:
                    failed += 1
                    typer.secho(f"  {f}: {info['status']}", fg=typer.colors.RED, err=True)
                    continue
                note = "（应用全部规则后内容不变）" if info["unchanged"] else ""
                typer.echo(f"  {f}: {info['match_count']} 处匹配{note}")
                matched += info["match_count"]
            if any(info["estimated"] and not info["failed"] for info in result.values()):
                typer.echo("Word 和 Excel 的匹配数为估算值。")
            typer.echo(f"\n总匹配 {matched} 处。")
            if failed:
                typer.secho(
                    f"{failed} 个文件预览失败，请检查文件和规则。", fg=typer.colors.RED, err=True
                )
                raise typer.Exit(1)
            policy = "写入前自动备份" if keep_backup else "当前选项不备份原文件"
            typer.echo(f"本次只预览，加 --yes 执行。{policy}。")
            return

        (success, total, errors), history_failed = run_reported(
            lambda: svc.execute_replace(files, operations, keep_backup=keep_backup)
        )
        typer.secho(f"\n完成: 处理 {success} 个文件, 替换 {total} 处", fg=typer.colors.GREEN)
        for e in errors:
            typer.secho(f"  失败: {e}", fg=typer.colors.YELLOW)
        if errors or history_failed:
            raise typer.Exit(1)
