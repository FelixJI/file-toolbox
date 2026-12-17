"""#194 文档 AI 批量建议的后台 job：预览准备（读文件+提取）与发送都在工作线程执行。

与页面级 worker 共用 ``DocumentBatchWorker``（协作取消、异常转信号），这里只提供 job
工厂和一个 Qt 无关的视图模型 ``BatchPlan``：对话框只认 ``BatchPlan``，字段/关系两种模式
各自把自己的批次整理成它，后续接入关系模式无需改对话框。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol, cast

from file_toolbox.core.document_ai import (
    PROTOCOL_VERSION,
    BatchLimits,
    CredentialResolver,
    ServiceConfig,
    SuggestionCache,
    environment_credential,
    suggestion_key,
)
from file_toolbox.core.document_batch import (
    ExportConfig,
    FieldBatch,
    FieldBatchItem,
    FieldBatchOutcome,
    FieldBatchResult,
    ReviewReport,
    RootMap,
    ScopeMode,
    SourceRef,
    plan_field_batch,
    run_field_batch,
)
from file_toolbox.core.document_batch.ai_batch import FIELD_TASK
from file_toolbox.core.document_batch.suggestions import (
    TEMPLATE_VERSION,
    SuggestionSet,
    flag_shared_targets,
    ref,
)
from file_toolbox.gui.workers.document_batch_worker import Job

BatchMode = StrEnum("BatchMode", [("FIELDS", "fields"), ("RELATIONS", "relations")])
MODE_LABELS = {BatchMode.FIELDS: "字段建议（每个文件一个请求）", BatchMode.RELATIONS: "关系建议"}
_PREFIX = re.compile(r"^\s*\[\d+\](?:（跳过，不发送）)? ")
Pair = tuple[SourceRef, SourceRef]
Source = SourceRef | Pair


class BatchOutcome(Protocol):
    """字段/关系两种批次结果共有的逐项形态；对话框只认这些只读属性。"""

    @property
    def source(self) -> Source: ...

    @property
    def status(self) -> str: ...

    @property
    def attempts(self) -> int: ...

    @property
    def error(self) -> str: ...

    @property
    def cache_warning(self) -> bool: ...

    @property
    def suggestions(self) -> object | None: ...


class BatchResult(Protocol):
    @property
    def outcomes(self) -> tuple[BatchOutcome, ...]: ...

    def counts(self) -> dict[str, int]: ...


@dataclass(frozen=True, slots=True)
class BatchItem:
    """对话框看到的一个待发送项：来源、范围摘要、实际发送内容（正文）与一致性键。

    ``key`` 只在内存里比较，不落盘：缓存键（任务、模型/服务、模板与协议版本、提取器、
    指纹、路径上下文）再加请求正文，任一变化都会让旧结果不再复用。"""

    index: int
    label: str
    scope: str
    body: str = field(repr=False)
    key: tuple[str, ...] = field(repr=False)


def item_key(item: FieldBatchItem) -> tuple[str, ...]:
    sampled = item.prepared.items[0]
    base = suggestion_key(
        item.preview,
        task=FIELD_TASK,
        inputs=[(sampled.sha256 or "", item.extractor)],
        sources=[(item.source.root_id, item.source.relative_path)],
        template_version=TEMPLATE_VERSION,
        protocol_version=PROTOCOL_VERSION,
    )
    return base, item.preview.body_json, item.preview.credential_env or ""


@dataclass(frozen=True, slots=True)
class SkippedOutcome:
    """未请求项的占位结果：补齐原计划顺序、保存与统计用。"""

    source: Source
    status: str = "skipped"
    attempts: int = 0
    error: str = ""
    cache_warning: bool = False
    suggestions: object | None = None


@dataclass(frozen=True, slots=True)
class MergedResult:
    """默认合并：按原顺序原样合成（无跨项校验的模式或测试用计划）。"""

    outcomes: tuple[BatchOutcome, ...]

    def counts(self) -> dict[str, int]:
        tally: dict[str, int] = {}
        for one in self.outcomes:
            tally[one.status] = tally.get(one.status, 0) + 1
        return tally


def _skip(source: Source) -> BatchOutcome:
    return SkippedOutcome(source)


def _plain_merge(outcomes: Sequence[BatchOutcome]) -> BatchResult:
    return MergedResult(tuple(outcomes))


@dataclass(frozen=True, slots=True)
class BatchPlan:
    """对话框与模式之间的契约：表头说明、逐项视图、预算与原始批次对象。"""

    mode: BatchMode
    header: tuple[str, ...]
    items: tuple[BatchItem, ...]
    sources: tuple[Source, ...]
    excluded: tuple[tuple[str, str], ...]
    workers: int
    max_requests: int
    retries: int
    cache_seconds: int
    requests_for: Callable[[Set[int]], int]
    payload: object
    make_skipped: Callable[[Source], BatchOutcome] = field(default=_skip, repr=False)
    """未请求项的占位结果：补齐原计划顺序、保存与统计用。"""

    merge: Callable[[Sequence[BatchOutcome]], BatchResult] = field(default=_plain_merge, repr=False)
    """把分次结果合成整体结果；字段模式在这里重做跨项同名校验。"""

    def send_summary(self, chosen: Set[int]) -> str:
        """当前选择与预算的唯一出处；表头不再写死“本次发送 N 项”，避免与勾选矛盾。"""
        valid = chosen & set(range(len(self.items)))
        merged = self.requests_for(valid)
        # 与核心 describe 一致：含重试的最多次数受预算封顶。
        worst = min(self.max_requests, merged * (1 + self.retries))
        return (
            f"本次发送 {len(valid)}/{len(self.items)} 项，合并后 {merged} 项，含重试最多 {worst} 次请求；"
            f"请求预算 {self.max_requests}，并发上限 {self.workers}，"
            f"暂时性错误单项重试至多 {self.retries} 次"
        )


def fields_plan(batch: FieldBatch) -> BatchPlan:
    """把字段批次整理成对话框视图；``describe(bodies=False)`` 的说明行作为表头。

    不请求的文件只在 ``excluded`` 里给一次，表头里不再重复。"""
    lines = batch.describe(bodies=False)
    item_lines = lines[len(lines) - len(batch.items) :]
    items = tuple(
        BatchItem(
            index, ref(item.source), _PREFIX.sub("", line), item.preview.body_json, item_key(item)
        )
        for index, (item, line) in enumerate(zip(batch.items, item_lines, strict=True))
    )
    header = (
        f"批量建议：{len(batch.items)} 个文件（每个文件一个请求）",
        *(
            line
            for line in lines[1 : len(lines) - len(batch.items)]
            if not line.startswith("  不请求")
        ),
    )
    return BatchPlan(
        BatchMode.FIELDS,
        header,
        items,
        tuple(item.source for item in batch.items),
        tuple((ref(source), reason) for source, reason in batch.excluded),
        batch.limits.workers,
        batch.limits.max_requests,
        batch.limits.retries,
        batch.cache_seconds,
        lambda chosen: batch.send_count(set(chosen)),
        batch,
        skipped_field,
        merge_field,
    )


def skipped_field(source: Source) -> FieldBatchOutcome:
    """未请求文件的占位结果；来源在字段模式里永远是单个文件。"""
    assert isinstance(source, SourceRef)
    return FieldBatchOutcome(source, "skipped", 0, "", False, None)


def merge_field(outcomes: Sequence[BatchOutcome]) -> FieldBatchResult:
    """字段批次：对合并后的全部建议重做跨项同名校验，同名目标只能停在待核实。"""
    typed = cast(tuple[FieldBatchOutcome, ...], tuple(outcomes))  # 字段模式只会产生这一种结果
    sets = [one.suggestions for one in typed if one.suggestions is not None]
    flagged = iter(flag_shared_targets(sets))
    return FieldBatchResult(
        tuple(
            replace(one, suggestions=next(flagged)) if one.suggestions is not None else one
            for one in typed
        )
    )


def review_items(
    plan: BatchPlan, result: BatchResult, rows: Set[int]
) -> tuple[tuple[SourceRef, SuggestionSet], ...]:
    """只把勾选行里已有建议的项交给复核；其余项（未勾选/失败/跳过）不会被误采纳。"""
    by_source = {one.source: one for one in result.outcomes}
    found = []
    for row in sorted(rows & set(range(len(plan.items)))):
        outcome = by_source.get(plan.sources[row])
        if (
            outcome is not None
            and isinstance(outcome.source, SourceRef)
            and isinstance(outcome.suggestions, SuggestionSet)
        ):
            found.append((outcome.source, outcome.suggestions))
    return tuple(found)


def batch_preview_job(
    roots: RootMap,
    report: ReviewReport,
    config: ExportConfig,
    selection: Sequence[SourceRef],
    mode: ScopeMode,
    service: ServiceConfig,
    limits: BatchLimits,
    cache_seconds: int = 0,
) -> Job:
    """异步准备预览：逐文件读取、提取并构建范围；不读缓存、不联网。"""

    def run(
        cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
    ) -> BatchPlan:
        total = len(selection)
        progress(0, total, f"正在读取并提取 {total} 个文件以准备预览")
        batch = plan_field_batch(
            roots,
            report,
            config,
            selection,
            mode,
            service,
            limits=limits,
            cache_seconds=cache_seconds,
            cancel_check=cancel_check,
        )
        plan = fields_plan(batch)
        progress(total, total, f"预览已就绪：{len(batch.items)} 个文件可发送")
        return plan

    return run


def batch_send_job(
    plan: BatchPlan,
    cache: SuggestionCache,
    *,
    skip: Set[int] = frozenset(),
    fresh: Callable[[], bool] = lambda: True,
    credential_resolver: CredentialResolver = environment_credential,
) -> Job:
    """按用户确认过的计划同步发送；跳过项不读缓存也不发送。"""

    def run(cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]) -> object:
        if plan.mode is not BatchMode.FIELDS or not isinstance(plan.payload, FieldBatch):
            raise ValueError("当前预览不是字段批次，请重新准备预览")
        return run_field_batch(
            plan.payload,
            cache,
            skip=skip,
            cancel=cancel_check,
            progress=lambda current, total: progress(current, total, "正在请求建议"),
            fresh=fresh,
            credential_resolver=credential_resolver,
        )

    return run


ReviewItem = tuple[
    Source, object
]  # 来源（或候选对）与已核对的建议（SuggestionSet / RelationResult）

SendJobFactory = Callable[[BatchPlan, frozenset[int], SuggestionCache], Job]


@dataclass(frozen=True, slots=True)
class BatchContext:
    """主页面交给对话框的只读上下文：按当前配置即时构造字段/关系两种 job；不读缓存、不联网。

    ``fresh`` 由主页面判断输入、决定或配置是否已变：发送期间变为假时核心把在途响应作废；
    ``stale_reason`` 只在主线程（准备预览、发送、复核、保存前）核对服务、决定等主页面状态，
    返回作废原因，对话框据此当场收回授权。"""

    roots: RootMap
    report: ReviewReport
    config: Callable[[], ExportConfig | None]
    """主页面当前分类配置的提供者：每次准备预览都重新取，不沿用打开对话框时的旧配置。"""
    selection: tuple[SourceRef, ...]
    scope_mode: ScopeMode
    service: ServiceConfig
    extra_facts: Mapping[Pair, tuple[str, ...]] | None = None
    """关系模式：按当前人工决定整理的候选对事实（主页面在主线程用现有 _facts 计算）。"""
    fresh: Callable[[], bool] = lambda: True
    stale_reason: Callable[[], str | None] = lambda: None
    credential_resolver: CredentialResolver = environment_credential

    def jobs(
        self, mode: BatchMode, limits: BatchLimits, cache_seconds: int
    ) -> tuple[Callable[[], Job], SendJobFactory, SuggestionCache]:
        cache = SuggestionCache(cache_seconds)  # 在主线程构造：先捕获数据目录再启动线程
        config = self.config()  # 主线程：按主页面此刻的配置构造，规则未应用或无效时拒绝准备
        if config is None:
            raise ValueError("分类配置未就绪（规则未应用或必填项缺失）")
        resolver, fresh = self.credential_resolver, self.fresh
        roots, report = self.roots, self.report
        selection, scope_mode, service = self.selection, self.scope_mode, self.service
        if mode is BatchMode.FIELDS:

            def preview() -> Job:
                return batch_preview_job(
                    roots, report, config, selection, scope_mode, service, limits, cache_seconds
                )

            def send(plan: BatchPlan, skip: frozenset[int], cache: SuggestionCache) -> Job:
                return batch_send_job(
                    plan, cache, skip=skip, fresh=fresh, credential_resolver=resolver
                )

            return preview, send, cache
        from file_toolbox.gui.workers.document_ai_relation_worker import (
            relation_preview_job,
            relation_send_job,
        )

        def pair_preview() -> Job:
            return relation_preview_job(
                roots,
                report,
                selection,
                service,
                limits,
                cache_seconds,
                extra_facts=self.extra_facts,
            )

        def pair_send(plan: BatchPlan, skip: frozenset[int], cache: SuggestionCache) -> Job:
            return relation_send_job(
                plan, cache, skip=skip, fresh=fresh, credential_resolver=resolver
            )

        return pair_preview, pair_send, cache
