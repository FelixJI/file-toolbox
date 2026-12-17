"""#195 本地按需适配器的协议模拟：MinerU /file_parse 与 TEI /embed 用本机模拟端点覆盖契约。

只验证协议形状、授权、分组与结果校验，不代表真实模型质量（见 docs/document_ai.md）。
"""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from file_toolbox.core.document_ai import (
    FORM_FIELDS,
    UPLOAD_ALIAS,
    InvalidResponse,
    MinerUConfig,
    NotAuthorized,
    NotEnabled,
    ParsedDocument,
    RequestCancelled,
    RequestTimeout,
    ServiceUnavailable,
    TeiConfig,
    parse_content_list,
    parse_embeddings,
    prepare_embed_preview,
    prepare_parse_preview,
    request_embeds,
)
from file_toolbox.core.document_ai.mineru import (
    MAX_UPLOAD_BYTES,
    _request_parse,
    build_upload,
    html_to_text,
)
from file_toolbox.core.document_ai.tei import (
    MAX_INPUTS_PER_REQUEST,
    EmbedText,
    cosine,
)

SHA = "a" * 64
TRANSPORT = "file_toolbox.core.document_ai.transport"


def _content(*elements: object) -> bytes:
    """官方 3.4.5 get_infer_result 回环：content_list 是整份文件的 JSON 字符串（对象数组）。"""
    return json.dumps(
        {
            "version": "3.4.5",
            "backend": "pipeline",
            "results": {
                "document": {"content_list": json.dumps(list(elements), ensure_ascii=False)}
            },
        }
    ).encode()


def _content_array(*elements: object, as_strings: bool = False) -> bytes:
    """兼容格式：直接返回数组（元素为对象或 JSON 字符串）。"""
    items = [json.dumps(e) for e in elements] if as_strings else list(elements)
    return json.dumps(
        {
            "version": "3.4.5",
            "backend": "pipeline",
            "results": {"document": {"content_list": items}},
        }
    ).encode()


def _good_content() -> bytes:
    return _content(
        {"type": "text", "page_idx": 0, "text": "供应商应在 24 小时内响应"},
        {"type": "image", "page_idx": 0, "img_path": "images/1.jpg", "image_caption": ["图"]},
        {
            "type": "table",
            "page_idx": 2,
            "table_body": "<table><tr><td>费用</td><td>USD 500/天</td></tr><tr><td>税率</td><td>15%</td></tr></table>",
            "table_caption": ["表 1"],
        },
    )


def _vector(text: str) -> list[float]:
    return {"同": [1.0, 0.0], "异": [0.0, 1.0]}.get(text[:1], [1.0, 1.0])


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self):
        state = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        state["requests"].append((self.command, self.path, dict(self.headers), body))
        if self.path.endswith("/file_parse"):
            script = state["mineru"]
        elif self.path.endswith("/embed"):
            script = state["embed"]
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status, payload, *rest = script(self, body) if callable(script) else script
        if rest:
            time.sleep(rest[0])
        if status == 302:
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _reply


def _embed_ok(handler, body):
    inputs = json.loads(body)["inputs"]
    assert json.loads(body)["truncate"] is False
    return 200, json.dumps([_vector(text) for text in inputs]).encode()


@pytest.fixture
def endpoint():
    state = {"requests": [], "mineru": (200, _good_content()), "embed": _embed_ok}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.state = state
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", state
    finally:
        server.shutdown()
        server.server_close()


def mineru(base: str, **changes) -> MinerUConfig:
    values = {
        "enabled": True,
        "endpoint": base,
        "allow_plain_http": True,
        "timeout_seconds": 2.0,
    }
    values.update(changes)
    return MinerUConfig(**values)


def tei(base: str, **changes) -> TeiConfig:
    values = {"enabled": True, "endpoint": base, "allow_plain_http": True, "timeout_seconds": 2.0}
    values.update(changes)
    return TeiConfig(**values)


