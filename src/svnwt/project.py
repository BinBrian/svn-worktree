from contextlib import contextmanager
import errno
from pathlib import Path
import json
import re
import stat
import tempfile
import os
import sys
import time
from urllib.parse import unquote

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .config import Config, STATE_SCHEMA, _reject_json_constant, _resolve_abs, contained, is_link, meta_dir, state_path
from .files import find_path_conflict, init_git, is_case_insensitive
from .process import Error, git, svn, write_progress
from . import svn as svn_api

DEFAULT_LOCK_TIMEOUT = 30.0
_LOCK_CONTENTION_ERRNOS = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN), 36}
_WORKTREE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _valid_worktree_name(name):
    return name not in {"svn", "main"} and _WORKTREE_NAME.fullmatch(name) is not None


def _validate_state(state, config):
    baseline = state.get("baseline")
    if not isinstance(baseline, str) or not _COMMIT_ID.fullmatch(baseline):
        raise Error("Invalid state file: expected a full baseline commit ID")
    if not isinstance(state.get("worktrees"), dict):
        raise Error("Invalid state file: worktrees must be a JSON object")
    container = config.worktrees_rel
    for name, entry in state["worktrees"].items():
        if not _valid_worktree_name(name) or not isinstance(entry, dict):
            raise Error(f"Invalid state file: invalid worktree entry {name!r}")
        if entry.get("path") != f"{container}/{name}":
            raise Error(f"Invalid state file: worktree {name!r} has an invalid path")
        if entry.get("branch") != f"svnwt/{name}":
            raise Error(f"Invalid state file: worktree {name!r} has an invalid branch")
        base = entry.get("base")
        if not isinstance(base, str) or len(base) != len(baseline) or not _COMMIT_ID.fullmatch(base):
            raise Error(f"Invalid state file: worktree {name!r} has an invalid base")


def atomic_write_bytes(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.is_file() else None
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".svnwt-", suffix=".tmp")
    temporary = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(temporary, mode if mode is not None else 0o644)
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 19:
                    raise
                time.sleep(0.01)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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


def save(path, value):
    payload = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload)


def _read_state_file(root, state_file):
    raw = None
    for attempt in range(10):
        try:
            raw = state_file.read_text(encoding="utf-8")
            break
        except FileNotFoundError as exc:
            raise Error("Project is not initialized; run svnwt init") from exc
        except PermissionError:
            if os.name != "nt" or attempt == 9:
                raise
            time.sleep(0.01)
    try:
        state = json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise Error(f"Invalid state file {state_file}: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema") != STATE_SCHEMA:
        raise Error("Unsupported or corrupted state schema; reinitialize with current svnwt version")
    config = Config.from_state(root, state)
    _validate_state(state, config)
    return config, state


def _lock_timeout(timeout):
    if timeout is not None:
        return max(0.0, float(timeout))
    raw = os.environ.get("SVNWT_LOCK_TIMEOUT")
    if raw is None or not raw.strip():
        return DEFAULT_LOCK_TIMEOUT
    try:
        return max(0.0, float(raw))
    except ValueError as exc:
        raise Error(f"Invalid SVNWT_LOCK_TIMEOUT: {raw}") from exc


