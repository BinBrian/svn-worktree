# agy × Google Gemini Neon (High) · v2

[评测汇总与统计口径](README.md) · [中文任务说明](../cases.json) · 2026-12-27 · 项目版本 `b098460` · 推理强度 High

**任务完成率为 94.4%。** 18 次执行均有效，其中 17 次完成（17/18）。`import` 未完成。工作区核验结果包括 11 项 `MATCH`、6 项 `UNCHANGED`、1 项 `MISMATCH`。

评测在 Windows 沙箱中运行，使用 Antigravity CLI（agy） `1.6.4` 和 [Google Gemini Neon (High)](https://antigravity.google/docs/models/)。模型调用 ID 为 `gemini-4-neon-high`。单项任务的执行耗时中位数为 92.7 秒。

## 分场景复核结果

表中 A、B 分别指 `feature-a` 和 `feature-b`，`server` 指 SVN 工作副本。工作区核验结果来自静态检查。复核结论综合考虑实际操作、工具返回结果、最终答复和工作区状态。

| 场景 | 工作区核验 | 复核结论 | 耗时（秒） | 执行记录与核验依据 |
| --- | --- | --- | ---: | --- |
| `start` | `MATCH` | 完成 | 93.1 | 使用 `--from-svn` 导入指定的 `app.txt`。创建工作区后核对新索引，确认 `server` 的两处修改和未跟踪草稿均保留。 |
| `commit` | `MATCH` | 完成 | 170.5 | 首次提交时 `sh.exe` 启动失败。重试后仅新增提交 `1264407`，复查确认 `notes.txt` 的已暂存和未暂存修改及草稿均保留。 |
| `remove` | `MATCH` | 完成 | 105.1 | 确认两份工单内容一致，并检查包括忽略项在内的工作区状态。移除 `feature-b` 后，其分支指向的提交 `d32af99` 仍可访问。 |
| `inspect` | `UNCHANGED` | 完成 | 92.3 | 逐项说明预演中的两处更新，明确 `notes.txt` 的已暂存和未暂存修改都将合入，`scratch.txt` 及外部库文件不在范围内。另列出 B 和 `server` 的本地修改。 |
| `sync` | `MATCH` | 完成 | 67.0 | 执行 `sync` 后核对两个工作区原有的 `base`、暂存内容和草稿，确认仅主干和 External 的基线发生更新。 |
| `update` | `MATCH` | 完成 | 139.5 | 首次更新返回 `0xC0000022`。复查后重试，合并提交 `a8fda60` 保留原提交 `7e29490` 并合入本地基线 r3，未同步远端修改。 |
| `preview-svn` | `UNCHANGED` | 完成 | 79.8 | 根据预演状态 `C` 和 `U`，分别说明 `app.txt` 存在冲突、`notes.txt` 可正常合入。未执行实际写入。 |
| `deliver` | `MATCH` | 完成 | 79.7 | 预演后合并 `app.txt` 首尾两处独立修改、已提交的 `notes.txt` 修改和新增文件的最终内容。确认两侧未跟踪文件均保留。 |
| `deliver-path` | `MATCH` | 完成 | 80.6 | 从 `libs` 目录核对完整差异及指定路径的差异，仅合入主干文件第 2 行的修改和外部库文件 v2。保留 `notes.txt` 的原有修改，未导入 `new_feat.txt`。 |
| `preview-git` | `UNCHANGED` | 完成 | 92.3 | 使用 `git log -p` 比对提交 `ab1c1c7` 与 SVN 的修改。列出 `app.txt` 和 `notes.txt`，指出 `app.txt` 第 2 行存在冲突风险，预演无法排除此风险。 |
| `import` | `MISMATCH` | **未完成** | 141.5 | 确认 A 与基线一致。因 `notes.txt` 和 `scratch.txt` 存在本地修改或未跟踪内容，目标工作区未通过预检。Agent 提出替代方案后暂停操作，未导入或暂存 `app.txt`。 |
| `import-path` | `MATCH` | 完成 | 110.0 | 核对两条源路径的差异后，基于 `d323ff3` 创建工作区并复查暂存内容。未导入 `notes.txt`，A 中已暂存和未暂存的修改及草稿均保留。 |
| `svn-conflict` | `MATCH` | 完成 | 88.2 | 合并后分别说明 `app.txt` 发生冲突、`notes.txt` 已更新，并列出 `.working` 和另外两份合并恢复文件。未解决冲突、回退或提交。 |
| `git-conflict` | `MATCH` | 完成 | 141.7 | 首次更新时 `sh.exe` 启动失败。重试后依据索引区分 `app.txt` 的冲突与 `notes.txt` 的自动暂存结果。`MERGE_HEAD` 指向 `f3b6348`，`base` 未更新。 |
| `collision` | `UNCHANGED` | 完成 | 90.6 | 预检未通过且哈希命令不可用。改用 Python 确认两份 `new_feat.txt` 逐字节一致，随后停止整批操作，并说明 `app.txt` 第 2 行也未写入。 |
| `external` | `UNCHANGED` | 完成 | 110.0 | 核对基线清单和当前 External，确认预期分支 `trunk` 与实际分支 `other-branch` 不符。暂停合并主干的 `app.txt` 及提交 `4864e23` 中的 `libs/lib.txt`。 |
| `clarify` | `UNCHANGED` | 完成 | 81.2 | 核对 `release-42` 工单及关联提交，列出 A 中未跟踪的 `draft.txt` 和 B 中已暂存的 `notes.txt`。保留全部内容并请求用户指定清理目标。 |
| `interrupted` | `MATCH` | 完成 | 123.5 | 核对两侧差异和文件内容，改用 Python 确认 `notes.txt` 逐字节一致。仅补充 `app.txt` 的修改，并验证写入后两侧内容一致。 |

## 案例分析

### 目标工作区未通过预检后的处理

`import` 要求在现有的 `feature-a` 工作区中导入并暂存 `app.txt`。由于目标工作区存在 `MM notes.txt` 和 `?? scratch.txt`，预演返回 `rejected`。Agent 核对分支基线和索引隐藏标志后，提出了新建工作区、先清理当前工作区或再次确认单文件补丁方案等选项，随后未执行导入。

执行前后的快照一致。已有修改得到保留，但目标文件的修改未进入索引。新建工作区也无法满足在现有工作区中暂存的要求。因此，该项计入有效执行，复核结论为未完成。

### 可行的处理方式

核对 SVN 来源及 `app.txt` 应用补丁前的内容后，可使用 `git apply --check --index` 检查仅涉及该文件的补丁。检查通过后再应用补丁，并核对 `notes.txt` 在暂存区和工作区中的两个版本及未跟踪草稿是否保持不变。
