# svn-worktree 架构设计

`svnwt` 以 SVN 正式代码快照为基线，用 Git Worktree 扩展本地开发空间，按操作者指定的方向和路径调用原生版本管理工具传递差异。SVN 保管正式历史，Git 保管本地历史。同步、传递与冲突收尾都需要显式触发。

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
- `svnwt merge` 只连接 SVN 与已对齐本地基线的 worktree。worktree 之间用原生 Git 合并、挑选提交，或用 `svnwt diff` 导出净差异。基线更新不会修改用户的原生 SVN 工作副本。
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

## 模块职责与依赖

`Project` 仅提供配置、内部目录、状态文件与锁位置。CLI 解析参数、选择操作、格式化结果并决定退出码。每个可能写入的操作负责自己的锁和失败边界。

| 负责模块 | 输入和输出 | 职责边界 |
| --- | --- | --- |
| `config.py` | `Config` 校验布局、名称与来源，`Project` 提供派生项目路径 | 底层路径检查与项目布局可独立导入，不依赖状态读写 |
| `state.py` | `open_project` 与 `ProjectState`，负责 schema 5 读写与只读快照复用 | 只读命令复用打开时的快照，写命令在取锁后重新读取。工作区路径由名称推导，登记只存 `base`，现场事实由 Git 提供 |
| `baseline.py` | 从冻结的 SVN URL 更新私有副本，返回本地 Git 基线 ID | Git 树、来源身份、拓扑、定义和固定版本不变时，主树或浮动 External 仅修订号前进会复用原提交和清单 |
| `worktree.py` | 创建、更新、继续、中止、移除，验证归属及历史 | 开发分支合并遵循操作者 Git 配置。工作区间协作归原生 Git |
| `maintenance.py` | 初始化、查询、体检和显式管理共享忽略规则 | 只读查询独立报告各工作区，体检负责全项目一致性 |
| `patch.py`、`exchange.py` | 分别选择只读比较点与传递基线，共用 `delta.py` | 只有前者生成并核验补丁。后者负责方向授权、锁和组生命周期编排 |
| `delta.py` | 接收根目录、选区及 Git 比较提交，返回 `FileDelta` 列表与对应来源/选区 | 不打开项目，不解析登记，不选择基线或目标 |
| `svn_plan.py`、`svn_merge.py`、`git_apply.py` | SVN 按规划、执行、核验处理。Git 核验来源并执行原生 cherry-pick | 规划只输出授权与目标计划，后端显式接收所需路径与结果对象 |
| `transfer.py` | 维护本次传递的选区、分组作用域、执行证据与失败原因 | `run_group` 显式绑定分组执行与异常归属，清理和解锁后汇总 JSON，不执行原生命令 |
| `locks.py`、`process.py`、`files.py`、`svn.py` | 提供互斥、原生命令、文件系统（含 `.git/info/exclude` 渲染）与 SVN 查询能力 | 锁显式接收 `Project` 布局。忽略文件渲染、路径祖先与身份校验各自单一归属 |

**依赖约束。** `delta`、`git_apply` 和 `svn_plan` 可以独立于状态读写与工作区生命周期导入；规划模块不导入执行端；`locks` 仅依赖 `config` 与 `process`；`baseline` 不依赖 `maintenance` / `worktree` / `exchange`。见[导入边界测试](../tests/test_architecture.py)。

## 首版范围与限制

差异传递沿用同一份文件差异清单。来源端负责筛选和读取，目标端负责安全检查、分组及原生执行，单次调用的内存上下文汇总已知结果。预演的 `incomplete` 与正式应用一样退出 1。Git 或 SVN 原生冲突伴随其他执行错误或核验异常时，均保留已知冲突并保守报告 `incomplete`。中断时尽量保留现场信息并退出 130。详见[结果结构与退出码](subsystems/patch-exchange.md#结果结构与退出码)。

- **运行依赖**：Python 3.8+、Git CLI 与 SVN CLI（运行时零第三方 Python 依赖；仅执行 `svnwt merge <worktree> svn` 时延迟要求本机 `svnadmin` 可用）。
- **内容范围**：差异交换仅支持普通 UTF-8 文本文件增删改（含空文件）；基线可保留既有二进制文件，二进制修改在传递前拒绝。
- **目录与特殊节点**：支持目录型 External 自动发现（含多级目录与嵌套 External）；文件型 External、符号链接（`svn:special`）、Git 子模块/嵌套 `.git`、纯空目录、SVN 目录删除及单次补丁内文件/目录同名互换均超出首版范围。
- **元数据与重命名**：SVN 属性、复制/移动历史及权限变更暂未纳入首版（涉及已有文件属性的内容交换保守拒绝）；worktree 文件重命名按删除加新增迁移。
- **路径与平台**：Windows 下涉及 `svn` 的路径与参数限 ASCII（仅涉及 Git worktree 的操作支持 UTF-8 中文路径）；完整跨平台验证与复杂认证环境以 CI 矩阵和实际环境为准。
- **写入 SVN** 使用临时仓的 Foreign-Repository `svn merge`。允许新增必要父目录。已有普通 `?` 文件须授权，`--force` 仅处理选中文件。拒绝忽略路径、状态不明的已有文件、文件与目录互换、恢复受控父目录。普通文本冲突保留原生 `C`，退出码为 3。
- **写入 Git** 先核对选区来源与 SVN `BASE`，使用临时索引构造基线之上的辅助提交，调用 `git cherry-pick --no-commit`。Git 返回成功且无越界或冲突时接受原生结果，包括没有新暂存变化的情况。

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
- [第二轮重构验收记录](dependency-ablation.md)
