"""Authorize and orchestrate explicit transfers between SVN and Git."""
from contextlib import ExitStack, contextmanager
from typing import Dict, Optional

from . import git_apply, svn_merge
from .baseline import check_svn_identity, read_manifest, sync_locked
from .config import Project, contained, valid_worktree_name
from .delta import git_delta, svn_delta
from .files import PathSelection, is_case_insensitive, parent_paths
from .locks import project_lock, workspace_lock
from .process import Error, phase
from .state import ProjectState, read_state
from .transfer import Transfer
from .worktree import (
    aligned_manifest, assert_clean_worktree, assert_registered_worktree, create_locked, git_source,
    validate_new_worktree,
)


class TransferRejected(Error):
    """A preflight failure carrying the finalized JSON payload."""

    def __init__(self, cause, payload: dict):
        super().__init__(str(cause) or payload["reason"], summary=getattr(cause, "summary", None))
        self.payload = payload

    @classmethod
    def before_start(cls, cause, source, target, *, dry_run=False, force=False, create=False):
        """Report a failure known to precede the transfer, such as project discovery."""
        transfer = Transfer(source, target, dry_run, force=force)
        transfer.fail(getattr(cause, "summary", None) or cause)
        payload = transfer.result()
        if create:
            payload.update(_creation_fields(target))
        return cls(cause, payload)


def _creation_fields(name: str) -> dict:
    return {"workspace": name, "operation": "create", "from_svn": True}


def _validate_delta_paths(root, paths, *, is_svn, case_root=None):
    ignore_case = is_case_insensitive(case_root or root, is_svn=is_svn)
    norm = str.casefold if ignore_case else (lambda value: value)
    norm_to_path: Dict[str, str] = {}
    norm_to_dir: Dict[str, str] = {}
    for relative in paths:
        contained(root, relative)
        key = norm(relative)
        if key in norm_to_path:
            raise Error(
                f"Case-colliding paths in one patch are unsupported on this target: {norm_to_path[key]}, {relative}"
            )
        norm_to_path[key] = relative
        for parent in parent_paths(relative):
            pkey = norm(parent)
            prev_dir = norm_to_dir.get(pkey)
            if prev_dir is not None and prev_dir != parent:
                raise Error(
                    f"Case-colliding directory paths in one patch are unsupported on this target: {prev_dir}, {parent}"
                )
            norm_to_dir[pkey] = parent
    for relative in paths:
        for parent in parent_paths(norm(relative)):
            if parent in norm_to_path:
                raise Error(f"File/directory type replacement in one patch is unsupported: {norm_to_path[parent]}")


def _validate_merge_args(source: str, target: str, force: bool) -> None:
    for name in (source, target):
        if name != "svn" and not valid_worktree_name(name):
            raise Error(f"Unknown workspace: {name}")
    if source == target:
        raise Error("Source and target must differ")
    if source != "svn" and target != "svn":
        raise Error(
            f"Direct worktree-to-worktree merge is unsupported ({source} -> {target}); "
            f"use native Git (e.g. 'git merge svnwt/{source}' or 'git cherry-pick') inside the target worktree, "
            f"or 'svnwt diff {source}' to export uncommitted changes"
        )
    if force and target != "svn":
        raise Error("--force is only supported when merging into 'svn'")


@contextmanager
def _operation(transfer: Transfer, locks, *, operation: str = "merge", extra: Optional[dict] = None):
    """Keep the same transfer through lock release and the last progress message."""
    try:
        with phase(f"Run {operation}"), _locked_transfer(transfer, locks, operation, extra):
            yield
    except (KeyboardInterrupt, OSError, ValueError) as exc:
        transfer.fail(exc)


@contextmanager
def _locked_transfer(transfer: Transfer, locks, operation: str, extra: Optional[dict]):
    stack = ExitStack()
    rejected = None
    try:
        for lock in locks:
            stack.enter_context(lock)
        yield
    except (Exception, KeyboardInterrupt) as exc:
        if transfer.execution_started or isinstance(exc, KeyboardInterrupt):
            transfer.fail(exc)
        elif isinstance(exc, (Error, OSError, ValueError)):
            transfer.fail(getattr(exc, "summary", None) or exc)
            rejected = exc
        else:
            raise
    finally:
        try:
            stack.close()
        except (Exception, KeyboardInterrupt) as exc:
            transfer.release_failed(exc, operation=operation)
    if rejected is not None:
        payload = transfer.result()
        if extra:
            payload.update(extra)
        raise TransferRejected(rejected, payload) from rejected


