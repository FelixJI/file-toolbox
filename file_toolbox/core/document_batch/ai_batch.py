"""逐文件字段建议批次（#194）：复用 #192 的范围、核对与持久化，加上有界调度与可重建缓存。

每个选中文件独立调用 ``build_scope``（一份文件一个请求），共用同一服务、模式与预算；发送前须由
调用方展示完整预览并取得确认，确认前不读缓存、不联网。人工结论（决定文件）不经过本模块，
缓存只保存可重建的建议且默认关闭；各文件的建议各自成份，证据编号不跨文件合并。与 Qt 无关。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

from file_toolbox.core.document_ai import (
    PROTOCOL_VERSION,
    AnalysisPreview,
    BatchLimits,
    BatchRequest,
    CredentialResolver,
    ServiceConfig,
    Status,
    SuggestionCache,
    Suggestions,
    environment_credential,
    prepare_preview,
    run_batch,
    suggestion_request,
)
from file_toolbox.core.document_ai.client import Cancel

from .ai_fields import FIELD_LABELS
from .decisions import _write_new_json
from .export import ExportConfig
from .models import RootMap, SourceRef, validate_root_id
from .review import ReviewReport
from .rules import _array, _object, _string, _unique_keys
from .scanner import check_cancel
from .suggestions import (
    _MAX_SUGGESTION_BYTES,
    MODE_LABELS,
    SCHEMA_VERSION,
    SUGGESTIONS_TYPE,
    TEMPLATE_VERSION,
    PreparedScope,
    ScopeMode,
    SuggestionSet,
    _mapping,
    _payload,
    _target_of,
    build_scope,
    changed_input,
    flag_shared_targets,
    parse_suggestions,
    parse_suggestions_file,
    plan_selection,
    ref,
)

BATCH_PREVIEW_TYPE = "document_ai_batch_preview"
BATCH_SUGGESTIONS_TYPE = "document_ai_batch_suggestions"
_MAX_BATCH_BYTES = 64 * 1024 * 1024
FIELD_TASK = "fields"
_STATUS: tuple[Status, ...] = ("success", "shared", "hit", "failed", "cancelled", "skipped")


def service_summary(first: AnalysisPreview, limits: BatchLimits, cache_seconds: int) -> list[str]:
    cache = (
        f"已启用（有效期 {cache_seconds} 秒；确认前不读取缓存，命中可能性未知；"
        "建议和相对路径可能含敏感信息）"
        if cache_seconds
        else "已禁用（不读写缓存）"
    )
    credential = (
        f"环境变量 {first.credential_env}" if first.credential_env else "未配置，不发送凭据"
    )
    lines = [
        f"并发上限 {limits.workers}，请求预算 {limits.max_requests}，"
        f"暂时性错误单项重试至多 {limits.retries} 次（共用预算）",
        f"建议缓存：{cache}",
        f"目标服务：{first.url}",
        f"模型：{first.model}（输出模式 {first.output_mode}）",
        f"凭据：{credential}",
    ]
    if first.plaintext_http:
        lines.append("注意：目标是明文 HTTP，内容将不加密传输。")
    return lines


@dataclass(frozen=True, slots=True)
class FieldBatchItem:
    """一份文件的完整请求：范围、已确认的预览与提取器版本（缓存键的一部分）。"""

    source: SourceRef
    prepared: PreparedScope
    preview: AnalysisPreview
    extractor: str

    @property
    def merge_key(self) -> tuple[str, str, str]:
        """与调度器同一口径：来源上下文、实际正文与凭据变量名都相同才合并。"""
        return ref(self.source), self.preview.body_json, self.preview.credential_env or ""


@dataclass(frozen=True, slots=True)
class FieldBatch:
    """已构建、待确认的逐文件请求；``describe`` 是展示给用户的完整发送预览。"""

    roots: RootMap
    config: ExportConfig
    service: ServiceConfig
    mode: ScopeMode
    items: tuple[FieldBatchItem, ...]
    limits: BatchLimits
    cache_seconds: int = 0
    """建议缓存有效期（秒）；0 表示禁用，不读写缓存。"""
    excluded: tuple[tuple[SourceRef, str], ...] = ()

    def send_count(self, send: Set[int] | None = None) -> int:
        chosen = range(len(self.items)) if send is None else sorted(send)
        return len({self.items[i].merge_key for i in chosen})

    def describe(
        self, send: Set[int] | None = None, extra: Sequence[str] = (), *, bodies: bool = True
    ) -> list[str]:
        """目标、预算、并发、重试、缓存时效、逐项准确范围与完整正文；跳过项只列来源。

        并发、预算、重试与缓存时效随预览一起展示并写入预览文件，发送时原样沿用。"""
        chosen = set(range(len(self.items))) if send is None else set(send)
        first = self.items[0].preview
        lines = [
            f"批量建议：{len(self.items)} 个文件，本次发送 {len(chosen)} 项，"
            f"合并后 {self.send_count(chosen)} 项，含重试最多 "
            f"{min(self.limits.max_requests, self.send_count(chosen) * (1 + self.limits.retries))} 次请求",
            *service_summary(first, self.limits, self.cache_seconds),
            *extra,
            f"范围模式：{MODE_LABELS[self.mode]}",
        ]
        for source, reason in self.excluded:
            lines.append(f"  不请求 {ref(source)}：{reason}")
        for index, item in enumerate(self.items, 1):
            sampled = item.prepared.items[0]
            mark = "" if index - 1 in chosen else "（跳过，不发送）"
            lines.append(
                f"  [{index}]{mark} {sampled.describe()}；请求字段：{_requested(sampled.requested)}"
            )
        if not bodies:
            return lines
        lines.append("以下为逐项实际发送内容（含正文片段），请确认后再发送：")
        for index, item in enumerate(self.items, 1):
            if index - 1 in chosen:
                lines.append(f"[{index}] {item.preview.body_json}")
        return lines


def _requested(names: Sequence[str]) -> str:
    return "、".join(FIELD_LABELS[name] for name in names)


def plan_field_batch(
    roots: RootMap,
    report: ReviewReport,
    config: ExportConfig,
    selection: Sequence[SourceRef],
    mode: ScopeMode,
    service: ServiceConfig,
    *,
    limits: BatchLimits,
    cache_seconds: int = 0,
    cancel_check: Callable[[], bool] | None = None,
) -> FieldBatch:
    """离线为每个选中文件独立构建范围与预览；不读缓存、不联网。

    没有扫描指纹、没有符合模式的字段或放不进输入上限的文件不请求，只列在 ``excluded``。"""
    unique = list(dict.fromkeys(selection))
    if not unique:
        raise ValueError("请先显式选中要请求建议的文件")
    docs = {doc.scan.source: doc for doc in report.documents}
    if any(source not in docs for source in unique):
        raise ValueError("选中项不在当前扫描中；请重新扫描")
    items: list[FieldBatchItem] = []
    excluded: list[tuple[SourceRef, str]] = []
    for source in unique:
        check_cancel(cancel_check)
        doc = docs[source]
        if doc.scan.sha256 is None:
            excluded.append((source, "没有可核验的扫描指纹"))
            continue
        try:
            plan_selection(report, (source,), mode, config)
            prepared = build_scope(
                roots, report, config, (source,), mode, service, cancel_check=cancel_check
            )
        except ValueError as error:
            excluded.append((source, str(error)))
            continue
        items.append(
            FieldBatchItem(
                source,
                prepared,
                prepare_preview(service, prepared.scope),
                doc.extraction.extractor,
            )
        )
    if not items:
        raise ValueError("选中项都没有可请求的文件；请重新扫描或更换范围模式")
    return FieldBatch(
        roots, config, service, mode, tuple(items), limits, cache_seconds, tuple(excluded)
    )


@dataclass(frozen=True, slots=True)
class FieldBatchOutcome:
    """单项结果：``suggestions`` 只在成功/命中/合并时存在，已按 #192 本地核对。"""

    source: SourceRef
    status: Status
    attempts: int = 0
    error: str = ""
    cache_warning: bool = False
    suggestions: SuggestionSet | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class FieldBatchResult:
    outcomes: tuple[FieldBatchOutcome, ...]

    def counts(self) -> dict[str, int]:
        """CLI/GUI 共用的统计口径：成功、命中、失败、取消（跳过单列）。"""
        tally: dict[str, int] = dict.fromkeys(_STATUS, 0)
        for outcome in self.outcomes:
            tally[outcome.status] += 1
        return tally

    def failed(self) -> frozenset[SourceRef]:
        return failed_sources({one.source: one.status for one in self.outcomes})


