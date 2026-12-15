"""Git target checks and native three-way patch application."""

from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .config import contained
from .files import _find_disk_case_collision, is_case_insensitive, text_change
from .process import Error, _decode_output, blobs, chunk_args, git, git_capture
from .project import phase
from .transfer import FileDelta


def _git_unmerged_paths(root) -> Dict[str, Set[str]]:
    raw = git(root, "ls-files", "-u", "-z", no_optional_locks=True)
    result: Dict[str, Set[str]] = {}
    for record in raw.split(b"\0"):
        if record and b"\t" in record:
            meta, path_bytes = record.split(b"\t", 1)
            fields = meta.split()
            stage = fields[2].decode("ascii", "replace") if len(fields) >= 3 else ""
            rel = path_bytes.decode("utf-8", "replace")
            result.setdefault(rel, set()).add(stage)
    return result


def _git_conflict_type_from_stages(stages: Set[str]) -> str:
    if stages == {"2", "3"}:
        return "add_add"
    if stages in ({"1", "2"}, {"1", "3"}):
        return "modify_delete"
    return "content"


def _find_git_target_case_collision(root: Path, files: List[str]) -> Optional[Tuple[str, str]]:
    if not files or not is_case_insensitive(root, is_svn=False):
        return None
    collision = _find_disk_case_collision(root, files)
    if collision is not None:
        return collision
    # Also check Git index casing for all affected directory prefixes and leaf paths
    # (catches index `Folder/keep.txt` when disk directory was renamed to lowercase `folder/`).
    expected_by_fold: Dict[str, List[str]] = {}
    top_segments: Dict[str, str] = {}
    for rel in files:
        parts = rel.split("/")
        top_segments.setdefault(parts[0].casefold(), parts[0])
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            expected_by_fold.setdefault(prefix.casefold(), parts[:depth])
    selectors = [":(icase,literal)" + top_segments[key] for key in sorted(top_segments)]
    for chunk in chunk_args(selectors):
        raw = git(root, "ls-files", "-z", "--", *chunk, no_optional_locks=True)
        for record in raw.split(b"\0"):
            if not record:
                continue
            tracked = record.decode("utf-8", "replace")
            t_parts = tracked.split("/")
            for depth in range(1, len(t_parts) + 1):
                t_prefix = "/".join(t_parts[:depth])
                expected_parts = expected_by_fold.get(t_prefix.casefold())
                if expected_parts is not None and t_parts[:depth] != expected_parts:
                    return t_prefix, "/".join(expected_parts)
    return None


def _inject_git_blobs(repo_root, deltas: List[FileDelta]):
    seen: Set[bytes] = set()
    for delta in deltas:
        content = delta.before
        if content is None or content in seen:
            continue
        seen.add(content)
        git(repo_root, "hash-object", "-w", "--stdin", data=content)


def _find_hidden_index_targets(root: Path, files: List[str]) -> Tuple[List[str], List[str]]:
    if not files:
        return [], []
    selectors = [":(literal)" + rel for rel in files]
    flagged = set()
    missing_tracked = set()
    for chunk in chunk_args(selectors):
        raw = git(root, "ls-files", "-v", "-z", "--", *chunk, no_optional_locks=True)
        for record in raw.split(b"\0"):
            if not record or len(record) < 3:
                continue
            tag = chr(record[0])
            rel = record[2:].decode("utf-8", "replace")
            if tag != "H":
                flagged.add(rel)
            elif not (root / Path(rel)).is_file():
                missing_tracked.add(rel)
    return sorted(flagged), sorted(missing_tracked)


def _find_target_obstructions(root: Path, files: List[str]) -> Tuple[List[str], List[str]]:
    parent_obstructed = []
    dir_obstructed = []
    for rel in files:
        path = contained(root, rel)
        blocked_parent = False
        for parent in path.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                parent_obstructed.append(rel)
                blocked_parent = True
                break
        if not blocked_parent and path.exists() and path.is_dir():
            dir_obstructed.append(rel)
    return sorted(set(parent_obstructed)), sorted(set(dir_obstructed))


