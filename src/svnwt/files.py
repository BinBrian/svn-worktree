import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from typing import Dict, List, Optional, Tuple

from .config import contained, is_link, is_relative_to
from .process import Error, git


def atomic_write_bytes(path, content):
    if is_link(path):
        raise Error(f"Links are unsupported: {path}")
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


def validate_local_ignore_pattern(pattern):
    if not isinstance(pattern, str):
        raise Error("Ignore pattern must be a string")
    if not pattern.strip():
        raise Error("Ignore pattern must not be empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in pattern):
        raise Error(f"Ignore pattern must be a single line without control characters: {pattern!r}")
    if pattern.lstrip().startswith("#"):
        raise Error(f"Ignore pattern must not start with '#': {pattern!r}")
    if pattern.startswith("!"):
        body = pattern[1:].strip().strip("/")
        parts = [part.casefold() for part in body.replace("\\", "/").split("/") if part]
        if ".svn" in parts or body in {"*", "**", "**/*"}:
            raise Error(f"Local ignore pattern must not un-ignore .svn metadata: {pattern!r}")
    return pattern


def render_git_exclude_content(local_patterns=()):
    lines = [
        "# Managed by svnwt. Do not edit manually; use `svnwt ignore`.",
    ]
    if local_patterns:
        lines.append("")
        lines.append("# [local]")
        lines.extend(local_patterns)
    lines.append("")
    lines.append("# [core]")
    lines.append(".svn/")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def assert_no_nested_vcs(root, *, allow_root_git_file=True, allow_links=True, subject="Worktree"):
    """Refuse removal if nested .git/.svn/.svnwt metadata, disallowed links, or unreadable dirs exist."""
    root_path = Path(root)
    if not allow_links and is_link(root_path):
        raise Error(f"{subject} path is a symbolic link or junction ({root_path}); removal refused")

    def _on_error(exc):
        raise Error(f"Cannot inspect directory while checking {subject.lower()} safety: {exc}") from exc

    for parent, dirs, files in os.walk(root_path, followlinks=False, onerror=_on_error):
        parent_path = Path(parent)
        for name in (*dirs, *files):
            candidate = parent_path / name
            if not allow_links and is_link(candidate):
                rel = candidate.relative_to(root_path).as_posix()
                raise Error(f"{subject} contains a symbolic link or junction ({rel}); removal refused")
            if name.casefold() in {".git", ".svn", ".svnwt"}:
                if (
                    allow_root_git_file
                    and parent_path == root_path
                    and name == ".git"
                    and not is_link(candidate)
                    and candidate.is_file()
                ):
                    continue
                rel = candidate.relative_to(root_path).as_posix()
                raise Error(f"{subject} contains nested version-control metadata ({rel}); removal refused")
        dirs[:] = [name for name in dirs if not is_link(parent_path / name)]


def rmtree_readonly(path):
    """Remove a directory tree, clearing read-only attributes (e.g. SVN db/format on Windows)."""
    target = Path(path)
    if os.name == "nt":
        # SVN creates pristine files beyond MAX_PATH even on machines where
        # Python's normal Win32 calls cannot subsequently unlink those files.
        absolute = os.path.abspath(target)
        if not absolute.startswith(("\\\\?\\", "\\\\.\\")):
            absolute = "\\\\?\\UNC\\" + absolute[2:] if absolute.startswith("\\\\") else "\\\\?\\" + absolute
        target = Path(absolute)
    if not target.exists() and not is_link(target):
        return

    def _on_error(func, failed_path, exc_info):
        error = exc_info[1]
        if os.name != "nt" or not isinstance(error, PermissionError) or func not in (os.unlink, os.remove):
            raise error
        info = os.lstat(failed_path)
        if not stat.S_ISREG(info.st_mode) or is_link(Path(failed_path)) or info.st_mode & stat.S_IWRITE:
            raise error
        os.chmod(failed_path, info.st_mode | stat.S_IWRITE)
        func(failed_path)

    shutil.rmtree(target, onerror=_on_error)


def write_tree(root, files):
    for relative, content in files.items():
        path = contained(root, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def init_git(root):
    git(root, "init", "--initial-branch=main")
    configure_git(root)


def _safe_git_info_path(root, name):
    git_dir = root / ".git"
    info_dir = git_dir / "info"
    target = info_dir / name
    for candidate in (root, git_dir, info_dir, target):
        if is_link(candidate):
            raise Error(f"Links are unsupported in managed Git {name} path: {candidate}")
    if info_dir.exists() and not is_relative_to(info_dir.resolve(), root.resolve()):
        raise Error(f"Managed Git {name} directory escapes repository: {info_dir}")
    return target


def configure_git(root):
    # Keep source .gitattributes from changing snapshot bytes or running filters without overriding user diff/merge.
    attributes = _safe_git_info_path(root, "attributes")
    atomic_write_bytes(
        attributes,
        b"* -text -eol -filter -ident -working-tree-encoding\n",
    )
    exclude = _safe_git_info_path(root, "exclude")
    atomic_write_bytes(exclude, render_git_exclude_content())


def text_change(before, after):
    for content in (before, after):
        if content is not None:
            if b"\0" in content:
                raise Error("Binary changes are not supported in this MVP")
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Error("Only UTF-8 text changes are supported in this MVP") from exc


def changes(before, after):
    result = {}
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old != new:
            text_change(old, new)
            result[path] = (old, new)
    return result


def clear_code(root):
    for path in root.iterdir():
        if path.name == ".git":
            continue
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


class PathSelection:
    """Use the same spelling rules for safety checks and content selection."""

    def __init__(self, paths, *, ignore_case=False):
        self.paths = tuple(Path(path).as_posix() for path in paths)
        self.ignore_case = ignore_case
        self.keys = tuple(self._key(path) for path in self.paths)

    def _key(self, path):
        return path.casefold() if self.ignore_case else path

    def matches(self, relative):
        key = self._key(relative)
        return not self.keys or any(key == path or key.startswith(path + "/") for path in self.keys)

    def overlaps(self, relative):
        key = self._key(relative)
        return self.matches(relative) or any(path.startswith(key + "/") for path in self.keys)


def is_case_insensitive(root, *, is_svn=False):
    if os.name == "nt":
        return True
    if is_svn:
        try:
            return os.path.samefile(root / ".svn", root / ".SVN")
        except OSError:
            return False
    return git(
        root, "config", "--bool", "core.ignorecase", ok=(0, 1), no_optional_locks=True
    ).decode().strip() == "true"


def find_path_conflict(candidates, existing, *, ignore_case=False):
    norm = str.casefold if ignore_case else (lambda value: value)
    exact = set()
    ancestors = set()
    for raw in existing:
        item = norm(raw.rstrip("/"))
        if not item:
            continue
        exact.add(item)
        parent = item
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0]
            if parent in ancestors:
                break
            ancestors.add(parent)
    if not exact:
        return None
    for raw in candidates:
        item = norm(raw.rstrip("/"))
        if not item:
            continue
        if item in exact or item in ancestors:
            return raw
        parent = item
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0]
            if parent in exact:
                return raw
    return None


