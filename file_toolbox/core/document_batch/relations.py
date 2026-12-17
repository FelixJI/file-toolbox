"""#193：为显式选中的一对 A → B 候选构造关系分析请求（与 Qt 无关）。

输入只有 #188 的 ``Comparison``（含来源定位的差异片段及上下文）和调用方给出的确定性事实，
不是全库请求。本地差异（``local_changes``）始终完整保留，模型结果只能补充解释，不能覆盖、
隐藏或筛掉本地片段。证据 ID 按方向固定：``A*`` 只属于 A 侧，``B*`` 只属于 B 侧。
超长输入按固定级别缩减并注明截断范围；任何片段若无法通过 #191 的文本校验（如疑似绝对路径）
则不发送并记入 ``excluded_evidence``，本地仍完整显示。
"""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType

from file_toolbox.core.document_ai import (
    AnalysisItem,
    AnalysisPreview,
    AnalysisScope,
    Evidence,
    NotEnabled,
    ServiceConfig,
    prepare_preview,
)
from file_toolbox.core.document_ai.scope import freeze_scope  # 包级未导出，直接取模块

from .comparison import Comparison, OriginalSlice
from .models import RootMap, ScanRecord, SourceRef
from .relations_schema import ITEM_ID, ITEM_SCHEMA, OVERVIEW_EVIDENCE, SIDES, TASK
from .review import ReviewReport

_ASPECT_ORDER = ("money", "duration", "ratio", "unit", "negation", "number")
_NUMBER = "number"
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
# 只看差异文本自身及紧邻的单位（原文内 + 上下文首尾各 12 字符），不把附近所有类别都当成变化。
_UNIT_WINDOW = 12
_DURATION_AFTER = re.compile(
    r"\s*(?:hours?|hrs?|days?|minutes?|seconds?|months?|years?|weeks?|"
    r"小时|天|日|个工作日|工作日|分钟|秒|个月|月|年|周|星期)(?![A-Za-z])",
    re.I,
)
_MONEY_AFTER = re.compile(
    r"\s*(?:[万亿]\s*)?(?:元|美元|美金|欧元|日元|人民币|dollars?|USD|EUR|CNY|RMB|JPY|GBP)(?![A-Za-z])",
    re.I,
)
_MONEY_BEFORE = re.compile(r"(?:USD|EUR|CNY|RMB|JPY|GBP|¥|\$|€|£)\s*$", re.I)
_RATIO_AFTER = re.compile(r"\s*(?:%|％|percent|个百分点)")
# (上下文字符, 原文字符上限, 最多发送片段数)；逐级缩减直到满足 max_input_chars。
_LEVELS: tuple[tuple[int, int, int | None], ...] = (
    (100, 280, None),
    (40, 280, None),
    (0, 160, None),
    (0, 60, None),
    (0, 60, 20),
    (0, 60, 8),
)
_MAX_TEXT = 20_000  # #191 的单条文本上限


class RelationError(ValueError):
    """请求无法构造或超出服务上限；消息可直接展示，不含正文。"""


@dataclass(frozen=True)
class LocalChange:
    """#188 片段的本地逐项视图：方向固定 A → B，带位置与高亮类别。"""

    index: int
    fragment_id: str
    aspects: tuple[str, ...]
    method: str
    before: OriginalSlice = field(repr=False)
    after: OriginalSlice = field(repr=False)


@dataclass(frozen=True)
class RelationRequest:
    comparison: Comparison
    scope: AnalysisScope
    local_changes: tuple[LocalChange, ...]
    facts: tuple[str, ...]
    evidence_sides: Mapping[str, str]
    evidence_aspects: Mapping[str, tuple[str, ...]]
    truncations: tuple[str, ...]
    excluded_evidence: tuple[str, ...]
    warnings: tuple[str, ...]
    sent_fragments: int

    @property
    def key(self) -> tuple[object, ...]:
        """输入身份：方向、两侧来源、比较种类与全部片段 ID；任一变化即视为新输入。"""
        return (
            self.comparison.before,
            self.comparison.after,
            self.comparison.kind,
            tuple(change.fragment_id for change in self.local_changes),
        )

    @property
    def evidence(self) -> Mapping[str, str]:
        return {evidence.evidence_id: evidence.text for evidence in self.scope.evidence}


def _units(text: str, context_before: str, context_after: str) -> set[str]:
    """差异文本里每个数字紧邻的单位 → 方面；单位在前后都看，但窗口很小。"""
    found: set[str] = set()
    for match in _NUMBER_RE.finditer(text):
        tail = text[match.end() : match.end() + _UNIT_WINDOW] + context_after[:_UNIT_WINDOW]
        head = (context_before + text[: match.start()])[-_UNIT_WINDOW:]
        if _RATIO_AFTER.match(tail):
            found.add("ratio")
        elif _DURATION_AFTER.match(tail):
            found.add("duration")
        elif _MONEY_AFTER.match(tail) or _MONEY_BEFORE.search(head):
            found.add("money")
        else:
            found.add(_NUMBER)
    return found


