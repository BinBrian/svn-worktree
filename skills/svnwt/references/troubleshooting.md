# svnwt troubleshooting

Use the failure message and the last completed phase to choose the next check. Report the workspace, command, affected paths and any unresolved decision. Keep credentials and private URLs out of logs shared with others.

## Project discovery and identity

- **Project not found** — Check the intended root and `-C` argument. For a requested first setup, verify the native root with `svn info` and run `init` from its intended parent. A versioned subdirectory cannot be attached.
- **Incomplete initialization, invalid state or missing manifest** — Preserve the entire `.svnwt/` tree, including any partial repo. Report the error and the paths found. There is no automatic repair command: do not skip to an ancestor, edit state, delete metadata, run `doctor` or `init` to recover, or proactively suggest cleaning up `.svnwt/`.
- **URL or UUID differs** — The URL and UUID captured at initialization stay fixed. Inspect the native checkout with `svn info`. After a root `svn switch`, `diff svn` and `merge svn NAME` can still extract local edits. `sync` uses the frozen remote. Delivery into a mismatched checkout and `doctor` fail. Do not switch branches or rebind the project as a workaround.
- **Authentication failure** — SVN runs non-interactively with its existing client configuration. Use `SVNWT_SVN_CONFIG_DIR` only for a known alternate configuration.

## Rejected changes

- **Uncommitted SVN changes** — Inspect `svnwt diff svn` and `svn status` in the bound working copy. Report the existing versioned changes and leave them intact. Even a disjoint delivery must wait. In `svn status`, `X` marks a clean `svn:externals` directory, not uncommitted changes.
- **Target collision or removal refused** — Inspect the target with `git --no-optional-locks status --short --ignored`, `git diff --cached`, and, for hidden index flags, `git ls-files -v`. Preserve staged, ignored and untracked files, detached commits and active Git operations. Avoid automatic stash, cleanup and index flag changes.
- **Diverged history or multiple merge bases** — Inspect the worktree graph with `git log --graph --oneline --decorate --all` inside the worktree so `main` and the recorded base remain visible even on orphan commits. Status may show the recorded fallback base. If the intended base is unclear, ask for the comparison commit. `--base` applies to `diff` and `merge` from a worktree only.
- **Unsupported patch** — Report the affected paths. Do not silently omit them, force a transfer or write directly to the other workspace. Exchange supports ordinary UTF-8 text, including empty files. Binary changes, SVN properties or copy/move metadata, links, submodules, mode changes, empty directories, SVN directory deletions and file/directory swaps are outside scope. Directory externals appear as ordinary folders in Git. File externals are unsupported. SVN arguments on Windows must be ASCII.

## Conflicts and interruptions

- **Baseline merge conflict** — Inspect `git status` and `git diff --name-only --diff-filter=U` in the named worktree. Preserve `MERGE_HEAD` and report conflicts. Explain the options to resolve, stage and finish the merge, or to abort it. Perform only the requested recovery. After resolution, check the effective base with `svnwt status`. A preceding `--sync` may already have advanced the internal baseline.
- **Lock timeout** — Wait for the competing operation to finish and recheck status. The default wait is 30 seconds, configurable with `SVNWT_LOCK_TIMEOUT`. Never delete lock files. Recheck scope before retrying a write.
- **Interrupted apply** — Stop. Capture paths or attempted batches from stderr and verify the target with native status and diff. A batch may have partially succeeded. Report confirmed changes separately from uncertain ones. Do not automatically reapply or roll back.
