"""校验模型输出：固定信封、最小 JSON Schema 子集、输入项与证据范围。

拒绝工具调用、拒答、截断、重复键、非有限数值、类型混淆（bool/int、字符串数字）
以及未授权的输入项或证据。原始正文不进入异常消息。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
from types import MappingProxyType
from typing import cast

from .errors import InvalidResponse
from .scope import AnalysisScope, response_schema

_MAX_SUGGESTIONS = 5000


@dataclass(frozen=True)
class Suggestion:
    item_id: str
    evidence_ids: tuple[str, ...]
    data: Mapping[str, object] = field(repr=False)  # 已校验的完整建议对象


@dataclass(frozen=True)
class Suggestions:
    batch_id: str
    suggestions: tuple[Suggestion, ...]


def _reject_constant(name: str) -> float:
    del name
    raise InvalidResponse("结果含非有限数值")


def _finite_float(text: str) -> float:
    value = float(text)
    if not isfinite(value):
        raise InvalidResponse("结果含非有限数值")
    return value


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidResponse("结果 JSON 含重复键")
        result[key] = value
    return result


def _load_json(text: str, label: str) -> object:
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except InvalidResponse:
        raise
    except (ValueError, RecursionError):
        raise InvalidResponse(f"{label}不是有效 JSON") from None


def _matches_type(value: object, expected: str) -> bool:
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
        return type(value) in (int, float)
    if expected == "null":
        return value is None
    raise InvalidResponse("输出结构声明含不支持的类型")


def _validate(value: object, schema: object, path: str) -> None:
    if not isinstance(schema, dict):
        raise InvalidResponse("输出结构声明无效")
    declared = schema.get("type")
    expected = [declared] if isinstance(declared, str) else declared
    if not isinstance(expected, list) or not any(_matches_type(value, item) for item in expected):
        raise InvalidResponse(f"{path} 的类型与声明不符")
    if "enum" in schema:
        options = schema["enum"]
        if not isinstance(options, list) or not any(
            type(value) is type(o) and value == o for o in options
        ):
            raise InvalidResponse(f"{path} 不在允许的枚举内")
    if type(value) is dict:
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            for key, sub in properties.items():
                if key in value:
                    _validate(value[key], sub, f"{path}.{key}")
        for key in schema.get("required", []):
            if key not in value:
                raise InvalidResponse(f"{path} 缺少必填字段 {key}")
        if (
            schema.get("additionalProperties") is False
            and isinstance(properties, dict)
            and any(key not in properties for key in value)
        ):
            raise InvalidResponse(f"{path} 含未声明的字段")
    if type(value) is list and isinstance(schema.get("items"), dict):
        for index, element in enumerate(value):
            _validate(element, schema["items"], f"{path}[{index}]")


def _bind(data: dict[str, object], scope: AnalysisScope) -> Suggestions:
    allowed = {item.item_id: frozenset(item.evidence_ids) for item in scope.items}
    entries = cast(list[dict[str, object]], data["suggestions"])
    if len(entries) > _MAX_SUGGESTIONS:
        raise InvalidResponse("建议数量超过上限")
    suggestions = []
    for entry in entries:
        item_id = cast(str, entry["item_id"])
        evidence_ids = tuple(cast(list[str], entry["evidence_ids"]))
        if item_id not in allowed:
            raise InvalidResponse("建议引用了未授权的输入项")
        if len(set(evidence_ids)) != len(evidence_ids) or not set(evidence_ids) <= allowed[item_id]:
            raise InvalidResponse("建议引用了未授权的证据")
        suggestions.append(Suggestion(item_id, evidence_ids, MappingProxyType(dict(entry))))
    return Suggestions(scope.batch_id, tuple(suggestions))


def parse_response(raw: bytes, scope: AnalysisScope) -> Suggestions:
    """解析并校验单次 chat/completions 响应；任何不符都抛 ``InvalidResponse``。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidResponse("响应不是 UTF-8 文本") from None
    envelope = _load_json(text, "响应")
    if type(envelope) is not dict:
        raise InvalidResponse("响应不是对象")
    choices = cast(dict[str, object], envelope).get("choices")
    if type(choices) is not list or not choices:
        raise InvalidResponse("响应缺少 choices")
    choice = choices[0]
    if type(choice) is not dict or type(choice.get("message")) is not dict:
        raise InvalidResponse("响应缺少 message")
    reason = choice.get("finish_reason")
    if reason != "stop":
        messages = {
            "length": "输出被截断",
            "tool_calls": "模型返回了工具调用",
            "content_filter": "模型拒答",
        }
        raise InvalidResponse(
            messages[reason]
            if isinstance(reason, str) and reason in messages
            else "finish_reason 异常"
        )
    message = cast(dict[str, object], choice["message"])
    if message.get("tool_calls") or message.get("function_call"):
        raise InvalidResponse("模型返回了工具调用")
    if message.get("refusal") is not None:
        raise InvalidResponse("模型拒答")
    content = message.get("content")
    if not isinstance(content, str) or not content:
        raise InvalidResponse("响应缺少文本内容")
    data = cast(dict[str, object], _load_json(content, "建议"))
    _validate(data, response_schema(scope), "$")
    return _bind(data, scope)


def parse_model_list(raw: bytes) -> None:
    """连接测试的最小结构：``{"data": [{"id": str}, ...]}``；HTML 登录页等一律拒绝。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidResponse("服务响应不是 UTF-8 文本") from None
    data = cast(dict[str, object], _load_json(text, "服务响应"))
    models = data.get("data") if type(data) is dict else None
    if type(models) is not list or any(
        type(model) is not dict or not isinstance(model.get("id"), str) or not model["id"]
        for model in models
    ):
        raise InvalidResponse("服务响应不是模型列表")


__all__ = ["Suggestion", "Suggestions", "parse_model_list", "parse_response"]
