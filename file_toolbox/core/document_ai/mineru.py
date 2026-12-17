"""MinerU 3.4.5 自托管解析适配器（#195）：默认关闭、单独授权、固定目标上传单份 PDF。

协议按固定版本源码 ``mineru-3.4.5-released`` 的 ``mineru/cli/fast_api.py`` 与 ``api_request.py``：
``POST /file_parse``（multipart/form-data），文件字段 ``files`` 使用固定别名 ``document.pdf``，表单字段
固定 ``backend=pipeline``、``parse_method=auto``、``table_enable=true``、``return_md=false``、
``return_content_list=true``、``return_images=false``、``response_format_zip=false``。响应为
``{version, backend, results: {document: {content_list: "<全文 JSON 字符串>"}}}``：3.4.5 的
``get_infer_result`` 把整份文件的 ``content_list`` 作为**一个 JSON 字符串**返回（内容是对象数组），元素
``page_idx`` 零基；兼容直接返回对象数组（或 JSON 字符串元素）的部署。

只取 ``text`` 元素的 ``text`` 与 ``table`` 元素的 ``table_body``（HTML 仅抽取纯文本，不渲染、不访问
远端引用）；不解压、不下载、不跟踪响应里的任何 URL。请求正文不含文件名或路径：上传的是整份原件，
因此必须经独立预览（目标、大小、范围）确认；普通 AI 片段授权不包含原件传送。
传输、固定错误、端点规范化与 #191 共用。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Literal
from uuid import uuid4

from .client import _USER_AGENT, _check_status
from .config import validate_endpoint
from .errors import InvalidResponse, NotAuthorized, NotEnabled, RequestCancelled

MINERU_PROTOCOL = "mineru/3.4.5"
PARSE_PATH = "/file_parse"
UPLOAD_FIELD = "files"
UPLOAD_ALIAS = "document.pdf"
FORM_FIELDS: tuple[tuple[str, str], ...] = (
    ("backend", "pipeline"),
    ("parse_method", "auto"),
    ("table_enable", "true"),
    ("return_md", "false"),
    ("return_content_list", "true"),
    ("return_images", "false"),
    ("response_format_zip", "false"),
)
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_BLOCKS = 5_000
MAX_TEXT_CHARS = 400_000
_TIMEOUT_RANGE = (1.0, 3_600.0)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BLOCK_END = frozenset({"tr", "br", "p", "div", "li", "table", "thead", "tbody", "h1", "h2", "h3"})
_CELL = frozenset({"td", "th"})
_SKIP = frozenset({"script", "style"})
_SEPARATORS = re.compile(r"\s*\|\s*")
_SPACES = re.compile(r"[ \t\u3000\xa0]+")
_LABEL = re.compile(r"[^\x00-\x1f\x7f]{1,64}")

Cancel = Callable[[], bool]


@dataclass(frozen=True)
class MinerUConfig:
    """仅本次界面会话有效的配置：不写入设置、不提供内置地址。"""

    enabled: bool = False
    endpoint: str = ""
    timeout_seconds: float = 600.0
    max_upload_bytes: int = MAX_UPLOAD_BYTES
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
            raise ValueError("启用 MinerU 须配置自托管服务地址")
        if (
            self.endpoint
            and self.enabled
            and self.endpoint.startswith("http://")
            and not self.allow_plain_http
        ):
            raise ValueError("明文 HTTP 会上传整份原件；须显式允许明文 HTTP")
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(
            self.timeout_seconds, bool
        ):
            raise ValueError("timeout_seconds 须为数字")
        if not _TIMEOUT_RANGE[0] <= self.timeout_seconds <= _TIMEOUT_RANGE[1]:
            raise ValueError("timeout_seconds 须在 1–3600 秒之间")
        if (
            type(self.max_upload_bytes) is not int
            or not 1 <= self.max_upload_bytes <= MAX_UPLOAD_BYTES
        ):
            raise ValueError(f"max_upload_bytes 须在 1–{MAX_UPLOAD_BYTES} 之间")

    @property
    def plaintext_http(self) -> bool:
        return self.endpoint.startswith("http://")


@dataclass(frozen=True)
class ParsePreview:
    """上传授权凭据：按配置、大小与扫描指纹重建后必须完全一致，否则拒绝发送。"""

    url: str
    plaintext_http: bool
    size: int
    sha256: str
    timeout_seconds: float

    def transport_description(self) -> str:
        return (
            f"传输：{'明文 HTTP（仅限本机/内网自托管，内容可被窃听）' if self.plaintext_http else 'HTTPS'}；"
            f"不跟随重定向，超时 {self.timeout_seconds:g} 秒"
        )

    def describe(self) -> list[str]:
        return [
            f"目标：{self.url}",
            self.transport_description(),
            f"原件：单份 PDF，{self.size:,} 字节，固定别名 {UPLOAD_ALIAS}；"
            "不发送文件名、路径或任何其他文件",
            f"扫描指纹：{self.sha256[:16]}…（发送前按 #187 指纹重新读取并核验，文件已变则不上传）",
            *self.form_description(),
        ]

    @staticmethod
    def form_description() -> list[str]:
        return [
            "范围：表单字段 " + "、".join(f"{k}={v}" for k, v in FORM_FIELDS),
            f"上传字段 {UPLOAD_FIELD}：只含文件字节（multipart，固定别名 {UPLOAD_ALIAS}，不含真实文件名或路径）",
            "返回：只读取 content_list 文本与表格纯文本；不解压、不下载图片、不跟踪任何 URL",
        ]


@dataclass(frozen=True)
class ParsedBlock:
    page: int  # 一基页码，由零基 page_idx 换算
    kind: Literal["text", "table"]
    location: str
    text: str = field(repr=False)


@dataclass(frozen=True)
class ParsedDocument:
    """派生内容：只读展示，不覆盖本地提取结果，也不自动交给 TEI。"""

    version: str
    backend: str
    blocks: tuple[ParsedBlock, ...] = field(repr=False)
    issues: tuple[str, ...] = ()

    @property
    def extractor(self) -> str:
        return f"mineru/{self.version}/{self.backend}"

    @property
    def pages(self) -> int:
        return max((block.page for block in self.blocks), default=0)


def prepare_parse_preview(config: MinerUConfig, size: int, sha256: object) -> ParsePreview:
    """预览只描述目标与范围；未启用时不构造，缺指纹或超限的文件不能进入上传。"""
    if not config.enabled:
        raise NotEnabled() from None
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise ValueError("没有可核验的扫描指纹，不能上传")
    if type(size) is not int or size <= 0:
        raise ValueError("原件为空或大小未知，不能上传")
    if size > config.max_upload_bytes:
        raise ValueError(f"原件超过上传大小上限（{config.max_upload_bytes:,} 字节）")
    return ParsePreview(
        config.endpoint + PARSE_PATH, config.plaintext_http, size, sha256, config.timeout_seconds
    )


def build_upload(data: bytes) -> tuple[bytes, dict[str, str]]:
    """构造 multipart 正文；边界随机且不得出现在原件中，文件名固定为别名。"""
    boundary = f"----file-toolbox-{uuid4().hex}"
    while boundary.encode("ascii") in data:
        boundary = f"-{boundary}"
    parts: list[bytes] = []
    for name, value in FORM_FIELDS:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{UPLOAD_FIELD}"; '
        f'filename="{UPLOAD_ALIAS}"\r\nContent-Type: application/pdf\r\n\r\n'.encode("ascii")
    )
    parts.append(data)
    parts.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    return b"".join(parts), headers


class _TableText(HTMLParser):
    """只收集字符数据；单元格以 | 分隔、行以换行分隔；忽略标签属性（不读取 src/href）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self._skip += 1
        elif tag in _CELL:
            self.parts.append(" | ")
        elif tag in _BLOCK_END:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_END:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """HTML 表格 → 纯文本：不渲染、不解析实体以外的内容、不访问任何引用。"""
    parser = _TableText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        raise InvalidResponse("表格 HTML 无法解析") from None
    lines: list[str] = []
    for line in "".join(parser.parts).splitlines():
        line = _SPACES.sub(" ", _SEPARATORS.sub(" | ", line)).strip(" |")
        if line:
            lines.append(line)
    return "\n".join(lines)


