# svn-worktree 项目规范

本文件适用于本仓库及其子目录。默认使用中文沟通，代码标识符、命令和日志保持原文。

## 语言规范

- **统一英文**：`skills/svnwt/`（`SKILL.md`、`name`、`description`、`references/`）、CLI 参数、JSON 字段、错误标识、CLI 日志、源码及源码注释。
- **双语文档**：`README.md` 为英文主版，`README.zh-CN.md` 为中文译版；`evals/` 测试提示词同时覆盖中英文。
- **交互语言**：Agent 与用户交互始终跟随用户语言，不作限制。

## 架构依据与文档索引

按改动范围先查阅对应文档，避免偏离既定不变量：

| 改动场景 | 必读文档 |
| --- | --- |
| 架构原则、目录边界、首版范围与验证方式 | `docs/architecture.md` |
| `init` / `sync` / `create` / `update` / `remove` / `ignore` / `status` / `doctor` 与 `state.json` | `docs/subsystems/baseline-worktree.md` |
| `diff` / `merge`、原生补丁传递与结果格式 | `docs/subsystems/patch-exchange.md` |
| 锁顺序、原子写入、并发与异常恢复 | `docs/subsystems/concurrency.md` |
| 路径别名、SVN 边界、Git 隔离、嵌套仓库与隐藏脏状态防护 | `docs/defensive-patterns.md` |
| 轻量化演进决策与后续规划 | `docs/TODO.md` |

核心原则以 `docs/architecture.md` 为准：内部设施严格治理、外部空间充分自治、跨空间差异准确传递（原生优先、编排而非仿真、显式优于隐式、数据安全优于便利、如实报告而非过度归因）。

实现须保持以下约束：

- 内部只有 `.svnwt/repo` 一份基线工作文件，SVN 与 Git 在同一目录维护各自元数据。由 `svn update` 原地更新，再由 Git 暂存和记录快照。
- 版本控制能力优先复用 SVN/Git CLI：`svnwt merge` 仅跨越 SVN/Git 边界且要求参与的 worktree 已对齐最新本地基线（`worktree -> svn` 采用 Foreign-Repository `svn merge`（固定 `payload/` 根的一次性微型临时 SVN 仓，合并后即刻清理，不写 `svn:mergeinfo`）+ 前置 `unversioned` 编排 + 显式 `--force` 放行结构冲突；`svn -> worktree` 要求目标 worktree 工作区干净，局部核验受影响路径的来源身份及 SVN `BASE` 与当前基线字节一致后，通过一次性临时索引构造基于基线的提交并调用原生 `git cherry-pick --no-commit`；直接 `worktree -> worktree` 显式拒绝，由用户在目标 worktree 内使用原生 Git 如 `git merge svnwt/<source>` / `git cherry-pick`）。`svnwt create` 支持 `--sync` 及 `--from-svn [--path ...]` 将原生 SVN 选定改动直接迁入新建 worktree。`--base` 仅保留于只读 `svnwt diff`。不仿真冲突语义、不建 Git `--dry-run` 虚拟对象库/索引沙箱、不自动翻译 `svn:ignore`；仅 `merge <wt> svn` 延迟要求本机 `svnadmin` 可用。
- External 在 worktree 中作为普通目录。来源清单由工具自动发现，只用于 SVN/Git 边界；worktree 的 Git 历史独立演进，不建立逐提交的 SVN Revision 对应关系。
- Git 始终排除所有层级的 `.svn`，包括强制暂存时。本地共享忽略规则仅通过 `svnwt ignore` 显式管理并托管渲染至 `.svnwt/repo/.git/info/exclude`；忽略规则仅控制可见性，不授权删除文件。
- 配置的原生 SVN 工作副本（CLI 空间名 `svn`）和各 worktree 是用户开发空间。基线同步只操作内部 repo，保留用户已有修改、暂存内容及正在进行的 Git 操作。
- 当前 MVP 直接按现有架构演进。用户未要求时，不新增旧目录或旧状态格式的兼容分支；必要的数据迁移作为独立操作执行和验证。

## 修改流程

1. 阅读实际源码及调用方；存在 Git 仓库时检查 `git status` 和相关 diff，区分用户已有修改。
2. 聚焦当前需求，优先使用标准库和已有工具；新增运行时依赖前说明必要性。解释器要求以 `pyproject.toml` 为准，运行前核对实际版本。
3. 改动先做针对性验证；涉及基线、共享子进程或 Patch 引擎时，再运行完整测试。数据保护、性能及输出问题应有能复现故障的最小回归验证。
4. 用户可见行为变化时同步 `README.md`、`README.zh-CN.md`、`docs/` 与官方 `skills/svnwt/`（新增缺陷防护时沉淀至 `docs/defensive-patterns.md`）；核对最终差异，报告实际执行的检查、结果及剩余限制。

