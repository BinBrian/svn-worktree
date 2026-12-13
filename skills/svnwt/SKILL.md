---
name: svnwt
description: >-
  Use the svnwt CLI to attach an existing SVN working copy, manage isolated
  development worktrees, sync baselines, exchange text changes, or troubleshoot
  a project managed under .svnwt/. Applies to workspace operations in these
  projects even when the user names only a task or the native checkout.
  Exclude standalone Git or SVN tasks and development of the svnwt tool itself.
license: MIT
---

# Operate svnwt workspaces

Use the user's language. Match the requested scope: inspection, preview, editing, delivery, and committing are separate actions. Keep each parallel task in its assigned workspace. Never edit, move, or delete `.svnwt/` or run native write commands inside it. It holds the baseline and shared Git history.

## Locate the project and select a workspace

- Use `svnwt status` in a managed project. It searches upward. From elsewhere use `svnwt -C "PROJECT_ROOT" status` with the directory containing `.svnwt/`. Put global options before the command. Respect the nearest project boundary even when broken.
- The CLI requires Python 3.8+, Git and SVN. If the launcher is unavailable, try `python -m svnwt` in the project's configured environment. A missing command or failed status does not authorize initialization.
- Check the exit code. Read JSON from stdout for successful operations except `diff`, which emits raw patch bytes. Keep stderr separate for progress and errors.
- In status JSON, `svn` lists dirty paths. The native workspace is always named `svn` in CLI commands, even if its folder is `server`. Resolve `worktrees[NAME].path` against the project root. Inspect its `status` and `base` alongside the project `baseline`. An empty Git status can still hide committed differences from the baseline.
- If the request and context leave the workspace or transfer direction unclear, list the candidates and ask before writing.

## Choose the requested operation

| Intent | Action |
| --- | --- |
| Attach an existing SVN working copy | From the intended project root run `svnwt init server` for an existing `server/` working copy root. Optionally set `--worktrees tasks` on first init. The two paths must be separate and inside the project. Verify the returned paths, URL, UUID and baseline. |
| Start isolated work | `svnwt create feature-a` starts from the current local baseline. Use a fresh name matching `[A-Za-z0-9][A-Za-z0-9_-]*` except `svn` and `main`. Check status for the actual path before editing. |
| Refresh the internal baseline only | `svnwt sync` fetches the bound remote. It leaves the native working copy and worktrees alone. |
| Update a worktree | `svnwt update feature-a` merges the local baseline into a clean worktree. Add `--sync` only when the request includes fetching the latest remote changes. Verify the resulting base with status. |
| Remove a named worktree | Use `svnwt remove feature-a` from outside the target. The branch survives. Respect refusals and never force cleanup. |
| Check integrity | `svnwt doctor` takes the project lock and runs full checks, including Git object verification. |

## Review and transfer changes

For inspection or preview, leave the index and user files untouched. Use `svnwt diff SOURCE` for the cumulative text patch. A worktree contributes committed, staged and unstaged changes from its effective base. SVN contributes local versioned changes, including scheduled additions and deletions.

Untracked files are omitted. Compare the requested scope with status and the patch. For authorized development, stage only intended new files with `git add -- path/to/file` inside the source worktree. If staging is outside scope, report omissions. Never include unrelated staged changes in a requested commit.

Example of a **preview** from a worktree to SVN:

```sh
svnwt diff feature-a --path src/login
svnwt merge feature-a svn --path src/login --dry-run
```

- Use `merge SOURCE TARGET` for all directions, including `merge svn feature-a` and `merge feature-a feature-b`. Each `--path` is relative to the source workspace's code tree, independent of the current directory. For `tasks/feature-a/src/login`, pass `src/login`. Repeat the flag for multiple paths. Use `--base COMMIT` only for a worktree source with an established comparison point.
- Preflight with `--dry-run` before applying. Check `dry_run: true` and compare `files` and patch content against the request. **Stop here for preview requests.** Report unexpected or missing changes. An empty list means nothing would be applied.
- For authorized delivery, rerun the same merge without `--dry-run` only after a successful, in-scope preview. SVN targets require clean versioned state. Unrelated untracked paths alone need not block delivery. Verify `dry_run: false`, the actual file list and destination status.
- A transfer writes content, preserving independent histories. Worktree targets retain their Git index. SVN targets register additions and deletions. Report the actual outcome. Commit, push, revert or discard changes only when explicitly requested.

For rejected changes, conflicts, missing history, lock timeouts or interrupted writes, consult [troubleshooting](references/troubleshooting.md). Preserve the current state and inspect what changed before considering a retry.
