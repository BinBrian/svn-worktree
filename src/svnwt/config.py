from dataclasses import dataclass
from pathlib import Path
import tomllib
from urllib.parse import urlsplit

from .process import Error


def contained(root, relative):
    path = Path(relative)
    if path.is_absolute() or not path.parts or any(
        part.casefold() in {"..", ".git", ".svn", ".svnwt"} or ":" in part
        for part in path.parts
    ):
        raise Error(f"Unsafe project path: {relative}")
    candidate = root / path
    if not candidate.resolve().is_relative_to(root.resolve()):
        raise Error(f"Path escapes project: {relative}")
    for item in (candidate, *candidate.parents):
        if item == root:
            break
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise Error(f"Links are unsupported: {item}")
    return candidate


@dataclass
class Config:
    root: Path
    url: str
    primary: Path
    worktrees: Path

    @classmethod
    def load(cls, path):
        path = Path(path).resolve()
        try:
            value = tomllib.loads(path.read_text(encoding="utf-8-sig"))
            url = value["svn"]["url"]
            workspace = value.get("workspace", {})
            if not isinstance(workspace, dict):
                raise ValueError("workspace must be a table")
            if not isinstance(url, str) or not url:
                raise ValueError("svn.url must be a nonempty string")
            parsed = urlsplit(url)
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("svn.url must not contain credentials, query or fragment")
            if parsed.scheme not in {"file", "http", "https", "svn", "svn+ssh"}:
                raise ValueError("Unsupported SVN URL scheme")
            normalized_url = url.rstrip("/")
            if "://" not in normalized_url or not urlsplit(normalized_url).path and not urlsplit(normalized_url).netloc:
                raise ValueError("svn.url must contain a valid repository path")
            primary = contained(path.parent, workspace.get("primary", "primary"))
            worktrees = contained(path.parent, workspace.get("worktrees", "worktrees"))
            if primary == path.parent or worktrees == path.parent or (
                primary.is_relative_to(worktrees) or worktrees.is_relative_to(primary)
            ):
                raise ValueError("Workspace paths must be separate non-root directories")
            return cls(path.parent, normalized_url, primary, worktrees)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Error(f"Invalid config {path}: {exc}") from exc
