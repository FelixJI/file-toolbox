"""文档 AI 建议接口（#191）：隔离的服务配置、范围授权、单次请求与结果校验，与 Qt 无关。

默认关闭。关闭时不导入传输模块、不探测服务、不发送文档；见 docs/document_ai.md。
"""

from .batch import BatchLimits, BatchRequest, BatchResult, Status, run_batch
from .batch_cache import SuggestionCache, suggestion_key, suggestion_request
from .client import (
    Cancel,
    ConnectionTestResult,
    CredentialResolver,
    environment_credential,
    request_suggestions,
    test_connection,
)
from .config import OUTPUT_MODES, SETTINGS_KEY, OutputMode, ServiceConfig, validate_endpoint
from .errors import (
    AuthenticationFailed,
    CredentialMissing,
    DocumentAIError,
    InvalidResponse,
    NotAuthorized,
    NotEnabled,
    RequestCancelled,
    RequestTimeout,
    ServiceUnavailable,
    TemporaryServiceError,
)
from .request import (
    PROTOCOL_VERSION,
    SYSTEM_PROMPT,
    AnalysisPreview,
    build_request_body,
    prepare_preview,
)
from .scope import AnalysisItem, AnalysisScope, Evidence, response_schema, validate_scope
from .validation import Suggestion, Suggestions, parse_response

__all__ = [
    "OUTPUT_MODES",
    "SETTINGS_KEY",
    "PROTOCOL_VERSION",
    "SYSTEM_PROMPT",
    "AnalysisItem",
    "AnalysisPreview",
    "AnalysisScope",
    "AuthenticationFailed",
    "BatchLimits",
    "BatchRequest",
    "BatchResult",
    "Cancel",
    "ConnectionTestResult",
    "CredentialMissing",
    "CredentialResolver",
    "DocumentAIError",
    "Evidence",
    "InvalidResponse",
    "NotAuthorized",
    "NotEnabled",
    "OutputMode",
    "RequestCancelled",
    "RequestTimeout",
    "ServiceConfig",
    "ServiceUnavailable",
    "Suggestion",
    "SuggestionCache",
    "Suggestions",
    "TemporaryServiceError",
    "Status",
    "build_request_body",
    "environment_credential",
    "parse_response",
    "prepare_preview",
    "request_suggestions",
    "response_schema",
    "run_batch",
    "suggestion_key",
    "suggestion_request",
    "test_connection",
    "validate_endpoint",
    "validate_scope",
]
