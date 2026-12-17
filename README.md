# svn-worktree

English | [简体中文](README.zh-CN.md)

[![CI](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml/badge.svg)](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A local Git Worktree extension for SVN working copies, exposed via the `svnwt` CLI.

Keep your native SVN working copy as an autonomous workspace for everyday edits, review and commits, isolate parallel tasks and AI coding agents in local Git worktrees, and transfer UTF-8 text deltas across the SVN/Git boundary using native `svn patch` (`worktree -> svn`) and native `git cherry-pick --no-commit` (`svn -> worktree`).

![svn-worktree architecture](docs/architecture.svg)

## Background

- Working on features, bug fixes, and local experiments in a single SVN working copy causes constant interference between parallel tasks.
- Teams collaborating on a single SVN development branch prefer not to maintain extra remote SVN branches or juggle multiple deployment directories.
- `svn-worktree` keeps your existing SVN workflow intact while adding isolated local Git worktrees—so you can commit and roll back freely in Git, then deliver net changes back into the native SVN working copy via native tools.

## Quick Start

Requires Python 3.8+, Git CLI, and SVN CLI (zero third-party Python runtime dependencies; no `svnadmin` runtime requirement).

Use a UTF-8 locale for non-ASCII SVN paths on Linux and macOS. On Windows, keep SVN paths and arguments ASCII.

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

# 4. Preview (optional) and deliver the net diff into the native SVN working copy via native `svn patch`
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn

# 5. Review in SVN (handle any `.svnpatch.rej` files if hunks were rejected) and commit natively
cd my-project
svn status && svn diff
svn commit -m "feat: implement feature-a"
```

**CLI contract** — Every `svnwt merge` requires the participating worktree to be aligned with the current local baseline (`svnwt update <name>` first); `--base` is supported only on read-only `svnwt diff`. An SVN preview with rejected hunks, skipped paths or unconfirmed results returns `incomplete` and exits **1**. Check `dry_run`, `status` and `groups` before continuing. An SVN preview can say `applied` without writing. A Git preview returns `planned` after read-only checks and cannot predict conflicts.

When transferring from SVN (`svnwt merge svn <worktree>` or `svnwt create <name> --from-svn`), the target worktree must be clean and `svnwt` verifies that the affected SVN paths match the current baseline's URL, repository UUID, External layout, and `BASE` content (unrelated mixed-revision files in SVN do not block transfer). Git conflicts alone (`UU`/`AA`/`modify_delete`) exit 3. A concurrent execution failure produces `incomplete` and exits 1 while retaining known conflicts. After Ctrl+C (exit 130), inspect the available group results and the target before retrying.

SVN transfers keep the selected paths even when the target branch has renamed a file or directory. An edit to a renamed file can produce a modify/delete conflict at its original path. Check `status`, `files` and `groups` for both `merge` and `create --from-svn`. After an `incomplete` result, inspect the worktree and staged changes before retrying. The new worktree may already exist.

Both directions match `--path` using the source workspace's case rules and keep the original spelling. Before writing to SVN, `svnwt` rejects local property edits on affected files, unresolved property conflicts on those files or their ancestors, and unverified deletions. If actual deletions differ from the plan, inspect `reason` and `groups` before retrying. Only newly confirmed reject files appear in `reject_files`.

Additional lifecycle commands:

- `svnwt create <name> [--sync] [--from-svn [--path <rel>...]]` — create a worktree at the current baseline (optionally syncing first), or fork selected local SVN edits directly into a new worktree so you can revert those paths in native SVN.
- `svnwt ignore list | add <pattern>... | remove <pattern>...` — explicitly manage shared local Git exclude rules across worktrees without creating `.gitignore` files.
- `svnwt update <name> --continue | --abort` — complete or abort an active baseline merge cleanly (operates directly on native Git `MERGE_HEAD` when it targets a valid newer baseline commit; refuses non-baseline branches, and never modifies `MERGE_MSG`).
- `svnwt merge svn <worktree>` — transfer UTF-8 text deltas from the native SVN working copy into a clean, baseline-aligned Git worktree via native `git cherry-pick --no-commit` (exit code `3` when Git registers native `UU`/`AA`/`modify_delete` conflicts). `svnwt merge` only crosses the SVN/Git boundary (`<worktree> -> svn` and `svn -> <worktree>`); because all worktrees share `.svnwt/repo` and their local `svnwt/<name>` branches, use native Git (e.g. `git merge svnwt/<source>`, `git cherry-pick`) between worktrees, or export uncommitted/path-scoped net deltas with `svnwt diff <source>`.

> **State schema note**: Current `.svnwt/state.json` uses schema `4` (no automatic legacy schema compatibility). If you encounter a schema mismatch on an existing project, preserve `.svnwt/` and its Git history and use a matching `svnwt` version or a verified migration instead of deleting `.svnwt/`.

Run `svnwt --help` for all commands, or see [docs/architecture.md](docs/architecture.md) for architecture and subsystem details.

## Coding agents

The [svnwt skill](skills/svnwt/SKILL.md) guides agents through workspace selection, baseline updates, patch previews and delivery. Install the CLI separately, then copy the entire [skills/svnwt](skills/svnwt) directory to your agent's skills directory. For a project-local Codex installation, use `.agents/skills/svnwt/` in the target project. Keep the bundled references alongside `SKILL.md`.

Example request: `Use $svnwt to preview only the src/login changes from feature-a into SVN. Report missing files and stop before applying.`

See the [skill evaluations](evals/README.md) to try the workflows in disposable local repositories.

## License

Licensed under the [MIT License](LICENSE).