def _validate_git_target_text_files(root: Path, files: List[str]) -> Optional[str]:
    if not files:
        return None
    for rel in files:
        target_path = contained(root, rel)
        if target_path.is_file():
            try:
                text_change(target_path.read_bytes(), None)
            except Error as exc:
                return f"error: {rel}: {exc}"
    selectors = [":(literal)" + rel for rel in files]
    oid_to_paths: Dict[str, List[str]] = {}
    for chunk in chunk_args(selectors):
        raw = git(root, "ls-files", "-s", "-z", "--", *chunk, no_optional_locks=True)
        for record in raw.split(b"\0"):
            if not record or b"\t" not in record:
                continue
            meta, path_bytes = record.split(b"\t", 1)
            fields = meta.split()
            if len(fields) < 2:
                continue
            mode, oid = fields[0], fields[1].decode("ascii", "replace")
            rel = path_bytes.decode("utf-8", "replace")
            if mode not in {b"100644", b"100755"}:
                return f"error: {rel}: target index entry has unsupported mode {mode.decode('ascii', 'replace')}"
            oid_to_paths.setdefault(oid, []).append(rel)
    if oid_to_paths:
        fetched = blobs(root, list(oid_to_paths.keys()))
        for oid, rels in oid_to_paths.items():
            try:
                text_change(fetched[oid], None)
            except Error as exc:
                return f"error: {rels[0]}: {exc}"
    return None


def _git_target_issue(root, files):
    case_collision = _find_git_target_case_collision(root, files)
    if case_collision is not None:
        actual_rel, expected_rel = case_collision
        return f"error: case-alias collision in target worktree: '{actual_rel}' vs '{expected_rel}'"

    parent_obstructions, dir_obstructions = _find_target_obstructions(root, files)
    if parent_obstructions:
        sample = ", ".join(parent_obstructions[:5])
        return f"error: {sample}: parent path is obstructed by a non-directory in the target worktree"
    if dir_obstructions:
        sample = ", ".join(dir_obstructions[:5])
        return f"error: {sample}: target path is obstructed by a directory in the target worktree"

    hidden_flagged, missing_tracked = _find_hidden_index_targets(root, files)
    if hidden_flagged:
        sample = ", ".join(hidden_flagged[:5])
        return (
            f"error: {sample}: has assume-unchanged, skip-worktree, or unmerged index state "
            f"(clear index flags or resolve conflicts on affected target files before retrying)"
        )

    if missing_tracked:
        sample = ", ".join(missing_tracked[:5])
        return (
            f"error: {sample}: deleted in working tree "
            f"(stage or commit the deletion in the target worktree before retrying)"
        )

    return _validate_git_target_text_files(root, files)


def _diagnostics(result):
    return "\n".join(_decode_output(stream).strip() for stream in (result.stderr, result.stdout) if stream.strip())


def _refresh_index(root):
    # --unmerged leaves unrelated conflicts alone. Avoid -q, which can mask lock failures.
    result = git_capture(root, "update-index", "--unmerged", "--refresh", extra_env={"LC_ALL": "C", "LANG": "C"})
    lines = result.stdout.splitlines()
    if not result.returncode or (
        result.returncode == 1 and not result.stderr and lines
        and all(line.endswith(b": needs update") for line in lines)
    ):
        return None
    detail = _diagnostics(result)
    return f"git update-index failed ({result.returncode}): {detail}"


def apply_to_worktree(project, root, patch, deltas, transfer):
    files = transfer.files
    group = transfer.prepare(".", files)
    transfer.current = group
    issue = _git_target_issue(root, files)
    if issue:
        transfer.fail(issue)
        return
    if transfer.dry_run:
        transfer.finish(group)
        return

    before_unmerged = set(_git_unmerged_paths(root))
    try:
        issue = _refresh_index(root)
    except (Error, OSError, ValueError) as exc:
        transfer.fail(exc)
        return
    if issue:
        transfer.fail(issue)
        return
    _inject_git_blobs(project.repo, deltas)
    transfer.begin(group)
    with phase(f"Apply {len(files)} changed files via Git 3-way merge"):
        res = git_capture(
            root, "apply", "--3way", "--whitespace=nowarn", "-",
            data=patch, extra_env={"LC_ALL": "C", "LANG": "C"}, progress=True,
        )
    # Save diagnostics before querying the index: the query itself may fail.
    diagnostics = _diagnostics(res)
    if res.returncode:
        group.reason = diagnostics or f"git apply exited with code {res.returncode}"
    after = _git_unmerged_paths(root)
    new_conflicts = set(after) - before_unmerged
    for path in sorted(new_conflicts):
        group.conflicts.append({"path": path, "type": _git_conflict_type_from_stages(after[path])})
    errors = any(line.lstrip().startswith(("fatal:", "error:", "BUG:")) for line in diagnostics.splitlines())
    if new_conflicts and res.returncode == 1 and not errors and new_conflicts.issubset(files):
        group.reason = None
    elif errors or res.returncode or group.conflicts:
        group.reason = diagnostics or f"Unexpected git apply result (exit {res.returncode})"
    transfer.finish(group)
