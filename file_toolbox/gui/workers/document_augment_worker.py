"""#195 本地自托管适配器（MinerU / TEI）的后台 job：预览准备与发送都在工作线程执行。

与 #194 批量建议共用 ``DocumentBatchWorker``（协作取消、异常转信号）；这里只提供 job 工厂与
Qt 无关的纯文本视图函数：计划描述、逐项状态、双方证据都是纯文本，界面不渲染任何富文本。
所有文件读取（原件上传前核验、本地文本提取、对照）都在工作线程，界面线程不碰文件。

- MinerU：预览 = ``plan_mineru``（只按扫描结果整理，不读文件）；发送 = ``run_mineru`` 后在同一
  线程用 ``derived_candidates`` 与同时选中的本地文本材料对照（非 PDF 只在本地读取，不上传）。
- TEI：预览 = ``semantic_texts``（本地提取）+ ``plan_semantic``；发送 = ``run_semantic``。
  界面不提供把 MinerU 解析结果交给 TEI 的路径。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from file_toolbox.core.document_ai import RequestCancelled
from file_toolbox.core.document_batch.derived_compare import (
    MAX_DERIVED_PAIRS,
    DerivedCandidate,
    DerivedResult,
    derived_candidates,
)
from file_toolbox.core.document_batch.mineru_batch import (
    ParseOutcome,
    ParsePlan,
    ParseResult,
    derived_text,
    label,
    plan_mineru,
    run_mineru,
)
from file_toolbox.core.document_batch.models import RootMap, SourceRef
from file_toolbox.core.document_batch.review import ReviewReport
from file_toolbox.core.document_batch.scanner import ScanCancelled, ScanInputChanged
from file_toolbox.core.document_batch.semantic import (
    SemanticCandidate,
    SemanticPlan,
    SemanticResult,
    plan_semantic,
    run_semantic,
    semantic_texts,
)
from file_toolbox.gui.workers.document_batch_worker import Job

MAX_SELECTION = 20  # 任意混选最多 190 对，全部落在本地对照预算内
MINERU_TIMEOUT_RANGE = (1, 3600)
TEI_TIMEOUT_RANGE = (1, 600)

_KIND_LABELS = {
    "byte_identical": "字节相同",
    "normalized_text_identical": "文本相同",
    "near_revision": "近似改写",
    "same_name_conflict": "同名冲突",
    "candidate_only": "仅为候选",
}
_STATUS_LABELS = {"success": "成功", "failed": "失败", "cancelled": "已取消", "skipped": "跳过"}


def check_selection(selection: Sequence[SourceRef]) -> str | None:
    """入口上限：空选择或多于 ``MAX_SELECTION`` 项时返回说明，不启动任何任务。"""
    if not selection:
        return "请先在列表中多选要处理的文件（扫描件、复杂版面 PDF 或要对照的本地文本）"
    if len(selection) > MAX_SELECTION:
        return f"一次最多选择 {MAX_SELECTION} 项；请减少选择后重试"
    return None


@dataclass(frozen=True, slots=True)
class AugmentContext:
    """主页面交给对话框的只读上下文：扫描结果与本次显式选中的材料；不读设置、不联网。

    ``stale_reason`` 在主线程（预览、发送前）核对主页面的输入、决定与选择是否已变，返回作废原因；
    对话框据此收回授权，在途结果按修订号作废。"""

    roots: RootMap
    report: ReviewReport
    selection: tuple[SourceRef, ...]
    stale_reason: Callable[[], str | None] = lambda: None


@dataclass(frozen=True, slots=True)
class MineruOutcome:
    """发送结果：逐份解析状态 + 与同时选中本地文本的对照候选（只读）。"""

    plan: ParsePlan
    result: ParseResult
    derived: DerivedResult = field(repr=False)
    comparison_error: str = ""

    def counts(self) -> dict[str, int]:
        return self.result.counts()


# ------------------------------------------------------------------ MinerU


def mineru_plan_job(
    roots: RootMap, report: ReviewReport, selection: Sequence[SourceRef], config: object
) -> Job:
    """按扫描结果整理上传计划：哪些 PDF 可上传、哪些被排除及原因；不读文件、不联网。"""
    from file_toolbox.core.document_ai.mineru import MinerUConfig

    assert isinstance(config, MinerUConfig)

    def run(cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]) -> object:
        progress(0, 1, "正在核对选中材料并准备 MinerU 上传预览")
        if cancel_check():
            raise RequestCancelled()
        plan = plan_mineru(config, roots, report, selection)
        progress(1, 1, f"预览已就绪：{len(plan.items)} 份 PDF 可上传，{len(plan.excluded)} 项排除")
        return plan

    return run


def mineru_send_job(plan: ParsePlan, report: ReviewReport, selection: Sequence[SourceRef]) -> Job:
    """串行上传计划内的每份原件（不重试），随后在同一工作线程与同时选中的本地文本对照。"""

    def run(cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]) -> object:
        result = run_mineru(
            plan,
            cancel=cancel_check,
            progress=lambda done, total: progress(done, total, "正在上传并解析"),
        )
        if cancel_check():
            # 取消：已完成的解析保留供查看，不再做本地对照（对照还要读文件）。
            return MineruOutcome(plan, result, DerivedResult(()))
        progress(1, 1, "正在本地对照解析结果与所选材料")
        try:
            derived = derived_candidates(plan.roots, report, result, selection, cancel=cancel_check)
        except ScanInputChanged as error:
            return MineruOutcome(plan, result, DerivedResult(()), str(error))
        except (RequestCancelled, ScanCancelled):
            return MineruOutcome(plan, result, DerivedResult(()))
        return MineruOutcome(plan, result, derived)

    return run


def mineru_status(outcome: ParseOutcome) -> str:
    status = _STATUS_LABELS.get(outcome.status, outcome.status)
    attempts = f"（请求 {outcome.attempts} 次）" if outcome.attempts else ""
    return f"{status}：{outcome.error_text}{attempts}" if outcome.error else f"{status}{attempts}"


def mineru_short(outcome: ParseOutcome) -> str:
    """列表行前缀：状态在长路径前面，不必横向滚动就能看到。"""
    return _STATUS_LABELS.get(outcome.status, "待发送")


def _block_lines(outcome: ParseOutcome, limit: int = 200) -> list[str]:
    derived = derived_text(outcome)
    if derived is None:
        return ["（没有解析结果）"]
    tables = sum(block.location.endswith("(table)") for block in derived.blocks)
    lines = [
        f"提取器：{derived.info.extractor}",
        f"状态：{_derived_status(derived.info.status)}；页数 {outcome.document.pages if outcome.document else 0}；"
        f"块 {len(derived.blocks)}（文本 {len(derived.blocks) - tables}、表格 {tables}）",
    ]
    if derived.info.issues:
        lines.append("问题：" + "、".join(derived.info.issues))
    lines.append("派生文本（只读，页码从 1 开始）：")
    for block in derived.blocks[:limit]:
        lines.append(f"  [{block.location}] {block.text}")
    if len(derived.blocks) > limit:
        lines.append(f"  …另有 {len(derived.blocks) - limit} 块未显示")
    return lines


def _derived_status(status: str) -> str:
    return {
        "complete": "完整",
        "partial": "部分（截断、跳过元素或后端不匹配；不能据此判同版）",
        "empty": "没有文字",
    }.get(status, status)


def mineru_detail(outcome: ParseOutcome, pairs: Sequence[DerivedCandidate]) -> str:
    """单份 PDF 的详情：状态、提取器、版本、页码、问题、派生文本与每对对照的双方证据。"""
    document = outcome.document
    lines = [label(outcome.source), f"状态：{mineru_status(outcome)}"]
    if document is not None:
        lines.append(f"版本：mineru/{document.version}；后端：{document.backend}")
    lines.extend(_block_lines(outcome))
    lines.append("")
    lines.append(f"对照候选 {len(pairs)} 对（只读，请核对双方原文）：")
    if not pairs:
        lines.append("  暂无匹配，请结合原件人工复核。")
    for pair in pairs:
        lines.extend(f"  {line}" for line in mineru_pair_lines(pair))
    return "\n".join(lines)


def mineru_pair_lines(pair: DerivedCandidate) -> list[str]:
    """一对对照的纯文本：双方来源与提取器、关系、相似度、风险、双方证据片段。"""
    kind = _KIND_LABELS.get(pair.kind, pair.kind)
    similarity = f"，相似度 {pair.similarity:.2f}" if pair.similarity is not None else ""
    lines = [
        f"· {label(pair.before)} ↔ {label(pair.after)}：{kind}{similarity}",
        f"  双方提取器：{pair.before_extractor} ↔ {pair.after_extractor}",
    ]
    if pair.risk:
        lines.append(f"  风险：{pair.risk}")
    for index, evidence in enumerate(pair.evidence, 1):
        lines.append(f"  证据 {index}")
        lines.append(f"    [{evidence.before_location}] {evidence.before_text}")
        lines.append(f"    [{evidence.after_location}] {evidence.after_text}")
    return lines


def mineru_summary(outcome: MineruOutcome) -> str:
    counts = outcome.counts()
    parts = [f"{_STATUS_LABELS.get(s, s)} {n}" for s, n in sorted(counts.items()) if n]
    summary = (
        f"MinerU 解析：{'、'.join(parts) or '无'}；对照候选 {len(outcome.derived.candidates)} 对"
    )
    if outcome.derived.skipped:
        summary += f"；超出 {MAX_DERIVED_PAIRS} 对上限未比较 {len(outcome.derived.skipped)} 份"
    if outcome.comparison_error:
        summary += f"；本地对照中止，{outcome.comparison_error}"
    return summary


# ---------------------------------------------------------------------- TEI


def tei_plan_job(
    roots: RootMap,
    report: ReviewReport,
    selection: Sequence[SourceRef],
    config: object,
    threshold: float,
) -> Job:
    """本地提取选中材料的标题/摘要（不上传），整理 TEI 请求预览；派生解析结果不在此路径内。"""
    from file_toolbox.core.document_ai.tei import TeiConfig

    assert isinstance(config, TeiConfig)

    def run(cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]) -> object:
        progress(0, 2, "正在读取选中材料的本地文本（只读，不上传）")
        if cancel_check():
            raise RequestCancelled()
        texts = semantic_texts(roots, report, selection, cancel=cancel_check)
        progress(1, 2, "正在整理 TEI 请求预览")
        plan = plan_semantic(config, report, texts, roots=roots, threshold=threshold)
        progress(2, 2, f"预览已就绪：{len(plan.texts)} 条文本，{len(plan.preview.groups)} 次请求")
        return plan

    return run


def tei_send_job(plan: SemanticPlan) -> Job:
    """按预览的分组串行向量化，再在本地计算相似度；首次失败即停。"""

    def run(cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]) -> object:
        return run_semantic(
            plan,
            cancel=cancel_check,
            progress=lambda done, total: progress(done, total, "正在向量化"),
        )

    return run


def tei_pair_lines(pair: SemanticCandidate) -> list[str]:
    """一对语义候选的纯文本：双方来源、相似度、风险与双方原文证据。"""
    lines = [f"· {label(pair.before)} ↔ {label(pair.after)}：语义相似度 {pair.score:.2f}"]
    if pair.risk:
        lines.append(f"  风险：{pair.risk}")
    lines.append("  说明：语义相似只说明“疑似关联”，不能直接判重或确认替代关系；请人工核对双方原文")
    lines.append(f"  [{label(pair.before)}]")
    lines.extend(f"    {line}" for line in pair.before_text.splitlines())
    lines.append(f"  [{label(pair.after)}]")
    lines.extend(f"    {line}" for line in pair.after_text.splitlines())
    return lines


def tei_summary(result: SemanticResult) -> str:
    return (
        f"TEI 语义候选 {len(result.candidates)} 对（新增 {len(result.fresh)} 对，"
        f"{result.texts} 条文本，维度 {result.dimension}）"
    )


# ------------------------------------------------------------------ 任务中心


def outcome_report(kind: str, value: object) -> tuple[str, dict[str, bool]]:
    """把 job 的真实结果转成任务中心摘要与状态标志；取消、失败、过期都不记“已完成”。"""
    if kind == "plan":
        if isinstance(value, (ParsePlan, SemanticPlan)):
            count = len(value.items) if isinstance(value, ParsePlan) else len(value.texts)
            return f"本地增强预览已就绪：{count} 项可发送", {}
        return "已取消准备本地增强预览", {"cancelled": True}
    if isinstance(value, MineruOutcome):
        counts = value.counts()
        requested = sum(n for status, n in counts.items() if status != "skipped")
        if counts.get("cancelled") and not counts.get("failed"):
            return mineru_summary(value), {"cancelled": True}
        if counts.get("failed") and counts["failed"] == requested:
            return mineru_summary(value), {"success": False}
        if counts.get("failed") or counts.get("cancelled") or value.comparison_error:
            return mineru_summary(value), {"partial": True}
        return mineru_summary(value), {}
    if isinstance(value, SemanticResult):
        return tei_summary(value), {}
    return "已取消本地增强", {"cancelled": True}


__all__ = [
    "MAX_SELECTION",
    "MINERU_TIMEOUT_RANGE",
    "TEI_TIMEOUT_RANGE",
    "AugmentContext",
    "MineruOutcome",
    "check_selection",
    "mineru_detail",
    "mineru_pair_lines",
    "mineru_plan_job",
    "mineru_send_job",
    "mineru_short",
    "mineru_status",
    "mineru_summary",
    "outcome_report",
    "tei_pair_lines",
    "tei_plan_job",
    "tei_send_job",
    "tei_summary",
]
