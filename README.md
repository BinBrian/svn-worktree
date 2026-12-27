# svn-worktree

English | [简体中文](README.zh-CN.md)

[![CI](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml/badge.svg)](https://github.com/BinBrian/svn-worktree/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

`svnwt` is a lightweight CLI that turns official SVN snapshots into local Git worktrees and transfers selected changes with native Git and SVN.

Keep your native SVN working copy as an autonomous workspace for everyday edits, review and commits, isolate parallel tasks and AI coding agents in local Git worktrees, and transfer UTF-8 text deltas across the SVN/Git boundary using native Foreign-Repository `svn merge` (`worktree -> svn`) and native `git cherry-pick --no-commit` (`svn -> worktree`).

![svn-worktree architecture](docs/architecture.svg)

## Background

- Working on features, bug fixes, and local experiments in a single SVN working copy causes constant interference between parallel tasks.
- Teams collaborating on a single SVN development branch prefer not to maintain extra remote SVN branches or juggle multiple deployment directories.
- `svn-worktree` keeps your existing SVN workflow intact while adding isolated local Git worktrees—so you can commit and roll back freely in Git, then deliver net changes back into the native SVN working copy via native tools.

## Quick Start

Requires Python 3.8+, Git CLI, and SVN CLI (zero third-party Python runtime dependencies; `svnadmin` is required only when running `svnwt merge <worktree> svn`).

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

# 4. Preview (optional) and deliver the net diff into the native SVN working copy via native Foreign-Repository `svn merge`
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn

# 5. Review in SVN (resolve any native SVN `C` conflicts with `svn resolve` / TortoiseSVN) and commit natively
cd my-project
svn status && svn diff
svn commit -m "feat: implement feature-a"
```

**Transfer scope**

Every `svnwt merge` requires the worktree to include the latest local baseline. Run `svnwt update <name>` if it is behind. Only `svnwt diff` accepts `--base`. A Git preview returns `planned` (exit **0**) after read-only checks. An SVN preview returns `applied` (**0**) or `conflicted` (**3**) without writing to the target. Formal delivery uses native three-way merging, preserves SVN text conflicts (`C`, exit **3**) and leaves no `svn:mergeinfo`.

- A new file can bring in its necessary parent directories. Unrelated siblings stay unversioned.
- An existing unversioned file (`?`) requires `--force` even for identical or empty content. Review the whole batch of `warnings` before retrying. A different non-empty addition can still conflict after the file is registered.
- `--force` applies only to the selected files. An ignored target or parent (`I`), an existing file of unknown status under a `?` directory, a blocking file, a directory at a file target or a deleted/missing versioned parent blocks the entire batch. Resolve those paths with SVN before retrying. The flag is never passed to `svn merge`.

**SVN deletion and recovery**

- Scheduling deletion of a missing file (`!`), clearing a non-empty file through an edit, or adding an empty file over a non-empty one requires `--force`. Deleting a locally added or modified file requires `--force` even if its bytes match the incoming preimage (`delete_vs_edit`). A file already scheduled for deletion without local content needs no further action. Edits still use native three-way merging.
- The target must be a regular file with a verified node type and UTF-8 text. A missing directory cannot be scheduled for deletion as a file.
- Kept edits are previewed in a disposable SVN working copy. Before reverting a `--keep-local` file, the tool saves a verified sibling backup. If restoration fails or is interrupted, inspect `reason` and preserve the `.svnwt-keep-*.bak` file. Check the working copy before retrying. Native conflict paths remain in the result if a subsequent status query fails.

When transferring from SVN (`svnwt merge svn <worktree>` or `svnwt create <name> --from-svn`), the target worktree must be clean and `svnwt` verifies that the affected SVN paths match the current baseline's URL, repository UUID, External layout, and `BASE` content (unrelated mixed-revision files in SVN do not block transfer). Isolated native conflicts in either direction exit **3** (`status: "conflicted"`). A concurrent execution failure produces `incomplete` and exits **1** while retaining known conflicts and completed `forced` actions. After Ctrl+C (exit **130**), inspect the available group results and the target before retrying.

If Ctrl+C interrupts the final progress message after a write, `merge` and `create --from-svn` report `incomplete` even when every group is already `applied`. Check `files` and `groups` before repeating any work.

SVN transfers keep the selected paths even when the target branch has renamed a file or directory. An edit to a renamed file can produce a modify/delete conflict at its original path. After an `incomplete` result, inspect the worktree and staged changes before retrying. The new worktree may already exist.

Both directions match `--path` using the source workspace's case rules and preserve its spelling. SVN preflight checks affected properties (including `BASE` properties for `D`/`!`), unresolved conflicts, sparse paths, replacements, links, case aliases and External boundaries. Added files and directories are checked for unexpected properties. On `incomplete`, inspect `reason` and `groups` before retrying.

### Baselines and worktrees

- `svnwt sync` checks the frozen remote SVN source and updates the private checkout, including Externals. A revision advance alone on the main tree or a floating External reuses the original Git commit and manifest when the tree, source identities, layout, definitions and pins match.
- `svnwt status` reports the derived `path` and original `branch`, Git's `current_branch` (`null` for detached HEAD), `recorded_base`, effective `base` and short Git `status`. If the base cannot be verified, `base` is `null` and `base_error` explains why. Other worktrees remain visible.
- `svnwt update <name> [--sync]` refuses any `assume-unchanged` or `skip-worktree` flag before syncing or merging. Fast-forward updates add no commit. Automatic merge commits and `--continue` use your Git identity, hooks and signing settings. Inspect `git status` after a hook or signing failure. The recorded base stays unchanged.
- `svnwt create <name> [--sync] [--from-svn [--path <rel>...]]` creates a worktree at the local baseline and can import selected SVN edits. Review the result before reverting anything in SVN.
- `svnwt ignore list | add <pattern>... | remove <pattern>...` — explicitly manage shared local Git exclude rules across worktrees without creating `.gitignore` files.
- `svnwt update <name> --continue | --abort` — complete or abort an active baseline merge cleanly (operates directly on native Git `MERGE_HEAD` when it targets a valid newer baseline commit; refuses non-baseline branches, and never modifies `MERGE_MSG`).
- `svnwt merge svn <worktree>` — transfer UTF-8 text deltas from the native SVN working copy into a clean, baseline-aligned Git worktree via native `git cherry-pick --no-commit` (exit code `3` when Git registers native `UU`/`AA`/`modify_delete` conflicts). `svnwt merge` only crosses the SVN/Git boundary (`<worktree> -> svn` and `svn -> <worktree>`); because all worktrees share `.svnwt/repo` and their local `svnwt/<name>` branches, use native Git (e.g. `git merge svnwt/<source>`, `git cherry-pick`) between worktrees, or export uncommitted/path-scoped net deltas with `svnwt diff <source>`.
- If a worktree disappears during `svnwt diff`, the command can exit with code `1` and no patch. Check `svnwt status` before retrying.
- For `merge` and `create --from-svn`, `files` lists the selected changes once extraction completes, including when a later check rejects the operation. Inspect `status` and `groups` to learn what was applied.

> **State format change** — Schema `5` stores only `base` per registered worktree. Older projects are rejected without migration or reinitialization. Preserve `.svnwt/` and its Git history and use a matching version of `svnwt`.

Run `svnwt --help` for all commands, or see [docs/architecture.md](docs/architecture.md) for architecture and subsystem details.

## Coding agents

The [svnwt skill](skills/svnwt/SKILL.md) guides agents through workspace selection, baseline updates, patch previews and delivery. Install the CLI separately, then copy the entire [skills/svnwt](skills/svnwt) directory to your agent's skills directory. For a project-local Codex installation, use `.agents/skills/svnwt/` in the target project. Keep the bundled references alongside `SKILL.md`.

Example request: `Use $svnwt to preview only the src/login changes from feature-a into SVN. Report missing files and stop before applying.`

The [Harbor evaluations](evals/README.md) compare agents across 18 tasks in disposable SVN/Git repositories. Each task checks the final workspace and recorded repository guard events. Agents can use the installed skill at their discretion.

## License

Licensed under the [MIT License](LICENSE).
