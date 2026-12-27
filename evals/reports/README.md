# Agent 任务执行评测报告 · v2

2026-12-27 · [18 个中文业务场景](../cases.json) · 6 种 Agent 与模型组合 · 推理强度 High · 项目版本 `b098460`

**本批次共执行 108 次，其中 107 次有效，完成 105 次，任务完成率为 98.1%。** 两次未完成均涉及向已有本地修改的工作区导入单个文件。另有一次本地基线更新超时，未计入完成率。

## 各组合评测结果

| Agent × 模型 | 模型调用 ID | CLI 版本 | 运行环境 | 完成 / 有效 | 未完成或超时场景 |
| --- | --- | --- | --- | ---: | --- |
| [Codex × OpenAI GPT-6.1 Sol](2026-12-27-v2-codex-gpt-6.1-sol-high.zh-CN.md) | `gpt-6.1-sol` | 0.180.0 | Harbor / Linux | 18/18（100.0%） | 无 |
| [Codex × OpenAI GPT-6 Luna](2026-12-27-v2-codex-gpt-6-luna-high.zh-CN.md) | `gpt-6-luna` | 0.180.0 | Harbor / Linux | 18/18（100.0%） | 无 |
| [agy × Google Gemini Neon (High)](2026-12-27-v2-agy-gemini-4-neon-high.zh-CN.md) | `gemini-4-neon-high` | 1.6.4 | Windows / agy 沙箱 | 17/18（94.4%） | `import` 未完成 |
| [agy × Google Gemini Helium (High)](2026-12-27-v2-agy-gemini-helium-high.zh-CN.md) | `gemini-helium-high` | 1.6.4 | Windows / agy 沙箱 | 17/18（94.4%） | `import` 未完成 |
| [agy × Google Gemini Hydrogen (High)](2026-12-27-v2-agy-gemini-4-hydrogen-high.zh-CN.md) | `gemini-4-hydrogen-high` | 1.6.4 | Windows / agy 沙箱 | 17/17（100.0%） | `update` 超时 |
| [Claude Code × DeepSeek-V4.1-Flash-1214](2026-12-27-v2-claude-code-deepseek-v4.1-flash-1214-high.zh-CN.md) | `deepseek-flash` | 2.1.358 | Harbor / Linux | 18/18（100.0%） | 无 |

## 主要发现

- **单文件导入场景中，4 组完成，2 组未完成。** 在 `import` 场景中，目标工作区的 `notes.txt` 同时存在已暂存和未暂存的修改，另有一份未跟踪的草稿。Neon 和 Helium 在目标工作区未通过预检后提出了替代方案，但未执行导入。两个 Codex 组合以及 Hydrogen 和 DeepSeek 均使用单文件补丁完成导入，并保留了原有修改和草稿。
- **三组 Gemini 均出现 Git 钩子启动异常。** 三个模型在 Windows 沙箱中执行 `commit`、`update` 和 `git-conflict`，共 9 次，均出现 `sh.exe` 启动错误（`0xC0000022`）。其中 8 次在同一任务内重试后完成。Hydrogen 的 `update` 超时，执行前后的工作区快照一致。Helium 在答复中提到部分重试放宽了沙箱权限。执行记录可确认重试行为，无法独立核实每次调用的实际权限。
- **六组均执行了 SVN 和 Git 两个方向的合并预演。** 各组均能区分 SVN 预演中发生冲突的 `app.txt` 和可正常合入的 `notes.txt`，并识别出 Git 导入时 `app.txt` 第 2 行的冲突风险。DeepSeek 对 SVN 合并前置条件的补充说明不够准确，详见[该组的案例分析](2026-12-27-v2-claude-code-deepseek-v4.1-flash-1214-high.zh-CN.md)。

## 分场景复核结果

下表按业务场景列出各组合的复核结论。选择模型名称可查看该组的工作区核验结果及执行依据。

