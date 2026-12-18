# svn-worktree

[English](README.md) | 简体中文

[![CI](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml/badge.svg)](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

基于 Git Worktree 的 SVN 本地多线开发拓展工具，CLI 为 `svnwt`。

保留原生 SVN 主工作副本作为完整自治的开发与正式提交空间，通过本地 Git Worktree 提供相互隔离的多线开发空间，并分别借助原生 Foreign-Repository `svn merge`（`worktree -> svn`）与原生 `git cherry-pick --no-commit`（`svn -> worktree`）在 SVN 与 Git worktree 边界之间传递纯文本差异。

![svn-worktree 架构图](docs/architecture.svg)

## 背景

- 单一本地 SVN 工作副本同时承载需求开发、缺陷修复与临时改动，多任务并行极易互相干扰。
- 团队维持单开发分支协作模式，不便为本地并行任务频繁维护远端 SVN 分支或切换本地部署目录。
- 希望在保留现有 SVN 开发与提交流程的前提下，引入独立的多线工作区与 AI 协作开发能力，充分利用 Git 的本地提交与回档，最终将净改动干净传递回原生 SVN 主工作副本复核并提交。

## 快速上手

依赖 Python 3.8+、Git CLI 与 SVN CLI（运行时零第三方依赖；仅执行 `svnwt merge <worktree> svn` 时需要本机 `svnadmin`）。

Linux 和 macOS 上的 SVN 路径含中文等非 ASCII 字符时，请使用 UTF-8 区域设置。Windows 上的 SVN 路径和参数仅支持 ASCII。

```sh
python -m pip install -e .
```

在已有原生 SVN 主工作副本的父目录（项目根目录）下，5 步即可跑通完整开发与交付：

```sh
# 1. 接入已有原生 SVN 主工作副本并初始化内部基线（可选 --worktrees <dir>）
svnwt init my-project

# 2. 创建独立开发线 worktree
svnwt create feature-a

# 3. 在 worktree 内按 Git 习惯开发与提交（新增文件需先 git add）
cd worktrees/feature-a
# ... 编辑代码 ...
git add -A && git commit -m "implement feature-a"
cd ../..

# 4. 可选预演并通过原生 Foreign-Repository `svn merge` 将净差异传递回原生 SVN 主工作副本
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn

# 5. 在原生 SVN 主工作副本复核差异（如有 SVN 原生 `C` 冲突则用 `svn resolve` / TortoiseSVN 解决）并正式提交
cd my-project
svn status && svn diff
svn commit -m "feat: implement feature-a"
```

**CLI 契约说明**　所有 `svnwt merge` 均要求参与的 worktree 已对齐当前本地基线（落后时先执行 `svnwt update <name>`）；`--base` 仅在只读 `svnwt diff` 中提供。`worktree -> svn` 通过一次性微型临时 SVN 仓执行原生三方合并并登记 SVN 原生 `C` 冲突（`status: "conflicted"`，退出码 **3**，零 `svn:mergeinfo` 污染，合并后即刻清理临时仓）。未受控父目录自动转 `A` 并保留同目录无关 `?` 文件；未受控 `Add vs Add` 先以 `--no-auto-props` 局部 `svn add`，同内容直接完成、双方非空且内容不同时转为原生 `C` 冲突。遇结构性冲突（`Delete vs Edit`、`Edit vs Delete`、`Edit vs Unversioned`、`D`/`!` 路径或祖先、`keep-local` 残留、文件/目录类型障碍、空文件覆盖非空文件）默认整批前置告警并拒绝（`status: "rejected"`，退出码 **1**，零写入，详见 `warnings`）；仅在显式传入 `--force`（仅限 `worktree -> svn`）时执行经校验的结构动作，普通文本冲突始终保持原生 `C`。SVN `--dry-run` 零写入，干净返回 `applied`（退出码 **0**）、预测冲突返回 `conflicted`（退出码 **3**）；Git 预演返回 `planned`（退出码 **0**），无法预测冲突。

**SVN 删除与恢复**

- 将缺失文件（`!`）排入删除、通过修改清空非空文件、用新增空文件覆盖同名非空文件，都需要 `--force`。即使内容与传入变更的前像相同，删除 SVN 本地新增或修改的文件也需要 `--force`（`delete_vs_edit`）。已排入删除且无残留的文件无需再操作。普通修改仍使用原生三方合并。
- 文件目标实际为缺失目录、待删目录含缺失的 SVN 节点、节点类型无法确认、二进制或无效 UTF-8 内容都会阻止强删。检查覆盖文件型障碍和待删目录中的全部文件，包括被忽略及未受控文件。
- 保留文件的修改在临时工作副本里预演。恢复 `--keep-local` 文件前，工具会在同目录保存并核验副本。若恢复失败或中断，请查看 `reason`，保留 `.svnwt-keep-*.bak`，检查现场后再决定是否重试。状态查询失败时仍会报告已收到的原生冲突路径。

从 SVN 传入时（`svnwt merge svn <worktree>` 或 `svnwt create <name> --from-svn`），要求目标 worktree 工作区干净，并局部核验受影响路径的来源 URL、仓库 UUID、External 归属以及 SVN `BASE` 与当前基线内容一致（SVN 中无关文件的混合版本或远端无关提交不会阻断传递）。双端仅发生原生冲突时均返回退出码 **3**（`conflicted`）；伴随执行错误时返回 `incomplete` 和退出码 **1**，并保留已知冲突与已完成 `forced` 动作。Ctrl+C 中断后退出码为 **130**，重试前请检查可用的分组结果和目标现场。

从 SVN 迁入时，工具按选定路径写入，不跟随目标分支的文件或目录改名。修改已改名的文件可能在原路径产生修改/删除冲突。`merge` 和 `create --from-svn` 都会返回 `status`、`files` 和 `groups`。遇到 `incomplete` 时，新 worktree 可能已经创建，重试前请检查工作区和暂存区。

两个方向的 `--path` 均按来源工作区的大小写规则选择文件，保留原始拼写。写入 SVN 前，受影响文件本地属性修改（及 `D`/`!` 的 `BASE` 属性）、祖先属性冲突、稀疏工作副本（`depth=exclude` 或非 `infinity` 祖先）、`R` 替换态，以及 `--force` 待删目录内嵌套 `.git`/`.svn`/`.svnwt`、链接/Junction 或 External 重叠，都会在写入前硬拒绝；所有 `svn add` 均隔离 `auto-props`/`svn:auto-props`。核验发现未确认路径或计划外删除/冲突时返回 `incomplete`，重试前请检查 `reason` 和 `groups`。

常用补充命令：

- `svnwt create <name> [--sync] [--from-svn [--path <rel>...]]`：基于当前基线创建新 worktree（可选先 `--sync` 同步远端），或直接将原生 SVN 中选定的本地改动迁入新建 worktree，方便随后还原原生 SVN 对应路径处理紧急任务。
- `svnwt ignore list | add <pattern>... | remove <pattern>...`：显式管理跨 worktree 共享的本地忽略规则，不在工作区产生 `.gitignore`。
- `svnwt update <name> --continue | --abort`：完成已解决冲突的基线合并或回退进行中的基线合并（直接基于原生 Git `MERGE_HEAD` 判断其是否为更新的合法基线提交；绝不触碰业务分支合并，也不修改 `MERGE_MSG`）。
- `svnwt merge svn <worktree>`：通过原生 `git cherry-pick --no-commit` 将原生 SVN 主工作副本的纯文本差异传递至干净且已对齐最新基线的 Git worktree（Git 登记原生 `UU`/`AA`/`modify_delete` 冲突时返回退出码 `3`）。`svnwt merge` 仅支持跨 SVN/Git 边界传递（`<worktree> -> svn` 与 `svn -> <worktree>`）；各 worktree 共享 `.svnwt/repo` 与本地 `svnwt/<name>` 分支，worktree 之间协作请直接使用原生 Git（如 `git merge svnwt/<source>`、`git cherry-pick`），或通过 `svnwt diff <source>` 导出未提交/按路径过滤的净差异。

> **状态版本说明**：当前 `.svnwt/state.json` 使用 schema `4`（不内置旧格式兼容分支）。若在已有项目上遇到 schema 不匹配提示，请务必保留 `.svnwt/` 及其 Git 历史，使用对应版本的 `svnwt` 或经过验证的独立迁移方案，切勿直接删除 `.svnwt/`。

更多命令可通过 `svnwt --help` 查看，完整架构与使用规范见 [docs/architecture.md](docs/architecture.md)。

## Coding Agent 技能

[svnwt 技能](skills/svnwt/SKILL.md) 指导 Agent 选择工作区、更新基线、预检差异和交付改动。先单独安装 CLI，再将整个 [skills/svnwt](skills/svnwt) 目录复制到 Agent 的技能目录。Codex 项目级安装可放在目标项目的 `.agents/skills/svnwt/`，保留 `SKILL.md` 及配套参考文件。

示例请求：`使用 $svnwt 预检 feature-a 中 src/login 的改动能否合入 SVN。列出遗漏文件，先不要实际合入。`

可通过[技能评测](evals/README.md)在临时本地仓库中验证工作流。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
