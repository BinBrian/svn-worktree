# svn-worktree 架构设计

本文档定义 `svn-worktree`（`0.1.0a1` 本地 MVP）的五条架构核心原则、目录边界、首版能力范围及开发验证方式。

## 架构核心原则

![svn-worktree 架构图](architecture.svg)

### 1. 文件结构一致

- 原生 SVN 主工作副本与各 worktree 保持一致的相对路径与代码目录结构，SVN External 在 worktree 中以普通目录形式融入同一棵代码树。
- 各开发空间由各自版本控制工具维护元数据，worktree 内仅保留 Git 跟踪的代码文件。

### 2. 版本体系独立

- SVN 负责权威版本与正式提交，Git 负责本地基线快照与多线开发历史。
- worktree 历史独立演进（支持本地提交、分支、合并、变基及单次提交跨主树与多个 External），双方版本记录各自维持、互无强绑定。

### 3. 开发空间隔离

- **用户空间彼此隔离**：主工作副本保持原生 SVN 形态，独立承担日常开发、紧急修复、联调部署与正式提交；各 worktree 拥有独立工作区、暂存区与分支（共享底层 Git 对象），按“一任务一 worktree”隔离多线任务与并发 Coding Agent。
- **内部设施与用户空间隔离**：`.svnwt/` 由工具独占维护，基线同步仅更新内部基线仓库；差异合并过程中的冲突、中断或空目录残留仅作用于目标工作区，`.svnwt/` 状态保持完好，相关现场均可直接在对应目录用原生 `svn` / `git` 观测与处理。
- **变更受控引入**：各空间按需引入新基线或接收差异，已有修改（含暂存区、工作区、冲突忽略文件与进行中 Git 操作）受前置校验保护；合入主工作副本时要求版本化状态干净，确保单次仅承载单一任务交付。

### 4. 差异按需交换

- 空间之间按明确起点或路径经预检后交换纯文本内容差异，双方历史与正式提交保持独立。
- 超出支持范围或无法完整表达的变更在写入前整次拒绝，已有内容保持原样；迁移成功仅代表内容同步完成。

### 5. 映射仅存在于边界

- 来源映射仅作用于 SVN / Git 边界的基线构建、来源追溯与差异适配，进入 worktree 后统一遵循 Git 语义。
- 初始化时只需指定已有原生 SVN 主工作副本路径，远端 URL、UUID 与 External 均由工具自动发现；每次构建基线快照时自动留存来源清单（主树及各 External 的相对路径、UUID、URL、Revision，以及 External 是否固定版本与定义），基线内容严格源自远端已提交版本。
- 合入 SVN 工作副本时，由 SVN 适配层处理工作副本边界及新增、删除登记。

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
    │   ├── .git/             Git 仓库及 worktree 管理数据
    │   ├── src/              主仓库代码目录
    │   └── libs/             普通代码文件及 External 自身的 .svn
    ├── baselines/            按 Git 基线 Commit 保存来源清单
    ├── locks/                OS 内核级项目锁与工作区锁（进程退出自动释放）
    └── state.json            SVN 来源与路径布局、当前基线及 worktree 登记
```

- 除 `init` 默认作用于当前目录外，其余命令默认向上查找 `.svnwt/`，也可通过 `-C <dir>` / `--project <dir>` 显式指定项目根目录。
- `.svnwt/` 包含仓库与开发历史，属于持久化数据，切勿当作缓存随意清理。

## 首版范围与限制

- **内容范围**：差异交换仅支持普通 UTF-8 文本文件增删改（含空文件）；基线可保留既有二进制文件，二进制修改在预检阶段拒绝。
- **目录与特殊节点**：支持目录型 External 自动发现（含多级目录与嵌套 External）；文件型 External、符号链接（`svn:special`）、Git 子模块/嵌套 `.git`、纯空目录、SVN 目录删除及单次补丁内文件/目录同名互换均超出首版范围。
- **元数据与重命名**：SVN 属性、复制/移动历史及权限变更暂未纳入首版（涉及已有文件属性的内容交换保守拒绝）；worktree 文件重命名按删除加新增迁移。
- **路径与平台**：Windows 下涉及 `svn` 的路径与参数限 ASCII（worktree 间支持 UTF-8 中文路径）；完整跨平台验证与复杂认证环境以 CI 矩阵和实际环境为准。
- **事务与规模**：多文件落盘跨越操作系统文件系统边界，中断后按原生 SVN/Git 清理；预检仅复制受影响文件，SVN/Git 状态扫描与 `doctor` 全量对象校验耗时仍随仓库规模增长。

环境配置说明：SVN 默认沿用现有客户端配置并以非交互方式运行；需指定独立配置目录时设置环境变量 `SVNWT_SVN_CONFIG_DIR`（Windows 沙箱本地测试可设为 `NUL`）。

## 开发验证

无需安装即可在源码目录运行（PowerShell）：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
python -m svnwt --help
python -m unittest discover -s tests -v
```

集成测试依赖 `svnadmin`，在临时目录独立创建两个 SVN 仓库及其工作副本，完全隔离于本地现有工作副本及远端业务仓库。

## 延伸文档

- [子系统：基线与开发线](subsystems/baseline-worktree.md)
- [子系统：差异交换](subsystems/patch-exchange.md)
- [子系统：并发与异常处理](subsystems/concurrency.md)
- [工程防护模式](defensive-patterns.md)
- [演进规划与 TODO](TODO.md)
