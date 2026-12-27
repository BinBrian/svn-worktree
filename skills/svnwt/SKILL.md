---
name: svnwt
description: >-
  Operate svnwt workspaces only when .svnwt/ exists in the current or a parent
  directory, or when the user explicitly asks to initialize or use svnwt.
  Inside a .svnwt/-managed project, applies to attaching, creating, syncing,
  updating, removing, ignoring, diffing, merging, and troubleshooting
  workspaces even when the user names only a task or the native checkout. Skip
  standalone repositories without .svnwt/ and edits to the tool's own source
  code.
license: MIT
---

# Operate svnwt workspaces

Use the user's language. Match the requested scope: inspection, preview, editing, delivery, conflict/reject handling, cleanup, and committing are separate actions. Keep each parallel task in its assigned workspace. Never edit, move, or delete `.svnwt/` or run native write commands inside it. It holds the baseline, shared Git history, and managed local excludes.

## Locate the project and select a workspace

- Use `svnwt status` first in a managed project (the project root containing `.svnwt/` is not itself a Git or SVN checkout). It searches upward. From elsewhere use `svnwt -C "PROJECT_ROOT" status` with the directory containing `.svnwt/`. Put global options before the command. Respect the nearest project boundary even when broken.
- The CLI requires Python 3.8+, Git, and SVN (`svnadmin` is required only when running `svnwt merge <worktree> svn`). If the launcher is unavailable, try `python -m svnwt` in the project's configured environment. A missing command, failed status, or incomplete initialization never authorizes running `init`, deleting `.svnwt/`, or proposing metadata cleanup; stop, preserve `.svnwt/`, and report the error.
- Check both the exit code and stdout JSON (`diff` emits raw patch bytes instead of JSON; keep stderr separate for progress, native tool output, and diagnostics):
  - `0` means clean application, a clean SVN preview (`applied`), or a Git plan (`planned`). Always check `dry_run` before claiming a write.
  - `130` means interrupted. Read any JSON groups, report confirmed outcomes separately from unconfirmed and unrun groups, and avoid automatic retries.
  - `3`: Native conflicts (`status: "conflicted"`): either a `worktree -> svn` merge (or `--dry-run` preview) with native SVN `C` conflicts, or an `svn -> worktree` transfer with native Git `UU`/`AA`/`modify_delete` conflicts. Check `dry_run` before claiming a write; read stdout JSON (`conflicts`, `groups`) and report the conflicts without resolving, reverting, or resetting them unless authorized.
  - `1`: rejected before applying (`status: "rejected"`, including structural conflict `warnings` when `--force` was not authorized), or incomplete transfer (`status: "incomplete"`, including execution errors, unconfirmed post-apply state, unexpected deletions/conflicts, partial multi-External runs, or cleanup/unlock failures). Read stdout JSON and stderr before reporting.
  - `2`: CLI argument syntax error.
- In `svnwt status`, `svn` lists dirty paths. The native workspace is always named `svn`, even if its folder is `server`. Resolve `worktrees[NAME].path` against the root. `branch` is the creation branch. Use `current_branch` for the live branch (null for detached HEAD). Compare effective `base` with project `baseline`. Treat a null `base` as unknown and report `base_error`. `recorded_base` can lag after a native Git merge. An empty short `status` can still hide committed differences.
- If the request and context leave the workspace or transfer direction unclear, list the candidates and ask before writing.

## Choose the requested operation

