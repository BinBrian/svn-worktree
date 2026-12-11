# svn-worktree

基于 Git Worktree 的、配置驱动的 SVN 本地多线开发拓展工具，CLI 暂定名为 `svnwt`。

保留 SVN 作为权威版本源，通过 Git Worktree 提供独立的本地开发空间，通过 Patch 按需交换差异。

当前提供 `0.1.0a1` 本地 MVP，以下背景约束与核心原则作为设计与实现的共同依据。首版支持范围及操作限制见下文。

## 背景与目标

### 现状

- 需求开发、缺陷修复与各类本地变更均叠加在同一个本地 SVN 工作副本中，多任务并行时容易互相干扰。
- 本地代码常由单一工作目录直接同步或部署到有限的联调与测试环境，不适合频繁切换多份运行目录。
- 多人及 CI/CD 持续向同一个 SVN 开发分支提交修改，本地工作区需要持续跟进上游变更。

### 约束

- 团队维持当前远程 SVN 仓库与单开发分支协作方式，不额外引入远端分支切换的维护成本。
- 不绑定特定 IDE 或 Coding Agent，以原生目录与通用 CLI 形态接入现有流程。

### 诉求

- 在保留现有开发与部署习惯的前提下，为本地流程增加可选的多线并发（及 AI 协作）开发能力。
- 紧急修复与小改动可直接跳过多线流程，继续在原生 SVN 主工作副本中按原有习惯快速修改、同步与提交。
- 在 worktree 中充分利用 Git 的本地频繁提交与回档能力，最终通过差异交换将净改动汇总回主工作副本，保证交付到 SVN 的是一次干净的提交。

## 架构核心原则

### 1. 文件结构一致

- 原生 SVN 主工作副本与各 worktree 保持一致的相对路径与代码目录结构；SVN External 在 worktree 中作为普通目录融入同一棵代码树。
- 不在 worktree 中复制 `.svn` 或保留 External 的独立 SVN 边界，各空间元数据由各自 VCS 维护。

### 2. 版本体系独立

- SVN 管理权威版本与正式提交，Git 管理本地基线快照与开发历史。
- worktree 历史独立演进（允许本地提交、分支、合并、变基及跨主树/External 修改），不与 SVN Revision 建立逐一对应，也不因代码回流 SVN 而改写 worktree 历史。

### 3. 开发空间隔离

- 主工作副本保持原生 SVN 形态，可随时独立承担日常开发、紧急修复、联调部署与正式提交；各 worktree 拥有独立工作区、暂存区与分支（共享底层 Git 对象），按“一任务一 worktree”隔离多线开发与多 Coding Agent。
- 内部基础设施（`.svnwt/`）与用户开发空间严格隔离：同步基线不触碰任何开发空间；差异应用的冲突、中断或空目录残留仅限于目标空间，不影响 `.svnwt/` 维护正确性，可直接用原生 `svn` / `git` 处理。
- 各空间按需引入新基线或接收差异，不得静默覆盖已有修改（含暂存、工作区、冲突忽略文件与进行中 Git 操作）；向主工作副本应用差异时要求无其他未提交的 SVN 版本化改动，避免多任务混入同一次提交。

### 4. 差异按需交换

- 空间之间按明确起点或路径提取并经预检后交换代码差异，不交换版本历史，不要求源或目标提前提交，也不自动执行 SVN 正式提交。
- 不支持或无法完整表达的变更在写入前明确拒绝，不得静默遗漏；差异应用成功仅代表内容迁移，不意味着双方历史已合并或建立提交对应。

### 5. 映射仅存在于边界

- 来源映射仅用于 SVN / Git 边界的基线构建、来源追溯与差异适配，进入 worktree 后统一遵循 Git 语义。
- 用户仅需配置主仓库，External 由工具自动发现；每次从干净基线构建快照时自动记录并留存来源清单（主树及各 External 的相对路径、UUID、URL、Revision，以及 External 版本是否固定与定义），不从日常主工作副本复制未提交修改。
- 向 SVN 应用差异时由 SVN 适配层处理工作副本边界及新增、删除等必要操作。

## 最小配置

```toml
[svn]
url = "https://svn.example.com/project/trunk"
```

内部 Git 基线仓库、来源清单和运行状态由工具维护，存放于 `.svnwt/`。该目录包含 worktree 依赖的仓库及历史，不是可随意删除的缓存。

## MVP 使用

依赖 Python 3.11+、Git CLI 和 SVN CLI。运行时不依赖第三方 Python 库。

Windows 本机直接使用源码时，可在源码目录执行启动脚本：

```powershell
.\svnwt --help
.\svnwt --config examples\svnwt.toml status
```