def texts(*values: str) -> list[EmbedText]:
    return [EmbedText(f"t{i}", f"doc{i}.txt", value) for i, value in enumerate(values)]


# ---------------------------------------------------------------------- MinerU


def test_mineru_disabled_or_unauthorized_sends_nothing(endpoint):
    url, state = endpoint
    data = b"%PDF-1.4 synthetic"
    approved = prepare_parse_preview(mineru(url), len(data), SHA)
    with pytest.raises(NotEnabled):
        prepare_parse_preview(mineru(url, enabled=False), len(data), SHA)
    with pytest.raises(NotEnabled):
        _request_parse(mineru(url, enabled=False), approved, data)
    with pytest.raises(NotAuthorized):
        _request_parse(mineru(url), approved, data + b"x")  # 大小与预览不符
    with pytest.raises(NotAuthorized):
        _request_parse(mineru(url, timeout_seconds=3.0), approved, data)  # 配置已变
    with pytest.raises(RequestCancelled):
        _request_parse(mineru(url), approved, data, cancel=lambda: True)  # 已取消
    assert state["requests"] == []


def test_mineru_preview_requires_fingerprint_size_and_explicit_http(endpoint):
    url, _ = endpoint
    with pytest.raises(ValueError):
        prepare_parse_preview(mineru(url), 10, None)
    with pytest.raises(ValueError):
        prepare_parse_preview(mineru(url), 0, SHA)
    with pytest.raises(ValueError):
        prepare_parse_preview(mineru(url, max_upload_bytes=5), 10, SHA)
    with pytest.raises(ValueError):
        MinerUConfig(enabled=True, endpoint=url)  # 明文 HTTP 须显式允许
    with pytest.raises(ValueError):
        MinerUConfig(enabled=True)  # 无内置地址
    with pytest.raises(ValueError):
        MinerUConfig(max_upload_bytes=MAX_UPLOAD_BYTES + 1)
    lines = prepare_parse_preview(mineru(url), 1234, SHA).describe()
    assert any(url + "/file_parse" in line for line in lines)
    assert any("1,234 字节" in line and UPLOAD_ALIAS in line for line in lines)
    assert all(name not in "".join(lines) for name in (r"C:\\", "/home/"))


def test_mineru_upload_contract_and_derived_blocks(endpoint):
    url, state = endpoint
    data = b"%PDF-1.4 synthetic bytes"
    approved = prepare_parse_preview(mineru(url), len(data), SHA)
    document = _request_parse(mineru(url), approved, data)
    assert isinstance(document, ParsedDocument)
    assert document.extractor == "mineru/3.4.5/pipeline" and document.pages == 3
    assert [(b.page, b.kind, b.text) for b in document.blocks] == [
        (1, "text", "供应商应在 24 小时内响应"),
        (3, "table", "费用 | USD 500/天\n税率 | 15%"),
    ]
    assert document.issues == ("skipped_elements:1",)
    method, path, headers, body = state["requests"][0]
    assert method == "POST" and path == "/file_parse"
    assert headers["User-Agent"] == "file-toolbox-document-ai"
    assert headers["Accept"] == "application/json"
    match = re.fullmatch(r"multipart/form-data; boundary=(\S+)", headers["Content-Type"])
    assert match and f"--{match[1]}--".encode() in body
    text = body.decode("latin-1")
    for name, value in FORM_FIELDS:
        assert f'name="{name}"\r\n\r\n{value}\r\n' in text
    assert f'name="files"; filename="{UPLOAD_ALIAS}"' in text
    assert "Content-Type: application/pdf" in text and data.decode("latin-1") in text
    assert b"\\" not in body.replace(data, b"")  # 正文不含任何路径