def failed_sources(statuses: Mapping[SourceRef, Status]) -> frozenset[SourceRef]:
    """“只重跑失败项”的唯一口径：仅 ``failed``；取消与跳过的项须另行显式选择才能重跑。"""
    return frozenset(source for source, status in statuses.items() if status == "failed")


def field_batch_requests(
    batch: FieldBatch,
    cache: SuggestionCache,
    *,
    fresh: Callable[[], bool] = lambda: True,
    credential_resolver: CredentialResolver = environment_credential,
) -> tuple[BatchRequest[Suggestions], ...]:
    """把已确认的预览变成调度请求；不读缓存、不联网。``fresh`` 由调用方判断配置或决定是否变更。"""
    requests = []
    for item in batch.items:
        sampled = item.prepared.items[0]

        def current(batch: FieldBatch = batch, item: FieldBatchItem = item) -> bool:
            return fresh() and changed_input(batch.roots, item.prepared) is None

        requests.append(
            suggestion_request(
                batch.service,
                item.preview,
                cache,
                task=FIELD_TASK,
                inputs=[(sampled.sha256 or "", item.extractor)],
                sources=[(item.source.root_id, item.source.relative_path)],
                template_version=TEMPLATE_VERSION,
                protocol_version=PROTOCOL_VERSION,
                current=current,
                credential_resolver=credential_resolver,
            )
        )
    return tuple(requests)


