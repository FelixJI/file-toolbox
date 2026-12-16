"""Read-only batch review API shared by CLI and future GUI callers."""

import re
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Literal

from .comparison import (
    RULE_VERSION,
    Comparison,
    EvidenceGroup,
    InputVersion,
    PreparedText,
    block_candidates,
    compare_pair,
    different_projects,
    prepare_text,
    project_key,
)
from .extraction import ExtractedText, ExtractionInfo, extract_text
from .models import RootMap, ScanRecord, ScanSummary, ScanTally, SourceRef
from .rules import NamingRules
from .scanner import DOCUMENT_SUFFIXES, check_cancel, iter_scan

_CACHE_ENTRIES = 4096
_TEXT_BUDGET = 1_600_000  # Approximate weight, not a byte or OS memory guarantee.
_MAX_REPORT_FRAGMENTS = 1200
_SUPPLEMENT = re.compile(r"补充协议|补充合同|addendum|supplement", re.I)


@dataclass(frozen=True)
class RuleInput:
    id: str
    target: str
    pattern: str
    flags: int


@dataclass(frozen=True)
class NamingOverride:
    source: SourceRef
    fields: dict[str, str]


@dataclass(frozen=True)
class ReviewBinding:
    rule_version: str
    root_ids: tuple[str, ...]
    naming_rules: tuple[RuleInput, ...]
    naming_overrides: tuple[NamingOverride, ...]
    documents: tuple[InputVersion, ...]
    scan_coverage_issues: tuple[InputVersion, ...]


@dataclass(frozen=True)
class ReviewDocument:
    scan: ScanRecord
    extraction: ExtractionInfo
    supplement_hint: bool = False


@dataclass(frozen=True)
class ReviewStats:
    candidate_pairs: int
    common_keys_skipped: int
    pair_limit_reached: bool
    extraction_cache_hits: int
    comparison_cache_hits: int
    text_budget_deferred: int
    fragments_omitted_by_report_limit: int


@dataclass(frozen=True)
class ReviewReport:
    binding: ReviewBinding
    scan_summary: ScanSummary
    scan_issues: tuple[ScanRecord, ...]
    documents: tuple[ReviewDocument, ...]
    groups: tuple[EvidenceGroup, ...]
    comparisons: tuple[Comparison, ...] = field(repr=False)
    suggested_groups: tuple[tuple[SourceRef, ...], ...]
    stats: ReviewStats
    requested_comparison: Comparison | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ReviewProgress:
    phase: Literal["scan", "extract", "compare"]
    completed: int
    total: int | None


def _material(record: ScanRecord) -> ScanRecord | None:
    if record.entry_type == "file" and record.status != "skipped":
        return record
    # lstat can fail before the scanner knows the entry type; preserve named materials.
    suffix = PurePosixPath(record.source.relative_path).suffix.lower()
    if (
        record.entry_type == "unknown"
        and record.status in {"unavailable", "changed"}
        and suffix in DOCUMENT_SUFFIXES
    ):
        return replace(record, format=suffix[1:])
    return None


def _suggestions(
    documents: list[ReviewDocument],
    groups: tuple[EvidenceGroup, ...],
    comparisons: list[Comparison],
    cancel: Callable[[], bool] | None,
) -> tuple[tuple[SourceRef, ...], ...]:
    # Components are review suggestions only. A name collision alone never joins groups.
    parents = {doc.scan.source: doc.scan.source for doc in documents}
    projects = {doc.scan.source: project_key(doc.scan) for doc in documents}
    independent = {
        doc.scan.source
        for doc in documents
        if doc.supplement_hint or doc.extraction.status != "complete"
    }

    def root(source: SourceRef) -> SourceRef:
        while parents[source] != source:
            parents[source] = parents[parents[source]]
            source = parents[source]
        return source

    def join(a: SourceRef, b: SourceRef) -> None:
        if a in independent or b in independent:
            return
        a, b = sorted((root(a), root(b)))
        if not projects[a] or not projects[b] or projects[a] == projects[b]:
            parents[b] = a
            projects[a] = projects[a] or projects[b]

    for group in groups:
        check_cancel(cancel)
        if group.kind != "same_name_conflict":
            # Group each explicit project independently. Unknowns must not bridge
            # two projects via transitive evidence.
            first: dict[str, SourceRef] = {}
            for member in group.members:
                if member not in independent:
                    join(first.setdefault(projects[member], member), member)
            if "" in first and len(first) == 2:
                join(*first.values())
    for comparison in comparisons:
        check_cancel(cancel)
        if comparison.kind == "near_revision" and not comparison.issues:
            join(comparison.before, comparison.after)
    components: dict[SourceRef, list[SourceRef]] = {}
    for source in parents:
        components.setdefault(root(source), []).append(source)
    return tuple(tuple(members) for members in components.values())


# A stable #187 byte fingerprint is scoped by source and format. Cache never treats
# an absent fingerprint, a failed re-read, or a changed input as reusable bytes.
type _TextKey = tuple[SourceRef, str, str | None]
type _PairKey = tuple[_TextKey, _TextKey, bool]


