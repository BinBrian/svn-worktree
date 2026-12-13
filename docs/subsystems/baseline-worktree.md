# 子系统：基线与开发线

涉及模块：`src/svnwt/config.py`、`src/svnwt/project.py`、`src/svnwt/svn.py`、`src/svnwt/cli.py`。

## 命令一览

```sh
svnwt init <svn-path> [--worktrees <dir>]
svnwt init
svnwt sync
svnwt status
svnwt create <name>
svnwt update <name> [--sync]
svnwt remove <name>
svnwt doctor
```

## 状态模型（`.svnwt/state.json`，`schema: 3`）

```json
{
  "schema": 3,
  "svn": {
    "path": "my-project",
    "url": "https://svn.example.com/project/trunk",
    "repository_uuid": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
  },
  "worktrees_dir": "worktrees",
  "baseline": "<git-commit-sha>",
  "worktrees": {
    "feature-a": {
      "path": "worktrees/feature-a",
      "branch": "svnwt/feature-a",
      "base": "<git-commit-sha>"
    }
  }
}
```

- `svn.path` 与 `worktrees_dir` 均为相对项目根目录的 POSIX 路径，须位于项目根内、非根且互不重叠。
- 每个 worktree 的登记路径为 `<worktrees_dir>/<name>`，创建时的分支为 `svnwt/<name>`。用户可在 worktree 内切换分支。登记的 `base` 与项目的 `baseline` 均使用仓库的完整 Git 提交 ID。读取时发现登记缺失或不一致，命令会报错并保留原状态。
- 每次基线提交同时写入 `.svnwt/baselines/<commit>.json`，记录主树（`path == "."`）及所有目录型 External 的 `url`、`repository_uuid`、`revision` 与 External 定义。

## 命令契约

- **初始化（`init`）**：
  - 仅接管项目根内已存在的原生 SVN 工作副本根目录（经 `svn info --xml` 的 `wc-info/wcroot-abspath` 校验），自动读取并冻结远端 URL 与 `repository_uuid`，原工作区文件保持原样。
  - 首次初始化在 `.svnwt/repo/` 独立检出远端当前版本并提交初始 Git 基线；成功后在 Windows 下将 `.svnwt/` 标记为隐藏，stdout 输出 `baseline`、`svn` 与 `worktrees_dir`。
  - 已初始化目录无参或同参重跑执行轻量 `doctor(full=False)` 并复用基线；异参重跑、在已有项目子目录或 SVN 工作副本内执行均拒绝，前置失败不创建 `.svnwt/`。
- **单仓增量同步（`sync`）**：
  - 确认 `.svnwt/repo/` 的 Git 与 SVN 状态均干净，并核对远端与内部副本的 `url` + `repository_uuid` 均匹配冻结身份（不跟随主工作副本的 `svn switch`）。
  - 首次检出和每次更新后，暂存前复核来源清单中的主树身份、路径唯一性和 External 定义。校验失败时保留现场，基线不推进。
  - 在 `.svnwt/repo/` 原地执行 `svn update`，由 SVN 原生处理增量更新及浮动/固定 External（含 `-r`、`@REV` 及多级目录 External）；内容与来源清单均无变化时沿用原基线，有变化则原地提交新快照并更新来源清单。
- **创建与更新（`create` / `update`）**：
  - `create` 从当前最新基线创建具名分支 `svnwt/<name>` 及独立 worktree（路径位于 `<worktrees>/<name>`）。
  - `update` 要求 worktree 工作区干净、无进行中的 Git 操作、历史未偏离记录基线，且新基线与本地 `.gitignore` 忽略文件无路径冲突；附加 `--sync` 时先同步远端基线再合入。
  - `update` 通过原生 Git merge 引入新基线；命中内容冲突时保留原生 Git 冲突现场（不推进 `base`），用户解决并 `git commit`（或 `git merge --abort`）后，`status` / `diff` / `merge` 通过 `effective_base()` 自动识别已合入的最新合法基线。
- **安全移除（`remove`）**：
  - 要求 worktree 无修改/未跟踪/忽略文件、无 `assume-unchanged` / `skip-worktree` 隐藏标记、处于具名分支（拒绝游离 `HEAD`）且无进行中的 Git 操作。
  - 移除工作区目录后保留对应 Git 分支历史，新建 worktree 需使用新名称。
- **显式体检（`doctor`）**：
  - 执行完整 `git fsck --no-reflogs`、内部基线仓干净性、首父基线链全部来源清单完整性、各 worktree 归属校验及原生 SVN 主工作副本来源身份（URL + UUID）校验；普通命令仅执行必要轻量检查。