def quantity(part: OriginalSlice, aspect: str) -> str | None:
    """只取一个能确定单位的量。单位可能留在相邻上下文，不能只核对数字。"""
    matches = list(_NUMBER_RE.finditer(part.text))
    if len(matches) != 1 or aspect not in {"money", "ratio", "duration"}:
        return None
    match = matches[0]
    head = (part.context_before + part.text[: match.start()])[-_UNIT_WINDOW:]
    tail = (part.text[match.end() :] + part.context_after)[:_UNIT_WINDOW]
    if re.search(r"[\d.,+\-−－]\s*$", head):
        return None  # 符号或更长数值的一部分
    prefix = _MONEY_BEFORE.search(head) if aspect == "money" else None
    pattern = {"money": _MONEY_AFTER, "duration": _DURATION_AFTER, "ratio": _RATIO_AFTER}[aspect]
    suffix = pattern.match(tail)
    if not prefix and not suffix:
        return None
    if prefix and not suffix and re.match(r"\s*[\d.,万亿千百]", tail):
        return None
    return "".join(
        value.strip()
        for value in (prefix[0] if prefix else "", match[0], suffix[0] if suffix else "")
    )


def slice_aspects(*slices: OriginalSlice) -> tuple[str, ...]:
    """差异自身的方面：只取与差异文本重叠的高亮，再加上紧邻单位；无则为“文本”。"""
    found: set[str] = set()
    for slice_ in slices:
        begin = len(slice_.context_before)
        end = begin + len(slice_.text)
        for highlight in slice_.highlights:
            if highlight.end > begin and highlight.start < end:
                found.add(highlight.category)
        if slice_.text:
            found |= _units(slice_.text, slice_.context_before, slice_.context_after)
        else:
            # 零宽锚点（插入/删除）：只看紧随其后的否定词，不把上下文其他类别当成变化。
            for highlight in slice_.highlights:
                if (
                    highlight.category == "negation"
                    and begin <= highlight.start < begin + _UNIT_WINDOW
                ):
                    found.add("negation")
    ordered = tuple(aspect for aspect in _ASPECT_ORDER if aspect in found)
    return ordered or ("text",)


def local_changes(comparison: Comparison) -> tuple[LocalChange, ...]:
    """本地逐项差异；完整列出全部片段，不受模型结果影响。"""
    return tuple(
        LocalChange(
            index,
            fragment.fragment_id,
            slice_aspects(fragment.before, fragment.after),
            fragment.method,
            fragment.before,
            fragment.after,
        )
        for index, fragment in enumerate(comparison.fragments, 1)
    )


def _position(slice_: OriginalSlice, *, start: bool) -> str:
    spot = slice_.start if start else slice_.end
    if spot is None:
        return "无位置"
    return f"{spot.location} 偏移 {spot.offset}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _spot_text(slice_: OriginalSlice, context: int, text_limit: int) -> str:
    original = slice_.text or "（插入/删除锚点：该侧无原文）"
    parts = [
        f"位置 {_position(slice_, start=True)} → {_position(slice_, start=False)}",
        f"原文：{_clip(original, text_limit)}",
    ]
    if context:
        parts.insert(1, f"前文：{_clip(slice_.context_before[-context:], context)}")
        parts.append(f"后文：{_clip(slice_.context_after, context)}")
    if slice_.boundaries:
        parts.append("结构边界：" + "、".join(slice_.boundaries))
    return "\n".join(parts)


def _overview(comparison: Comparison, side: str) -> str:
    before = side == "A"
    source = comparison.before if before else comparison.after
    coverage = comparison.before_coverage if before else comparison.after_coverage
    lines = [f"{side} 侧：{source.root_id}:{source.relative_path}"]
    for fragment in comparison.fragments[:1]:
        version = fragment.before_input if before else fragment.after_input
        fmt = version.format or "未知"
        lines.append(f"格式 {fmt}；提取状态 {version.status}")
        named = {k: v.selected.value for k, v in version.fields.items() if v.selected.value}
        if named:
            lines.append("命名字段：" + json.dumps(named, ensure_ascii=False, sort_keys=True))
    if coverage is not None:
        lines.append(
            f"提取 {coverage.extractor} {coverage.status}；覆盖 {coverage.coverage}；"
            f"块 {coverage.blocks}"
        )
        if coverage.issues:
            lines.append("提取问题：" + "、".join(coverage.issues))
        if coverage.limited_locations:
            lines.append("受限位置：" + "、".join(coverage.limited_locations[:20]))
    return "\n".join(lines)


