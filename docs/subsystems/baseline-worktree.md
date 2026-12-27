# 子系统：基线与开发线

`config.py` 校验布局并提供 `Project` 路径上下文，`state.py` 管理项目打开、登记与状态文件，`files.py` 托管渲染 `.git/info/exclude`。`maintenance.py` 负责初始化、查询、体检与共享忽略规则编辑，`baseline.py` 负责快照，`worktree.py` 负责工作区生命周期。

## 命令一览

```sh
svnwt init <svn-path> [--worktrees <dir>]
svnwt init
svnwt sync
svnwt status
svnwt create <name> [--sync] [--from-svn [--path <rel>...]]
svnwt update <name> [--sync | --continue | --abort]
svnwt remove <name>
svnwt ignore list
svnwt ignore add <pattern>...
svnwt ignore remove <pattern>...
svnwt doctor
```

## 状态模型（`.svnwt/state.json`，`schema: 5`）

```json
{
  "schema": 5,
  "svn": {
    "path": "my-project",
    "url": "https://svn.example.com/project/trunk",
    "repository_uuid": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
  },
  "worktrees_dir": "worktrees",
  "baseline": "<git-commit-sha>",
  "ignores": [
    "__pycache__/",
    "*.py[cod]"
  ],
  "worktrees": {
    "feature-a": {
      "base": "<git-commit-sha>"
    }
  }
}
```

- `svn.path` 与 `worktrees_dir` 均为相对项目根目录的 POSIX 路径，须位于项目根内、非根且互不重叠。
- `ignores` 仅保存操作者通过 `svnwt ignore` 显式声明的本地 Git exclude 规则列表；不做 `svn:ignore` / `svn:global-ignores` 自动翻译，所有规则由 `svnwt` 统一托管渲染至 `.svnwt/repo/.git/info/exclude`（固定附加内核项 `.svn/`）。
- 每个 worktree 仅保存 `base`。它与项目 `baseline` 均为完整 Git 提交 ID。路径由 `<worktrees_dir>/<name>` 推导，创建分支为 `svnwt/<name>`。打开旧格式、非法名称、带额外字段或损坏 ID 的登记时拒绝操作，保留现有数据。旧项目使用与其格式匹配的版本。
- 每次基线提交同时写入 `.svnwt/baselines/<commit>.json`，记录主树（`path == "."`）及所有目录型 External 的 `url`、`repository_uuid`、`revision` 与 External 定义。

### 操作期间的登记快照

`state.py` 把磁盘登记解码为 `ProjectState`。工作区登记在内存中是只读的名称到基线 ID 映射。写入和评测输出都使用相同的 schema 5 表示。初次同步取得基线后才构造可写入的快照。

写操作取得必要锁后读取当前登记。`sync_locked` 返回已确认的快照。带 `--sync` 的操作使用它继续创建或更新，即使后续步骤失败也保留已成功同步的内部基线。忽略规则渲染失败时用修改前的独立快照恢复登记。

## 命令契约

- **初始化（`init`）**：
  - 仅接管项目根内已存在的原生 SVN 工作副本根目录（经 `svn info --xml` 的 `wc-info/wcroot-abspath` 校验），自动读取并冻结远端 URL 与 `repository_uuid`，原工作区文件保持原样。
  - 首次初始化在 `.svnwt/repo/` 独立检出远端当前版本并提交初始 Git 基线，初始化托管 `.git/info/exclude`；成功后在 Windows 下将 `.svnwt/` 标记为隐藏，stdout 输出 `baseline`、`svn` 与 `worktrees_dir`。
  - 已初始化目录无参或同参重跑执行轻量 `doctor(full=False)` 并复用基线；异参重跑、在已有项目子目录或 SVN 工作副本内执行均拒绝，前置失败不创建 `.svnwt/`。
- **单仓增量同步（`sync`）**：
  - 确认 `.svnwt/repo/` 的 Git 与 SVN 状态均干净，并核对远端与内部副本的 `url` + `repository_uuid` 均匹配冻结身份（不跟随主工作副本的 `svn switch`）。
  - 原地执行 `svn update`，由 SVN 更新浮动、固定及嵌套 External。完整比较暂存后的 Git 树（含文件模式）及各来源的路径、URL、UUID、定义与固定版本。仅主树或浮动 External 修订号前进时，沿用基线提交和原始清单。清单中的修订号表示生成快照的时刻。来源变化、修订回退或树变化时创建新快照。
  - `sync_locked` 在调用方已持项目锁时复用。它将确认后的基线写入同一份状态。后续建树或更新失败也保留已发布的基线。
- **状态查询（`status`）**
  - 只读返回推导的 `path`、创建分支 `branch`、当前 `current_branch`、`recorded_base`、有效 `base` 和 Git 短状态 `status`。允许用户切换分支，游离 HEAD 的当前分支为 `null`。
  - 原生 Git 完成合并后可立即推导新基线。工作区关联失效、历史偏离、存在多个合并基点、清单缺失或 Git 查询失败时，该工作区 `base` 为 `null` 并附 `base_error`。其余工作区照常查询。查询不改登记或索引。
