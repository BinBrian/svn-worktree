"""SVN-to-Git source verification, Git target checks and native cherry-pick transfer."""

from pathlib import Path
import re
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from . import svn as svn_api
from .config import contained
from .delta import FileDelta
from .files import (
    find_disk_case_collision, find_ignored_path_conflict, is_case_insensitive, parent_paths, text_change,
    unmerged_paths,
)
from .process import Error, blobs, chunk_args, decode_output, git, git_capture, phase
from .transfer import GroupResult

_TRANSFER_COMMIT_SUBJECT = "svnwt transfer from svn"
_EXPECTED_CONFLICT_RE = re.compile(
    r"^error: could not apply ([0-9a-f]+)\.\.\. " + re.escape(_TRANSFER_COMMIT_SUBJECT) + r"$"
)


def verify_svn_source(
    repo: Path,
    svn_path: Path,
    deltas: List[FileDelta],
    owners: Dict[str, str],
    manifest: dict,
) -> Dict[str, str]:
    """Verify SVN source identity, External topology, and affected-file BASE bytes against baseline R.

    Returns `{rel_path: mode_str}` for paths present in `baseline` so file modes (e.g. 100755)
    are preserved when building the transfer commit on top of `baseline`.
    """
    baseline = manifest["git_commit"]
    expected = {entry["path"]: entry for entry in manifest["sources"]}
    used_owners = {"."}
    for delta in deltas:
        owner = owners[delta.path]
        used_owners.add(owner)
        expected_owner = svn_api.longest_owner(delta.path, expected)
        if expected_owner != owner:
            raise Error(
                f"SVN source topology differs from current baseline at '{delta.path}': "
                f"baseline expects '{expected_owner}', SVN resolves to '{owner}'"
            )
    for owner in sorted(used_owners):
        if owner not in expected:
            raise Error(f"SVN external '{owner}' is not in current baseline; run 'svnwt sync' first")
        reference = expected[owner]
        try:
            actual = svn_api.wc_root_info(svn_path / owner)
        except (Error, OSError, ValueError) as exc:
            raise Error(f"Cannot verify SVN source identity at '{owner}': {exc}") from exc
        if not actual.get("url") or not actual.get("repository_uuid"):
            raise Error(f"Cannot verify SVN source identity at '{owner}'")
        mismatch = svn_api.identity_mismatch(
            actual["url"], actual["repository_uuid"], reference["url"], reference["repository_uuid"]
        )
        if mismatch:
            if owner == ".":
                raise Error(f"SVN working copy {mismatch} differs from current baseline")
            raise Error(f"SVN external identity mismatch at '{owner}': {mismatch} differs from current baseline")

    query_paths = set()
    for delta in deltas:
        query_paths.add(delta.path)
        query_paths.update(parent_paths(delta.path))

    entries = {}
    for chunk in chunk_args(sorted(query_paths)):
        raw = git(repo, "ls-tree", "-z", baseline, "--", *chunk, no_optional_locks=True)
        for record in raw.split(b"\0"):
            if not record or b"\t" not in record:
                continue
            meta, path_bytes = record.split(b"\t", 1)
            fields = meta.split()
            if len(fields) < 3:
                continue
            mode = fields[0].decode("ascii", "replace")
            kind = fields[1].decode("ascii", "replace")
            oid = fields[2].decode("ascii", "replace")
            entries[path_bytes.decode("utf-8", "replace")] = (kind, mode, oid)

    blob_oids = [
        entries[delta.path][2]
        for delta in deltas
        if delta.before is not None and delta.path in entries and entries[delta.path][0] == "blob"
    ]
    fetched = blobs(repo, blob_oids) if blob_oids else {}

    mismatched = []
    base_modes = {}
    for delta in deltas:
        if any((anc := entries.get(parent)) is not None and anc[0] != "tree" for parent in parent_paths(delta.path)):
            mismatched.append(delta.path)
            continue
        entry = entries.get(delta.path)
        if delta.before is None:
            if entry is not None:
                mismatched.append(delta.path)
        else:
            if entry is None or entry[0] != "blob" or fetched[entry[2]] != delta.before:
                mismatched.append(delta.path)
            else:
                base_modes[delta.path] = entry[1]

    if mismatched:
        sample = ", ".join(sorted(mismatched)[:5])
        raise Error(
            f"SVN source BASE differs from current baseline ({baseline[:12]}) for: {sample}; "
            f"run 'svnwt sync' (and 'svnwt update <worktree>' if targeting an existing worktree) first"
        )
    return base_modes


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
    collision = find_disk_case_collision(root, files)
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


