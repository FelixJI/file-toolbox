"""在新扫描上生成续审草稿。旧来源只参与比对，不用于访问文件。"""

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from itertools import pairwise
from pathlib import Path, PurePosixPath

from .comparison import InputVersion, number_and_title
from .decisions import (
    DecisionGroup,
    ReviewDecisions,
    _canonical,
    _parse_choices,
    _read_decision_config,
    _source_key,
    _validate_partition,
    validate_decisions,
)
from .models import SourceRef, validate_native_parts
from .review import ReviewReport
from .rules import NamingRule, NamingRules, _array, _object, _string
from .scanner import DOCUMENT_SUFFIXES, _skip_reason, check_cancel

# 这些标记在相似度计算结束后才添加，仅表示展示或报告省略了部分差异。
_DISPLAY_LIMITS = frozenset({"excerpt_limit", "fragment_limit", "report_fragment_limit"})


@dataclass(frozen=True)
class ResumeChange:
    source: SourceRef
    reason: str


@dataclass(frozen=True)
class ResumePlan:
    decisions: ReviewDecisions
    retained_groups: int
    cleared_reviews: int
    changes: tuple[ResumeChange, ...]
    weak_matches: tuple[tuple[SourceRef, SourceRef], ...]

    @property
    def pending_groups(self) -> int:
        return sum(group.state == "pending" for group in self.decisions.groups)


def _source_ref(value: object) -> SourceRef:
    return SourceRef(*_source_key(value))


def _previous_inputs(
    config: dict[str, object],
    report: ReviewReport,
    cancel: Callable[[], bool] | None,
) -> dict[SourceRef, InputVersion]:
    binding = report.binding
    expected = asdict(replace(binding, documents=()))
    old = _object(config.get("binding"), set(expected), "原决定绑定").copy()
    versions = _array(old.pop("documents", None), "原材料")
    del expected["documents"]
    if _canonical(old) != _canonical(expected):
        raise ValueError("根 ID、命名设置、审阅规则或扫描覆盖不一致，不能续审")
    # 已移走的材料没有当前扫描记录。仅用本次扫描的规则和原相对名核对字段，
    # 不执行旧 JSON 指定的表达式，也不从原来源构造物理路径。
    naming = NamingRules(
        tuple(
            NamingRule(
                rule.id,
                "filename" if rule.target == "filename" else "relative_path",
                re.compile(rule.pattern, rule.flags),
            )
            for rule in binding.naming_rules
        ),
        {entry.source: entry.fields for entry in binding.naming_overrides},
    )
    current = {doc.source: doc for doc in binding.documents}
    previous: dict[SourceRef, InputVersion] = {}
    for version in versions:
        check_cancel(cancel)
        row = _object(version, {"source", "sha256", "format", "status", "fields"}, "原材料")
        source = _source_ref(row.get("source"))
        if source.relative_path == ".":
            raise ValueError("原决定把根目录列成了文件，请检查原决定中的来源")
        parts = source.relative_path.split("/")
        validate_native_parts(parts)
        if any(_skip_reason(part) for part in parts):
            raise ValueError("原决定含扫描时必会跳过的临时或内部来源，不能续审")
        suffix = PurePosixPath(source.relative_path).suffix.lower()
        digest = _string(row, "sha256")
        if (
            source.root_id not in binding.root_ids
            or source in previous
            or suffix not in DOCUMENT_SUFFIXES
            or not re.fullmatch("[0-9a-f]{64}", digest)
        ):
            raise ValueError("原决定有重复、未知或无法核验的材料，不能续审")
        recorded = (
            replace(current[source], sha256=digest)
            if source in current
            else InputVersion(source, digest, suffix[1:], "ok", naming.extract(source))
        )
        if _canonical(row) != _canonical(asdict(recorded)):
            raise ValueError("原决定的材料格式、状态或命名字段不符，不能续审")
        previous[source] = recorded
    if not naming.manual.keys() <= previous.keys():
        raise ValueError("原决定的人工命名指向不存在的材料，不能续审")
    # 按根和路径段排序后，若同一来源兼作父目录，它与首个子项必然相邻。
    paths = sorted((src.root_id, *src.relative_path.split("/")) for src in previous)
    for parent, child in pairwise(paths):
        if child[: len(parent)] == parent:
            raise ValueError("原决定把同一来源同时列为文件和目录，不能续审")
    return previous


def _check_scan(report: ReviewReport) -> None:
    if (
        report.scan_summary.failed
        or report.binding.scan_coverage_issues
        or any(
            doc.scan.status != "ok"
            or doc.scan.sha256 is None
            or {"input_changed", "read_failed", "scan_not_verified"}.intersection(
                doc.extraction.issues
            )
            for doc in report.documents
        )
    ):
        raise ValueError("当前扫描不完整或材料读取异常，请处理后重新扫描再续审")


