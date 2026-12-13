# svn-worktree

[English](README.md) | 简体中文

[![CI](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml/badge.svg)](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

基于 Git Worktree 的 SVN 本地多线开发拓展工具，CLI 为 `svnwt`。

保留原生 SVN 主工作副本作为唯一权威交付与提交入口，通过本地 Git Worktree 提供相互隔离的多线开发空间，并按需在空间之间交换纯文本差异。

![svn-worktree 架构图](docs/architecture.svg)

## 背景

- 单一本地 SVN 工作副本同时承载需求开发、缺陷修复与临时改动，多任务并行极易互相干扰。
- 团队维持单开发分支协作模式，不便为本地并行任务频繁维护远端 SVN 分支或切换本地部署目录。
- 希望在保留现有 SVN 开发与提交流程的前提下，引入独立的多线工作区与 AI 协作开发能力，充分利用 Git 的本地提交与回档，最终将净改动干净汇总回原生 SVN 主工作副本提交。

## 快速上手

依赖 Python 3.8+、Git CLI 与 SVN CLI（运行时零第三方依赖）。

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

# 4. 预检并将净差异合入原生 SVN 主工作副本
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn

# 5. 在原生 SVN 主工作副本复核差异并正式提交
cd my-project
svn status && svn diff
svn commit -m "feat: implement feature-a"
```

更多命令可通过 `svnwt --help` 查看，完整架构与使用规范见 [docs/architecture.md](docs/architecture.md)。

## Coding Agent 技能

[svnwt 技能](skills/svnwt/SKILL.md) 指导 Agent 选择工作区、更新基线、预检差异和交付改动。先单独安装 CLI，再将整个 [skills/svnwt](skills/svnwt) 目录复制到 Agent 的技能目录。Codex 项目级安装可放在目标项目的 `.agents/skills/svnwt/`，保留 `SKILL.md` 及配套参考文件。

示例请求：`使用 $svnwt 预检 feature-a 中 src/login 的改动能否合入 SVN。列出遗漏文件，先不要实际合入。`

可通过[技能评测](evals/README.md)在临时本地仓库中验证工作流。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
