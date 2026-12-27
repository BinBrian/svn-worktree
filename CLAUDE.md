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
- `svnwt merge` 仅跨越 SVN/Git 边界，要求参与的 worktree 已对齐最新本地基线。写入 SVN 使用一次性临时仓和原生 Foreign-Repository `svn merge`。写入 Git 先核对受影响路径的 SVN 身份、拓扑及 `BASE`，再用临时索引构造辅助提交，执行 `git cherry-pick --no-commit`。`create --from-svn` 在创建工作区前复用这些检查。`--base` 仅用于只读 `diff`。工作区之间由操作者直接使用原生 Git。
- External 在 worktree 中作为普通目录。来源清单由工具自动发现，只用于 SVN/Git 边界；worktree 的 Git 历史独立演进，不建立逐提交的 SVN Revision 对应关系。
- Git 始终排除所有层级的 `.svn`，包括强制暂存时。本地共享忽略规则仅通过 `svnwt ignore` 显式管理并托管渲染至 `.svnwt/repo/.git/info/exclude`；忽略规则仅控制可见性，不授权删除文件。
- 配置的原生 SVN 工作副本（CLI 空间名 `svn`）和各 worktree 是用户开发空间。基线同步只操作内部 repo，保留用户已有修改、暂存内容及正在进行的 Git 操作。
- `Project` 提供项目上下文。各业务入口负责取锁和操作编排。schema 5 每个工作区只保存 `base`，拒绝旧格式并保留原数据。`status` 分开报告登记信息和现场事实，不能确认有效基线时返回 `base: null` 和 `base_error`。
- `sync` 仍更新冻结来源及 External。Git 树和来源身份、拓扑、定义及固定版本不变时，主树或浮动 External 仅修订号前进复用原提交与清单。开发分支的合并提交遵循操作者的身份、钩子及签名。内部快照和辅助提交使用工具身份。

## 修改流程

1. 阅读实际源码及调用方；存在 Git 仓库时检查 `git status` 和相关 diff，区分用户已有修改。
2. 聚焦当前需求，优先使用标准库和已有工具；新增运行时依赖前说明必要性。解释器要求以 `pyproject.toml` 为准，运行前核对实际版本。
3. 改动先做针对性验证；涉及基线、共享子进程或 Patch 引擎时，再运行完整测试。数据保护、性能及输出问题应有能复现故障的最小回归验证。
4. 用户可见行为变化时同步 `README.md`、`README.zh-CN.md`、`docs/` 与官方 `skills/svnwt/`（新增缺陷防护时沉淀至 `docs/defensive-patterns.md`）；核对最终差异，报告实际执行的检查、结果及剩余限制。

## 差异与数据保护

- 按 SVN/Git 提供的变更路径读取必要内容。路径过滤在内容读取前生效；来源端与目标端均防护 `assume-unchanged` / `skip-worktree` 隐藏状态。 普通 `update` 在同步和合并前拒绝工作区内任意隐藏索引标记。`--continue` 与 `--abort` 仅处理有效的基线合并。
- 校验路径越界、大小写别名、External 身份和拓扑、属性（含 `D`/`!` 文件的 `BASE` 属性）、自动属性、稀疏工作副本、未提交移动、计划替换、链接与文本类型。保留用户在 Git 中的 `diff`/`merge` 自治，导出补丁时隔离属性影响并核验完整覆盖。
- `--force` 仅授权选中文件自身的冲突。遇到同名普通 `?` 文件即使内容相同或为空也需要授权。新文件可按需创建或浅层登记父目录。忽略路径、状态不明的已有文件、目录型目标、文件阻塞父路径及受控父目录已删或缺失时整批拒绝。不得透传 `svn merge --force`。普通文本冲突保留原生 `C`（退出码 3）。写入后异常返回 `incomplete`，保留已完成组、冲突和已完成的 `forced` 动作。
- 对 `D` / `!` 文件目标查明 SVN 节点类型。文件目标实际为缺失目录或节点类型不明时硬拒绝。删除本地新增或修改的文件即使内容与前像相同也须 `--force`。删除普通缺失文件、修改清空非空文件和新增空文件覆盖非空文件都须 `--force`，普通修改仍走原生三方合并。删除已为 `D` 且没有残留的文件无需写入。恢复 `--keep-local` 前保存同目录可恢复副本，原子回写并核验后才删除副本，预演使用隔离的原生三方合并。查询 XML 前保存原生冲突路径。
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