脚本自动查找 uv 管理的 Python 3.12 或当前用户安装的 Python 3.12，并设置源码路径。也可通过环境变量 `SVNWT_PYTHON` 指定 Python 3.11+ 的可执行文件。脚本保留当前工作目录，配置文件及其他相对路径仍相对于当前目录解析。

在工具源码目录安装：

```sh
python -m pip install -e .
```

在独立的项目目录中创建 `svnwt.toml`，填写主仓库 URL，再执行：

```sh
svnwt init
svnwt doctor
svnwt create feature-a
svnwt create feature-b
svnwt status
```

`init` 可以创建新的主工作副本 `primary`（目录名可在 `svnwt.toml` 中通过 `[workspace] primary` 自定义），也可以接管 URL 匹配的已有 SVN 工作副本。接管时不更新、清理或回滚已有文件；基线始终另行检出。再次执行 `init` 会检查已有环境，不重建基线。

目录结构如下：

```text
Project/
├── svnwt.toml
├── primary/                  原生 SVN 主工作副本，保留 externals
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
svnwt remove feature-b
```

内部只保留一个 `.svnwt/repo/`：先将 SVN 主树及 External 检出到这里，再在同一目录初始化 Git。SVN 与 Git 共用同一份基线工作文件，各自保留版本管理元数据。

`sync` 检查内部 Git `main` 与已记录基线一致、SVN 工作副本干净后，直接对 `repo` 执行 `svn update`，由 SVN 原生处理增量下载、目录增删、属性产生的文件变化以及浮动/固定版本 External（含 `-r` 与 `@REV` 固定写法、多级目录 External）。更新后若文件内容与来源清单均无变化，直接返回原基线，不创建空的基线提交；否则由 Git 原地暂存并提交新快照，保存对应来源清单。没有第二份同步目录，没有 Python 文件复制、内容比较或手工路径搬运。

Git 的本地排除规则及暂存路径规则排除所有层级的 `.svn`，即使代码文件匹配 `.gitignore` 仍可纳入基线。SVN 状态检查仅排除工具自有、未受 SVN 管理的根 `.git` 目录，其余本地修改、未跟踪或忽略项、switched 子树、冲突状态、符号链接（`svn:special`）及嵌套 `.git` 均会导致同步拒绝。worktree 只检出 Git 跟踪的代码文件，不包含 `.svn`。

首次构建需要 SVN 完整检出和 Git 首次索引；后续复用两者的原生增量能力。SVN/Git 自身仍会执行必要的状态、元数据和索引检查。`repo` 是工具独占的基础设施，用户日常的 `primary` 和 worktree 不参与基线更新。

整个过程输出阶段和耗时，并完整转发 SVN 原生检出/更新日志到 stderr，不抽样或重复末行。`A`、`U`、`D` 等是路径状态通知，不表示网络速度或完成百分比；工具不推算下载字节速度。最终 JSON 输出仍在 stdout。

`update` 要求 worktree 没有未提交修改或进行中的 Git 操作，且新基线不会覆盖本地 `.gitignore` 忽略文件，通过 Git merge 引入新基线；失败时尝试中止合并，不推进该 worktree 的基线记录。`remove` 拒绝删除含修改、未跟踪或忽略文件、游离 `HEAD` 或进行中 Git 操作的 worktree，并保留其 Git 分支历史；首版不会自动复用同名保留分支。

### 差异交换

```sh
svnwt diff feature-a
svnwt merge primary feature-a --dry-run
svnwt merge primary feature-a
svnwt merge feature-a primary
svnwt merge feature-a feature-b --path src/module
svnwt diff feature-a --base <commit>
```

| 来源及选项 | 差异范围 |
| --- | --- |
| `primary` | 各 SVN 工作副本（含目录型 External）的本地已跟踪修改、已 `svn add` 新增与已 `svn delete` 删除；忽略未纳管文件 |
| worktree 默认 | 该 worktree 已记录基线到当前工作文件的累计净差异（含暂存与未暂存；新文件需先 `git add`） |
| worktree `--base <commit>` | 显式指定 Git 比较起点，适用于自行变基/重置历史后选择新的参照 |
| `--path <relative-path>` | 按项目根目录相对路径过滤，可重复指定 |

默认差异是累计净差异，不是上次交换后的增量。工具不推断需求归属，不自动识别“已正式集成”，也不保证重复应用成功。

worktree 差异提取复用 `git diff` 的变更路径和补丁输出；历史内容通过一次 `git cat-file --batch` 读取，仅验证受影响文件。`--path` 在读取文件内容前生效。

