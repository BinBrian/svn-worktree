from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from urllib.parse import urlsplit

from .process import Error

_MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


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


def contained(root, relative):
    path = Path(relative)
    if path.is_absolute() or not path.parts or any(
        part.casefold() in {"..", ".git", ".svn", ".svnwt"} or ":" in part
        for part in path.parts
    ):
        raise Error(f"Unsafe project path: {relative}")
    candidate = root / path
    if not is_relative_to(_resolve_abs(candidate), _resolve_abs(root)):
        raise Error(f"Path escapes project: {relative}")
    for item in (candidate, *candidate.parents):
        if item == root:
            break
        if is_link(item):
            raise Error(f"Links are unsupported: {item}")
    return candidate


@dataclass
class Config:
    root: Path
    url: str
    svn_path: Path
    worktrees: Path

    @classmethod
    def discover(cls, start=None):
        origin = _resolve_abs(Path.cwd() if start is None else start)
        if origin.is_file():
            origin = origin.parent
        for directory in (origin, *origin.parents):
            candidate = directory / "svnwt.json"
            if candidate.is_file():
                return candidate
        raise Error(f"Config file svnwt.json not found in {origin} or any parent directory")

    @classmethod
    def load(cls, path):
        path = _resolve_abs(path)
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
            if not isinstance(value, dict):
                raise ValueError("Config root must be a JSON object")
            svn_cfg = value["svn"]
            if not isinstance(svn_cfg, dict):
                raise ValueError("svn must be a JSON object")
            url = svn_cfg["url"]
            if "path" not in svn_cfg:
                raise ValueError("svn.path is required (path to your local SVN working copy)")
            raw_path = svn_cfg["path"]
            workspace = value.get("workspace", {})
            if not isinstance(workspace, dict):
                raise ValueError("workspace must be a JSON object")
            if not isinstance(url, str) or not url:
                raise ValueError("svn.url must be a nonempty string")
            if not isinstance(raw_path, str) or not raw_path:
                raise ValueError("svn.path must be a nonempty string")
            if "?" in url or "#" in url:
                raise ValueError("svn.url must not contain query or fragment")
            if "://" not in url:
                raise ValueError("svn.url must contain a valid repository URL")
            parsed = urlsplit(url)
            if "@" in parsed.netloc or parsed.username or parsed.password:
                raise ValueError("svn.url must not contain credentials or userinfo")
            if any(ch.isspace() for ch in parsed.netloc):
                raise ValueError("svn.url must not contain whitespace in host")
            if parsed.scheme not in {"file", "http", "https", "svn", "svn+ssh"}:
                raise ValueError("Unsupported SVN URL scheme")
            if parsed.scheme == "file":
                if ":" in parsed.netloc:
                    raise ValueError("svn.url file:// host must not contain a port")
                if not parsed.path or parsed.path == "/":
                    raise ValueError("svn.url must contain a valid repository path")
            else:
                if not parsed.hostname:
                    raise ValueError("svn.url must contain a valid hostname")
                if parsed.netloc.endswith(":"):
                    raise ValueError("svn.url must contain a valid port")
                port = parsed.port
                if port is not None and port == 0:
                    raise ValueError("svn.url must contain a valid port")
            normalized_url = url.rstrip("/")
            svn_path = contained(path.parent, raw_path)
            worktrees = contained(path.parent, workspace.get("worktrees", "worktrees"))
            if svn_path == path.parent or worktrees == path.parent or (
                is_relative_to(svn_path, worktrees) or is_relative_to(worktrees, svn_path)
            ):
                raise ValueError("Workspace paths must be separate non-root directories")
            return cls(path.parent, normalized_url, svn_path, worktrees)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Error(f"Invalid config {path}: {exc}") from exc