def test_mineru_rejects_redirect_and_malformed_payloads(endpoint):
    url, state = endpoint
    data = b"%PDF-1.4"
    approved = prepare_parse_preview(mineru(url), len(data), SHA)
    cases = [
        (302, b""),  # 重定向
        (500, b""),
        (200, b"not json"),
        (200, b'{"version": "3.4.5"}'),
        (200, _content({"type": "text", "page_idx": -1, "text": "x"})),
        (200, _content({"type": "text", "page_idx": True, "text": "x"})),
        (200, _content({"type": "text", "text": "x"})),
        (200, _content({"type": "table", "page_idx": 0})),
        (
            200,
            b'{"version": "", "backend": "pipeline", "results": {"document": {"content_list": []}}}',
        ),
    ]
    for index, (status, payload) in enumerate(cases):
        state["mineru"] = (status, payload)
        with pytest.raises((ServiceUnavailable, InvalidResponse)):
            _request_parse(mineru(url), approved, data)
        assert len(state["requests"]) == index + 1  # 失败不重试
    state["mineru"] = (200, _content({"type": "text", "page_idx": 0, "text": 5}))
    with pytest.raises(InvalidResponse):
        _request_parse(mineru(url), approved, data)
    state["mineru"] = (200, _content("not an object"))
    with pytest.raises(InvalidResponse):
        _request_parse(mineru(url), approved, data)
    state["mineru"] = (
        200,
        b'{"version": "1", "backend": "pipeline", "results": {"document": {"content_list": "not json"}}}',
    )
    with pytest.raises(InvalidResponse):
        _request_parse(mineru(url), approved, data)


def test_mineru_accepts_object_arrays_as_compatibility_formats(endpoint):
    url, state = endpoint
    approved = prepare_parse_preview(mineru(url), 4, SHA)
    for raw in (
        _content_array({"type": "text", "page_idx": 1, "text": "对象数组"}),
        _content_array({"type": "text", "page_idx": 1, "text": "字符串数组"}, as_strings=True),
    ):
        state["mineru"] = (200, raw)
        document = _request_parse(mineru(url), approved, b"%PDF")
        assert document.blocks[0].page == 2 and document.issues == ()
    state["mineru"] = (200, _content_array("not an object"))
    with pytest.raises(InvalidResponse):
        _request_parse(mineru(url), approved, b"%PDF")
    with pytest.raises(InvalidResponse):
        parse_content_list(b"{}")


def test_mineru_backend_mismatch_is_flagged(endpoint):
    url, state = endpoint
    state["mineru"] = (
        200,
        json.dumps(
            {
                "version": "3.4.5",
                "backend": "vlm",
                "results": {
                    "document": {
                        "content_list": json.dumps(
                            [{"type": "text", "page_idx": 1, "text": "对象"}]
                        )
                    }
                },
            }
        ).encode(),
    )
    approved = prepare_parse_preview(mineru(url), 4, SHA)
    document = _request_parse(mineru(url), approved, b"%PDF")
    assert document.blocks[0].page == 2 and document.issues == ("backend_mismatch:vlm",)
    with pytest.raises(InvalidResponse):  # results 为空对象：没有 content_list
        parse_content_list(b'{"version": "1", "backend": "pipeline", "results": {}}')
    with pytest.raises(InvalidResponse):
        parse_content_list(b"{}")


def test_html_to_text_only_collects_characters_and_never_references():
    html = (
        "<table><tr><th>项</th><th>值 &amp; 单位</th></tr>"
        '<tr><td><a href="http://evil.invalid/x">费用</a></td>'
        '<td><img src="http://evil.invalid/y.png">500&nbsp;USD<script>alert(1)</script></td></tr></table>'
    )
    assert html_to_text(html) == "项 | 值 & 单位\n费用 | 500 USD"
    assert "evil" not in html_to_text(html)
    assert html_to_text("<p>落款：<br/>甲方</p>") == "落款：\n甲方"


def test_build_upload_boundary_never_collides():
    body, headers = build_upload(b"--file-toolbox-collide\r\nxx")
    boundary = re.search(r"boundary=(\S+)", headers["Content-Type"])[1]
    marker = f"--{boundary}".encode()
    # 7 个表单字段 + 文件字段各一次起始定界，结尾一次；原件里的相似串不会成为定界符
    assert body.count(marker) == len(FORM_FIELDS) + 2
    assert b"--file-toolbox-collide\r\nxx" in body and body.endswith(marker + b"--\r\n")