def comparison_facts(comparison: Comparison, extra: Iterable[str] = ()) -> tuple[str, ...]:
    """确定性事实：比较种类、相似度、问题与调用方附加事实（如文件名提示）。"""
    facts = [f"比较种类 {comparison.kind}"]
    if comparison.similarity is not None:
        facts.append(f"相似度 {comparison.similarity}")
    if comparison.issues:
        facts.append("本地问题标记：" + "、".join(comparison.issues))
    facts.extend(extra)
    return tuple(facts)


def local_hints(comparison: Comparison) -> tuple[str, ...]:
    """本地提示：扫描件无正文、片段截断等；这些是覆盖说明，不是结论。"""
    hints: list[str] = []
    coverages = [c for c in (comparison.before_coverage, comparison.after_coverage) if c]
    if not comparison.fragments:
        if "missing_text" in comparison.issues or any(
            c.status in {"empty", "not_extracted"} for c in coverages
        ):
            hints.append("至少一侧没有可提取正文（如扫描件），本地没有可比片段：证据不足。")
        else:
            hints.append("本地没有差异片段；两侧相同或无可比正文，见确定性事实。")
    if comparison.fragments and any(
        f.before.excerpt_truncated or f.after.excerpt_truncated for f in comparison.fragments
    ):
        hints.append("部分片段原文超长已截断，完整上下文请回原文核对。")
    if "fragment_limit" in comparison.issues or "report_fragment_limit" in comparison.issues:
        hints.append("片段数量超过上限，本地只保留部分差异。")
    return tuple(hints)


def _fields(
    comparison: Comparison, facts: Iterable[str], changes: tuple[LocalChange, ...]
) -> dict[str, str]:
    """只放元数据与类别，不放正文：正文只经证据 ID 引用，便于按预算缩减。"""
    local = "\n".join(f"{c.index}: {'/'.join(c.aspects)}" for c in changes) or "无片段"
    return {
        "direction": "A → B；A 为 before，B 为 after，方向由调用方选择，不代表新旧",
        "A": f"{comparison.before.root_id}:{comparison.before.relative_path}",
        "B": f"{comparison.after.root_id}:{comparison.after.relative_path}",
        "facts": "\n".join(facts),
        "local_changes": local,
    }


def _reason(error: ValueError) -> str:
    message = str(error)
    if "路径" in message:
        return "含疑似绝对路径"
    if "字符" in message:
        return f"超过 {_MAX_TEXT} 字符上限"
    return "未通过文本校验"


def _draft(
    comparison: Comparison,
    changes: tuple[LocalChange, ...],
    facts: tuple[str, ...],
    context: int,
    text_limit: int,
    max_fragments: int | None,
) -> tuple[AnalysisScope, dict[str, str], dict[str, tuple[str, ...]], list[str], list[str], int]:
    """按一个缩减级别构造范围；返回 (scope, 证据方向, 证据高亮, 截断说明, 未发送说明, 发送片段数)。"""
    truncations: list[str] = []
    excluded: list[str] = []
    evidence: list[Evidence] = []
    sides: dict[str, str] = {}
    aspects: dict[str, tuple[str, ...]] = {}
    for side in SIDES:
        try:
            evidence.append(Evidence(OVERVIEW_EVIDENCE[side], _overview(comparison, side)))
        except ValueError as error:
            excluded.append(f"{side} 侧概况{_reason(error)}，未发送")
            continue
        sides[OVERVIEW_EVIDENCE[side]] = side
        aspects[OVERVIEW_EVIDENCE[side]] = ()
    selected = changes if max_fragments is None else changes[:max_fragments]
    if max_fragments is not None and len(changes) > max_fragments:
        truncations.append(
            f"片段共 {len(changes)} 个，只发送前 {max_fragments} 个；"
            f"其余 {len(changes) - max_fragments} 个仅在本地显示"
        )
    for change in selected:
        for side, slice_ in (("A", change.before), ("B", change.after)):
            evidence_id = f"{side}{change.index}"
            if len(slice_.text) > text_limit:
                truncations.append(
                    f"片段 {change.index} {side} 侧原文只保留前 {text_limit} 字符"
                    f"（共 {len(slice_.text)}）"
                )
            if context and (
                len(slice_.context_before) > context or len(slice_.context_after) > context
            ):
                truncations.append(f"片段 {change.index} 上下文各保留 {context} 字符")
            try:
                evidence.append(Evidence(evidence_id, _spot_text(slice_, context, text_limit)))
            except ValueError as error:
                excluded.append(f"片段 {change.index} {side} 侧原文{_reason(error)}，未发送")
                continue
            sides[evidence_id] = side
            aspects[evidence_id] = slice_aspects(slice_)
    try:
        item = AnalysisItem(
            ITEM_ID, _fields(comparison, facts, changes), tuple(e.evidence_id for e in evidence)
        )
        scope = AnalysisScope("document-relations", TASK, ITEM_SCHEMA, (item,), tuple(evidence))
    except ValueError as error:
        raise RelationError(str(error)) from None
    return scope, sides, aspects, truncations, excluded, len(selected)


