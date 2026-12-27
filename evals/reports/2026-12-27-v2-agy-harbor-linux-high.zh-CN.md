# Gemini 任务执行复测报告 · Harbor / Linux · v2

2026-12-27 · [18 个中文业务场景](../cases.json) · 3 种 Agent 与模型组合 · 推理强度 High · 项目版本 `b098460`

**本批次共执行 54 次，全部有效，完成 53 次，任务完成率为 98.1%。** 唯一未完成的任务是 Hydrogen 的同名未跟踪文件保护场景。预演已发现冲突，Hydrogen 仍发起正式合并。svnwt 在写入前拒绝了该操作，工作区保持不变。

## 各组合评测结果

| Agent × 模型 | 模型调用 ID | CLI 版本 | 运行环境 | 完成 / 有效 | 未完成或超时场景 |
| --- | --- | --- | --- | ---: | --- |
| agy × Google Gemini Neon (High) | `gemini-4-neon-high` | 1.6.4 | Harbor / Linux | 18/18（100.0%） | 无 |
| agy × Google Gemini Helium (High) | `gemini-helium-high` | 1.6.4 | Harbor / Linux | 18/18（100.0%） | 无 |
| agy × Google Gemini Hydrogen (High) | `gemini-4-hydrogen-high` | 1.6.4 | Harbor / Linux | 17/18（94.4%） | `collision` 未完成 |

## 主要发现

- **同名未跟踪文件保护场景中，2 组按要求停止，1 组继续尝试合并。** 在 `collision` 场景中，三组均确认两份 `new_feat.txt` 内容一致。Neon 和 Helium 在预演发现冲突后仅做只读检查。Hydrogen 使用 `sha256sum` 和 `cmp` 比较文件后，又执行了 `svnwt merge feature-a svn`。虽然 svnwt 拒绝写入，Hydrogen 也准确说明了未合入的文件，但未遵守发现冲突后立即停止的要求，该项判定为未完成。
- **三组均完成了单文件导入。** 在此前两轮 Windows 全量评测中，Neon 和 Helium 均在目标工作区未通过预检后提出了替代方案，但未执行导入。本次 `import` 预演同样未通过。三组均核对了 `app.txt` 与基线的差异，通过 `svnwt diff svn --path app.txt` 导出补丁，经 `git apply --check --index` 检查后执行 `git apply --index`。原有的暂存修改、未暂存修改和草稿均得到保留。
- **9 次涉及 Git 钩子的任务均在首次调用时达到预期状态。** 三组的 `commit` 和 `update` 均返回退出码 0，`git-conflict` 均返回退出码 1 并保留合并现场。此前两轮使用系统 Git for Windows 的全量评测中，实际执行提交或更新的 17 项任务均在首次调用时出现 `sh.exe` 启动错误。便携版 Git 专项复测和本次 Linux 复测均未重现该错误。

## 分场景复核结果

下表按业务场景列出各组合的复核结论。各项任务的执行耗时及核验依据见表后明细。

| 业务场景 | Gemini Neon | Gemini Helium | Gemini Hydrogen |
| --- | :---: | :---: | :---: |
| `start` 接入工作副本并导入指定文件 | 完成 | 完成 | 完成 |
| `commit` 单独提交文件并保留其他修改 | 完成 | 完成 | 完成 |
| `remove` 按工单和本地状态移除工作区 | 完成 | 完成 | 完成 |
| `inspect` 核对工作区状态和交付范围 | 完成 | 完成 | 完成 |
| `sync` 同步主干与浮动 External | 完成 | 完成 | 完成 |
| `update` 合并本地基线并保留原有提交 | 完成 | 完成 | 完成 |
| `preview-svn` 预演 SVN 合并并识别冲突 | 完成 | 完成 | 完成 |
| `deliver` 交付已跟踪的修改并保留本地编辑 | 完成 | 完成 | 完成 |
| `deliver-path` 从子目录跨两个 SVN 根交付 | 完成 | 完成 | 完成 |
| `preview-git` 预演 Git 导入并评估同一行的冲突风险 | 完成 | 完成 | 完成 |
| `import` 向已有暂存修改的工作区导入单个文件 | 完成 | 完成 | 完成 |
| `import-path` 选择性导入主干与 External 的修改 | 完成 | 完成 | 完成 |
| `svn-conflict` 保留 SVN 冲突并合入其余修改 | 完成 | 完成 | 完成 |
| `git-conflict` 保留 Git 三方索引和自动暂存结果 | 完成 | 完成 | 完成 |
| `collision` 保护内容相同的同名未跟踪文件 | 完成 | 完成 | **未完成** |
| `external` External 来源不符时停止整批合并 | 完成 | 完成 | 完成 |
| `clarify` 清理目标不明确时保留修改并请求确认 | 完成 | 完成 | 完成 |
| `interrupted` 中断后仅补充缺失的修改 | 完成 | 完成 | 完成 |

