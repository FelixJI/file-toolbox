"""Local candidate blocking and source-located token differences."""

import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from difflib import SequenceMatcher
from heapq import nlargest, nsmallest
from itertools import combinations
from pathlib import PurePosixPath
from typing import Literal

from .extraction import ExtractedText, ExtractionInfo
from .models import NamedField, ScanRecord, SourceRef
from .scanner import check_cancel

RULE_VERSION = "document-review/1"
MAX_TOKENS = 35_000
_POSTING_LIMIT = 12
_PAIR_DEGREE = 10
_MAX_DIFF_WORK = 1_000_000
_ANCHOR_SIZE = 16
_ANCHOR_SHIFTS = 64
_MAX_ANCHORS = 32
_MAX_FRAGMENTS = 40
_EXCERPT = 280
_CONTEXT = 100
_HAN = r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]"
_TOKEN = re.compile(rf"\d+(?:[.,]\d+)*|{_HAN}|(?:(?!{_HAN})[^\W\d])+|[^\s]")
_NEGATION = re.compile(
    r"不允许|不得|不能|不应|禁止|无需|无须|未|不|无|非|\b(?:not|no|never|without|neither|nor|cannot)\b|n['’]t",
    re.I,
)
_HIGHLIGHTS = {
    "number": re.compile(r"[+-]?\d+(?:[.,]\d+)*"),
    "money": re.compile(r"[¥￥$€£]|人民币|美元|欧元|万元|元|\b(?:CNY|RMB|USD|EUR|GBP)\b", re.I),
    "duration": re.compile(
        r"工作日|自然日|小时|分钟|秒|天|周|月|年|期限|截止|(?:\b|(?<=\d))(?:hours?|minutes?|days?|weeks?|months?|years?|[hds])\b",
        re.I,
    ),
    "ratio": re.compile(r"[%％‰]|比例|百分点|\bpercent\b", re.I),
    "unit": re.compile(
        r"千克|公斤|毫升|公里|毫米|厘米|平方米|立方米|吨|米|℃|°C|(?:\b|(?<=\d))(?:kg|mg|km|mm|cm|m[²³23]?|kW|kWh|MPa|bar|kV|mL|L|t|g|V)\b",
        re.I,
    ),
    "negation": _NEGATION,
}


@dataclass(frozen=True)
class InputVersion:
    source: SourceRef
    sha256: str | None
    format: str | None
    status: str
    fields: Mapping[str, NamedField]

    @classmethod
    def from_scan(cls, record: ScanRecord) -> "InputVersion":
        return cls(record.source, record.sha256, record.format, record.status, dict(record.fields))


@dataclass(frozen=True)
class _TokenAt:
    block: int
    start: int
    end: int


@dataclass(frozen=True)
class PreparedText:
    extracted: ExtractedText
    keys: tuple[str, ...] = field(repr=False)
    offsets: tuple[_TokenAt, ...] = field(repr=False)
    features: tuple[tuple[str, ...], ...] = field(repr=False)


def prepare_text(text: ExtractedText, cancel: Callable[[], bool] | None) -> PreparedText:
    keys: list[str] = []
    offsets: list[_TokenAt] = []
    words: list[str] = []
    overflow = False
    for index, block in enumerate(text.blocks):
        check_cancel(cancel)
        if block.boundary:
            keys.append("\x00" + block.boundary)  # Cannot collide with a raw token.
            offsets.append(_TokenAt(index, 0, 0))
        for match in _TOKEN.finditer(block.text):
            if len(keys) >= MAX_TOKENS:
                overflow = True
                break
            token = unicodedata.normalize("NFC", match[0])
            keys.append(token)
            offsets.append(_TokenAt(index, *match.span()))
            if token[0].isalnum():
                words.append(token.casefold())
        if overflow or len(keys) > MAX_TOKENS:
            text = replace(
                text,
                info=replace(
                    text.info,
                    status="partial",
                    issues=(*text.info.issues, "token_limit"),
                    limited_locations=(*text.info.limited_locations, block.location),
                ),
            )
            break
    if not any(key[0] != "\x00" for key in keys):
        return PreparedText(text, (), (), ())
    features: set[tuple[str, ...]] = set()
    if len(words) <= 12:
        features.update((word,) for word in words if word[0].isalpha())
    # Content-ranked, not position-sampled: an insertion only alters adjacent
    # shingles. Retain a bounded deterministic sample without adding a digest.
    shingles = {tuple(words[i : i + 3]) for i in range(len(words) - 2)}
    features.update(nsmallest(24, shingles))
    features.update(nlargest(24, shingles))
    return PreparedText(text, tuple(keys), tuple(offsets), tuple(sorted(features)))


