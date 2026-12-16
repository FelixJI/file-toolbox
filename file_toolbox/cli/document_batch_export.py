"""文档整理导出 CLI：与 GUI 共享同一计划与执行器；默认只读预览。"""

from pathlib import Path

import typer

from file_toolbox.cli.document_batch_review import visible_json
from file_toolbox.core.document_batch import (
    ExportConfig,
    ExportItem,
    NamingRules,
    ReviewSession,
    RootMap,
    execute_export,
    load_decisions,
    plan_export,
)

_ATTENTION = frozenset({"conflict", "failed", "unprocessed"})


def _print_item(item: ExportItem) -> None:
    source = f"{item.source.root_id}:{visible_json(item.source.relative_path)}"
    target = visible_json(item.target) if item.target is not None else "—"
    digest = f" SHA-256={item.scan.sha256[:12]}" if item.scan.sha256 else ""
    detail = f"{item.reason}（{item.error}）" if item.error else item.reason
    typer.echo(
        f"  [{item.status}] {source}{digest} → {target} | {detail}", err=item.status in _ATTENTION
    )


def _summary(items: tuple[ExportItem, ...], cancelled: bool) -> str:
    counts = {
        status: sum(item.status == status for item in items)
        for status in (
            "published",
            "publish",
            "exists_same",
            "conflict",
            "skip",
            "unprocessed",
            "failed",
        )
    }
    pending = counts.pop("publish")
    text = (
        f"新增 {counts['published'] or pending}，已存在同哈希 {counts['exists_same']}，"
        f"目标冲突 {counts['conflict']}，待定/未选跳过 {counts['skip']}，"
        f"未处理 {counts['unprocessed']}，失败 {counts['failed']}"
    )
    return f"{text}；已取消，已提交的副本保留" if cancelled else text


def run_export(
    roots: RootMap,
    *,
    rules: NamingRules | None,
    exclude: list[Path],
    decision_input: Path | None,
    config: ExportConfig,
    export_dir: Path,
    report_name: str,
    yes: bool,
) -> None:
    """预览与执行都只走人工已确认的代表；待定/未选是正常跳过，冲突与失败才非零退出。"""
    if decision_input is None:
        raise ValueError("导出须指定 --decisions；只执行人工已确认的代表，不替用户选版本")
    session = ReviewSession()
    report = session.build(roots, rules=rules, exclude=exclude)
    decisions = load_decisions(decision_input, report)
    typer.echo(
        f"人工决定已校验：{len(decisions.groups)} 组，{len(decisions.manual_reviews)} 条人工确认"
    )
    typer.echo(
        f"分类来源：人工设置 > 字段 {config.category_field or '（未设置）'} > "
        f"缺省「{config.default_category}」（补充协议「{config.supplement_category}」）"
    )
    plan = plan_export(roots, report, decisions, config, export_dir)
    if not yes:
        typer.echo(
            f"导出预览（只读；加 --yes 才复制已确认项到 {visible_json(str(plan.export_dir))}）"
        )
        for item in plan.items:
            _print_item(item)
        typer.echo(_summary(plan.items, False))
        if not plan.candidates and not plan.conflicts:
            typer.echo("没有人工确认的代表项，无可导出内容")
        if plan.items and any(item.status in _ATTENTION for item in plan.items):
            raise typer.Exit(1)
        return
    result = execute_export(
        plan,
        roots,
        report_name=report_name,
        progress=lambda current, total, name: typer.echo(
            f"  进度 {current}/{total}: {visible_json(name)}", err=True
        ),
    )
    for item in result.items:
        _print_item(item)
    typer.echo(_summary(result.items, result.cancelled))
    if result.report is None:
        typer.echo("未写入报告" if result.cancelled else "没有人工确认的代表项，未写入报告")
    elif result.report_reused:
        typer.echo(
            f"同一批次与已有报告完全一致，全部跳过；沿用已有报告（不是新结果）："
            f"{visible_json(str(result.report))}"
        )
    else:
        typer.echo(f"报告：{visible_json(str(result.report))}（不含正文，不覆盖已有文件）")
    for message in result.cleanup_errors:
        typer.echo(f"暂存清理失败：{message}", err=True)
    if result.cancelled or result.failed or result.cleanup_errors:
        raise typer.Exit(1)
