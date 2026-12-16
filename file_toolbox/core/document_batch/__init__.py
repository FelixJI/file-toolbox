"""只读扫描、命名元数据与显式清单导出。"""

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
from .rules import NamingRule, NamingRules, load_rules
from .scanner import DOCUMENT_SUFFIXES, ScanCancelled, iter_scan

__all__ = [
    "DOCUMENT_SUFFIXES",
    "SCHEMA_VERSION",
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
    "group_by_content",
    "iter_scan",
    "load_rules",
    "write_manifest",
]