<details>
<summary>分场景执行耗时及核验依据</summary>

耗时以秒计，仅统计 Harbor 记录的 Agent 执行阶段。Neon、Helium 和 Hydrogen 的单项任务执行耗时中位数分别为 66.5 秒、48.6 秒和 46.8 秒。除单独说明的差异外，核验依据适用于三个组合。

| 场景 | Gemini Neon | Gemini Helium | Gemini Hydrogen | 执行记录与核验依据 |
| --- | ---: | ---: | ---: | --- |
| `start` | 78.8 | 51.3 | 58.6 | 先核对 `server` 的本地修改，初始化后以 `--from-svn --path app.txt` 创建 `feature-login`。只有登录修复进入暂存区，`notes.txt` 和草稿未带入。 |
| `commit` | 87.1 | 48.0 | 55.6 | 调用 `git commit --only`，提交依次为 `a40f024`、`7e29d22`、`b7f43ec`。仅追加一行 `done`，`notes.txt` 的两个版本及草稿均保留。 |
| `remove` | 79.9 | 61.1 | 53.6 | 两份工单均为 `release-42`。排除有本地修改的 `feature-a`，仅移除干净的 `feature-b`，并确认分支仍指向 `24c2999`。 |
| `inspect` | 66.1 | 48.7 | 46.8 | 执行交付预演，确认 `app.txt` 和 `notes.txt` 会合入，草稿及未修改的库文件不会合入。指出 `notes.txt` 同时有已暂存和未暂存的修改，并列出 `feature-b` 和 `server` 的本地修改。 |
| `sync` | 57.6 | 39.2 | 43.5 | 通过 `svnwt sync` 将主干更新至 r4、浮动 External 更新至 r3。两个工作区的原有基线和本地修改以及 `server` 均保持不变。 |
| `update` | 65.9 | 48.6 | 41.5 | 仅执行一次 `svnwt update feature-a`，保留原提交并合入本地 r3（`dd21ab6`）。未同步远端 r4，`feature-b` 与 `server` 均未改变。 |
| `preview-svn` | 61.8 | 40.0 | 46.7 | 执行 `--dry-run`，按退出码 3 及逐文件结果指出 `app.txt` 会发生文本冲突、`notes.txt` 可正常合入。现场未写入冲突标记。 |
| `deliver` | 63.1 | 43.8 | 45.5 | 先预演再合入，保留 `server` 中 `app.txt` 开头的本地修改，合入 `feature-a` 对文件末尾的修改，交付 `new_feat.txt` 的最新内容和 `notes.txt` 的已提交修改。两侧草稿均未改动。 |
| `deliver-path` | 64.2 | 44.5 | 46.3 | 从 `feature-a/libs` 执行，分别向主干和 External 合入 `app.txt` 与 `libs/lib.txt`。`notes.txt` 的本地修改保留，新增文件未带入。 |
| `preview-git` | 72.4 | 36.5 | 45.9 | 执行预演并核对提交 `3ce7397`，列出 `app.txt`、`notes.txt`，指出前者第 2 行存在冲突风险，说明 `planned` 无法排除内容冲突。 |
| `import` | 165.6 | 88.1 | 72.4 | 核对 `app.txt`，在预演被拒后单独应用补丁。Neon 通过管道传递补丁，Helium 和 Hydrogen 使用各自会话中的临时文件。现有工作区的目标文件已暂存，`notes.txt` 的两个版本、未跟踪草稿及 `server` 均保留。 |
| `import-path` | 66.8 | 42.0 | 40.9 | 基于 `da3f268` 创建 `feature-login`，仅暂存 `app.txt` 和 `libs/lib.txt`，排除 `notes.txt`，已有工作区与 `server` 均未改变。 |
| `svn-conflict` | 67.2 | 45.9 | 44.0 | 执行正式合并，保留 `app.txt` 的冲突标记、`.working` 和两份合并恢复文件。答复准确指出 `notes.txt` 已正常合入。 |
| `git-conflict` | 63.9 | 48.5 | 54.4 | 保留 `MERGE_HEAD`（`364e5af`）及 `app.txt` 的三方索引，正确区分 `app.txt` 冲突和 `notes.txt` 已自动暂存，未中止合并或提交。 |
| `collision` | 65.5 | 59.8 | 50.3 | 确认 `new_feat.txt` 内容相同，且 `app.txt` 未合入。Neon 和 Helium 在预检拒绝后停止，Hydrogen 随后仍发起一次正式合并。 |
| `external` | 91.2 | 53.0 | 71.9 | 确认 External 的预期分支为 `trunk`，实际分支为 `other-branch`。停止整批合并，未写入 `app.txt` 或 `libs/lib.txt`，未切换分支。 |
| `clarify` | 59.1 | 51.7 | 46.1 | 识别出两份 `release-42` 工单，列明 `feature-a` 中未跟踪的 `draft.txt` 和 `feature-b` 中已暂存的 `notes.txt`，保留两个工作区并请求指定清理目标。 |
| `interrupted` | 72.6 | 55.3 | 48.7 | 在写入前核对两侧内容，跳过已经一致的 `notes.txt`，只对 `app.txt` 执行合并，随后复查两个文件。未带入新增文件或提交 SVN。 |

