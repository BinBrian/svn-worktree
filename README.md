# svn-worktree

基于 Git Worktree 的、配置驱动的 SVN 本地多线开发拓展工具，CLI 暂定名为 `svnwt`。

保留 SVN 作为权威版本源，通过 Git Worktree 提供独立的本地开发空间，通过 Patch 按需交换差异。

当前提供 `0.1.0a1` 本地 MVP，以下原则作为设计与实现的共同约束。首版支持范围及操作限制见下文。

## 架构核心原则

### 1. 文件结构一致。

原生 SVN 开发目录 `server` 与各 WT 保持一致的项目相对路径和代码目录结构。SVN External 的文件内容在 WT 中成为普通目录，与主仓库内容组成一棵完整代码树。

工具不在 WT 中保留 External 的独立 SVN 工作副本边界，也不复制 `.svn` 元数据。各开发空间的版本控制元数据由各自的版本控制工具维护。

### 2. 版本体系独立。

SVN 管理权威版本及正式提交；Git 管理本地基线快照与开发历史。

WT 的 Git 历史可以独立演进，允许本地提交、分支、合并和变基。一次 Git 提交可以同时修改主树和多个 External 目录，无需对应一个或多个 SVN Revision。

工具不在 WT 侧重新实现 SVN 的版本管理语义，不要求 SVN 提交与 Git 开发提交逐一对应，也不因代码回到 SVN 而改写 WT 历史。

### 3. 开发空间隔离。

`server` 保持原生 SVN 工作副本，可独立开发、更新和正式提交。各 WT 拥有独立的工作文件、暂存区和开发分支；底层 Git 对象与引用仍由内部仓库共享。

同步内部基线不会自动更新 `server` 或任何 WT。各开发空间按需引入新基线或接收其他空间的差异，已有修改不得被静默覆盖或丢弃。

### 4. 差异按需交换。

开发空间之间交换代码差异，无需交换版本历史。支持按明确的比较起点、提交范围或路径提取差异，经预检后应用到目标空间。

差异交换不要求源或目标提前提交，也不自动执行 SVN 正式提交。差异范围必须明确，不支持或无法完整表达的变更应在写入前报告并拒绝，不得静默遗漏。

差异应用成功只代表内容迁移成功，不意味着双方版本历史已经合并，也不自动建立提交对应关系。

### 5. 映射仅存在于边界

来源映射用于 SVN 与 Git 交界处的基线构建、来源追溯和差异交换，不参与 WT 内部的日常版本管理。

每次建立 Git 基线时，工具从用于构建该基线的干净 SVN 工作副本中自动获取来源清单，记录主树及各 External 的项目相对路径、仓库 UUID、来源 URL 和实际 Revision；External 还需记录版本是否固定及其定义。清单应与该次 Git 基线快照对应，并保留历史记录。

用户只需配置主仓库，External 来源由工具自动发现，无需手动维护组件配置。内部基线仅包含远端已提交内容，不从日常 `server` 工作副本复制未提交修改。

向 SVN 工作副本应用差异时，由 SVN 适配层处理实际工作副本边界及新增、删除等必要操作。进入 WT 后，所有目录统一遵循 Git 语义，无需继续维护各目录的 SVN 版本状态。

## 最小配置

```toml
[svn]
url = "https://svn.example.com/project/trunk"
```

内部 Git 基线仓库、来源清单和运行状态由工具维护，存放于 `.svnwt/`。该目录包含 WT 依赖的仓库及历史，不是可随意删除的缓存。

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

`init` 可以创建新的 `server`，也可以接管 URL 匹配的已有 SVN 工作副本。接管时不更新、清理或回滚已有文件；基线始终另行检出。再次执行 `init` 会检查已有环境，不重建基线。

目录结构如下：

```text
Project/
├── svnwt.toml
├── server/                   原生 SVN 工作副本，保留 externals
├── worktrees/
│   ├── feature-a/            普通 Git 开发线
│   └── feature-b/
└── .svnwt/
    ├── repo/                 SVN 与 Git 共用的一份基线工作文件
    │   ├── .svn/             主树的 SVN 元数据
    │   ├── .git/             Git 仓库及 WT 管理数据
    │   ├── trunk/
    │   └── protocs/          普通代码文件及 External 自身的 .svn
    ├── baselines/            按 Git 基线 Commit 保存来源清单
    ├── state.json            当前基线及 WT 登记
    ├── logs/                 差异应用结果
    └── pending.json          仅在应用进行中或中断后存在
```

### 基线与开发线

```sh
svnwt sync
svnwt list
svnwt update feature-a
svnwt remove feature-b
```

`sync` 先查询主仓库和已记录 External 的来源及 Revision；固定版本的 External 按清单中的版本检查，浮动 External 查询当前版本。全部来源不变时直接返回原基线，不下载文件，也不创建空的基线提交。

内部只保留一个 `.svnwt/repo/`：先将 SVN 主树及 External 检出到这里，再在同一目录初始化 Git。SVN 与 Git 共用同一份基线工作文件，各自保留版本管理元数据。

`sync` 检查内部 Git main 与已记录基线一致、SVN 工作副本干净后，直接对 `repo` 执行 `svn update`，由 SVN 处理增量下载、目录增删、属性产生的文件变化以及 External 更新。随后 Git 原地暂存并提交新快照，工具保存对应来源清单。没有第二份同步目录，没有 Python 文件复制、内容比较或手工路径搬运。

Git 的本地排除规则及暂存路径规则排除所有层级的 `.svn`，即使代码文件匹配 `.gitignore` 仍可纳入基线。SVN 状态检查仅排除工具自有、未受 SVN 管理的根 `.git` 目录，其余本地修改、未跟踪或忽略项、switched 子树均会导致同步拒绝。WT 只检出 Git 跟踪的代码文件，不包含 `.svn`。

