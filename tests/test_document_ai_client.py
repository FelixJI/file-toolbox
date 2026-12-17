"""文档 AI：本机模拟端点覆盖两种输出模式、畸形结果、超时、取消、脱敏与关闭零请求。"""

import json
import socket
import sys
import threading
import time
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import file_toolbox.core.document_ai as package
from file_toolbox.core.document_ai import (
    AnalysisItem,
    AnalysisScope,
    AuthenticationFailed,
    CredentialMissing,
    Evidence,
    InvalidResponse,
    NotAuthorized,
    NotEnabled,
    RequestCancelled,
    RequestTimeout,
    ServiceConfig,
    ServiceUnavailable,
    prepare_preview,
    request_suggestions,
)

check_connection = package.test_connection  # 不以 test_ 开头，避免被 pytest 收集

SECRET = "fake-token-SECRET-123"
SCHEMA = {
    "type": "object",
    "properties": {"category": {"type": "string", "enum": ["contract", "report"]}},
    "required": ["category"],
    "additionalProperties": False,
}
GOOD = {"suggestions": [{"item_id": "doc-1", "evidence_ids": ["ev-1"], "category": "contract"}]}
TRANSPORT = "file_toolbox.core.document_ai.transport"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self):
        state = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        state["requests"].append(
            (self.command, self.path, dict(self.headers), self.rfile.read(length))
        )
        script = state["chat"] if self.path.endswith("/chat/completions") else state["models"]
        result = script(self) if callable(script) else script
        if result is None:
            return  # 脚本已自行回复
        status, body, *rest = result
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
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _reply


def _good():
    return _with_category("contract")


def _with_category(category):
    good = json.loads(json.dumps(GOOD))
    good["suggestions"][0]["category"] = category
    message = {"finish_reason": "stop", "message": {"content": json.dumps(good)}}
    return 200, json.dumps({"choices": [message]}).encode()


@pytest.fixture
def endpoint():
    state = {"requests": [], "chat": _good(), "models": (200, b'{"data": []}')}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.state = state
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", state
    finally:
        server.shutdown()
        server.server_close()


def config(base, **changes):
    values = {
        "enabled": True,
        "endpoint": base,
        "model": "fake-model",
        "allow_plain_http": True,
        "credential_env": "FT_DOC_AI_FAKE_TOKEN",
        "timeout_seconds": 2.0,
    }
    values.update(changes)
    return ServiceConfig(**values)


def scope(text="合成证据片段"):
    return AnalysisScope(
        "batch-1",
        "按类别建议",
        deepcopy(SCHEMA),
        (AnalysisItem("doc-1", {"title": "合成标题"}, ("ev-1",)),),
        (Evidence("ev-1", text),),
    )


def resolver(calls):
    return lambda name: calls.append(name) or SECRET


def test_disabled_never_imports_transport_or_touches_network(endpoint, monkeypatch):
    _, state = endpoint
    calls = []
    monkeypatch.delitem(sys.modules, TRANSPORT, raising=False)  # 不依赖其他测试的导入顺序
    with pytest.raises(NotEnabled):
        request_suggestions(
            config(endpoint[0], enabled=False), scope(), None, credential_resolver=resolver(calls)
        )
    with pytest.raises(NotEnabled):
        prepare_preview(config(endpoint[0], enabled=False), scope())
    assert state["requests"] == [] and calls == [] and TRANSPORT not in sys.modules


def test_unauthorized_change_sends_nothing_and_never_resolves_credentials(endpoint):
    _, state = endpoint
    calls = []
    approved = prepare_preview(config(endpoint[0]), scope())
    with pytest.raises(NotAuthorized):
        request_suggestions(
            config(endpoint[0]), scope("改动"), approved, credential_resolver=resolver(calls)
        )
    assert state["requests"] == [] and calls == []


@pytest.mark.parametrize("mode", ["json_schema", "json"])
def test_both_output_modes_succeed_with_bearer_token(endpoint, mode):
    _, state = endpoint
    calls = []
    cfg = config(endpoint[0], output_mode=mode)
    result = request_suggestions(
        cfg, scope(), prepare_preview(cfg, scope()), credential_resolver=resolver(calls)
    )
    assert (
        result.suggestions[0].item_id == "doc-1"
        and result.suggestions[0].data["category"] == "contract"
    )
    method, path, headers, body = state["requests"][0]
    assert method == "POST" and path == "/v1/chat/completions" and calls == ["FT_DOC_AI_FAKE_TOKEN"]
    assert headers["Authorization"] == f"Bearer {SECRET}"
    payload = json.loads(body)
    assert payload["response_format"]["type"] == (
        "json_schema" if mode == "json_schema" else "json_object"
    )
    assert json.loads(payload["messages"][1]["content"])["items"][0]["evidence_ids"] == ["ev-1"]