应用差异时，先用 `git apply --numstat -z` 获取受影响路径，再只复制这些目标文件到临时目录，执行原生 `git apply --check` 及试应用。目标已有暂存、未暂存、未跟踪/忽略修改、冲突状态或进行中的 Git 操作涉及同一文件或父子路径时，整次操作拒绝；应用到 `primary` 时还会要求 `primary` 不存在其他未提交的 SVN 版本化改动（防止多任务代码混入同一次提交）。落盘时每个文件均通过同目录临时文件原子替换，应用到 `primary` 时按所属 SVN 工作副本分组批量执行 `svn delete` / `svn add --parents --no-ignore`；应用到 worktree 时只修改工作文件，不修改暂存区或自动提交。正式 SVN 提交仍由用户完成。

所有命令的执行阶段和耗时写入 stderr；`create`、`update`、`doctor` 及 SVN 新增删除实时转发原生输出，包括使用回车刷新的 Git 进度。JSON 与 `diff` 的原始 Patch 内容仅写入 stdout。已实时输出的失败日志不会在最终错误摘要中重复播放。普通命令只做目标所需的轻量检查，完整 `git fsck` 保留给显式 `doctor`。

### 并发与异常处理

写入目标前已完成隔离试应用与目标干净状态校验（受影响路径在目标空间均不存在本地未提交修改，原内容仍完整保存在 SVN BASE 或 Git HEAD 中）。若多文件写入中途因外部原因中断，stderr 会列出已触及的路径，直接按目标空间使用 `svn status` / `svn revert`（或 `git status` / `git restore`）清理即可。

工具采用 OS 内核级文件锁（Windows `msvcrt.locking` / POSIX `fcntl.flock`）存放于 `.svnwt/locks/`，默认等待超时 30s（可通过环境变量 `SVNWT_LOCK_TIMEOUT` 调整）：
- 只读命令（`status`、`diff`、`merge --dry-run`）无锁不阻塞；
- `merge` 仅锁定目标空间（`primary` 或目标 worktree），不同目标之间可并行，同目标写入自动串行排队；
- `init`、`sync`、`create`、`update`、`remove`、`doctor` 获取项目锁（`update`/`remove` 按“项目锁 → 目标 worktree 锁”固定顺序加锁，避免死锁）；
- 进程被强制终止时由操作系统内核自动释放锁，不会遗留僵尸锁，无需手工删除锁文件。

初始化、同步或 worktree 管理中断的异常状态按原生 SVN/Git 状态人工检查。工具锁不限制编辑器或原生 Git/SVN 命令，操作期间仍应停止对同一目标的外部并发写入。

### 首版限制

- 差异交换支持普通 UTF-8 文本文件增删改，包括空文件；已有二进制文件可以存在于基线中，但二进制修改会被拒绝。
- 目录型 External（含多级目录与嵌套 External）自动发现且可编辑；文件型 External、符号链接（`svn:special`）、Git 子模块/嵌套 `.git`、纯空目录、SVN 目录删除及单次补丁内的文件/目录同名互换尚未支持。
- 不迁移 SVN 属性、复制/移动历史或权限变更。SVN 本地属性、冲突、switched 及复制/移动变更会拒绝；涉及已有文件属性的内容交换也保守拒绝。worktree 文件重命名按删除加新增交换。
- Windows MVP 的 SVN 本地路径及参数暂限 ASCII，中文文件名的 SVN 交换在写入前拒绝；worktree 之间可交换 UTF-8 中文文件名。本机 SVN CLI 的非 ASCII 参数兼容问题仍待解决。
- 预检和写入之间、以及多文件写入过程不具备文件系统级事务保证。中断时可能有部分文件已写入，需通过原生 SVN/Git 清理。
- 预检只复制受影响文件，仍需要相应临时磁盘空间。SVN/Git 的状态检查和索引操作，以及显式 `doctor` 的完整对象校验，仍会随仓库规模增加耗时。
- 当前仅在 Windows 临时 SVN 仓库验证。Linux/macOS、实际认证环境及复杂工作副本布局尚待验证。

SVN 使用现有客户端配置；需要独立配置目录时可设置环境变量 `SVNWT_SVN_CONFIG_DIR`。Windows 沙箱中的本地测试可设为 `NUL`；需要认证、代理等配置时应指向实际配置目录。命令采用非交互运行方式。

尚待敲定的发布事项包括正式名称、开源协议和跨平台支持范围，不影响先验证本地开发闭环。

## 开发验证

无需安装即可在源码目录运行（PowerShell）：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
python -m svnwt --help
python -m unittest discover -s tests -v
```

集成测试需要 `svnadmin`，会在临时目录创建两个独立 SVN 仓库及其工作副本，不使用现有 `primary` 或真实远端仓库。
