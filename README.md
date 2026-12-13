# svn-worktree

English | [简体中文](README.zh-CN.md)

[![CI](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml/badge.svg)](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A local Git Worktree extension for SVN working copies, exposed via the `svnwt` CLI.

Keep your native SVN working copy as the single authoritative surface for review and commits, isolate parallel tasks and AI coding agents in local Git worktrees, and exchange clean UTF-8 text diffs on demand.

![svn-worktree architecture](docs/architecture.svg)

## Background

- Working on features, bug fixes, and local experiments in a single SVN working copy causes constant interference between parallel tasks.
- Teams collaborating on a single SVN development branch prefer not to maintain extra remote SVN branches or juggle multiple deployment directories.
- `svn-worktree` keeps your existing SVN workflow intact while adding isolated local Git worktrees—so you can commit and roll back freely in Git, then deliver one clean net change back into the native SVN working copy.

## Quick Start

Requires Python 3.8+, Git CLI, and SVN CLI (zero third-party Python runtime dependencies).

```sh
python -m pip install -e .
```

From the parent directory (project root) of your existing native SVN working copy:

```sh
# 1. Attach your existing native SVN working copy and initialize the internal baseline (optional --worktrees <dir>)
svnwt init my-project

# 2. Create an isolated task worktree
svnwt create feature-a

# 3. Develop and commit freely in Git inside the worktree (stage new files with git add)
cd worktrees/feature-a
# ... edit files ...
git add -A && git commit -m "implement feature-a"
cd ../..

# 4. Preflight and merge the net diff back into the native SVN working copy
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn

# 5. Review and commit natively in SVN
cd my-project
svn status && svn diff
svn commit -m "feat: implement feature-a"
```

Run `svnwt --help` for all commands, or see [docs/architecture.md](docs/architecture.md) for architecture and subsystem details.

## Coding agents

The [svnwt skill](skills/svnwt/SKILL.md) guides agents through workspace selection, baseline updates, patch previews and delivery. Install the CLI separately, then copy the entire [skills/svnwt](skills/svnwt) directory to your agent's skills directory. For a project-local Codex installation, use `.agents/skills/svnwt/` in the target project. Keep the bundled references alongside `SKILL.md`.

Example request: `Use $svnwt to preview only the src/login changes from feature-a into SVN. Report missing files and stop before applying.`

See the [skill evaluations](evals/README.md) to try the workflows in disposable local repositories.

## License

Licensed under the [MIT License](LICENSE).