def _label(value: object, name: str) -> str:
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise InvalidResponse(f"响应的 {name} 须为 1–64 个可见字符")
    return value


def _block(raw: object) -> tuple[ParsedBlock | None, str | None]:
    element: object = raw
    if isinstance(raw, str):  # 兼容：部分部署把每个元素再包成 JSON 字符串
        try:
            element = json.loads(raw)
        except ValueError:
            raise InvalidResponse("content_list 元素不是合法 JSON 字符串") from None
    if not isinstance(element, dict):
        raise InvalidResponse("content_list 元素须为对象")
    kind = element.get("type")
    if kind not in ("text", "table"):
        return None, "skipped"
    page_idx = element.get("page_idx")
    if type(page_idx) is not int or page_idx < 0:
        raise InvalidResponse("content_list 元素的 page_idx 须为零基非负整数")
    if kind == "text":
        text = element.get("text")
        if not isinstance(text, str):
            raise InvalidResponse("text 元素缺少 text 字符串")
        text = text.strip()
        if not text:
            return None, "empty"
        return ParsedBlock(page_idx + 1, "text", f"page {page_idx + 1}", text), None
    body = element.get("table_body")
    if not isinstance(body, str):
        raise InvalidResponse("table 元素缺少 table_body 字符串")
    text = html_to_text(body)
    if not text:
        return None, "empty"
    return ParsedBlock(page_idx + 1, "table", f"page {page_idx + 1} (table)", text), None


