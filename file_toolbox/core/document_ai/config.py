"""AI 服务配置：只保存地址、模型、限额和凭据环境变量名，永不保存凭据值。

``to_dict``/``from_dict`` 是设置页（#199）唯一的配置序列化适配；未知键（包括任何
疑似凭据的键）一律拒绝。默认 ``enabled=False``，关闭时允许空白地址和模型。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Literal, cast
from urllib.parse import urlsplit

OutputMode = Literal["json_schema", "json"]
SETTINGS_KEY = "document_ai"
OUTPUT_MODES: tuple[OutputMode, ...] = ("json_schema", "json")
_TIMEOUT_RANGE = (1.0, 600.0)
_INPUT_RANGE = (1, 200_000)
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_MODEL_NAME = re.compile(r"[^\s\x00-\x1f\x7f]{1,200}")
_BOOL_KEYS = ("enabled", "allow_plain_http")


def validate_endpoint(url: object) -> str:
    """只接受 http(s) 基址，返回规范化形式：小写 scheme、无控制字符、无尾斜杠。

    拒绝用户信息、查询串和片段；规范化后再写回配置，保证展示的地址与实际请求一致。
    """
    if (
        not isinstance(url, str)
        or not url
        or any(ord(ch) <= 0x20 or ord(ch) > 0x7E for ch in url)
        or "\\" in url
    ):
        raise ValueError("服务地址须为不含控制字符、空白或非 ASCII 字符的 http(s) 基址")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("服务地址无效") from None
    if (
        parts.scheme not in {"http", "https"}
        or not host
        or port == 0
        or parts.query
        or parts.fragment
        or "?" in url
        or "#" in url
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("服务地址须为 http(s) 基址，不含用户信息、查询串或片段")
    return f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip("/")


@dataclass(frozen=True)
class ServiceConfig:
    enabled: bool = False
    endpoint: str = ""
    model: str = ""
    timeout_seconds: float = 30.0
    max_input_chars: int = 20_000
    output_mode: OutputMode = "json_schema"
    credential_env: str | None = None
    allow_plain_http: bool = False

    def __post_init__(self) -> None:
        for name in _BOOL_KEYS:
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} 须为布尔值")
        if not isinstance(self.endpoint, str) or not isinstance(self.model, str):
            raise ValueError("服务地址和模型须为字符串")
        if self.endpoint:
            object.__setattr__(self, "endpoint", validate_endpoint(self.endpoint))
        if self.model and not _MODEL_NAME.fullmatch(self.model):
            raise ValueError("model 须为 1–200 个非空白可见字符")
        if self.enabled and not (self.endpoint and self.model):
            raise ValueError("启用文档 AI 须配置服务地址和模型")
        if self.endpoint and self.plaintext_http and not self.allow_plain_http and self.enabled:
            raise ValueError("明文 HTTP 会暴露文档片段；须显式设置 allow_plain_http")
        if type(self.timeout_seconds) is not int and not isinstance(self.timeout_seconds, float):
            raise ValueError("timeout_seconds 须为数字")
        if isinstance(self.timeout_seconds, bool) or not (
            _TIMEOUT_RANGE[0] <= self.timeout_seconds <= _TIMEOUT_RANGE[1]
        ):
            raise ValueError("timeout_seconds 须在 1–600 秒之间")
        if type(self.max_input_chars) is not int or not (
            _INPUT_RANGE[0] <= self.max_input_chars <= _INPUT_RANGE[1]
        ):
            raise ValueError("max_input_chars 须为 1–200000 的整数")
        if self.output_mode not in OUTPUT_MODES:
            raise ValueError("output_mode 须为 json_schema 或 json")
        if self.credential_env is not None and (
            not isinstance(self.credential_env, str) or not _ENV_NAME.fullmatch(self.credential_env)
        ):
            raise ValueError("credential_env 须为显式环境变量名，不能是凭据值")

    @property
    def plaintext_http(self) -> bool:
        return self.endpoint.startswith("http://")

    @property
    def request_url(self) -> str:
        """实际访问的唯一目标；预览中展示。"""
        return f"{self.endpoint}/chat/completions"

    @property
    def models_url(self) -> str:
        return f"{self.endpoint}/models"

    def to_dict(self) -> dict[str, object]:
        """只含白名单字段；凭据值从不进入配置。"""
        return cast(dict[str, object], asdict(self))

    @classmethod
    def from_dict(cls, data: object) -> ServiceConfig:
        if not isinstance(data, dict):
            raise ValueError("文档 AI 配置须为对象")
        if data.keys() - cls.__dataclass_fields__.keys():
            raise ValueError("文档 AI 配置含未知键")
        return cls(**data)


__all__ = ["OUTPUT_MODES", "SETTINGS_KEY", "OutputMode", "ServiceConfig", "validate_endpoint"]
