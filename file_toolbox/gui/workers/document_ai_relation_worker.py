"""#194 关系批次 job：所选材料之间的已有本地候选对，一对一个请求。

与字段批次共用同一对话框与 ``BatchPlan``；结果不持久化（用缓存与已有人工决定），复核一次只聚焦一对。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence, Set
from typing import cast

from file_toolbox.core.document_ai import (
    BatchLimits,
    CredentialResolver,
    ServiceConfig,
    SuggestionCache,
    environment_credential,
)
from file_toolbox.core.document_batch import ReviewReport, RootMap, SourceRef
from file_toolbox.core.document_batch.relations_batch import (
    RelationBatch,
    RelationBatchOutcome,
    RelationBatchResult,
    pair_label,
    plan_relation_batch,
    run_relation_batch,
)
from file_toolbox.gui.workers.document_ai_batch_worker import (
    _PREFIX,
    BatchItem,
    BatchMode,
    BatchOutcome,
    BatchPlan,
    Pair,
    Source,
)
from file_toolbox.gui.workers.document_batch_worker import Job


def merge_relation(outcomes: Sequence[BatchOutcome]) -> RelationBatchResult:
    """关系建议之间没有跨项同名问题：按原顺序合成即可。"""
    return RelationBatchResult(cast(tuple[RelationBatchOutcome, ...], tuple(outcomes)))


def skipped_relation(pair: Source) -> RelationBatchOutcome:
    """未请求候选对的占位结果；关系模式里来源永远是候选对。"""
    assert isinstance(pair, tuple)
    return RelationBatchOutcome(pair, "skipped", 0, "", False, None)


def relations_plan(batch: RelationBatch) -> BatchPlan:
    """把关系批次整理成对话框视图；不请求的候选对只在 ``excluded`` 里给一次。"""
    lines = batch.describe(bodies=False)
    item_lines = lines[len(lines) - len(batch.items) :]
    items = tuple(
        BatchItem(
            index,
            pair_label(item.source),
            _PREFIX.sub("", line),
            item.preview.body_json,
            item.key,
        )
        for index, (item, line) in enumerate(zip(batch.items, item_lines, strict=True))
    )
    header = (
        f"批量建议：{len(batch.items)} 对候选关系（每对一个请求）",
        *(
            line
            for line in lines[1 : len(lines) - len(batch.items)]
            if not line.startswith("  不请求")
        ),
    )
    return BatchPlan(
        BatchMode.RELATIONS,
        header,
        items,
        tuple(item.source for item in batch.items),
        tuple((pair_label(pair), reason) for pair, reason in batch.excluded),
        batch.limits.workers,
        batch.limits.max_requests,
        batch.limits.retries,
        batch.cache_seconds,
        lambda chosen: batch.send_count(set(chosen)),
        batch,
        skipped_relation,
        merge_relation,
    )


def relation_preview_job(
    roots: RootMap,
    report: ReviewReport,
    selection: Sequence[SourceRef],
    service: ServiceConfig,
    limits: BatchLimits,
    cache_seconds: int = 0,
    extra_facts: Mapping[Pair, tuple[str, ...]] | None = None,
) -> Job:
    """异步准备预览：只取扫描里两侧都选中的已有候选对；不读缓存、不联网。

    ``extra_facts`` 必须与单对分析用同一套事实（主页面按当前人工决定计算），复核时才能对上。"""

    def run(
        cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
    ) -> BatchPlan:
        progress(0, 1, "正在整理所选材料之间的候选对")
        batch = plan_relation_batch(
            roots,
            report,
            selection,
            service,
            limits=limits,
            cache_seconds=cache_seconds,
            extra_facts=extra_facts,
            cancel_check=cancel_check,
        )
        progress(1, 1, f"预览已就绪：{len(batch.items)} 对候选关系可发送")
        return relations_plan(batch)

    return run


def relation_send_job(
    plan: BatchPlan,
    cache: SuggestionCache,
    *,
    skip: Set[int] = frozenset(),
    fresh: Callable[[], bool] = lambda: True,
    credential_resolver: CredentialResolver = environment_credential,
) -> Job:
    """按用户确认过的计划同步发送；跳过项不读缓存也不发送。"""

    def run(cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]) -> object:
        if not isinstance(plan.payload, RelationBatch):
            raise ValueError("关系批次的计划与任务类型不符")
        return run_relation_batch(
            plan.payload,
            cache,
            skip=skip,
            cancel=cancel_check,
            progress=lambda current, total: progress(current, total, "正在请求候选关系建议"),
            fresh=fresh,
            credential_resolver=credential_resolver,
        )

    return run