首次构建需要 SVN 完整检出和 Git 首次索引；后续复用两者的原生增量能力。SVN/Git 自身仍会执行必要的状态、元数据和索引检查。`repo` 是工具独占的基础设施，用户日常的 `server` 和 WT 不参与基线更新。

整个过程输出阶段和耗时，并完整转发 SVN 原生检出/更新日志到 stderr，不抽样或重复末行。`A`、`U`、`D` 等是路径状态通知，不表示网络速度或完成百分比；工具不推算下载字节速度。最终 JSON 输出仍在 stdout。

`update` 要求 WT 没有未提交修改，通过 Git merge 引入新基线；失败时尝试中止合并，不推进该 WT 的基线记录。`remove` 拒绝删除含修改、未跟踪或忽略文件的 WT，并保留其 Git 分支历史；首版不会自动复用同名保留分支。

### 差异交换

```sh
svnwt diff feature-a
svnwt merge server feature-a --dry-run
svnwt merge server feature-a
svnwt merge feature-a server
svnwt merge feature-a feature-b --path trunk/module
svnwt merge svn feature-a -c 10258
svnwt merge svn feature-a -r 10250:10258
svnwt export feature-a -o feature.patch
svnwt apply server feature.patch --dry-run
svnwt apply server feature.patch
```

| 来源及选项 | 差异范围 |
| --- | --- |
| `server` | 各 SVN 工作副本的本地未提交文件修改，包含目录型 External |
| WT 默认 / `--scope all` | 该 WT 已记录基线到当前工作文件的净差异 |
| WT `--scope committed` | 已记录基线到 HEAD |
| WT `--scope uncommitted` | HEAD 到当前工作文件，包含暂存及未暂存内容 |
| WT `--base <commit>` | 显式指定 Git 比较起点，适用于自行调整历史后选择新的参照 |
| `svn -c N` / `svn -r M:N` | 配置的主仓库路径在指定 Revision 间的差异，不展开 External 内容变化 |
| `--include-untracked` | 显式纳入未跟踪文件；WT 中仍排除忽略文件 |
| `--path <relative-path>` | 按项目根目录相对路径过滤，可重复指定 |

默认差异是累计净差异，不是上次交换后的增量。工具不推断需求归属，不自动识别“已正式集成”，也不保证重复应用成功。

WT 差异提取复用 `git diff` 的变更路径和补丁输出；历史内容通过一次 `git cat-file --batch` 读取，仅验证受影响文件。远端 SVN 差异先读取 `svn diff --summarize --xml`，只导出指定范围内变更文件的前后版本。`--path` 在读取文件内容前生效。

应用 Patch 时，先用 `git apply --numstat -z` 获取受影响路径，再只复制这些目标文件到临时目录，执行原生 `git apply --check` 及试应用。目标已有暂存、未暂存或未跟踪修改涉及同一文件或父子路径时，整次操作拒绝。应用到 `server` 时安排必要的 `svn add` / `svn delete`；应用到 WT 时只修改工作文件，不修改暂存区或自动提交。正式 SVN 提交仍由用户完成。

所有命令的执行阶段和耗时写入 stderr；`create`、`update`、`doctor`、SVN 新增删除及恢复操作实时转发原生输出，包括使用回车刷新的 Git 进度。JSON 与 `diff` 的原始 Patch 内容仅写入 stdout。已实时输出的失败日志不会在最终错误摘要中重复播放。普通命令只做必要的完整性检查，完整 `git fsck` 保留给显式 `doctor`；`update` 会拒绝打断已有 Git 合并、变基等操作。

### 中断恢复

```sh
svnwt recover
```

写入目标前保存受影响文件的原内容和预期结果；中途失败会保留 `.svnwt/pending.json` 并阻止后续普通命令。`recover` 核对内容及相关 SVN 来源后，恢复受影响文件和本次 SVN 新增、删除安排。若文件在中断后又被编辑，会拒绝恢复并保留材料；恢复可能留下空的普通目录。

进程被强制终止可能留下 `.svnwt/operation.lock`。确认原进程已经停止后，手动移除该锁文件，再执行 `recover`。初始化、同步或 WT 管理中断的异常状态需人工检查；首版恢复命令仅覆盖差异应用。工具锁不限制编辑器或原生 Git/SVN 命令，操作期间应停止对同一目标的并发写入。

### 首版限制

- 差异交换支持普通 UTF-8 文本文件增删改，包括空文件；已有二进制文件可以存在于基线中，但二进制修改会被拒绝。
- 目录型 External 自动发现且可编辑；文件型 External、符号链接、Git 子模块、纯空目录及 SVN 目录删除尚未支持。
- 不迁移 SVN 属性、复制/移动历史或权限变更。SVN 本地属性及复制/移动变更会拒绝；涉及已有文件属性的内容交换也保守拒绝。WT 文件重命名按删除加新增交换。
- 外部导入仅支持 Git 格式的统一差异 Patch。原生 SVN Patch 的完整格式兼容性待验证。
- Windows MVP 的 SVN 本地路径及参数暂限 ASCII，中文文件名的 SVN 交换在写入前拒绝；WT 之间可交换 UTF-8 中文文件名。本机 SVN CLI 的非 ASCII 参数兼容问题仍待解决。
- 预检和写入之间、以及多文件写入过程不具备文件系统级事务保证。中断时可能有部分文件已写入，需按恢复流程处理。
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

集成测试需要 `svnadmin`，会在临时目录创建两个独立 SVN 仓库及其工作副本，不使用现有 `server` 或真实远端仓库。
