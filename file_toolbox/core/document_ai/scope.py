"""分析范围：调用方显式选择的输入项、将发送的字段和可引用证据片段。

默认排除绝对路径（任意 POSIX 绝对路径、盘符、UNC、反斜杠路径）和整份原件。
``item_schema`` 只支持明确子集：类型 object/array/string/integer/number/boolean/null，
键 ``properties``/``required``/``additionalProperties``/``items``/``enum``/``description``。
可变 mapping 在预览与发送前都重新校验。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from math import isfinite
from typing import cast

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
# 位于开头或边界字符之后：file: URL、//server/share、~/ 或 ~\、/路径、\路径、盘符（含全角冒号）、UNC。
# 保留 HTTP(S) 地址，不把字段标签后的冒号当成 URL 协议。
_AT_BOUNDARY = r"(?<![\w./\\~-])"
_ABSOLUTE_PATH = re.compile(
    rf"{_AT_BOUNDARY}(?:file:[/\\]|(?<!https:)(?<!http:)//|~[/\\]|/(?!/)\S|\\\S|[A-Za-z][:：][/\\])",
    re.IGNORECASE,
)
SCHEMA_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})
_SCHEMA_KEYS = frozenset(
    {"type", "properties", "required", "additionalProperties", "items", "enum", "description"}
)
_LIBRARY_KEYS = frozenset({"item_id", "evidence_ids"})


def _check_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"{label} 须为 1–64 位字母、数字、_.:- 且以字母或数字起始")
    return value


def _check_text(value: object, label: str, limit: int, *, allow_empty: bool = False) -> None:
    if not isinstance(value, str) or (not allow_empty and not value) or len(value) > limit:
        raise ValueError(
            f"{label} 须为不超过 {limit} 字符的{'字符串' if allow_empty else '非空字符串'}"
        )
    if _ABSOLUTE_PATH.search(value):
        raise ValueError(f"{label} 含绝对路径，默认不得发送；请改用相对描述")


def matches_type(value: object, expected: str) -> bool:
    """schema 子集的类型规则，枚举与结果校验共用：bool 不是 integer/number，number 必须有限。"""
    if expected == "object":
        return type(value) is dict
    if expected == "array":
        return type(value) is list
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return type(value) is bool
    if expected == "integer":
        return type(value) is int
    if expected == "number":
        return type(value) is int or (type(value) is float and isfinite(value))
    if expected == "null":
        return value is None
    return False


def _validate_schema(schema: object, label: str, *, top: bool = False, depth: int = 0) -> None:
    """json_schema strict 子集：所有 object 属性必填且禁止未声明属性，array 必须声明 items。"""
    if not isinstance(schema, Mapping) or schema.keys() - _SCHEMA_KEYS:
        raise ValueError(f"{label} 须为仅含支持键的 schema 对象")
    if depth > 8:
        raise ValueError(f"{label} 嵌套过深")
    declared = schema.get("type")
    types = [declared] if isinstance(declared, str) else declared
    if (
        not isinstance(types, list)
        or not types
        or not all(isinstance(t, str) and t in SCHEMA_TYPES for t in types)
    ):
        raise ValueError(f"{label} 的 type 须为支持的类型或其数组")
    if "description" in schema:
        _check_text(schema["description"], f"{label}.description", 2_000, allow_empty=True)
    if "enum" in schema:
        options = schema["enum"]
        if not isinstance(options, list) or not options:
            raise ValueError(f"{label}.enum 须为非空数组")
        for option in options:  # 按声明的 type 校验选项；只有字符串做长度与路径检查
            if isinstance(option, (dict, list)):
                raise ValueError(f"{label}.enum 只支持标量选项")
            if not any(matches_type(option, kind) for kind in types):
                raise ValueError(f"{label}.enum 的选项与声明的 type 不符（或非有限数值）")
            if isinstance(option, str):
                _check_text(option, f"{label}.enum", 200)
    properties = schema.get("properties", {})
    if "object" in types:
        if not isinstance(properties, dict) or not properties:
            raise ValueError(f"{label}.properties 须为非空对象")
        for name, sub in properties.items():
            _check_text(name, f"{label} 的属性名", 100)
            _validate_schema(sub, f"{label}.{name}", depth=depth + 1)
        required = schema.get("required")
        if (
            not isinstance(required, list)
            or not all(isinstance(k, str) for k in required)
            or set(required) != properties.keys()
        ):
            raise ValueError(f"{label}.required 须列出全部属性（strict 模式所有属性必填）")
        if "additionalProperties" not in schema or schema["additionalProperties"] is not False:
            raise ValueError(f"{label}.additionalProperties 须为 false")
    elif schema.keys() & {"properties", "required", "additionalProperties"}:
        raise ValueError(f"{label} 只有对象可以声明属性")
    if "array" in types and "items" not in schema:
        raise ValueError(f"{label} 为数组时必须声明 items")
    if "items" in schema:
        _validate_schema(schema["items"], f"{label}[items]", depth=depth + 1)
    if top and ("object" not in types or _LIBRARY_KEYS & properties.keys()):
        raise ValueError("item_schema 须为 object 类型且不含 item_id/evidence_ids")


def validate_item(item: AnalysisItem) -> None:
    _check_id(item.item_id, "item_id")
    if not isinstance(item.fields, Mapping) or not item.fields:
        raise ValueError("fields 须为非空映射")
    for name, value in item.fields.items():
        _check_text(name, "字段名", 100)
        _check_text(value, "字段值", 20_000, allow_empty=True)
    if not isinstance(item.evidence_ids, tuple):
        raise ValueError("evidence_ids 须为元组")
    for evidence_id in item.evidence_ids:
        _check_id(evidence_id, "evidence_ids")


@dataclass(frozen=True)
class Evidence:
    evidence_id: str
    text: str = field(repr=False)

    def __post_init__(self) -> None:
        _check_id(self.evidence_id, "evidence_id")
        _check_text(self.text, "证据片段", 20_000)


@dataclass(frozen=True)
class AnalysisItem:
    item_id: str
    fields: Mapping[str, str] = field(repr=False)
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_item(self)


@dataclass(frozen=True)
class AnalysisScope:
    """一批待分析材料；``item_schema`` 描述单条建议对象（type: object）。"""

    batch_id: str
    task: str = field(repr=False)
    item_schema: Mapping[str, object] = field(repr=False)
    items: tuple[AnalysisItem, ...]
    evidence: tuple[Evidence, ...] = field(default_factory=tuple, repr=False)

    def __post_init__(self) -> None:
        validate_scope(self)


def validate_scope(scope: AnalysisScope) -> None:
    """构造与每次预览前都调用；可变 mapping 的改动在此重新校验。"""
    _check_id(scope.batch_id, "batch_id")
    _check_text(scope.task, "task", 4_000)
    _validate_schema(scope.item_schema, "item_schema", top=True)
    if not isinstance(scope.items, tuple) or not scope.items:
        raise ValueError("items 须为非空元组")
    known: set[str] = set()
    for evidence in scope.evidence:
        _check_id(evidence.evidence_id, "evidence_id")
        if evidence.evidence_id in known:
            raise ValueError("evidence_id 不得重复")
        known.add(evidence.evidence_id)
    seen: set[str] = set()
    linked: set[str] = set()
    for item in scope.items:
        validate_item(item)
        if item.item_id in seen:
            raise ValueError("item_id 不得重复")
        seen.add(item.item_id)
        if not set(item.evidence_ids) <= known:
            raise ValueError(f"输入项 {item.item_id} 引用了范围外的证据")
        linked.update(item.evidence_ids)
    if linked != known:
        raise ValueError("存在未关联任何输入项的证据；请移除或关联后再发送")


def freeze_scope(scope: AnalysisScope) -> AnalysisScope:
    """深拷贝可变 mapping，得到本批次专用的不可变快照；预览与结果校验都绑定它。"""
    return replace(
        scope,
        item_schema=deepcopy(dict(scope.item_schema)),
        items=tuple(replace(item, fields=dict(item.fields)) for item in scope.items),
        evidence=tuple(scope.evidence),
    )


def response_schema(scope: AnalysisScope) -> dict[str, object]:
    """服务端 JSON Schema（strict）：固定信封包裹调用方的单条建议 schema，属性全部必填。"""
    properties = dict(cast(dict[str, object], scope.item_schema["properties"]))
    properties["item_id"] = {"type": "string"}
    properties["evidence_ids"] = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "properties": {
            "suggestions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": properties,
                    "required": sorted(properties),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["suggestions"],
        "additionalProperties": False,
    }


__all__ = [
    "AnalysisItem",
    "AnalysisScope",
    "Evidence",
    "freeze_scope",
    "matches_type",
    "response_schema",
    "validate_scope",
]
