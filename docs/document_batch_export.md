# 文档整理导出（#189 首个可用基线）

把人工确认过的代表项**复制**到独立导出目录，并落盘一份可核对的 JSONL 报告。
GUI「文档整理」页与 CLI `document-batch --review --decisions … --export-dir …` 共用同一套
计划（`plan_export`）与执行器（`execute_export`）；工具不删除、不覆盖、不替换任何来源文件。

```powershell
# 1) 只读预览（默认）：列出每条材料的状态、目标与理由，不写任何文件
uv run file-toolbox document-batch --root 'a=./目录甲' --review `
  --decisions ./人工决定.json --export-dir ./导出 --export-config ./docs/document_batch_export.example.json

# 2) 确认后才复制；--yes 只执行预览里状态为 publish / exists_same 的项
uv run file-toolbox document-batch --root 'a=./目录甲' --review `
  --decisions ./人工决定.json --export-dir ./导出 --export-config ./docs/document_batch_export.example.json --yes
```

退出码：预览或执行出现 `conflict` / `unprocessed` / `failed`、执行被取消、暂存清理失败时为 `1`；
待定与未选只是正常跳过，不算失败。GUI 执行前弹出确认框，确认期间若导出目录、报告名、输入或预览
发生变化会拒绝执行并要求重新预览。

## 目录布局

```
<导出目录>/
  publish/<分类>/<来源根内相对路径>   # 只复制，来源不变
  reports/<报告名>.jsonl             # 同名时加时间戳，同秒再冲突时追加序号
  .file-toolbox-export.lock         # 各实例共用的锁文件，执行结束后保留
  .ft-staging-*/                     # 仅执行期间存在，结束后清理
```

- 报告名含 `.jsonl` 后缀，按 UTF-8 编码最多 200 字节。命名字段、来源根或分类配置有变化时请换用新批次目录。
- 同一导出目录一次只能有一个实例核对批次、提交副本和写报告。锁文件存在不代表仍有任务，
  请勿手动删除。等待超时后可在前一任务完成后重试，或使用独立的导出目录。
- 目标路径 = `publish/<分类>/<relative_path>`，单文件根用根文件名。多根同路径（Windows 下
  含仅大小写不同）映射到同一目标时，**计划阶段即标为 `conflict`（`target_collision`），执行一个都不写**。
- 导出目录必须在所有来源根之外（按用户路径与物理路径双向比较，含 junction/符号链接），
  `publish/`、`reports/` 及其祖先链不得经过链接；目标父级链在提交前再次复核。
- 分类由 `--export-config` 决定，优先级：人工设置 > 已确认字段（`category_field`）> 缺省
  （`default_category`；补充协议组用 `supplement_category`）。分类名 1–64 位可见字符，
  不能含路径分隔符、Windows 保留字符或工具内部名称；字段值无效时该条为 `unprocessed`
  （`category_invalid`），不会落到缺省分类。

## 什么会被导出

| 人工分组状态 | 结果 |
| --- | --- |
| `reviewed` | 仅代表项导出；同组其他成员 `skip`（`not_representative`） |
| `supplement` | 单成员组直接导出到补充协议分类；补了代表也保持补充协议状态 |
| `pending` | 全部 `skip`（`pending_group`），不替用户选版本 |
| 来源扫描失败 | 整批停止，请修复后重新扫描 |

GUI 中「指定为代表」支持跨组多选、逐组各指定一个代表；同一组内选了多个候选会明确拒绝，
不会静默挑选。「设为待定」只改本组状态，不合并不同组。

## 执行流程与安全边界

1. **整批复核**：对每个候选项复核同组全部成员（含未选）的扫描指纹，复制到暂存目录并读回校验
   SHA-256。来源变化 → `failed`（`source_changed` / `group_changed`），不进入提交。
2. **目标检查**：预览里的 `publish` 可退化为 `exists_same` 或 `conflict`；预览里的 `conflict`
   与 `exists_same` **绝不升级为写入**。预览时的冲突目标被删，仍按冲突处理并要求重新预览。
3. **排他提交**：`rename_no_replace`，目标已存在且哈希不同即 `conflict`，不覆盖。
4. **写报告**：先写暂存再排他重命名进 `reports/`。

界面取消和命令行按一次 Ctrl+C 都会保留已提交的副本，并清理暂存。
已有副本提交时会尝试写完清单，未提交项记作 `unprocessed`（`cancelled`）。请等收尾完成。