def run_field_batch(
    batch: FieldBatch,
    cache: SuggestionCache,
    *,
    skip: Set[int] = frozenset(),
    cancel: Cancel = lambda: False,
    progress: Callable[[int, int], None] | None = None,
    fresh: Callable[[], bool] = lambda: True,
    credential_resolver: CredentialResolver = environment_credential,
) -> FieldBatchResult:
    """同步执行已确认的批次：跳过项不读缓存也不发送，响应按 #192 逐份本地核对。

    取消后已完成的项仍保留；输入在期间被改写、配置或决定变更（``fresh`` 为假）的响应作废。"""
    if cache.ttl_seconds != batch.cache_seconds:
        raise ValueError("缓存时效与预览不一致，请重新准备批次")
    results = run_batch(
        field_batch_requests(batch, cache, fresh=fresh, credential_resolver=credential_resolver),
        batch.limits,
        skip=skip,
        cancel=cancel,
        progress=progress,
    )
    outcomes: list[FieldBatchOutcome] = []
    for item, result in zip(batch.items, results, strict=True):
        outcome = FieldBatchOutcome(
            item.source, result.status, result.attempts, result.error, result.cache_warning
        )
        if result.value is not None:
            try:
                parsed = parse_suggestions(result.value, item.prepared, batch.roots)
            except ValueError:
                outcome = replace(outcome, status="failed", error="invalid_result")
            else:
                outcome = replace(outcome, suggestions=parsed)
        outcomes.append(outcome)
    flagged = iter(
        flag_shared_targets([one.suggestions for one in outcomes if one.suggestions is not None])
    )
    return FieldBatchResult(
        tuple(
            replace(one, suggestions=next(flagged)) if one.suggestions is not None else one
            for one in outcomes
        )
    )


# ------------------------------------------------------------------ 批次预览文件
@dataclass(frozen=True)
class StoredBatchPreview:
    """已展示给用户的批次预览：发送前每个文件的范围、服务与完整正文都必须与重建结果一致。"""

    mode: ScopeMode
    selection: tuple[SourceRef, ...]
    limits: BatchLimits
    cache_seconds: int
    targets: tuple[dict[str, object], ...]
    describe: tuple[str, ...]


def matches_batch(stored: StoredBatchPreview, batch: FieldBatch) -> bool:
    """重建结果须与已确认的预览逐项一致：来源顺序、服务、模型、输出模式与完整正文。"""
    return (
        stored.limits == batch.limits
        and stored.cache_seconds == batch.cache_seconds
        and stored.mode == batch.mode
        and tuple(item.source for item in batch.items) == stored.selection
        and tuple(_target_of(item.preview) for item in batch.items) == stored.targets
    )


