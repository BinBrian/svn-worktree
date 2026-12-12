# svn-worktree

[![CI](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml/badge.svg)](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

基于 Git Worktree 的、配置驱动的 SVN 本地多线开发拓展工具，CLI 暂定名为 `svnwt`。

保留 SVN 作为权威版本源，通过 Git Worktree 提供独立的本地开发空间，通过 Patch 按需交换差异。

当前提供 `0.1.0a1` 本地 MVP，以下背景目标与核心原则作为设计与实现的共同依据。

## 背景与目标

### 现状

- 需求开发、缺陷修复与各类本地变更均叠加在同一个本地 SVN 工作副本中，多任务并行易互相干扰。
- 本地代码通常由单一工作目录直接同步或部署到有限的联调与测试环境，难以频繁切换多份运行目录。
- 多人及 CI/CD 持续向同一个 SVN 开发分支提交修改，本地工作区需频繁跟进上游变更。

### 约束

- 团队维持现有远程 SVN 仓库与单开发分支协作模式，免除远端分支切换的维护成本。
- 工具以原生目录与通用 CLI 形态接入现有流程，与具体 IDE 或 Coding Agent 解耦。

### 诉求

- 保留现有开发与部署习惯的前提下，在本地引入可选的多线并发及 AI 协作开发能力。
- 紧急修复与小改动可直接跳过多线流程，继续在原生 SVN 主工作副本中快速修改、同步与提交。
- 在 worktree 中充分利用 Git 的本地频繁提交与回档能力，最终通过差异交换将净改动汇总回主工作副本，保证交付到 SVN 的是一次干净的提交。

## 架构核心原则

![svn-worktree 架构图](docs/architecture.svg)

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
- 用户仅配置主仓库 URL 与本地路径，External 由工具自动发现；每次构建基线快照时自动留存来源清单（主树及各 External 的相对路径、UUID、URL、Revision，以及 External 是否固定版本与定义），基线内容严格源自远端已提交版本。
- 合入 SVN 工作副本时，由 SVN 适配层处理工作副本边界及新增、删除登记。

## 最小配置

```json
{
  "svn": {
    "url": "https://svn.example.com/project/trunk",
    "path": "my-project"
  }
}
```

- `svn.url`：远程 SVN 主仓库地址。
- `svn.path`（必填）：项目根下的本地原生 SVN 工作副本路径（已存在则直接接管，缺失时由 `init` 检出），无默认目录预设；CLI 统一以 `svn` 指代该空间。
- `workspace.worktrees`（可选，默认 `"worktrees"`）：存放新建 worktree 的容器目录。
- `.svnwt/`：存放内部 Git 基线仓库、来源清单与运行状态，属于持久化数据，切勿当作缓存随意清理。

## MVP 使用

依赖 Python 3.8+、Git CLI 和 SVN CLI，运行时零第三方 Python 依赖。

在工具源码目录安装：

```sh
python -m pip install -e .
```

### 快速上手（5 步闭环）

在项目根目录创建 `svnwt.json` 后，按以下 5 步即可跑通一次完整开发与交付：

```sh
# 1. 初始化内部基线并接管（或检出）原生 SVN 主工作副本
svnwt init

# 2. 创建独立开发线 worktree
svnwt create feature-a

# 3. 在 worktree 内按 Git 习惯自由开发、提交与回档（新增文件需先 git add）
cd worktrees/feature-a
# ... 编辑代码 ...
git add -A && git commit -m "implement feature-a"
cd ../..

# 4. 预检并将净差异合入原生 SVN 主工作副本
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn

# 5. 在原生 SVN 主工作副本复核差异并执行正式提交
cd <svn-path>
svn status && svn diff
svn commit -m "feat: implement feature-a"
```

`init` 接管 `svn.path` 指向且 URL 匹配的已有 SVN 工作副本时，原工作区文件保持原样，基线始终独立检出；重复执行 `init` 仅校验环境并复用现有基线。未显式传入 `--config` 时，命令会自动从当前目录向上查找 `svnwt.json`，可直接在原生 SVN 目录或任意 worktree 子目录中执行（`--path` 始终以项目根目录为基准）。日常可通过 `svnwt status` 查看总览，或通过 `svnwt doctor` 做全量完整性体检。

目录结构如下：

```text
Project/
├── svnwt.json
├── <svn-path>/               原生 SVN 主工作副本（由 svn.path 指定），保留 externals
├── worktrees/
│   ├── feature-a/            普通 Git 开发线
│   └── feature-b/
└── .svnwt/
    ├── repo/                 SVN 与 Git 共用的一份基线工作文件
    │   ├── .svn/             主树的 SVN 元数据
    │   ├── .git/             Git 仓库及 worktree 管理数据
    │   ├── src/              主仓库代码目录
    │   └── libs/             普通代码文件及 External 自身的 .svn
    ├── baselines/            按 Git 基线 Commit 保存来源清单
    ├── locks/                OS 内核级项目锁与工作区锁（进程退出自动释放）
    └── state.json            当前基线及 worktree 登记
```

### 基线与开发线

```sh
svnwt sync
svnwt status
svnwt update feature-a
svnwt update feature-a --sync
svnwt remove feature-b
```

- **单仓增量同步（`sync`）**：工具内部仅维护一份 `.svnwt/repo/`（SVN 与 Git 共用工作文件，Git 排除所有层级 `.svn`，SVN 检查仅放行根 `.git`）。`sync` 确认内部基线干净后原地执行 `svn update`，由 SVN 原生处理增量更新及浮动/固定 External（含 `-r`、`@REV` 及多级目录 External）；内容与来源清单均无变化时直接沿用原基线，发生变化则原地提交新快照并更新来源清单。
- **安全引入基线（`update`）**：要求 worktree 工作区干净、无进行中的 Git 操作，且新基线与本地 `.gitignore` 忽略文件无路径冲突；可附加 `--sync` 先同步远端基线再合入。通过 Git merge 引入新基线，命中内容冲突时保留原生 Git 冲突现场，在对应 worktree 中解决并 `git commit`（或 `git merge --abort` 放弃）即可，后续 `status` / `diff` / `merge` 会自动识别已合入的最新合法基线。
- **安全移除空间（`remove`）**：要求 worktree 无修改/未跟踪/忽略文件、处于具名分支（拒绝游离 `HEAD`）且无进行中的 Git 操作；移除目录后保留对应 Git 分支历史，新建 worktree 需使用新名称。
- **显式体检（`doctor`）**：执行完整 `git fsck` 与全量仓库、基线清单及 worktree 完整性校验；普通命令仅执行必要轻量检查。

### 差异交换

```sh
svnwt diff feature-a
svnwt diff svn
svnwt merge svn feature-a --dry-run
svnwt merge svn feature-a
svnwt merge feature-a svn
svnwt merge feature-a feature-b --path src/module
svnwt diff feature-a --base <commit>
```

| 来源及选项 | 差异范围 |
| --- | --- |
| `svn` | 配置的原生 SVN 工作副本（含目录型 External）的受控修改、已 `svn add` 新增与已 `svn delete` 删除 |
| worktree 默认 | 该 worktree 当前有效基线（自动识别已合入的合法基线提交）到当前工作文件的累计净差异（含暂存与未暂存；新文件先 `git add`） |
| worktree `--base <commit>` | 显式指定 Git 比较起点，适用于自行变基/重置历史后重选参照 |
| `--path <relative-path>` | 按项目根目录相对路径过滤，可重复指定并在读取文件内容前生效 |

#### 差异提取与合并准则

1. **内容解耦**：仅迁移纯文本内容，双方历史独立维持，复核与正式提交由用户自主完成。
2. **范围明确**：仅提取受控修改、删除及已登记新增（`git add` / `svn add`），默认输出累计净差异，按需以 `--path` 或 `--base` 限定。
3. **前置预检**：落盘前完成冲突与支持范围预检（支持 `--dry-run`），命中异常整次拒绝，已有内容保持原样。
4. **交付隔离**：合入 `svn` 要求版本化状态干净、单次仅交付单一任务并自动登记增删；合入 worktree 仅更新工作区文件，暂存区保持原样。
5. **并发安全**：只读操作无阻塞，独立空间并行、共享空间自动串行；操作仅作用于目标工作区，异常中断用原生 `svn` / `git` 清理回退。

#### 输出约定

- **stdout**：仅输出约定 JSON 或 `diff` 原始 Patch 内容。
- **stderr**：输出执行阶段、耗时及实时转发的原生 SVN/Git 进度与诊断日志（保留回车刷新，失败日志避免重复回放，仅转发原生状态通知）。

### 并发与异常处理

- **OS 内核锁**：锁文件位于 `.svnwt/locks/`（Windows `msvcrt.locking` / POSIX `fcntl.flock`），默认等待超时 `30s`（可通过 `SVNWT_LOCK_TIMEOUT` 调整）：
  - 只读命令（`status`、`diff`、`merge --dry-run`）无锁无阻塞；
  - `merge` 按固定顺序锁定来源与目标空间，独立工作区并行执行，涉及同一空间的并发或链式 `merge` 自动排队串行；
  - `init`、`sync`、`create`、`update`、`remove`、`doctor` 获取项目锁（`update` / `remove` 按“项目锁 → 目标 worktree 锁”顺序加锁）；
  - 进程被强制终止时由操作系统内核自动释放锁，免除僵尸锁与手工删锁操作。
- **落盘与回退**：单文件采用同目录临时文件原子替换，合入 `svn` 时按所属工作副本分批登记 `svn delete` / `svn add --parents --no-ignore`。若多文件写入途中因外部原因中断，stderr 会列出实际已触及批次，直接在目标目录用原生 `svn status` / `svn revert` 或 `git status` / `git restore` 清理即可；初始化、同步或 worktree 管理中断按原生 SVN/Git 状态人工检查。
- **外部工具协调**：工具锁仅作用于 `svnwt` 命令之间，命令运行期间应暂停编辑器或原生 Git/SVN 命令对同一目标的并发写入。

### 首版限制

- **内容范围**：差异交换仅支持普通 UTF-8 文本文件增删改（含空文件）；基线可保留既有二进制文件，二进制修改在预检阶段拒绝。
- **目录与特殊节点**：支持目录型 External 自动发现（含多级目录与嵌套 External）；文件型 External、符号链接（`svn:special`）、Git 子模块/嵌套 `.git`、纯空目录、SVN 目录删除及单次补丁内文件/目录同名互换均超出首版范围。
- **元数据与重命名**：SVN 属性、复制/移动历史及权限变更暂未纳入首版（涉及已有文件属性的内容交换保守拒绝）；worktree 文件重命名按删除加新增迁移。
- **路径与平台**：Windows 下涉及 `svn` 的路径与参数限 ASCII（worktree 间支持 UTF-8 中文路径）；当前仅在 Windows 临时 SVN 仓库完成验证，Linux/macOS、实际认证环境及复杂工作副本布局尚待验证。
- **事务与规模**：多文件落盘跨越操作系统文件系统边界，中断后需按原生 SVN/Git 清理；预检仅复制受影响文件，SVN/Git 状态扫描与 `doctor` 全量对象校验耗时仍随仓库规模增长。

环境配置说明：SVN 默认沿用现有客户端配置并以非交互方式运行；需指定独立配置目录时设置环境变量 `SVNWT_SVN_CONFIG_DIR`（Windows 沙箱本地测试可设为 `NUL`）。正式名称与跨平台支持范围待后续敲定。

## 开发验证

无需安装即可在源码目录运行（PowerShell）：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
python -m svnwt --help
python -m unittest discover -s tests -v
```

集成测试依赖 `svnadmin`，在临时目录独立创建两个 SVN 仓库及其工作副本，完全隔离于本地现有工作副本及远端业务仓库。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