def test_missing_credential_sends_nothing(endpoint):
    _, state = endpoint
    cfg = config(endpoint[0])
    with pytest.raises(CredentialMissing):
        request_suggestions(
            cfg, scope(), prepare_preview(cfg, scope()), credential_resolver=lambda name: ""
        )
    assert state["requests"] == []


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, AuthenticationFailed),
        (403, AuthenticationFailed),
        (500, ServiceUnavailable),
        (429, ServiceUnavailable),
        (400, InvalidResponse),
    ],
)
def test_http_errors_are_classified_without_echoing_body(endpoint, status, kind):
    _, state = endpoint
    state["chat"] = (status, b'{"error": "SECRET-BODY"}')
    cfg = config(endpoint[0])
    with pytest.raises(kind) as info:
        request_suggestions(
            cfg, scope(), prepare_preview(cfg, scope()), credential_resolver=resolver([])
        )
    assert "SECRET-BODY" not in str(info.value) and info.value.__cause__ is None
    assert info.value.__suppress_context__ and len(state["requests"]) == 1


def test_redirect_is_not_followed(endpoint):
    _, state = endpoint
    state["chat"] = (302, b"")
    cfg = config(endpoint[0])
    with pytest.raises(ServiceUnavailable, match="重定向"):
        request_suggestions(
            cfg, scope(), prepare_preview(cfg, scope()), credential_resolver=resolver([])
        )
    assert [request[1] for request in state["requests"]] == ["/v1/chat/completions"]


def test_timeout_and_cancel_return_promptly(endpoint):
    _, state = endpoint
    state["chat"] = (200, b"{}", 1.5)
    cfg = config(endpoint[0], timeout_seconds=1.0)
    approved = prepare_preview(cfg, scope())
    started = time.monotonic()
    with pytest.raises(RequestTimeout):
        request_suggestions(cfg, scope(), approved, credential_resolver=resolver([]))
    assert time.monotonic() - started < 1.4
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    started = time.monotonic()
    with pytest.raises(RequestCancelled):
        request_suggestions(
            cfg, scope(), approved, credential_resolver=resolver([]), cancel=flag.is_set
        )
    assert time.monotonic() - started < 1.2
    with pytest.raises(RequestCancelled):
        request_suggestions(
            cfg, scope(), approved, credential_resolver=resolver([]), cancel=lambda: True
        )
    assert len(state["requests"]) == 2


def test_connection_probe_sends_no_document_and_reports_classification(endpoint):
    _, state = endpoint
    assert check_connection(
        config(endpoint[0]), credential_resolver=resolver([])
    ) == package.ConnectionTestResult(True, "ok", "连接成功")
    method, path, headers, body = state["requests"][0]
    assert (method, path, body) == ("GET", "/v1/models", b"") and headers[
        "Authorization"
    ] == f"Bearer {SECRET}"
    state["models"] = (401, b"SECRET-BODY")
    result = check_connection(config(endpoint[0]), credential_resolver=resolver([]))
    assert result.ok is False and result.code == "auth_failed" and "SECRET" not in result.message
    # Windows 对本机关闭端口约 2 秒后才返回拒绝，给足够超时
    refused = check_connection(
        config("http://127.0.0.1:1/v1", timeout_seconds=10.0), credential_resolver=resolver([])
    )
    assert refused == package.ConnectionTestResult(False, "unavailable", "服务不可用")
    state["models"] = (200, b"<html><body>Please log in SECRET-BODY</body></html>")
    html = check_connection(config(endpoint[0]), credential_resolver=resolver([]))
    assert html.ok is False and html.code == "invalid_response" and "SECRET" not in html.message
    calls = []
    state["requests"].clear()
    disabled = check_connection(
        config(endpoint[0], enabled=False), credential_resolver=resolver(calls)
    )
    assert disabled == package.ConnectionTestResult(False, "disabled", "文档 AI 未启用")
    assert state["requests"] == [] and calls == []


def test_resolver_failures_and_precancel_never_send(endpoint):
    _, state = endpoint
    cfg = config(endpoint[0])
    approved = prepare_preview(cfg, scope())

    def broken(name):
        raise RuntimeError("SECRET-RESOLVER")

    with pytest.raises(CredentialMissing) as info:
        request_suggestions(cfg, scope(), approved, credential_resolver=broken)
    assert "SECRET" not in str(info.value) and info.value.__cause__ is None
    calls = []
    with pytest.raises(RequestCancelled):
        request_suggestions(
            cfg, scope(), approved, credential_resolver=resolver(calls), cancel=lambda: True
        )
    probe = check_connection(cfg, credential_resolver=resolver(calls), cancel=lambda: True)
    assert probe.code == "cancelled"
    assert state["requests"] == [] and calls == []


def test_response_is_validated_against_the_authorized_schema(endpoint):
    _, state = endpoint
    cfg = config(endpoint[0])
    mutable = scope()
    approved = prepare_preview(cfg, mutable)  # enum: [contract, report]

    def script(handler):
        mutable.item_schema["properties"]["category"]["enum"].append("invoice")  # 在途放宽
        return _with_category("invoice")

    state["chat"] = script
    with pytest.raises(InvalidResponse):
        request_suggestions(cfg, mutable, approved, credential_resolver=resolver([]))
    assert len(state["requests"]) == 1
    assert "invoice" not in state["requests"][0][3].decode()  # 发送的仍是授权时的枚举