def _source(entry: object, label: str) -> SourceRef:
    origin = _object(entry, {"root_id", "relative_path"}, label)
    root_id = _string(origin, "root_id")
    validate_root_id(root_id)
    return SourceRef(root_id, _string(origin, "relative_path"))


def write_batch_preview(path: Path, batch: FieldBatch, lines: Sequence[str]) -> None:
    """离线写入批次预览（含正文片段，分享前请脱敏）；不联网、不覆盖已有文件。"""
    _write_new_json(
        path,
        BATCH_PREVIEW_TYPE,
        {
            "mode": batch.mode,
            "selection": [
                {"root_id": item.source.root_id, "relative_path": item.source.relative_path}
                for item in batch.items
            ],
            "limits": {
                "workers": batch.limits.workers,
                "max_requests": batch.limits.max_requests,
                "retries": batch.limits.retries,
            },
            "cache_seconds": batch.cache_seconds,
            "targets": [_target_of(item.preview) for item in batch.items],
            "describe": list(lines),
        },
        None,
        max_bytes=_MAX_BATCH_BYTES,
    )


def load_batch_preview(path: Path) -> StoredBatchPreview:
    with path.open("rb") as stream:
        data = stream.read(_MAX_BATCH_BYTES + 1)
    if len(data) > _MAX_BATCH_BYTES:
        raise ValueError("批次预览文件超过大小上限")
    try:
        raw: object = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as error:
        raise ValueError("批次预览文件须为无重复键的 UTF-8 JSON") from error
    header = _object(
        raw,
        {
            "schema_version",
            "type",
            "mode",
            "selection",
            "limits",
            "cache_seconds",
            "targets",
            "describe",
        },
        "批次预览文件",
    )
    if header.get("schema_version") != SCHEMA_VERSION or header.get("type") != BATCH_PREVIEW_TYPE:
        raise ValueError("批次预览文件类型或版本不受支持")
    mode = _string(header, "mode")
    if mode not in MODE_LABELS:
        raise ValueError("批次预览文件的范围模式无效")
    selection = tuple(
        _source(one, "选中项") for one in _array(header.get("selection"), "selection")
    )
    limits = _object(header.get("limits"), {"workers", "max_requests", "retries"}, "调度限额")
    numbers = [limits.get(name) for name in ("workers", "max_requests", "retries")]
    if any(type(value) is not int for value in numbers):
        raise ValueError("批次预览文件的调度限额无效")
    workers, budget, retries = (cast(int, value) for value in numbers)
    cache_seconds = header.get("cache_seconds")
    if type(cache_seconds) is not int or cache_seconds < 0:
        raise ValueError("批次预览文件的缓存有效期无效")
    targets = tuple(_mapping(one, "发送目标") for one in _array(header.get("targets"), "targets"))
    describe = tuple(
        one for one in _array(header.get("describe"), "describe") if isinstance(one, str)
    )
    return StoredBatchPreview(
        cast(ScopeMode, mode),
        selection,
        BatchLimits(workers, budget, retries),
        cache_seconds,
        targets,
        describe,
    )