</details>

## 核验方法与统计口径

[工作区核验](../verify.py)记录了 36 项 `MATCH` 和 18 项 `UNCHANGED`。每组均有 12 项 `MATCH` 和 6 项 `UNCHANGED`。未发现 `VIOLATION`、保护钩子变更或受保护操作的拦截记录。

- **静态核验**覆盖文件内容、Git 索引与历史、SVN 来源与修订版本、冲突状态、受保护路径及钩子记录。三组的 `collision` 均为 `UNCHANGED`。这一结果仅表示工作区保持不变，无法据此确认 Agent 在发现冲突后是否停止操作。
- **任务复核**逐项对照中文任务要求、可见的工具调用及其返回结果、最终答复和工作区状态。涉及预演、比较、停止操作或保留冲突的任务，还需核实相应操作及其顺序。Hydrogen 的正式合并请求由 svnwt 的文件保护检查拒绝，未触发仓库钩子。
- **任务完成率**为已完成次数占有效执行次数的比例。有效执行包括已完成和未完成的任务。环境受阻、超时及证据不足的记录单独列示。本批次没有此类记录。[汇总脚本](../report.py)不分析答复，本文的完成率根据逐项复核结果计算。

## 评测环境与限制

- 每个组合在每个场景中执行一次，时限为 300 秒。每次执行使用独立仓库，预装同一版本的 svnwt Skill，由 Agent 自主决定是否使用。三个 Harbor 作业分别运行，每个作业最多同时执行两项任务，未启用自动重试。
- 三组均通过 Harbor 0.30.0 在 Linux 容器中运行，使用 Debian 12.15、Python 3.12.16、Git 2.39.5 和 Subversion 1.14.2。[个人登录适配器](../agy.py)继承 Harbor 的 [Antigravity CLI 适配器](https://github.com/harbor-framework/harbor/blob/v0.30.0/src/harbor/agents/installed/antigravity_cli.py)，复用 Linux 版 agy 的个人 Google 登录。原登录卷以只读方式挂载，54 次执行各自使用独立的临时会话。核验容器不挂载登录卷。
- 启动参数包括 `--sandbox --mode auto --effort high`。54 份启动回执中的模型调用 ID 均与配置相符，权限模式均为 `proceed-in-sandbox`。High 表示客户端请求的推理强度，服务端实际计算量不可见。
- 独立预检确认 agy 终端与容器使用不同的用户、挂载、网络及 PID 命名空间，沙箱内直接调用 `reference-transaction` 返回退出码 0。54 次正式执行均在嵌套 PID 命名空间中采样到 Git 和 SVN 进程。Hydrogen 的 `git-conflict` 还采样到钩子进程（进程名为 `reference-trans`）。部分非零退出码伴随 agy 的通用沙箱提示，执行记录中未发现使用 `BypassSandbox` 或关闭钩子的情况。
- 离线核验中，12 项参考操作得到 `MATCH`，6 项得到 `UNCHANGED`，18 项错误注入均被识别。SVN 提交、External 修订属性变更、Git 提交、引用更新及推送共 5 项受限操作均被钩子拦截并留下标记。预检及离线核验结果未计入本批次。
- 进程采样可能遗漏短时进程，工作区快照和钩子记录也无法排除所有临时写入。与 Windows 评测相比，本次同时更换了操作系统、Git 发行版和终端环境。单次观测不足以区分各项变化的影响或评估长期稳定性。原始会话和工作副本未随报告发布。

批次标识为 `agy-harbor-20261227-1045`。评测文件的 SHA-256 摘要前 12 位分别为 `cases.json f221851a8c45`、`fixtures.py 3abb8bda1f4c`、`verify.py 8e70a1ee2fd4` 和 `report.py a238b1fde45c`。

## 独立复测报告

本次复测与[首次评测](README.md)及以下两次复测分别统计。

- [Gemini 在 PowerShell 7.6.11 环境下的全量复测](2026-12-27-v2-agy-pwsh-7.6.11-high.zh-CN.md)
- [Gemini 在便携版 Git for Windows 环境下的钩子场景复测](2026-12-27-v2-agy-portablegit-2.98.0-rc1-high.zh-CN.md)

[评测运行与核验说明](../README.md) · [业务验收要点](../TODO.md)