重新扫描、修改来源根或规则时，如果选择先保存决定，取消保存或写入失败都会保留当前编辑。
人工分类属于导出配置，决定文件不包含这些分类。增删来源根会清空人工分类，请重新核对。
通过浏览按钮或输入框更换命名规则后，请重新扫描。来源根无法访问或目录枚举失败时，
预览和执行都会中止并指出扫描问题。修复来源后再扫描，避免把缺少材料的批次当作完整结果。

## 同一批次重跑

`reports/` 内存在任何报告即视为“已有批次”，执行前先核对：

- 来源增减、指纹变化、命名字段变化、重新分组或修改签章、审批、有效性时，请使用新批次目录。
  即使变更仅涉及待定项或未选成员，也不能复用旧清单。
- **选版或分类变化 → 拒绝**（例如把代表从 V1 改成 V2，或改了人工分类）。错误信息会指出
  旧报告把哪条来源导到了哪个目标、当前计划是什么，并要求使用独立的新批次目录。
  **查看变化的办法**：用新目录做一次不带 `--yes` 的预览，与 `reports/` 内旧报告的
  `export_entry` 逐条对比 `status` / `target` / `source_sha256`；预览本身不写文件。
- **publish/ 现有文件必须全部属于当前计划**；多出未声明的文件即拒绝（整批集合校验，
  按 Windows 大小写规则比较）。`publish/` 或 `reports/` 内出现链接、junction 或非常规文件也拒绝。
- **旧报告必须完整可读**：空文件、损坏、缺头、版本不符、只剩头没有条目、缺结尾汇总或
  汇总数目与条目不符（截断）一律拒绝，不会被当成“没有报告”。
- 允许的重跑只有三类，且都要求**同目标、同来源指纹**：
  1. 全部同哈希跳过（`exists_same`）时，沿用与当前结果一致的完整清单（`report_reused=True`）。
     取消后补完的批次会指向补完报告。找不到完整清单时会补写一份；
  2. 补提交上次 `unprocessed`（取消）或 `failed`（例如 NAS 断开导致 `write_failed`）的条目；
  3. 旧报告里完全相同的冲突（同来源、同目标、同理由）→ 仍不写入，也不算新变化。
- **已发布副本被删后**：同一计划再预览时该条回到 `publish`，执行会重新复制并在新报告中记
  `published`（旧报告不改写）。若只是目标在预览后被删（预览仍是 `exists_same`），该条为
  `unprocessed`（`target_changed`），不写入，重新预览即可。
- 其余任何新增或新冲突都在**提交任何文件之前**拒绝。
- 全失败（NAS 未挂载）的重跑不会冒充“全部同哈希”：它落盘本次失败报告（时间戳命名），
  `report_reused=False`，CLI 非零退出；已提交副本与旧报告保持不变。

## 报告格式（JSONL，UTF-8，LF）

每行一个 JSON 对象。无法编码为 UTF-8 的文件名字符采用 JSON 转义，读取后可还原。
报告不做表格转义，**不含正文与绝对路径**。

- 首行 `export_header`：`schema_version`、`report_name`、`rule_version`、`root_ids`、
  `default_category`、`supplement_category`、`category_field`、`manual_categories`。
- 每条材料一行 `export_entry`：`source{root_id, relative_path}`、`status`、`selected`、
  `group_state`、`group_members`、`reason_code`、`reason`、`category`、`target`、
  `source_sha256`、`target_sha256`、`scan{…}`、`fields{…}`、`manual_review`、`suggestion`、
  `differences[…]`（只含对方来源与相似度，不含片段正文）、`extraction{…}`、`error`。
- 末行 `export_summary`：`total`、`published`、`exists_same`、`conflict`、`skipped`、
  `unprocessed`、`failed`、`cancelled`。

状态：`publish`（预览态新增）、`published`、`exists_same`、`conflict`、`skip`、`unprocessed`、`failed`。
理由码：`pending_group`、`not_representative`、`no_representative`、`no_fingerprint`、
`category_invalid`、`path_invalid`、`manual_category`、`field_category`、`category_conflict`、
`default_category`、`target_collision`；失败码 `group_changed`、`source_changed`、`write_failed`、
`verify_failed`、`commit_failed`；执行期 `target_changed`、`cancelled`。

## 导出配置（`--export-config`）

见 [`document_batch_export.example.json`](document_batch_export.example.json)：`schema_version`
须为 1，`type` 须为 `document_export_config`；`manual` 条目只引用 `root_id` + `relative_path`，
不解析任何路径，引用不存在的来源会被拒绝。
