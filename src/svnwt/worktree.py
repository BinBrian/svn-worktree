"""Git worktree registration checks, lifecycle and baseline alignment."""
from pathlib import Path

from .baseline import read_manifest, sync_locked
from .config import Project, creation_branch, is_link, valid_worktree_name
from .files import (
    assert_no_git_operation, assert_no_nested_vcs, find_ignored_path_conflict, git_path,
    hidden_index_flags, unmerged_paths,
)
from .locks import project_lock, workspace_lock
from .process import Error, git
from .state import COMMIT_ID, ProjectState, read_state, write_state


def assert_registered_worktree(project: Project, name: str, path: Path, *, forbid_locked: bool = False):
    if is_link(path) or not path.is_dir():
        raise Error(f"Worktree directory is missing or invalid: {name}")
    try:
        rev_lines = (
            git(
                path, "rev-parse", "--path-format=absolute",
                "--show-toplevel", "--git-common-dir", "--git-dir",
                no_optional_locks=True,
            )
            .decode()
            .splitlines()
        )
    except Error as exc:
        raise Error(f"Worktree '{name}' is not a valid Git worktree: {path}") from exc
    if len(rev_lines) != 3:
        raise Error(f"Worktree '{name}' is not a valid Git worktree: {path}")
    toplevel, common, git_dir = (Path(line.strip()) for line in rev_lines)
    resolved_path = path.resolve()
    if toplevel.resolve() != resolved_path:
        raise Error(f"Worktree '{name}' is not a Git worktree root: {path}")
    resolved_common = (project.repo / ".git").resolve()
    if common.resolve() != resolved_common:
        raise Error(f"Worktree belongs to another repository: {name}")
    if resolved_path == project.repo.resolve():
        raise Error(f"Worktree '{name}' resolves to the internal repository")
    resolved_git_dir = git_dir.resolve()
    worktrees_admin = (resolved_common / "worktrees").resolve()
    if resolved_git_dir.parent != worktrees_admin:
        raise Error(f"Worktree '{name}' does not use a valid private Git metadata directory: {path}")
    back_pointer_file = resolved_git_dir / "gitdir"
    if not back_pointer_file.is_file():
        raise Error(f"Worktree '{name}' is missing Git worktree back-pointer metadata: {path}")
    raw_back = back_pointer_file.read_text(encoding="utf-8", errors="replace").strip()
    back_path = Path(raw_back)
    if not back_path.is_absolute():
        back_path = resolved_git_dir / back_path
    if back_path.name != ".git" or back_path.parent.resolve() != resolved_path:
        raise Error(f"Worktree '{name}' points to another worktree's Git metadata: {path}")

    registered = {}
    current_wt = None
    for line in git(project.repo, "worktree", "list", "--porcelain", no_optional_locks=True).decode("utf-8", "replace").splitlines():
        if not line.strip():
            current_wt = None
            continue
        if line.startswith("worktree "):
            current_wt = Path(line[len("worktree "):]).resolve()
            registered[current_wt] = False
        elif current_wt is not None and (line == "locked" or line.startswith("locked ")):
            registered[current_wt] = True
    if resolved_path not in registered:
        raise Error(f"Worktree '{name}' is not registered in the internal Git repository: {path}")
    if forbid_locked and (registered[resolved_path] or (resolved_git_dir / "locked").exists()):
        raise Error(f"Worktree '{name}' is locked in Git; unlock it with 'git worktree unlock' before removing")


def git_source(project: Project, name: str, state: ProjectState) -> Path:
    root = state.workspace(name)
    assert_registered_worktree(project, name, root)
    assert_no_git_operation(root)
    return root


def validate_new_worktree(project: Project, name: str, state: ProjectState) -> Path:
    if not valid_worktree_name(name):
        raise Error("Use a non-reserved workspace name containing letters, digits, _ or -")
    if name in state.worktrees:
        raise Error("Workspace already registered")
    path = project.config.worktree_path(name)
    if path.exists():
        raise Error("Workspace path already exists")
    return path


def create(project: Project, name: str, *, sync: bool = False) -> str:
    with project_lock(project):
        state = read_state(project)
        if sync:
            validate_new_worktree(project, name, state)
            state = sync_locked(project, state)
        return create_locked(project, name, state)


def create_locked(project: Project, name: str, state: ProjectState) -> str:
    path = validate_new_worktree(project, name, state)
    baseline = state.baseline
    branch = creation_branch(name)
    git(project.repo, "worktree", "add", "-b", branch, str(path), baseline, progress=True)
    write_state(project, state.registered(name, baseline))
    return baseline


