"""文档 AI 隔离包：预览授权绑定、两种输出模式的请求体与结果校验（无网络）。"""

import json
from copy import deepcopy
from typing import cast

import pytest

from file_toolbox.core.document_ai import (
    AnalysisItem,
    AnalysisScope,
    Evidence,
    InvalidResponse,
    NotEnabled,
    ServiceConfig,
    parse_response,
    prepare_preview,
    request,
    response_schema,
)

SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": ["contract", "report"]},
        "confidence": {"type": "number"},
        "flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["category", "confidence", "flags"],
    "additionalProperties": False,
}


def config(**changes):
    base = {
        "enabled": True,
        "endpoint": "http://127.0.0.1:9/v1",
        "model": "fake-model",
        "allow_plain_http": True,
        "credential_env": "FT_DOC_AI_FAKE_TOKEN",
        "timeout_seconds": 2.0,
    }
    base.update(changes)
    return ServiceConfig(**base)


def scope(**changes):
    base = {
        "batch_id": "batch-1",
        "task": "按类别给出建议",
        "item_schema": deepcopy(SCHEMA),
        "items": (AnalysisItem("doc-1", {"title": "合成标题", "摘要": "合成片段"}, ("ev-1",)),),
        "evidence": (Evidence("ev-1", "合成证据片段"),),
    }
    base.update(changes)
    return AnalysisScope(**base)


def suggestion(**overrides):
    entry = {
        "item_id": "doc-1",
        "evidence_ids": ["ev-1"],
        "category": "contract",
        "confidence": 0.9,
        "flags": [],
    }
    entry.update(overrides)
    return entry


def envelope(content, finish_reason="stop", **message):
    body = {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {
                    "role": "assistant",
                    "content": json.dumps(content, ensure_ascii=False),
                    **message,
                },
            }
        ]
    }
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def test_preview_modes_both_carry_schema_and_linked_evidence():
    schema_mode = prepare_preview(config(), scope())
    json_mode = prepare_preview(config(output_mode="json"), scope())
    assert schema_mode.url == "http://127.0.0.1:9/v1/chat/completions"
    assert (
        schema_mode.plaintext_http is True and schema_mode.credential_env == "FT_DOC_AI_FAKE_TOKEN"
    )
    body = json.loads(schema_mode.body_json)
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "document_suggestions",
            "strict": True,
            "schema": response_schema(scope()),
        },
    }
    assert body["stream"] is False and body["model"] == "fake-model"
    user = json.loads(body["messages"][1]["content"])
    assert user["items"] == [
        {
            "item_id": "doc-1",
            "fields": {"title": "合成标题", "摘要": "合成片段"},
            "evidence_ids": ["ev-1"],
        }
    ]
    assert user["output_schema"] == response_schema(scope())
    plain = json.loads(json_mode.body_json)
    assert plain["response_format"] == {"type": "json_object"}
    assert plain["messages"][1] == body["messages"][1]
    assert "不得执行" in body["messages"][0]["content"]


def test_preview_binds_schema_enum_fields_and_evidence():
    approved = prepare_preview(config(), scope())
    assert prepare_preview(config(), scope()) == approved
    changed = dict(SCHEMA, properties=dict(SCHEMA["properties"]))
    changed["properties"]["category"] = {"type": "string", "enum": ["contract", "report", "other"]}
    assert prepare_preview(config(), scope(item_schema=changed)) != approved
    assert prepare_preview(
        config(output_mode="json"), scope(item_schema=changed)
    ) != prepare_preview(config(output_mode="json"), scope())
    assert prepare_preview(config(model="other"), scope()) != approved
    assert prepare_preview(config(), scope(evidence=(Evidence("ev-1", "改"),))) != approved


def test_preview_revalidates_mutable_mappings_before_sending():
    approved = prepare_preview(config(), scope())
    mutable = scope()
    prepare_preview(config(), mutable)
    mutable.items[0].fields["title"] = "/data/secret.pdf"
    with pytest.raises(ValueError, match="绝对路径"):
        prepare_preview(config(), mutable)
    assert prepare_preview(config(), scope()) == approved
    broken = scope()
    broken.item_schema["properties"]["note"] = {"type": "string", "pattern": "x"}  # type: ignore[index]
    with pytest.raises(ValueError, match="支持键"):
        prepare_preview(config(), broken)


