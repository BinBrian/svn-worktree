"""Git target checks and native cherry-pick transfer on top of baseline R."""

from pathlib import Path
import re
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from .config import contained
from .files import _find_disk_case_collision, find_path_conflict, is_case_insensitive, text_change
from .process import Error, _decode_output, blobs, chunk_args, git, git_capture
from .project import phase
from .transfer import FileDelta

_TRANSFER_COMMIT_SUBJECT = "svnwt transfer from svn"
_EXPECTED_CONFLICT_RE = re.compile(
    r"^error: could not apply ([0-9a-f]+)\.\.\. " + re.escape(_TRANSFER_COMMIT_SUBJECT) + r"$"
)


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


def _staged_paths(root: Path) -> Set[str]:
    raw = git(
        root, "diff", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff",
        "--no-textconv", "HEAD", "--", no_optional_locks=True,
    )
    return {path.decode("utf-8") for path in raw.split(b"\0") if path}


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


def find_baseline_case_collision(repo: Path, baseline: str, files: List[str]) -> Optional[Tuple[str, str]]:
    """Check case-alias collisions against baseline tree R before creating a new worktree."""
    if not files or not is_case_insensitive(repo, is_svn=False):
        return None
    tree_cache: Dict[str, Dict[str, List[str]]] = {}

    def _dir_entries(prefix: str) -> Dict[str, List[str]]:
        cached = tree_cache.get(prefix)
        if cached is not None:
            return cached
        if prefix:
            raw = git(repo, "ls-tree", "-z", baseline, "--", prefix + "/", no_optional_locks=True)
        else:
            raw = git(repo, "ls-tree", "-z", baseline, no_optional_locks=True)
        entries: Dict[str, List[str]] = {}
        for record in raw.split(b"\0"):
            if not record or b"\t" not in record:
                continue
            _, path_bytes = record.split(b"\t", 1)
            rel = path_bytes.decode("utf-8", "replace")
            name = rel.rsplit("/", 1)[-1]
            entries.setdefault(name.casefold(), []).append(name)
        tree_cache[prefix] = entries
        return entries

    for rel in files:
        parts = rel.split("/")
        prefix = ""
        for idx, seg in enumerate(parts):
            matches = _dir_entries(prefix).get(seg.casefold(), [])
            if not matches:
                break
            if seg not in matches:
                actual = f"{prefix}/{matches[0]}" if prefix else matches[0]
                expected = "/".join(parts[:idx + 1])
                return actual, expected
            if len(matches) > 1:
                other = next(name for name in matches if name != seg)
                actual = f"{prefix}/{other}" if prefix else other
                expected = "/".join(parts[:idx + 1])
                return actual, expected
            prefix = f"{prefix}/{seg}" if prefix else seg
    return None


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


def _find_ignored_conflicts(root: Path, files: List[str]) -> Optional[str]:
    if not files:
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
    conflict = find_path_conflict(ignored, files, ignore_case=is_case_insensitive(root, is_svn=False))
    if conflict is not None:
        return f"error: {conflict}: transfer would overwrite a local ignored file in the target worktree"
    return None


def _validate_git_target_text_files(root: Path, files: List[str]) -> Optional[str]:
    if not files:
        return None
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


def _git_target_issue(root: Path, files: List[str]) -> Optional[str]:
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

    ignored_issue = _find_ignored_conflicts(root, files)
    if ignored_issue:
        return ignored_issue

    return _validate_git_target_text_files(root, files)


def _diagnostics(result) -> str:
    return "\n".join(_decode_output(stream).strip() for stream in (result.stderr, result.stdout) if stream.strip())


def _is_expected_conflict_line(line: str, commit_oid: str) -> bool:
    match = _EXPECTED_CONFLICT_RE.match(line)
    return bool(match and commit_oid.startswith(match.group(1)))


