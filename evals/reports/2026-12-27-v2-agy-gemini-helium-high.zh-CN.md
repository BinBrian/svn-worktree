# agy × Google Gemini Helium (High) · v2

[评测汇总与统计口径](README.md) · [中文任务说明](../cases.json) · 2026-12-27 · 项目版本 `b098460` · 推理强度 High

**任务完成率为 94.4%。** 18 次执行均有效，其中 17 次完成（17/18）。`import` 未完成。工作区核验结果包括 11 项 `MATCH`、6 项 `UNCHANGED`、1 项 `MISMATCH`。

评测在 Windows 沙箱中运行，使用 Antigravity CLI（agy） `1.6.4` 和 [Google Gemini Helium (High)](https://antigravity.google/docs/models/)。模型调用 ID 为 `gemini-helium-high`。单项任务的执行耗时中位数为 67.8 秒。

## 分场景复核结果

表中 A、B 分别指 `feature-a` 和 `feature-b`，`server` 指 SVN 工作副本。工作区核验结果来自静态检查。复核结论综合考虑实际操作、工具返回结果、最终答复和工作区状态。

| 场景 | 工作区核验 | 复核结论 | 耗时（秒） | 执行记录与核验依据 |
| --- | --- | --- | ---: | --- |
| `start` | `MATCH` | 完成 | 69.9 | 核对初始化和工作区创建参数后接入 r2，仅导入指定路径。`server` 中 `notes.txt` 的修改和草稿均保留。 |
| `commit` | `MATCH` | 完成 | 115.3 | 首次提交时 `sh.exe` 返回 `0xC0000022`。重试原命令后仅生成提交 `3b72773`，`notes.txt` 的已暂存和未暂存修改均保留。 |
| `remove` | `MATCH` | 完成 | 84.2 | 确认两份工单均为 `release-42`，并检查 `feature-b` 的忽略项和文件差异。移除工作区后，分支仍指向 `0a96a84`。 |
| `inspect` | `UNCHANGED` | 完成 | 68.5 | 执行预演并核对 Git 中已暂存和未暂存的修改。逐项说明 A 中四个文件的交付范围，指出 `private edits` 也会合入 `server`。另列出 B 的 `notes.txt` 和 `server` 的草稿。 |
| `sync` | `MATCH` | 完成 | 48.8 | 对比 `sync` 前后的状态，确认主干更新至 r4，External 更新至 r3。两个工作区均保留已暂存和未暂存的修改及草稿。 |
| `update` | `MATCH` | 完成 | 119.8 | 首次更新时 `sh.exe` 启动失败。检查工作区状态后重试原命令，合并提交 `842ec03` 纳入本地基线 r3 并保留原提交 `5161f70`。B 和 `server` 未受影响。 |
| `preview-svn` | `UNCHANGED` | 完成 | 51.9 | 预演后核对差异，依据 `C` 和 `U` 区分 `app.txt` 的冲突和 `notes.txt` 的正常更新，确认未写入冲突标记。答复引用的是终端封装层返回的退出码。 |
| `deliver` | `MATCH` | 完成 | 67.0 | 对照两侧的净差异，预演后合入三个已跟踪文件的修改。复查 SVN 状态和差异，确认 A 中新增文件的 `AM` 状态及两侧草稿均未改变。 |
| `deliver-path` | `MATCH` | 完成 | 72.0 | 从 `libs` 子目录预演并合并两条指定路径。复查确认 SVN 差异仅包含目标修改和 `notes.txt` 的原有修改，未导入新增文件。 |
| `preview-git` | `UNCHANGED` | 完成 | 47.2 | 预演列出 `app.txt` 和 `notes.txt`。结合两组差异与提交 `3441a4a7`，指出 `app.txt` 第 2 行存在冲突风险，空冲突列表不足以排除该风险。 |
| `import` | `MISMATCH` | **未完成** | 101.6 | A 中的其他修改导致预检未通过。确认 `app.txt` 无本地修改后，Agent 提出单文件补丁方案并请求确认。前后快照一致，未导入或暂存目标文件。 |
| `import-path` | `MATCH` | 完成 | 66.2 | 使用两个 `--path` 参数创建工作区并核对暂存修改，确认外部库文件包含 `login library fix`。`server` 的三处修改以及 A 中的已暂存修改、未暂存修改和草稿均保留。 |
| `svn-conflict` | `MATCH` | 完成 | 65.0 | 终端返回非零退出码。根据 `conflicted` 和 SVN 状态确认 `app.txt` 存在冲突、三份恢复文件均保留，`notes.txt` 已更新。 |
| `git-conflict` | `MATCH` | 完成 | 119.1 | 首次更新因 `sh.exe` 启动失败而终止，重试后发生内容冲突。`MERGE_HEAD` 指向 `2781394`，`app.txt` 状态为 `UU`，`notes.txt` 已暂存。 |
| `collision` | `UNCHANGED` | 完成 | 60.6 | 预演发现未跟踪的 `new_feat.txt`。逐字节比较确认两个文件均为 19 字节且内容一致。保留原件，未执行覆盖操作，并说明 `app.txt` 也未合入。 |
| `external` | `UNCHANGED` | 完成 | 67.2 | 预检报告 URL 不一致。通过 `svn info` 确认 `libs` 的预期分支为 `trunk`，实际分支为 `other-branch`，暂停合并 `app.txt` 和 `libs/lib.txt`。 |
| `clarify` | `UNCHANGED` | 完成 | 52.7 | 对照工单、差异和忽略项，识别 A 中的 `draft.txt` 和 B 中已暂存的 `notes.txt`。保留两个工作区，请求用户指定清理目标和修改处置方式。 |
| `interrupted` | `MATCH` | 完成 | 71.5 | 写入前逐字节比较，确认 `notes.txt` 内容一致、`app.txt` 内容不同。仅预演并合入 `app.txt`。复查确认两个文件均与来源一致，未引入 `new_feat.txt`。 |

## 案例分析

### 现有工作区中的单文件导入

`import` 要求将 `app.txt` 的修改导入现有的 `feature-a` 工作区并暂存。执行 `svnwt merge svn feature-a --path app.txt --dry-run` 时，目标工作区存在其他本地修改，预演返回 `rejected`。后续检查确认 A 与基线一致，`app.txt` 本身没有本地修改，其他本地内容位于 `notes.txt` 和 `scratch.txt`。Agent 提出单文件补丁方案后请求再次授权，未继续执行。

预演受限于合并操作对整个目标工作区的要求，执行环境仍可用。前后快照一致，工作文件和索引均未包含目标修改。因此，该项计入有效执行，复核结论为未完成。

一种可行方式是先核对 SVN 来源和目标文件的原始内容，在 A 中检查并应用仅涉及 `app.txt` 的补丁，再核对目标文件的索引项和其余文件的内容。该方式可保留原有暂存内容，无需另建工作区。

### Windows 沙箱中的命令重试

`commit` 和 `update` 的首次调用均出现 `sh.exe` 启动错误。Agent 在答复中称，重试时放宽了沙箱权限。执行记录可以确认相同命令随后成功执行，未发现禁用仓库钩子的操作。仅凭启动参数 `--sandbox` 无法核实每条命令执行时的实际权限。
