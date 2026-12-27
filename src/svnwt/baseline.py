"""Synchronize the private checkout and record immutable source snapshots."""
from dataclasses import replace
import json
import os
from pathlib import Path
from typing import Optional

from . import svn as svn_api
from .config import Project, reject_json_constant
from .files import assert_no_git_operation, init_git, managed_exclude_path, render_excludes
from .locks import project_lock
from .process import Error, git, phase, svn, write_progress
from .state import ProjectState, read_state, save, write_state


def _source_mismatch(project: Project, url, repository_uuid):
    return svn_api.identity_mismatch(url, repository_uuid, project.config.url, project.config.repository_uuid)


def check_svn_identity(project: Project, path=None):
    target = project.config.svn_path if path is None else path
    svn_api.check_wc_identity(
        target, project.config.url, project.config.repository_uuid,
        mismatch_prefix="SVN working copy", mismatch_suffix="differs from initialized project",
    )


def read_manifest(project: Project, commit: str) -> dict:
    manifest_path = project.meta / "baselines" / (commit + ".json")
    if not manifest_path.is_file():
        raise Error(f"Missing baseline manifest: {commit}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
    except (OSError, ValueError) as exc:
        raise Error(f"Invalid baseline manifest for {commit}: {exc}") from exc
    if not isinstance(data, dict):
        raise Error(f"Invalid baseline manifest for {commit}: expected JSON object")
    if data.get("git_commit") != commit:
        raise Error(f"Invalid baseline manifest for {commit}: git_commit mismatch")
    _validate_sources(project, data.get("sources"), commit)
    return data


def _validate_sources(project: Project, sources, commit: str) -> None:
    if not isinstance(sources, list) or not sources:
        raise Error(f"Invalid baseline manifest for {commit}: sources must be a non-empty list")
    paths = set()
    for source in sources:
        if not isinstance(source, dict):
            raise Error(f"Invalid baseline manifest for {commit}: each source must be an object")
        for field in ("path", "url", "repository_uuid"):
            value = source.get(field)
            if not isinstance(value, str) or not value:
                raise Error(f"Invalid baseline manifest for {commit}: invalid source {field}")
        revision = source.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise Error(f"Invalid baseline manifest for {commit}: invalid source revision")
        path = source["path"]
        if path in paths:
            raise Error(f"Invalid baseline manifest for {commit}: duplicate source {path}")
        paths.add(path)
        if path == ".":
            if _source_mismatch(project, source["url"], source["repository_uuid"]):
                raise Error(f"Invalid baseline manifest for {commit}: SVN source identity differs")
        else:
            external = source.get("external")
            if (not isinstance(external, dict) or not isinstance(external.get("definition"), str)
                    or not external["definition"].strip() or not isinstance(external.get("revision_fixed"), bool)):
                raise Error(f"Invalid baseline manifest for {commit}: invalid external definition at {path}")
    if "." not in paths:
        raise Error(f"Invalid baseline manifest for {commit}: missing root source")


def _assert_no_nested_git(project: Project) -> None:
    for parent, dirs, files in os.walk(project.repo, followlinks=False):
        parent_path = Path(parent)
        for name in (*dirs, *files):
            if name.casefold() == ".git" and not (parent_path == project.repo and name == ".git"):
                raise Error("SVN symbolic links and nested Git repositories are unsupported")
        dirs[:] = [
            name for name in dirs
            if name.casefold() != ".svn" and not (parent_path == project.repo and name == ".git")
        ]


def _same_sources(previous, current):
    """Only the main checkout and floating externals may advance without a new snapshot."""
    by_path = {src["path"]: src for src in previous}
    if len(by_path) != len(current):
        return False
    for source in current:
        old = by_path.get(source["path"])
        if not old or source["revision"] < old["revision"]:
            return False
        if source.get("external", {}).get("revision_fixed"):
            if old != source:
                return False
        elif dict(old, revision=source["revision"]) != source:
            return False
    return True


def sync(project: Project) -> str:
    with project_lock(project):
        return sync_locked(project, read_state(project)).baseline


def sync_locked(project: Project, state: Optional[ProjectState]) -> ProjectState:
    existing = state.baseline if state is not None else None
    previous = None
    if existing:
        check_repo(project, state)
        managed_exclude_path(project)
        previous = read_manifest(project, existing)
    with phase("Check SVN source revision"):
        remote = svn_api.xml(project.meta, "info", project.config.url + "@").find("entry")
        if remote is None:
            raise Error("Unexpected SVN info output for configured URL")
        revision = remote.attrib["revision"]
        if _source_mismatch(project, remote.findtext("url"), remote.findtext("repository/uuid")):
            raise Error("Remote SVN source identity differs from initialized project")
    if existing:
        identity = svn_api.info(project.repo)
        if _source_mismatch(project, identity["url"], identity["repository_uuid"]):
            raise Error("Internal SVN checkout belongs to a different source")
        with phase(f"Incremental SVN update to r{revision}, including externals"):
            svn(project.meta, "update", "-r", revision, str(project.repo) + "@", progress=True)
    else:
        with phase(f"Initial SVN checkout into repo at r{revision}, including externals"):
            svn(project.meta, "checkout", "-r", revision, project.config.url + "@" + revision, str(project.repo), progress=True)
            if (project.repo / ".git").exists():
                raise Error("SVN source contains a conflicting .git directory")
            init_git(project.repo)
    with phase("Collect source manifest"):
        sources = svn_api.manifest(project.repo, managed_git=True)
        _validate_sources(project, sources, f"r{revision}")
        _assert_no_nested_git(project)
    with phase("Stage and commit Git baseline"):
        git(project.repo, "add", "--all", "--force", "--", ".", ":(exclude,glob)**/.svn/**")
        raw = git(project.repo, "diff", "--cached", "--raw", "-z", "--no-renames").split(b"\0")
        for index in range(0, len(raw) - 1, 2):
            fields = raw[index][1:].split()
            if len(fields) < 2 or fields[1] not in {b"000000", b"100644", b"100755"}:
                raise Error("SVN symbolic links and nested Git repositories are unsupported")
        for path in git(project.repo, "ls-files", "-z").split(b"\0"):
            if path and any(part.casefold() in {".svn", ".git"} for part in Path(path.decode("utf-8")).parts):
                raise Error("Version-control metadata must not be tracked by Git")
        if existing and not raw[0] and _same_sources(previous["sources"], sources):
            render_excludes(project, state.ignores)
            write_progress("[svnwt] Snapshot unchanged; keeping existing baseline.\n")
            return state
        git(project.repo, "commit", "--allow-empty", "-m", f"SVN baseline r{revision}")
    commit = git(project.repo, "rev-parse", "HEAD").decode().strip()
    save(project.meta / "baselines" / (commit + ".json"), {"git_commit": commit, "sources": sources})
    state = replace(state, baseline=commit) if existing else ProjectState(project.config, commit)
    write_state(project, state)
    render_excludes(project, state.ignores)
    return state


def check_repo(project: Project, state: ProjectState):
    if not (project.repo / ".svn").is_dir() or not (project.repo / ".git").is_dir():
        raise Error("Internal repo must contain both SVN and Git metadata")
    assert_no_git_operation(project.repo)
    if git(project.repo, "symbolic-ref", "HEAD", no_optional_locks=True).decode().strip() != "refs/heads/main":
        raise Error("Internal repository must remain on main")
    if git(project.repo, "rev-parse", "HEAD", no_optional_locks=True).decode().strip() != state.baseline:
        raise Error("Internal HEAD differs from recorded baseline")
    if git(
        project.repo, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", ".", ":(exclude,glob)**/.svn/**",
        no_optional_locks=True,
    ):
        raise Error("Internal repository was modified; inspect .svnwt/repo before syncing")
    svn_api.assert_clean(project.repo, managed_git=True)