def remove(project: Project, name: str) -> None:
    with project_lock(project), workspace_lock(project, name):
        state = read_state(project)
        path = state.workspace(name)
        if name == "svn":
            raise Error("Cannot remove the configured SVN working copy")
        assert_registered_worktree(project, name, path, forbid_locked=True)
        assert_no_git_operation(path)
        try:
            git(path, "symbolic-ref", "--quiet", "HEAD", no_optional_locks=True)
        except Error as exc:
            raise Error("Workspace HEAD is detached; switch to or create a branch before removing so commits are preserved") from exc
        hidden = hidden_index_flags(path)
        if hidden:
            sample = ", ".join(hidden[:5])
            raise Error(
                f"Workspace has assume-unchanged/skip-worktree or special index entries ({sample}); "
                f"clear index flags before removing"
            )
        assert_no_nested_vcs(path)
        if git(path, "status", "--porcelain", "--untracked-files=all", "--ignored", no_optional_locks=True):
            raise Error("Workspace has modified, untracked or ignored files; removal refused")
        git(project.repo, "worktree", "remove", str(path), progress=True)
        write_state(project, state.unregistered(name))


def effective_base(project: Project, name: str, state: ProjectState) -> str:
    return _effective_manifest(project, name, state)["git_commit"]


def _effective_manifest(project: Project, name: str, state: ProjectState) -> dict:
    recorded = state.recorded_base(name)
    root = state.workspace(name)
    if not root.is_dir():
        raise Error(f"Workspace is no longer available: {name}")
    try:
        git(root, "merge-base", "--is-ancestor", recorded, "HEAD", no_optional_locks=True)
    except Error as exc:
        raise Error(
            f"Workspace history diverged from recorded base {recorded[:12]}; "
            "switch to a branch containing the recorded baseline"
        ) from exc
    latest = state.baseline
    if recorded == latest:
        return read_manifest(project, recorded)
    candidates = [
        line.strip()
        for line in git(root, "merge-base", "--all", "HEAD", latest, no_optional_locks=True).decode().splitlines()
        if line.strip()
    ]
    if len(candidates) > 1:
        raise Error(
            "Multiple merge-bases found between HEAD and baseline; inspect the worktree history"
        )
    if not candidates:
        raise Error("No merge-base found between HEAD and baseline")
    if candidates[0] == recorded:
        return read_manifest(project, recorded)
    merged = candidates[0]
    try:
        git(root, "merge-base", "--is-ancestor", recorded, merged, no_optional_locks=True)
    except Error as exc:
        raise Error("Cannot verify merged baseline against the recorded base") from exc
    try:
        return read_manifest(project, merged)
    except Error as exc:
        raise Error(
            f"Baseline manifest for merged base {merged[:12]} is missing or corrupted ({exc}); "
            "run 'svnwt doctor'"
        ) from exc


def assert_clean_worktree(name: str, path: Path) -> None:
    assert_no_git_operation(path)
    if unmerged_paths(path):
        raise Error(f"Target worktree '{name}' has unresolved Git conflicts; resolve them before merging")
    hidden = hidden_index_flags(path)
    if hidden:
        sample = ", ".join(hidden[:5])
        raise Error(
            f"Target worktree '{name}' has assume-unchanged or skip-worktree index flags ({sample}); "
            f"clear index flags before merging"
        )
    if git(path, "status", "--porcelain", "--untracked-files=all", no_optional_locks=True):
        raise Error(
            f"Target worktree '{name}' has uncommitted or untracked changes; "
            f"commit or preserve local changes before merging"
        )


def aligned_manifest(project: Project, name: str, state: ProjectState) -> dict:
    manifest = _effective_manifest(project, name, state)
    base = manifest["git_commit"]
    latest = state.baseline
    if base != latest:
        raise Error(
            f"Worktree '{name}' base ({base[:12]}) is behind current baseline ({latest[:12]}); "
            f"run 'svnwt update {name}' before merging"
        )
    return manifest


def _finish_baseline_update(project: Project, name: str, path: Path, state: ProjectState, target_baseline: str) -> None:
    assert_no_git_operation(path)
    try:
        git(path, "merge-base", "--is-ancestor", target_baseline, "HEAD", no_optional_locks=True)
    except Error as exc:
        raise Error(
            f"Baseline merge completed without integrating {target_baseline[:12]} into HEAD; base was not advanced"
        ) from exc
    write_state(project, state.registered(name, target_baseline))


