"""Cross-process project and workspace locks."""
from contextlib import contextmanager
import errno
import os
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .config import Project, valid_worktree_name
from .process import Error

DEFAULT_LOCK_TIMEOUT = 30.0
_LOCK_CONTENTION_ERRNOS = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN), 36}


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
def project_lock(project: Project, *, create_meta: bool = False, timeout=None):
    if create_meta:
        project.meta.mkdir(exist_ok=True)
    elif not project.state_file.exists():
        raise Error("Project is not initialized; run svnwt init")
    with _acquire_file_lock(project.locks_dir / "project.lock", "project", timeout=timeout):
        yield


@contextmanager
def workspace_lock(project: Project, name: str, *, timeout=None):
    if not project.state_file.exists():
        raise Error("Project is not initialized; run svnwt init")
    if name != "svn" and not valid_worktree_name(name):
        raise Error(f"Unknown workspace: {name}")
    lock_name = "svn.lock" if name == "svn" else f"wt-{name}.lock"
    with _acquire_file_lock(project.locks_dir / lock_name, f"workspace '{name}'", timeout=timeout):
        yield
