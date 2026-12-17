"""采纳的 AI 字段（#192）：与人工值、规则值分开保存，只改导出计划，不改源文件。

每个采纳字段记录来源文件的扫描指纹；文件内容变化后旧采纳不能再校验通过，
必须重新请求建议。字段值在本地再次校验（分类名、相对目录、保留名、扩展名），
不信任模型响应。此模块不依赖 Qt，也不发起网络请求。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from .models import RootMap, SourceRef, validate_category
from .review import ReviewReport

FIELD_NAMES = (
    "category",
    "project",
    "year",
    "document_number",
    "version",
    "name",
    "target_dir",
)
AiFieldName = Literal[
    "category", "project", "year", "document_number", "version", "name", "target_dir"
]
FIELD_LABELS: dict[str, str] = {
    "category": "分类",
    "project": "项目",
    "year": "年度",
    "document_number": "文件编号",
    "version": "版本",
    "name": "名称",
    "target_dir": "目标相对目录",
}
SHORT_FIELDS = frozenset({"project", "year", "document_number", "version"})
AI_SOURCE = "ai"
_MAX_SHORT = 64
_YEAR = re.compile(r"[0-9]{4}")  # 年度只接受四位 ASCII 数字：正文里的天数、金额等短串不算年度


@dataclass(frozen=True)
class AcceptedField:
    """一条被用户采纳（或编辑后采纳）的 AI 字段；``edited`` 表示值经人工修改。"""

    source: SourceRef
    name: str
    value: str
    sha256: str
    model: str = ""
    evidence_ids: tuple[str, ...] = ()
    edited: bool = False

    @property
    def origin(self) -> str:
        return f"{AI_SOURCE}:{self.model}" if self.model else AI_SOURCE

    def report_json(self) -> dict[str, object]:
        """报告/决定文件里的精确投影：值、来源模型、证据编号；不含正文。"""
        return {
            "value": self.value,
            "source": AI_SOURCE,
            "model": self.model,
            "evidence_ids": list(self.evidence_ids),
            "edited": self.edited,
        }


def field_label(name: str) -> str:
    return FIELD_LABELS.get(name, name)


def original_name(source: SourceRef, roots: RootMap | None) -> str | None:
    """来源的当前文件名；单文件根（relative_path 为 .）须提供根映射才能得知。"""
    if source.relative_path != ".":
        return PurePosixPath(source.relative_path).name
    return roots.paths[source.root_id].name if roots is not None else None


def validate_accepted_value(
    name: str, value: str, source: SourceRef, filename: str | None = None
) -> None:
    """本地校验一个 AI 字段值；非法即抛 ValueError，不静默修正。"""
    if name not in FIELD_NAMES:
        raise ValueError("未知的 AI 字段名")
    if (
        not value
        or value != value.strip()
        or not value.isprintable()
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("AI 字段值须为无首尾空白的非空可见字符")
    if name == "category":
        validate_category(value)
        return
    if name == "year":
        if not _YEAR.fullmatch(value):
            raise ValueError("AI 年度建议须为四位 ASCII 数字")
        return
    if name in SHORT_FIELDS:
        if len(value) > _MAX_SHORT or any(char in value for char in '\\/:*?"<>|'):
            raise ValueError(f"AI 建议的{field_label(name)}过长或含路径分隔符、保留字符")
        return
    parts = value.split("/")
    if name == "name" and len(parts) != 1:
        raise ValueError("AI 名称建议只能是文件名，不能含路径分隔符")
    if any(
        part in {"", ".", ".."}
        or "\\" in part
        or ":" in part
        or any(char in part for char in '*?"<>|')
        or part.endswith(".")
        or part.lower().startswith((".file_toolbox", ".ft-", ".file-toolbox-"))
        for part in parts
    ):
        raise ValueError("AI 目标路径含不允许的片段（空、. 、.. 或保留字符）")
    if os.name == "nt" and any(
        Path(part).name != part or os.path.isreserved(part) for part in parts
    ):
        raise ValueError("AI 目标路径含 Windows 保留名称或路径字符")
    if (
        name == "name"
        and filename is not None
        and PurePosixPath(value).suffix.lower() != (PurePosixPath(filename).suffix.lower())
    ):
        raise ValueError("AI 名称建议不能改变扩展名")


def check_accepted(
    report: ReviewReport, fields: tuple[AcceptedField, ...], *, roots: RootMap | None = None
) -> None:
    """校验决定文件中的采纳字段：来源存在、指纹未变、无重复且值合法。"""
    docs = {doc.scan.source: doc for doc in report.documents}
    seen: set[tuple[SourceRef, str]] = set()
    for field in fields:
        key = (field.source, field.name)
        if field.source not in docs:
            raise ValueError("采纳的 AI 字段引用了当前扫描中不存在的来源")
        if key in seen:
            raise ValueError("采纳的 AI 字段重复")
        seen.add(key)
        digest = docs[field.source].scan.sha256
        if digest is None or field.sha256 != digest:
            raise ValueError(
                f"{field.source.root_id}:{field.source.relative_path} 的内容已变化，"
                "旧 AI 建议不能沿用；请重新请求建议"
            )
        validate_accepted_value(
            field.name, field.value, field.source, original_name(field.source, roots)
        )


def accepted_map(fields: tuple[AcceptedField, ...], source: SourceRef) -> dict[str, AcceptedField]:
    return {field.name: field for field in fields if field.source == source}


def adopt_fields(
    fields: tuple[AcceptedField, ...], additions: tuple[AcceptedField, ...]
) -> tuple[AcceptedField, ...]:
    """按 (来源, 字段名) 替换采纳项；其余人工值、规则值与其他采纳不受影响。

    已有人工编辑过的采纳项（``edited``）不会被批量采纳静默覆盖：只有同样经过编辑的新值才能替换。"""
    merged = {(field.source, field.name): field for field in fields}
    for field in additions:
        current = merged.get((field.source, field.name))
        if current is not None and current.edited and not field.edited:
            continue
        merged[(field.source, field.name)] = field
    return tuple(
        merged[key]
        for key in sorted(merged, key=lambda k: (k[0].root_id, k[0].relative_path, k[1]))
    )


def reject_fields(
    fields: tuple[AcceptedField, ...],
    drops: tuple[tuple[SourceRef, str], ...],
    *,
    drop_edited: bool = False,
) -> tuple[AcceptedField, ...]:
    """撤销采纳项；拒绝的是模型建议时不能连带撤销人工编辑过的值（除非显式 ``drop_edited``）。"""
    dropped = set(drops)
    return tuple(
        field
        for field in fields
        if (field.source, field.name) not in dropped or (field.edited and not drop_edited)
    )
