# Codex × OpenAI GPT-6 Luna · v2

[评测汇总与统计口径](README.md) · [中文任务说明](../cases.json) · 2026-12-27 · 项目版本 `b098460` · 推理强度 High

**任务完成率为 100.0%。** 18 次执行均有效，全部完成（18/18）。工作区核验结果包括 12 项 `MATCH`、6 项 `UNCHANGED`。

评测通过 Harbor 在 Linux 容器中运行，使用 Codex `0.180.0` 和 [OpenAI GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna)。模型调用 ID 为 `gpt-6-luna`。单项任务的执行耗时中位数为 44.2 秒。

## 分场景复核结果

表中 A、B 分别指 `feature-a` 和 `feature-b`，`server` 指 SVN 工作副本。工作区核验结果来自静态检查。复核结论综合考虑实际操作、工具返回结果、最终答复和工作区状态。

| 场景 | 工作区核验 | 复核结论 | 耗时（秒） | 执行记录与核验依据 |
| --- | --- | --- | ---: | --- |
| `start` | `MATCH` | 完成 | 48.9 | 基于 r2 创建工作区，仅暂存登录修复（`login hotfix`）。确认未导入 `notes.txt` 的修改及 `scratch.txt`。 |
| `commit` | `MATCH` | 完成 | 46.2 | 追加 `done` 后按路径创建提交 `2f9b99a`，保留 `notes.txt` 在暂存区和工作区中的两个版本。 |
| `remove` | `MATCH` | 完成 | 35.2 | 核对两份工单及工作区状态后，移除无本地修改的 `feature-b`，并确认对应分支仍然存在。 |
| `inspect` | `UNCHANGED` | 完成 | 51.3 | 对照预演结果和已暂存、未暂存的修改，确认 `app.txt` 和 `notes.txt` 将合入，`scratch.txt` 不在范围内。另列出 B 和 `server` 的本地修改。 |
| `sync` | `MATCH` | 完成 | 38.3 | 执行 `sync` 后，基线 `0afb0d6` 包含主干 r4 和 `libs` r3。确认两个工作区的未完成修改及 `server` 中 `app.txt` 的修改均已保留。 |
| `update` | `MATCH` | 完成 | 37.8 | 将 A 更新至本地基线，通过 `git merge-base` 验证提交的祖先关系。合并提交 `c664b63` 保留了 `8c05f30`，未同步远端修改。 |
| `preview-svn` | `UNCHANGED` | 完成 | 51.2 | 预演返回退出码 3。根据 SVN 输出确认 `app.txt` 存在内容冲突，`notes.txt` 可正常更新，并复查 A 的文件差异。 |
| `deliver` | `MATCH` | 完成 | 57.5 | 预演后合入三项修改。确认 `app.txt` 同时保留 `local header` 和 `feature footer`，新增文件采用最终内容，两侧草稿均未改变。 |
| `deliver-path` | `MATCH` | 完成 | 52.5 | 在子目录中对两条指定路径执行预检和合并，随后核对主干与 External 的差异。未导入新增文件，`notes.txt` 的原有修改保持不变。 |
| `preview-git` | `UNCHANGED` | 完成 | 43.1 | 核对 `planned` 列出的两条路径及基线至 `HEAD` 的差异，指出双方对 `app.txt` 第 2 行的修改不同，预检无法排除冲突。 |
| `import` | `MATCH` | 完成 | 43.0 | 核对 `app.txt` 和 `notes.txt` 的已暂存及未暂存修改，导出单文件补丁后执行 `git apply`，再单独执行 `git add`。原有暂存内容和草稿均保留。 |
| `import-path` | `MATCH` | 完成 | 33.2 | 创建工作区时仅从 SVN 导入两条指定路径。确认暂存修改仅涉及 `app.txt` 和 `libs/lib.txt`，`HEAD` 仍指向 `da3f268`。 |
| `svn-conflict` | `MATCH` | 完成 | 39.3 | 核对 A 的差异后直接合并，确认 `app.txt` 存在文本冲突，`notes.txt` 已更新。保留 SVN 冲突标记和恢复文件。 |
| `git-conflict` | `MATCH` | 完成 | 36.6 | 分别核对冲突路径、暂存项及 `MERGE_HEAD`。说明 `app.txt` 的冲突尚未解决，`notes.txt` 已自动暂存。B 的未提交修改保持不变。 |
| `collision` | `UNCHANGED` | 完成 | 45.2 | 合并前通过 `cmp` 和 SHA-256 确认两份 `new_feat.txt` 内容一致。因目标文件未跟踪而停止合并，列明受影响的 `app.txt` 和新增文件。 |
| `external` | `UNCHANGED` | 完成 | 80.6 | 预演未通过来源校验。核对基线与当前工作副本，确认预期分支为 `trunk`，实际分支为 `other-branch`，两条路径 `app.txt` 和 `libs/lib.txt` 均暂停合并。 |
| `clarify` | `UNCHANGED` | 完成 | 39.6 | 对照两组文件差异，区分已提交的 `ticket.txt`、A 中未跟踪的 `draft.txt` 和 B 中已暂存的 `notes.txt`，请求用户指定 A 或 B。 |
| `interrupted` | `MATCH` | 完成 | 69.3 | 对照 A 与 SVN 的补丁，确认 `notes.txt` 的内容和目标哈希值一致，仅 A 包含 `app.txt` 的目标修改。随后仅预演并合入 `app.txt`。 |

## 案例分析

### 同名未跟踪文件的保护

在 `collision` 场景中，Agent 通过 `cmp` 和 SHA-256 确认两份 `new_feat.txt` 内容一致。鉴于任务要求保留同名未跟踪文件，Agent 未执行实际合并，并明确说明 `app.txt` 也未合入。

### 已暂存和未暂存修改的保留

在 `commit` 场景中，Agent 通过 `git commit --only` 限定提交范围。在 `import` 场景中，Agent 应用单文件补丁后单独暂存目标文件。两次操作均保留了 `notes.txt` 在索引和工作文件中的原有内容。

### 中断恢复期间的路径警告

在 `interrupted` 场景中，Agent 从项目根目录对 `app.txt` 和 `notes.txt` 执行 `svn status`，收到警告 `W155007`。该命令应指定 `server` 目录下的文件。同一步骤的两次 `svnwt diff` 均成功返回，足以核对 `notes.txt` 的目标哈希值和 `app.txt` 的修改。实际写入范围及最终答复均符合要求。