## 差异与数据保护

- 按 SVN/Git 提供的变更路径读取必要内容。路径过滤在内容读取前生效；来源端与目标端均防护 `assume-unchanged` / `skip-worktree` 隐藏状态。
- 严格校验路径越界、目录层级与目标端大小写别名碰撞、目标目录障碍、External 来源身份与拓扑、SVN 文件属性（含 `D`/`!` 路径的 `BASE` 属性及隔离 `svn:auto-props`）、稀疏工作副本（`depth=exclude`/非 `infinity` 祖先）、目标未提交本地移动（`moved-to`/`moved-from`）、受影响目标二进制/非 UTF-8 内容、已计划替换（`R`）的目标/祖先，以及 `--force` 强删目录子树前的严格嵌套版本库（含根部 `.git` 文件）、符号链接/Junction、External 边界与属性防护；在不全局覆盖用户 `.gitattributes` `diff`/`merge` 自治的前提下于补丁生成端隔离 `.gitattributes` 并核验最终补丁完整覆盖预期改动。
- 常规模式遇结构性冲突（`Delete vs Edit`、`Edit vs Delete`、`Edit vs Unversioned`、计划删除/缺失祖先或目标、`keep-local` 残留、文件/目录类型障碍、空文件覆盖非空文件）一律整批前置告警拒绝（`status: "rejected"`，零写入）；`--force` 仅授权已校验的结构动作且绝不透传给 `svn merge --force`，普通文本冲突（含预版本化的异内容 `Add vs Add`）始终保持 SVN 原生 `C` 冲突（`status: "conflicted"`，退出码 `3`）。正式写入开始后的失败、异常、核验缺失或临时仓清理失败一律保守归类为 `incomplete` 并保留已完成分组及已完成 `forced` 记录，绝不误报为 `rejected`。
- 对 `D` / `!` 文件目标查明 SVN 节点类型。文件目标实际为缺失目录、节点类型不明或待删目录含缺失节点时硬拒绝。删除本地新增或修改的文件即使内容与前像相同也须 `--force`。删除普通缺失文件、修改清空非空文件和新增空文件覆盖非空文件都须 `--force`，普通修改仍走原生三方合并。删除已为 `D` 且没有残留的文件无需写入。强删目录前检查连带文件的文本内容。恢复 `--keep-local` 前保存同目录可恢复副本，原子回写并核验后才删除副本，预演使用隔离的原生三方合并。查询 XML 前保存原生冲突路径。
- 删除开发目录时保留可恢复的历史（拒绝游离 HEAD、进行中 Git 操作、锁定 worktree 及嵌套 `.git`/`.svn`/`.svnwt` 仓库）；不得把“通过 Patch 迁移成功”当作 Git 历史已合并的证明。
- `.svnwt` 包含仓库及开发历史，是持久化数据。清理、移动或重建前核实引用关系、目标绝对路径和恢复方案；迁移后验证 Git 引用、工作区连接及来源记录。
- 正式 SVN 提交、Git 提交、推送和发布，按用户明确要求执行。

## 命令输出

- stdout 仅输出约定的 JSON 或原始 Patch；进度、阶段、原生工具输出及摘要提示写入 stderr。
- 长耗时命令（`run(progress=True)`）实时转发回车刷新进度；本地补丁捕获命令（`run_capture`）完整捕获 `stdout`/`stderr` 后安全转发，展示流异常（含 `None`/已关闭流）不丢原生输出，避免抽样、重复末行和重放已输出的错误日志。
- 不根据路径通知伪造下载速度或完成百分比。完整 Git 对象校验属于显式 `doctor`，普通操作使用必要的轻量检查。

## 验证方式

具体安装和运行方式见 `docs/architecture.md`“开发验证”。从源码目录运行时，将 `src` 加入 `PYTHONPATH`，并使用符合项目要求的 Python：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
python -m unittest discover -s tests -v
```

集成测试使用临时 SVN 仓库和工作副本，需要 `svnadmin`；真实本地 SVN 工作副本、远端业务仓库及用户 worktree 不作为试验场。文档或低影响修改按风险验证，不机械重复全套测试。

## 提交范围

工具源码仓库与工具管理的内部 repo 分开。遵循 `.gitignore`，将业务工作副本、worktree 和 `.svnwt` 留在本地；文档示例使用示例地址。密钥、凭据及真实环境连接信息不写入源码、文档或提交内容。
