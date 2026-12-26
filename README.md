<div align="center">

# File Toolbox

**安全、可预览、可追溯的桌面文件批处理工具箱**

[![CI](https://github.com/FelixJI/file-toolbox/actions/workflows/ci.yml/badge.svg)](https://github.com/FelixJI/file-toolbox/actions/workflows/ci.yml)
[![Latest Release](https://img.shields.io/github/v/release/FelixJI/file-toolbox?display_name=tag)](https://github.com/FelixJI/file-toolbox/releases/latest)
[![Python](https://img.shields.io/badge/Python-%3E%3D3.13-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License](https://img.shields.io/github/license/FelixJI/file-toolbox)](LICENSE)

[下载](#下载与使用) · [功能](#主要功能) · [开发](#从源码运行) · [源码导读](SOURCE_READING_GUIDE.md) · [贡献](#参与贡献)

</div>

File Toolbox 提供桌面界面和命令行，支持批量改名、建文件夹、内容替换、文档整理、生成与排序 PDF、Markdown 转换、考勤汇总、发票识别、Excel 合并和计划排布。文件写入命令默认只预览，显式传入 `--yes` 才会执行。

> [!IMPORTANT]
> Word / Excel / PowerPoint 转 PDF、Word / Excel 内容替换和考勤汇总依赖 Windows 上的 Microsoft Office。转 PDF 也可使用 WPS。
> 批量重命名、建文件夹、图片转 PDF、TXT 或 Markdown 内容替换、发票识别、PDF 排序、Excel 合并和计划排布支持 Windows、macOS 和 Linux。

## 主要功能

| 能力 | CLI | GUI | 说明 |
| --- | :---: | :---: | --- |
| 批量重命名 | ✓ | ✓ | 默认预览、冲突检测、历史与恢复 |
| 批量创建目录 | ✓ | ✓ | 从层级文本或表格生成目录结构，预览后创建 |
| 生成 PDF | ✓ | ✓ | Word/Excel/PPT/图片转 PDF，可合并；Office 转换仅 Windows + Office/WPS |
| 内容替换 | ✓ | ✓ | 对 TXT、Markdown、Word 和 Excel 依次应用多条规则，默认在写入前备份 |
| 考勤汇总 | — | ✓ | 按 Excel 考勤表方案汇总，支持指定节假日补算加班，预览后另存；仅 Windows + Excel |
| 发票识别 | ✓ | ✓ | 解析 PDF/OFD/XML 电子发票，导出 Excel/JSON，支持去重 |
| Excel 合并 | ✓ | ✓ | 多个 xlsx/xlsm 的全部工作表合并为一个工作簿，保留值与样式，工作表名防冲突；公式模式会更新同一文件内的直接跨表引用，输出永不覆盖已有文件 |
| PDF 排序 | ✓ | ✓ | 按文字层正则匹配每页排序键（日期/流水号等）重排页面，适合单页单据扫描件归档；需含文字层，源文件不被修改 |
| 计划排布 | ✓ | ✓ | 按项点名称与起止日期生成按月分块的排布表：标记周末、逐日并行项点数；日期格可切换"项点内第几天"或"项点名称（第x列/批次）"两种模式；输出永不覆盖已有文件 |
| Markdown 转换 | ✓ | ✓ | 批量生成 Word 或 Excel；Excel 可选仅提取表格或包含正文；每个源文件单独输出，同名自动编号 |
| 文档整理 | ✓ | ✓ | 扫描多个目录，比对版本和原文差异，按人工确认的选择复制到整理目录，保留源文件 |

考勤页可填写本月节假日日号（如 `1,2,3`，留空不补算，不随方案保存）。只累计指定日期内的打卡工时，不扣除午休；每段班次按半小时向下取整，再加到原有节假日加班。上下班时间后者大于前者时直接相减，否则视为跨夜：连续节假日的同一班次连续计算（如 18:50 至次日 08:20 计 13.5 小时），落在非节假日的部分不计。指定日期明细的 `√` 改为 `+`，其他符号保持原规则。指定 1 日时会提示无法读取上月末跨夜记录，需另行核对该部分。

考勤方案「工作表与坐标」中的「加班时长左上角」指定汇总表里工作日、休息日、节假日加班三列的起点，须与「汇总姓名起始」同行；留空时沿用默认位置（汇总姓名起始右移 15 列）。

## 下载与使用

### 使用发布包

1. 从 [Releases](https://github.com/FelixJI/file-toolbox/releases/latest) 下载
   `FileToolbox-v<version>-win-x64.zip`，解压到可写目录后运行 `FileToolbox.exe`。
2. 按同一 Release 的 `checksums.txt` 校验 SHA-256 后再运行。
3. 便携版由 Velopack 在应用内检查、下载并应用更新；请将解压目录放在无需
   管理员权限的可写位置，以保证自动更新可写回文件。
   默认从 GitHub 检查版本，确认更新后通过 gh-proxy.com 加速下载，失败时回退到 GitHub 下载同一更新包。
   已保存的更新源和网络代理配置仍生效，包括明确选择的直连。关于页不再显示手动代理选项。

PowerShell 校验示例：

```powershell
Get-FileHash .\FileToolbox-v*-win-x64.zip -Algorithm SHA256
```

### 从源码运行

需要 [uv](https://docs.astral.sh/uv/) 与仓库锁定的 Python 版本：

```powershell
git clone https://github.com/FelixJI/file-toolbox.git
cd file-toolbox
uv sync --frozen --all-extras
uv run file-toolbox --help
uv run file-toolbox gui
```

先预览，再执行：

```powershell
uv run file-toolbox rename --dir ./samples --op "add_suffix:text=_done"
uv run file-toolbox rename --dir ./samples --op "add_suffix:text=_done" --yes
```

具体参数以 `uv run file-toolbox <command> --help` 为准。

### 桌面导航

首次启动进入「首页」，点击卡片可打开工具，点击星标可收藏或取消收藏。收藏和最近使用（最多 8 项）有内容时才显示。「关于」不参与收藏、最近使用或启动恢复。取消勾选「启动时恢复上次打开的工具」后，每次都从首页开始；上次的工具被移除或加载失败时也会回到首页。

按 `Ctrl+K` 跳到首页并聚焦搜索框。可以输入名称、格式、命令或多个关键词，例如「文件名」「Word 转 PDF」或 `pdf-sort`。按 `Enter` 打开首个结果，按 `Esc` 返回搜索前的页面。悬停卡片可查看所需的运行环境。首页不检测 Office、Pandoc 或更新，也不扫描文件。便携版仍会在后台检查更新。

左侧按「文件管理」「文档处理」「表格处理」「票据处理」分组，可滚动并收起分组。
用 `Tab` 将焦点移到工具列表，方向键移动，`Enter` 或空格打开工具或展开、收起分组。
窄窗口默认收起侧栏；可用左上按钮展开，成功选页后自动收回。工具首次打开才加载，
加载失败会保留当前页面，再选一次即可重试。

支持历史的工具在工作区右上角提供「历史记录」，点击后只显示当前工具的记录。

侧栏底部「关于与更新」上方的「设置」集中管理启动偏好、环境信息和可选的[文档 AI 服务配置](docs/settings.md)；它不是业务工具，不记历史，打开、导航和保存都不发请求，只有点击「测试连接」才在后台探测所填服务。

### 重命名和内容替换

1. **选文件。** 可以拖入本地文件或文件夹。拖入文件夹只添加第一层文件，需要包含子目录时请用「添加文件夹」。按住 `Ctrl` 或 `Shift` 可多选，按 `Delete` 或点「移除选中」只会从列表移除，不会删除原件。
2. **排规则。** 规则从上到下执行，后一条接着处理前一条的结果。双击编辑，拖动或用「上移」「下移」调整顺序。替换规则需填写新文字，想删掉命中内容时请勾选「删除匹配内容」。取消编辑会保留原规则。
3. **看预览。** 文件或规则变化后会自动刷新。点「定位问题」或「下一个问题」可同时选中异常行和对应的输入文件。悬停在预览首列可查看路径。重命名只对就绪项生效，跳过冲突、无效和未变化的文件。
4. **确认写入。** TXT 和 `.md` 按规则顺序统计匹配，保留可识别的原编码和换行。没有实际变化时不写入、不备份。新内容无法用原编码保存、备份失败或写入会断开硬链接时，保留原件并提示原因。取消任务会保留已经完成的文件。

如果文本含空字节又没有字节顺序标记（BOM），工具会停止处理该文件，避免把 UTF-16 等编码误读为 UTF-8。请先确认原编码，再另存为 UTF-8 或带 BOM 的 Unicode 文本。

在工作区或任务中心打开重命名的「历史记录」并确认撤销后，列表会跟随成功恢复原名的文件。已移除的行不会加回。请先核对列表，再刷新预览。遇到原名被占用时，保留两份文件，处理占位后可在同一条记录里继续撤销剩余项。撤销时无法核实的同名入口会保留在列表中并暂停处理，核对原件后请移除该行再重新选择。

在桌面上确认重命名或内容替换时，如果预览已刷新，需要按新结果再次确认。执行前发现原文件已被其他程序替换、大小或修改时间发生变化时，工具会跳过该文件并提示重新预览，其余可处理的文件继续执行。

Word 和 Excel 的预览匹配数仅供估算。Word 正则替换使用 Word 通配符，语法与 Python 正则表达式有差异。Excel 逐个单元格匹配，正则表达式的 `^` 和 `$` 以单元格内容为界。普通页眉页脚只随正文一起替换，不计入替换次数。预览可能包含公式的计算结果，写入时会保留公式。某条规则执行失败时，工具会放弃对当前 Office 文件尚未保存的修改，并报告文件路径和规则序号。「写入格式」列显示替换成功后保存的格式，默认保留原格式。勾选「升级 DOC、XLS 并移除旧格式原件」后，成功替换的 `.doc` 和 `.xls` 会分别转为 `.docx` 和 `.xlsx`，同时移除旧格式原件。已有同名新文件时会跳过。执行期间外部改动了排队中的文件，请重新预览后再试。

命令行按 `--op` 出现的顺序执行。下面的命令只预览，确认后加 `--yes` 写入。默认备份放在数据目录的 `backups` 下，只有显式传入 `--no-backup` 才关闭备份。

```powershell
uv run file-toolbox replace ./月报.md --op "simple_replace:find=草稿,replace=定稿"
```

### 按月创建目录

在「批量创建文件夹」选择根目录，将表格粘贴到左侧，每列一级。桌面会忽略空白格。右侧按目录合并显示，点击条目可回到原行。重复行只处理一次，已有目录及内容会保留。

例如想在十二月分别建两个目录，可先运行以下命令。

```powershell
file-toolbox mkdir --root 十二月 --levels 客户交付/回单 --levels 财务/发票
```

也可以换用 `--from-table 清单.tsv`，只接受 UTF-8 制表符分隔文本（可带 BOM）。命令行表格的空格子沿用上一行同列的值，首行请填全父级。命令行会把非法字符换成 `_`。不同原名经去空格或替换后重合、缺少父级，或路径指向所选根目录之外，都要先更正清单。macOS 上，如果两个名称仅大小写不同，或同一个字母及其重音有不同的编码写法，预览也会提示冲突。请改用更容易区分的名称。

确认预览后再加 `--yes`。如果提示「文件占位」，请先修改对应的文件夹名。继续执行会在该行停止，之前建成的目录会保留。更正后可用原清单重跑，添加 `--on-conflict skip` 可跳过已有目录。

### 发票导出与补录

先解析发票，检查号码、金额和失败文件。桌面端选择 Excel、JSON 或两种格式后点「导出」。命令行默认预览文件和预计输出路径，确认后追加 `--yes`。

```powershell
uv run file-toolbox invoice ./本月.xml --format both --output ./汇总/本月.xlsx
```

默认「不去重」保留全部。收到多份转发件时，可在桌面选「去重」，或在上面的命令中加 `--dedupe dedupe`。没有可比字段冲突时，同号优先保留 XML，其次 OFD、PDF，同一格式取第一份。没有票号、票号只含空白或符号，或同号票据在金额、税额、购销方税号、开票日期上有矛盾时，整组列为「待核对」。可比金额按数值判断，某份未读到的字段不单独构成矛盾。此功能不判断票据真伪。

- 「去重」把待核对项排除在汇总之外。其他票照常导出，可在 Excel 的「待核对」工作表或 JSON 的 `pending` 清单查看来源、原值和原因。没有可用票时不生成空汇总。
- 「标色保留」（`--dedupe mark`）保留全部已解析票据，明确重复行标黄。待核对项仍在汇总内，也单列在清单中，请勿直接把各行相加作为去重后的总额。
- 同名来源会显示能区分它们的末级目录。仅在相对路径完全相同时，来源才带盘符或共享根名。桌面结果表保留核对说明，悬停可读完整内容。命令行确认执行后如有待核对项会返回非零状态。先保留已交付的结果，更正后只选择需要补录的原件再导出。

已有汇总会保留。两种格式一起导出时，会选用同一组可用文件名，例如 `本月_1.xlsx` 和 `本月_1.json`。预览不占用文件名，请以完成提示中的实际路径为准。如果第二个文件写入失败，保留已导出的 Excel，可单独选 JSON 补导。

部分发票无法解析时，仍可导出有效发票，JSON 的 `failed` 列出失败文件及原因。修正后可只选这些文件另存一批。命令行执行有失败时返回非零状态，全部解析失败时不生成空汇总。

### 生成 PDF 后按文字层排序

`file-toolbox pdf 东区/签收单.png 西区/签收单.png --output-mode merge --merge-name 本月签收.pdf` 可先查看预计去向和重复输入。预览不转换文件，无法判断扫描件能否打开。确认顺序后加 `--yes` 生成，重复传入的文件会按顺序重复加入。已有文件或其他任务刚生成的同名文件都会保留，新结果自动编号，以完成时显示的路径为准。

合并时请核对成功数和失败行。需要密码才能打开的 PDF 可以单独按原样复制，合并时请使用有权打开且无需密码的副本。有效页已写出时，修好坏图后可只选失败项单独生成补件。补件会另存，不会追加到之前的成品。若需要一份完整合订本，请按原顺序重新合并全部输入。

Windows 默认打印机使用 WSD 网络端口时，工具会尝试让专属 Excel 实例使用已安装的 Microsoft Print to PDF 进行排版，减少等待网络打印机的时间。若 Excel 拒绝切换或切换未生效，将停止该文件的导出并提示检查本地打印设备。系统默认打印机和 WPS 会话保持原样。不同设备的可打印区域可能有差异，重要报表请检查分页。

在「生成 PDF」完成后，从当前批次的表格中选中**一条成功结果**，点击「在 PDF 排序中打开」。
单独输出和合并输出均可交接；合并文件名须以 `.pdf` 结尾，工具不会为交接改名。将鼠标停在源文件或成功的输出上可查看完整路径，以区分不同目录中的同名文件。
交接只填入所选的 PDF，不执行排序。目标页已有输入时，除非是重复打开同一批次的同一输出，否则确认框会显示所选路径并询问是否替换；取消会保留原输入和结果。目标页正忙、更新锁定或产物已丢失、被替换时不能交接。

在「PDF 排序」填写匹配格式和选项，点击「预览排序」检查匹配文字和新页序。预览只读，不写文件或执行历史。交接的输入需通过预览后才能点击「开始排序」；改动文件或选项后需重新预览，执行也会复核已预览的文件版本、页序和匹配文字。纯图像 PDF 没有可提取的文字层，需先在工具箱外完成 OCR。显式排序写出新文件，不改动输入 PDF。

### 计划排布

接到有多个工作表的排班清单时，先运行 `file-toolbox plan-schedule 排班.xlsx`。默认读取第一个工作表，预览会列出可选表名、实际表头位置、有效项点、日期和异常行。要使用“本月”工作表里 C 列的起始日期，可运行下面的命令。

```powershell
file-toolbox plan-schedule 排班.xlsx --sheet 本月 --start-col C --year 2028 -o 本月排布.xlsx
```

表头应在前 5 行内。若项点名称、起始日期或终止日期各有多个候选，请按提示用 `--name-col`、`--start-col`、`--end-col` 指定相应的列字母。错误的列或工作表不会生成结果。`--year` 只补齐未写年份的日期。`--cell name` 可把每天的序号换为项点名称。

公式仅读取上次保存的结果，工具不计算公式。若工作簿刚改动过，请先重算并保存。缺少结果的公式、Excel 错误值和无效日期会列为例外。`-o` 指定输出文件名，预览会显示预计的 `.xlsx` 文件及同名序号。核对后在原命令后加 `--yes` 生成有效行的排布，已有文件会保留，以完成时显示的位置为准。若有漏排，修正源表后重新生成整份即可。

### Excel 合并

每月收到多份同一模板的报表时，先用命令行预览各表的新名称和需要调整的公式数量。确认后加 `--yes`，或在桌面选择「公式」并点击「开始合并」。工具保留原件，已有输出自动加序号。

```powershell
uv run file-toolbox excel-merge .\东区.xlsx .\西区.xlsx --mode formulas --naming keep -o 汇总.xlsx
uv run file-toolbox excel-merge .\东区.xlsx .\西区.xlsx --mode formulas --naming keep -o 汇总.xlsx --yes
```

- 默认的 `values` 读取上次保存的计算结果。没有缓存的公式会留空。需要保留公式时选择 `formulas`，打开新工作簿后由表格软件重新计算。
- `prefix` 给表名加文件名前缀。用 `keep` 保留原名时，两个部门都有「明细」，第二份会命名为「明细~2」。第二份汇总的 `=明细!$B$2` 会变成 `='明细~2'!$B$2`。范围引用也跟随实际表名。`SHEET("明细")` 中的表名和 `HYPERLINK("#明细!B2","查看")` 中的同簿链接会指向该部门的新表。显示文字、外部网址和以等号开头的纯文本保持不变。
- 公式引用了未选的隐藏表时，勾选「包含隐藏工作表」或加 `--include-hidden`，只重新选择受影响的文件即可。遇到缺失的表、`#REF!`、外部工作簿引用、三维引用、Excel 表格引用（如 `Sales[金额]`）、工作簿或工作表定义名称、无法确认去向的 `INDIRECT`、动态拼接的表名或不明确的超链接目标时，工具会指出单元格并跳过该文件。可先把相应公式改成直接引用，也可确认源文件已保存计算结果后改用 `values`。其余文件照常合并，全部失败时不生成工作簿。

如果不同目录的月报同名，预览和结果会显示路径，便于只重做失败的那一份。如果加前缀后公式超过 Excel 的 8192 字符限制，该文件会在预览中标出出错单元格。可以选“保留原名”（`--naming keep`）或缩短表名后再预览。

仅重定向同一工作簿内的直接跨表引用。`INDIRECT("A1")` 和 `INDIRECT("A"&ROW())` 等可确认的本表坐标仍可保留。合并不复制工作簿定义名称、图表、图片、透视表、条件格式或宏。使用这些内容的模板，建议先用原表格软件核对并保存计算结果。

### 任务中心

侧栏的「任务中心」显示尚未收尾的任务数量；首页有运行中任务时也会出现入口。选择任务可查看来源工具、操作阶段、进度和结果；无总数时显示不定进度。点击「返回工具」可回到保留原输入的页面，「工具历史」打开该工具已有的历史（不是单次任务的历史）。点击「返回上一页」或按 `Esc` 回到原页，`Ctrl+K` 仍可搜索工具。

| 已接入的后台任务 | 进度 |
| --- | --- |
| Excel 合并、发票解析、Markdown 转换、PDF 生成、PDF 排序及其预览、计划排布、内容替换执行 | 使用工具原有进度回调 |
| 内容替换预览、重命名预览与执行、考勤预览与生成 | 不定进度 |
| 重命名、生成 PDF、内容替换、发票、Excel 合并、PDF 排序、Markdown 的文件扫描，以及 PDF 预览文件信息读取 | 不定进度 |

「请求取消」只在工具支持协作取消时可用。请求后会等当前操作安全收尾；已完成的输出仍可能保留，最终结果以工具实际返回为准。任务中心不启动或重试任务、不额外写历史；重启后不会恢复或重放上次任务。更新下载和取消仍在「关于与更新」的原有更新面板中。

### Markdown 批量转 Word / Excel

在桌面「Markdown转换」页添加 `.md` 或 `.markdown` 文件或目录，选定目标格式后开始转换。同名文件保留能区分来源的目录，悬停可看完整路径。结果表列出每份文件的实际去向或未写出的原因。

如果中途取消或部分失败，勾选「只看未完成」核对清单。按提示在原位置修好文件，点击「只补做」并确认。补做只处理失败和因取消未完成的文件，已成功的文件和「仅表格」模式下没有表格的文件会保留原结果。断开的目录恢复后，如果待补文件和本批已处理的文件指向同一份原件，补做会保留原记录并提示跳过重复输入。要再处理整个列表，请选「重新转换全部」。更改文件列表、输出目录、目标格式或 Excel 模式后，旧的补做范围失效。

命令行默认只检查路径，提示重复输入并列出预计去向。已有文件和本批重名会自动避开。跳过、失败或其他程序写入都可能改变编号，实际去向以执行结果为准。添加 `--yes` 才会转换。

```powershell
uv run file-toolbox markdown-convert --dir ./notes --recursive --to docx
uv run file-toolbox markdown-convert --dir ./notes --to docx --yes
uv run file-toolbox markdown-convert --dir ./notes --to xlsx --excel-mode tables --yes
uv run file-toolbox markdown-convert --dir ./notes --to xlsx --excel-mode document --output-dir ./output --yes
```

- **Word**：复用 [Pandoc](https://pandoc.org/)，保留标题、段落、列表、表格、代码、链接和公式。
  转换在沙箱中运行，不加载图片等外部资源；含无法处理资源的文件会报告失败，不会静默丢失内容。
- **Excel / 仅表格**：每个 Markdown 文件生成一个工作簿，每张表格一个工作表；没有表格时跳过。
- **Excel / 包含正文**：另外生成正文工作表，按阅读顺序记录标题、段落、列表、代码和表格引用；纯正文也能导出。
  单元格按文本写入，保留前导零，不执行内容中的 Excel 公式。富文本样式和图片不转换为 Excel 对象。
- 输入使用 UTF-8（兼容 BOM）；输出默认放在各源文件旁，可统一指定输出目录。
  已有文件永不覆盖；单个文件失败不影响后续文件，取消保留已经完成的输出。

Word 转换使用 `pypandoc_binary` 提供的 Pandoc，Excel 使用 `markdown-it-py` 与 `openpyxl`，均无需安装 Office/WPS。
Windows 便携版随包携带 Pandoc 程序及其 `pypandoc/files/COPYRIGHT.txt`，因此解压体积会增加约 221 MiB。
Pandoc 的许可证及源代码见其[官方仓库](https://github.com/jgm/pandoc)；其他平台源码运行需使用该依赖支持的平台。

### 文档批量扫描

使用稳定的根 ID 区分来源。同字节文件归为一组，但保留各自的根与相对路径。
默认扫描不解析正文；可加 `--review` 离线比对 DOCX、带文本层的 PDF、TXT 和 Markdown。
两种模式均无需 Qt 或 Office，不根据修改时间推断现行版本。

```powershell
uv run file-toolbox document-batch --root 'a=./目录甲' --root 'b=./目录乙'
uv run file-toolbox document-batch --root 'a=./目录甲' --root 'b=./目录乙' --output ./清单.jsonl --yes
```

仅 `--output` 不会写文件；扫描模式加 `--yes` 才写入新的 `.jsonl` 清单。失败项记录原因，其余来源继续扫描。
详见[命名规则、清单 schema 与脱敏样例](docs/document_batch.md)。

```powershell
uv run file-toolbox document-batch --root 'a=./目录甲' --review
uv run file-toolbox document-batch --root 'a=./目录甲' --review --output ./审阅报告.json --yes
```

审阅预览不显示正文；显式写出的报告含差异原文，分享前请脱敏。签章、审批、有效性和检索代表都由人确认，
工具不自动删除、覆盖或替换材料。见[离线审阅、差异契约及人工决定样例](docs/document_batch_review.md)。

补件或材料有改动时，在「文档整理」中重新扫描，点「续审…」选择上次保存的人工决定。[核对可保留的分组与待定材料](docs/document_batch_review.md#补件后继续审阅)后，应用到当前草稿，再另存决定。原件和旧决定文件保持不变。

命令行可用 `--review --resume-decisions 上次.json --decision-output 续审.json` 预览，确认后加 `--yes` 另存。

要比较两个版本，在「归组与复核」中选中两行，打开[候选关系](docs/document_batch_export.md#比较两份材料)。
可离线核对原文、记录关系或保留两份。可选的 AI 解读需要单独预览和确认发送。

```powershell
uv run file-toolbox document-batch --root 'a=./目录甲' --review --decisions ./人工决定.json --export-dir ./导出
uv run file-toolbox document-batch --root 'a=./目录甲' --review --decisions ./人工决定.json --export-dir ./导出 --yes
```

导出默认只读预览；`--yes` 才把人工确认的代表项**复制**到 `publish/<分类>/`，报告写入 `reports/`，
不覆盖已有文件，多根同路径目标冲突一个都不写。同一批次重跑只允许同哈希跳过或补提交取消/失败的条目，
选版变化、额外文件或损坏报告在写入前拒绝。见[导出计划、重跑规则与报告格式](docs/document_batch_export.md)。

### 可选的文档建议接口

文档整理默认离线运行。扫描、人工复核和导出均不请求模型，`--yes` 只确认本地写入。
开发者可通过[建议接口](docs/document_ai.md)预览目标服务、选定字段和证据片段，
经用户确认后向指定的兼容服务请求建议。启用后复核页与 CLI 的 `--ai-*` 选项只为**显式选中**的文件
请求分类、项目、年度、编号、版本、名称与目标目录：每个字段都必须引用证据，引用其他文件、与人工或
规则值不同、改扩展名的建议只能待核实或无效；发送前后都会核对输入文件是否被改写。建议与采纳分开保存，
采纳只改导出计划，人工值永远优先，全部拒绝后导出与没有建议时一致。

在复核表多选材料，点「本地增强…」可分别使用自托管 MinerU 解析扫描 PDF、TEI 补充语义候选。
两项默认关闭，发送前分别核对目标和范围。**MinerU 会上传选中的完整 PDF**，TEI 只接收预览中的
本地文本片段。结果仅供人工对照。详见[配置示例与模拟验证范围](docs/document_ai.md#本地增强操作)。

多份材料可用「批量建议…」：先离线生成逐项预览（并发上限、请求预算、重试次数、缓存时效在对话框的
「批次配置」里），确认后只按勾选发送，失败项可单独重跑，结果逐项复核、采纳仍走主页面；CLI 对应
`--ai-batch-preview`/`--ai-batch-send`（`--ai-only`/`--ai-skip`/`--ai-retry-failed`），报告发送、命中、
失败、取消、跳过的计数。见[按需批处理与可重建缓存](docs/document_ai.md#按需批处理与可重建缓存194)。
图形界面的「设置」页可填写地址、模型、超时和凭据环境变量名，
配置只保存凭据环境变量名，请勿粘贴密钥；详见[设置页](docs/settings.md)。
服务不可用时仍可继续人工复核。

### 日志与故障排查

GUI 把运行信息写入程序所在目录的 `.file_toolbox/logs/file-toolbox.log`（便携形态下数据
跟随程序一起携带，不落在用户主目录）；CLI 保持工作目录隔离，写入当前目录的
`.file_toolbox/logs/file-toolbox.log`（`document-batch` 不创建应用日志）。日志按 5 MiB 自动轮转并保留最近 5 份；
“关于”页可直接打开日志目录。界面出现“错误编号”时，请在反馈问题时附上该编号和对应时段的日志。

日志会记录操作类型、文件路径、异常调用栈和运行环境，不记录文档单元格、正文或发票内容。
分享日志前仍建议检查路径中是否包含不便公开的人员或项目名称。

界面无响应超过 10 秒时，程序会自动把所有线程的调用栈追加写入日志（含
“GUI 主线程疑似冻结”标记），恢复时记录本次冻结时长；反馈偶发卡死问题时请附上
对应时段的日志，线程栈会直接指向卡死位置。

## 工作方式

```mermaid
flowchart LR
    User["CLI / PySide6 GUI"] --> Command["命令与表单校验"]
    Command --> Plan["生成操作计划"]
    Plan --> Preview["预览与冲突检查"]
    Preview -->|"显式确认"| Core["file_toolbox/core"]
    Core --> History["历史 / 备份 / 恢复"]
    Core --> Files["本地文件系统"]
```

CLI 与 GUI 共享同一套 `file_toolbox/core` 实现。界面层负责收集输入与展示计划，核心层负责
规则解析、冲突检测和实际文件操作，因此新增能力时应先设计核心接口，再接入两个入口。

## 仓库地图

```text
file_toolbox/
├── cli/                 # Typer 命令、参数模型与终端输出
├── core/                # 文件操作、计划、历史与恢复
├── gui/                 # PySide6 窗口、控制器与生成界面
│   └── generated/       # .ui 生成布局与手写布局，分类见 scripts/regen_ui.py
└── gui_entry.py         # GUI 入口
tests/                   # 单元、集成与 CLI/GUI 回归测试
scripts/
├── regen_ui.py          # 生成/检查 Qt UI 代码
└── automation.py        # CI、构建与发布稳定入口
.ci/project.json         # 项目质量与发布契约
```

第一次阅读建议从 [`SOURCE_READING_GUIDE.md`](SOURCE_READING_GUIDE.md) 开始，沿一条
“重命名请求”纵向追踪 CLI、核心实现与测试。

## 开发与验证

```powershell
uv sync --frozen --all-extras
uv run ruff format --check .
uv run ruff check .
uv run mypy file_toolbox
uv run pytest
uv run python scripts/regen_ui.py --check
uv build
```

完整质量、构建和发布命令由 [`.ci/project.json`](.ci/project.json) 与
[`scripts/automation.py`](scripts/automation.py) 定义；GitHub PR 上的 `required` check 是最终门禁。

### 修改 GUI

`scripts/regen_ui.py` 登记了 `file_toolbox/gui/generated/` 中每个布局的来源。
修改 `UI_SOURCES` 中的页面时，编辑对应的 `.ui`，然后重新生成并校验：

```powershell
uv run python scripts/regen_ui.py
uv run python scripts/regen_ui.py --check
```

`HANDMADE` 中的布局直接编辑对应的 Python 文件，并运行 Ruff 和 mypy。

## 发布资产

正式 Release 精确包含 Portable ZIP、Velopack full/delta nupkg/feed、`checksums.txt`、
`build-identity.json` 与 SPDX SBOM，不生成 Setup 安装器。版本与资产由自动化脚本生成；
贡献者不应手改派生版本或手工创建正式 tag。

## 参与贡献

1. 先阅读 [源码阅读指南](SOURCE_READING_GUIDE.md) 和根目录 `AGENTS.md`。
2. 从 `main` 创建主题分支，保持改动聚焦。
3. 为行为变化补充相邻测试，并运行相关质量命令。
4. 使用 Conventional Commit 提交并发起 PR。

## 许可证

本项目基于 [LICENSE](LICENSE) 中的条款发布。


### CLI 确认与退出码

所有文件写入命令默认预览，添加 `--yes` 才执行。`mkdir` 和 `pdf` 也遵循此规则；
已有自动化脚本如需实际创建目录或生成 PDF，须显式补上 `--yes`。
PDF 默认只显示源文件与转换选项，不启动 Office 或生成输出，不代表转换已成功。

正常预览和全部成功执行返回 0。确认执行时，只要有失败（包括部分失败、重命名冲突、
历史保存失败）就返回非零，已成功的输出和失败路径仍在终端显示，避免重试时误认为没有写入。
取消、输入错误、资源释放失败同样不返回成功；业务失败通常为 1，Typer 参数错误为 2。
`mkdir --on-conflict` 只接受 `skip` 或 `merge`。PDF 和内容替换服务在异常与取消时也会释放资源，
收尾失败不会覆盖原处理错误。重命名预览发现冲突、内容替换预览没有匹配时仍返回 0。
`replace` 的规则无效或有文件无法预览时返回 1，并指出失败原因。
