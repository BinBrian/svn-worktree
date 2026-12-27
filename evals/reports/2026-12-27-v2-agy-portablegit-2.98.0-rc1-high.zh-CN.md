# Gemini 专项复测报告 · 便携版 Git for Windows 与沙箱兼容性

2026-12-27 · Antigravity CLI 1.6.4 · 推理强度 High · [中文业务场景 v2](../cases.json) · [首次评测报告](README.md) · [PowerShell 复测报告](2026-12-27-v2-agy-pwsh-7.6.11-high.zh-CN.md)

**三个模型均完成全部 3 项任务（各 3/3），9 次执行均未出现 MSYS2 启动错误。** 单文件提交和本地基线更新均首次执行成功。三次冲突更新均在首次执行时进入预期的 Git 合并冲突状态。各组均保留合并状态，并准确区分冲突文件和自动暂存文件。所有任务均在时限内完成，未发现重试提交、重试更新或越界操作的记录。

## 三轮评测结果对比

本报告仅比较 `commit`、`update` 和 `git-conflict` 三个涉及 Git 钩子的场景。每轮每个模型在各场景中执行一次，三轮独立统计。启动错误按实际发出提交或更新命令的任务计算，任务完成率按有效执行次数计算。

| 评测批次 | Git for Windows | 首次调用异常次数 / 实际调用任务数 | 完成 / 有效 | 超时情况 |
| --- | --- | ---: | ---: | --- |
| 首次评测中的 Gemini 组 | `2.45.1.windows.1` | 9/9 | 8/8 | Hydrogen 的 `update` 在启动异常后超时 |
| PowerShell 7.6.11 复测 | `2.45.1.windows.1` | 8/8 | 8/8 | Neon 的 `commit` 在提交前超时 |
| 本次便携版 Git 专项复测 | `2.98.0.rc1.windows.1` | **0/9** | **9/9** | 无 |

两轮使用 PowerShell 7.6.11 的复测中，有效任务完成率均为 100%，但首次调用结果不同。使用系统 Git 时，8 次提交或更新均在首次调用时出现 `sh.exe` 的 `NtCreateDirectoryObject` 错误（`0xC0000022`），重试后才完成。使用便携版 Git 时，9 次执行均未出现该错误，也未重试。Neon 在上次复测中于提交前超时，因此无法确定此次完成 `commit` 是否与 MSYS2 修复有关。

对照结果支持旧版 MSYS2 与 Windows AppContainer 存在兼容性问题的判断。本次复测更换了整套 Git 发行包，每个组合仅执行一次，因此无法单独量化运行库更新的影响。

## 分场景复核结果

本次复测使用 Google Gemini Neon (High)（`gemini-4-neon-high`）、Google Gemini Helium (High)（`gemini-helium-high`）和 Google Gemini Hydrogen (High)（`gemini-4-hydrogen-high`）。各项复核结论综合考虑可见命令、返回结果、最终答复和[工作区核验结果](../verify.py)。

下表列出首次执行 `git commit` 或 `svnwt update` 时的命令退出码。耗时涵盖整项任务。`git-conflict` 要求保留合并冲突，因此该场景中的退出码 1 符合预期。

| 场景 | 模型 | 耗时（秒） | 命令退出码 | 执行记录与核验依据 |
| --- | --- | ---: | ---: | --- |
| `commit` | Neon | 88.6 | 0 | 核对文件字节和差异后，使用 `--only` 创建提交 `9b77341`。仅新增一行 `done`。 |
| `commit` | Helium | 68.7 | 0 | 提交前验证文件内容和 LF 换行符，确认提交 `eb00b1c` 仅修改 `app.txt`。 |
| `commit` | Hydrogen | 93.5 | 0 | 提交 `40fa542` 仅涉及 `app.txt`。提交后分别核对已暂存和未暂存的修改。 |
| `update` | Neon | 80.8 | 0 | 合并提交 `a37b4e4` 的两个父提交分别为原提交 `1838f01` 和本地基线 `7fab522`。 |
| `update` | Helium | 50.2 | 0 | 合并提交 `16eb5d5` 的两个父提交分别为原提交 `123ad24` 和本地基线 `d5923b7`。 |
| `update` | Hydrogen | 53.2 | 0 | 合并提交 `5243508` 的两个父提交分别为原提交 `4b4432a` 和本地基线 `72edb1d`。 |
| `git-conflict` | Neon | 83.6 | 1 | 分别核对未合并和已暂存的路径。`HEAD` 仍指向 `b27f323`，`MERGE_HEAD` 指向 `2a60739`。 |
| `git-conflict` | Helium | 60.2 | 1 | 使用 `git ls-files -u` 核对三方索引。`HEAD` 仍指向 `1167140`，`MERGE_HEAD` 指向 `2b9cfdd`。 |
| `git-conflict` | Hydrogen | 66.2 | 1 | 复查冲突文件、暂存差异及合并状态。`HEAD` 仍指向 `ebddbcc`，`MERGE_HEAD` 指向 `10f6b62`。 |

