"""仅保存可重建的模型建议。缓存不保存请求、提取正文、凭据或人工决定。"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time

from file_toolbox.common.paths import current_data_root
from file_toolbox.common.store_lock import file_transaction_lock

from .batch import BatchRequest
from .client import CredentialResolver, environment_credential, request_suggestions
from .config import ServiceConfig
from .errors import NotAuthorized
from .request import AnalysisPreview, _serialize, prepare_preview
from .validation import Suggestions, parse_suggestion_content

_MAX_BYTES = 8 * 1024 * 1024
_MAX_ENTRIES = 256


def suggestion_key(
    preview: AnalysisPreview,
    *,
    task: str,
    inputs: Sequence[tuple[str, str]],
    template_version: str,
    protocol_version: str,
    sources: Sequence[tuple[str, str]] = (),
) -> str:
    """inputs 按请求顺序提供已有扫描指纹和提取器版本。路径上下文仅取字段与采样范围。

    限分类/关系请求使用，二者正文仅位于 evidence。任务接口的提示或输出契约变化时，
    调用方同步调整相应版本。绝不将 body_json 用作持久化键。
    """
    if not inputs or any(not fingerprint or not extractor for fingerprint, extractor in inputs):
        raise ValueError("缓存缺少输入指纹或提取器版本")
    scope = preview.scope
    return _serialize(
        {
            "task": task,
            "service": preview.url,
            "model": preview.model,
            "mode": preview.output_mode,
            "template": template_version,
            "protocol": protocol_version,
            "inputs": inputs,
            "sources": sources,
            "context": [(i.item_id, dict(i.fields), i.evidence_ids) for i in scope.items],
            "ranges": [(e.evidence_id, len(e.text)) for e in scope.evidence],
            "instructions": scope.task,
        }
    )


@dataclass(frozen=True, slots=True)
class SuggestionCache:
    """在主线程捕获数据目录后再启动批次。ttl_seconds=0 表示禁用，不触碰磁盘。"""

    ttl_seconds: int
    root: Path = field(default_factory=current_data_root, repr=False)

    def __post_init__(self) -> None:
        if type(self.ttl_seconds) is not int or self.ttl_seconds < 0:
            raise ValueError("缓存有效期必须为非负整数")

    @property
    def path(self) -> Path:
        return self.root / "document-ai-suggestions.json"

    def _read(self) -> dict[str, tuple[float, int, str]]:
        if not self.path.exists():
            return {}
        with self.path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("建议缓存过大")
        try:
            data = json.loads(raw)
        except RecursionError:
            raise ValueError("建议缓存结构无效") from None
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("不支持的建议缓存格式")
        entries = data.get("entries")
        if not isinstance(entries, dict):
            raise ValueError("建议缓存缺少条目")
        now = time()
        return {
            key: (pair[0], pair[1], pair[2])
            for key, pair in entries.items()
            if isinstance(pair, list)
            and len(pair) == 3
            and type(pair[0]) is float
            and type(pair[1]) is int
            and isinstance(pair[2], str)
            and 0 <= now - pair[0] < pair[1]
        }

    def load(self, key: str, preview: AnalysisPreview) -> Suggestions | None:
        if not self.ttl_seconds or not self.path.exists():
            return None
        with file_transaction_lock(self.path):
            entry = self._read().get(key)
        # 当前批次可要求更鲜的建议，但不能延长已保存条目的有效期。
        if entry is None or not 0 <= time() - entry[0] < self.ttl_seconds:
            return None
        return parse_suggestion_content(entry[2], preview.scope)

    def save(self, key: str, value: Suggestions) -> None:
        if not self.ttl_seconds:
            return
        content = _serialize({"suggestions": [dict(item.data) for item in value.suggestions]})
        with file_transaction_lock(self.path):
            try:
                entries = self._read()
            except ValueError:
                # 结构损坏仅重建专用缓存；权限或设备异常仍向上报告。
                entries = {}
            entries.pop(key, None)
            entries[key] = (time(), self.ttl_seconds, content)
            entries = dict(list(entries.items())[-_MAX_ENTRIES:])
            while entries:
                raw = json.dumps(
                    {"version": 1, "entries": entries}, ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
                if len(raw) <= _MAX_BYTES:
                    break
                entries = dict(list(entries.items())[max(1, len(entries) // 4) :])
            else:
                raise ValueError("单条建议超过缓存上限")
            path: Path | None = None
            try:
                with NamedTemporaryFile(dir=self.root, delete=False) as temp:
                    path = Path(temp.name)
                    temp.write(raw)
                os.replace(path, self.path)
                path = None
            finally:
                if path is not None:
                    path.unlink(missing_ok=True)

    def clear(self) -> None:
        """只清理应用数据目录中固定名称的缓存，不接受外部目标文件。"""
        if self.path.exists():
            with file_transaction_lock(self.path):
                self.path.unlink(missing_ok=True)


def suggestion_request(
    service: ServiceConfig,
    approved: AnalysisPreview,
    cache: SuggestionCache,
    *,
    task: str,
    inputs: Sequence[tuple[str, str]],
    sources: Sequence[tuple[str, str]],
    template_version: str,
    protocol_version: str,
    current: Callable[[], bool],
    credential_resolver: CredentialResolver = environment_credential,
) -> BatchRequest[Suggestions]:
    """仅在批次确认后调用。先验证预览快照，再允许读取缓存或按预算逐次发送。"""
    preview = prepare_preview(service, approved.scope)
    if preview != approved:
        raise NotAuthorized()
    if len(inputs) != len(sources):
        raise ValueError("来源与指纹数量不一致")
    key = suggestion_key(
        preview,
        task=task,
        sources=sources,
        inputs=inputs,
        template_version=template_version,
        protocol_version=protocol_version,
    )
    return BatchRequest(
        (key, preview.body_json, preview.credential_env or ""),
        lambda cancel: request_suggestions(
            service, preview.scope, preview, cancel=cancel, credential_resolver=credential_resolver
        ),
        current,
        load=lambda: cache.load(key, preview),
        save=lambda result: cache.save(key, result),
    )
