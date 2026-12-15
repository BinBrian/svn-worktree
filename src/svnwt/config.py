from dataclasses import dataclass
import os
from pathlib import Path
import stat

from .process import Error

_MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
STATE_SCHEMA = 4


def is_relative_to(path, other):
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def is_link(path):
    if path.is_symlink():
        return True
    if hasattr(path, "is_junction") and path.is_junction():
        return True
    if os.name == "nt":
        try:
            return getattr(os.lstat(path), "st_reparse_tag", 0) == _MOUNT_POINT_TAG
        except OSError:
            return False
    return False


def _resolve_abs(path):
    resolved = Path(path).resolve()
    if not resolved.is_absolute():
        return Path(os.path.abspath(str(resolved)))
    return resolved


def _reject_json_constant(token):
    raise ValueError(f"Invalid JSON constant: {token}")


def meta_dir(root):
    meta = root / ".svnwt"
    if is_link(meta):
        raise Error("Management directory must not be a link")
    if meta.exists() and not meta.is_dir():
        raise Error(f"Invalid management directory: {meta}")
    return meta


def state_path(meta):
    path = meta / "state.json"
    if is_link(path) or (path.exists() and not path.is_file()):
        raise Error(f"Invalid state file: {path}")
    return path


def contained(root, relative):
    path = Path(relative)
    if path.is_absolute() or path.anchor or not path.parts or any(
        part.casefold() in {"..", ".git", ".svn", ".svnwt"}
        or ":" in part
        or (os.name == "nt" and part[-1] in ". ")
        for part in path.parts
    ):
        raise Error(f"Unsafe project path: {relative}")
    resolved_root = _resolve_abs(root)
    candidate = root / path
    resolved = _resolve_abs(candidate)
    if not is_relative_to(resolved, resolved_root) or resolved == resolved_root:
        raise Error(f"Path escapes project: {relative}")
    if any(part.casefold() in {".git", ".svn", ".svnwt"} for part in resolved.relative_to(resolved_root).parts):
        raise Error(f"Unsafe project path: {relative}")
    for item in (candidate, *candidate.parents):
        if item == root:
            break
        if is_link(item):
            raise Error(f"Links are unsupported: {item}")
    return candidate


def project_path(root, raw_path):
    if not isinstance(raw_path, str) or not raw_path:
        raise Error("Project path must be a nonempty string")
    root = _resolve_abs(root)
    path = Path(raw_path)
    if path.is_absolute():
        if ".." in path.parts:
            raise Error(f"Unsafe project path: {raw_path}")
        parts, cur = [], path
        while _resolve_abs(cur) != root or (is_link(cur) and is_relative_to(_resolve_abs(cur.parent), root)):
            if is_link(cur):
                raise Error(f"Links are unsupported: {cur}")
            if cur.parent == cur:
                raise Error(f"Path escapes project: {raw_path}")
            parts.append(cur.name)
            cur = cur.parent
        path = Path(*reversed(parts))
    return contained(root, path)


def _same_or_ancestor(path, other, root):
    if not other.exists():
        return False
    for item in (path, *path.parents):
        if item == root:
            break
        if item.exists():
            try:
                if os.path.samefile(item, other):
                    return True
            except OSError:
                pass
    return False


def workspace_paths(root, svn_path, worktrees="worktrees"):
    root = _resolve_abs(root)
    svn_dir = project_path(root, svn_path)
    wt_dir = project_path(root, worktrees)
    res_svn, res_wt = _resolve_abs(svn_dir), _resolve_abs(wt_dir)
    if (
        is_relative_to(res_svn, res_wt)
        or is_relative_to(res_wt, res_svn)
        or _same_or_ancestor(wt_dir, svn_dir, root)
        or _same_or_ancestor(svn_dir, wt_dir, root)
    ):
        raise Error("Workspace paths must be separate non-root directories")
    for item in (wt_dir, *wt_dir.parents):
        if item == root:
            break
        if item.exists() and not item.is_dir():
            raise Error(f"Worktrees path is not a directory: {item}")
    return svn_dir, wt_dir


@dataclass
class Config:
    root: Path
    url: str
    repository_uuid: str
    svn_path: Path
    worktrees: Path

    @property
    def svn_rel(self):
        return self.svn_path.relative_to(self.root).as_posix()

    @property
    def worktrees_rel(self):
        return self.worktrees.relative_to(self.root).as_posix()

    @classmethod
    def discover_root(cls, start=None):
        origin = _resolve_abs(Path.cwd() if start is None else start)
        if origin.is_file():
            origin = origin.parent
        for directory in (origin, *origin.parents):
            meta = directory / ".svnwt"
            if meta.exists() or is_link(meta):
                meta_dir(directory)
                return directory
        raise Error(f"Project not found (.svnwt not found in {origin} or any parent directory)")

    @classmethod
    def build(cls, root, url, repository_uuid, svn_path, worktrees="worktrees"):
        root = _resolve_abs(root)
        if not isinstance(url, str) or "://" not in url or any(ch.isspace() for ch in url):
            raise Error("Invalid SVN URL")
        if not isinstance(repository_uuid, str) or not repository_uuid.strip():
            raise Error("Invalid SVN repository UUID")
        svn_dir, wt_dir = workspace_paths(root, svn_path, worktrees)
        return cls(root, url.rstrip("/"), repository_uuid.strip(), svn_dir, wt_dir)

    @classmethod
    def from_state(cls, root, state):
        try:
            svn_cfg = state["svn"]
            raw_path, raw_wt = svn_cfg["path"], state["worktrees_dir"]
            if not isinstance(raw_path, str) or Path(raw_path).is_absolute():
                raise ValueError("svn.path must be a project-relative path")
            if not isinstance(raw_wt, str) or Path(raw_wt).is_absolute():
                raise ValueError("worktrees_dir must be a project-relative path")
            return cls.build(root, svn_cfg["url"], svn_cfg["repository_uuid"], raw_path, raw_wt)
        except (KeyError, TypeError, ValueError) as exc:
            raise Error(f"Invalid project state: {exc}") from exc