def parse_content_list(raw: bytes) -> ParsedDocument:
    try:
        data = json.loads(raw)
    except ValueError:
        raise InvalidResponse("响应不是合法 JSON") from None
    if not isinstance(data, dict):
        raise InvalidResponse("响应须为对象")
    version = _label(data.get("version"), "version")
    backend = _label(data.get("backend"), "backend")
    results = data.get("results")
    content = results.get("document") if isinstance(results, dict) else None
    content_list = content.get("content_list") if isinstance(content, dict) else None
    elements: object
    if isinstance(content_list, str):
        # 官方 3.4.5 get_infer_result：content_list 是整份文件的全文 JSON 字符串（数组）
        try:
            elements = json.loads(content_list)
        except ValueError:
            raise InvalidResponse("content_list 字符串不是合法 JSON") from None
    else:
        elements = content_list  # 兼容：直接返回数组（元素为对象或 JSON 字符串）
    if not isinstance(elements, list):
        raise InvalidResponse("响应缺少 results.document.content_list 数组或 JSON 字符串")
    blocks: list[ParsedBlock] = []
    skipped = 0
    used = 0
    truncated = False
    for item in elements:
        block, note = _block(item)
        if block is None:
            skipped += note == "skipped"
            continue
        if len(blocks) >= MAX_BLOCKS or used + len(block.text) > MAX_TEXT_CHARS:
            truncated = True
            break
        blocks.append(block)
        used += len(block.text)
    issues: list[str] = []
    if backend != "pipeline":
        issues.append(f"backend_mismatch:{backend}")
    if skipped:
        issues.append(f"skipped_elements:{skipped}")
    if truncated:
        issues.append("truncated")
    if not blocks:
        issues.append("no_text")
    return ParsedDocument(version, backend, tuple(blocks), tuple(issues))


def _request_parse(
    config: MinerUConfig,
    approved: ParsePreview,
    data: bytes,
    *,
    cancel: Cancel | None = None,
) -> ParsedDocument:
    """私有：发送一次已授权的上传。字节必须由 document_batch 侧用 read_scan_bytes 按扫描指纹核验后提供；
    任何失败都不重试、不改投。"""
    if not config.enabled:
        raise NotEnabled() from None
    if cancel is not None and cancel():
        raise RequestCancelled() from None
    preview = prepare_parse_preview(config, len(data), approved.sha256)
    if preview != approved:
        raise NotAuthorized() from None
    body, headers = build_upload(data)
    from .transport import exchange  # 懒加载：仅在启用、授权与取消检查通过后导入传输模块

    status, raw = exchange(
        preview.url,
        method="POST",
        body=body,
        headers=headers,
        timeout=config.timeout_seconds,
        cancel=cancel,
        max_bytes=MAX_RESPONSE_BYTES,
    )
    _check_status(status)
    return parse_content_list(raw)


__all__ = [
    "FORM_FIELDS",
    "MAX_BLOCKS",
    "MAX_RESPONSE_BYTES",
    "MAX_TEXT_CHARS",
    "MAX_UPLOAD_BYTES",
    "MINERU_PROTOCOL",
    "PARSE_PATH",
    "UPLOAD_ALIAS",
    "UPLOAD_FIELD",
    "MinerUConfig",
    "ParsedBlock",
    "ParsedDocument",
    "ParsePreview",
    "build_upload",
    "html_to_text",
    "parse_content_list",
    "prepare_parse_preview",
]