# ------------------------------------------------------------------ 批次结果文件
def write_batch_suggestions(
    path: Path,
    batch: FieldBatch,
    result: FieldBatchResult,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    """新建写入逐项结果（含被引用的证据片段）；跳过/失败项只记状态，不覆盖已有文件。"""
    if [one.source for one in result.outcomes] != [item.source for item in batch.items]:
        raise ValueError("结果与批次条目不一致")
    header = {"schema_version": SCHEMA_VERSION, "type": SUGGESTIONS_TYPE}
    _write_new_json(
        path,
        BATCH_SUGGESTIONS_TYPE,
        {
            "model": batch.service.model,
            "mode": batch.mode,
            "items": [
                {
                    "source": {
                        "root_id": one.source.root_id,
                        "relative_path": one.source.relative_path,
                    },
                    "status": one.status,
                    "attempts": one.attempts,
                    "error": one.error,
                    "cache_warning": one.cache_warning,
                    "suggestions": ({**header, **_payload(one.suggestions)})
                    if one.suggestions
                    else None,
                }
                for one in result.outcomes
            ],
        },
        cancel_check,
        max_bytes=_MAX_BATCH_BYTES,
    )


def _read_result(path: Path) -> object:
    with path.open("rb") as stream:
        data = stream.read(_MAX_BATCH_BYTES + 1)
    if len(data) > _MAX_BATCH_BYTES:
        raise ValueError("批次建议文件超过大小上限")
    try:
        raw: object = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as error:
        raise ValueError("批次建议文件须为无重复键的 UTF-8 JSON") from error
    if len(data) > _MAX_SUGGESTION_BYTES and not (
        isinstance(raw, dict) and raw.get("type") == BATCH_SUGGESTIONS_TYPE
    ):
        raise ValueError("建议文件超过大小上限")
    return raw


def _batch_items(raw: object) -> tuple[str, ScopeMode, list[dict[str, object]]]:
    header = _object(raw, {"schema_version", "type", "model", "mode", "items"}, "批次建议文件")
    if (
        header.get("schema_version") != SCHEMA_VERSION
        or header.get("type") != BATCH_SUGGESTIONS_TYPE
    ):
        raise ValueError("批次建议文件类型或版本不受支持")
    mode = _string(header, "mode")
    if mode not in MODE_LABELS:
        raise ValueError("批次建议文件的范围模式无效")
    return (
        _string(header, "model"),
        cast(ScopeMode, mode),
        [_mapping(one, "建议条目") for one in _array(header.get("items"), "items")],
    )


def read_batch_statuses(path: Path) -> dict[SourceRef, Status]:
    """只读逐项状态（供“只重跑失败项”）；不核对建议，不读取配置。"""
    statuses: dict[SourceRef, Status] = {}
    for entry in _batch_items(_read_result(path))[2]:
        source = _source(entry.get("source"), "来源")
        status = entry.get("status")
        if status not in _STATUS or source in statuses:
            raise ValueError("批次建议文件的状态无效或来源重复")
        statuses[source] = status
    return statuses


def load_for_review(
    path: Path, report: ReviewReport, config: ExportConfig
) -> SuggestionSet | tuple[tuple[SourceRef, SuggestionSet], ...]:
    """单次和批量文件共用入口，只解析一次，按声明类型走各自的完整校验。"""
    raw = _read_result(path)
    if isinstance(raw, dict) and raw.get("type") == BATCH_SUGGESTIONS_TYPE:
        return _batch_suggestions(raw, report, config)
    return parse_suggestions_file(raw, report, config)


def load_batch_suggestions(
    path: Path, report: ReviewReport, config: ExportConfig
) -> tuple[tuple[SourceRef, SuggestionSet], ...]:
    """载入成功的单项建议并按当前扫描与配置逐份重新核对；失败/取消/跳过项不返回。

    跨项目标同名校验与 ``run_field_batch`` 一致：GUI 载入的结论与 CLI 当时的结果口径相同。"""
    return _batch_suggestions(_read_result(path), report, config)


def _batch_suggestions(
    raw: object, report: ReviewReport, config: ExportConfig
) -> tuple[tuple[SourceRef, SuggestionSet], ...]:
    sources: list[SourceRef] = []
    sets: list[SuggestionSet] = []
    model, mode, items = _batch_items(raw)
    seen: set[SourceRef] = set()
    for entry in items:
        source = _source(entry.get("source"), "来源")
        status = entry.get("status")
        if status not in _STATUS or source in seen:
            raise ValueError("批次建议文件的状态无效或来源重复")
        seen.add(source)
        if status not in ("success", "shared", "hit"):
            continue
        suggestion = parse_suggestions_file(entry.get("suggestions"), report, config)
        if (
            suggestion.model != model
            or suggestion.mode != mode
            or tuple(doc.source for doc in suggestion.documents) != (source,)
        ):
            raise ValueError("批次建议与逐项来源、模型或范围不一致")
        sources.append(source)
        sets.append(suggestion)
    return tuple(zip(sources, flag_shared_targets(sets), strict=True))
