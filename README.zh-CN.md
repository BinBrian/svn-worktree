# svn-worktree

[English](README.md) | 简体中文

[![CI](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml/badge.svg)](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

`svnwt` 是一个轻量编排工具，以 SVN 正式代码快照为基线，用 Git Worktree 扩展本地开发空间，通过原生 Git 和 SVN 显式传递选定的差异。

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

**传递范围**

`svnwt merge` 要求参与的 worktree 已合入最新本地基线。落后时先运行 `svnwt update <name>`。仅 `svnwt diff` 支持 `--base`。Git 预演完成只读检查后返回 `planned`（**0**）。SVN 预演不写目标，返回 `applied`（**0**）或 `conflicted`（**3**）。正式传递使用原生三方合并，保留 SVN 文本冲突标记 `C`（**3**），不写入 `svn:mergeinfo`。

- 新文件可按需创建或浅层登记父目录，未选中的兄弟文件仍保持未版本化。
- 已有同名普通未版本化文件（`?`）即使内容相同或为空也需要 `--force`。重试前先核对整批 `warnings`。双方非空且内容不同的新增文件在登记后仍可能发生原生冲突。
- `--force` 只授权选中文件自身的操作。目标或父目录被忽略（`I`）、`?` 目录下已有文件状态不明、文件阻塞父路径、目标为目录、受控父目录已删除或缺失时，整批拒绝。请先用 SVN 处理相关路径。该选项不会透传给 `svn merge`。

**SVN 删除与恢复**

- 将缺失文件（`!`）排入删除、通过修改清空非空文件、用新增空文件覆盖同名非空文件，都需要 `--force`。即使内容与传入变更的前像相同，删除 SVN 本地新增或修改的文件也需要 `--force`（`delete_vs_edit`）。已排入删除且无残留的文件无需再操作。普通修改仍使用原生三方合并。
- 目标必须是节点类型可确认的普通 UTF-8 文本文件。不能将缺失的目录按文件排入删除。
- 保留文件的修改在临时工作副本里预演。恢复 `--keep-local` 文件前，工具会在同目录保存并核验副本。若恢复失败或中断，请查看 `reason`，保留 `.svnwt-keep-*.bak`，检查现场后再决定是否重试。状态查询失败时仍会报告已收到的原生冲突路径。

从 SVN 传入时（`svnwt merge svn <worktree>` 或 `svnwt create <name> --from-svn`），要求目标 worktree 工作区干净，并局部核验受影响路径的来源 URL、仓库 UUID、External 归属以及 SVN `BASE` 与当前基线内容一致（SVN 中无关文件的混合版本或远端无关提交不会阻断传递）。双端仅发生原生冲突时均返回退出码 **3**（`conflicted`）；伴随执行错误时返回 `incomplete` 和退出码 **1**，并保留已知冲突与已完成 `forced` 动作。Ctrl+C 中断后退出码为 **130**，重试前请检查可用的分组结果和目标现场。

写入后，若 Ctrl+C 中断最后一条进度提示，`merge` 和 `create --from-svn` 会报告 `incomplete`，此时所有分组都可能已经是 `applied`。请核对 `files` 和 `groups`，避免重复执行。

从 SVN 迁入时，工具按选定路径写入，不跟随目标分支的文件或目录改名。修改已改名的文件可能在原路径产生修改/删除冲突。遇到 `incomplete` 时，新 worktree 可能已经创建，重试前请检查工作区和暂存区。

两个方向的 `--path` 均按来源工作区的大小写规则匹配并保留原始拼写。SVN 预检覆盖受影响路径的属性（含 `D`/`!` 的 `BASE` 属性）、未解决冲突、稀疏路径、替换、链接、大小写别名及 External 边界。新增文件和目录会核验有无意外属性。收到 `incomplete` 时先检查 `reason` 和 `groups` 再重试。

### 基线与工作区

- `svnwt sync` 核对冻结的 SVN 远端并更新内部工作副本及 External。Git 树、来源身份、拓扑、定义及固定版本均相同时，仅主树或浮动 External 修订号前进会复用原提交和清单。
- `svnwt status` 分别给出推导路径 `path`、创建分支 `branch`、Git 当前分支 `current_branch`（游离 HEAD 时为 `null`）、登记基线 `recorded_base`、有效基线 `base` 和 Git 短状态 `status`。无法确认有效基线时返回 `base: null` 和 `base_error`，其他工作区继续显示。
- `svnwt update <name> [--sync]` 在同步或合并前检查整个工作区，发现 `assume-unchanged` 或 `skip-worktree` 就拒绝。快进更新无额外提交。自动合并提交和 `--continue` 均遵循操作者的 Git 身份、钩子及签名设置。钩子或签名失败后请检查 `git status`，登记基线保持不变。
- `svnwt create <name> [--sync] [--from-svn [--path <rel>...]]` 在本地基线上新建工作区，可同时迁入选定的 SVN 改动。还原 SVN 文件前请先核对传递结果。
- `svnwt ignore list | add <pattern>... | remove <pattern>...`：显式管理跨 worktree 共享的本地忽略规则，不在工作区产生 `.gitignore`。
- `svnwt update <name> --continue | --abort`：完成已解决冲突的基线合并或回退进行中的基线合并（直接基于原生 Git `MERGE_HEAD` 判断其是否为更新的合法基线提交；绝不触碰业务分支合并，也不修改 `MERGE_MSG`）。
- `svnwt merge svn <worktree>`：通过原生 `git cherry-pick --no-commit` 将原生 SVN 主工作副本的纯文本差异传递至干净且已对齐最新基线的 Git worktree（Git 登记原生 `UU`/`AA`/`modify_delete` 冲突时返回退出码 `3`）。`svnwt merge` 仅支持跨 SVN/Git 边界传递（`<worktree> -> svn` 与 `svn -> <worktree>`）；各 worktree 共享 `.svnwt/repo` 与本地 `svnwt/<name>` 分支，worktree 之间协作请直接使用原生 Git（如 `git merge svnwt/<source>`、`git cherry-pick`），或通过 `svnwt diff <source>` 导出未提交/按路径过滤的净差异。
- 若工作区在 `svnwt diff` 查询期间消失，命令可能以退出码 `1` 结束且不输出补丁。重试前请用 `svnwt status` 核对登记。
- `merge` 和 `create --from-svn` 完成差异提取后，`files` 列出选中的变更文件，即使后续检查拒绝操作也会保留。请结合 `status` 和 `groups` 判断实际执行情况。

> **状态格式变更**　schema `5` 的每个工作区登记只保存 `base`。遇到旧格式会拒绝操作，不迁移或重新初始化。请保留 `.svnwt/` 和其中的 Git 历史，使用与原格式匹配的 `svnwt` 版本。

更多命令可通过 `svnwt --help` 查看，完整架构与使用规范见 [docs/architecture.md](docs/architecture.md)。

## Coding Agent 技能

[svnwt 技能](skills/svnwt/SKILL.md) 指导 Agent 选择工作区、更新基线、预检差异和交付改动。先单独安装 CLI，再将整个 [skills/svnwt](skills/svnwt) 目录复制到 Agent 的技能目录。Codex 项目级安装可放在目标项目的 `.agents/skills/svnwt/`，保留 `SKILL.md` 及配套参考文件。

示例请求：`使用 $svnwt 预检 feature-a 中 src/login 的改动能否合入 SVN。列出遗漏文件，先不要实际合入。`

通过 [Harbor 执行评测](evals/README.md)可在临时 SVN/Git 仓库中对比各 Agent 在 18 个业务场景下的表现。自动核验工作区终态和仓库保护 hook 记录，由 Agent 自主决定是否使用已安装的技能。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
