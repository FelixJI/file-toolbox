"""解析后的 PDF 之间、解析 PDF 和选中的本地文本之间的只读对照。

- 非 PDF 材料不上传，只在本地读取（#187 指纹核验）；比较器与本地候选关系同一套。
- 部分提取时可提示可见文本相同，但不能因此判定整份文件相同。
- 相同或没有差异片段时取双方首段兜底作为证据；结果只读，不改写报告或决定，也不会自动交给 TEI。
- 200 对上限在提取前约束：先按乘积截断本地材料，再读取，避免读取全量；期间响应取消。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from file_toolbox.core.document_ai import RequestCancelled
from file_toolbox.core.document_ai.client import Cancel

from .comparison import InputVersion, compare_pair, different_projects, prepare_text
from .extraction import ExtractedText, extract_text
from .mineru_batch import ParseResult, derived_text, label
from .models import RootMap, SourceRef
from .review import ReviewReport
from .scanner import ScanInputChanged

MAX_DERIVED_PAIRS = 200
_EVIDENCE_FRAGMENTS = 3
_EVIDENCE_CHARS = 160
_GROUNDED = frozenset({"byte_identical", "normalized_text_identical", "near_revision"})


@dataclass(frozen=True)
class DerivedEvidence:
    """双方文本证据（纯文本片段），带位置；相同或无差异时为双方首段。"""

    before_location: str
    after_location: str
    before_text: str = field(repr=False)
    after_text: str = field(repr=False)


@dataclass(frozen=True)
class DerivedCandidate:
    before: SourceRef  # 已解析的 PDF
    after: SourceRef  # 另一份解析 PDF 或同时选中的本地文本
    kind: str
    similarity: float | None
    issues: tuple[str, ...]
    evidence: tuple[DerivedEvidence, ...] = field(repr=False)
    before_extractor: str
    after_extractor: str

    @property
    def risk(self) -> str:
        parts = []
        if "different_projects" in self.issues:
            parts.append("不同项目：本地标记为项目冲突，相似不等于同版")
        if "extraction_not_complete" in self.issues:
            parts.append("解析结果不完整（截断/跳过/后端不匹配），不能据此判同版")
        if "diff_work_limit" in self.issues:
            parts.append("差异计算达到上限，相似度为近似值")
        return "；".join(parts)


@dataclass(frozen=True)
class DerivedResult:
    candidates: tuple[DerivedCandidate, ...] = field(repr=False)
    skipped: tuple[SourceRef, ...] = ()  # 超出对照上限的材料

    def describe(self) -> list[str]:
        lines = [f"对照候选 {len(self.candidates)} 对（只读；本地文本材料未上传）："]
        lines.extend(
            f"  · {label(c.before)} ↔ {label(c.after)}：{c.kind}"
            + (f"，相似度 {c.similarity:.2f}" if c.similarity is not None else "")
            + (f"；{c.risk}" if c.risk else "")
            for c in self.candidates
        )
        if self.skipped:
            lines.append(
                f"  · 超出 {MAX_DERIVED_PAIRS} 对上限，未比较："
                + "、".join(label(s) for s in self.skipped)
            )
        return lines


def _location(position: object) -> str:
    return getattr(position, "location", "") if position is not None else ""


def _fallback(before: ExtractedText, after: ExtractedText) -> tuple[DerivedEvidence, ...]:
    a = next((block for block in before.blocks if block.text.strip()), None)
    b = next((block for block in after.blocks if block.text.strip()), None)
    if a is None or b is None:
        return ()
    return (
        DerivedEvidence(a.location, b.location, a.text[:_EVIDENCE_CHARS], b.text[:_EVIDENCE_CHARS]),
    )


def derived_candidates(
    roots: RootMap,
    report: ReviewReport,
    result: ParseResult,
    selection: Sequence[SourceRef],
    *,
    cancel: Cancel | None = None,
) -> DerivedResult:
    """先为 PDF 之间的不重复对照预留预算，再按剩余预算读取本地材料。"""
    parsed = {
        outcome.source: text
        for outcome in result.outcomes
        if (text := derived_text(outcome)) is not None and text.blocks
    }
    if not parsed:
        return DerivedResult(())
    docs = {doc.scan.source: doc for doc in report.documents}
    uploaded = {item.source for item in result.outcomes}
    others = [s for s in dict.fromkeys(selection) if s not in uploaded and s in docs]
    pdfs = list(parsed)
    count = 1
    while count < len(pdfs) and count * (count + 1) // 2 <= MAX_DERIVED_PAIRS:
        count += 1
    room = (MAX_DERIVED_PAIRS - count * (count - 1) // 2) // count
    skipped = (*pdfs[count:], *others[room:])
    pdfs = pdfs[:count]
    texts = {s: parsed[s] for s in pdfs}
    for source in others[:room]:
        if cancel is not None and cancel():
            raise RequestCancelled() from None
        local = extract_text(roots, docs[source].scan, cancel_check=cancel)
        if "input_changed" in local.info.issues:
            raise ScanInputChanged(f"{label(source)} 在扫描后变化，请重新扫描")
        if local.blocks:
            texts[source] = local
    sources = list(texts)
    prepared = {s: prepare_text(text, cancel) for s, text in texts.items()}
    out: list[DerivedCandidate] = []
    for index, pdf_source in enumerate(pdfs):
        if cancel is not None and cancel():
            raise RequestCancelled() from None
        derived = texts[pdf_source]
        for other in sources[index + 1 :]:
            extracted = texts[other]
            comparison = compare_pair(
                InputVersion.from_scan(docs[pdf_source].scan),
                InputVersion.from_scan(docs[other].scan),
                prepared[pdf_source],
                prepared[other],
                project_conflict=different_projects(docs[pdf_source].scan, docs[other].scan),
                cancel=cancel,
            )
            similarity = comparison.similarity or 0.0
            grounded = (
                comparison.kind in _GROUNDED
                or (comparison.kind == "same_name_conflict" and similarity > 0)
                or (similarity == 1.0 and not comparison.fragments)
            )
            if not grounded:
                continue  # candidate_only / 缺正文等无依据的对不展示
            evidence = tuple(
                DerivedEvidence(
                    _location(fragment.before.start),
                    _location(fragment.after.start),
                    fragment.before.text[:_EVIDENCE_CHARS],
                    fragment.after.text[:_EVIDENCE_CHARS],
                )
                for fragment in comparison.fragments[:_EVIDENCE_FRAGMENTS]
            )
            out.append(
                DerivedCandidate(
                    pdf_source,
                    other,
                    comparison.kind,
                    comparison.similarity,
                    comparison.issues,
                    evidence or _fallback(derived, extracted),
                    derived.info.extractor,
                    extracted.info.extractor,
                )
            )
    return DerivedResult(tuple(out), skipped)


__all__ = [
    "MAX_DERIVED_PAIRS",
    "DerivedCandidate",
    "DerivedEvidence",
    "DerivedResult",
    "derived_candidates",
    "label",
]