def test_cancel_right_after_credential_resolution_reports_cancelled(endpoint):
    _, state = endpoint
    cfg = config(endpoint[0])
    approved = prepare_preview(cfg, scope())
    polls = []

    def cancel():  # 凭据解析前为 False，解析后变 True：不得因线程未启动而报 RuntimeError
        polls.append(1)
        return len(polls) > 1

    with pytest.raises(RequestCancelled):
        request_suggestions(cfg, scope(), approved, credential_resolver=resolver([]), cancel=cancel)
    assert state["requests"] == []
    _no_watchdog_left()


def test_body_truncated_before_content_length_is_rejected(endpoint):
    _, state = endpoint

    def truncated(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "100")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(b"{")  # 早于 Content-Length 断流

    state["chat"] = truncated
    cfg = config(endpoint[0])
    approved = prepare_preview(cfg, scope())
    with pytest.raises(InvalidResponse):
        request_suggestions(cfg, scope(), approved, credential_resolver=resolver([]))


def test_secret_never_appears_in_objects_or_environment_lookup(endpoint, monkeypatch):
    _, state = endpoint
    monkeypatch.setenv("FT_DOC_AI_FAKE_TOKEN", SECRET)
    cfg = config(endpoint[0])
    approved = prepare_preview(cfg, scope())
    result = request_suggestions(cfg, scope(), approved)
    state["chat"] = (500, b"SECRET-BODY")
    with pytest.raises(ServiceUnavailable) as info:
        request_suggestions(cfg, scope(), approved)
    for text in (
        repr(cfg),
        repr(approved),
        repr(result),
        str(info.value),
        repr(info.value),
        json.dumps(cfg.to_dict()),
    ):
        assert SECRET not in text


def _no_watchdog_left():
    assert not any(thread.name == "document-ai-watchdog" for thread in threading.enumerate())


def test_continuous_slow_stream_is_bounded_by_total_timeout(endpoint):
    _, state = endpoint

    def stream(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Connection", "close")  # 无 Content-Length，读到连接关闭
        handler.end_headers()
        try:
            for _ in range(100):  # 每 0.1 秒一字节，持续 10 秒
                handler.wfile.write(b" ")
                handler.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass

    state["chat"] = stream
    cfg = config(endpoint[0], timeout_seconds=1.0)
    approved = prepare_preview(cfg, scope())
    started = time.monotonic()
    with pytest.raises(RequestTimeout):
        request_suggestions(cfg, scope(), approved, credential_resolver=resolver([]))
    assert time.monotonic() - started < 2.0
    _no_watchdog_left()


def test_cancel_interrupts_stalled_tls_handshake():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    cancelled, release = threading.Event(), threading.Event()
    cancelled_at = None

    def hold():  # 接受 TCP 连接后不回应 ClientHello
        nonlocal cancelled_at
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(5.0)
            if conn.recv(1):
                # 只计取消响应时间，排除信号发出前的系统证书加载和建连。
                cancelled_at = time.monotonic()
                cancelled.set()
                release.wait(5)

    peer = threading.Thread(target=hold, daemon=True)
    peer.start()
    cfg = config(f"https://127.0.0.1:{listener.getsockname()[1]}/v1", timeout_seconds=2.0)
    approved = prepare_preview(cfg, scope())
    try:
        with pytest.raises(RequestCancelled):
            request_suggestions(
                cfg, scope(), approved, credential_resolver=resolver([]), cancel=cancelled.is_set
            )
        assert cancelled.is_set() and cancelled_at is not None
        assert time.monotonic() - cancelled_at < 1.5
        _no_watchdog_left()
    finally:
        release.set()
        listener.close()
        peer.join(5)


def test_cancel_during_connect_delay_never_sends_document(endpoint, monkeypatch):
    _, state = endpoint
    real_getaddrinfo = socket.getaddrinfo

    def slow_dns(*args, **kwargs):
        time.sleep(0.5)  # 受控连接延迟，模拟 DNS 等待（标准库不可中断）
        return real_getaddrinfo(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow_dns)
    flag = threading.Event()
    threading.Timer(0.2, flag.set).start()
    cfg = config(endpoint[0], timeout_seconds=3.0)
    approved = prepare_preview(cfg, scope())
    with pytest.raises(RequestCancelled):
        request_suggestions(
            cfg, scope(), approved, credential_resolver=resolver([]), cancel=flag.is_set
        )
    time.sleep(0.6)  # 等服务端确认没有任何请求到达
    assert state["requests"] == []
    _no_watchdog_left()


def test_cancel_after_response_completed_is_still_reported(endpoint):
    _, state = endpoint
    responded = threading.Event()
    state["chat"] = lambda handler: responded.set() or _good()
    cfg = config(endpoint[0])
    approved = prepare_preview(cfg, scope())
    with pytest.raises(RequestCancelled):
        request_suggestions(
            cfg, scope(), approved, credential_resolver=resolver([]), cancel=responded.is_set
        )
    assert len(state["requests"]) == 1
    _no_watchdog_left()