def _build_transfer_commit(
    project, baseline: str, deltas: List[FileDelta], base_modes: Dict[str, str]
) -> str:
    with tempfile.TemporaryDirectory(dir=project.meta, prefix="idx-") as tmp_dir:
        tmp_index = Path(tmp_dir) / "index"
        idx_env = {"GIT_INDEX_FILE": str(tmp_index)}
        git(project.repo, "read-tree", baseline, extra_env=idx_env)

        oid_by_content: Dict[bytes, str] = {}
        cacheinfo_entries: List[Tuple[str, str, str]] = []
        removed_paths: List[str] = []
        for delta in deltas:
            if delta.after is None:
                removed_paths.append(delta.path)
            else:
                oid = oid_by_content.get(delta.after)
                if oid is None:
                    oid = git(project.repo, "hash-object", "-w", "--stdin", data=delta.after).decode().strip()
                    oid_by_content[delta.after] = oid
                mode = base_modes.get(delta.path, "100644")
                cacheinfo_entries.append((mode, oid, delta.path))

        batch_args: List[str] = []
        batch_chars = 0
        for mode, oid, rel in cacheinfo_entries:
            entry_args = ["--cacheinfo", mode, oid, rel]
            entry_chars = sum(len(a) + 1 for a in entry_args)
            if batch_args and (len(batch_args) >= 120 or batch_chars + entry_chars > 12000):
                git(project.repo, "update-index", "--add", *batch_args, extra_env=idx_env)
                batch_args, batch_chars = [], 0
            batch_args.extend(entry_args)
            batch_chars += entry_chars
        if batch_args:
            git(project.repo, "update-index", "--add", *batch_args, extra_env=idx_env)

        for chunk in chunk_args(removed_paths):
            git(project.repo, "update-index", "--force-remove", "--", *chunk, extra_env=idx_env)

        tree_oid = git(project.repo, "write-tree", extra_env=idx_env).decode().strip()
        commit_oid = git(
            project.repo, "commit-tree", tree_oid, "-p", baseline, "-m", _TRANSFER_COMMIT_SUBJECT,
            extra_env=idx_env,
        ).decode().strip()
    return commit_oid


def apply_to_worktree(project, root: Path, deltas: List[FileDelta], baseline: str, base_modes: Dict[str, str], transfer):
    files = transfer.files
    # create --from-svn starts the group before creating the worktree.
    group = transfer.current or transfer.prepare(".", files)
    transfer.current = group
    issue = _git_target_issue(root, files)
    if issue:
        transfer.fail(issue)
        return
    if transfer.dry_run:
        transfer.finish(group)
        return

    # The temporary index writes objects into the shared repository.
    transfer.begin(group)
    commit_oid = _build_transfer_commit(project, baseline, deltas, base_modes)
    with phase(f"Apply {len(files)} changed files via Git cherry-pick"):
        # merge.renames alone can still redirect exact renames under ort.
        # Disable directory relocation explicitly, including local config overrides.
        res = git_capture(
            root, "-c", "merge.renames=false", "-c", "merge.directoryRenames=false",
            "cherry-pick", "--no-commit", "--strategy=recursive", "-Xno-renames", commit_oid,
            extra_env={"LC_ALL": "C", "LANG": "C"}, progress=True,
        )
    # Save diagnostics before querying the index: the query itself may fail.
    diagnostics = _diagnostics(res)
    if res.returncode:
        group.reason = diagnostics or f"git cherry-pick exited with code {res.returncode}"
    after = _git_unmerged_paths(root)
    for path in sorted(after):
        group.conflicts.append({"path": path, "type": _git_conflict_type_from_stages(after[path])})
    errors = any(
        line.lstrip().startswith(("fatal:", "error:", "BUG:"))
        and not _is_expected_conflict_line(line.lstrip(), commit_oid)
        for line in diagnostics.splitlines()
    )
    # Identical edits may already be in HEAD, so a subset is legitimate.
    unexpected = (_staged_paths(root) | set(after)).difference(files)
    if unexpected:
        group.add_reason("Unexpected paths outside the transfer: " + ", ".join(sorted(unexpected)))
    elif after and res.returncode == 1 and not errors:
        group.reason = None
    elif errors or res.returncode or group.conflicts:
        group.reason = diagnostics or f"Unexpected git cherry-pick result (exit {res.returncode})"
    transfer.finish(group)