def check_target(root: Path, files: List[str]) -> Optional[str]:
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

    ignored = find_ignored_path_conflict(root, files)
    if ignored is not None:
        return f"error: {ignored}: transfer would overwrite a local ignored file in the target worktree"

    return _validate_git_target_text_files(root, files)


def _diagnostics(result) -> str:
    return "\n".join(decode_output(stream).strip() for stream in (result.stderr, result.stdout) if stream.strip())


def _is_expected_conflict_line(line: str, commit_oid: str) -> bool:
    match = _EXPECTED_CONFLICT_RE.match(line)
    return bool(match and commit_oid.startswith(match.group(1)))


def _build_transfer_commit(
    repo: Path, meta_dir: Path, baseline: str, deltas: List[FileDelta], base_modes: Dict[str, str]
) -> str:
    with tempfile.TemporaryDirectory(dir=meta_dir, prefix="idx-") as tmp_dir:
        tmp_index = Path(tmp_dir) / "index"
        idx_env = {"GIT_INDEX_FILE": str(tmp_index)}
        git(repo, "read-tree", baseline, extra_env=idx_env)

        oid_by_content: Dict[bytes, str] = {}
        cacheinfo_entries: List[Tuple[str, str, str]] = []
        removed_paths: List[str] = []
        for delta in deltas:
            if delta.after is None:
                removed_paths.append(delta.path)
            else:
                oid = oid_by_content.get(delta.after)
                if oid is None:
                    oid = git(repo, "hash-object", "-w", "--stdin", data=delta.after).decode().strip()
                    oid_by_content[delta.after] = oid
                mode = base_modes.get(delta.path, "100644")
                cacheinfo_entries.append((mode, oid, delta.path))

        batch_args: List[str] = []
        batch_chars = 0
        for mode, oid, rel in cacheinfo_entries:
            entry_args = ["--cacheinfo", mode, oid, rel]
            entry_chars = sum(len(a) + 1 for a in entry_args)
            if batch_args and (len(batch_args) >= 120 or batch_chars + entry_chars > 12000):
                git(repo, "update-index", "--add", *batch_args, extra_env=idx_env)
                batch_args, batch_chars = [], 0
            batch_args.extend(entry_args)
            batch_chars += entry_chars
        if batch_args:
            git(repo, "update-index", "--add", *batch_args, extra_env=idx_env)

        for chunk in chunk_args(removed_paths):
            git(repo, "update-index", "--force-remove", "--", *chunk, extra_env=idx_env)

        tree_oid = git(repo, "write-tree", extra_env=idx_env).decode().strip()
        commit_oid = git(
            repo, "commit-tree", tree_oid, "-p", baseline, "-m", _TRANSFER_COMMIT_SUBJECT,
            extra_env=idx_env,
        ).decode().strip()
    return commit_oid


def apply_group(
    repo: Path,
    meta_dir: Path,
    root: Path,
    deltas: List[FileDelta],
    baseline: str,
    base_modes: Dict[str, str],
    files: List[str],
    group: GroupResult,
) -> None:
    # The temporary index writes objects into the shared repository.
    commit_oid = _build_transfer_commit(repo, meta_dir, baseline, deltas, base_modes)
    with phase(f"Apply {len(files)} changed files via Git cherry-pick"):
        # merge.renames alone can still redirect exact renames under ort.
        # Disable directory relocation explicitly, including local config overrides.
        res = git_capture(
            root, "-c", "merge.renames=false", "-c", "merge.directoryRenames=false",
            "cherry-pick", "--no-commit", "--strategy=recursive", "-Xno-renames", commit_oid,
            extra_env={"LC_ALL": "C", "LANG": "C"}, progress=True,
        )
    # If index inspection fails, retain the original native diagnostic.
    diagnostics = _diagnostics(res)
    try:
        after = unmerged_paths(root)
        for path, stages in after.items():
            group.record_conflict(path, _git_conflict_type_from_stages(stages))
        # Identical edits may already be in HEAD, so a subset is legitimate.
        unexpected = (_staged_paths(root) | set(after)).difference(files)
    except (Exception, KeyboardInterrupt):
        if res.returncode:
            group.add_reason(diagnostics or f"git cherry-pick exited with code {res.returncode}")
        raise
    errors = any(
        line.lstrip().startswith(("fatal:", "error:", "BUG:"))
        and not _is_expected_conflict_line(line.lstrip(), commit_oid)
        for line in diagnostics.splitlines()
    )
    native_conflict = after and res.returncode == 1 and not errors
    if (errors or res.returncode or after) and (unexpected or not native_conflict):
        group.add_reason(diagnostics or f"Unexpected git cherry-pick result (exit {res.returncode})")
    if unexpected:
        group.add_reason("Unexpected paths outside the transfer: " + ", ".join(sorted(unexpected)))