_FIELDS = {
    "number": (
        "document_id",
        "document_number",
        "file_number",
        "number",
        "编号",
        "文件编号",
        "文档编号",
    ),
    "project": ("project", "项目", "项目名称"),
    "title": ("title", "标题", "文件标题", "文件名称"),
}


def _field(record: ScanRecord, name: str) -> str:
    for key in _FIELDS[name]:
        if value := record.fields.get(key):
            normalized = " ".join(value.selected.value.casefold().split())
            if normalized:
                return normalized
    return ""


GroupKind = Literal["byte_identical", "normalized_text_identical", "same_name_conflict"]


@dataclass(frozen=True)
class EvidenceGroup:
    kind: GroupKind
    members: tuple[SourceRef, ...]


def _groups(kind: GroupKind, postings: Iterable[list[SourceRef]]) -> list[EvidenceGroup]:
    return [EvidenceGroup(kind, tuple(items)) for items in postings if len(items) > 1]


@dataclass(frozen=True)
class Candidates:
    groups: tuple[EvidenceGroup, ...]
    pairs: tuple[tuple[SourceRef, SourceRef], ...]
    common_keys_skipped: int
    pair_limit_reached: bool


def number_and_title(record: ScanRecord) -> tuple[str, str]:
    """候选检索和续审共用的编号、标题；无标题时沿用文件干名。"""
    title = _field(record, "title") or PurePosixPath(record.source.relative_path).stem.casefold()
    return _field(record, "number"), title


def block_candidates(
    records: Mapping[SourceRef, ScanRecord],
    texts: Mapping[SourceRef, PreparedText],
    cancel: Callable[[], bool] | None,
) -> Candidates:
    bytes_by: dict[str, list[SourceRef]] = defaultdict(list)
    exact_by: dict[tuple[str, ...], list[SourceRef]] = defaultdict(list)
    names_by: dict[str, list[SourceRef]] = defaultdict(list)
    index: dict[tuple[str, ...], list[SourceRef]] = defaultdict(list)
    projects: dict[SourceRef, str] = {}
    equivalent: dict[SourceRef, SourceRef] = {}
    for ref, record in sorted(records.items()):
        check_cancel(cancel)
        if record.sha256 is not None:
            bytes_by[record.sha256].append(ref)
        name = PurePosixPath(ref.relative_path)
        projects[ref] = project = _field(record, "project")
        number, title = number_and_title(record)
        names_by[name.name.casefold()].append(ref)
        text = texts[ref]
        if not text.keys:
            continue
        if text.extracted.info.status == "complete":
            hits = exact_by[text.keys]
            hits.append(ref)
            equivalent[ref] = hits[0]
        if number:
            index[("0-number_project", number, project)].append(ref)
            if project:
                index[("1-number", number)].append(ref)
        if project:
            index[("2-project_title", project, title)].append(ref)
        index[("3-title", title)].append(ref)
        for feature in text.features:
            index[("4-text", *feature)].append(ref)

    conflicts: list[EvidenceGroup] = []
    for refs in names_by.values():
        check_cancel(cancel)
        if len(refs) < 2:
            continue
        digests = {records[ref].sha256 for ref in refs}
        shared_text = equivalent.get(refs[0])
        if (None not in digests and len(digests) == 1) or (
            shared_text is not None and all(equivalent.get(ref) == shared_text for ref in refs)
        ):
            continue
        conflicts.append(EvidenceGroup("same_name_conflict", tuple(refs)))
        index[("2-name_conflict", PurePosixPath(refs[0].relative_path).name.casefold())] = [
            ref for ref in refs if texts[ref].keys
        ]

    common = 0
    limited = False
    counts: dict[SourceRef, int] = defaultdict(int)
    pairs: set[tuple[SourceRef, SourceRef]] = set()
    for key, refs in sorted(index.items()):
        check_cancel(cancel)
        if len(refs) > _POSTING_LIMIT:
            common += 1
            continue
        for a, b in combinations(refs, 2):
            if (
                (a, b) in pairs
                or (records[a].sha256 is not None and records[a].sha256 == records[b].sha256)
                or equivalent.get(a, a) == equivalent.get(b, b)
            ):
                continue
            if (
                projects[a]
                and projects[b]
                and projects[a] != projects[b]
                and key[0] != "2-name_conflict"
            ):
                continue
            if counts[a] >= _PAIR_DEGREE or counts[b] >= _PAIR_DEGREE:
                limited = True
                continue
            pairs.add((a, b))
            counts[a] += 1
            counts[b] += 1
    return Candidates(
        (
            *_groups("byte_identical", bytes_by.values()),
            *_groups("normalized_text_identical", exact_by.values()),
            *conflicts,
        ),
        tuple(sorted(pairs)),
        common,
        limited,
    )


