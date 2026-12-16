"""CLI 专用文档清单入口；默认为无日志、无历史的只读预览。"""

import json
from pathlib import Path

import typer

from file_toolbox.core.document_batch import (
    RootMap,
    ScanCancelled,
    ScanRecord,
    ScanTally,
    iter_scan,
    load_rules,
    write_manifest,
)

COMMAND_NAME = "document-batch"
document_batch_app = typer.Typer(invoke_without_command=True, subcommand_metavar="")


def _roots(args: list[str]) -> RootMap:
    roots: dict[str, Path] = {}
    for arg in args:
        root_id, separator, path = arg.partition("=")
        if not separator or not path:
            raise ValueError("--root 须为 ID=目录，可重复指定")
        if root_id in roots:
            raise ValueError("--root 的 ID 不得重复")
        roots[root_id] = Path(path)
    return RootMap(roots)


def _visible_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False).encode("utf-8", "backslashreplace").decode("utf-8")


def _print_record(record: ScanRecord) -> None:
    relative = _visible_json(record.source.relative_path)
    label = f"  {record.source.root_id}:{relative} [{record.status}]"
    if record.issue is not None:
        issue = record.issue
        codes = (
            f" (errno={issue.errno}, winerror={issue.winerror})"
            if (issue.errno is not None or issue.winerror is not None)
            else ""
        )
        typer.echo(f"{label} {issue.message}{codes}", err=record.status != "skipped")
        return
    fields = {
        name: {
            "value": decision.selected.value,
            "source": decision.selected.source,
            "conflict": decision.conflict,
        }
        for name, decision in record.fields.items()
    }
    typer.echo(f"{label} SHA-256={record.sha256} {_visible_json(fields)}")


@document_batch_app.callback()
def document_batch(
    roots: list[str] | None = typer.Option(None, "--root", help="显式根，格式 ID=目录，可重复"),
    rules_path: Path | None = typer.Option(None, "--rules", help="显式 UTF-8 JSON 命名规则"),
    exclude: list[Path] | None = typer.Option(None, "--exclude", help="排除文件或目录，可重复"),
    output: Path | None = typer.Option(None, "--output", "-o", help="清单路径，须为新 .jsonl 文件"),
    yes: bool = typer.Option(False, "--yes", help="确认写清单，须同时指定 --output"),
) -> None:
    """按来源扫描文档、捕获命名字段并按字节归组；默认仅预览。"""
    try:
        root_map = _roots(roots or [])
        if yes and output is None:
            raise ValueError("--yes 须同时指定 --output")
        rules = load_rules(rules_path) if rules_path is not None else None
        excluded = [*(exclude or []), *(p for p in (rules_path, output) if p is not None)]
        records = iter_scan(root_map, rules=rules, exclude=excluded)
        if yes and output is not None:

            def report(record: ScanRecord) -> ScanRecord:
                if record.status in ("unavailable", "changed"):
                    _print_record(record)
                return record

            summary = write_manifest(output, root_map, map(report, records))
            typer.echo("已写入清单（不覆盖已有文件）")
        else:
            typer.echo("预览（只读；指定 --output 并加 --yes 才写清单）")
            tally = ScanTally()
            for record in records:
                _print_record(record)
                tally.add(record)
            summary = tally.summary()
    except (KeyboardInterrupt, ScanCancelled) as error:
        typer.echo("文档批量操作已取消", err=True)
        raise typer.Exit(1) from error
    except OSError as error:
        # CLI 同样不泄露操作系统错误附带的绝对路径。
        typer.echo(
            f"错误: 无法读写规则或清单（{error.strerror or type(error).__name__}）", err=True
        )
        raise typer.Exit(1) from error
    except ValueError as error:
        typer.echo(f"错误: {error}", err=True)
        raise typer.Exit(1) from error
    typer.echo(
        f"记录 {summary.records}: 成功 {summary.ok}, 跳过 {summary.skipped}, "
        f"不可访问 {summary.unavailable}, 已变化 {summary.changed}; "
        f"内容组 {summary.content_groups}, 同字节多来源组 {summary.duplicate_groups}"
    )
    if summary.failed:
        raise typer.Exit(1)