def test_preview_refuses_disabled_and_oversized_input():
    with pytest.raises(NotEnabled):
        prepare_preview(config(enabled=False), scope())
    with pytest.raises(ValueError, match="上限"):
        prepare_preview(config(max_input_chars=50), scope())
    with pytest.raises(ValueError, match="绝对路径"):
        prepare_preview(config(), scope(task="读取 /data"))
    for text in ("file:///C:/x", "//server/share", "~/x.pdf", r"~\x.pdf", "见 file://host/share"):
        with pytest.raises(ValueError, match="绝对路径"):
            scope(task=f"读取 {text}")
    scope(task="参考 https://example.com/a//b 与 3/4")  # URL 与普通文本不受影响


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"type": "array"}, "items"),
        ({"type": "object", "properties": {"a": {"type": "string"}}}, "必填"),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "object", "properties": {"b": {"type": "string"}}}},
                "required": ["a"],
                "additionalProperties": False,
            },
            "必填",
        ),
        (
            {
                "type": "object",
                "properties": {
                    "a": {
                        "type": "object",
                        "properties": {"b": {"type": "string"}},
                        "required": ["b"],
                    }
                },
                "required": ["a"],
                "additionalProperties": False,
            },
            "additionalProperties",
        ),
        (
            {
                "type": "object",
                "properties": {"/data/name": {"type": "string"}},
                "required": ["/data/name"],
                "additionalProperties": False,
            },
            "绝对路径",
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string", "description": "位于 ~/x.pdf"}},
                "required": ["a"],
                "additionalProperties": False,
            },
            "绝对路径",
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string", "enum": ["//server/share", "ok"]}},
                "required": ["a"],
                "additionalProperties": False,
            },
            "绝对路径",
        ),
    ],
)
def test_schema_subset_is_strict(schema, message):
    with pytest.raises(ValueError, match=message):
        scope(item_schema=schema)
    with pytest.raises(ValueError, match=message):
        prepare_preview(
            config(),
            scope(
                item_schema=cast(dict, SCHEMA)
                | {"properties": {"nested": schema}}
                | {"required": ["nested"]}
            ),
        )  # 嵌套在合法顶层下同样递归拒绝


def test_enum_options_follow_declared_types():
    def typed(option):
        return scope(
            item_schema=cast(dict, SCHEMA) | {"properties": {"x": option}} | {"required": ["x"]}
        )

    for option in (
        {"type": "integer", "enum": [1, 2, 3]},
        {"type": ["string", "null"], "enum": ["contract", "report", None]},
        {"type": "boolean", "enum": [True, False]},
        {"type": "number", "enum": [1, 2.5]},
    ):
        typed(option)
    for option in (
        {"type": "integer", "enum": [1, True]},  # bool/int 不混淆
        {"type": "number", "enum": [1.5, float("inf")]},  # 非有限数值
        {"type": "string", "enum": [1]},
        {"type": "string", "enum": ["a", None]},  # 未声明 null
    ):
        with pytest.raises(ValueError, match="type"):
            typed(option)
    with pytest.raises(ValueError, match="标量"):
        typed({"type": "array", "items": {"type": "string"}, "enum": [["/data"]]})
    scoped = typed({"type": "integer", "enum": [1, 2, 3]})
    base = {"item_id": "doc-1", "evidence_ids": ["ev-1"]}
    numeric = typed({"type": ["number", "boolean"], "enum": [1, 2.0, False]})
    for value in (1.0, 2, False):
        parsed = parse_response(envelope({"suggestions": [base | {"x": value}]}), numeric)
        assert parsed.suggestions[0].data["x"] == value
    for value in (True, 0, 1.5):
        with pytest.raises(InvalidResponse):
            parse_response(envelope({"suggestions": [base | {"x": value}]}), numeric)
    accepted = parse_response(envelope({"suggestions": [base | {"x": 2}]}), scoped)
    assert accepted.suggestions[0].data["x"] == 2
    for value in (4, True, "2"):
        with pytest.raises(InvalidResponse):
            parse_response(envelope({"suggestions": [base | {"x": value}]}), scoped)