# ---------------------------------------------------------------------- TEI


def test_tei_disabled_or_unauthorized_sends_nothing(endpoint):
    url, state = endpoint
    approved = prepare_embed_preview(tei(url), texts("同义改写一", "同义改写二"))
    with pytest.raises(NotEnabled):
        prepare_embed_preview(tei(url, enabled=False), texts("同义改写一"))
    with pytest.raises(NotEnabled):
        request_embeds(tei(url, enabled=False), approved)
    with pytest.raises(NotAuthorized):
        request_embeds(tei(url, timeout_seconds=3.0), approved)  # 配置已变
    with pytest.raises(RequestCancelled):
        request_embeds(tei(url), approved, cancel=lambda: True)  # 已取消不发送
    tampered = type(approved)(approved.groups[:-1], approved.chars)
    with pytest.raises(NotAuthorized):
        request_embeds(tei(url), tampered)
    assert state["requests"] == []


def test_tei_groups_are_bounded_and_body_is_exact(endpoint):
    url, state = endpoint
    many = texts(*(["同义改写文本"] * (MAX_INPUTS_PER_REQUEST * 2 + 3)))
    approved = prepare_embed_preview(tei(url), many)
    assert [len(group.text_ids) for group in approved.groups] == [16, 16, 3]
    assert all(group.url == url + "/embed" and group.plaintext_http for group in approved.groups)
    lines = approved.describe()
    assert any("3 次串行请求" in line for line in lines)
    assert any("doc0.txt" in line for line in lines)  # 标签只在本地显示
    vectors = request_embeds(tei(url), approved)
    assert len(vectors) == len(many) and vectors["t0"] == (1.0, 0.0)
    assert len(state["requests"]) == 3
    for method, path, headers, body in state["requests"]:
        assert method == "POST" and path == "/embed"
        assert headers["Content-Type"] == "application/json"
        assert headers["User-Agent"] == "file-toolbox-document-ai"
        sent = json.loads(body)
        assert set(sent) == {"inputs", "truncate"} and sent["truncate"] is False
        assert all("doc" not in text for text in sent["inputs"])  # 不发送标签/文件名


def test_tei_rejects_text_with_paths_duplicates_and_empty(endpoint):
    url, _ = endpoint
    with pytest.raises(ValueError):
        EmbedText("t0", "x", r"C:\Users\someone\secret.txt 的内容")
    with pytest.raises(ValueError):
        EmbedText("t0", "x", "")
    with pytest.raises(ValueError):
        EmbedText("t0", "x", "字" * 2001)
    with pytest.raises(ValueError):
        prepare_embed_preview(tei(url), [EmbedText("t0", "x", "甲"), EmbedText("t0", "y", "乙")])
    assert prepare_embed_preview(tei(url), []).groups == ()  # 空计划：不发请求、不报错
    with pytest.raises(ValueError):
        TeiConfig(enabled=True, endpoint=url)  # 明文 HTTP 须显式允许
    assert prepare_embed_preview(tei(url), texts("同义改写一")).groups[0].body_json == (
        '{"inputs": ["同义改写一"], "truncate": false}'
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"[]",
        b"[[1.0, 0.0]]",  # 长度不足
        b"[[1.0, 0.0], [1.0]]",  # 维度不一致
        b'[[1.0, "0"], [1.0, 1.0]]',
        b"[[NaN, 0.0], [1.0, 1.0]]",
        b"[[Infinity, 0.0], [1.0, 1.0]]",
        b"[[0.0, 0.0], [1.0, 1.0]]",
        b"[[null], [1.0]]",
        b"[[], []]",
        b"[[true], [1.0]]",
        b"not json",
    ],
)
def test_tei_validates_vector_contract(endpoint, payload):
    url, state = endpoint
    state["embed"] = (200, payload)
    approved = prepare_embed_preview(tei(url), texts("甲", "乙"))
    with pytest.raises(InvalidResponse):
        request_embeds(tei(url), approved)
    assert parse_embeddings(b"[[1, 2], [3, 4]]", 2) == ((1.0, 2.0), (3.0, 4.0))  # 整数可接受