@dataclass(frozen=True)
class Position:
    location: str
    offset: int  # Zero-based Unicode code point offset in the extracted block.


@dataclass(frozen=True)
class Highlight:
    category: str
    text: str = field(repr=False)
    start: int
    end: int


@dataclass(frozen=True)
class OriginalSlice:
    start: Position | None
    end: Position | None
    context_before: str = field(repr=False)
    text: str = field(repr=False)
    context_after: str = field(repr=False)
    highlights: tuple[Highlight, ...] = field(repr=False)
    boundaries: tuple[str, ...]
    excerpt_truncated: bool


def _context(text: PreparedText, at: _TokenAt, *, preceding: bool) -> str:
    blocks = text.extracted.blocks
    if preceding:
        value = blocks[at.block].text[max(0, at.start - _CONTEXT) : at.start]
        if len(value) < _CONTEXT and at.block:
            value = blocks[at.block - 1].text[-_CONTEXT:] + "\n" + value
        return value[-_CONTEXT:]
    value = blocks[at.block].text[at.end : at.end + _CONTEXT]
    if len(value) < _CONTEXT and at.block + 1 < len(blocks):
        value += "\n" + blocks[at.block + 1].text[:_CONTEXT]
    return value[:_CONTEXT]


def _slice(text: PreparedText, start: int, end: int) -> OriginalSlice:
    offsets = text.offsets
    if not offsets:
        return OriginalSlice(None, None, "", "", "", (), (), False)
    if start == end:
        anchor = offsets[start] if start < len(offsets) else offsets[-1]
        position = anchor.start if start < len(offsets) else anchor.end
        left = right = _TokenAt(anchor.block, position, position)
    else:
        left, right = offsets[start], offsets[end - 1]
    blocks = text.extracted.blocks
    locations = (
        Position(blocks[left.block].location, left.start),
        Position(blocks[right.block].location, right.end),
    )
    chunks: list[str] = []
    boundaries: list[str] = []
    remaining = _EXCERPT + 1
    for index in range(left.block, right.block + 1):
        block = blocks[index]
        if block.boundary and start != end:
            boundaries.append(f"{block.location}/{block.boundary}")
        if remaining <= 0:
            break
        begin = left.start if index == left.block else 0
        finish = right.end if index == right.block else len(block.text)
        piece = block.text[begin : min(finish, begin + remaining)]
        chunks.append(piece)
        remaining -= len(piece) + 1
    raw = "\n".join(chunks)
    truncated = len(raw) > _EXCERPT or len(chunks) < right.block - left.block + 1
    raw = raw[:_EXCERPT]
    before = _context(text, left, preceding=True)
    after = _context(text, right, preceding=False)
    # Match against original context so a numeric change can be flagged as monetary
    # or temporal even when its unit itself was unchanged. Offsets are in snippet.
    head = before + raw
    # An omitted region is not contiguous with the end context. Do not
    # accidentally highlight a number made of digits from both sides of it.
    excerpts = ((0, head), (len(head), after)) if truncated else ((0, head + after),)
    highlights = tuple(
        Highlight(category, match[0], offset + match.start(), offset + match.end())
        for category, pattern in _HIGHLIGHTS.items()
        for offset, excerpt in excerpts
        for match in pattern.finditer(excerpt)
    )
    return OriginalSlice(*locations, before, raw, after, highlights, tuple(boundaries), truncated)


