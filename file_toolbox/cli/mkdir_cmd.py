"""mkdir 命令:批量创建文件夹层级,默认预览,--yes 执行。"""

from pathlib import Path

import typer

from file_toolbox.cli.resources import run_reported
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.core.batch_mkdir import ConflictStrategy, FolderCreatorService

_STRATEGY_MAP = {"skip": ConflictStrategy.SKIP, "merge": ConflictStrategy.MERGE}


def mkdir(
    root: Path = typer.Option(Path("."), "--root", help="根目录"),
    levels: list[str] = typer.Option([], "--levels", help='层级,用 / 分隔,如 "部门A/项目1"'),
    from_table: Path | None = typer.Option(
        None, "--from-table", help="从 UTF-8 制表符分隔文件读结构，不能与 --levels 同用"
    ),
    on_conflict: str = typer.Option("merge", "--on-conflict", help="skip|merge"),
    yes: bool = typer.Option(False, "--yes", help="确认创建目录(默认仅预览)"),
) -> None:
    """批量创建文件夹。"""
    if on_conflict not in _STRATEGY_MAP:
        raise typer.BadParameter("必须为 skip 或 merge", param_hint="--on-conflict")
    strategy = _STRATEGY_MAP[on_conflict]
    svc = FolderCreatorService()
    structures: list[tuple[str, ...]] = []
    line_numbers: list[int] | None = None

    if from_table:
        if levels:
            typer.secho("不能同时使用 --from-table 和 --levels，请选择一种输入方式。", err=True)
            raise typer.Exit(1)
        try:
            text = from_table.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            typer.secho(
                f"无法读取「{from_table}」，请另存为 UTF-8 制表符分隔文本后重试。",
                err=True,
            )
            raise typer.Exit(1) from exc
        except OSError as exc:
            typer.secho(f"无法读取清单「{from_table}」，请检查路径和权限。({exc})", err=True)
            raise typer.Exit(1) from exc
        vr = svc.parse_excel_table_data(text, keep_spaces=True)
        if not vr.valid:
            typer.secho(f"错误:{vr.error_message}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        if vr.invalid_folders:
            typer.echo(f"有 {len(vr.invalid_folders)} 个名称含无效字符，将替换为 _。")
        structures = vr.folder_structure
        line_numbers = vr.line_numbers
    else:
        for lv in levels:
            structures.append(tuple(lv.split("/")))

    if not structures:
        typer.secho("错误:未提供层级(--levels 或 --from-table)", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    items = svc.build_folder_paths(
        root,
        structures,
        transform=(lambda name: svc.replace_special_chars(name.strip()))
        if from_table
        else svc.replace_special_chars,
        line_numbers=line_numbers,
    )
    typer.echo(f"预览 {len(items)} 行，根目录 {root.absolute()}:")
    for original, item in zip(structures, items, strict=True):
        source = "/".join(original)
        target = str(item.path)
        if item.issue:
            target = source
        elif original != item.levels:
            target = f"{source} → {target}"
        typer.echo(f"  第 {item.line} 行 [{item.status}] {target}")
        if item.notice:
            typer.echo(f"    {item.notice}")

    if any(item.issue for item in items):
        typer.secho("请先更正清单，未创建任何目录。", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not yes:
        if any(item.blocked_by is not None for item in items):
            raise typer.Exit(1)
        typer.echo("(预览模式,加 --yes 创建目录，重复行只处理一次)")
        return

    executor = FolderCreatorService(history_store=JsonHistoryStore())
    result, history_failed = run_reported(
        lambda: executor.create_folders(
            items, strategy, root=str(root), structure_count=len(structures)
        )
    )
    typer.secho(
        f"\n完成: 新建 {result.created_count}, 跳过 {result.skipped_count}, "
        f"保留 {result.kept_count}, 重复 {result.duplicate_count}, 共 {result.total_count} 行",
        fg=typer.colors.GREEN if result.success else typer.colors.RED,
    )
    if not result.success:
        typer.secho(result.error_message, fg=typer.colors.RED, err=True)
    if not result.success or history_failed:
        raise typer.Exit(1)