def test_tei_failure_is_not_retried_and_maps_to_fixed_errors(endpoint):
    url, state = endpoint
    many = texts(*(["同义改写文本"] * (MAX_INPUTS_PER_REQUEST + 1)))
    approved = prepare_embed_preview(tei(url), many)
    state["embed"] = (503, b"")
    with pytest.raises(ServiceUnavailable):
        request_embeds(tei(url), approved)
    assert len(state["requests"]) == 1  # 首败即停：第二组不再发送，retries=0
    state["embed"] = (302, b"")
    with pytest.raises(ServiceUnavailable):
        request_embeds(tei(url), approved)
    assert len(state["requests"]) == 2  # 每次都是首败即停，重定向不跟随也不重试


def test_tei_cancel_and_timeout_are_fixed_errors(endpoint):
    url, state = endpoint
    approved = prepare_embed_preview(tei(url), texts("同义改写一", "同义改写二"))

    def slow(handler, body):
        return 200, b"[[1.0, 0.0], [1.0, 0.0]]", 5.0

    state["embed"] = slow
    with pytest.raises((RequestTimeout, ServiceUnavailable)):
        request_embeds(tei(url), approved, cancel=lambda: False)

    calls = []
    before = len(state["requests"])
    with pytest.raises(RequestCancelled):
        request_embeds(tei(url), approved, cancel=lambda: calls.append(1) or True)
    assert calls == [1] and len(state["requests"]) == before  # 发送前检查一次即停，未发请求


def test_tei_identical_groups_keep_their_own_ids_and_dimensions_must_match(endpoint):
    url, state = endpoint
    many = texts(*(["同义改写文本"] * (MAX_INPUTS_PER_REQUEST * 2)))  # 两组正文完全相同
    approved = prepare_embed_preview(tei(url), many)
    assert len(approved.groups) == 2
    vectors = request_embeds(tei(url), approved)
    assert set(vectors) == {item.text_id for item in many}  # 后组的编号不会丢失
    assert len(state["requests"]) == 2
    dimensions = [
        (200, json.dumps([[1.0, 0.0]] * MAX_INPUTS_PER_REQUEST).encode()),
        (200, json.dumps([[1.0, 0.0, 0.0]] * MAX_INPUTS_PER_REQUEST).encode()),
    ]
    state["embed"] = lambda handler, body: dimensions.pop(0)
    with pytest.raises(InvalidResponse):
        request_embeds(tei(url), approved)
    assert prepare_embed_preview(tei(url), []).groups == ()
    assert request_embeds(tei(url), prepare_embed_preview(tei(url), [])) == {}
    with pytest.raises(ValueError):  # 请求次数超限
        prepare_embed_preview(tei(url), texts(*(["同"] * (MAX_INPUTS_PER_REQUEST * 33))))


def test_cosine_is_stable_for_extreme_magnitudes():
    assert cosine([1e300, 0.0], [1e300, 0.0]) == 1.0
    assert cosine([1e-300, 0.0], [1e-300, 0.0]) == 1.0
    assert cosine([1e300, 1e-300], [1e-300, 1e300]) == 0.0
    assert abs(cosine([3.0, 4.0], [4.0, 3.0]) - 0.96) < 1e-9
    with pytest.raises(ValueError):
        cosine([0.0, 0.0], [1.0, 0.0])
    with pytest.raises(ValueError):
        cosine([float("inf"), 0.0], [1.0, 0.0])
    with pytest.raises(InvalidResponse):
        parse_embeddings(json.dumps([[10**400, 0.0]]).encode(), 1)  # 超长整数
    with pytest.raises(InvalidResponse):
        parse_embeddings(b"[[1e400, 0.0]]", 1)  # 溢出为 inf