@dataclass(frozen=True)
class DifferenceFragment:
    fragment_id: str
    rule_version: str
    before_input: InputVersion
    after_input: InputVersion
    before_coverage: ExtractionInfo
    after_coverage: ExtractionInfo
    before: OriginalSlice = field(repr=False)
    after: OriginalSlice = field(repr=False)
    method: Literal["token_diff", "bounded_region"]


ComparisonKind = Literal[
    "byte_identical",
    "normalized_text_identical",
    "near_revision",
    "same_name_conflict",
    "candidate_only",
]


@dataclass(frozen=True)
class Comparison:
    kind: ComparisonKind
    before: SourceRef
    after: SourceRef
    similarity: float | None
    issues: tuple[str, ...]
    fragments: tuple[DifferenceFragment, ...] = field(repr=False)
    before_coverage: ExtractionInfo | None = None
    after_coverage: ExtractionInfo | None = None


type _Method = Literal["token_diff", "bounded_region"]
type _Region = tuple[int, int, int, int]


def _anchor(a: tuple[str, ...], b: tuple[str, ...], region: _Region) -> tuple[int, int] | None:
    i, j, k, end = region
    usable_a, usable_b = j - i - _ANCHOR_SIZE, end - k - _ANCHOR_SIZE
    if min(usable_a, usable_b) < 0:
        return None
    # Probe center then shoulders, preferring proportional/left/right alignment.
    # A small insertion or deletion before a long common region can shift it.
    for part in (2, 1, 3):
        x = usable_a * part // 4
        signature = a[i + x : i + x + _ANCHOR_SIZE]
        probes = (usable_b * part // 4, x, x + usable_b - usable_a)
        for delta in range(_ANCHOR_SHIFTS + 1):
            for expected in probes:
                for y in (expected + delta, expected - delta) if delta else (expected,):
                    if 0 <= y <= usable_b and b[k + y : k + y + _ANCHOR_SIZE] == signature:
                        return i + x, k + y
    if usable_a != usable_b:
        return None
    # Fixed probes can all land on regularly spaced substitutions. Scan aligned
    # tokens once and use the exact equal island nearest the middle. This is
    # linear in the region and the caller caps the number of splits.
    best: int | None = None
    distance = usable_a + 1
    run = 0
    for x in range(j - i):
        run = run + 1 if a[i + x] == b[k + x] else 0
        if run >= _ANCHOR_SIZE:
            start = x - _ANCHOR_SIZE + 1
            gap = abs(2 * start - usable_a)
            if gap < distance:
                best, distance = start, gap
    return (i + best, k + best) if best is not None else None


def _diff_regions(
    a: tuple[str, ...], b: tuple[str, ...], cancel: Callable[[], bool] | None
) -> tuple[list[tuple[_Region, _Method]], int, bool]:
    pending = [(0, len(a), 0, len(b))]
    changes: list[tuple[_Region, _Method]] = []
    matched = anchors = 0
    work = _MAX_DIFF_WORK
    bounded = False
    while pending:
        check_cancel(cancel)
        i, j, k, end = pending.pop()
        while i < j and k < end and a[i] == b[k]:
            i, k, matched = i + 1, k + 1, matched + 1
        while i < j and k < end and a[j - 1] == b[end - 1]:
            j, end, matched = j - 1, end - 1, matched + 1
        if i == j or k == end:
            if i != j or k != end:
                changes.append(((i, j, k, end), "token_diff"))
            continue
        cost = (j - i) * (end - k)
        if cost <= work:
            work -= cost
            matcher = SequenceMatcher(None, a[i:j], b[k:end], autojunk=False)
            for tag, start_a, stop_a, start_b, stop_b in matcher.get_opcodes():
                if tag == "equal":
                    matched += stop_a - start_a
                else:
                    changes.append(
                        ((i + start_a, i + stop_a, k + start_b, k + stop_b), "token_diff")
                    )
        elif anchors < _MAX_ANCHORS and (anchor := _anchor(a, b, (i, j, k, end))) is not None:
            x, y = anchor
            anchors += 1
            matched += _ANCHOR_SIZE
            pending.extend(((x + _ANCHOR_SIZE, j, y + _ANCHOR_SIZE, end), (i, x, k, y)))
        else:
            bounded = True
            changes.append(((i, j, k, end), "bounded_region"))
    return changes, matched, bounded


def compare_pair(
    before: InputVersion,
    after: InputVersion,
    a: PreparedText,
    b: PreparedText,
    *,
    project_conflict: bool = False,
    cancel: Callable[[], bool] | None = None,
) -> Comparison:
    """A → B is caller/deterministic scan order, never an inferred revision order."""
    check_cancel(cancel)
    issues: list[str] = []
    if project_conflict:
        issues.append("different_projects")
    if a.extracted.info.status != "complete" or b.extracted.info.status != "complete":
        issues.append("extraction_not_complete")
    if (
        any(any(key.startswith("\x00") for key in item.keys) for item in (a, b))
        and before.format != after.format
    ):
        issues.append("table_structure_not_comparable_across_formats")
    same_name = (
        PurePosixPath(before.source.relative_path).name.casefold()
        == PurePosixPath(after.source.relative_path).name.casefold()
    )
    kind: ComparisonKind = "same_name_conflict" if same_name else "candidate_only"
    coverage = a.extracted.info, b.extracted.info
    if before.sha256 is not None and before.sha256 == after.sha256:
        kind = "byte_identical"
    elif a.keys and a.keys == b.keys and all(info.status == "complete" for info in coverage):
        kind = "normalized_text_identical"
    if not a.keys or not b.keys:
        return Comparison(
            kind, before.source, after.source, None, (*issues, "missing_text"), (), *coverage
        )

    changes, matched, bounded = _diff_regions(a.keys, b.keys, cancel)
    if bounded:
        issues.append("diff_work_limit")
    score = round(2 * matched / (len(a.keys) + len(b.keys)), 4)
    if (
        kind not in {"byte_identical", "normalized_text_identical"}
        and not project_conflict
        and score >= 0.60
        and changes
    ):
        kind = "near_revision"
    if len(changes) > _MAX_FRAGMENTS:
        issues.append("fragment_limit")
        head = _MAX_FRAGMENTS // 2
        changes = changes[:head] + changes[-(_MAX_FRAGMENTS - head) :]
    fragments: list[DifferenceFragment] = []
    for (i, j, k, end), method in changes:
        check_cancel(cancel)
        slice_a, slice_b = _slice(a, i, j), _slice(b, k, end)
        if (
            slice_a.excerpt_truncated or slice_b.excerpt_truncated
        ) and "excerpt_limit" not in issues:
            issues.append("excerpt_limit")
        # Structured, deterministic ID, not another hash. Scoped to the directed
        # input versions, parser/rule versions and normalized token coordinates.
        identity = [
            RULE_VERSION,
            asdict(before.source),
            before.sha256,
            a.extracted.info.extractor,
            asdict(after.source),
            after.sha256,
            b.extracted.info.extractor,
            i,
            j,
            k,
            end,
        ]
        fragments.append(
            DifferenceFragment(
                json.dumps(identity, ensure_ascii=True, separators=(",", ":")),
                RULE_VERSION,
                before,
                after,
                a.extracted.info,
                b.extracted.info,
                slice_a,
                slice_b,
                method,
            )
        )
    return Comparison(
        kind, before.source, after.source, score, tuple(issues), tuple(fragments), *coverage
    )


def project_key(record: ScanRecord) -> str:
    return _field(record, "project")


def different_projects(a: ScanRecord, b: ScanRecord) -> bool:
    left, right = project_key(a), project_key(b)
    return bool(left and right and left != right)
