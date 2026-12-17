"""TEI 1.10.0 自托管文本嵌入适配器（#195）：默认关闭、单独授权、有界局部分组请求。

协议按固定版本源码 ``v1.10.0`` 的 ``router/src/http/server.rs`` 与 ``types.rs``：
``POST /embed``，正文 ``{"inputs": ["...", ...], "truncate": false}``，返回二维浮点数组
（与 ``inputs`` 等长、各行同维、全部有限、范数非零）。只发送调用方显式选定的标题、摘要或
片段文本；不发送文件名、路径。向量仅用于本地补充疑似关联候选，不能直接判重，也不落盘。
传输、固定错误、端点规范化与 #191 共用；分组按 #194 ``run_batch`` 串行发送，不重试。
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from .batch import BatchLimits, BatchRequest, run_batch
from .client import _USER_AGENT, _check_status
from .config import validate_endpoint
from .errors import (
    AuthenticationFailed,
    DocumentAIError,
    InvalidResponse,
    NotAuthorized,
    NotEnabled,
    RequestCancelled,
    RequestTimeout,
    ServiceUnavailable,
)
from .scope import _check_id, _check_text

EMBED_PATH = "/embed"
MAX_INPUTS_PER_REQUEST = 16
MAX_REQUEST_CHARS = 8_000
MAX_TEXT_CHARS = 2_000
MAX_DIMENSION = 16_384
MAX_GROUPS_PER_PREVIEW = 32  # 单次预览最多 32 次串行请求（超出即拒绝，不静默截断）
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_TIMEOUT_RANGE = (1.0, 600.0)

Cancel = Callable[[], bool]


@dataclass(frozen=True)
class TeiConfig:
    """仅本次界面会话有效的配置：不写入设置、不提供内置地址。"""

    enabled: bool = False
    endpoint: str = ""
    timeout_seconds: float = 60.0
    allow_plain_http: bool = False

    def __post_init__(self) -> None:
        for name in ("enabled", "allow_plain_http"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} 须为布尔值")
        if not isinstance(self.endpoint, str):
            raise ValueError("服务地址须为字符串")
        if self.endpoint:
            object.__setattr__(self, "endpoint", validate_endpoint(self.endpoint))
        if self.enabled and not self.endpoint:
            raise ValueError("启用 TEI 须配置自托管服务地址")
        if (
            self.endpoint
            and self.enabled
            and self.endpoint.startswith("http://")
            and not self.allow_plain_http
        ):
            raise ValueError("明文 HTTP 会暴露文档片段；须显式允许明文 HTTP")
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(
            self.timeout_seconds, bool
        ):
            raise ValueError("timeout_seconds 须为数字")
        if not _TIMEOUT_RANGE[0] <= self.timeout_seconds <= _TIMEOUT_RANGE[1]:
            raise ValueError("timeout_seconds 须在 1–600 秒之间")

    @property
    def plaintext_http(self) -> bool:
        return self.endpoint.startswith("http://")


@dataclass(frozen=True)
class EmbedText:
    """一条将发送的文本；``label`` 只用于本地显示，不进入请求正文。"""

    text_id: str
    label: str
    text: str = field(repr=False)

    def __post_init__(self) -> None:
        _check_id(self.text_id, "text_id")
        _check_text(self.label, "label", 500)
        _check_text(self.text, "文本片段", MAX_TEXT_CHARS)


@dataclass(frozen=True)
class EmbedGroup:
    """一次请求：目标与完全展开的正文，便于逐项预览。"""

    url: str
    plaintext_http: bool
    timeout_seconds: float
    body_json: str = field(repr=False)
    text_ids: tuple[str, ...]
    labels: tuple[str, ...]  # 仅本地显示，不发送


@dataclass(frozen=True)
class EmbedPreview:
    groups: tuple[EmbedGroup, ...]
    chars: int

    def describe(self) -> list[str]:
        if not self.groups:
            return ["没有可发送的文本片段。"]
        first = self.groups[0]
        lines = [
            f"目标：{first.url}",
            f"传输：{'明文 HTTP（内容可被窃听）' if first.plaintext_http else 'HTTPS'}；"
            f"不跟随重定向，超时 {first.timeout_seconds:g} 秒，不重试",
            f"范围：{sum(len(g.text_ids) for g in self.groups)} 条文本片段，共 {self.chars:,} 字符，"
            f"分 {len(self.groups)} 次串行请求（每次 ≤{MAX_INPUTS_PER_REQUEST} 条、"
            f"≤{MAX_REQUEST_CHARS:,} 字符）；只含标题/摘要/片段文本，不含文件名或路径",
        ]
        for index, group in enumerate(self.groups, 1):
            lines.append(f"请求 {index} 正文（原样发送，共 {len(group.body_json):,} 字符）：")
            lines.append(group.body_json)
            lines.append("请求内编号 ↔ 本地材料（仅本地显示，不发送）：")
            for text_id, label in zip(group.text_ids, group.labels, strict=True):
                lines.append(f"  · {text_id} ← {label}")
        return lines


def _groups(config: TeiConfig, texts: Sequence[EmbedText]) -> tuple[tuple[EmbedGroup, ...], int]:
    groups: list[EmbedGroup] = []
    batch: list[EmbedText] = []
    chars = 0
    total = 0

    def flush() -> None:
        nonlocal batch, chars
        if not batch:
            return
        body = json.dumps(
            {"inputs": [item.text for item in batch], "truncate": False},
            ensure_ascii=False,
        )
        groups.append(
            EmbedGroup(
                config.endpoint + EMBED_PATH,
                config.plaintext_http,
                config.timeout_seconds,
                body,
                tuple(item.text_id for item in batch),
                tuple(item.label for item in batch),
            )
        )
        batch = []
        chars = 0

    for item in texts:
        if len(batch) >= MAX_INPUTS_PER_REQUEST or chars + len(item.text) > MAX_REQUEST_CHARS:
            flush()
        batch.append(item)
        chars += len(item.text)
        total += len(item.text)
    flush()
    return tuple(groups), total


def prepare_embed_preview(config: TeiConfig, texts: Sequence[EmbedText]) -> EmbedPreview:
    """未启用时不构造；重复编号拒绝；分组有界。预览即授权凭据。"""
    if not config.enabled:
        raise NotEnabled() from None
    items = tuple(texts)
    seen: set[str] = set()
    for item in items:
        if item.text_id in seen:
            raise ValueError(f"文本片段编号重复：{item.text_id}")
        seen.add(item.text_id)
    groups, chars = _groups(config, items)
    if len(groups) > MAX_GROUPS_PER_PREVIEW:
        raise ValueError(f"单次预览最多 {MAX_GROUPS_PER_PREVIEW} 次请求；请减少选中的材料")
    return EmbedPreview(groups, chars)


def parse_embeddings(raw: bytes, expected: int) -> tuple[tuple[float, ...], ...]:
    """按契约校验：二维浮点数组、长度一致、同维、有限、范数非零。"""
    try:
        data = json.loads(raw)
    except ValueError:
        raise InvalidResponse("响应不是合法 JSON") from None
    if not isinstance(data, list) or len(data) != expected:
        raise InvalidResponse("响应须为与 inputs 等长的二维数组")
    dimension: int | None = None
    rows: list[tuple[float, ...]] = []
    for row in data:
        if not isinstance(row, list) or not row:
            raise InvalidResponse("每条向量须为非空数组")
        if dimension is None:
            dimension = len(row)
            if dimension > MAX_DIMENSION:
                raise InvalidResponse("向量维度超过上限")
        elif len(row) != dimension:
            raise InvalidResponse("向量维度不一致")
        values: list[float] = []
        for value in row:
            if type(value) is int:
                try:
                    value = float(value)
                except OverflowError:
                    raise InvalidResponse("向量含超出浮点范围的整数") from None
            if type(value) is not float or not math.isfinite(value):
                raise InvalidResponse("向量含非有限数值")
            values.append(value)
        if not any(values):
            raise InvalidResponse("向量范数为零")
        rows.append(tuple(values))
    return tuple(rows)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """本地余弦相似度：先按各自最大绝对值缩放再计算，避免 1e300 溢出或 1e-300 下溢。

    结果必须是有限值并裁剪到 [-1, 1]；否则抛 ValueError（调用方跳过该对）。"""
    scale_a = max(map(abs, a))
    scale_b = max(map(abs, b))
    if not (math.isfinite(scale_a) and math.isfinite(scale_b)) or scale_a == 0 or scale_b == 0:
        raise ValueError("向量无法归一化")
    unit_a = [x / scale_a for x in a]
    unit_b = [y / scale_b for y in b]
    dot = sum(x * y for x, y in zip(unit_a, unit_b, strict=True))
    norm = math.sqrt(sum(x * x for x in unit_a)) * math.sqrt(sum(y * y for y in unit_b))
    if norm == 0 or not math.isfinite(dot) or not math.isfinite(norm):
        raise ValueError("向量无法归一化")
    value = dot / norm
    if not math.isfinite(value):
        raise ValueError("向量无法归一化")
    return min(1.0, max(-1.0, value))


def _error(code: str) -> DocumentAIError:
    """固定分类：把批次结果里的代码映射回 #191 的异常类型。"""
    if code == "auth_failed":
        return AuthenticationFailed()
    if code == "timeout":
        return RequestTimeout()
    if code == "unavailable":
        return ServiceUnavailable()
    if code == "stale":
        return NotAuthorized()
    if code == "cancelled":
        return RequestCancelled()
    return InvalidResponse(f"请求失败（{code or 'invalid_result'}）")


