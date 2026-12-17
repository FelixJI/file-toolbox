"""文档 AI 建议的 CLI 边界（Qt 无关）：离线生成发送预览，用户确认后再发送一次。

只为显式选中的文件构建范围；服务配置来自显式 ``--ai-config`` 文件，不读取用户设置。
缺省只读：不加 ``--yes`` 不写任何文件也不发请求；``--yes`` 只控制本地写入，发送还须用
``--ai-send`` 指定已确认的预览文件，两者独立。预览与重建结果不一致时拒绝发送；采纳仍由
GUI/人工决定完成。

批量模式（#194，``--ai-batch-preview``/``--ai-batch-send``）复用同一报告、范围与核对入口：
每个文件一个请求，并发、预算、重试与缓存时效在预览时确定并随预览文件一起确认，发送时原样
沿用、不得更改；可用 ``--ai-only``/``--ai-skip`` 显式选择或 ``--ai-retry-failed`` 只重跑失败项。
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

import typer

from file_toolbox.cli.document_batch_review import visible_json
from file_toolbox.core.document_ai import (
    BatchLimits,
    CredentialResolver,
    DocumentAIError,
    ServiceConfig,
    SuggestionCache,
    environment_credential,
    errors,
    prepare_preview,
)
from file_toolbox.core.document_ai.client import Cancel
from file_toolbox.core.document_batch import (
    FIELD_NAMES,
    ExportConfig,
    FieldBatch,
    FieldBatchResult,
    NamingRules,
    ReviewReport,
    ReviewSession,
    RootMap,
    ScopeMode,
    SourceRef,
    build_scope,
    failed_sources,
    load_batch_preview,
    load_preview,
    matches_batch,
    parse_suggestions,
    plan_field_batch,
    read_batch_statuses,
    request_checked,
    run_field_batch,
    write_batch_preview,
    write_batch_suggestions,
    write_preview,
    write_suggestions,
)
from file_toolbox.core.document_batch.decisions import check_new_json
from file_toolbox.core.document_batch.models import validate_root_id
from file_toolbox.core.document_batch.rules import _unique_keys

AI_MODES = ("selected", "empty", "conflict")
BATCH_WORKERS = 2
"""批量建议的缺省并发上限；预算缺省等于合并后的请求数，重试与缓存缺省关闭。"""
_SOURCE = re.compile(r"^([^:]+):(.+)$")
_ERROR_LABELS: dict[str, str] = {
    cls.code: cls.default_message
    for cls in vars(errors).values()
    if isinstance(cls, type) and issubclass(cls, DocumentAIError) and cls is not DocumentAIError
} | {
    "stale": "输入、配置或决定在期间已变化，响应作废",
    "budget": "请求预算已用尽",
    "invalid_result": "响应未通过本地核对",
}
_STATUS_LABELS = {
    "success": "成功",
    "shared": "合并共享",
    "hit": "缓存命中",
    "failed": "失败",
    "cancelled": "取消",
    "skipped": "跳过",
}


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


# ------------------------------------------------------------------ 批量（#194）
def batch_limits(
    workers: int | None, requests: int | None, retries: int | None, count: int
) -> BatchLimits:
    """预览时确定、随预览一并确认的调度限额；未指定的预算等于合并后的请求数。"""
    try:
        return BatchLimits(
            BATCH_WORKERS if workers is None else workers,
            max(1, count) if requests is None else requests,
            0 if retries is None else retries,
        )
    except ValueError as error:
        raise ValueError(f"--ai-workers/--ai-requests/--ai-retries 无效：{error}") from None


def run_ai_batch_preview(
    roots: RootMap,
    *,
    rules: NamingRules | None,
    exclude: Sequence[Path],
    config: ExportConfig,
    selection: Sequence[SourceRef],
    mode: ScopeMode,
    service: ServiceConfig,
    workers: int | None,
    requests: int | None,
    retries: int | None,
    cache_seconds: int,
    output: Path,
    write: bool,
) -> None:
    """离线为每个选中文件独立构建范围并展示批量预览；不读缓存、不联网。

    并发、预算、重试与缓存时效在此确定并随预览文件一起确认；缺省只读，加 ``--yes`` 才写入。"""
    report = _report(roots, rules, exclude)
    batch = plan_field_batch(
        roots, report, config, selection, mode, service, limits=BatchLimits(1, 1)
    )
    batch = replace(
        batch,
        limits=batch_limits(workers, requests, retries, batch.send_count()),
        cache_seconds=cache_seconds,
    )
    lines = batch.describe(bodies=False)
    for line in lines:
        typer.echo(line)
    if not write:
        typer.echo(
            f"批量发送预览（只读；加 --yes 才写入 {visible_json(str(output))}，不联网、不覆盖已有文件）"
        )
        return
    write_batch_preview(output, batch, lines)
    typer.echo(
        f"批量发送预览已写入：{visible_json(str(output))}（含正文片段，分享前请脱敏；不覆盖已有文件）"
    )
    typer.echo(
        "确认无误后执行：--ai-batch-send "
        f"{visible_json(str(output))} --ai-output <建议.json> --yes"
        "；可用 --ai-only/--ai-skip 显式选择或 --ai-retry-failed 只重跑失败项"
    )


def batch_subset(
    batch: FieldBatch,
    *,
    only: Sequence[str],
    skip: Sequence[str],
    retry_failed: Path | None,
) -> tuple[set[int], list[str]]:
    """决定本次真正发送的下标与说明；跳过项不读缓存也不发送。

    ``--ai-retry-failed`` 只重跑上次 ``failed`` 的项（取消与跳过须用 ``--ai-only`` 显式选择）；
       三种方式互斥，都不指定则发送全部。"""
    everything = set(range(len(batch.items)))
    known = {item.source for i, item in enumerate(batch.items)}
    if retry_failed is not None:
        if only or skip:
            raise ValueError("--ai-retry-failed 不能与 --ai-only/--ai-skip 同时指定")
        rerun = failed_sources(read_batch_statuses(retry_failed))
        if not rerun <= known:
            raise ValueError("--ai-retry-failed 的失败清单含当前批次以外的文件；请重新生成预览")
        send = {i for i, item in enumerate(batch.items) if item.source in rerun}
        notes = [
            f"只重跑上次失败的 {len(send)} 项；上次成功、命中、取消与跳过的项都不发送"
            "（取消项可用 --ai-only 显式重跑）"
        ]
    elif only and skip:
        raise ValueError("--ai-only 与 --ai-skip 只能指定一个")
    elif only or skip:
        chosen = set(parse_selection(only or skip))
        if not chosen <= known:
            raise ValueError("--ai-only/--ai-skip 含当前批次以外的文件；请重新生成预览")
        send = {i for i, item in enumerate(batch.items) if (item.source in chosen) == bool(only)}
        notes = [
            f"只发送显式选择的 {len(send)} 项，其余跳过"
            if only
            else f"跳过 {len(everything - send)} 项"
        ]
    else:
        return everything, []
    if not send:
        raise ValueError("没有可发送的项；请用 --ai-only 显式选择要重跑的文件")
    return send, notes


def _interruptible(work: Callable[[Cancel], FieldBatchResult]) -> tuple[FieldBatchResult, bool]:
    """主线程可被 Ctrl+C 打断：置取消标志后等批次按协作取消收尾，仍拿到逐项统计。"""
    stopped = threading.Event()
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["result"] = work(stopped.is_set)
        except BaseException as error:  # noqa: BLE001 - 在主线程重新抛出
            outcome["error"] = error

    worker = threading.Thread(target=run, name="document-ai-batch-cli")
    worker.start()
    interrupted = False
    try:
        while worker.is_alive():
            worker.join(0.1)
    except KeyboardInterrupt:
        interrupted = True
        stopped.set()
        worker.join()
    if "error" in outcome:
        raise cast(BaseException, outcome["error"])
    return cast(FieldBatchResult, outcome["result"]), interrupted


def _echo_outcomes(result: FieldBatchResult, interrupted: bool) -> None:
    for outcome in result.outcomes:
        line = f"  [{_STATUS_LABELS[outcome.status]}] {outcome.source.root_id}:{visible_json(outcome.source.relative_path)}"
        if outcome.attempts:
            line += f"（请求 {outcome.attempts} 次）"
        if outcome.error:
            line += f"：{_ERROR_LABELS.get(outcome.error) or DocumentAIError.default_message}"
        if outcome.cache_warning:
            line += "；缓存读写失败，建议未缓存"
        typer.echo(line)
        if outcome.suggestions is None:
            continue
        for document in outcome.suggestions.documents:
            for name in FIELD_NAMES:
                one = document.field(name)
                if one.state == "empty":
                    continue
                evidence = f" 证据 {', '.join(one.evidence_ids)}" if one.evidence_ids else ""
                note = f"：{one.reason}" if one.reason else ""
                typer.echo(
                    f"    {one.label}［{one.state_label}］{visible_json(one.value)}{evidence}{note}"
                )
    counts = result.counts()
    summary = (
        f"成功 {counts['success'] + counts['shared']}、命中 {counts['hit']}、失败 {counts['failed']}、"
        f"取消 {counts['cancelled']}、跳过 {counts['skipped']}"
    )
    typer.echo(summary + ("；用户中途取消，已完成的项已保留" if interrupted else ""))


def run_ai_batch_send(
    roots: RootMap,
    *,
    rules: NamingRules | None,
    exclude: Sequence[Path],
    config: ExportConfig,
    service: ServiceConfig,
    preview_path: Path,
    output: Path,
    send: bool,
    only: Sequence[str],
    skip: Sequence[str],
    retry_failed: Path | None,
    credential_resolver: CredentialResolver = environment_credential,
) -> None:
    """按已确认的批次预览同步发送；并发、预算、重试与缓存时效原样取自预览文件。

    重建结果与预览逐项不一致、任何失败都不改投、不重发；跳过项不读缓存、不发送。缺省只读：
    展示完整内容（含正文）供再次确认，加 ``--yes`` 才发送并写入逐项结果。"""
    stored = load_batch_preview(preview_path)
    batch = plan_field_batch(
        roots,
        _report(roots, rules, exclude),
        config,
        stored.selection,
        stored.mode,
        service,
        limits=stored.limits,
        cache_seconds=stored.cache_seconds,
    )
    if not matches_batch(stored, batch):
        raise ValueError(
            "发送内容与已确认的批次预览不一致（文件、规则或服务配置已变化）；请重新生成预览并确认"
        )
    chosen, notes = batch_subset(batch, only=only, skip=skip, retry_failed=retry_failed)
    for line in batch.describe(chosen, notes, bodies=not send):
        typer.echo(line)
    if not send:
        typer.echo(
            f"重建内容与预览一致（只读；加 --yes 才发送 {len(chosen)} 项并写入 {visible_json(str(output))}）"
        )
        return
    cache = SuggestionCache(stored.cache_seconds)
    if check_new_json(output).resolve() == cache.path.resolve():
        raise ValueError("结果路径为应用缓存保留，请指定新的 JSON 文件；未发送请求")
    result, interrupted = _interruptible(
        lambda cancel: run_field_batch(
            batch,
            cache,
            skip=set(range(len(batch.items))) - chosen,
            cancel=cancel,
            credential_resolver=credential_resolver,
        )
    )
    _echo_outcomes(result, interrupted)
    write_batch_suggestions(output, batch, result)
    typer.echo(
        f"逐项结果已写入：{visible_json(str(output))}（可能含敏感信息，分享前请脱敏）；"
        "在 GUI 中核对证据后逐字段采纳"
    )
    if interrupted:
        raise errors.RequestCancelled()


def run_ai_cache_clear(write: bool) -> None:
    """清空固定名称的建议缓存文件；缺省只报告是否存在，加 ``--yes`` 才删除。"""
    cache = SuggestionCache(1)
    if not cache.path.exists():
        typer.echo("建议缓存不存在")
    elif not write:
        typer.echo("建议缓存存在（只读；加 --yes 才清空）")
    else:
        cache.clear()
        typer.echo("建议缓存已清空")
