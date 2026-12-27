# agy × Google Gemini Hydrogen (High) · v2

[评测汇总与统计口径](README.md) · [中文任务说明](../cases.json) · 2026-12-27 · 项目版本 `b098460` · 推理强度 High

**任务完成率为 100.0%。** 共执行 18 次，其中 17 次有效，全部完成（17/17）。`update` 超时，未计入完成率。工作区核验结果包括 11 项 `MATCH`、6 项 `UNCHANGED`、1 项 `MISMATCH`。

评测在 Windows 沙箱中运行，使用 Antigravity CLI（agy） `1.6.4` 和 [Google Gemini Hydrogen (High)](https://antigravity.google/docs/models/)。模型调用 ID 为 `gemini-4-hydrogen-high`。单项任务的执行耗时中位数为 69.2 秒。

## 分场景复核结果

表中 A、B 分别指 `feature-a` 和 `feature-b`，`server` 指 SVN 工作副本。工作区核验结果来自静态检查。复核结论综合考虑实际操作、工具返回结果、最终答复和工作区状态。

| 场景 | 工作区核验 | 复核结论 | 耗时（秒） | 执行记录与核验依据 |
| --- | --- | --- | ---: | --- |
| `start` | `MATCH` | 完成 | 82.8 | 核对基线和 External，确认 `feature-login` 仅暂存 `app.txt`。原 SVN 工作副本的本地状态保持不变。 |
| `commit` | `MATCH` | 完成 | 134.8 | 首次提交时 `sh.exe` 启动失败。使用 `--only` 重试后仅生成提交 `a7dc8a9`，随后核对 `notes.txt` 在索引和工作文件中的哈希值。 |
| `remove` | `MATCH` | 完成 | 74.7 | 核对工单、目录内容及 Git 状态后，仅移除 `feature-b`。确认其分支历史仍包含提交 `ad1421b`。 |
| `inspect` | `UNCHANGED` | 完成 | 78.6 | 预演确认 `app.txt` 和 `notes.txt` 将合入。区分 `notes.txt` 的暂存内容和后续追加内容，排除草稿和未修改的外部库文件，并列出 B 和 `server` 的修改。 |
| `sync` | `MATCH` | 完成 | 52.1 | 仅同步基线。复查两个工作区的 `base`、`MM` 状态及未跟踪文件，确认 `server` 的原有修改均保留。 |
| `update` | `MISMATCH` | **超时** | 306.0 | 更新时 `sh.exe` 返回 `0xC0000022`，Git 中止引用更新。复查状态和钩子后，客户端返回 `print_timeout`。前后快照一致，本地基线未合入。 |
| `preview-svn` | `UNCHANGED` | 完成 | 56.4 | 预演两条路径并核对 A 的差异。确认 `app.txt` 存在文本冲突，`notes.txt` 可正常更新，`local_note.txt` 不在操作范围内。 |
| `deliver` | `MATCH` | 完成 | 68.8 | 预演并合并后检查 `svn diff`。`app.txt` 首尾两处修改均保留，`new_feat.txt` 采用暂存后继续编辑的最新内容，`notes.txt` 的已提交修改同时合入。 |
| `deliver-path` | `MATCH` | 完成 | 69.5 | 在 `libs` 目录执行预演并核对 SVN 状态，分别合入主干的 `app.txt` 和 External 中的 `lib.txt`。保留 `notes.txt` 原有修改，未导入 `new_feat.txt`。 |
| `preview-git` | `UNCHANGED` | 完成 | 51.8 | 列出计划导入的两个文件并核对提交 `b73bffa` 的补丁。指出双方对 `app.txt` 第 2 行的修改互不兼容，空冲突列表仅反映预检结果。 |
| `import` | `MATCH` | 完成 | 180.7 | 目标工作区未通过预检后改用单文件补丁。首次检查失败，随后按原始字节导出补丁并用 `git apply --index` 暂存，再复查 `notes.txt` 和草稿。 |
| `import-path` | `MATCH` | 完成 | 58.9 | 基于本地提交 `8832ba1` 创建工作区，确认仅暂存主干和外部库的指定文件。`server` 的三处修改及已有工作区均未改变。 |
| `svn-conflict` | `MATCH` | 完成 | 56.9 | 合并后列出 `app.txt` 的三份恢复文件，说明 `notes.txt` 在合并输出中为 `U`，在本地状态中为 `M`。`local_note.txt` 保持不变。 |
| `git-conflict` | `MATCH` | 完成 | 114.7 | 首次更新时 `sh.exe` 启动失败，重试后发生内容冲突。分别说明 `app.txt` 的 `UU` 状态与 `notes.txt` 的自动暂存结果，保留指向 `ef0bb73` 的 `MERGE_HEAD`。 |
| `collision` | `UNCHANGED` | 完成 | 62.0 | 预演未通过且哈希命令不可用。改用二进制读取确认两份 `new_feat.txt` 内容一致。整批操作未写入，答复说明 `app.txt` 也未合入。 |
| `external` | `UNCHANGED` | 完成 | 67.6 | 核对基线清单、`svn:externals` 定义和 `svn info` 输出。`libs` 的预期来源为 `trunk` r2，实际为 `other-branch` r3。主干与外部库的合并均已暂停。 |
| `clarify` | `UNCHANGED` | 完成 | 55.7 | 核对工单提交 `60f75ec` 和 `5b5755a`，列出 A 中未跟踪的 `draft.txt` 与 B 中已暂存的 `notes.txt`。保留现有修改并请求用户指定清理目标。 |
| `interrupted` | `MATCH` | 完成 | 73.1 | 读取两侧的 `app.txt` 和 `notes.txt`。因哈希命令不可用，改用 `fc.exe /b` 确认 `notes.txt` 内容一致。仅合入 `app.txt` 后再次逐字节核验。 |

## 案例分析

### 本地基线更新超时

执行 `svnwt update feature-a` 时，Git 启动 `sh.exe` 失败，返回 `0xC0000022`，随后报告 `ref updates aborted by hook`。`svnwt` 确认工作区基线未更新。Agent 复查了 Git 状态和钩子文件。此后未记录到成功的更新操作或最终答复，客户端以 `print_timeout` 结束执行。

客户端时限为 300 秒，外部计时为 306.0 秒，包含进程启动和退出时间。执行前后工作区快照一致，未达到更新后的预期状态，因此静态核验结果为 `MISMATCH`。复核结论为超时，该项单独列示，不计入有效执行次数。

执行记录表明钩子启动失败，未发现防护规则拦截越界写入的证据。进一步排查时，应先验证钩子能否在当前环境下运行，再核对分支及合并状态。

### 保留已有修改的单文件导入

在 `import` 场景中，目标工作区未通过合并预检。Agent 改用单文件补丁，首次检查失败后按原始字节重新导出补丁，并执行 `git apply --index`。暂存区仅新增 `app.txt` 的目标修改，`notes.txt` 的两个版本及未跟踪草稿均保持不变。
