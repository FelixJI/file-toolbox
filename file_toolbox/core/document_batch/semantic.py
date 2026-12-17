"""#195 TEI 语义补充候选：对显式选中材料的标题/摘要向量化，本地余弦相似度只用于补充候选。

- 文本只来自本地提取（#187 指纹核验读取）的采样片段；本模块不接收 MinerU 结果——启用 TEI 后
  也不会自动拿到解析内容，除非调用方显式传入（界面不提供该路径）。
- 每条文本只向量化一次，按有界分组串行请求；相似度在本地计算，不做全量两两请求；本地计算
  期间响应取消。
- 预览绑定文件状态快照：预览后输入被改动则不发送、在途结果作废。
- 候选必须显示双方文本证据与项目冲突风险；语义相似只说明“疑似关联”，不能直接判重，
  已在本地候选关系中的对只作标记，不改写本地结果或人工决定。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from file_toolbox.core.document_ai import NotAuthorized, NotEnabled, RequestCancelled, TeiConfig
from file_toolbox.core.document_ai.client import Cancel
from file_toolbox.core.document_ai.scope import _ABSOLUTE_PATH
from file_toolbox.core.document_ai.tei import (
    MAX_TEXT_CHARS,
    EmbedPreview,
    EmbedText,
    cosine,
    prepare_embed_preview,
    request_embeds,
)

from .comparison import different_projects
from .extraction import extract_text
from .models import RootMap, ScanRecord, SourceRef
from .relations import pair_guard
from .review import ReviewReport
from .suggestions import _sample

THRESHOLD = 0.85
MAX_TEXTS = 200
MAX_CANDIDATES = 50
MIN_TEXT_CHARS = 20
_BLOCKING_ISSUES = frozenset({"input_changed", "read_failed", "scan_not_verified"})
_CANCEL_EVERY = 256  # 本地两两计算每 256 对检查一次取消


def label(source: SourceRef) -> str:
    """预览里的本地显示名：根 ID + 相对路径，不同根下的同名文件可区分；只显示、不发送。"""
    return f"{source.root_id}:{source.relative_path}"


@dataclass(frozen=True)
class SemanticCandidate:
    before: SourceRef
    after: SourceRef
    score: float
    before_text: str = field(repr=False)
    after_text: str = field(repr=False)
    project_conflict: bool
    existing: bool

    @property
    def risk(self) -> str:
        parts = ["不同项目：本地标记为项目冲突，相似不等于同版"] if self.project_conflict else []
        if self.existing:
            parts.append("已在本地候选关系中（本次只补充相似度）")
        return "；".join(parts)


@dataclass(frozen=True)
class SemanticPlan:
    config: TeiConfig
    preview: EmbedPreview
    texts: tuple[EmbedText, ...]
    sources: tuple[SourceRef, ...]
    records: Mapping[SourceRef, ScanRecord]
    existing: frozenset[tuple[SourceRef, SourceRef]]
    threshold: float
    excluded: tuple[tuple[SourceRef, str], ...]
    roots: RootMap | None = None

    def describe(self) -> list[str]:
        lines = [
            "TEI 只接收以下文本片段（不含文件名、路径）；向量仅用于本地补充候选，不能判重：",
            *self.preview.describe(),
        ]
        lines.extend(f"  · 排除 {label(source)}：{why}" for source, why in self.excluded)
        return lines

    def stale(self) -> str | None:
        """预览后输入文件状态变化（大小/修改时间/普通文件）时返回说明；无根映射时无法核对。"""
        if self.roots is None:
            if not self.sources:
                return None  # 没有任何文本要发送：无需核对文件状态
            return "没有根映射，无法确认输入未变化，请提供扫描时使用的 roots"
        for source in self.sources:
            record = self.records.get(source)
            if record is None:
                return f"{label(source)} 不在当前扫描结果中；请重新扫描"
            reason = pair_guard(self.roots, {source: record}, source, source)()
            if reason is not None:
                return f"{label(source)} 在预览后已被修改或替换，请重新扫描"
        return None


@dataclass(frozen=True)
class SemanticResult:
    candidates: tuple[SemanticCandidate, ...] = field(repr=False)
    dimension: int
    texts: int

    @property
    def fresh(self) -> tuple[SemanticCandidate, ...]:
        return tuple(candidate for candidate in self.candidates if not candidate.existing)


def semantic_texts(
    roots: RootMap,
    report: ReviewReport,
    selection: Sequence[SourceRef],
    *,
    cancel: Cancel | None = None,
) -> dict[SourceRef, str]:
    """从本地提取块采样，跳过无文字层或无法安全读取的材料。"""
    docs = {doc.scan.source: doc for doc in report.documents}
    out: dict[SourceRef, str] = {}
    for source in selection:
        if source in out:
            continue
        doc = docs.get(source)
        if doc is None or _BLOCKING_ISSUES & set(doc.extraction.issues):
            continue
        extracted = extract_text(roots, doc.scan, cancel_check=cancel)
        if "input_changed" in extracted.info.issues:
            raise ValueError(f"{label(source)} 在采样时已变化，请重新扫描")
        sampled, _ = _sample(extracted.blocks, MAX_TEXT_CHARS)
        text = "\n".join(block.text for block in sampled if not _ABSOLUTE_PATH.search(block.text))
        text = text.strip()[:MAX_TEXT_CHARS]
        if len(text) >= MIN_TEXT_CHARS:
            out[source] = text
    return out


def plan_semantic(
    config: TeiConfig,
    report: ReviewReport,
    texts: Mapping[SourceRef, str],
    *,
    roots: RootMap | None = None,
    threshold: float = THRESHOLD,
) -> SemanticPlan:
    """未启用时不构造；文本由调用方提供（界面只传本地提取）。超过上限的材料逐项说明排除。"""
    if not config.enabled:
        raise NotEnabled() from None
    if not 0 < threshold <= 1:
        raise ValueError("阈值须在 (0, 1] 之间")
    items: list[EmbedText] = []
    sources: list[SourceRef] = []
    excluded: list[tuple[SourceRef, str]] = []
    docs = {doc.scan.source: doc for doc in report.documents}
    for index, (source, text) in enumerate(texts.items()):
        if source not in docs:
            excluded.append((source, "不在当前扫描结果中（未知来源）"))
            continue
        if len(items) >= MAX_TEXTS:
            excluded.append((source, f"超过单次上限（{MAX_TEXTS} 条）"))
            continue
        try:
            items.append(EmbedText(f"t{index}", label(source), text))
        except ValueError:
            excluded.append((source, "文本为空、过长或含绝对路径"))
            continue
        sources.append(source)
    preview = prepare_embed_preview(config, items)
    existing: set[tuple[SourceRef, SourceRef]] = set()
    selected = set(sources)
    # 本地精确匹配只记证据组，未必生成逐对比较。只在本次选中范围内展开。
    for group in report.groups:
        members = selected.intersection(group.members)
        existing.update((a, b) for a in members for b in members if a != b)
    for comparison in report.comparisons:
        if comparison.before not in selected or comparison.after not in selected:
            continue
        existing.add((comparison.before, comparison.after))
        existing.add((comparison.after, comparison.before))
    records = {source: docs[source].scan for source in sources}
    return SemanticPlan(
        config,
        preview,
        tuple(items),
        tuple(sources),
        records,
        frozenset(existing),
        threshold,
        tuple(excluded),
        roots,
    )


def run_semantic(
    plan: SemanticPlan,
    *,
    cancel: Cancel | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> SemanticResult:
    """向量化后本地计算相似度（期间响应取消）；只保留达到阈值的前 MAX_CANDIDATES 对。"""
    stopped: Cancel = cancel or (lambda: False)
    if stopped():
        raise RequestCancelled() from None
    vectors = request_embeds(
        plan.config, plan.preview, cancel=stopped, stale=plan.stale, progress=progress
    )
    stale = plan.stale()  # 在途期间输入变化：结果作废
    if stale is not None:
        raise NotAuthorized(stale) from None
    candidates: list[SemanticCandidate] = []
    sources, texts = plan.sources, plan.texts
    dimension = len(next(iter(vectors.values()), ()))
    checked = 0
    for i in range(len(sources)):
        for j in range(i + 1, len(sources)):
            checked += 1
            if checked % _CANCEL_EVERY == 0 and stopped():
                raise RequestCancelled() from None
            score = cosine(vectors[texts[i].text_id], vectors[texts[j].text_id])
            if score < plan.threshold:
                continue
            pair = (sources[i], sources[j])
            candidates.append(
                SemanticCandidate(
                    pair[0],
                    pair[1],
                    round(score, 4),
                    texts[i].text,
                    texts[j].text,
                    different_projects(plan.records[pair[0]], plan.records[pair[1]]),
                    pair in plan.existing,
                )
            )
    if stopped():
        raise RequestCancelled() from None
    candidates.sort(key=lambda c: (c.existing, -c.score))
    return SemanticResult(tuple(candidates[:MAX_CANDIDATES]), dimension, len(sources))


__all__ = [
    "MAX_CANDIDATES",
    "MAX_TEXTS",
    "THRESHOLD",
    "SemanticCandidate",
    "SemanticPlan",
    "SemanticResult",
    "label",
    "plan_semantic",
    "run_semantic",
    "semantic_texts",
]