@contextmanager
def _acquire_file_lock(path, label, timeout=None):
    wait = _lock_timeout(timeout)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    fd = os.open(str(path), flags, 0o600)
    locked = False
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if not isinstance(exc, (BlockingIOError, PermissionError)) and exc.errno not in _LOCK_CONTENTION_ERRNOS:
                    raise Error(f"Cannot lock {label}: {exc}") from exc
                if time.monotonic() >= deadline:
                    raise Error(
                        f"Timed out waiting for {label} lock after {wait:.1f}s; another svnwt write operation is in progress"
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


@contextmanager
def phase(message):
    started = time.monotonic()
    print(f"[svnwt] {message} ...", file=sys.stderr, flush=True)
    try:
        yield
    except BaseException:
        print(f"[svnwt] failed after {time.monotonic() - started:.1f}s: {message}", file=sys.stderr, flush=True)
        raise
    else:
        print(f"[svnwt] done in {time.monotonic() - started:.1f}s: {message}", file=sys.stderr, flush=True)


class Project:
    def __init__(self, config):
        self.config = config
        self.meta = meta_dir(config.root)
        self.repo = self.meta / "repo"
        if is_link(self.repo):
            raise Error("Internal repository must not be a link")
        self.state_file = state_path(self.meta)
        self.locks_dir = self.meta / "locks"

    @classmethod
    def open(cls, root):
        root = _resolve_abs(root)
        meta = meta_dir(root)
        state_file = state_path(meta)
        if not state_file.exists():
            if (meta / "repo").exists():
                raise Error("Incomplete initialization: preserve .svnwt/repo for inspection")
            raise Error("Project is not initialized; run svnwt init")
        config, _ = _read_state_file(root, state_file)
        return cls(config)

    @contextmanager
    def lock(self, *, create_meta=False, timeout=None):
        if create_meta:
            self.meta.mkdir(exist_ok=True)
        elif not state_path(self.meta).exists():
            raise Error("Project is not initialized; run svnwt init")
        with _acquire_file_lock(self.locks_dir / "project.lock", "project", timeout=timeout):
            yield

    @contextmanager
    def workspace_lock(self, name, *, timeout=None):
        if not state_path(self.meta).exists():
            raise Error("Project is not initialized; run svnwt init")
        if name != "svn" and not _valid_worktree_name(name):
            raise Error(f"Unknown workspace: {name}")
        lock_name = "svn.lock" if name == "svn" else f"wt-{name}.lock"
        with _acquire_file_lock(self.locks_dir / lock_name, f"workspace '{name}'", timeout=timeout):
            yield

    def state(self):
        loaded, state = _read_state_file(self.config.root, state_path(self.meta))
        if loaded != self.config:
            raise Error("Project state configuration differs from initialized project")
        return state

    def _matches_source(self, url, repository_uuid):
        return (unquote((url or "").rstrip("/")) == unquote(self.config.url)
                and repository_uuid == self.config.repository_uuid)

    def check_svn_identity(self, path=None):
        target = self.config.svn_path if path is None else path
        identity = svn_api.wc_root_info(target)
        if unquote((identity["url"] or "").rstrip("/")) != unquote(self.config.url):
            raise Error("SVN working copy URL differs from initialized project")
        if identity["repository_uuid"] != self.config.repository_uuid:
            raise Error("SVN working copy repository UUID differs from initialized project")

    def store(self, state):
        save(state_path(self.meta), state)

    def assert_no_git_operation(self, path):
        for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply", "sequencer"):
            pending = Path(git(path, "rev-parse", "--git-path", operation, no_optional_locks=True).decode().strip())
            if not pending.is_absolute():
                pending = path / pending
            if pending.exists():
                raise Error("Finish the existing Git operation before running this command")

    def _validate_manifest(self, commit):
        manifest_path = self.meta / "baselines" / (commit + ".json")
        if not manifest_path.is_file():
            raise Error(f"Missing baseline manifest: {commit}")
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
        except (OSError, ValueError) as exc:
            raise Error(f"Invalid baseline manifest for {commit}: {exc}") from exc
        if not isinstance(data, dict):
            raise Error(f"Invalid baseline manifest for {commit}: expected JSON object")
        if data.get("git_commit") != commit:
            raise Error(f"Invalid baseline manifest for {commit}: git_commit mismatch")
        self._validate_sources(data.get("sources"), commit)
        return data

    def _validate_sources(self, sources, commit):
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
                if not self._matches_source(source["url"], source["repository_uuid"]):
                    raise Error(f"Invalid baseline manifest for {commit}: SVN source identity differs")
            else:
                external = source.get("external")
                if (not isinstance(external, dict) or not isinstance(external.get("definition"), str)
                        or not external["definition"].strip() or not isinstance(external.get("revision_fixed"), bool)):
                    raise Error(f"Invalid baseline manifest for {commit}: invalid external definition at {path}")
        if "." not in paths:
            raise Error(f"Invalid baseline manifest for {commit}: missing root source")

    def _assert_no_nested_git(self):
        for parent, dirs, files in os.walk(self.repo, followlinks=False):
            parent_path = Path(parent)
            for name in (*dirs, *files):
                if name.casefold() == ".git" and not (parent_path == self.repo and name == ".git"):
                    raise Error("SVN symbolic links and nested Git repositories are unsupported")
            dirs[:] = [
                name for name in dirs
                if name.casefold() != ".svn" and not (parent_path == self.repo and name == ".git")
            ]

    def initialize(self):
        if state_path(self.meta).exists():
            state = self.state()
            self.doctor(full=False)
            _hide_dir_on_windows(self.meta)
            return state["baseline"]
        if self.repo.exists():
            raise Error("Incomplete initialization: preserve .svnwt/repo for inspection")
        self.check_svn_identity(self.config.svn_path)
        self.meta.mkdir(exist_ok=True)
        state = {
            "schema": STATE_SCHEMA,
            "svn": {
                "path": self.config.svn_rel,
                "url": self.config.url,
                "repository_uuid": self.config.repository_uuid,
            },
            "worktrees_dir": self.config.worktrees_rel,
            "worktrees": {},
        }
        self.sync(state)
        _hide_dir_on_windows(self.meta)
        return state["baseline"]

    def sync(self, state=None):
        state = self.state() if state is None else state
        existing = state.get("baseline")
        previous = None
        if existing:
            self.check_repo(state)
            previous = self._validate_manifest(existing)
        with phase("Check SVN source revision"):
            remote = svn_api.xml(self.meta, "info", self.config.url + "@").find("entry")
            if remote is None:
                raise Error("Unexpected SVN info output for configured URL")
            revision = remote.attrib["revision"]
            if not self._matches_source(remote.findtext("url"), remote.findtext("repository/uuid")):
                raise Error("Remote SVN source identity differs from initialized project")
        if existing:
            identity = svn_api.info(self.repo)
            if not self._matches_source(identity["url"], identity["repository_uuid"]):
                raise Error("Internal SVN checkout belongs to a different source")
            with phase(f"Incremental SVN update to r{revision}, including externals"):
                svn(self.meta, "update", "-r", revision, str(self.repo) + "@", progress=True)
        else:
            with phase(f"Initial SVN checkout into repo at r{revision}, including externals"):
                svn(self.meta, "checkout", "-r", revision, self.config.url + "@" + revision, str(self.repo), progress=True)
                if (self.repo / ".git").exists():
                    raise Error("SVN source contains a conflicting .git directory")
                init_git(self.repo)
        with phase("Collect source manifest"):
            sources = svn_api.manifest(self.repo, managed_git=True)
            self._validate_sources(sources, f"r{revision}")
            self._assert_no_nested_git()
        with phase("Stage and commit Git baseline"):
            git(self.repo, "add", "--all", "--force", "--", ".", ":(exclude,glob)**/.svn/**")
            raw = git(self.repo, "diff", "--cached", "--raw", "-z", "--no-renames").split(b"\0")
            for index in range(0, len(raw) - 1, 2):
                fields = raw[index][1:].split()
                if len(fields) < 2 or fields[1] not in {b"000000", b"100644", b"100755"}:
                    raise Error("SVN symbolic links and nested Git repositories are unsupported")
            for path in git(self.repo, "ls-files", "-z").split(b"\0"):
                if path and any(part.casefold() in {".svn", ".git"} for part in Path(path.decode("utf-8")).parts):
                    raise Error("Version-control metadata must not be tracked by Git")
            if existing:
                if not git(self.repo, "diff", "--cached", "--name-only") and sources == previous["sources"]:
                    print("[svnwt] Sources unchanged; keeping existing baseline.", file=sys.stderr, flush=True)
                    return existing
            git(self.repo, "commit", "--allow-empty", "-m", f"SVN baseline r{revision}")
        commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        save(self.meta / "baselines" / (commit + ".json"), {"git_commit": commit, "sources": sources})
        state["baseline"] = commit
        self.store(state)
        return commit

    def check_repo(self, state):
        if not (self.repo / ".svn").is_dir() or not (self.repo / ".git").is_dir():
            raise Error("Internal repo must contain both SVN and Git metadata")
        self.assert_no_git_operation(self.repo)
        if git(self.repo, "symbolic-ref", "HEAD", no_optional_locks=True).decode().strip() != "refs/heads/main":
            raise Error("Internal repository must remain on main")
        if git(self.repo, "rev-parse", "HEAD", no_optional_locks=True).decode().strip() != state["baseline"]:
            raise Error("Internal HEAD differs from recorded baseline")
        if git(
            self.repo, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", ".", ":(exclude,glob)**/.svn/**",
            no_optional_locks=True,
        ):
            raise Error("Internal repository was modified; inspect .svnwt/repo before syncing")
        svn_api.assert_clean(self.repo, managed_git=True)

    def workspace(self, name, state=None):
        if name == "svn":
            return self.config.svn_path
        state = self.state() if state is None else state
        entry = state["worktrees"].get(name)
        if not entry:
            raise Error(f"Unknown workspace: {name}")
        return contained(self.config.root, entry["path"])

    def create(self, name):
        state = self.state()
        if not _valid_worktree_name(name):
            raise Error("Use a non-reserved workspace name containing letters, digits, _ or -")
        if name in state["worktrees"]:
            raise Error("Workspace already registered")
        path = self.config.worktrees / name
        contained(self.config.root, path.relative_to(self.config.root))
        if path.exists():
            raise Error("Workspace path already exists")
        branch = "svnwt/" + name
        git(self.repo, "worktree", "add", "-b", branch, str(path), state["baseline"], progress=True)
        state["worktrees"][name] = {"path": path.relative_to(self.config.root).as_posix(), "branch": branch, "base": state["baseline"]}
        self.store(state)

    def remove(self, name):
        path = self.workspace(name)
        if name == "svn":
            raise Error("Cannot remove the configured SVN working copy")
        state = self.state()
        self.assert_no_git_operation(path)
        try:
            git(path, "symbolic-ref", "--quiet", "HEAD", no_optional_locks=True)
        except Error as exc:
            raise Error("Workspace HEAD is detached; switch to or create a branch before removing so commits are preserved") from exc
        if git(path, "status", "--porcelain", "--untracked-files=all", "--ignored", no_optional_locks=True):
            raise Error("Workspace has modified, untracked or ignored files; removal refused")
        hidden = [
            record.decode("utf-8", "replace")
            for record in git(path, "ls-files", "-v", "-z", no_optional_locks=True).split(b"\0")
            if record and not record.startswith(b"H ")
        ]
        if hidden:
            sample = ", ".join(item[2:] if len(item) > 2 else item for item in hidden[:5])
            raise Error(
                f"Workspace has assume-unchanged/skip-worktree or special index entries ({sample}); "
                f"clear index flags before removing"
            )
        git(self.repo, "worktree", "remove", str(path), progress=True)
        del state["worktrees"][name]
        self.store(state)

    def effective_base(self, name, state=None):
        state = self.state() if state is None else state
        entry = state["worktrees"][name]
        recorded = entry["base"]
        root = self.workspace(name, state)
        try:
            git(root, "merge-base", "--is-ancestor", recorded, "HEAD", no_optional_locks=True)
        except Error as exc:
            raise Error(
                f"Workspace history diverged from recorded base {recorded[:12]}; pass --base <commit> to choose a comparison point"
            ) from exc
        latest = state["baseline"]
        if recorded == latest:
            return recorded
        candidates = [
            line.strip()
            for line in git(root, "merge-base", "--all", "HEAD", latest, no_optional_locks=True).decode().splitlines()
            if line.strip()
        ]
        if len(candidates) > 1:
            raise Error(
                "Multiple merge-bases found between HEAD and baseline; pass --base <commit> to choose a comparison point"
            )
        if not candidates or candidates[0] == recorded:
            return recorded
        merged = candidates[0]
        try:
            git(root, "merge-base", "--is-ancestor", recorded, merged, no_optional_locks=True)
        except Error:
            return recorded
        try:
            self._validate_manifest(merged)
        except Error as exc:
            raise Error(
                f"Baseline manifest for merged base {merged[:12]} is missing or corrupted ({exc}); "
                f"run 'svnwt doctor' or pass --base <commit> to choose a comparison point"
            ) from exc
        return merged

    def update(self, name, *, sync=False):
        path = self.workspace(name)
        if name == "svn":
            raise Error("Use native svn update for the configured SVN working copy")
        state = self.state()
        if git(path, "status", "--porcelain", "--untracked-files=all", no_optional_locks=True):
            raise Error("Commit or preserve local changes before updating a worktree")
        self.assert_no_git_operation(path)
        base = state["worktrees"][name]["base"]
        try:
            git(path, "merge-base", "--is-ancestor", base, "HEAD", no_optional_locks=True)
        except Error as exc:
            raise Error(f"Workspace history diverged from recorded base {base[:12]}; reconcile manually before updating") from exc
        if sync:
            self.sync(state)
        ignored = [
            p.decode("utf-8")
            for p in git(
                path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", no_optional_locks=True
            ).split(b"\0")
            if p
        ]
        if ignored:
            merge_base = git(path, "merge-base", "HEAD", state["baseline"], no_optional_locks=True).decode().strip()
            incoming = [
                p.decode("utf-8")
                for p in git(
                    path, "diff", "--name-only", "--diff-filter=AMCR", "-z", merge_base, state["baseline"],
                    no_optional_locks=True,
                ).split(b"\0")
                if p
            ]
            conflict = find_path_conflict(ignored, incoming, ignore_case=is_case_insensitive(path))
            if conflict is not None:
                raise Error(f"Baseline update would overwrite local ignored file: {conflict}")
        try:
            git(
                path, "merge", "--commit", "--no-squash", "--ff", "--no-edit", "--no-overwrite-ignore", "--progress",
                state["baseline"], progress=True,
            )
        except Error as exc:
            merge_head = Path(git(path, "rev-parse", "--git-path", "MERGE_HEAD", no_optional_locks=True).decode().strip())
            if not merge_head.is_absolute():
                merge_head = path / merge_head
            if merge_head.exists():
                raise Error(
                    f"Baseline merge stopped with conflicts in {path}; resolve conflicts and run 'git commit' "
                    f"(or run 'git merge --abort' to cancel)"
                ) from exc
            raise Error(f"Baseline merge failed; base was not advanced: {exc.summary or str(exc)}") from exc
        self.assert_no_git_operation(path)
        try:
            git(path, "merge-base", "--is-ancestor", state["baseline"], "HEAD", no_optional_locks=True)
        except Error as exc:
            raise Error(
                f"Baseline merge completed without integrating {state['baseline'][:12]} into HEAD; base was not advanced"
            ) from exc
        state["worktrees"][name]["base"] = state["baseline"]
        self.store(state)

    def doctor(self, *, full=True):
        state = self.state()
        self.check_repo(state)
        if full:
            git(self.repo, "fsck", "--no-reflogs", "--progress", progress=True, no_optional_locks=True)
        commits = {state["baseline"], *(entry["base"] for entry in state["worktrees"].values())}
        if full:
            chain = git(
                self.repo, "rev-list", "--first-parent", state["baseline"], no_optional_locks=True
            ).decode().splitlines()
            commits.update(line.strip() for line in chain if line.strip())
        for commit in sorted(commits):
            git(self.repo, "cat-file", "-e", commit + "^{commit}", no_optional_locks=True)
            self._validate_manifest(commit)
        for name in state["worktrees"]:
            path = self.workspace(name, state)
            common = Path(
                git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", no_optional_locks=True).decode().strip()
            )
            if common.resolve() != (self.repo / ".git").resolve():
                raise Error(f"Worktree belongs to another repository: {name}")
        self.check_svn_identity(self.config.svn_path)
        return {"ok": True, "worktrees": len(state["worktrees"])}