def _affected_sources(
    report: ReviewReport,
    previous: dict[SourceRef, InputVersion],
    cancel: Callable[[], bool] | None,
) -> tuple[dict[SourceRef, str], list[tuple[SourceRef, SourceRef]]]:
    current = {doc.source for doc in report.binding.documents}
    reasons = {ref: "本次未扫描到，已从草稿移除" for ref in previous if ref not in current}
    for doc in report.binding.documents:
        check_cancel(cancel)
        old = previous.get(doc.source)
        if old is None:
            reasons[doc.source] = "新增材料"
        elif old != doc:
            reasons[doc.source] = "内容或输入信息变化"
    # 只从新增和改件出发。两个旧组曾被建议合并，不足以推翻人工拆分。
    changed = current.intersection(reasons)
    for evidence in report.groups:
        if not changed.isdisjoint(evidence.members):
            for ref in evidence.members:
                reasons.setdefault(ref, "与新增或改动材料同名或同内容")
    # 编号和标题可直接从扫描取得，即使因高频、比较上限或缺少正文没有生成比较对。
    keys: dict[SourceRef, tuple[str, str, str]] = {}
    for document in report.documents:
        ref = document.scan.source
        number, title = number_and_title(document.scan)
        # 规则标题已合并空白，跨格式回退到干名时按同样方式比较。人工标题不遮蔽原名。
        stem = PurePosixPath(ref.relative_path).stem.casefold()
        keys[ref] = number, " ".join(title.split()), " ".join(stem.split())
    numbers = {keys[ref][0] for ref in changed}
    titles = {keys[ref][1] for ref in changed}
    stems = {keys[ref][2] for ref in changed}
    for ref, (number, title, stem) in keys.items():
        if number and number in numbers:
            reasons.setdefault(ref, "与新增或改动材料编号相同")
        elif (title and title in titles) or (stem and stem in stems):
            reasons.setdefault(ref, "与新增或改动材料标题或文件干名相同")
    weak = []
    for pair in report.comparisons:
        check_cancel(cancel)
        if (pair.before in changed) == (pair.after in changed):
            continue
        old_ref, new_ref = (
            (pair.after, pair.before) if pair.before in changed else (pair.before, pair.after)
        )
        # 仅共用一个词也会触发检索。其余或未知的限制仍须重审。
        if pair.kind == "candidate_only" and _DISPLAY_LIMITS.issuperset(pair.issues):
            weak.append((old_ref, new_ref))
        else:
            reasons.setdefault(old_ref, "与新增或改动材料近似，或候选比较不完整")
    for members in report.suggested_groups:
        if not changed.isdisjoint(members):
            for ref in members:
                reasons.setdefault(ref, "与新增或改动材料同属建议组")
    return reasons, weak


def resume_decisions(
    path: Path, report: ReviewReport, *, cancel_check: Callable[[], bool] | None = None
) -> ResumePlan:
    """保留未受影响的原分组。任何新增、受影响组均无代表，须重新核对。"""
    check_cancel(cancel_check)
    _check_scan(report)
    config = _read_decision_config(path)
    if _array(config.get("ai_fields", []), "ai_fields") or _array(
        config.get("relations", []), "relations"
    ):
        raise ValueError("原决定含已采纳的 AI 字段或材料关系，暂不能续审，请使用原批次精确加载")
    try:
        previous = _previous_inputs(config, report, cancel_check)
        reasons, weak = _affected_sources(report, previous, cancel_check)
    except RecursionError as error:
        raise ValueError("人工决定绑定结构无效") from error
    groups, reviews = _parse_choices(config, _source_ref)
    sources = set(previous)
    _validate_partition(groups, reviews, sources, sources)

    current = {doc.source for doc in report.binding.documents}
    result: list[DecisionGroup] = []
    retained = 0
    for group in groups:
        check_cancel(cancel_check)
        if not any(member in reasons for member in group.members):
            result.append(group)
            retained += 1
            continue
        remaining = tuple(member for member in group.members if member in current)
        if remaining:
            result.append(DecisionGroup(remaining))
            for member in remaining:
                reasons.setdefault(member, "原组有变化，整组重新核对")
    result.extend(DecisionGroup((ref,)) for ref in sorted(current - sources))
    retained_reviews = tuple(review for review in reviews if review.source not in reasons)
    decisions = ReviewDecisions(report.binding, tuple(result), retained_reviews)
    validate_decisions(report, decisions)
    check_cancel(cancel_check)
    return ResumePlan(
        decisions,
        retained,
        len(reviews) - len(retained_reviews),
        tuple(ResumeChange(ref, reason) for ref, reason in sorted(reasons.items())),
        tuple((old, new) for old, new in weak if old not in reasons),
    )