def build_relation_request(
    comparison: Comparison, *, extra_facts: Iterable[str] = ()
) -> RelationRequest:
    """完整级别（上下文 100 字符、原文 280 字符、全部片段）的请求；不发网络。"""
    changes = local_changes(comparison)
    facts = comparison_facts(comparison, extra_facts)
    scope, sides, aspects, truncations, excluded, sent = _draft(
        comparison, changes, facts, *_LEVELS[0]
    )
    return RelationRequest(
        comparison,
        scope,
        changes,
        facts,
        MappingProxyType(sides),
        MappingProxyType(aspects),
        tuple(truncations),
        tuple(excluded),
        local_hints(comparison),
        sent,
    )


def body_size(config: ServiceConfig, scope: AnalysisScope) -> int:
    """真实请求体长度：直接走 #191 ``prepare_preview`` 的序列化，不重复口径。"""
    try:
        return len(prepare_preview(config, freeze_scope(scope)).body_json)
    except ValueError as error:
        if "max_input_chars" in str(error):
            return config.max_input_chars + 1  # 超限：由 fit_budget 继续缩减
        raise RelationError(str(error)) from None


def fit_budget(config: ServiceConfig, request: RelationRequest) -> RelationRequest:
    """逐级缩减直到真实请求体不超过 ``max_input_chars``；每次缩减都注明截断范围。"""
    for context, text_limit, max_fragments in _LEVELS:
        scope, sides, aspects, truncations, excluded, sent = _draft(
            request.comparison,
            request.local_changes,
            request.facts,
            context,
            text_limit,
            max_fragments,
        )
        if body_size(config, scope) <= config.max_input_chars:
            return replace(
                request,
                scope=scope,
                evidence_sides=MappingProxyType(sides),
                evidence_aspects=MappingProxyType(aspects),
                truncations=tuple(truncations),
                excluded_evidence=tuple(excluded),
                sent_fragments=sent,
            )
    raise RelationError("这一对的输入超过服务 max_input_chars 上限，无法发送；请提高上限或缩小范围")


def prepare_relation(
    config: ServiceConfig, comparison: Comparison, *, extra_facts: Iterable[str] = ()
) -> tuple[RelationRequest, AnalysisPreview]:
    """未启用时不构造、不发送；启用时返回按预算缩减的请求与 #191 预览（授权凭据）。"""
    if not config.enabled:
        raise NotEnabled() from None
    fitted = fit_budget(config, build_relation_request(comparison, extra_facts=extra_facts))
    return fitted, prepare_preview(config, fitted.scope)


def input_guard(
    roots: RootMap, report: ReviewReport, before: SourceRef, after: SourceRef
) -> Callable[[], str | None]:
    """按 #192 的文件状态快照（普通文件、大小、修改时间）在发送前、返回后与采纳前核对 A、B。

    与扫描记录（#187）比对，只做 ``lstat``：不读取正文、不重复计算 hash；最终导出仍由既有
    校验负责。返回 None 表示未变化；否则返回说明，调用方必须拒绝发送或拒绝采纳。
    """
    docs = {doc.scan.source: doc.scan for doc in report.documents}
    return pair_guard(roots, docs, before, after)


def pair_guard(
    roots: RootMap, docs: Mapping[SourceRef, ScanRecord], before: SourceRef, after: SourceRef
) -> Callable[[], str | None]:
    """单次比较与批次共用文件状态检查，批次只需索引一次扫描记录。"""
    snapshot = tuple(
        (label, source, docs.get(source)) for label, source in (("A", before), ("B", after))
    )

    def check() -> str | None:
        for label, source, scan in snapshot:
            name = _name(source)
            if scan is None or scan.size is None or scan.mtime_ns is None:
                return (
                    f"{label}（{name}）没有可核验的文件状态快照，无法确认输入未变化；请重新扫描。"
                )
            try:
                info = roots.path_for(source).lstat()
            except OSError:
                return f"{label}（{name}）无法读取；请确认文件仍然可用。"
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != scan.size
                or info.st_mtime_ns != scan.mtime_ns
            ):
                return f"{label}（{name}）在扫描后已被修改或替换；请重新扫描后再分析。"
        return None

    return check


def _name(source: SourceRef) -> str:
    return source.relative_path if source.relative_path != "." else source.root_id


__all__ = [
    "LocalChange",
    "RelationError",
    "RelationRequest",
    "body_size",
    "build_relation_request",
    "comparison_facts",
    "fit_budget",
    "input_guard",
    "local_changes",
    "local_hints",
    "prepare_relation",
    "slice_aspects",
]
