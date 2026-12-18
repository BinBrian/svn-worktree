# svn-worktree 架构设计

本文档定义 `svn-worktree`（`0.1.0a1` 本地 MVP）的架构原则、目录边界、能力范围及开发验证方式。

## 架构核心原则

![svn-worktree 架构图](architecture.svg)

> **总纲**：内部设施严格治理，外部空间充分自治，跨空间差异准确传递；原生优先，编排而非仿真，显式优于隐式，数据安全优于便利，如实报告而非过度归因。

### 1. 文件结构一致

- 原生 SVN 主工作副本与各 worktree 保持一致的相对路径与代码目录结构，SVN External 在 worktree 中以普通目录形式融入同一棵代码树。
- 各开发空间由各自版本控制工具维护元数据，worktree 内仅保留 Git 跟踪的代码文件。

### 2. 版本体系独立

- SVN 负责权威版本与正式提交，Git 负责本地基线快照与多线开发历史。
- worktree 历史独立演进（支持本地提交、分支、合并、变基及单次提交跨主树与多个 External），双方版本记录各自维持、互无强绑定。

### 3. 开发空间隔离

- **用户空间彼此隔离**：主工作副本保持原生 SVN 形态，独立承担日常开发、紧急修复、联调部署与正式提交；各 worktree 拥有独立工作区、暂存区与分支（共享底层 Git 对象），按“一任务一 worktree”隔离多线任务与并发 Coding Agent。
- **内部设施与用户空间隔离**：`.svnwt/` 由工具独占维护，基线同步仅更新内部基线仓库，共享本地忽略规则通过 `svnwt ignore` 管理并托管渲染至 `.svnwt/repo/.git/info/exclude`。差异合并过程中的拒绝、跳过、冲突或中断仅作用于目标工作区，`.svnwt/` 状态保持完好。
- **充分自治与必要保护**：原生 `svn` 主工作副本始终允许保留无关或重叠的本地未提交修改（不要求全局干净或全局单版本）；跨边界 `merge` 要求参与的 worktree 已对齐最新本地基线（`W == R`），且 `svn -> worktree` 要求目标 worktree 工作区干净、受影响路径的 SVN `BASE` 与当前基线一致；对数据丢失风险（路径越界、嵌套 `.git`/`.svn` 误删、已计划删除/替换的目录或目标文件被静默恢复、External 身份错配、不支持的二进制/属性变更）保持严格拒绝。

### 4. 差异传递与差异解决分离

- `svnwt` 负责差异提取、路径映射、必要数据安全校验、调用目标端原生工具及如实报告结果；冲突解决、备份、撤销、验证与正式提交完全交由操作者与原生 VCS。
- 允许 SVN 与 Git 保留各自原生能力边界：`svnwt merge` 仅跨越 SVN/Git 边界传递差异且要求参与 worktree 已对齐当前本地基线（`worktree -> svn` 通过一次性微型临时 SVN 仓执行 Foreign-Repository `svn merge` + 前置 `unversioned` 编排 + 显式 `--force` 放行结构冲突；`svn -> worktree` 在局部核验来源身份与 `BASE == R` 后调用原生 `git cherry-pick --no-commit`）；直接 `worktree -> worktree` 合并显式拒绝，各 worktree 共享 `.svnwt/repo` 与本地 `svnwt/<name>` 分支，worktree 间协作请直接使用原生 Git（如 `git merge svnwt/<source>`、`git cherry-pick`），或用 `svnwt diff <source>` 导出净差异。
- 差异传递不追求跨工作副本事务原子性，但必须如实区分未写入拒绝（`rejected`）、全部应用（`applied`）、原生冲突（`conflicted`，退出码 `3`）与部分完成/核验异常（`incomplete`）。

### 5. 映射仅存在于边界

- 来源映射仅作用于 SVN / Git 边界的基线构建、来源追溯与差异分发，进入 worktree 后统一遵循 Git 语义。
- 初始化时只需指定已有原生 SVN 主工作副本路径，远端 URL、UUID 与 External 均由工具自动发现；每次构建基线快照时自动留存来源清单（主树及各 External 的相对路径、UUID、URL、Revision，以及 External 是否固定版本与定义），基线内容严格源自远端已提交版本。
- 合入 SVN 时，适配层按主工作副本与各目录型 External 校验来源身份，将文件差异按所属工作副本分组，分别规划并执行原生合并。

## 目录结构

```text
Project/
├── <svn-path>/               原生 SVN 主工作副本，保留 externals
├── worktrees/                Git worktree 容器目录（默认 worktrees，init 可通过 --worktrees 指定）
│   ├── feature-a/            普通 Git 开发线
│   └── feature-b/
└── .svnwt/                   工具独占内部持久化目录（Windows 下 init 后自动隐藏）
    ├── repo/                 SVN 与 Git 共用的一份基线工作文件
    │   ├── .svn/             主树的 SVN 元数据
    │   ├── .git/             Git 仓库、worktree 管理数据与托管 info/exclude
    │   ├── src/              主仓库代码目录
    │   └── libs/             普通代码文件及 External 自身的 .svn
    ├── baselines/            按 Git 基线 Commit 保存来源清单
    ├── locks/                OS 内核级项目锁与工作区锁（进程退出自动释放）
    └── state.json            SVN 来源与路径布局、当前基线、本地忽略规则及 worktree 登记
```

