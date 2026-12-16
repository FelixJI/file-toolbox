"""文档 AI 隔离包：空白/规范化配置、安全序列化、范围校验与 schema 子集（无网络）。"""

import pytest

from file_toolbox.core.document_ai import (
    AnalysisItem,
    AnalysisScope,
    Evidence,
    ServiceConfig,
    validate_endpoint,
)

TOKEN_ENV = "FT_DOC_AI_FAKE_TOKEN"
SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": ["contract", "report"]},
        "confidence": {"type": "number"},
        "note": {"type": "string", "description": "说明"},
    },
    "required": ["category", "confidence", "note"],
    "additionalProperties": False,
}


def config(**changes):
    base = {
        "enabled": True,
        "endpoint": "http://127.0.0.1:9/v1",
        "model": "fake-model",
        "allow_plain_http": True,
        "credential_env": TOKEN_ENV,
        "timeout_seconds": 2.0,
    }
    base.update(changes)
    return ServiceConfig(**base)


def scope(**changes):
    base = {
        "batch_id": "batch-1",
        "task": "按类别给出建议",
        "item_schema": SCHEMA,
        "items": (AnalysisItem("doc-1", {"title": "合成标题", "摘要": "合成片段"}, ("ev-1",)),),
        "evidence": (Evidence("ev-1", "合成证据片段"),),
    }
    base.update(changes)
    return AnalysisScope(**base)


def test_blank_config_defaults_to_disabled_and_round_trips():
    blank = ServiceConfig()
    assert blank.enabled is False and blank.endpoint == "" and blank.model == ""
    assert ServiceConfig.from_dict({}) == blank
    assert ServiceConfig.from_dict(blank.to_dict()) == blank
    assert set(blank.to_dict()) == set(ServiceConfig.__dataclass_fields__)


def test_endpoint_is_normalized_to_match_actual_request():
    raw = config(endpoint="HTTP://127.0.0.1:9/V1/", allow_plain_http=True)
    assert raw.endpoint == "http://127.0.0.1:9/V1"
    assert raw.plaintext_http is True
    assert raw.request_url == "http://127.0.0.1:9/V1/chat/completions"
    assert raw.models_url == "http://127.0.0.1:9/V1/models"
    assert ServiceConfig.from_dict(raw.to_dict()) == raw
    assert validate_endpoint("HTTPS://example.invalid/v1") == "https://example.invalid/v1"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://u:p@h/v1",
        "http://u@h/v1",
        "http://h/v1?x=1",
        "http://h/v1?",
        "http://h/v1#f",
        "\x00http://h",
        "\x1fhttp://h",
        "http://h\x1f",
        "http://h\t",
        "http://h/v1 ",
        "http://h\\x",
        "ftp://h",
        "http://",
        "http://h:abc",
        "http://h:0",
        "http://[::1",
        "",
    ],
)
def test_endpoint_rejects_userinfo_query_fragment_and_control_characters(endpoint):
    with pytest.raises(ValueError):
        config(endpoint=endpoint)


def test_plain_http_flag_only_required_when_enabled():
    with pytest.raises(ValueError, match="明文"):
        config(allow_plain_http=False)
    draft = ServiceConfig(enabled=False, endpoint="HTTP://h")
    assert draft.plaintext_http is True and not draft.enabled
    assert config(endpoint="https://h", allow_plain_http=False).plaintext_http is False


@pytest.mark.parametrize(
    "changes",
    [
        {"enabled": 1},
        {"allow_plain_http": "yes"},
        {"model": "has space"},
        {"model": ""},
        {"model": "x" * 201},
        {"timeout_seconds": True},
        {"timeout_seconds": 0.5},
        {"timeout_seconds": "30"},
        {"max_input_chars": True},
        {"max_input_chars": 0},
        {"output_mode": "text"},
        {"credential_env": "sk-abc"},
        {"credential_env": ""},
        {"credential_env": 1},
    ],
)
def test_config_field_type_checks(changes):
    with pytest.raises(ValueError):
        config(**changes)


def test_from_dict_rejects_unknown_keys_and_non_objects():
    for invalid in ({"endpoint": None}, {"model": []}, {"model": False}):
        with pytest.raises(ValueError, match="字符串"):
            ServiceConfig.from_dict(invalid)
    with pytest.raises(ValueError, match="未知键"):
        ServiceConfig.from_dict({"api_key": "SECRET", "enabled": False})
    with pytest.raises(ValueError, match="布尔"):
        ServiceConfig.from_dict({"enabled": "false"})
    with pytest.raises(ValueError):
        ServiceConfig.from_dict([])
    with pytest.raises(ValueError, match="凭据值"):
        config(credential_env="SECRET VALUE")


def test_scope_requires_unique_ids_and_linked_evidence():
    scope()
    with pytest.raises(ValueError, match="未关联"):
        scope(evidence=(Evidence("ev-1", "a"), Evidence("ev-2", "b")))
    with pytest.raises(ValueError, match="范围外"):
        scope(items=(AnalysisItem("doc-1", {"t": "x"}, ("ev-9",)),))
    with pytest.raises(ValueError, match="重复"):
        scope(
            items=(
                AnalysisItem("doc-1", {"t": "x"}, ("ev-1",)),
                AnalysisItem("doc-1", {"t": "y"}, ("ev-1",)),
            )
        )
    with pytest.raises(ValueError, match="重复"):
        scope(evidence=(Evidence("ev-1", "a"), Evidence("ev-1", "b")))
    with pytest.raises(ValueError):
        scope(items=())
    with pytest.raises(ValueError):
        scope(task="")


@pytest.mark.parametrize(
    "text",
    [
        "/data/x.pdf",
        "/任意",
        "标题 /data",
        "位置:C:\\Users\\a.docx",
        "路径:/home/u/x.pdf",
        "“/data”",
        "、/data",
        "|/data",
        "位置://server/share",
        "file:///C:/x",
        "~/x.pdf",
        "C:\\Users\\a",
        "D:/资料",
        "（D：/资料）",
        "\\\\server\\share",
        "\\Users\\x",
        "x\n/y",
    ],
)
def test_scope_rejects_absolute_paths(text):
    with pytest.raises(ValueError, match="绝对路径"):
        scope(items=(AnalysisItem("doc-1", {"title": text}, ("ev-1",)),))


@pytest.mark.parametrize(
    "text", ["km/h", "https://example.com/a/b", "2026/05/19", "3/4", "a/b", "是 / 否"]
)
def test_scope_allows_non_path_slashes(text):
    scope(items=(AnalysisItem("doc-1", {"title": text}, ("ev-1",)),))


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": "object", "properties": {}, "$ref": "#/x"},
        {"type": "object", "properties": {"a": {"type": "string", "pattern": "x"}}},
        {"type": "object", "properties": {"a": {"type": "any"}}},
        {"type": "object", "properties": {}, "required": ["a"]},
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True},
        {"type": "object", "properties": {"a": {"type": "string", "enum": []}}},
        {"type": "object", "properties": {"item_id": {"type": "string"}}},
        {"type": "array", "items": {"type": "integer"}},
    ],
)
def test_schema_subset_is_enforced(schema):
    with pytest.raises(ValueError):
        scope(item_schema=schema)


def test_scope_repr_hides_document_fields():
    text = repr(scope())
    assert "batch-1" in text
    assert "合成标题" not in text and "合成证据片段" not in text and "按类别" not in text
