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

## 候选关系与条款解释（#193）

桌面端[比较两份材料](document_batch_export.md#比较两份材料)时，先展示本地逐项差异。用户可选用模型解释同版不同格式、修订替代候选、主件与补充、同模板独立业务，或保留无法判断的结论。发送范围限于选中的一对，可能包含相对路径、分组状态和正文片段。超出预算时缩短上下文和片段，并列明截断范围。即使缩减后仍超限也不会发送。

`A0` 与 `B0` 表示概况。每条变化需引用同一序号的两侧原文，如 `A2` 与 `B2`。无效编号、方向错误或混用不同片段都要人工核实。数值和高亮核对只辅助定位，阅读时仍须核对原句、单位、责任主体和否定词。模型漏报不会删除本地差异。

请求前后及采纳前会检查文件类型、大小和修改时间。保留时间戳且大小相同的替换可能无法通过这些状态发现，导出执行时仍按扫描指纹校验。重新扫描会关闭旧对话框。人工决定变化后，要重新预览才能再次发送。

## 文档整理建议（#192）

`file_toolbox.core.document_batch.suggestions` 在 #191 接口之上实现文档整理的建议闭环，与 Qt 无关，
CLI（`document-batch --ai-*`）与 GUI 复核页共用同一套范围、核对与持久化逻辑，#194 可直接复用。

### 范围：只为显式选中的文件

- `build_scope(roots, report, config, selection, mode, service)` 只处理用户显式选中的来源；没有选择就
  拒绝请求。`mode` 按字段逐个过滤：`empty`（仅补空字段）只请求缺失的字段，`conflicts`（仅处理冲突）
  只请求规则值互相矛盾的字段，已有项目、年度的文件仍可只补编号；`selected` 请求全部字段。
  未请求的字段即使模型返回也在本地丢弃。
- 预算按 `max_input_chars` 以**实际序列化后的请求体**计算（含两份输出 schema、JSON 转义与条目/证据
  包装，与 `prepare_preview` 共用同一个序列化函数）：先用不带正文的条目算基本请求大小，放不下时在读取
  任何文件之前就报错（全选几千份也不会先把全部文件提取进内存）；每个文件只提取一次，超限时只在
  已提取的片段上离线缩减采样（期间同样响应取消），不再读文件、不联网重试；每个文件 200–3000 字符。
  放不下每个文件最少的正文采样时，直接报错并提示减少选中文件或提高上限。文本按标题、首页、
  签署、目录分节采样；PDF 先把每一页拆成不超过 240 字的块再采样，首页不再是整页一块，中间页按预算
  顺序进入，正文剩余预算用“正文补足”从文首向后补齐，签署段从文末向前取并保留结尾，长页不会饿死
  首页与签署预算。实际采样范围与完整片段都会出现在发送预览里。
- `PreparedScope.items` 中的每个 `SampledItem` 记录扫描得到的大小与修改时间快照，并带有当前分类、
  已有人工/规则字段（`existing`）和分类依据（`manual` / `rule` / `default`）。
- 发给模型的候选分类（`known_categories`）只由缺省/补充协议分类、**选中文件**的人工分类与规则分类字段
  组成，不从任何未选文件取值（目录名、项目名、其他文件的人工分类都不会外发）；数量上限只截断这份
  清单，文件自身的规则分类无论是否在清单内都算已有分类，模型给出不同分类只能待核实。

### 发送前后核对输入

`request_checked(service, prepared, preview, roots)` 是 CLI/GUI 共用的发送入口：发出前与结果返回后都按
扫描快照（大小、修改时间、普通文件）核对每个请求项，不重复计算 hash。任一文件在期间被改写、替换、
删除或变成链接即抛 `InputsChanged`，本次建议整份丢弃并提示重新扫描；服务在处理时改写文件也不会被
当成“可采纳”显示。`changed_input(roots, prepared)` 可单独用于检查。

### 逐字段证据与状态

模型须在 `field_evidence` 中按字段引用支撑它的证据块（`<item_id>-b<序号>`）。本地核对后每个字段只有
四种状态：`valid` 可采纳、`pending` 待核实（只能逐个确认后采纳）、`invalid` 无效、`empty` 未给出。

- 值必须出现在被引用的证据块里，且只在**单个**证据块内核对（所有字段一致）：把两个块拼起来凑出的
  值（“REF-”+“888”）不算有证据。名称建议去掉扩展名后的每个片段（含中文纯文字与单字）都必须在引用
  证据的某个块里出现，不同片段可由不同块支撑；没有任何有意义（两个字符以上）片段的名称要求整个
  名称出现在证据里，改扩展名直接无效。
- 证据所在的句子里出现“引用/参见/依据/根据/附件/附录”等词就视为引用其他文件（含年度、项目、名称、分类等
  所有字段，名称逐片段检查），即使同一句带有“编号”字样也一律待核实，不猜测它是本文件的值；说明出现在值
  **之后**（“REF-888 是附件中的文件编号，参见附件原文”）同样按整个分句判断；“参见附件《采购合同》”
  支撑的 `采购合同.txt` 也不会因为片段不含数字而放行。
- 年度只在**单个**引用片段内核验（不把两个片段拼起来凑数）：值须以独立数字出现，不能是
  `2020123` 这类长数字的一部分，紧跟金额/数量单位的（`2000元`、`￥2020`）是金额而不是年份，
  这些都只能待核实；附件里的年度（“参见附件《2020年度报告》”）同样按引用规则降为待核实。
- 与其他文件的建议目标同名：待核实。目标目录与比较键都与导出一致（`export._target_relative` 的
  父目录回退 + `normcase`）——没有目标目录建议时保留来源父目录，不同子目录下改成同名不算冲突；
  比较键不去空白，`ContractAB.txt` 与 `Contract AB.txt` 是不同的导出目标，不算重名。
- 分类必须已有（缺省/补充协议分类、规则分类字段或人工分类）且与证据一致；与当前人工分类或规则分类
  不同的分类只能待核实。目标目录若不含当前目录对应规则给出的项目，同样待核实。年度永远不会从文件
  修改时间推断，也不会接受正文里的天数、金额等短串：年度必须是四位 ASCII 数字，否则直接无效，
  即使引用了证据也不能采纳。
- 响应里同一条目出现两条建议时整份拒绝并提示重新请求（不猜测取哪条）；模型漏答的条目按“未给出”
  补齐，不会让文件从面板里消失；非字符串值按无效处理。结构畸形的响应不会导致未捕获的错误。

### 保存、重新加载与采纳

- `write_suggestions` 新建 `document_ai_suggestions` 文件（不覆盖已有文件），除建议与被引用的证据原文外
  还保存每个文件的当前分类、已有人工/规则字段及其冲突标记。
- `load_suggestions(path, report, config)` 不信任保存的结论：结构、证据归属、字段集合任一不符即整份拒绝；
  文件指纹、当前分类或已有字段与保存时不一致时整份失效并要求重新请求，不会用变化后的值悄悄套用旧建议；
  保存的“可采纳”还会按当前人工分类与规则值用保存的证据重新核对，不通过即降为待核实，待核实与无效
  永远不会被升级；无效字段可以带空值（如改扩展名的名称），保存与载入口径一致。重新核对时候选分类
  按建议文件里的**整批**来源重建（与构建范围时一致），不会因为只看当前文件而把“来自同批另一文件
  分类”的建议无故降为待核实。字段状态不是字符串、不同来源共用同一 `item_id`（会覆盖证据）同样整份拒绝。
- 采纳只写入导出计划：决定文件新增可选的 `ai_fields`（含模型、证据编号与指纹），旧决定文件仍可读取。
  人工值永远优先，“全部采纳”不会覆盖人工编辑过的采纳值；拒绝编辑过的采纳值时会另行询问是否连同
  人工编辑一起撤销（默认否，不确认即保留，绝不静默删除）；全部拒绝后导出结果与没有建议时完全一致。
  保存或校验决定时可传入 `roots`，改扩展名的名称建议会提前被拦下。

### 复核页

服务启用后复核步骤出现“AI 建议”面板：选中文件 → 构建范围并展示发送预览（默认按钮为取消）→ 确认后
发送一次。面板顶部显示当前文件，并按状态给出计数（可采纳、待核实、无效、未给出）。重扫（包括来源根
与规则路径不变时直接再点“扫描”）、更换来源根或规则，以及修改缺省/补充协议分类、分类字段或人工分类，
都会使旧建议与未发送的范围作废（旧建议核对的是旧报告，规则 JSON 就地修改后文件指纹可能不变；
需要时从建议文件重新加载，加载会按新报告重新核对）；作废后已采纳
的值仍是决定并可单独撤销（建议集已被其他文件的结果替换时同样），编辑过的值撤销前同样先询问。预览框
取消时任务记为“已取消”，确认后范围构建与请求都记为“已完成”（待核实/无效值是建议的正常状态，不算
部分失败），输入变化导致的作废记为失败。请求进行中点“取消”同样是正常取消：不弹失败框，任务记为
“已取消”，未采纳任何建议；CLI 在请求中途取消时以“文档批量操作已取消”结束（退出码 1），不按错误
处理。离线 CLI 的 `--ai-preview`/`--ai-send` 缺省只读，
加 `--yes` 才写入预览文件或真的发出请求；`--yes` 不能代替对预览的确认。

## 按需批处理与可重建缓存（#194）

多份材料的建议按需分批请求：没有后台队列，不打开批量入口就不读缓存、不联网。
`file_toolbox.core.document_ai.batch`/`batch_cache` 与 `core.document_batch.ai_batch`/
`relations_batch` 与 Qt 无关，GUI 对话框与 CLI 的 `document-batch --ai-batch-*` 共用同一套计划、
预算、缓存与计数。

### 计划、预算与重试

- **预览**：字段模式为每个选中文件准备一个请求（没有可请求字段的文件列为排除并说明原因）；
  关系模式只处理所选材料之间**已有本地候选对**，事实（相对路径、分组状态）按当前人工决定在主线程整理，
  与单对分析同源。预览列出每项的范围摘要与实际发送正文，确认前不发送。
- GUI 的「批次配置…」默认并发 2、每批预算 20 次，暂时性错误最多重试 1 次。
  CLI 字段批次的 `--ai-workers` 默认 2，`--ai-requests` 默认等于合并后的请求数，
  `--ai-retries` 默认 0。两端都将重试计入预算，预算耗尽的未发送项记为失败。
  认证失败与用户取消均不自动重试。
- **发送**：只发送勾选项，未勾选项跳过（不读缓存、不发送）；“只选失败项”“只选当前项”用于单独重跑，
  未重跑的项保留原状态；本次未成功的项会取代之前的成功状态并说明。
- **取消**：GUI 的取消按钮、Esc 与任务中心走同一入口，按真实结果报告（如“成功 1、取消 2”），
  CLI 在发送时按 Ctrl+C 会尝试保存已完成项及取消状态，随后以退出码 1 结束。

### CLI 字段批次示例

以两个选中项为例。先生成预览，检查服务、预算及 `targets` 中的逐项请求体。
第二条命令不加 `--yes` 可离线重建并展示完整请求，核对后才加 `--yes` 发送。
预览和结果文件含敏感材料，请保存在输入目录外，妥善保管。

```powershell
uv run file-toolbox document-batch --root a=./材料 --ai-config ./服务.json --ai-select a:甲.txt --ai-select a:乙.txt --ai-batch-preview ./预览.json --ai-requests 3 --ai-retries 1 --ai-cache-ttl 600 --yes
uv run file-toolbox document-batch --root a=./材料 --ai-config ./服务.json --ai-batch-send ./预览.json --ai-output ./结果.json
```

如需只重跑失败项，使用同一预览，指定新的输出文件并加 `--ai-retry-failed ./结果.json`。
也可用 `--ai-only a:甲.txt` 只处理一项，或用 `--ai-skip a:甲.txt` 跳过一项。
三个选项互斥。取消项需显式选择重跑。请在 GUI 中查看候选关系批次。

### 可重建的缓存

缓存默认关闭。启用后，CLI 在工作目录、GUI 在应用数据目录的 `.file_toolbox` 中保存
`document-ai-suggestions.json`。缓存键包括任务、模型、服务地址、输出模式、提示与协议版本、
提取器、扫描指纹、来源根、相对路径、字段及采样范围。完整请求体和凭据环境变量名只参与
内存中的请求合并。缓存不保存密钥和整篇输入原文，建议与路径仍可能含敏感信息。

命中不消耗请求预算。重启后重跑同一批次可以复用有效期内已保存的成功项，延长新批次的有效期
不能恢复已过期的建议。禁用缓存时中断前未另存的结果无法恢复。GUI 点击「清理缓存…」或在
对应工作目录执行 `uv run file-toolbox document-batch --ai-cache-clear --yes` 可清空建议缓存，
不影响人工决定或已显示的结果。关系建议需在候选关系对话框中人工复核后才写入决定。

### GUI 对话框与授权

- 对话框与主页面共用同一个任务句柄：任务中心看得到“准备批量建议预览”与“发送批量建议”，主页面
  在任务期间锁定输入并在结束后解锁；对话框只取消自己启动的任务，Esc/关闭先协作取消再关闭。
- **只有最新一次成功的预览才授权发送、复核与保存**。批次配置、服务配置、扫描、人工决定、所选材料、
  缺省/补充协议分类或人工分类任一变化都会立即收回授权；作废后不能在旧上下文上重建预览（否则旧结果
  会被按来源对回来），必须回主页面重新打开。发送期间输入变化时，在途响应按 `fresh()` 判为过期丢弃，
  任务记失败；旧绑定手里的回调在重新打开后永远返回“已变化”，不会指向新授权。
- **复核只认合并后的整体结果**：分次发送（如只重跑失败项）的跨项同名目标校验同样生效，同名目标只能
  停在待核实。字段结果按文件挂起在主页面，点选文件后载入，采纳仍逐项进行；关系结果一次只聚焦
  当前一对，载入前按当前候选对、服务与人工决定重建请求核对比较对象、实际发送范围、事实与本地差异，
  不一致即拒绝并说明原因。

## MinerU 与 TEI 本地按需适配器（#195）

两个**默认关闭、各自独立显式启用**的本地自托管适配器。没有内置地址、没有云服务、不保存配置：
`MinerUConfig` / `TeiConfig` 只在本次会话由调用方构造，`enabled=False` 时任何计划或发送都抛
`NotEnabled` 且不发请求。明文 HTTP 必须显式 `allow_plain_http=True`，预览会标出「明文 HTTP（内容可被窃听）」。
两者都复用 #191 的 `transport.exchange`（不跟随重定向、固定错误分类、惰性导入）与 #187 的指纹核验读取。

| | MinerU 3.4.5 | TEI 1.10.0 |
| --- | --- | --- |
| 协议来源 | [fast_api.py](https://github.com/opendatalab/MinerU/blob/mineru-3.4.5-released/mineru/cli/fast_api.py)、[api_request.py](https://github.com/opendatalab/MinerU/blob/mineru-3.4.5-released/mineru/cli/api_request.py) | [server.rs](https://github.com/huggingface/text-embeddings-inference/blob/v1.10.0/router/src/http/server.rs)、[types.rs](https://github.com/huggingface/text-embeddings-inference/blob/v1.10.0/router/src/http/types.rs) |
| 请求 | `POST /file_parse` multipart；文件字段 `files`，固定别名 `document.pdf`；表单 `backend=pipeline`、`parse_method=auto`、`table_enable=true`、`return_md=false`、`return_content_list=true`、`return_images=false`、`response_format_zip=false` | `POST /embed` `{"inputs": [...], "truncate": false}`；每次 ≤16 条、≤8000 字符，单条 ≤2000 字符；单次预览 ≤32 次串行请求 |
| 响应 | `{version, backend, results: {document: {content_list: "<全文 JSON 字符串>"}}}`；`content_list` 是 3.4.5 `get_infer_result` 返回的**整份文件 JSON 字符串**（对象数组，`page_idx` 零基），兼容直接返回对象数组或 JSON 字符串元素 | 二维浮点数组：长度、同维、有限、非零范数逐项校验；整数超出浮点范围、`inf/NaN` 拒绝 |
| 上限 | 单份 ≤16 MiB、响应 ≤64 MiB、≤5000 块 | 向量维度 ≤16384 |
| 模块 | `core/document_ai/mineru.py`（协议）、`core/document_batch/mineru_batch.py`（编排） | `core/document_ai/tei.py`（协议）、`core/document_batch/semantic.py`（候选） |

### 授权与上传范围（MinerU）

- `plan_mineru` 只接受扫描核验通过、有指纹与大小、没有阻断问题、未超限的 **PDF**；其他选中材料逐项说明
  排除原因（非 PDF、超限、已变化……）。重复选择只保留一份。
- `ParsePlan.describe()` 列出每份原件的「根 ID:相对路径」、字节数、指纹前缀、明文 HTTP 风险、完整表单
  字段与返回口径；**只上传文件字节**，multipart 里只有固定别名，不含真实文件名、路径或任何其他文件。
- 发送前用 `read_scan_bytes`（#187）重新读取并核对指纹：扫描后被改动、或被**同大小同 mtime** 的文件
  替换，都拒绝上传（状态快照看不出，指纹能看出）。本地读取 `OSError` 归为 `local_read_failed`，读取期间
  取消转为 `RequestCancelled`。
- 原件串行（`workers=1`）、`retries=0`、失败逐项保留原因；`truncated`、`skipped_elements:N`、
  `backend_mismatch:*` 的派生文本状态为 `partial`，经同一比较器时不会凭文本判同版。

### 语义补充候选（TEI）

- 文本口径：只取**本地提取**（与「文档整理建议」同一 `_sample` 采样，最多 2000 字符/份，少于 20 字符
  不进入），按块用换行拼接，剔除含绝对路径的块；标签 `t0…` 与「根 ID:相对路径」只在本地显示，不发送。
  TEI 不会收到 MinerU 解析结果。文本本身仍可能包含敏感信息，请逐项核对。
- `EmbedPreview.describe()` 展示每次请求**原样发送的正文**（完整 `body_json`）与编号 ↔ 本地材料对应。
- 每条文本只向量化一次，相似度在本地计算（先按最大绝对值缩放再算余弦，`1e300`/`1e-300` 不会溢出或
  下溢），不做全量两两请求；本地计算每 256 对检查一次取消。首次失败即停，后续分组不再发送；空计划不发请求。
- 每组发送前和全部返回后均核对文件类型、大小和修改时间。发现变化会停止后续发送并丢弃结果。
  此检查无法识别大小和修改时间均未变化的替换，但请求只使用已预览的文本，不会改发新内容。
- **语义相似只说明「疑似关联」，不能判重**：阈值 0.85 是经验值，向量质量取决于自托管模型的上下文长度
  与训练语料（`truncate:false` 时超出模型上下文会被服务直接拒绝），跨语言、模板化文本相似度会偏高。
  候选必须同时显示双方文本证据与项目冲突风险；已在本地候选关系中的对只补相似度，不改写本地结果或人工决定。

### 解析后的只读对照

先对照解析成功的 PDF，再与同时选中的本地文本材料对照。非 PDF 不上传。
每批最多对照 200 对，超出的材料列为未比较。无正文或缺少内容依据的组合会被过滤。
没有差异片段时显示双方首段。图章等内容可能无法解析，即使可见文字相同也要核对原件。

### 本地增强操作

1. 本地扫描完成后在复核表选择最多 20 份材料，点「本地增强…」。两页独立，普通文档 AI 的授权不适用。
2. 仅勾选需要的服务，填写可信自托管服务的基础地址。例如 MinerU 可填
   `https://parser.example.org`，TEI 可填 `https://embedding.example.org`。
   示例地址是假设值，请替换为自己的部署。不要填写凭据或追加 `/file_parse`、`/embed`。
3. 点「预览」。MinerU 请核对目标、原件列表和字节数。文件以固定别名上传，**PDF 内部的元数据也会传送**。
   TEI 请检查即将发送的实际文本。预览不联网，勾选同意后再点「确认并发送」。
4. 点选右侧条目查看页码、双方文本和风险提示。取消只能阻止后续操作，已送达的内容无法撤回。
   关闭窗口回到人工复核，决定、分组和本地提取结果保持不变。

### 在本机复现样本对比

从仓库根目录运行 `uv run --frozen pytest -q -s tests/test_document_augmentation_sample.py`。
测试创建 9 份临时材料，使用示例项目规则，选中 8 份，剩余一份用来检查是否误发。
下表为一次 Windows 回环测试，分段记录耗时，增强项不含基础扫描时间。

| 步骤 | 请求 | 耗时 | 人工核对结果 |
| --- | ---: | ---: | --- |
| 本地扫描与比较 | 0 | 238.1 ms | 两份不同项目的同名清单标记冲突，两份图片 PDF 无正文 |
| MinerU 解析及本地对照 | 2 | 21.3 ms | 新增图片合同与验收文本、复杂表格与库存单 2 对，无新增误判 |
| TEI 对 6 段本地文本向量化 | 1 | 17.7 ms | 新增同义改写 1 对，无新增误判。同模板清单也高度相似，保留项目冲突提示 |

模拟端点按样本返回预设解析文本与向量。清单的高相似分会误导判断，项目提示依赖已识别的项目字段。
因此只对选中材料提供只读建议，保留原有人工复核流程。

`tests/test_document_ai_local_services.py` 与 `tests/test_document_batch_augment.py` 用本机
`ThreadingHTTPServer` 模拟 3.4.5 / 1.10.0 的**回环格式**（含官方 `get_infer_result` 的整份 JSON 字符串），
只验证契约、授权、上限、取消、错误分类与候选口径；**真实 MinerU/TEI 部署、模型质量、识别准确率与
向量区分度均未实测**，合成扫描件/表格/同义改写样本上的结果不能当作模型评测。