| Intent | Action |
| --- | --- |
| Attach an existing SVN working copy | From the intended project root run `svnwt init server` for an existing `server/` working copy root. Optionally set `--worktrees tasks` on first init. The two paths must be separate and inside the project. Verify the returned paths, URL, UUID and baseline. |
| Start isolated work | `svnwt create feature-a` starts from the current local baseline (add `--sync` only when the request includes syncing remote changes first). To fork selected local SVN edits directly into a new worktree, run `svnwt create feature-a [--sync] --from-svn [--path REL...]`; it validates non-empty matching changes and local `BASE == baseline` before creating the worktree. Read the same transfer JSON as for `merge`. On `incomplete`, check for a created worktree and staged files before retrying. Use a fresh name matching `[A-Za-z0-9][A-Za-z0-9_-]*` except `svn` and `main`. Check status for the actual path before editing. |
| Refresh the internal baseline only | `svnwt sync` checks the bound remote and updates the internal checkout and Externals. If only the main or floating External revision advances, the same tree and source identity keep their commit and original manifest. User workspaces stay untouched. |
| Update a worktree | `svnwt update feature-a` merges the local baseline. Add `--sync` only for a requested remote refresh. Hidden index flags block the update before either step. Ignored files block it only on collision. Merge commits and `--continue` honor operator identity, hooks and signing. Inspect Git errors and status. Only use `--continue` or `--abort` for a baseline merge when requested. |
| Manage shared local ignore rules | Use `svnwt ignore list`, `svnwt ignore add PATTERN...`, and `svnwt ignore remove PATTERN...` instead of editing `.svnwt/repo/.git/info/exclude` or creating `.gitignore` files that pollute SVN. Ignore rules control visibility only and never authorize deleting files. |
| Remove a named worktree | Use `svnwt remove feature-a` from outside the target. The branch survives. Refuses modified, untracked, ignored files, locked worktrees, or nested `.git`/`.svn`/`.svnwt` directories. Respect refusals and never force cleanup. |
| Check integrity | `svnwt doctor` takes `project.lock` and runs full repository, manifest, worktree, exclude, and SVN identity checks. |

## Review and transfer changes

`svnwt` separates **delta transfer** from **conflict resolution**: `worktree -> svn` allows uncommitted edits and mixed revisions in native `svn`, while `svnwt merge` requires participating worktrees to be aligned with the current local baseline (`W == R`), and `svn -> worktree` requires a clean target worktree plus local `BASE == R` verification on affected SVN paths.

For inspection or preview, leave the index and user files untouched. Use `svnwt diff SOURCE` (for example `svnwt diff feature-a` or `svnwt diff svn`) for the cumulative text patch. A worktree contributes committed, staged and unstaged changes from its effective base. SVN contributes local versioned changes, including scheduled additions and deletions.

Untracked files are omitted. Compare the requested scope with status and the patch. For authorized development, stage only intended new files with `git add -- path/to/file` inside the source worktree. If staging is outside scope, report omissions. Never include unrelated staged changes in a requested commit.

Example of a **preview** from a worktree to SVN:

```sh
svnwt diff feature-a --path src/login
svnwt merge feature-a svn --path src/login --dry-run
```

