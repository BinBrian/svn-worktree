"""Read selected native changes once, independent of the destination."""
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import svn as svn_api
from .config import contained
from .files import PathSelection, hidden_index_flags, is_case_insensitive, text_change, unmerged_paths
from .process import Error, blobs, git


@dataclass(frozen=True)
class FileDelta:
    path: str
    before: Optional[bytes]
    after: Optional[bytes]


def _read_files(root: Path, paths: List[str]) -> Dict[str, bytes]:
    files = {}
    for relative in paths:
        path = contained(root, relative)
        for parent in path.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                raise Error(f"Parent path is not a directory: {relative}")
        if path.is_file():
            files[relative] = path.read_bytes()
        elif path.exists():
            raise Error(f"Expected a file path: {relative}")
    return files


def _selection(root: Path, paths) -> Tuple[str, ...]:
    selected = PathSelection(paths).paths
    for path in selected:
        contained(root, path)
    return selected


def svn_delta(root: Path, paths=()) -> Tuple[List[FileDelta], Dict[str, str]]:
    owners: Dict[str, str] = {}
    before, after = svn_api.local_changes(root, _selection(root, paths), owners=owners)
    deltas = []
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old != new:
            text_change(old, new)
            deltas.append(FileDelta(path, old, new))
    return deltas, owners


def git_delta(root: Path, reference: str, paths=()) -> Tuple[List[FileDelta], Tuple[str, ...]]:
    selected = _selection(root, paths)
    # The same literal scope must reach index guards and both diff-index calls.
    prefix = ":(icase,literal)" if selected and is_case_insensitive(root) else ":(literal)"
    selectors = tuple(prefix + path for path in selected)
    if unmerged_paths(root, selectors):
        raise Error("Unmerged Git paths are unsupported")
    # Check hidden index flags BEFORE diff-index so assume-unchanged edits cannot silently vanish.
    hidden_flagged = hidden_index_flags(root, selectors)
    if hidden_flagged:
        sample = ", ".join(hidden_flagged[:5])
        raise Error(
            f"Source paths with assume-unchanged or skip-worktree index flags are unsupported ({sample}); "
            f"clear index flags on affected source files before extracting"
        )
    raw = git(
        root, "diff-index", "--raw", "-z", "--no-abbrev", "--no-ext-diff", "--no-textconv", "--no-renames",
        reference, "--", *selectors, no_optional_locks=True,
    ).split(b"\0")
    records = []
    for index in range(0, len(raw) - 1, 2):
        fields = raw[index][1:].split()
        if len(fields) != 5 or fields[4] == b"U":
            raise Error("Unmerged Git paths are unsupported")
        old_mode, new_mode, old_oid, new_oid, _ = fields
        allowed_modes = {b"000000", b"100644", b"100755"}
        if old_mode not in allowed_modes or new_mode not in allowed_modes or (
            old_mode != b"000000" and new_mode != b"000000" and old_mode != new_mode
        ) or (old_mode == b"000000" and new_mode not in {b"000000", b"100644"}):
            raise Error("Git mode changes are unsupported")
        relative = raw[index + 1].decode("utf-8")
        contained(root, relative)
        records.append((relative, old_mode, new_mode, old_oid.decode()))
    contents = blobs(root, [old for _, mode, _, old in records if mode != b"000000"])
    working = _read_files(root, [path for path, _, mode, _ in records if mode != b"000000"])
    deltas: List[FileDelta] = []
    for relative, old_mode, new_mode, old_oid in records:
        old = contents[old_oid] if old_mode != b"000000" else None
        if new_mode != b"000000":
            if relative not in working:
                raise Error(f"Source file is missing from working tree: {relative}")
            new = working[relative]
        else:
            new = None
        if old != new:
            text_change(old, new)
            deltas.append(FileDelta(path=relative, before=old, after=new))
    return deltas, selectors