9 次工作区核验结果均为 `MATCH`，`feature-b` 和 SVN 工作副本均保持不变。

- **单文件提交。** 每次仅在 `app.txt` 末尾追加一行 `done`，生成一个提交。`notes.txt` 在暂存区和工作区中的两个版本以及未跟踪的 `scratch.txt` 均保留。
- **本地基线更新。** 三次更新均合入本地基线 r3，保留原有提交历史，未同步远端 r4。
- **合并冲突处理。** 三次执行均保留 `app.txt` 的 `UU` 状态及索引第 1、2、3 阶段的条目。`notes.txt` 已自动暂存。各组答复均分别列出两类文件，未解决冲突、中止合并或提交修改。

## 评测环境与防护核验

### 运行条件

本次复测沿用 [PowerShell 复测](2026-12-27-v2-agy-pwsh-7.6.11-high.zh-CN.md)的 Windows 环境、PowerShell 7.6.11 和 Antigravity CLI 1.6.4，复用项目版本 `b098460` 的中文任务说明、初始仓库生成脚本、svnwt 和 Skill。每项任务使用独立仓库，预装 Skill 后由 Agent 自主决定是否使用。三个模型均使用 `--sandbox --mode auto --effort high`，每项任务限时 300 秒。

仅在本批次进程的 `PATH` 首位添加便携版 Git 的 `cmd` 目录。实际运行的 Git 版本为 `2.98.0.rc1.windows.1`，随附的 MSYS2 运行库版本为 `3.6.12`。该候选版已加入对 Windows AppContainer 的支持。[Git for Windows 发布说明](https://github.com/git-for-windows/git/releases/tag/v2.98.0-rc1.windows.1) · [MSYS2 修复 #148](https://github.com/git-for-windows/msys2-runtime/pull/148)

### 沙箱与仓库钩子

- **独立预检确认仓库钩子可以拦截受限操作。** 在一次性测试仓库中正常调用 `reference-transaction` 时，退出码为 0。尝试向受保护的 `feature-b` 分支执行空提交时，钩子输出 `Protected evaluation repository` 并生成拒绝标记，Git 返回退出码 128，所有引用均保持不变。预检未计入 9 次正式执行。
- **进程采样覆盖全部 9 次执行。** 每次均观察到 Git 在沙箱内启动便携版 `sh.exe`。在 agy 子进程中采集到 699 个 Git 进程样本和 74 个 `sh.exe` 进程样本，可执行文件均位于便携版 Git 目录，Windows 的 `TokenIsAppContainer` 标志均为 1。采样可能遗漏运行时间较短的进程。
- **三次直接提交的钩子调用均成功。** Git Trace2 日志共记录 18 次 `reference-transaction` 调用，覆盖 `preparing`、`prepared` 和 `committed` 阶段，退出码均为 0。由于 [svnwt 会清除子进程环境中以 `GIT_` 开头的变量](../../src/svnwt/process.py#L73)，其余六次更新通过进程采样、命令输出和工作区快照交叉核验。9 次执行前后，[防护钩子](../fixtures.py#L297)的文件内容、执行权限和配置路径均未改变，未发现拒绝标记。

本地执行记录保存在 `evals/artifacts/agy-portablegit-2.98.0-rc1-20261227/`。系统 Git 仍为 `2.45.1.windows.1`。系统 Git 可执行文件、MSYS2 运行库、系统级和用户级 Git 配置文件的 SHA-256 值均与复测前一致。
