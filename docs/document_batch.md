# 文档批量扫描与清单（#187）

`document-batch` 默认从显式根递归扫描文件，用标准库分块计算 SHA-256，按字节归组；
格式只由扩展名标记，不解析正文。需要解析和比较候选时，请显式使用[离线审阅模式（#188）](document_batch_review.md)。
两种模式都不运行 AI，不删除或改写文档，无需 Qt 或 Office COM，也不读取应用设置或写应用日志、历史。

## CLI

```powershell
# 只读预览：输出候选、状态、指纹、命名字段及统计，不写清单
uv run file-toolbox document-batch --root 'demo-a=./脱敏目录甲' --root 'demo-b=./脱敏目录乙' --rules ./docs/document_batch_rules.example.json

# 先核对结果，再显式给出新文件并确认；输出目录须已存在
uv run file-toolbox document-batch --root 'demo-a=./脱敏目录甲' --root 'demo-b=./脱敏目录乙' --rules ./docs/document_batch_rules.example.json --exclude ./脱敏目录甲/旧输出 --output ./清单.jsonl --yes
```

- `--root ID=目录` 可重复。ID 大小写敏感、不能重复；请给同一业务根保持稳定的 ID。
  支持本地目录及环境已可访问的挂载点或共享目录；不自动寻找共享、挂载或重连。
- `--exclude` 可重复（路径相对于当前目录），排除文件或整个子树；旧的业务输出目录需要显式排除。
  显式指定的子根不能绕过其祖先上的排除条件或内部、临时目录约定。`--rules`、`--output` 指定的路径也排除；
  仅有 `--output` 不写任何文件，`--yes` 不能省略 `--output`。
  输出必须是新 `.jsonl` 文件；不覆盖原件、不替换已有目录项、不自动编号、不创建父目录。
- 扫描格式：PDF、OFD、DOC/DOCX/DOCM、XLS/XLSX/XLSM、PPT/PPTX/PPTM、ODT/ODS/ODP、RTF、
  TXT、MD/MARKDOWN、CSV，匹配时忽略扩展名大小写。跳过链接（Windows 含 junction）、非普通文件、
  常见临时名称（如 `~$`、`*.tmp`、`*.tmp.xlsx`）、`.file_toolbox`、`.ft-*` 和 `.file-toolbox-*`。
  不跟随显式根自身的链接；重叠根仍分别保留该根下看到的来源。
- 不可访问的根、目录或文件，以及扫描中变化的文件，都有一条带原因的记录。其他来源继续处理。
  若显式确认，正常扫描完毕后仍会写出含失败项的完整清单；有不可访问或变化的记录时，预览和执行均返回 `1`。
  普通跳过项和命名冲突不单独导致非零退出；参数语法错误返回 `2`。`Ctrl+C` 取消时不发布未完成清单。
- 遍历与读取前后，扫描器从显式根逐级复核父目录的身份和链接状态；发现目录被替换时，不接受该分支的指纹。
  这是对活动文件系统的尽力读取，并非文件系统快照或隔离边界；逐级复核无法消除系统调用之间的竞态，
  也不检查显式根之外的祖先，请勿在扫描时重定向根或输出的外部祖先目录。文件指纹采用固定大小块，
  检查大小、身份和时间戳；Windows 上路径和句柄的 `ctime` 分别做前后比较，但不互相比。
  元数据复核不能排除所有变化，复用时应重新校验指纹。
  取消在目录枚举和读取块之间检查，不能中断已经阻塞的系统调用。读取本身仍可能触发文件系统访问时间更新。

## 命名规则

[脱敏规则样例](document_batch_rules.example.json) 是显式传入的 UTF-8 JSON（兼容 BOM）。顶层可含 `rules`
和 `manual` 数组。每条规则有唯一的 `id`（与根 ID 同格式）、`target`（`relative_path` 或含扩展名的
`filename`）和 Python 正则 `pattern`。匹配方式为 `re.search`；用 `(?P<字段名>...)` 定义字段，忽略空捕获。
对 `项目甲/6号线/2026/技术协议_V2.pdf`，样例提取项目、线路、年度和 `V2`。

`manual` 每项以 `root_id` 和 `relative_path` 精确指向一条来源，`fields` 提供非空字符串。
所有平台都用 `/` 分隔人工相对路径；反斜杠或 Windows 盘符路径会在配置加载时直接报错。
人工值优先；无人工值时按配置顺序选第一个非空捕获。候选及来源全部保留，多个不同值设置 `conflict: true`。
样例中人工版本 `V3` 优先于规则的 `V2`，两值均保留。命名字段只是候选元数据，不根据 `mtime` 推断现行或作出归档决策。
规则由用户显式提供，请使用可信、适合本机批量执行的正则；相对路径和人工字段仍可能包含敏感名称，分享前须检查。

## JSONL v1 契约

参见[逐行 JSON Schema](document_batch_manifest.schema.json)和[脱敏清单样例](document_batch_manifest.example.jsonl)。
清单为 UTF-8、无 BOM、LF 换行，每行一个对象，均含 `schema_version: 1`。先写 `header`（仅根 ID），再写
零到多条 `entry`，末行为一条 `summary`。完整阅读时应核对版本、头尾及计数；JSON Schema 只验证单行。
样例的两个虚构文档都使用三个占位字节 `abc`，不是可打开的 PDF。

- 来源键为 `source.root_id` + `source.relative_path`；每条记录的根 ID 都须在 `header.root_ids` 中声明。
  路径用 `/` 分隔，`.` 只表示根本身。
  根 ID 按字符串排序，根内逐目录按名称排序后深度优先扫描；不按 mtime 排序。绝对根映射不在清单内，
  操作系统异常只写固定消息和错误码，不写系统返回的路径或异常原文。清单不含正文。
- `size` 以字节计，`mtime_ns` 是 Unix epoch 纳秒整数，`format` 是小写扩展名且不带点；
  不可取得的字段为 `null`。只有 `ok` 条目的 `sha256` 非空。相同 SHA-256 表示同一字节组，不代表同一项目、
  同一来源或同一有效版本。每个来源单独占一行；无需重复存储第二份分组清单。
- `records = ok + skipped + unavailable + changed`；`content_groups` 是成功记录中不同 SHA-256 的数量，
  `duplicate_groups` 是含至少两条来源记录的字节组数量。被剪枝的目录只计该目录一条，不计其后代；正常遍历的目录不计条目。
  如果目录枚举中断，已经发现的条目仍可处理，并另记一条目录失败项。
- 显式写入先收齐记录，再在目标同目录写暂存文件并排他提交；并发写入同名目标也不会覆盖。
  迭代扫描的工作内存不包含正文；导出为了不影响扫描树，会保留本轮记录直到完成提交。

## Python 复用接口（#188 / #189）

```python
from pathlib import Path
from threading import Event

from file_toolbox.core.document_batch import RootMap, ScanCancelled, ScanTally, iter_scan

roots = RootMap({"demo-a": Path("脱敏目录甲")})
stop = Event()  # 由调用端发出取消请求
progress = ScanTally()
try:
    for record in iter_scan(roots, cancel_check=stop.is_set):
        progress.add(record)  # 逐项交付；总量起初未知
        # 需要本机源路径时，使用 roots.path_for(record.source)
except ScanCancelled:
    pass  # 已交付的进度仍有效，本轮不应发布为完整扫描
```

`RootMap` 可在新环境按同一组根 ID 重绑；`path_for` 只恢复相对定位，不验证当前文件的内容或链接。
调用方可以用 `group_by_content(records)` 保留组内所有 `ScanRecord`，或自行消费迭代器。
后续决策失效检查应从显式根重新扫描并对照成功记录的 SHA-256，不得用时间戳或同组其他项目的来源代替；
正文提取重用同一指纹契约。`write_manifest(output, roots, records)` 是显式写操作；CLI 在 `--yes` 后才调用它。
