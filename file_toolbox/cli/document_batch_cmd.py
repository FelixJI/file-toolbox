"""CLI 专用文档清单入口；默认为无日志、无历史的只读预览。"""

from pathlib import Path
from typing import cast

import typer

from file_toolbox.cli.document_batch_ai import (
    AI_MODES,
    load_service_config,
    parse_selection,
    run_ai_preview,
    run_ai_send,
)
from file_toolbox.cli.document_batch_export import run_export
from file_toolbox.cli.document_batch_review import run_review
from file_toolbox.cli.document_batch_review import visible_json as _visible_json
from file_toolbox.core.document_ai import DocumentAIError, RequestCancelled
from file_toolbox.core.document_batch import (
    DEFAULT_REPORT_NAME,
    ExportConfig,
    RootMap,
    ScanCancelled,
    ScanRecord,
    ScanTally,
    ScopeMode,
    iter_scan,
    load_export_config,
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


def _run_ai(
    root_map: RootMap,
    *,
    roots: list[str] | None,
    rules_path: Path | None,
    exclude: list[Path],
    export_config: Path | None,
    ai_config: Path | None,
    ai_select: list[str],
    ai_mode: str,
    ai_preview: Path | None,
    ai_send: Path | None,
    ai_output: Path | None,
    yes: bool,
    others: bool,
) -> None:
    """AI 建议只能离线出预览或按预览发送；不与清单/审阅/导出选项混用。

    缺省只读：``--yes`` 只控制本地写入（预览/建议文件）与是否真的发出请求；
    发送还须用 ``--ai-send`` 指定已确认的预览文件，两者独立。"""
    if others:
        raise ValueError("--ai-* 不能与 --output/--decisions/--compare/--export-* 同时指定")
    if not roots:
        raise ValueError("请求 AI 建议须指定 --root")
    if ai_config is None:
        raise ValueError("请求 AI 建议须用 --ai-config 显式指定服务配置；不读取用户设置")
    if ai_preview is not None and ai_send is not None:
        raise ValueError("--ai-preview 与 --ai-send 只能指定一个")
    if ai_preview is None and ai_send is None:
        raise ValueError("须指定 --ai-preview（离线预览）或 --ai-send（按预览发送）")
    if ai_send is not None and ai_output is None:
        raise ValueError("--ai-send 须同时指定 --ai-output")
    if ai_output is not None and ai_send is None:
        raise ValueError("--ai-output 只能与 --ai-send 一起使用")
    if ai_send is not None and ai_select:
        raise ValueError("--ai-send 的选中项以预览文件为准，不能再指定 --ai-select")
    if ai_mode not in AI_MODES:
        raise ValueError(f"--ai-mode 须为 {'/'.join(AI_MODES)}")
    service = load_service_config(ai_config)
    config = load_export_config(export_config) if export_config is not None else ExportConfig()
    excluded = [
        *exclude,
        *(
            p
            for p in (rules_path, export_config, ai_config, ai_preview, ai_send, ai_output)
            if p is not None
        ),
    ]
    rules = load_rules(rules_path) if rules_path is not None else None
    if ai_preview is not None:
        run_ai_preview(
            root_map,
            rules=rules,
            exclude=excluded,
            config=config,
            selection=parse_selection(ai_select),
            mode=cast(ScopeMode, ai_mode),
            service=service,
            output=ai_preview,
            write=yes,
        )
        return
    assert ai_send is not None and ai_output is not None
    run_ai_send(
        root_map,
        rules=rules,
        exclude=excluded,
        config=config,
        service=service,
        preview_path=ai_send,
        output=ai_output,
        send=yes,
    )


@document_batch_app.callback()
def document_batch(
    roots: list[str] | None = typer.Option(None, "--root", help="显式根，格式 ID=目录，可重复"),
    rules_path: Path | None = typer.Option(None, "--rules", help="显式 UTF-8 JSON 命名规则"),
    exclude: list[Path] | None = typer.Option(None, "--exclude", help="排除文件或目录，可重复"),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="清单 .jsonl 或审阅报告 .json 新路径"
    ),
    yes: bool = typer.Option(False, "--yes", help="确认写入，须同时指定输出路径"),
    review: bool = typer.Option(False, "--review", help="按需提取正文并比较候选（离线）"),
    decisions: Path | None = typer.Option(
        None, "--decisions", help="在审阅中加载并校验已有人工决定 JSON"
    ),
    decision_output: Path | None = typer.Option(
        None, "--decision-output", help="人工决定草稿的新 .json 路径"
    ),
    compare: list[str] | None = typer.Option(
        None, "--compare", help="显式 A/B，按顺序传入两次 ROOT_ID:相对路径"
    ),
    export_dir: Path | None = typer.Option(
        None, "--export-dir", help="导出目录（publish/ 与 reports/ 分离，须在所有根之外）"
    ),
    export_config: Path | None = typer.Option(
        None, "--export-config", help="显式导出配置 JSON：缺省分类、分类字段、人工分类"
    ),
    export_report: str | None = typer.Option(
        None, "--export-report", help="reports/ 内的报告文件名（.jsonl），默认 export.jsonl"
    ),
    ai_config: Path | None = typer.Option(
        None, "--ai-config", help="显式 AI 服务配置 JSON（与设置页同格式）；不读取用户设置"
    ),
    ai_select: list[str] | None = typer.Option(
        None, "--ai-select", help="显式选中项 ROOT_ID:相对路径，可重复；只为这些文件请求建议"
    ),
    ai_mode: str = typer.Option(
        "selected",
        "--ai-mode",
        help="selected=全部字段 / empty=仅补空字段 / conflict=仅冲突字段（均逐字段判定）",
    ),
    ai_preview: Path | None = typer.Option(
        None, "--ai-preview", help="离线生成发送预览（不联网）；加 --yes 才写入新文件"
    ),
    ai_send: Path | None = typer.Option(
        None,
        "--ai-send",
        help="按已确认的预览文件发送一次请求，须指定 --ai-output；加 --yes 才发送",
    ),
    ai_output: Path | None = typer.Option(
        None, "--ai-output", help="原始建议写入的新 .json 路径（含证据片段）"
    ),
) -> None:
    """按来源扫描文档、捕获命名字段并按字节归组；默认仅预览。"""
    try:
        root_map = _roots(roots or [])
        ai_inputs = [*(p for p in (ai_config, ai_preview, ai_send, ai_output) if p is not None)]
        if ai_inputs or ai_select:
            _run_ai(
                root_map,
                roots=roots,
                rules_path=rules_path,
                exclude=exclude or [],
                export_config=export_config,
                ai_config=ai_config,
                ai_select=ai_select or [],
                ai_mode=ai_mode,
                ai_preview=ai_preview,
                ai_send=ai_send,
                ai_output=ai_output,
                yes=yes,
                others=bool(
                    output or decision_output or decisions or compare or export_dir or export_report
                ),
            )
            return
        if export_dir is not None:
            if not review or decisions is None:
                raise ValueError("导出须同时指定 --review 与 --decisions；只执行人工已确认的代表")
            if output is not None or decision_output is not None:
                raise ValueError("--export-dir 不能与 --output/--decision-output 同时指定")
            config = (
                load_export_config(export_config) if export_config is not None else ExportConfig()
            )
            run_export(
                root_map,
                rules=load_rules(rules_path) if rules_path is not None else None,
                exclude=[
                    *(exclude or []),
                    *(p for p in (rules_path, decisions, export_config) if p is not None),
                ],
                decision_input=decisions,
                config=config,
                export_dir=export_dir,
                report_name=export_report or DEFAULT_REPORT_NAME,
                yes=yes,
            )
            return
        if export_config is not None or export_report is not None:
            raise ValueError("--export-config/--export-report 须同时指定 --export-dir")
        if not review:
            if decisions is not None or decision_output is not None or compare:
                raise ValueError("人工决定或显式 A/B 须指定 --review")
            if yes and output is None:
                raise ValueError("--yes 须同时指定 --output")
        rules = load_rules(rules_path) if rules_path is not None else None
        excluded = [
            *(exclude or []),
            *(p for p in (rules_path, output, decisions, decision_output) if p is not None),
        ]
        if review:
            run_review(
                root_map,
                rules=rules,
                exclude=excluded,
                output=output,
                decision_output=decision_output,
                decision_input=decisions,
                requested=compare or [],
                yes=yes,
            )
            return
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
    except (KeyboardInterrupt, ScanCancelled, RequestCancelled) as error:
        # AI 请求的协作取消与扫描取消一样是正常结束，不是错误。
        typer.echo("文档批量操作已取消", err=True)
        raise typer.Exit(1) from error
    except DocumentAIError as error:
        typer.echo(f"错误: {error}", err=True)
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
