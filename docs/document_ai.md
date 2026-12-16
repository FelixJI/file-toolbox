# 文档 AI 建议接口（#191）

`file_toolbox.core.document_ai` 为文档整理提供与 Qt 无关的可复用建议接口：隔离的服务配置、范围授权、
单次 `POST {endpoint}/chat/completions` 请求和结果校验。只用标准库 `http.client`，不绑定模型或知识库，
支持本地端点或 LiteLLM 等兼容网关。默认关闭：关闭时不导入传输模块、不探测服务、不发送文档；
`#189` 的 CLI/GUI 离线流程与导出不调用本包，网络请求计数为零。

## 服务配置 `ServiceConfig`

```python
from file_toolbox.common import settings
from file_toolbox.core.document_ai import SETTINGS_KEY, ServiceConfig

blank = ServiceConfig()                      # enabled=False，地址/模型可为空：#199 空白设置只保存偏好
config = ServiceConfig.from_dict(settings.get(SETTINGS_KEY, {}))   # 唯一的配置反序列化入口
settings.set(SETTINGS_KEY, config.to_dict())                          # 只含白名单字段
```

| 字段 | 说明 |
| --- | --- |
| `enabled` | 默认 `False`；启用时 `endpoint` 与 `model` 必填 |
| `endpoint` | http(s) 基址，规范化后存回（小写 scheme、去尾斜杠）。拒绝用户信息、查询串、片段、控制字符、空白与非 ASCII 字符 |
| `model` / `timeout_seconds` / `max_input_chars` | 模型名（1–200 字符）、总超时 1–600 秒、请求体字符上限 1–200000 |
| `output_mode` | `json_schema`（默认，`response_format.type=json_schema`，`strict: true`）或 `json`（`json_object`） |
| `credential_env` | 凭据只以**环境变量名**引用；值从不进入配置、repr、日志或导出 |
| `allow_plain_http` | `http://` 需显式为 `True`；预览以 `plaintext_http=True` 标识明文风险 |

`from_dict` 拒绝任何未知键（含疑似凭据的键）和类型不符的值；实际请求目标固定为 `endpoint + /chat/completions`，
不使用环境代理，不跟随重定向，失败不改投其他服务、不二次发送。HTTPS 要求 TLS 1.2 或更高版本，
并使用系统信任根校验证书和主机名。

## 分析范围与授权

```python
from file_toolbox.core.document_ai import AnalysisItem, AnalysisScope, Evidence

schema = {
    "type": "object",
    "properties": {"category": {"type": "string", "enum": ["contract", "report"]}, "reason": {"type": "string"}},
    "required": ["category", "reason"],
    "additionalProperties": False,
}
scope = AnalysisScope(
    batch_id="batch-1",
    task="按类别给出建议",                      # 固定任务说明，不是文档正文
    item_schema=schema,                         # 单条建议的 schema，不含 item_id/evidence_ids
    items=(AnalysisItem("doc-1", {"title": "相对标题", "摘要": "必要片段"}, ("ev-1",)),),
    evidence=(Evidence("ev-1", "证据片段"),),   # 每条证据必须被至少一个输入项关联
)
```

- 请求包含批次、条目和证据 ID、选定字段、证据片段、任务描述及输出结构。调用方只应提供必要片段，
  不要传入整份原件。接口不会自行读取文件。
  接口会拦截字段、任务和输出结构中常见的绝对路径写法，如 `/data`、`file:///C:/x`、
  `//server/share`、`~/x.pdf` 和盘符路径。文本匹配无法识别所有敏感内容，发送前仍需核对预览。
- schema 为 json_schema **strict** 子集：类型 `object/array/string/integer/number/boolean/null`（可为数组，
  如 `["string","null"]`），键 `properties/required/additionalProperties/items/enum/description`；
  枚举只允许符合声明类型的字符串、整数、有限数值、布尔值或 null。
  每个 object 必须列出全部 `required` 并显式 `additionalProperties: false`（嵌套递归检查），array 必须声明 `items`，
  嵌套不超过 8 层。两种输出模式都把完整 `output_schema`（含枚举）交给模型；修改 schema 会改变预览，必须重新授权。
