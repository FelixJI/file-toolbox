"""只为用户选择范围内已有的有向比较构建批次，结果始终经本地差异与证据复核。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, field

from file_toolbox.core.document_ai import (
    PROTOCOL_VERSION,
    AnalysisPreview,
    BatchLimits,
    BatchRequest,
    CredentialResolver,
    NotEnabled,
    ServiceConfig,
    Status,
    SuggestionCache,
    Suggestions,
    environment_credential,
    run_batch,
    suggestion_key,
    suggestion_request,
)
from file_toolbox.core.document_ai.client import Cancel

from .ai_batch import _STATUS, service_summary
from .models import RootMap, SourceRef
from .relations import RelationRequest, pair_guard, prepare_relation
from .relations_result import RelationResult, review
from .review import ReviewReport
from .scanner import check_cancel
from .suggestions import ref

type Pair = tuple[SourceRef, SourceRef]
_TEMPLATE = "relations/1"


def pair_label(pair: Pair) -> str:
    return f"{ref(pair[0])} → {ref(pair[1])}"


@dataclass(frozen=True, slots=True)
class RelationBatchItem:
    source: Pair
    request: RelationRequest = field(repr=False)
    preview: AnalysisPreview
    inputs: tuple[tuple[str, str], ...]
    guard: Callable[[], str | None] = field(repr=False)

    @property
    def paths(self) -> tuple[tuple[str, str], ...]:
        return tuple((s.root_id, s.relative_path) for s in self.source)

    @property
    def key(self) -> tuple[str, ...]:
        context = suggestion_key(
            self.preview,
            task="relations",
            inputs=self.inputs,
            sources=self.paths,
            template_version=_TEMPLATE,
            protocol_version=PROTOCOL_VERSION,
        )
        return context, self.preview.body_json, self.preview.credential_env or ""


@dataclass(frozen=True, slots=True)
class RelationBatch:
    service: ServiceConfig
    items: tuple[RelationBatchItem, ...]
    limits: BatchLimits
    cache_seconds: int
    excluded: tuple[tuple[Pair, str], ...]

    def send_count(self, send: Set[int] | None = None) -> int:
        # 计划阶段已按有向对去重。两侧路径也是请求上下文的一部分。
        return len(self.items) if send is None else len(send)

    def describe(self, *, bodies: bool = True) -> list[str]:
        lines = [
            f"批量关系建议：{len(self.items)} 对，方向按原文比较顺序，不代表新旧",
            *service_summary(self.items[0].preview, self.limits, self.cache_seconds),
            *(f"  不请求 {pair_label(pair)}：{why}" for pair, why in self.excluded),
        ]
        for i, item in enumerate(self.items, 1):
            req = item.request
            notes = "；".join((*req.warnings, *req.truncations, *req.excluded_evidence))
            lines.append(
                f"[{i}] {pair_label(item.source)}："
                f"发送 {req.sent_fragments}/{len(req.local_changes)} 个差异片段，"
                f"{len(item.preview.body_json)} 字符" + (f"；{notes}" if notes else "")
            )
        if bodies:
            lines.extend(item.preview.body_json for item in self.items)
        return lines


def plan_relation_batch(
    roots: RootMap,
    report: ReviewReport,
    selection: Sequence[SourceRef],
    service: ServiceConfig,
    *,
    limits: BatchLimits,
    cache_seconds: int = 0,
    extra_facts: Mapping[Pair, tuple[str, ...]] | None = None,
    cancel_check: Cancel | None = None,
) -> RelationBatch:
    if not service.enabled:
        raise NotEnabled()
    scans = {d.scan.source: d.scan for d in report.documents}
    extractors = {d.scan.source: d.extraction.extractor for d in report.documents}
    chosen = set(selection)
    if not chosen <= scans.keys():
        raise ValueError("选中项不在当前扫描中；请重新扫描")
    items: list[RelationBatchItem] = []
    excluded: list[tuple[Pair, str]] = []
    seen: set[Pair] = set()
    for comparison in report.comparisons:
        check_cancel(cancel_check)
        pair = comparison.before, comparison.after
        if pair in seen or not chosen.issuperset(pair) or pair[0] == pair[1]:
            continue
        seen.add(pair)
        inputs = tuple((scans[s].sha256 or "", extractors[s]) for s in pair)
        if any(not fp or not version for fp, version in inputs):
            excluded.append((pair, "缺少扫描指纹或提取器版本"))
            continue
        try:
            request, preview = prepare_relation(
                service,
                comparison,
                extra_facts=extra_facts.get(pair, ()) if extra_facts else (),
            )
        except ValueError as error:
            excluded.append((pair, str(error)))
            continue
        items.append(
            RelationBatchItem(pair, request, preview, inputs, pair_guard(roots, scans, *pair))
        )
    if not items:
        raise ValueError("没有可请求的候选对，请选择已有本地比较的两份或更多材料并检查输入上限")
    return RelationBatch(service, tuple(items), limits, cache_seconds, tuple(excluded))


@dataclass(frozen=True, slots=True)
class RelationBatchOutcome:
    source: Pair
    status: Status
    attempts: int = 0
    error: str = ""
    cache_warning: bool = False
    suggestions: RelationResult | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class RelationBatchResult:
    outcomes: tuple[RelationBatchOutcome, ...]

    def counts(self) -> dict[str, int]:
        tally: dict[str, int] = dict.fromkeys(_STATUS, 0)
        for outcome in self.outcomes:
            tally[outcome.status] += 1
        return tally

    def failed(self) -> frozenset[Pair]:
        return frozenset(one.source for one in self.outcomes if one.status == "failed")


def run_relation_batch(
    batch: RelationBatch,
    cache: SuggestionCache,
    *,
    skip: Set[int] = frozenset(),
    cancel: Cancel = lambda: False,
    progress: Callable[[int, int], None] | None = None,
    fresh: Callable[[], bool] = lambda: True,
    credential_resolver: CredentialResolver = environment_credential,
) -> RelationBatchResult:
    if cache.ttl_seconds != batch.cache_seconds:
        raise ValueError("缓存时效与预览不一致，请重新准备批次")

    def build(item: RelationBatchItem) -> BatchRequest[Suggestions]:
        return suggestion_request(
            batch.service,
            item.preview,
            cache,
            task="relations",
            inputs=item.inputs,
            sources=item.paths,
            template_version=_TEMPLATE,
            protocol_version=PROTOCOL_VERSION,
            current=lambda: fresh() and item.guard() is None,
            credential_resolver=credential_resolver,
        )

    rows = run_batch(
        [build(item) for item in batch.items],
        batch.limits,
        skip=skip,
        cancel=cancel,
        progress=progress,
    )
    return RelationBatchResult(
        tuple(
            RelationBatchOutcome(
                item.source,
                row.status,
                row.attempts,
                row.error,
                row.cache_warning,
                review(item.request, row.value) if row.value is not None else None,
            )
            for item, row in zip(batch.items, rows, strict=True)
        )
    )