class ReviewInputChanged(ValueError):
    """Explicit comparison cannot be verified against the report; rescan before decisions."""

    def __init__(self, comparison: Comparison) -> None:
        super().__init__("显式 A/B 的源文件已变化或无法复核；旧人工决定不能校验，请重新扫描")
        self.comparison = comparison


def unstable_comparison(comparison: Comparison | None) -> bool:
    return comparison is not None and any(
        info is not None
        and {"input_changed", "read_failed", "scan_not_verified"}.intersection(info.issues)
        for info in (comparison.before_coverage, comparison.after_coverage)
    )


def _key(record: ScanRecord) -> _TextKey | None:
    if record.status != "ok" or record.sha256 is None:
        return None
    return record.source, record.sha256, record.format


def _weight(text: PreparedText) -> int:
    return max(1, len(text.keys) + sum(len(block.text) // 4 + 1 for block in text.extracted.blocks))


def _rules_binding(
    roots: RootMap, rules: NamingRules | None, scans: list[ScanRecord], issues: list[ScanRecord]
) -> ReviewBinding:
    overrides = rules.manual if rules is not None else {}
    included = {record.source for record in scans}
    return ReviewBinding(
        RULE_VERSION,
        tuple(roots.paths),
        tuple(
            RuleInput(rule.rule_id, rule.target, rule.pattern.pattern, rule.pattern.flags)
            for rule in (rules.rules if rules is not None else ())
        ),
        tuple(
            NamingOverride(source, dict(fields))
            for source, fields in sorted(overrides.items())
            if source in included
        ),
        tuple(InputVersion.from_scan(scan) for scan in scans),
        tuple(InputVersion.from_scan(scan) for scan in issues),
    )


class ReviewSession:
    """In-memory, single-worker session. Re-run with fresh roots to resume after cancellation.

    Each build rescans, and only completed results for matching fingerprints are reused.
    Drop the session to release the caches. No worker, file, or log owns their text.
    """

    def __init__(self) -> None:
        self._texts: OrderedDict[_TextKey, tuple[PreparedText, int]] = OrderedDict()
        self._text_weight = 0
        self._pairs: OrderedDict[_PairKey, Comparison] = OrderedDict()

    def _prepare(
        self,
        roots: RootMap,
        record: ScanRecord,
        cancel: Callable[[], bool] | None,
        evictable: OrderedDict[_TextKey, None],
    ) -> tuple[PreparedText, int, bool]:
        check_cancel(cancel)
        key = _key(record)
        if key is not None and key in self._texts:
            text, size = self._texts[key]
            self._texts.move_to_end(key)
            evictable[key] = None  # This run has now consumed the retained entry.
            return text, size, True
        text = prepare_text(extract_text(roots, record, cancel_check=cancel), cancel)
        size = _weight(text)
        if key is not None and not {"input_changed", "read_failed"}.intersection(
            text.extracted.info.issues
        ):

            def has_room() -> bool:
                return (
                    len(self._texts) < _CACHE_ENTRIES and self._text_weight + size <= _TEXT_BUDGET
                )

            if size <= _TEXT_BUDGET:
                while evictable and not has_room():
                    victim, _ = evictable.popitem(last=False)
                    _, removed = self._texts.pop(victim)
                    self._text_weight -= removed
                if has_room():
                    self._texts[key] = text, size
                    evictable[key] = None
                    self._text_weight += size
        return text, size, False

    def _compare(
        self,
        a: ReviewDocument,
        b: ReviewDocument,
        text_a: PreparedText,
        text_b: PreparedText,
        cancel: Callable[[], bool] | None,
        replay: dict[_PairKey, Comparison],
    ) -> tuple[Comparison, bool]:
        key_a, key_b = _key(a.scan), _key(b.scan)
        project_conflict = different_projects(a.scan, b.scan)
        key = (key_a, key_b, project_conflict) if key_a is not None and key_b is not None else None
        before, after = InputVersion.from_scan(a.scan), InputVersion.from_scan(b.scan)
        cached = replay.pop(key, None) if key is not None and text_a.keys and text_b.keys else None
        if cached is not None and key is not None:
            self._remember_pair(key, cached)
            # Rules/manual fields may change independently of bytes; bind to this run.
            return replace(
                cached,
                fragments=tuple(
                    replace(fragment, before_input=before, after_input=after)
                    for fragment in cached.fragments
                ),
            ), True
        comparison = compare_pair(
            before, after, text_a, text_b, project_conflict=project_conflict, cancel=cancel
        )
        if key is not None and text_a.keys and text_b.keys:
            self._remember_pair(key, comparison)
        return comparison, False

    def _remember_pair(self, key: _PairKey, comparison: Comparison) -> None:
        self._pairs[key] = comparison
        self._pairs.move_to_end(key)
        if len(self._pairs) > 128:
            self._pairs.popitem(last=False)

    def build(
        self,
        roots: RootMap,
        *,
        rules: NamingRules | None = None,
        exclude: Iterable[Path] = (),
        cancel_check: Callable[[], bool] | None = None,
        progress: Callable[[ReviewProgress], None] | None = None,
    ) -> ReviewReport:
        """Scan explicit roots and review extracts. Only the returned report is complete."""
        scans: list[ScanRecord] = []
        scan_issues: list[ScanRecord] = []
        coverage_issues: list[ScanRecord] = []
        tally = ScanTally()
        for index, record in enumerate(
            iter_scan(roots, rules=rules, exclude=exclude, cancel_check=cancel_check), 1
        ):
            # Artifact exclusions need not be identical when re-running with a new output.
            if record.issue is not None and record.issue.code == "excluded":
                continue
            tally.add(record)
            material = _material(record)
            if material is not None:
                scans.append(material)
            if record.status in {"unavailable", "changed"}:
                scan_issues.append(record)
                if material is None:
                    coverage_issues.append(record)
            if progress is not None:
                progress(ReviewProgress("scan", index, None))
        scans.sort(key=lambda record: record.source)
        binding = _rules_binding(roots, rules, scans, coverage_issues)
        documents: dict[SourceRef, ReviewDocument] = {}
        prepared: dict[SourceRef, PreparedText] = {}
        # Protect old entries still needed by this run from misses earlier in the
        # same scan order. Admit into remaining space or evict already used entries.
        needed = {_key(record) for record in scans}
        evictable: OrderedDict[_TextKey, None] = OrderedDict(
            (key, None) for key in self._texts if key not in needed
        )
        text_hits = pair_hits = used_weight = deferred = omitted = 0
        for index, record in enumerate(scans, 1):
            text, weight, hit = self._prepare(roots, record, cancel_check, evictable)
            text_hits += hit
            if text.keys and used_weight + weight > _TEXT_BUDGET:
                info = replace(
                    text.extracted.info,
                    status="not_extracted",
                    issues=(*text.extracted.info.issues, "batch_text_budget"),
                    blocks=0,
                )
                text = PreparedText(ExtractedText(info, ()), (), (), ())
                deferred += 1
            elif text.keys:
                used_weight += weight
            else:
                # No vocabulary or offsets are needed for empty/unparsed participants.
                text = PreparedText(ExtractedText(text.extracted.info, ()), (), (), ())
            prepared[record.source] = text
            supplement_hint = bool(
                _SUPPLEMENT.search(PurePosixPath(record.source.relative_path).stem)
            )
            documents[record.source] = ReviewDocument(record, text.extracted.info, supplement_hint)
            if progress is not None:
                progress(ReviewProgress("extract", index, len(scans)))
        candidates = block_candidates(
            {record.source: record for record in scans}, prepared, cancel_check
        )
        comparisons: list[Comparison] = []
        remaining = _MAX_REPORT_FRAGMENTS
        # Keep at most one prior bounded comparison window during this pass.
        replay = dict(self._pairs)
        for index, (a, b) in enumerate(candidates.pairs, 1):
            check_cancel(cancel_check)
            comparison, hit = self._compare(
                documents[a], documents[b], prepared[a], prepared[b], cancel_check, replay
            )
            pair_hits += hit
            if len(comparison.fragments) > remaining:
                omitted += len(comparison.fragments) - remaining
                comparison = replace(
                    comparison,
                    issues=(*comparison.issues, "report_fragment_limit"),
                    fragments=comparison.fragments[:remaining],
                )
            remaining -= len(comparison.fragments)
            comparisons.append(comparison)
            if progress is not None:
                progress(ReviewProgress("compare", index, len(candidates.pairs)))
        check_cancel(cancel_check)
        suggested = _suggestions(
            list(documents.values()), candidates.groups, comparisons, cancel_check
        )
        return ReviewReport(
            binding,
            tally.summary(),
            tuple(scan_issues),
            tuple(documents.values()),
            candidates.groups,
            tuple(comparisons),
            suggested,
            ReviewStats(
                len(candidates.pairs),
                candidates.common_keys_skipped,
                candidates.pair_limit_reached,
                text_hits,
                pair_hits,
                deferred,
                omitted,
            ),
        )

    def compare_sources(
        self,
        roots: RootMap,
        report: ReviewReport,
        before: SourceRef,
        after: SourceRef,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> Comparison:
        """Explicit A/B with fresh bytes. Raise ReviewInputChanged on a failed re-read."""
        if before == after:
            raise ValueError("请选择两个不同来源")
        docs = {doc.scan.source: doc for doc in report.documents}
        if before not in docs or after not in docs or tuple(roots.paths) != report.binding.root_ids:
            raise ValueError("来源或根不在该报告中")
        a, b = docs[before], docs[after]
        # Re-reading against report versions prevents stale evidence when using an
        # older report. This operation does not trust its extraction cache.
        left, right = (
            prepare_text(
                extract_text(roots, doc.scan, cancel_check=cancel_check, verify_unparsed=True),
                cancel_check,
            )
            for doc in (a, b)
        )
        comparison = compare_pair(
            InputVersion.from_scan(a.scan),
            InputVersion.from_scan(b.scan),
            left,
            right,
            project_conflict=different_projects(a.scan, b.scan),
            cancel=cancel_check,
        )
        if unstable_comparison(comparison):
            raise ReviewInputChanged(comparison)
        return comparison
