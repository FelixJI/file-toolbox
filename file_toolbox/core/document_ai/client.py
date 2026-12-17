"""可复用入口：预览 → 用户确认 → 单次请求。默认关闭时不导入传输模块、不探测、不发送。

凭据只在授权核对（及取消检查）通过后，由显式环境变量名经 ``credential_resolver`` 解析；
解析器异常不透出，凭据不进入任何返回对象、异常或 repr。
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

from .config import ServiceConfig
from .errors import (
    AuthenticationFailed,
    CredentialMissing,
    DocumentAIError,
    InvalidResponse,
    NotAuthorized,
    NotEnabled,
    RequestCancelled,
    ServiceUnavailable,
    TemporaryServiceError,
)
from .request import AnalysisPreview, prepare_preview
from .scope import AnalysisScope
from .validation import Suggestions, parse_model_list, parse_response

Cancel = Callable[[], bool]
CredentialResolver = Callable[[str], str | None]
_MAX_RESPONSE_BYTES = 1_000_000
_USER_AGENT = "file-toolbox-document-ai"


@dataclass(frozen=True)
class ConnectionTestResult:
    ok: bool
    code: str
    message: str


def environment_credential(name: str) -> str | None:
    """默认解析器：只读显式命名的环境变量，不探测其他来源。"""
    value = os.environ.get(name)
    return value if value and value.strip() else None


def _guard(
    config: ServiceConfig, cancel: Cancel | None, resolver: CredentialResolver
) -> str | None:
    """未启用、已取消时不解析凭据；解析器异常只给固定分类。"""
    if not config.enabled:
        raise NotEnabled() from None
    if cancel is not None and cancel():
        raise RequestCancelled() from None
    if config.credential_env is None:
        return None
    try:
        token = resolver(config.credential_env)
    except Exception:
        raise CredentialMissing("凭据解析失败；请检查环境变量") from None
    if token is None or not isinstance(token, str) or not token.strip():
        raise CredentialMissing() from None
    return token


def _headers(token: str | None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _check_status(status: int) -> None:
    if status == 200:
        return
    if status in (401, 403):
        raise AuthenticationFailed() from None
    if 300 <= status < 400:
        raise ServiceUnavailable("服务返回重定向；已拒绝跟随") from None
    if status in (408, 425, 429, 500, 502, 503, 504):
        raise TemporaryServiceError(f"服务不可用（HTTP {status}）") from None
    if status >= 500:
        raise ServiceUnavailable(f"服务不可用（HTTP {status}）") from None
    raise InvalidResponse(f"服务拒绝请求格式（HTTP {status}）") from None


def _send(
    config: ServiceConfig,
    url: str,
    method: str,
    body: bytes | None,
    token: str | None,
    cancel: Cancel | None,
) -> tuple[int, bytes]:
    from .transport import exchange  # 懒加载：仅在启用、授权与取消检查通过后导入客户端

    return exchange(
        url,
        method=method,
        body=body,
        headers=_headers(token),
        timeout=config.timeout_seconds,
        cancel=cancel,
        max_bytes=_MAX_RESPONSE_BYTES,
    )


def request_suggestions(
    config: ServiceConfig,
    scope: AnalysisScope,
    approved_preview: AnalysisPreview,
    *,
    cancel: Cancel | None = None,
    credential_resolver: CredentialResolver = environment_credential,
) -> Suggestions:
    """发送一次已授权的预览；结果按授权时的 schema 快照校验，任何失败都不改投、不重发。"""
    if not config.enabled:
        raise NotEnabled() from None
    preview = prepare_preview(config, scope)
    if preview != approved_preview:
        raise NotAuthorized() from None
    token = _guard(config, cancel, credential_resolver)
    status, raw = _send(
        config, preview.url, "POST", preview.body_json.encode("utf-8"), token, cancel
    )
    _check_status(status)
    return parse_response(raw, preview.scope)  # 本地重建的快照，不信任外部对象里的可变映射


def test_connection(
    config: ServiceConfig,
    *,
    cancel: Cancel | None = None,
    credential_resolver: CredentialResolver = environment_credential,
) -> ConnectionTestResult:
    """显式、无文档的连接测试（GET /models）；仅在启用后调用，复用同一客户端，不回显正文。"""
    try:
        token = _guard(config, cancel, credential_resolver)
        status, raw = _send(config, config.models_url, "GET", None, token, cancel)
        _check_status(status)
        parse_model_list(raw)
    except DocumentAIError as error:
        return ConnectionTestResult(False, error.code, error.message)
    return ConnectionTestResult(True, "ok", "连接成功")


__all__ = [
    "Cancel",
    "ConnectionTestResult",
    "CredentialResolver",
    "environment_credential",
    "request_suggestions",
    "test_connection",
]