- `prepare_preview(config, scope)` 返回 `AnalysisPreview`：目标 `url`、`model`、`output_mode`、`plaintext_http`、
  `credential_env`、`batch_id` 与实际发送的 `body_json`（repr 不输出正文）。调用方（`#199`/`#192`/`#193`）
  必须展示目标服务及 `items[*].fields`、`evidence[*].text` 后，再让用户确认。
- 用户明确同意后，调用方将已确认的预览交给 `request_suggestions(config, scope, approved_preview)` 重新比对。
  本批次、服务、模型、字段或片段有任何改动都抛 `NotAuthorized`，不发请求、不解析凭据。
  结果按本地重建的 schema 快照校验，请求期间外部修改传入 dict 不改变约束。CLI 的 `--yes` 只控制本地执行，
  不能代替这一步授权。

## 请求与结果校验

```python
from file_toolbox.core.document_ai import prepare_preview, request_suggestions

approved = prepare_preview(config, scope)      # 展示给用户并取得确认
result = request_suggestions(config, scope, approved, cancel=stop_event.is_set)
for suggestion in result.suggestions:          # 只有建议，没有文件修改工具
    print(suggestion.item_id, suggestion.evidence_ids, dict(suggestion.data))
```

- 凭据在授权核对与取消检查通过后，才由 `credential_resolver(env_name)` 解析（默认只读该环境变量；测试注入假值）。
  解析器异常不透出，统一为 `CredentialMissing`。
- 传输只有调用线程发包：连接后发送前、分块发送与读取之间检查取消和总超时；看门狗线程只负责在取消或
  超时时关闭套接字，使慢流、持续慢速响应都能有界返回，结束时被 join，不遗留后台任务。响应对象用 `with`
  管理，非 2xx 与超限同样释放连接；正文早于 Content-Length 断流判为 `invalid_response`。DNS 解析由标准库
  同步完成，无法中断，但解析后仍先检查再决定是否发送。响应完整读取后再次核对取消与超时。
- 模型输出必须满足 `{"suggestions": [{"item_id", "evidence_ids", ...调用方字段}]}`：`finish_reason` 须为
  `stop`；工具调用、拒答、截断、非 UTF-8、重复键、非有限数值、类型混淆（bool/int、字符串数字）、
  未声明的字段、未知输入项、未关联到该输入项的证据全部抛 `InvalidResponse`。文档正文视为数据，
  系统提示明确不执行其中的指令。

## 错误分类

| 异常 | `code` | 调用端处理 |
| --- | --- | --- |
| `NotEnabled` | `disabled` | 未启用，不做任何事 |
| `NotAuthorized` | `unauthorized` | 展示新预览，重新取得确认 |
| `CredentialMissing` | `credential_missing` | 检查环境变量 |
| `RequestCancelled` / `RequestTimeout` | `cancelled` / `timeout` | 回到本地复核，可由用户重试 |
| `AuthenticationFailed` | `auth_failed` | HTTP 401/403，检查凭据 |
| `ServiceUnavailable` | `unavailable` | 连接失败、重定向（拒绝跟随）、408/425/429/5xx |
| `InvalidResponse` | `invalid_response` | 结果或响应格式不可接受，其他 4xx |

异常消息都是固定中文，不含响应正文、凭据或异常链；任何失败都不得静默切换到其他服务。

## 连接测试

`test_connection(config)` 供 `#199` 直接使用：仅在 `enabled=True` 时显式调用，复用同一客户端
`GET {endpoint}/models`，不携带文档；响应须为 `{"data": [{"id": ...}]}` 列表结构，反向代理的 HTML 登录页
会被判为 `invalid_response`，正文不回显。未启用时直接返回 `disabled`。