def _scan_dir_case_map(parent: Path, cache: Dict[Path, Dict[str, List[str]]]) -> Dict[str, List[str]]:
    cached = cache.get(parent)
    if cached is not None:
        return cached
    entries: Dict[str, List[str]] = {}
    try:
        with os.scandir(parent) as it:
            for entry in it:
                entries.setdefault(entry.name.casefold(), []).append(entry.name)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise Error(f"Cannot inspect directory for case collisions: {parent}: {exc}") from exc
    cache[parent] = entries
    return entries


def _find_disk_case_collision(root: Path, rel_paths: List[str]) -> Optional[Tuple[str, str]]:
    cache: Dict[Path, Dict[str, List[str]]] = {}
    for rel in rel_paths:
        parts = Path(rel).parts
        cur_dir = root
        prefix_parts: List[str] = []
        for idx, seg in enumerate(parts):
            entries = _scan_dir_case_map(cur_dir, cache)
            matches = entries.get(seg.casefold(), [])
            if not matches:
                break
            if seg not in matches:
                return "/".join([*prefix_parts, matches[0]]), "/".join([*prefix_parts, seg])
            if len(matches) > 1:
                other = next(name for name in matches if name != seg)
                return "/".join([*prefix_parts, other]), "/".join([*prefix_parts, seg])
            prefix_parts.append(seg)
            cur_dir = cur_dir / seg
            if idx < len(parts) - 1 and not cur_dir.is_dir():
                break
    return None
