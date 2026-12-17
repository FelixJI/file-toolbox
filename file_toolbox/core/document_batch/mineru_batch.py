"""#195 MinerU 批次接入：对显式选中的扫描记录逐份预览，确认后按 #194 批次上传解析。

- 只有扫描核验通过（状态 ok、有指纹与大小）的 PDF 才能进入计划；其余逐项说明排除原因。
- 预览按配置、大小与指纹重建后必须一致才发送；发送前按 #187 ``read_scan_bytes`` 重新读取并核验
  指纹（文件已变则不上传），大小上限同预览。
- 原件不自动重试（``retries=0``）、串行发送（``workers=1``）；每份的结果与失败原因独立保留。
- 结果只是派生内容：带页码、提取器与版本，不覆盖本地提取与人工决定，也不会自动交给 TEI。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from file_toolbox.core.document_ai import (
    BatchLimits,
    BatchRequest,
    DocumentAIError,
    NotAuthorized,
    NotEnabled,
    RequestCancelled,
    Status,
    run_batch,
)
from file_toolbox.core.document_ai.client import Cancel
from file_toolbox.core.document_ai.mineru import (
    MINERU_PROTOCOL,
    MinerUConfig,
    ParsedDocument,
    ParsePreview,
    _request_parse,
    prepare_parse_preview,
)

from .extraction import ExtractedText, ExtractionInfo, TextBlock
from .models import RootMap, ScanRecord, SourceRef
from .relations import pair_guard
from .review import ReviewReport
from .scanner import ScanCancelled, ScanInputChanged, read_scan_bytes

_BLOCKING_ISSUES = frozenset({"input_changed", "read_failed", "scan_not_verified"})


class LocalReadFailed(DocumentAIError):
    """本地读取原件失败（不可读、被占用、权限等 OSError）；归为固定分类，不透出异常链。"""

    code = "local_read_failed"
    default_message = "本地读取原件失败（文件不可读或被占用），未上传"


def label(source: SourceRef) -> str:
    """本地显示名：根 ID + 相对路径（不同根下的同名文件可区分）；只显示，不发送。"""
    return f"{source.root_id}:{source.relative_path}"


def error_text(code: str) -> str:
    """批次结果里的固定错误代码 → 中文说明（与 #191 分类一致）。"""
    if code == "local_read_failed":
        return "本地读取原件失败（文件不可读或被占用）；未上传"
    if code == "unauthorized":
        return "授权已失效、文件在扫描后已变化或超出预览大小；未上传"
    if code == "invalid_response":
        return "响应不符合契约（JSON 结构、content_list、页码或表格 HTML 有误）"
    if code == "disabled":
        return "MinerU 未启用"
    if code == "cancelled":
        return "已取消"
    if code == "timeout":
        return "请求超时"
    if code == "auth_failed":
        return "服务拒绝访问（401/403）"
    if code == "unavailable":
        return "服务不可用、重定向或连接失败"
    if code == "stale":
        return "文件在扫描后已被修改或替换；未上传"
    if code == "budget":
        return "请求预算已用完"
    return f"失败（{code}）"


@dataclass(frozen=True)
class ParseItem:
    source: SourceRef
    record: ScanRecord
    preview: ParsePreview

    @property
    def name(self) -> str:
        return label(self.source)


@dataclass(frozen=True)
class ParsePlan:
    config: MinerUConfig
    roots: RootMap
    items: tuple[ParseItem, ...]
    excluded: tuple[tuple[SourceRef, str], ...] = ()

    def describe(self) -> list[str]:
        lines = [f"目标：{self.config.endpoint}/file_parse（协议 {MINERU_PROTOCOL}）"]
        if self.items:
            lines.append(self.items[0].preview.transport_description())
        lines.append("将上传以下完整 PDF（含文件内的元数据，每份一次请求，不重试）：")
        for item in self.items:
            lines.append(
                f"  · {item.name}：{item.preview.size:,} 字节，指纹 {item.preview.sha256[:16]}…"
            )
        lines.extend(f"  · 排除 {label(s)}：{why}" for s, why in self.excluded)
        if self.items:
            lines.append("发送前逐份核对扫描指纹，已变化的文件不上传。")
            lines.extend(self.items[0].preview.form_description())
        return lines


