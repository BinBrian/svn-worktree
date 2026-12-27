"""Project initialization, health checks, status and shared local ignore rules."""
from dataclasses import replace
import os
from typing import Optional

from . import svn as svn_api
from .baseline import check_repo, check_svn_identity, read_manifest, sync_locked
from .config import Config, Project, creation_branch, is_link, meta_dir, project_path, state_path
from .files import assert_excludes_synced, render_excludes, validate_local_ignore_pattern
from .locks import project_lock
from .process import Error, git, write_progress
from .state import ProjectState, open_project, read_state, write_state
from .worktree import assert_registered_worktree, effective_base


def _hide_dir_on_windows(path):
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_attrs = kernel32.GetFileAttributesW
        set_attrs = kernel32.SetFileAttributesW
        get_attrs.argtypes = [ctypes.c_wchar_p]
        get_attrs.restype = ctypes.c_uint32
        set_attrs.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        set_attrs.restype = ctypes.c_int
        attrs = get_attrs(str(path))
        if attrs == 0xFFFFFFFF:
            err = ctypes.WinError(ctypes.get_last_error())
            write_progress(f"[svnwt] warning: could not read attributes for {path}: {err}\n")
            return
        if not (attrs & 0x02) and not set_attrs(str(path), attrs | 0x02):
            err = ctypes.WinError(ctypes.get_last_error())
            write_progress(f"[svnwt] warning: could not mark {path} hidden: {err}\n")
    except Exception as exc:
        write_progress(f"[svnwt] warning: could not mark {path} hidden: {exc}\n")


def prepare_project(root, svn_path=None, worktrees=None) -> Project:
    meta = meta_dir(root)
    for parent in root.parents:
        if (parent / ".svnwt").exists() or is_link(parent / ".svnwt"):
            raise Error(f"Already inside svnwt project at {parent}; run 'svnwt init' from {parent} or pass -C {parent}")
    if state_path(meta).exists():
        project, _ = open_project(root)
        if svn_path is not None and project_path(root, svn_path) != project.config.svn_path:
            raise Error(f"Project is already initialized with SVN path '{project.config.svn_rel}'")
        if worktrees is not None and project_path(root, worktrees) != project.config.worktrees:
            raise Error(f"Project is already initialized with worktrees '{project.config.worktrees_rel}'")
        return project
    if svn_path is None and (meta / "repo").exists():
        raise Error("Incomplete initialization: preserve .svnwt/repo for inspection")
    for ancestor in (root, *root.parents):
        if (ancestor / ".svn").is_dir():
            raise Error(f"Cannot initialize inside an SVN working copy ({ancestor}); run 'svnwt init {ancestor.name}' from {ancestor.parent}")
    if svn_path is None:
        raise Error("SVN working copy path is required; usage: svnwt init <svn-path> [--worktrees DIR]")
    worktrees_raw = "worktrees" if worktrees is None else worktrees
    svn_dir = project_path(root, svn_path)
    if not svn_dir.exists():
        raise Error(f"Not an existing SVN working copy root: {svn_dir} (check it out with native 'svn checkout' first)")
    identity = svn_api.wc_root_info(svn_dir)
    return Project(Config.build(root, identity["url"], identity["repository_uuid"], svn_path, worktrees_raw))


def initialize(project: Project) -> str:
    create_meta = not project.state_file.exists()
    if create_meta:
        check_svn_identity(project)
    with project_lock(project, create_meta=create_meta):
        return _initialize_locked(project)


def _initialize_locked(project: Project) -> str:
    if project.state_file.exists():
        state = read_state(project)
        _doctor_locked(project, state, full=False)
        _hide_dir_on_windows(project.meta)
        return state.baseline
    if project.repo.exists():
        raise Error("Incomplete initialization: preserve .svnwt/repo for inspection")
    check_svn_identity(project, project.config.svn_path)
    project.meta.mkdir(exist_ok=True)
    state = sync_locked(project, None)
    _hide_dir_on_windows(project.meta)
    return state.baseline


def doctor(project: Project, *, full: bool = True) -> dict:
    with project_lock(project):
        return _doctor_locked(project, read_state(project), full=full)


def _doctor_locked(project: Project, state: ProjectState, *, full: bool) -> dict:
    check_repo(project, state)
    if full:
        git(project.repo, "fsck", "--no-reflogs", "--progress", progress=True, no_optional_locks=True)
    commits = {state.baseline, *state.worktrees.values()}
    if full:
        chain = git(
            project.repo, "rev-list", "--first-parent", state.baseline, no_optional_locks=True
        ).decode().splitlines()
        commits.update(line.strip() for line in chain if line.strip())
    for commit in sorted(commits):
        git(project.repo, "cat-file", "-e", commit + "^{commit}", no_optional_locks=True)
        read_manifest(project, commit)
    for name in state.worktrees:
        path = state.workspace(name)
        assert_registered_worktree(project, name, path)
    assert_excludes_synced(project, state.ignores)
    check_svn_identity(project, project.config.svn_path)
    return {"ok": True, "worktrees": len(state.worktrees)}


def status(project: Project, *, state: Optional[ProjectState] = None) -> dict:
    state = read_state(project) if state is None else state
    worktrees = {}
    for name in state.worktrees:
        facts = {
            "path": project.config.worktree_rel(name),
            "branch": creation_branch(name),
            "recorded_base": state.recorded_base(name),
            "current_branch": None, "base": None, "status": None,
        }
        worktrees[name] = facts
        try:
            path = state.workspace(name)
            assert_registered_worktree(project, name, path)
            ref = git(path, "symbolic-ref", "--quiet", "HEAD", ok=(0, 1), no_optional_locks=True)
            if ref:
                facts["current_branch"] = ref.decode("utf-8", "replace").strip().split("refs/heads/", 1)[-1]
            facts["status"] = git(path, "status", "--short", no_optional_locks=True).decode("utf-8", "replace")
            facts["base"] = effective_base(project, name, state)
        except (Error, OSError, ValueError) as exc:
            facts["base_error"] = str(exc)
    return {
        "baseline": state.baseline,
        "svn": sorted(svn_api.dirty_paths(project.config.svn_path)),
        "worktrees": worktrees,
    }


def ignore_list(project: Project, *, state: Optional[ProjectState] = None) -> dict:
    state = read_state(project) if state is None else state
    return {"core": [".svn/"], "local": list(state.ignores)}


def ignore_add(project: Project, patterns) -> dict:
    return _edit_ignores(project, patterns, add=True)


def ignore_remove(project: Project, patterns) -> dict:
    return _edit_ignores(project, patterns, add=False)


def _edit_ignores(project: Project, patterns, *, add: bool) -> dict:
    if not patterns:
        raise Error("At least one ignore pattern is required")
    validated = [validate_local_ignore_pattern(p) for p in patterns]
    with project_lock(project):
        old_state = read_state(project)
        local = list(old_state.ignores)
        if add:
            changed = [p for p in dict.fromkeys(validated) if p not in local]
            local.extend(changed)
        else:
            targets = set(validated)
            changed = [p for p in local if p in targets]
            local[:] = [p for p in local if p not in targets]
        new_state = replace(old_state, ignores=tuple(local))
        write_state(project, new_state)
        try:
            render_excludes(project, new_state.ignores)
        except BaseException:
            write_state(project, old_state)
            raise
        key = "added" if add else "removed"
        return {key: changed, "ignores": {"core": [".svn/"], "local": list(local)}}