- 除 `init` 默认作用于当前目录外，其余命令默认向上查找 `.svnwt/`，也可通过 `-C <dir>` / `--project <dir>` 显式指定项目根目录。
- `.svnwt/` 包含仓库与开发历史，属于持久化数据，切勿当作缓存随意清理。

## 首版范围与限制

差异传递沿用同一份文件差异清单。来源端负责筛选和读取，目标端负责安全检查、分组及原生执行，单次调用的内存上下文汇总已知结果。预演的 `incomplete` 与正式应用一样退出 1。Git 或 SVN 原生冲突伴随其他执行错误或核验异常时，均保留已知冲突并保守报告 `incomplete`。中断时尽量保留现场信息并退出 130。详见[结果结构与退出码](subsystems/patch-exchange.md#结果结构与退出码)。

- **运行依赖**：Python 3.8+、Git CLI 与 SVN CLI（运行时零第三方 Python 依赖；仅执行 `svnwt merge <worktree> svn` 时延迟要求本机 `svnadmin` 可用）。
- **内容范围**：差异交换仅支持普通 UTF-8 文本文件增删改（含空文件）；基线可保留既有二进制文件，二进制修改在传递前拒绝。
- **目录与特殊节点**：支持目录型 External 自动发现（含多级目录与嵌套 External）；文件型 External、符号链接（`svn:special`）、Git 子模块/嵌套 `.git`、纯空目录、SVN 目录删除及单次补丁内文件/目录同名互换均超出首版范围。
- **元数据与重命名**：SVN 属性、复制/移动历史及权限变更暂未纳入首版（涉及已有文件属性的内容交换保守拒绝）；worktree 文件重命名按删除加新增迁移。
- **路径与平台**：Windows 下涉及 `svn` 的路径与参数限 ASCII（仅涉及 Git worktree 的操作支持 UTF-8 中文路径）；完整跨平台验证与复杂认证环境以 CI 矩阵和实际环境为准。
- **原生差异行为**：`svnwt merge` 仅支持跨 SVN/Git 边界传递且要求参与 worktree 已对齐当前本地基线（`worktree -> worktree` 显式拒绝，退出码 `1`，应使用原生 Git；`--base` 仅保留于 `svnwt diff`）。`worktree -> svn` 采用 Foreign-Repository `svn merge`（固定 `payload/` 根的一次性微型临时 SVN 仓，合并后即刻清理，零 `svn:mergeinfo` 污染）+ 前置 `unversioned` 编排：实现真正三方合并与 SVN 原生文本冲突 `C` 登记（`status: "conflicted"`，退出码 `3`），未受控父目录自动纳入 `A` 并保留无关 `?` 文件，未受控 `Add vs Add` 先版本化（同内容直接完成、双方非空且内容不同时转原生 `C`）；保留文件的编辑在临时工作副本中预演三方合并，正式恢复前保存可核查的同目录副本。结构性冲突默认整批前置拒绝并输出 `warnings`，仅传 `--force` 时放行（普通文本冲突始终保持原生 `C`，绝不透传 `svn merge --force`）。`svn -> worktree` 要求目标 worktree 工作区干净且局部核验受影响路径的 SVN `BASE` 与当前基线一致，随后通过一次性临时索引构造基于基线的提交并执行原生 `git cherry-pick --no-commit`（暂存变更并在冲突时登记 Git `UU`/`AA`/`modify_delete` 状态、返回退出码 `3`）。`svnwt create <name> [--sync] [--from-svn [--path ...]]` 支持同步后建仓或直接将选定 SVN 改动迁入新建 worktree。

环境配置说明：SVN 默认沿用现有客户端配置并以非交互方式运行；需指定独立配置目录时设置环境变量 `SVNWT_SVN_CONFIG_DIR`（Windows 沙箱本地测试可设为 `NUL`）。

## 开发验证

无需安装即可在源码目录运行（PowerShell）：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
python -m svnwt --help
python -m unittest discover -s tests -v
```

集成测试依赖 `svnadmin` 在临时目录独立创建隔离 SVN 仓库与工作副本，完全隔离于本地现有工作副本及远端业务仓库。

## 延伸文档

- [子系统：基线与开发线](subsystems/baseline-worktree.md)
- [子系统：差异交换](subsystems/patch-exchange.md)
- [子系统：并发与异常处理](subsystems/concurrency.md)
- [工程防护模式](defensive-patterns.md)
- [演进规划与 TODO](TODO.md)
