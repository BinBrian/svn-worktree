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
- The CLI requires Python 3.8+, Git, and SVN (no `svnadmin` runtime requirement). If the launcher is unavailable, try `python -m svnwt` in the project's configured environment. A missing command, failed status, or incomplete initialization never authorizes running `init`, deleting `.svnwt/`, or proposing metadata cleanup; stop, preserve `.svnwt/`, and report the error.
- Check both the exit code and stdout JSON (`diff` emits raw patch bytes instead of JSON; keep stderr separate for progress, native tool output, and diagnostics):
  - `0` means clean application, a clean SVN preview (`applied`), or a Git plan (`planned`). Always check `dry_run` before claiming a write.
  - `130` means interrupted. Read any JSON groups, report confirmed outcomes separately from unconfirmed and unrun groups, and avoid automatic retries.
  - `3`: A transfer into a Git worktree encountered native Git `UU`/`AA`/`modify_delete` conflicts (`status: "conflicted"`). Read stdout JSON (`conflicts`, `groups`) and report the conflicts without resolving or resetting them unless authorized.
  - `1`: rejected before applying (`status: "rejected"`), or incomplete transfer (`status: "incomplete"`, including `svn patch` rejected hunks `.svnpatch.rej`, skipped paths, partial multi-External runs, or unconfirmed post-apply state). Read stdout JSON and stderr before reporting.
  - `2`: CLI argument syntax error.
- In status JSON, `svn` lists dirty paths. The native workspace is always named `svn` in CLI commands, even if its folder is `server`. Resolve `worktrees[NAME].path` against the project root. Inspect its `status` and `base` alongside the project `baseline`. A lagging `base` alone means the worktree is behind `baseline`, not that it has local commits; an empty Git status can still hide committed differences from `base`.
- If the request and context leave the workspace or transfer direction unclear, list the candidates and ask before writing.

## Choose the requested operation

| Intent | Action |
| --- | --- |
| Attach an existing SVN working copy | From the intended project root run `svnwt init server` for an existing `server/` working copy root. Optionally set `--worktrees tasks` on first init. The two paths must be separate and inside the project. Verify the returned paths, URL, UUID and baseline. |
| Start isolated work | `svnwt create feature-a` starts from the current local baseline (add `--sync` only when the request includes syncing remote changes first). To fork selected local SVN edits directly into a new worktree, run `svnwt create feature-a [--sync] --from-svn [--path REL...]`; it validates non-empty matching changes and local `BASE == baseline` before creating the worktree. Read the same transfer JSON as for `merge`. On `incomplete`, check for a created worktree and staged files before retrying. Use a fresh name matching `[A-Za-z0-9][A-Za-z0-9_-]*` except `svn` and `main`. Check status for the actual path before editing. |
| Refresh the internal baseline only | `svnwt sync` fetches the bound remote into `.svnwt/repo`. It leaves the native working copy and worktrees alone. |
| Update a worktree | `svnwt update feature-a` merges the local baseline into a clean worktree (locally ignored cache files do not block it). Add `--sync` only when the request includes fetching the latest remote changes. If conflicts occur, preserve `MERGE_HEAD` and report; use `svnwt update feature-a --continue` or `--abort` only when explicitly asked. |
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
- Optional preview with `--dry-run`: leaves all workspaces, Git index, and `.svnwt/repo/.git/objects` untouched. For `svn`, it runs native `svn patch --dry-run`; for a worktree, it runs full preflight checks (clean & baseline-aligned target worktree, SVN source identity/External topology, and local `BASE == R` match on affected paths) and returns a read-only execution plan (`status: "planned"`). Inspect `svnwt diff` when patch content needs review. **Stop here for preview requests.** An empty `files` list means nothing would be applied.
- SVN previews with rejected hunks, skipped paths, execution errors or missing confirmation return `incomplete` and exit `1`. Check `groups` even after cleanup failures. A Git plan cannot predict conflicts.
- For non-ASCII SVN paths on Linux or macOS, check that the caller uses a UTF-8 locale. Windows SVN paths and arguments must be ASCII.
- Use the source spelling for `--path`. Both directions follow the source workspace's case rules. Report only newly confirmed paths from `reject_files`. If `reason` reports an unexpected deletion, show the affected paths, check unrun groups and stop before retrying.
- For authorized delivery, run `merge` without `--dry-run`:
  - **Worktree into `svn` (`svnwt merge <worktree> svn`)**: requires the source worktree to be aligned with the current local baseline (`W == R`), prepares all owning SVN WC / directory External patches upfront, then runs native `svn patch` per group. Existing uncommitted edits in `svn` are allowed; do not ask the user to revert or empty `svn` before merging. External URL/UUID/topology mismatches, switched subdirectories, scheduled-deleted/replaced ancestor directories or target files (`D`/`R`), SVN file properties, binary/non-UTF-8 files, deletions targeting modified versioned files, and deletions that would empty and delete an SVN directory are rejected before writing. If `svn patch` rejects hunks or skips paths, `svnwt` exits `1` (`status: "incomplete"`), preserves applied changes and `.svnpatch.rej` files (which default `svn status` hides), and reports `rejected`, `reject_files`, and `skipped` (plus the `svnwt diff` command for skipped paths).
  - **`svn` into a worktree (`svnwt merge svn <worktree>`)**: requires the target worktree to be clean (no uncommitted/untracked changes, active Git ops, unresolved conflicts, or hidden index flags) and aligned with the current local baseline (`W == R`); verifies affected SVN paths' URL/UUID/External topology and `BASE == R` byte parity (unrelated mixed-revision SVN files do not block transfer), plus target obstructions, case collisions, ignored-file conflicts, and target UTF-8 text; then builds a temporary commit on top of `R` using a disposable index (leaving `.svnwt/repo` working tree untouched) and runs native `git cherry-pick --no-commit` with file and directory rename detection disabled. A target rename may produce a modify/delete conflict at the original path. Unexpected staged or unmerged paths produce `incomplete`. Pre-apply guards return `status: "rejected"`. Isolated native Git conflicts (`UU`/`AA`/`modify_delete`) return `status: "conflicted"` (exit `3`); execution errors from temporary commit construction onward return `status: "incomplete"` (exit `1`). Because the target worktree was clean beforehand, the operator can resolve conflicts and commit or undo cleanly with `git reset --merge`.
- Verify `dry_run: false`, `status`, `files`, `conflicts`, `rejected`, `reject_files`, `skipped`, `groups`, and destination status. If conflicts (`exit 3`), patch rejections (`.svnpatch.rej`), or skipped paths occur, report them accurately and stop. Never edit/delete `.svnpatch.rej`, resolve conflicts, revert, abort, commit, or push unless explicitly requested.

## When a command returns non-zero

Whenever any `svnwt` command returns a non-zero exit code—including exit code `3` (Git native conflicts), exit code `1` (`rejected` or `incomplete` with `.svnpatch.rej` / skipped paths), incomplete initialization, invalid state, diverged history, baseline merge conflicts, External identity mismatches, lock timeouts, or interrupted writes—read [troubleshooting](references/troubleshooting.md) before running extra probes or recommending recovery. Distinguish clearly between `applied`, `conflicted` (`exit 3`), `rejected`, and `incomplete`. Preserve the current state and inspect what changed before considering any retry.
