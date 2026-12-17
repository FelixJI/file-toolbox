"""文档 AI 的固定错误分类；消息不含服务原始正文、凭据或异常链。"""

from __future__ import annotations


class DocumentAIError(Exception):
    """基类：``code`` 供调用方区分处理，``message`` 为固定中文说明。"""

    code = "error"
    default_message = "文档 AI 请求失败"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)

    @property
    def message(self) -> str:
        value = self.args[0] if self.args else self.default_message
        return value if isinstance(value, str) else self.default_message


class NotEnabled(DocumentAIError):
    code = "disabled"
    default_message = "文档 AI 未启用"


class NotAuthorized(DocumentAIError):
    code = "unauthorized"
    default_message = "分析范围、服务或模型与已授权预览不一致，须重新授权"


class CredentialMissing(DocumentAIError):
    code = "credential_missing"
    default_message = "未配置凭据环境变量或其值为空"


class RequestCancelled(DocumentAIError):
    code = "cancelled"
    default_message = "请求已取消"


class RequestTimeout(DocumentAIError):
    code = "timeout"
    default_message = "服务响应超时"


class AuthenticationFailed(DocumentAIError):
    code = "auth_failed"
    default_message = "服务拒绝凭据（HTTP 401/403）"


class ServiceUnavailable(DocumentAIError):
    code = "unavailable"
    default_message = "服务不可用"


class TemporaryServiceError(ServiceUnavailable):
    """服务明确返回可暂时退避的状态；不包括重定向和永久错误。"""


class InvalidResponse(DocumentAIError):
    code = "invalid_response"
    default_message = "服务返回了无法接受的结果"


__all__ = [
    "AuthenticationFailed",
    "CredentialMissing",
    "DocumentAIError",
    "InvalidResponse",
    "NotAuthorized",
    "NotEnabled",
    "RequestCancelled",
    "RequestTimeout",
    "ServiceUnavailable",
    "TemporaryServiceError",
]