- `svnwt merge` only crosses the SVN/Git boundary (`svnwt merge <worktree> svn` and `svnwt merge svn <worktree>`) and requires the participating worktree to be aligned with the current local baseline (`svnwt update <name>` first). Direct `worktree -> worktree` merge (`svnwt merge <wt-a> <wt-b>`) is unsupported and explicitly rejected (`status: "rejected"`, exit `1`); because all worktrees share `.svnwt/repo` and their local `svnwt/<name>` branches, use native Git inside the target worktree (e.g. `git merge svnwt/<source>`, `git cherry-pick`), or export uncommitted/path-scoped net deltas with `svnwt diff <source>`. Each `--path` is relative to the source workspace's code tree, independent of the current directory. For `tasks/feature-a/src/login`, pass `src/login`. Repeat the flag for multiple paths. `--base COMMIT` is supported only on read-only `svnwt diff` for a worktree source with an established comparison point.
- Optional preview with `--dry-run`: leaves all workspaces, Git index, and `.svnwt/repo/.git/objects` untouched. For `svn`, it runs preflight checks and native Foreign-Repository `svn merge --dry-run` on merge-ready paths and previews edits to kept local files in a disposable SVN working copy. It predicts new directories, authorized additions and file-level actions from the plan. For a worktree, it runs full preflight checks (clean & baseline-aligned target worktree, SVN source identity/External topology, and local `BASE == R` match on affected paths) and returns a read-only execution plan (`status: "planned"`). Inspect `svnwt diff` when patch content needs review. **Stop here for preview requests.** An empty `files` list means nothing would be applied.
- SVN previews exit `0` (`applied`) when clean, `3` (`conflicted`) when native SVN conflicts are predicted (never tell the user to run `svn resolve` on a preview), `1` (`rejected`) when preflight checks or structural `warnings` block delivery without `--force`, or `1` (`incomplete`) on execution/cleanup errors. Check `dry_run` and `groups`. A Git plan cannot predict conflicts.
- For non-ASCII SVN paths on Linux or macOS, check that the caller uses a UTF-8 locale. Windows SVN paths and arguments must be ASCII.
- Match `--path` to the source spelling and case rules. Only pass `--force` with explicit authorization for the selected file actions in `warnings`. For unexpected changes or conflicts, report affected paths and unrun groups and stop before retrying.
- For authorized delivery, run `merge` without `--dry-run`:
  - **Worktree into `svn`** requires local `svnadmin` and a worktree aligned with the latest local baseline. Existing SVN edits are allowed. All groups are checked before writing. Native Foreign-Repository `svn merge` uses disposable repositories and leaves no `svn:mergeinfo`. Only necessary parents are added. An existing ordinary `?` file needs `--force` even for identical or empty content. After authorization, differing non-empty additions can give native `C` conflicts (`add_add`, exit 3). A file in the way of a directory, a directory at a file target, a deleted or missing versioned parent, an ignored target or parent, and an existing file with unknown status under a `?` directory block the whole transfer even with `--force`. Never recommend force for these cases.
  - **`svn` into a worktree (`svnwt merge svn <worktree>`)**: requires the target worktree to be clean (no uncommitted/untracked changes, active Git ops, unresolved conflicts, or hidden index flags) and aligned with the current local baseline (`W == R`); verifies affected SVN paths' URL/UUID/External topology and `BASE == R` byte parity (unrelated mixed-revision SVN files do not block transfer), plus target obstructions, case collisions, ignored-file conflicts, and target UTF-8 text; then builds a temporary commit on top of `R` using a disposable index (leaving `.svnwt/repo` working tree untouched) and runs native `git cherry-pick --no-commit` with file and directory rename detection disabled. `--force` is unsupported in this direction. A target rename may produce a modify/delete conflict at the original path. Unexpected staged or unmerged paths produce `incomplete`. Pre-apply guards return `status: "rejected"`. Isolated native Git conflicts (`UU`/`AA`/`modify_delete`) return `status: "conflicted"` (exit `3`); execution errors from temporary commit construction onward return `status: "incomplete"` (exit `1`). Because the target worktree was clean beforehand, the operator can resolve conflicts and commit or undo cleanly with `git reset --merge`.
- Scheduling deletion of a missing regular file, clearing a non-empty file, or deleting a locally added or modified file requires explicit authorization, even when deleted bytes match the preimage. Already deleted files without kept content need no action. Unknown node types and non-text content block delivery. Git success can leave no new staged changes. Report the actual result and inspect the target.
- If restoration of a kept file fails, report the recovery path from `reason` and preserve the sibling `.svnwt-keep-*.bak`. A failed status query can leave native conflicts unverified. Report those paths with the error.
- Verify `dry_run: false`, `force`, `status`, `files`, `conflicts`, `forced`, `warnings`, `groups`, and destination status. If native conflicts (`exit 3`), structural rejections (`warnings`), or incomplete results occur, report them accurately and stop. Never pass `--force`, resolve conflicts (`svn resolve`), revert, abort, commit, or push unless explicitly requested.

For both `merge` and `create --from-svn`, `files` records selected changes after extraction, even on a later rejection. Use `status` and `groups` to identify applied changes. If a worktree disappears during `diff`, check `svnwt status` before retrying. An unsuccessful export with no output does not establish that the worktree was clean.

## When a command returns non-zero

Whenever any `svnwt` command returns a non-zero exit code—including exit code `3` (SVN or Git native conflicts), exit code `1` (`rejected` with structural `warnings` or `incomplete`), incomplete initialization, invalid state, diverged history, baseline merge conflicts, External identity mismatches, lock timeouts, or interrupted writes—read [troubleshooting](references/troubleshooting.md) before running extra probes or recommending recovery. Distinguish clearly between `applied`, `conflicted` (`exit 3`), `rejected`, and `incomplete`. Preserve the current state and inspect what changed before considering any retry.