- **显式忽略规则（`ignore list / add / remove`）**：
  - `ignore list` 返回 `{"core": [".svn/"], "local": [...]}`；
  - `ignore add` / `ignore remove` 校验单行合法模式（禁止注释、全部 ASCII 控制字符 `0x00`–`0x1f`/`0x7f` 与反忽略 `.svn`），在 `project.lock` 保护下原子更新 `state.json` 并通过安全原子写重渲染 `.svnwt/repo/.git/info/exclude`（渲染失败时回滚 `state.json`）。
  - **忽略规则仅用于控制工作区可见性，不代表数据删除授权**；所有 worktree 共享同一份本地排除规则，不污染工作区 `.gitignore`。
- **创建与更新（`create` / `update`）**：
  - `create` 从当前最新基线创建具名分支 `svnwt/<name>` 及独立 worktree（路径位于 `<worktrees>/<name>`），返回含 `baseline` 的 JSON；附加 `--sync` 时先同步远端基线再创建；附加 `--from-svn`（可选重复 `--path <rel>`）时，在建 worktree 之前完成原生 SVN 变更抽取、非空校验、来源身份与受影响路径 `BASE == R` 校验及基线大小写碰撞检查，任一前置检查失败均不创建 worktree 或分支，全部通过后创建 worktree 并将选定改动通过原生 Git 迁入暂存区（未选中的 SVN 本地修改留在原生 SVN 原地不动）。`--path` 仅允许配合 `--from-svn` 使用。
  - `create --from-svn` 在开始创建分支和 worktree 前启动传递记录。此后失败返回 `incomplete` 并保留已知分组，Ctrl+C 额外返回 `interrupted: true` 及退出码 130。重试前检查 `svnwt status`、目标目录及暂存内容，工具不会自动删除已创建的分支或目录。
  - 普通 `update` 先验证工作区身份、脏状态、进行中操作和历史，再检查整个索引。任意 `assume-unchanged` 或 `skip-worktree` 标志都会阻止 `--sync` 和合并。获取目标基线后再检查忽略文件是否会被覆盖。
  - 快进不创建提交。非快进合并及 `--continue` 使用操作者的 Git 身份、钩子及签名。内部快照、导出补丁用的临时提交和传递用的 `commit-tree` 对象保持工具身份。签名、身份或钩子失败不会推进登记。只有索引存在未合并项才报告内容冲突。
  - `update` 通过原生 Git merge 引入新基线；命中内容冲突时保留 `MERGE_HEAD` 原生现场（不推进 `base`，不改写 `MERGE_MSG`，也不在 `state.json` 写入冗余的临时状态）；CLI 传入 `-C` 时冲突恢复提示附带转义后的 `-C` 参数。用户解决并暂存后可运行 `svnwt update <name> --continue`（通过 `git commit --no-edit --cleanup=strip` 完成提交并精准推进 `base` 到实际合入的 `MERGE_HEAD` 基线提交，即使期间并发 `sync` 已推进项目 `baseline`），或运行 `svnwt update <name> --abort` 执行原生 `git merge --abort`。**契约边界**：`--continue` 与 `--abort` 以原生 Git `MERGE_HEAD` 为唯一真相源，仅操作“当前 `MERGE_HEAD` 为合法且更新于已记录 `base` 的基线提交（具备有效 `.svnwt/baselines/<commit>.json` 清单）”的合并现场，拒绝触碰任意业务分支合并，也不为了防用户对同一基线自行执行原生合并而篡改 `MERGE_MSG`。若用户已用原生 `git` 直接完成或中止合并，后续 `--continue`/`--abort` 报错拒绝，`effective_base()` 与下一次 `update` 自动识别已合入基线。
- **安全移除（`remove`）**：
  - 要求 worktree 合法注册且未被 `git worktree lock` 锁定，无修改/未跟踪/忽略文件、无 `assume-unchanged` / `skip-worktree` 隐藏标记、处于具名分支（拒绝游离 `HEAD`）且无进行中的 Git 操作；
  - 删除前无跟随遍历整个待移除 worktree，若发现嵌套 `.git`、`.svn`、`.svnwt` 或不可读目录一律拒绝（不提供 `--clean-ignored` 删盘选项，忽略缓存由操作者自行清理）。
  - 移除工作区目录后保留对应 Git 分支历史，新建 worktree 需使用新名称。
- **显式体检（`doctor`）**：
  - 执行完整 `git fsck --no-reflogs`、内部基线仓干净性、首父基线链全部来源清单完整性、各 worktree 双向元数据归属校验、托管 `.git/info/exclude` 一致性校验及原生 SVN 主工作副本来源身份（URL + UUID）校验。