def plan_mineru(
    config: MinerUConfig, roots: RootMap, report: ReviewReport, selection: Sequence[SourceRef]
) -> ParsePlan:
    """未启用时不构造；只接受扫描核验通过的 PDF；重复选择只保留一份。"""
    if not config.enabled:
        raise NotEnabled() from None
    docs = {doc.scan.source: doc for doc in report.documents}
    items: list[ParseItem] = []
    excluded: list[tuple[SourceRef, str]] = []
    seen: set[SourceRef] = set()
    for source in selection:
        if source in seen:
            continue
        seen.add(source)
        doc = docs.get(source)
        if doc is None:
            excluded.append((source, "不在当前扫描结果中"))
            continue
        record = doc.scan
        if record.format != "pdf":
            excluded.append((source, "仅支持 PDF"))
            continue
        if record.status != "ok" or record.sha256 is None or record.size is None:
            excluded.append((source, "扫描未核验（状态、指纹或大小缺失）"))
            continue
        if _BLOCKING_ISSUES & set(doc.extraction.issues):
            excluded.append(
                (
                    source,
                    "扫描时读取有问题："
                    + "、".join(sorted(_BLOCKING_ISSUES & set(doc.extraction.issues))),
                )
            )
            continue
        if record.size == 0:
            excluded.append((source, "空文件，不能上传"))
            continue
        if record.size > config.max_upload_bytes:
            excluded.append((source, f"超过上传大小上限（{config.max_upload_bytes:,} 字节）"))
            continue
        items.append(
            ParseItem(source, record, prepare_parse_preview(config, record.size, record.sha256))
        )
    return ParsePlan(config, roots, tuple(items), tuple(excluded))


def input_guard(roots: RootMap, record: ScanRecord) -> Callable[[], str | None]:
    """单份文件的状态快照检查（普通文件、大小、修改时间），只 lstat；与关系比较同一口径。"""
    return pair_guard(roots, {record.source: record}, record.source, record.source)


@dataclass(frozen=True)
class ParseOutcome:
    source: SourceRef
    status: Status
    attempts: int = 0
    error: str = ""
    document: ParsedDocument | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return self.document is not None

    @property
    def error_text(self) -> str:
        return error_text(self.error) if self.error else ""


@dataclass(frozen=True)
class ParseResult:
    outcomes: tuple[ParseOutcome, ...]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for outcome in self.outcomes:
            out[outcome.status] = out.get(outcome.status, 0) + 1
        return out


def run_mineru(
    plan: ParsePlan,
    *,
    cancel: Cancel | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> ParseResult:
    """串行上传计划中的每份原件；任何一份失败不影响其余，失败原因逐项保留。"""
    roots, config = plan.roots, plan.config

    def make(item: ParseItem) -> BatchRequest[ParsedDocument]:
        guard = input_guard(roots, item.record)

        def send(request_cancel: Cancel) -> ParsedDocument:
            try:
                data = read_scan_bytes(
                    roots,
                    item.record,
                    max_bytes=config.max_upload_bytes,
                    cancel_check=request_cancel,
                )
            except ScanInputChanged:
                raise NotAuthorized("文件在扫描后已变化，未上传") from None
            except ScanCancelled:
                raise RequestCancelled() from None
            except ValueError:
                raise NotAuthorized("原件超过预览时的大小上限，未上传") from None
            except OSError:
                raise LocalReadFailed() from None
            return _request_parse(config, item.preview, bytes(data), cancel=request_cancel)

        key = (
            "mineru/parse",
            item.source.root_id,
            item.source.relative_path,
            item.preview.sha256,
            item.preview.url,
        )
        return BatchRequest(key, send, lambda: guard() is None)

    requests = [make(item) for item in plan.items]
    if not requests:  # 限额为空：不构造预算为 0 的批次
        return ParseResult(())
    results = run_batch(
        requests,
        BatchLimits(workers=1, max_requests=len(requests), retries=0),
        cancel=cancel or (lambda: False),
        progress=progress,
    )
    outcomes = tuple(
        ParseOutcome(item.source, result.status, result.attempts, result.error, result.value)
        for item, result in zip(plan.items, results, strict=True)
    )
    return ParseResult(outcomes)


def _status(document: ParsedDocument) -> Literal["complete", "partial", "empty"]:
    """截断、跳过元素或后端不匹配 → partial（比较器因此不会判同版）；没有文字 → empty。"""
    if not document.blocks:
        return "empty"
    limited = any(
        issue.startswith(("truncated", "skipped_elements", "backend_mismatch"))
        for issue in document.issues
    )
    return "partial" if limited else "complete"


def derived_text(outcome: ParseOutcome) -> ExtractedText | None:
    """派生内容转成与本地提取相同的块结构，仅供只读展示/基准对比；不写回报告或决定。"""
    document = outcome.document
    if document is None:
        return None
    info = ExtractionInfo(
        document.extractor,
        "mineru_content_list_text_and_tables",
        _status(document),
        document.issues,
        len(document.blocks),
    )
    return ExtractedText(
        info, tuple(TextBlock(block.location, block.text) for block in document.blocks)
    )


__all__ = [
    "ParseItem",
    "ParseOutcome",
    "ParsePlan",
    "ParseResult",
    "derived_text",
    "error_text",
    "input_guard",
    "label",
    "plan_mineru",
    "run_mineru",
]