def _exchange_group(group: EmbedGroup, request_cancel: Cancel) -> dict[str, tuple[float, ...]]:
    from .transport import exchange  # 懒加载：仅在启用、授权与取消检查通过后导入传输模块

    status, raw = exchange(
        group.url,
        method="POST",
        body=group.body_json.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
        timeout=group.timeout_seconds,
        cancel=request_cancel,
        max_bytes=MAX_RESPONSE_BYTES,
    )
    _check_status(status)
    rows = parse_embeddings(raw, len(group.text_ids))
    return dict(zip(group.text_ids, rows, strict=True))


def request_embeds(
    config: TeiConfig,
    approved: EmbedPreview,
    *,
    cancel: Cancel | None = None,
    stale: Callable[[], str | None] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, tuple[float, ...]]:
    """按预览的分组串行发送；首次失败即停（后续分组不再发送），任一失败整体不交付。"""
    if not config.enabled:
        raise NotEnabled() from None
    if cancel is not None and cancel():
        raise RequestCancelled() from None
    if approved != prepare_embed_preview(config, _texts_of(approved)):
        raise NotAuthorized() from None

    dimension: int | None = None

    def make(group: EmbedGroup) -> BatchRequest[dict[str, tuple[float, ...]]]:
        def send(request_cancel: Cancel) -> dict[str, tuple[float, ...]]:
            nonlocal dimension
            try:
                if stale is not None and (reason := stale()) is not None:
                    raise NotAuthorized(reason)
                rows = _exchange_group(group, request_cancel)
                # 单组内已校验同维，串行批次在发现跨组不一致时也应立即停止。
                width = len(next(iter(rows.values())))
                if dimension is not None and width != dimension:
                    raise InvalidResponse("不同请求的向量维度不一致")
                dimension = width
                return rows
            except DocumentAIError as error:
                failed.append(error)  # 首次失败即停：后续分组不再白发
                raise

        return BatchRequest(
            ("tei/embed", group.url, ",".join(group.text_ids), group.body_json),
            send,
            lambda: not halted(),
        )

    stopped: Cancel = cancel or (lambda: False)
    failed: list[DocumentAIError] = []

    def halted() -> bool:
        return stopped() or bool(failed)

    requests = [make(group) for group in approved.groups]
    if not requests:  # 限额为空：不构造预算为 0 的批次
        return {}
    results = run_batch(
        requests,
        BatchLimits(workers=1, max_requests=len(requests), retries=0),
        cancel=halted,
        progress=progress,
    )
    if failed:  # 被首败连带停止的分组不当作用户取消
        raise failed[0]
    merged: dict[str, tuple[float, ...]] = {}
    for result in results:
        if result.status in ("success", "hit", "shared") and result.value is not None:
            merged.update(result.value)
        elif result.status == "cancelled":
            raise RequestCancelled() from None
        else:
            raise _error(result.error or "invalid_result")
    return merged


def _texts_of(preview: EmbedPreview) -> tuple[EmbedText, ...]:
    """从预览正文重建片段（授权核对用）：编号与标签来自分组，文本来自正文。"""
    items: list[EmbedText] = []
    for group in preview.groups:
        try:
            body = json.loads(group.body_json)
            inputs = body["inputs"]
            if not isinstance(inputs, list) or body.get("truncate") is not False:
                raise ValueError
            for text_id, label, text in zip(group.text_ids, group.labels, inputs, strict=True):
                items.append(EmbedText(text_id, label, text))
        except (ValueError, KeyError, TypeError):
            raise NotAuthorized() from None
    return tuple(items)


__all__ = [
    "EMBED_PATH",
    "MAX_DIMENSION",
    "MAX_GROUPS_PER_PREVIEW",
    "MAX_INPUTS_PER_REQUEST",
    "MAX_REQUEST_CHARS",
    "MAX_TEXT_CHARS",
    "TeiConfig",
    "EmbedGroup",
    "EmbedPreview",
    "EmbedText",
    "cosine",
    "parse_embeddings",
    "prepare_embed_preview",
    "request_embeds",
]