def merge(
    project: Project,
    source: str,
    target: str,
    paths=(),
    dry_run: bool = False,
    force: bool = False,
    *,
    state: Optional[ProjectState] = None,
) -> dict:
    try:
        _validate_merge_args(source, target, force)
    except Error as exc:
        raise TransferRejected.before_start(exc, source, target, dry_run=dry_run, force=force) from exc
    transfer = Transfer(source, target, dry_run, force=force)
    locks = () if dry_run else (workspace_lock(project, name) for name in sorted((source, target)))
    with _operation(transfer, locks, operation="merge"):
        _merge(project, transfer, paths, state=state if dry_run else None)
    return transfer.result()


def _merge(project: Project, transfer: Transfer, paths, *, state: Optional[ProjectState] = None) -> None:
    source, target = transfer.source, transfer.target
    state = read_state(project) if state is None else state
    root = state.workspace(target)
    if target == "svn":
        check_svn_identity(project, root)
        git_root = git_source(project, source, state)
        manifest = aligned_manifest(project, source, state)
        deltas, _ = git_delta(git_root, manifest["git_commit"], paths)
        owners = {}
    else:
        assert_registered_worktree(project, target, root)
        assert_clean_worktree(target, root)
        manifest = aligned_manifest(project, target, state)
        deltas, owners = svn_delta(project.config.svn_path, paths)
    files = transfer.select(d.path for d in deltas)
    if not files:
        return
    _validate_delta_paths(root, files, is_svn=(target == "svn"))
    if target == "svn":
        svn_merge.merge_to_svn(project.meta, manifest["sources"], deltas, root, transfer)
        return
    base_modes = git_apply.verify_svn_source(project.repo, project.config.svn_path, deltas, owners, manifest)
    issue = git_apply.check_target(root, files)
    group = transfer.add_group(".", files)
    if issue:
        transfer.reject_group(group, issue)
        return
    if transfer.dry_run:
        group.status = "planned"
        return
    with transfer.run_group(group):
        git_apply.apply_group(project.repo, project.meta, root, deltas, manifest["git_commit"], base_modes, files, group)


def create_from_svn(project: Project, name: str, *, sync: bool = False, paths=()) -> dict:
    transfer = Transfer("svn", name, False)
    extra = _creation_fields(name)
    with _operation(transfer, (project_lock(project), workspace_lock(project, "svn")), operation="create", extra=extra):
        _create_from_svn_locked(project, transfer, sync, paths, extra)
    payload = transfer.result()
    payload.update(extra)
    return payload


def _create_from_svn_locked(project: Project, transfer: Transfer, sync: bool, paths, extra: dict) -> None:
    name = transfer.target
    selected_paths = PathSelection(paths).paths
    for path in selected_paths:
        contained(project.config.svn_path, path)
    state = read_state(project)
    target_path = validate_new_worktree(project, name, state)
    if sync:
        state = sync_locked(project, state)
    baseline = state.baseline
    deltas, owners = svn_delta(project.config.svn_path, selected_paths)
    files = transfer.select(d.path for d in deltas)
    if not files:
        raise Error("No SVN changes matched; worktree was not created")
    _validate_delta_paths(target_path, files, is_svn=False, case_root=project.repo)
    manifest = read_manifest(project, baseline)
    base_modes = git_apply.verify_svn_source(project.repo, project.config.svn_path, deltas, owners, manifest)
    case_collision = git_apply.find_baseline_case_collision(project.repo, baseline, files)
    if case_collision is not None:
        actual_rel, expected_rel = case_collision
        raise Error(
            f"Case-alias collision with current baseline: '{actual_rel}' vs '{expected_rel}'; "
            f"worktree was not created"
        )
    extra["baseline"] = baseline
    group = transfer.add_group(".", files)
    with transfer.run_group(group):
        create_locked(project, name, state)
        issue = git_apply.check_target(target_path, files)
        if issue:
            raise Error(issue)
        git_apply.apply_group(project.repo, project.meta, target_path, deltas, baseline, base_modes, files, group)
