import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from typing import Dict, List, Optional, Set, Tuple

from .config import Project, is_link, is_relative_to
from .process import Error, chunk_args, git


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


def assert_no_nested_vcs(root):
    """Refuse removal of nested repositories or unreadable directories."""
    root_path = Path(root)

    def _on_error(exc):
        raise Error(f"Cannot inspect directory while checking worktree safety: {exc}") from exc

    for parent, dirs, files in os.walk(root_path, followlinks=False, onerror=_on_error):
        parent_path = Path(parent)
        for name in (*dirs, *files):
            candidate = parent_path / name
            if name.casefold() in {".git", ".svn", ".svnwt"}:
                if (
                    parent_path == root_path
                    and name == ".git"
                    and not is_link(candidate)
                    and candidate.is_file()
                ):
                    continue
                rel = candidate.relative_to(root_path).as_posix()
                raise Error(f"Worktree contains nested version-control metadata ({rel}); removal refused")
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


def init_git(root):
    git(root, "init", "--initial-branch=main")
    configure_git(root)


def safe_git_info_path(root, name):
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
    attributes = safe_git_info_path(root, "attributes")
    atomic_write_bytes(
        attributes,
        b"* -text -eol -filter -ident -working-tree-encoding\n",
    )
    exclude = safe_git_info_path(root, "exclude")
    atomic_write_bytes(exclude, render_git_exclude_content())


def managed_exclude_path(project: Project) -> Path:
    if is_link(project.meta):
        raise Error(f"Links are unsupported in managed Git exclude path: {project.meta}")
    return safe_git_info_path(project.repo, "exclude")


def render_excludes(project: Project, ignores) -> None:
    atomic_write_bytes(managed_exclude_path(project), render_git_exclude_content(ignores))


def assert_excludes_synced(project: Project, ignores) -> None:
    expected = render_git_exclude_content(ignores)
    exclude_path = managed_exclude_path(project)
    actual = exclude_path.read_bytes() if exclude_path.is_file() else None
    if actual != expected:
        raise Error(
            "Managed Git exclude file is out of sync with state.json; "
            "run 'svnwt sync' to re-render exclude rules before continuing"
        )


def text_change(before, after):
    for content in (before, after):
        if content is not None:
            if b"\0" in content:
                raise Error("Binary changes are not supported in this MVP")
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Error("Only UTF-8 text changes are supported in this MVP") from exc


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


def ancestors_top_down(rel_path: str) -> List[str]:
    parts = rel_path.split("/")
    return ["/".join(parts[:depth]) for depth in range(1, len(parts))]


def parent_paths(rel_path: str) -> List[str]:
    return list(reversed(ancestors_top_down(rel_path)))


def path_and_ancestors(rel_path: str) -> List[str]:
    return [rel_path, *parent_paths(rel_path), "."]


def find_path_conflict(candidates, existing, *, ignore_case=False):
    norm = str.casefold if ignore_case else (lambda value: value)
    exact = set()
    ancestors = set()
    for raw in existing:
        item = norm(raw.rstrip("/"))
        if not item:
            continue
        exact.add(item)
        for parent in parent_paths(item):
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
        if any(parent in exact for parent in parent_paths(item)):
            return raw
    return None


def find_ignored_path_conflict(root: Path, incoming: List[str]) -> Optional[str]:
    if not incoming:
        return None
    ignored = [
        p.decode("utf-8", "replace")
        for p in git(
            root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", no_optional_locks=True
        ).split(b"\0")
        if p
    ]
    if not ignored:
        return None
    return find_path_conflict(ignored, incoming, ignore_case=is_case_insensitive(root, is_svn=False))


def unmerged_paths(root: Path, selectors=()) -> Dict[str, Set[str]]:
    result: Dict[str, Set[str]] = {}
    for chunk in chunk_args(selectors) if selectors else [()]:
        raw = git(root, "ls-files", "-u", "-z", "--", *chunk, no_optional_locks=True)
        for record in raw.split(b"\0"):
            if record and b"\t" in record:
                meta, path_bytes = record.split(b"\t", 1)
                fields = meta.split()
                stage = fields[2].decode("ascii", "replace") if len(fields) >= 3 else ""
                rel = path_bytes.decode("utf-8", "replace")
                result.setdefault(rel, set()).add(stage)
    return result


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


def find_disk_case_collision(root: Path, rel_paths: List[str]) -> Optional[Tuple[str, str]]:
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


def hidden_index_flags(root: Path, selectors=()) -> List[str]:
    """Return special index entries within the caller's literal selection."""
    flagged = set()
    for chunk in chunk_args(selectors) if selectors else [()]:
        raw = git(root, "ls-files", "-v", "-z", "--", *chunk, no_optional_locks=True)
        for record in raw.split(b"\0"):
            if record and not record.startswith(b"H "):
                flagged.add(record[2:].decode("utf-8", "replace"))
    return sorted(flagged)


def git_path(repo_or_wt, name):
    path = Path(git(repo_or_wt, "rev-parse", "--git-path", name, no_optional_locks=True).decode().strip())
    return path if path.is_absolute() else repo_or_wt / path


def assert_no_git_operation(path, *, allow=()):
    allowed = set(allow)
    for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply", "sequencer"):
        if operation in allowed:
            continue
        if git_path(path, operation).exists():
            raise Error("Finish the existing Git operation before running this command")