def update(project: Project, name: str, *, sync: bool = False, cli_prefix: str = "svnwt") -> None:
    with project_lock(project), workspace_lock(project, name):
        state = read_state(project)
        path = state.workspace(name)
        if name == "svn":
            raise Error("Use native svn update for the configured SVN working copy")
        assert_registered_worktree(project, name, path)
        if git(path, "status", "--porcelain", "--untracked-files=all", no_optional_locks=True):
            raise Error("Commit or preserve local changes before updating a worktree")
        assert_no_git_operation(path)
        base = state.recorded_base(name)
        try:
            git(path, "merge-base", "--is-ancestor", base, "HEAD", no_optional_locks=True)
        except Error as exc:
            raise Error(f"Workspace history diverged from recorded base {base[:12]}; reconcile manually before updating") from exc
        hidden = hidden_index_flags(path)
        if hidden:
            sample = ", ".join(hidden[:5])
            raise Error(
                f"Workspace has assume-unchanged/skip-worktree or special index entries ({sample}); "
                "inspect the files and clear index flags before updating"
            )
        if sync:
            state = sync_locked(project, state)
        merge_base = git(path, "merge-base", "HEAD", state.baseline, no_optional_locks=True).decode().strip()
        incoming = [
            p.decode("utf-8")
            for p in git(
                path, "diff", "--name-only", "--diff-filter=AMCR", "-z", merge_base, state.baseline,
                no_optional_locks=True,
            ).split(b"\0")
            if p
        ]
        conflict = find_ignored_path_conflict(path, incoming)
        if conflict is not None:
            raise Error(f"Baseline update would overwrite local ignored file: {conflict}")
        target_baseline = state.baseline
        try:
            git(
                path, "merge", "--commit", "--no-squash", "--ff", "--no-edit", "--no-overwrite-ignore", "--progress",
                target_baseline, progress=True, developer=True,
            )
        except Error as exc:
            merge_head = git_path(path, "MERGE_HEAD")
            if merge_head.exists() and unmerged_paths(path):
                raise Error(
                    f"Baseline merge stopped with conflicts in {path}; resolve conflicts and run "
                    f"'{cli_prefix} update {name} --continue' (or '{cli_prefix} update {name} --abort' to cancel)"
                ) from exc
            recovery = f" Inspect git status in {path} before continuing or aborting." if merge_head.exists() else ""
            message = "Baseline merge failed; base was not advanced"
            raise Error(
                f"{message}: {exc}{recovery}",
                summary=f"{message}: {exc.summary or exc}{recovery}",
            ) from exc
        _finish_baseline_update(project, name, path, state, target_baseline)


def _verify_baseline_merge(project: Project, name: str, path: Path, state: ProjectState, *, action: str) -> str:
    merge_head_file = git_path(path, "MERGE_HEAD")
    if not merge_head_file.exists():
        raise Error(f"No in-progress baseline update to {action}")
    assert_no_git_operation(path, allow=("MERGE_HEAD",))
    if is_link(merge_head_file) or not merge_head_file.is_file():
        raise Error("Active Git merge is not an svnwt baseline update; resolve or abort it with native Git")
    heads = [line.strip() for line in merge_head_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(heads) != 1 or not COMMIT_ID.fullmatch(heads[0]):
        raise Error("Active Git merge is not an svnwt baseline update; resolve or abort it with native Git")
    target_baseline = heads[0]
    try:
        git(project.repo, "merge-base", "--is-ancestor", target_baseline, state.baseline, no_optional_locks=True)
    except Error as exc:
        raise Error("Active Git merge is not an svnwt baseline update; resolve or abort it with native Git") from exc
    try:
        read_manifest(project, target_baseline)
    except Error as exc:
        raise Error(f"Active merge target {target_baseline[:12]} lacks a valid baseline manifest: {exc}") from exc
    recorded = state.recorded_base(name)
    if target_baseline == recorded:
        raise Error("Active Git merge is not an svnwt baseline update; resolve or abort it with native Git")
    try:
        git(project.repo, "merge-base", "--is-ancestor", recorded, target_baseline, no_optional_locks=True)
    except Error as exc:
        raise Error("Active Git merge does not descend from the recorded baseline; resolve or abort it with native Git") from exc
    return target_baseline


def update_continue(project: Project, name: str) -> str:
    with project_lock(project), workspace_lock(project, name):
        state = read_state(project)
        path = state.workspace(name)
        if name == "svn":
            raise Error("Use native svn commands for the configured SVN working copy")
        assert_registered_worktree(project, name, path)
        target_base = _verify_baseline_merge(project, name, path, state, action="continue")
        if unmerged_paths(path):
            raise Error("Unresolved merge conflicts remain; resolve and stage all conflicted files before running --continue")
        git(path, "commit", "--no-edit", "--cleanup=strip", progress=True, developer=True)
        _finish_baseline_update(project, name, path, state, target_base)
        return target_base


def update_abort(project: Project, name: str) -> str:
    with project_lock(project), workspace_lock(project, name):
        state = read_state(project)
        path = state.workspace(name)
        if name == "svn":
            raise Error("Use native svn commands for the configured SVN working copy")
        assert_registered_worktree(project, name, path)
        recorded = state.recorded_base(name)
        _verify_baseline_merge(project, name, path, state, action="abort")
        git(path, "merge", "--abort", progress=True)
        assert_no_git_operation(path)
        return recorded
