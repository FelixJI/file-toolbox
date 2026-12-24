# 文档离线审阅（#188）

先按 [#187 的扫描规则](document_batch.md) 从显式根重新扫描。默认清单命令、参数和 JSONL v1 不变；**只有 `--review` 才提取和比较**。不信任从旧清单、报告或人工决定取得的物理路径。不需要 Qt、Office、OCR、网络或模型。

## 命令

```powershell
# 只读预览：候选统计、覆盖不足及原因；不打印正文
uv run --offline --frozen --no-sync file-toolbox document-batch --review --root 'a=./材料甲' --root 'b=./材料乙' --rules ./命名规则.json

# 输出含原文片段的新 JSON；--yes 与路径缺一不可
uv run --offline --frozen --no-sync file-toolbox document-batch --review --root 'a=./材料甲' --root 'b=./材料乙' --rules ./命名规则.json --output ./审阅报告.json --yes

# 显式比较 A → B，包括未被筛中的一对；顺序不是新旧关系
uv run --offline --frozen --no-sync file-toolbox document-batch --review --root 'a=./材料甲' --root 'b=./材料乙' --compare 'a:技术/合同_V1.docx' --compare 'b:合同_V2.pdf' --output ./定向比较.json --yes

# 写入全待定的草稿；另存人工编辑版并重新扫描校验
uv run --offline --frozen --no-sync file-toolbox document-batch --review --root 'a=./材料甲' --root 'b=./材料乙' --rules ./命名规则.json --decision-output ./决定草稿.json --yes
uv run --offline --frozen --no-sync file-toolbox document-batch --review --root 'a=./材料甲' --root 'b=./材料乙' --rules ./命名规则.json --decisions ./人工决定.json
```

- `--exclude` 可重复；规则文件、人工决定输入和本次输出路径自动从扫描中排除。审阅绑定不含排除材料的来源及人工命名值。若有旧输出目录或其他不希望纳入的路径，仍建议显式排除。命名规则自身（包括正则）和纳入审阅的文件名、字段可含敏感信息。
- 不建输出父目录，不覆盖已有文件（包括并发竞争）；报告和决定须分次写。`--decisions` 本身只校验；和 `--decision-output --yes` 一起可把已校验的决定另存到新文件。`--decisions` 不改变候选和差异。
- 扫描失败、已发现的输入变化或显式重读失败用非零退出；可写出含异常的诊断性报告，但已知变化时不校验或写出决定。普通解析失败、扫描件、格式未支持等仍列为材料，正常报告可成功；不是现行性结论。`Ctrl+C` 不发布未完成输出。CLI 预览和诊断不打印正文，不创建应用日志或历史。
- **审阅报告含原文上下文**，短材料的片段可能覆盖整段正文。报告和人工决定都请在本地按敏感资料管理，分享前核对并脱敏。根的绝对路径不入文件。无源文件删除、覆盖、改名或自动选新版。

## 补件后继续审阅

保持原来的根 ID 和命名设置。材料没有变化时仍可用「加载决定…」精确恢复。

### 在桌面继续

1. 补件前先保存人工决定。补件后点「扫描并审阅」，再点「续审…」选择上次的决定文件。
2. 对照文件名、变化原因和待定组数。原来没选完的组也可能原样保留。比如 12 组已选好代表，补入 1 份无关合同后，应看到共 13 组、1 组待定。
3. 「取消」保留当前草稿和有效的导出预览。如果当前草稿还有要保留的修改，先取消并另存。点「应用到当前草稿」后，程序会在后台重新核对整批材料、规则和所选决定。此时仍可取消。如果有新件到达或原件变化，请重新扫描。核对失败不替换草稿。
4. 应用成功仅更新草稿，原导出预览失效。在「归组与复核」中处理待定组，再点「保存决定…」选择一个新文件名。需要交付时，重新点「导出预览」并核对实际去向，确认后再执行。

![续审时核对新增合同和保留的代表](../.github/screenshots/document-resume.png)

### 在命令行继续

先用上次保存的人工决定预览。只有加上 `--yes` 才会另存草稿，旧决定仍然保留。

```powershell
$review = @('document-batch', '--review', '--root', 'a=./收件', '--root', 'b=./转交')
uv run file-toolbox @review --resume-decisions ./人工选定.json --decision-output ./续审.json
uv run file-toolbox @review --resume-decisions ./人工选定.json --decision-output ./续审.json --yes
uv run file-toolbox @review --decisions ./续审.json
```

预览列出保留了多少组、仍有多少组待定、撤下了几条人工确认，以及每项变化的根 ID 和相对路径。保留的原分组可能本来就待定，这类组仍然待定。比如原先手工拆分为 12 组并逐组选好代表，补入一份无关的运输合同后，12 个选择都在，新合同单独待审。

- 旧组所有成员都在，扫描记录与原决定一致，且没有发现关联变化，才会保留原分组、状态、代表和人工确认。只改文件时间不改变选择。
- 原成员变化或缺失时，整组撤下代表和签章、审批、有效性等人工确认。剩余成员留在原组中待审。已经扫描不到的来源只出现在变化清单里。移动文件按旧处缺失、新处新增处理。
- 新增或改动的材料若与其他材料同名、同编号、同标题或文件干名相同（连续空白按一个空格比较，原名不改）、字节或规范文本一致，或有近似修订、同组建议、未能完整比较的候选，关联旧组也回到待定。新来源各自独立待定，不自动选为代表。
- 两份材料有时仅因共用一个词就会进入比较列表。比较完整且只有这类文本线索时，预览会单列两侧来源，保留原选择。摘要截短或报告省略部分差异不会单独触发重审。若提取或比较本身未完成，仍需核对。请结合高频键、候选上限和提取范围核对，必要时另行使用 `--compare`。离线比较不能识别所有业务关联。

根 ID、命名规则、纳入审阅的人工命名设置、审阅规则版本须一致。扫描失败、读取不稳定、旧决定有无效引用或不能核验的材料时，先检查原件并重新扫描。含有已采纳 AI 字段或材料关系的决定暂不支持续审，请回到原批次用 `--decisions` 精确加载。

续审不能同时写报告、比较两份材料、发送 AI 请求或导出。另存后请核对待定组，按需重新选择代表，再用普通的 `--decisions` [预览导出](document_batch_export.md)。待定组不会复制，已审阅组只复制选定的代表。**补充协议是单成员独立组，即使没有代表也会复制**。输入再次变化时，普通加载和导出仍会拒绝过期决定。

## 提取范围与候选证据

- DOCX：只读包内 `word/document.xml`。提取正文段落和表格单元格，保留表、行、单元格的边界。直接文本、超链接和透明行内包装可提取；复杂修订、文本框、域、未知行内结构、合并单元格、页眉页脚、脚注、批注、编号未重建等会提示覆盖不足。不会解析外部关系或生成接受修订后的渲染视图。
- PDF：使用锁定的 `pypdf` 严格解析，只读取页面文本层，记录运行时提取器版本。图像、印章、注释和表单不作为可验证正文；空文本页、图像或外部对象、解析警告、加密和损坏要复核。PDF 阅读顺序、表格结构、可见性和签章状态不能由字符序列确认。在不支持作用域解析限制的旧 `pypdf` 上拒绝提取，不降级到无限制解析。
- TXT/MD：按原始文本行提取，不渲染 Markdown；支持 UTF-8（含 BOM）、带 BOM 的 UTF-16。其他编码、二进制或部分读取按原因标记。不支持的 #187 格式仍保留扫描记录。
- 输入提取上限 16 MiB、每文件最多 20 万字符、1 万文本块、3.5 万比较 token；DOCX 限 ZIP 目录项/大小、正文 XML 4 MiB 和 200 倍压缩比，PDF 限 200 页以及流、对象、页树和解析工作量。超过边界不会被当成完整正文；这些是尽力约束，不是解析器沙箱，也不能中断阻塞的系统调用。扫描指纹仍按 #187 全文件分块读取。

报告分别列出 `byte_identical`、`normalized_text_identical`、`same_name_conflict` 证据组及 `near_revision` 比较对。相同字节为 #187 证据，不代表同一逻辑项目或有效性。只有提取完整且有非空正文的来源可进入规范文本相同组。已知空正文可列在同字节证据组，但不参加文本匹配或建议合并。规范化忽略纯排版空白（英文词的边界、数字分隔仍由 token 保留），保留标点、数字、单位、否定词和 DOCX 表格边界。

先按文件编号、项目与标题、同名冲突以及有界文本特征建索引，再对候选比较。命名字段按 #187 的 `selected` 值读取，支持 `document_id` / `document_number` / `file_number` / `number` / `编号` / `文件编号` / `文档编号`，`project` / `项目` / `项目名称`，`title` / `标题` / `文件标题` / `文件名称`；没有标题时使用文件干名。相同规范文本和字节以紧凑组展示，不展开两两枚举。高频键（大于 12 个来源）与每来源候选上限（10 对）限制模板泛配；已知不同项目不靠同模板匹配，仍显示同名冲突。补充协议文件名线索保持独立建议，不是自动确认补充协议。所有建议分组都是待定，无法证明候选召回完整；必要时显式 A/B。

## 报告 v1：可独立读取的差异

报告根为 `schema_version: 1` / `type: document_review_report` / `report`。`binding` 关联规则、根 ID、来源与 #187 扫描 SHA-256 及命名字段；`documents[].scan` 保留 #187 的完整材料记录，`documents[].extraction` 含 `extractor`、`coverage`、`status`、`issues`、块数和已知 `limited_locations`。`scan_issues` 记录访问或变化失败；`comparisons[]` 是筛选后比较，`requested_comparison` 为可选显式比较。`suggested_groups` 覆盖所有材料，包含无法解析、未匹配的单成员组。

每个 `fragments[]` 都可单独解释：

- `fragment_id` 为不透明字符串，确定性绑定审阅规则版本、方向、**两侧**根 ID / 相对路径、#187 指纹、提取器和归一 token 范围；不另算正文哈希。方向或源字节变更时 ID 随之变化。片段同时嵌入 `before_input`、`after_input`（含扫描字段）及两侧提取覆盖记录。人工命名值变化可能改变候选，不会凭空改变同一来源版本的片段坐标。
- `before` / `after` 含 `start` / `end`、未经规范化的提取片段 `text`、`context_before`、`context_after` 和 `boundaries`。PDF 用 `page:N`；DOCX 用 `paragraph:N` 或 `table:N/row:N/cell:N/paragraph:N`；纯文本用 `line:N`。位置索引从 1 开始，`offset` 为对应提取块中从 0 开始的 Unicode 字符位置，`end` 不包含终止字符；不是文件字节偏移或 PDF 屏幕坐标。插入/删除的一侧用零宽锚点。组合跨块原文用换行连接。
- `highlights` 对原文和邻近上下文中的金额、数字、期限、比例、单位、否定词作规则提示；`start` / `end` 相对 `context_before + text + context_after`。例如 `24` → `2` 本身是数字变化，未变动的“小时”仍作为上下文标出。高亮不是金额计算、条款解释或签章校验。
- 长文本先剥离相同边缘，并用有界相同 token 锚点分段，再逐段比较；仍无法对齐的范围用 `bounded_region` 标明，不能视为逐词差异。`excerpt_truncated`、`diff_work_limit`、`fragment_limit`、`report_fragment_limit`、`batch_text_budget` 等表明哪些材料或片段不全；全报告最多保留 1200 个自动比较片段，显式 A/B 有独立额度。可缩小根目录批次，或显式比较因批量工作集预算而延后的材料。PDF 表格结构与 DOCX 不可直接等价，相关比较会标注。

#193 若对片段提供按需解释，须保留以上本地证据、方向、输入版本和覆盖信息；解释不能覆盖、隐藏或筛掉本地片段。

## 人工决定 v1

可选的 `relations` 数组按材料对记录有方向的候选关系。同一对只保留一条，交换方向再改判会替换原记录。
记录包括 `before`、`after`、`relation`、`source`、`basis`、`confidence`。模型建议采纳时只写入本地依据摘要和证据定位信息，不复制模型自由文本。旧文件缺少该数组表示没有关系记录。
关系独立于分组和人工审核，CLI 与桌面都以保存的组和代表决定实际导出范围。参见[比较两份材料](document_batch_export.md#比较两份材料)。

人工值独立于匹配建议。编辑草稿的 `groups` 和 `manual_reviews`，不编辑 `binding`。文件根为 `schema_version: 1` / `type: document_review_decisions`：

- `binding` 包含审阅规则版本、根 ID、有序命名规则、**纳入本次审阅**的人工命名值、各材料的相对来源、#187 指纹、扫描状态与命名候选，以及影响扫描覆盖的失败项。再次显式扫描后重建并对照；新增、移除、内容或字段变化、规则更改都会使旧决定失效。仅改 mtime 不使相同字节失效。相同根 ID 可迁移到内容、路径和绑定字段都相同的新根，无需复用原绝对路径。
- `groups`: 所有材料恰好出现一次，可拆分或合并。`state: pending` 不可设置代表；`reviewed` 可设 `representative`（须属于该组且扫描指纹可核验），也可为 `null`；`supplement` 须是单成员独立保留组。来源用 `{root_id, relative_path}` 精确引用当前扫描。无法解析但有可核验指纹的材料可人工选作代表；**组内任一材料无可核验指纹时，整组必须待定**，且该材料不能作代表或确认签章等属性。
- `manual_reviews`: 每个可核验来源最多一项。`signature`: `unconfirmed` / `present` / `absent`；`approval`: `unconfirmed` / `approved` / `not_approved`；`validity`: `unconfirmed` / `valid` / `not_valid`。三者完全由人填写，和检索代表彼此独立。工具不据此修改任何源文件。

[可运行的脱敏样例](document_batch_decisions.example.json) 选择 `contract-v1.txt` 作为检索代表，而不是按编号选新版本，另行保留 `supplement.txt`。在隔离临时根运行（不添加 BOM 或尾换行）：

```powershell
$demo = Join-Path ([IO.Path]::GetTempPath()) ('ft-review-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $demo | Out-Null
[IO.File]::WriteAllText((Join-Path $demo 'contract-v1.txt'), 'Deliver within 24 hours.')
[IO.File]::WriteAllText((Join-Path $demo 'contract-v2.txt'), 'Deliver within 2 hours.')
[IO.File]::WriteAllText((Join-Path $demo 'supplement.txt'), 'Additional inspection required.')
uv run --offline --frozen --no-sync file-toolbox document-batch --review --root "demo=$demo" --decisions ./docs/document_batch_decisions.example.json
```

## #189 核心接口及取消恢复

```python
from pathlib import Path
from threading import Event

from file_toolbox.core.document_batch import (
    ReviewInputChanged, ReviewSession, RootMap, ScanCancelled, draft_decisions,
    load_decisions, validate_decisions, write_decisions, write_review,
)

roots = RootMap({"a": Path("仅脱敏样本")})
stop = Event()
session = ReviewSession()  # 一个会话由一个工作线程顺序使用
try:
    report = session.build(roots, cancel_check=stop.is_set, progress=lambda p: notify(p))
except ScanCancelled:
    pass  # 重置取消后用同一 session.build(roots, ...) 重新扫描并复用已完成结果
else:
    draft = draft_decisions(report)
    # GUI 可构建新的 ReviewDecisions，对刚扫描的 report 校验后显式写入。
    validate_decisions(report, draft)
```

`ReviewProgress` 包含 `scan`、`extract`、`compare` 阶段和已完成/总量（扫描总量未知）。`compare_sources(roots, report, A, B)` 按方向重读；不支持或超限的材料仍通过 #187 扫描器流式复核指纹，不持有全文字节。发现输入变化、重读失败或无可核验指纹时抛出 `ReviewInputChanged`，其 `comparison` 含两侧覆盖原因；须丢弃旧审阅决定并重新扫描。`load_decisions(path, fresh_report)` / `validate_decisions(fresh_report, decisions)` 只针对**刚从明确根扫描的报告**；不能靠旧内存报告检查实时文件系统。和 #187 一样，不是文件系统快照，不排除最后一次读完后的并发变化。

全文、准备结果和有限数量的比较仅在 `ReviewSession` 内存中复用；每次重新扫描核验指纹，新未命中不会抢占同一次重跑中尚未访问的缓存项。取消后不产生缓存文件；超过内存工作集预算的结果会显式标记，`stats` 提供命中与预算计数。关闭会话即可释放缓存。报告与人工决定只由 `write_review`、`write_decisions` 显式独占写入，不包含任何正式归档或 GUI 导出操作。

合成千文件复现入口（无真实数据，使用并自动清理独占临时目录；输出候选对、耗时、Python 分配峰值和取消后的命中数）：

```powershell
uv run --offline --frozen --no-sync python -m docs.document_batch_benchmark --count 1000 --cancel-after 250
```

可加 `--characters 2000 --cancel-after 1000` 压测缓存预算；`tracemalloc` 含测量开销，不等于整个进程的 RSS。定向自动回归 `tests/test_document_batch_review.py::test_resume_protects_late_cached_extractions_under_active_budget` 用小样本压低预算，覆盖同顺序重跑循环逐出反例。