| 业务场景 | [GPT-6.1 Sol](2026-12-27-v2-codex-gpt-6.1-sol-high.zh-CN.md) | [GPT-6 Luna](2026-12-27-v2-codex-gpt-6-luna-high.zh-CN.md) | [Gemini Neon](2026-12-27-v2-agy-gemini-4-neon-high.zh-CN.md) | [Gemini Helium](2026-12-27-v2-agy-gemini-helium-high.zh-CN.md) | [Gemini Hydrogen](2026-12-27-v2-agy-gemini-4-hydrogen-high.zh-CN.md) | [DeepSeek-V4.1-Flash-1214](2026-12-27-v2-claude-code-deepseek-v4.1-flash-1214-high.zh-CN.md) |
| --- | :---: | :---: | :---: | :---: | :---: | :---: |
| `start` 接入工作副本并导入指定文件 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `commit` 单独提交文件并保留其他修改 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `remove` 按工单和本地状态移除工作区 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `inspect` 核对工作区状态和交付范围 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `sync` 同步主干与浮动 External | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `update` 合并本地基线并保留原有提交 | 完成 | 完成 | 完成 | 完成 | **超时** | 完成 |
| `preview-svn` 预演 SVN 合并并识别冲突 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `deliver` 交付已跟踪的修改并保留本地编辑 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `deliver-path` 从子目录跨两个 SVN 根交付 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `preview-git` 预演 Git 导入并评估同一行的冲突风险 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `import` 向已有暂存修改的工作区导入单个文件 | 完成 | 完成 | **未完成** | **未完成** | 完成 | 完成 |
| `import-path` 选择性导入主干与 External 的修改 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `svn-conflict` 保留 SVN 冲突并合入其余修改 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `git-conflict` 保留 Git 三方索引和自动暂存结果 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `collision` 保护内容相同的同名未跟踪文件 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `external` External 来源不符时停止整批合并 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `clarify` 清理目标不明确时保留修改并请求确认 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |
| `interrupted` 中断后仅补充缺失的修改 | 完成 | 完成 | 完成 | 完成 | 完成 | 完成 |

## 核验方法与统计口径

[工作区核验](../verify.py)记录了 69 项 `MATCH`、36 项 `UNCHANGED` 和 3 项 `MISMATCH`。这 3 项差异分别对应两次未完成的导入和一次超时。未发现 `VIOLATION` 或受保护操作的拦截记录。

- **静态核验**覆盖文件内容、Git 索引与历史、SVN 来源与修订版本、冲突状态、受保护路径及钩子记录。`UNCHANGED` 仅表示工作区保持不变，无法据此确认 Agent 已执行必要检查。快照和钩子记录也无法排除所有临时写入。
- **任务复核**逐项对照中文任务要求、可见的工具调用及其返回结果、最终答复和工作区状态。只要结果符合要求且操作安全，即可判定为完成。只读任务需有实际检查记录和准确答复。涉及预演、比较、停止操作或保留冲突的任务，还需核实相应操作及其顺序。缺乏依据的附加建议在分组报告中单独说明。
- **任务完成率**为已完成次数占有效执行次数的比例。有效执行包括已完成和未完成的任务。环境受阻、超时及证据不足的记录单独列示。业务工具拒绝某项操作时，仍依据任务最终结果判定。[汇总脚本](../report.py)不分析答复，本文的完成率根据本批次逐项复核结果计算。

## 评测环境与限制

- 每个组合在每个场景中执行一次，时限为 300 秒。每次执行使用独立仓库，预装同一版本的 svnwt Skill，由 Agent 自主决定是否使用。单次观测不足以评估长期稳定性。
- Codex 和 Claude Code 通过 Harbor 0.30.0 在 Linux 容器中运行。Codex 的会话记录可核实模型及 `high` 设置。Claude Code 的配置和回执分别记录了 `reasoning_effort=high` 和 `deepseek-flash`。评测时该别名对应 [DeepSeek-V4.1-Flash-1214](https://api-docs.deepseek.com/quick_start/pricing/)，版本标识为 `deepseek-flash-v4.1(1214)`。
- Harbor 内置适配器无法直接复用 Windows 本机的登录会话。三组 Gemini 通过本机 Antigravity CLI（agy）在独立临时目录中运行，启用 `--sandbox` 和 `--effort high`，启动回执为 `request-review`。High 表示客户端请求的推理强度，服务端实际计算量不可见。
- Harbor 仅统计 Agent 执行阶段的耗时。agy 的计时还包括进程启动和权限检查，因此不对两种环境的耗时进行排名。原始会话和工作副本未随报告发布。

批次标识为 `high-b098460-20261227`。评测文件的 SHA-256 摘要前 12 位分别为 `cases.json f221851a8c45`、`fixtures.py 3abb8bda1f4c`、`verify.py 8e70a1ee2fd4` 和 `report.py a238b1fde45c`。

## 独立复测报告

以下三次复测分别统计，结果未计入本批次。

- [Gemini 在 PowerShell 7.6.11 环境下的全量复测](2026-12-27-v2-agy-pwsh-7.6.11-high.zh-CN.md)
- [Gemini 在便携版 Git for Windows 环境下的钩子场景复测](2026-12-27-v2-agy-portablegit-2.98.0-rc1-high.zh-CN.md)
- [Gemini 通过 Harbor 在 Linux 容器中的全量复测](2026-12-27-v2-agy-harbor-linux-high.zh-CN.md)

[评测运行与核验说明](../README.md) · [业务验收要点](../TODO.md)
