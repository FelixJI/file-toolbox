"""只读扫描、命名元数据与显式清单导出。"""

from .comparison import RULE_VERSION, Comparison, DifferenceFragment, EvidenceGroup, InputVersion
from .decisions import (
    DecisionGroup,
    ManualReview,
    ReviewDecisions,
    draft_decisions,
    load_decisions,
    validate_decisions,
    write_decisions,
    write_review,
)
from .extraction import ExtractedText, ExtractionInfo, extract_text
from .manifest import SCHEMA_VERSION, write_manifest
from .models import (
    FieldCandidate,
    NamedField,
    RootMap,
    ScanIssue,
    ScanRecord,
    ScanSummary,
    ScanTally,
    SourceRef,
    group_by_content,
)
from .review import (
    ReviewBinding,
    ReviewDocument,
    ReviewInputChanged,
    ReviewProgress,
    ReviewReport,
    ReviewSession,
)
from .rules import NamingRule, NamingRules, load_rules
from .scanner import DOCUMENT_SUFFIXES, ScanCancelled, iter_scan

__all__ = [
    "DOCUMENT_SUFFIXES",
    "RULE_VERSION",
    "SCHEMA_VERSION",
    "Comparison",
    "DecisionGroup",
    "DifferenceFragment",
    "EvidenceGroup",
    "ExtractedText",
    "ExtractionInfo",
    "InputVersion",
    "ManualReview",
    "ReviewBinding",
    "ReviewDecisions",
    "ReviewDocument",
    "ReviewInputChanged",
    "ReviewProgress",
    "ReviewReport",
    "ReviewSession",
    "FieldCandidate",
    "NamedField",
    "NamingRule",
    "NamingRules",
    "RootMap",
    "ScanCancelled",
    "ScanIssue",
    "ScanRecord",
    "ScanSummary",
    "ScanTally",
    "SourceRef",
    "draft_decisions",
    "extract_text",
    "group_by_content",
    "iter_scan",
    "load_decisions",
    "load_rules",
    "validate_decisions",
    "write_decisions",
    "write_manifest",
    "write_review",
]