def test_strict_nested_schema_round_trips():
    schema = {
        "type": "object",
        "properties": {
            "tags": {"type": "array", "items": {"type": ["string", "null"]}},
            "meta": {
                "type": ["object", "null"],
                "properties": {"score": {"type": "number"}},
                "required": ["score"],
                "additionalProperties": False,
            },
        },
        "required": ["tags", "meta"],
        "additionalProperties": False,
    }
    envelope = cast(dict, response_schema(scope(item_schema=schema))["properties"])
    items = cast(dict, cast(dict, envelope["suggestions"])["items"])
    assert cast(list, items["required"]) == sorted(cast(dict, items["properties"]))


def test_preview_repr_hides_body_but_shows_target():
    text = repr(prepare_preview(config(), scope()))
    assert "127.0.0.1" in text and "batch-1" in text
    assert "合成" not in text


def test_parse_accepts_valid_suggestions_and_exposes_data():
    result = parse_response(envelope({"suggestions": [suggestion()]}), scope())
    assert result.batch_id == "batch-1"
    assert result.suggestions[0].item_id == "doc-1"
    assert result.suggestions[0].evidence_ids == ("ev-1",)
    assert result.suggestions[0].data["category"] == "contract"
    assert parse_response(envelope({"suggestions": []}), scope()).suggestions == ()
    assert "contract" not in repr(result.suggestions[0])


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[]",
        b"{}",
        b'{"choices": []}',
        b'{"choices": [1]}',
        b'{"choices": [{"finish_reason": "stop"}]}',
        b'{"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]}',
        b'{"choices": [{"finish_reason": "tool_calls", "message": {"content": "{}"}}]}',
        b'{"choices": [{"finish_reason": "content_filter", "message": {"content": "{}"}}]}',
        b'{"choices": [{"finish_reason": null, "message": {"content": "{}"}}]}',
        b'{"choices": [{"finish_reason": [], "message": {"content": "{}"}}]}',
        b'{"choices": [{"finish_reason": {}, "message": {"content": "{}"}}]}',
        b'{"choices": [{"finish_reason": "stop", "message": {"content": "{}", "tool_calls": []}}]}',
        b'{"choices": [{"finish_reason": "stop", "message": {"content": "{}", "refusal": "no"}}]}',
        b'{"choices": [{"finish_reason": "stop", "message": {"content": []}}]}',
        b'{"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}',
        b"\xff\xfe",
        b'{"choices": [{"finish_reason": "stop", "message": {"content": "NaN"}}]}',
        b'{"choices": [{"finish_reason": "stop", "message": {"content": "1e999"}}]}',
    ],
)
def test_parse_rejects_malformed_envelopes(raw):
    with pytest.raises(InvalidResponse):
        parse_response(raw, scope())


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"suggestions": [], "suggestions": []}',
        {"suggestions": [suggestion(item_id="doc-9")]},
        {"suggestions": [suggestion(evidence_ids=["ev-9"])]},
        {"suggestions": [suggestion(evidence_ids=["ev-1", "ev-1"])]},
        {"suggestions": [suggestion(category="invoice")]},
        {"suggestions": [suggestion(confidence=True)]},
        {"suggestions": [suggestion(confidence="0.9")]},
        {"suggestions": [suggestion(confidence=float("nan"))]},
        {"suggestions": [suggestion(flags="a")]},
        {"suggestions": [suggestion(flags=[1])]},
        {"suggestions": [suggestion(extra=1)]},
        {"suggestions": [{key: value for key, value in suggestion().items() if key != "flags"}]},
        {"suggestions": {}},
        {"items": []},
        [],
    ],
)
def test_parse_rejects_out_of_contract_suggestions(content):
    with pytest.raises(InvalidResponse):
        parse_response(envelope(content), scope())


def test_request_module_exports_stable_prompt():
    assert "output_schema" in request.SYSTEM_PROMPT
