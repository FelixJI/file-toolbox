"""文档 AI 建议的 CLI 边界（Qt 无关）：离线生成发送预览，用户确认后再发送一次。

只为显式选中的文件构建范围；服务配置来自显式 ``--ai-config`` 文件，不读取用户设置。
缺省只读：不加 ``--yes`` 不写任何文件也不发请求；``--yes`` 只控制本地写入，发送还须用
``--ai-send`` 指定已确认的预览文件，两者独立。预览与重建结果不一致时拒绝发送；采纳仍由
GUI/人工决定完成。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path

import typer

from file_toolbox.cli.document_batch_review import visible_json
from file_toolbox.core.document_ai import ServiceConfig, prepare_preview
from file_toolbox.core.document_batch import (
    FIELD_NAMES,
    ExportConfig,
    NamingRules,
    ReviewReport,
    ReviewSession,
    RootMap,
    ScopeMode,
    SourceRef,
    build_scope,
    load_preview,
    parse_suggestions,
    request_checked,
    write_preview,
    write_suggestions,
)
from file_toolbox.core.document_batch.models import validate_root_id
from file_toolbox.core.document_batch.rules import _unique_keys

AI_MODES = ("selected", "empty", "conflict")
_SOURCE = re.compile(r"^([^:]+):(.+)$")


def load_service_config(path: Path) -> ServiceConfig:
    """显式服务配置 JSON（与设置页同一 ``from_dict`` 规则）；不查找用户配置。"""
    try:
        raw: object = json.loads(
            path.read_bytes().decode("utf-8-sig"), object_pairs_hook=_unique_keys
        )
    except (ValueError, RecursionError) as error:
        raise ValueError("AI 服务配置须为无重复键的 UTF-8 JSON") from error
    return ServiceConfig.from_dict(raw)


def parse_selection(args: Sequence[str]) -> list[SourceRef]:
    """``ROOT_ID:相对路径`` 列表；保序去重，ID 按扫描规则校验。"""
    selected: list[SourceRef] = []
    for arg in args:
        match = _SOURCE.match(arg)
        if match is None:
            raise ValueError("--ai-select 须为 ROOT_ID:相对路径")
        root_id, relative = match.group(1), match.group(2)
        validate_root_id(root_id)
        source = SourceRef(root_id, relative)
        if source not in selected:
            selected.append(source)
    if not selected:
        raise ValueError("请求 AI 建议须用 --ai-select 显式选中文件")
    return selected


def _report(roots: RootMap, rules: NamingRules | None, exclude: Sequence[Path]) -> ReviewReport:
    return ReviewSession().build(roots, rules=rules, exclude=exclude)


def run_ai_preview(
    roots: RootMap,
    *,
    rules: NamingRules | None,
    exclude: Sequence[Path],
    config: ExportConfig,
    selection: Sequence[SourceRef],
    mode: ScopeMode,
    service: ServiceConfig,
    output: Path,
    write: bool,
) -> None:
    """离线构建范围并展示发送预览；不联网。缺省只读，加 ``--yes`` 才写入预览文件。"""
    prepared = build_scope(roots, _report(roots, rules, exclude), config, selection, mode, service)
    preview = prepare_preview(service, prepared.scope)
    lines = prepared.describe(preview)
    for line in lines[:-1]:
        typer.echo(line)
    if not write:
        typer.echo(
            f"发送预览（只读；加 --yes 才写入 {visible_json(str(output))}，不联网、不覆盖已有文件）"
        )
        return
    write_preview(output, prepared, preview)
    typer.echo(
        f"发送预览已写入：{visible_json(str(output))}（含正文片段，分享前请脱敏；不覆盖已有文件）"
    )
    typer.echo(
        f"确认无误后执行：--ai-send {visible_json(str(output))} --ai-output <建议.json> --yes"
    )


def run_ai_send(
    roots: RootMap,
    *,
    rules: NamingRules | None,
    exclude: Sequence[Path],
    config: ExportConfig,
    service: ServiceConfig,
    preview_path: Path,
    output: Path,
    send: bool,
) -> None:
    """按已确认的预览发送一次；重建结果与预览不一致、任何失败都不改投、不重发。

    预览文件是发送授权，``--yes`` 只控制本地写入与是否真的发出请求；缺省只校验并展示。
    凭据来自配置指定的环境变量。"""
    stored = load_preview(preview_path)
    prepared = build_scope(
        roots, _report(roots, rules, exclude), config, stored.selection, stored.mode, service
    )
    preview = prepare_preview(service, prepared.scope)
    if not stored.matches(preview):
        raise ValueError(
            "发送内容与已确认的预览不一致（文件、规则或服务配置已变化）；请重新生成预览并确认"
        )
    for line in stored.describe[:-1]:
        typer.echo(line)
    if not send:
        typer.echo(
            f"重建内容与预览一致（只读；加 --yes 才发送一次请求并写入 {visible_json(str(output))}）"
        )
        return
    result = request_checked(service, prepared, preview, roots)
    parsed = parse_suggestions(result, prepared, roots)
    write_suggestions(output, parsed)
    for document in parsed.documents:
        typer.echo(f"{document.source.root_id}:{visible_json(document.source.relative_path)}")
        for name in FIELD_NAMES:
            one = document.field(name)
            if one.state == "empty":
                continue
            evidence = f" 证据 {', '.join(one.evidence_ids)}" if one.evidence_ids else ""
            note = f"：{one.reason}" if one.reason else ""
            typer.echo(
                f"  {one.label}［{one.state_label}］{visible_json(one.value)}{evidence}{note}"
            )
    typer.echo(f"原始建议已写入：{visible_json(str(output))}；在 GUI 中核对证据后逐字段采纳")
