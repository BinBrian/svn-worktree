"""Extract and verify deltas, then dispatch them to the native target."""

from pathlib import Path
import tempfile
from typing import Dict, List, Optional, Set

from . import git_apply, svn as svn_api, svn_merge
from .config import contained
from .files import PathSelection, changes, clear_code, init_git, is_case_insensitive, text_change, write_tree
from .process import Error, blobs, chunk_args, git
from .transfer import ExtractedDelta, FileDelta, Transfer


def read_files(root, paths):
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


def _find_hidden_index_flags(root: Path, selectors: List[str]) -> List[str]:
    flagged = set()
    chunks = list(chunk_args(selectors)) if selectors else [[]]
    for chunk in chunks:
        raw = git(root, "ls-files", "-v", "-z", "--", *chunk, no_optional_locks=True) if chunk else git(
            root, "ls-files", "-v", "-z", no_optional_locks=True
        )
        for record in raw.split(b"\0"):
            if not record or len(record) < 3:
                continue
            tag = chr(record[0])
            rel = record[2:].decode("utf-8", "replace")
            if tag != "H":
                flagged.add(rel)
    return sorted(flagged)


def extract_deltas(
    project, name, paths=(), base=None, *, include_patch: bool = True, require_aligned_baseline: bool = False
) -> ExtractedDelta:
    paths = PathSelection(paths).paths
    root = project.workspace(name)
    for path in paths:
        contained(root, path)
    if name == "svn":
        if base:
            raise Error("--base only applies to Git worktrees")
        owners = {}
        before, after = svn_api.local_changes(root, paths, owners=owners)
        delta_map = changes(before, after)
        deltas = [FileDelta(path=rel, before=old, after=new) for rel, (old, new) in delta_map.items()]
        return ExtractedDelta(source="svn", deltas=deltas, owners=owners)
    project._assert_registered_worktree(name, root)
    project.assert_no_git_operation(root)
    if require_aligned_baseline:
        if base:
            raise Error("--base is only supported by 'svnwt diff'")
        reference = project.assert_aligned_baseline(name)
    elif base:
        reference = git(
            root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}", no_optional_locks=True
        ).decode().strip()
    else:
        try:
            reference = project.effective_base(name)
        except Error as exc:
            raise Error(f"{exc}; use 'svnwt diff {name} --base <commit>' to choose a comparison point") from exc
    # The same literal scope must reach index guards and both diff-index calls.
    prefix = ":(icase,literal)" if paths and is_case_insensitive(root) else ":(literal)"
    selectors = [prefix + path for path in paths]
    unmerged_raw = git(root, "ls-files", "-u", "-z", "--", *selectors, no_optional_locks=True)
    if any(rec for rec in unmerged_raw.split(b"\0") if rec):
        raise Error("Unmerged Git paths are unsupported")
    # Check hidden index flags BEFORE diff-index so assume-unchanged edits cannot silently vanish.
    hidden_flagged = _find_hidden_index_flags(root, selectors)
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
    working = read_files(root, [path for path, _, mode, _ in records if mode != b"000000"])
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
    raw_patch: Optional[bytes] = None
    if include_patch:
        raw_patch = b""
        if deltas:
            raw_patch = git(
                root, "diff-index", "-p", "--text", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--src-prefix=a/", "--dst-prefix=b/", reference, "--", *selectors, no_optional_locks=True,
            )
            _verify_generated_patch(raw_patch, deltas)
    manifest_commit = reference if require_aligned_baseline else None
    return ExtractedDelta(
        source=name,
        deltas=deltas,
        manifest_commit=manifest_commit,
        raw_patch=raw_patch,
    )


def make_patch_from_deltas(project, deltas: List[FileDelta]) -> bytes:
    if not deltas:
        return b""
    before = {d.path: d.before for d in deltas if d.before is not None}
    after = {d.path: d.after for d in deltas if d.after is not None}
    with tempfile.TemporaryDirectory(dir=project.meta, prefix="diff-") as temp:
        stage = Path(temp)
        init_git(stage)
        write_tree(stage, before)
        git(stage, "add", "--all", "--force", "--", ".")
        git(stage, "commit", "--allow-empty", "-m", "before")
        clear_code(stage)
        write_tree(stage, after)
        git(stage, "add", "--all", "--force", "--", ".")
        patch_bytes = git(
            stage, "diff", "--cached", "--text", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames",
            "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--",
        )
    _verify_generated_patch(patch_bytes, deltas)
    return patch_bytes


def format_patch(project, extracted: ExtractedDelta) -> bytes:
    if not extracted.deltas:
        return b""
    if extracted.raw_patch is not None:
        return extracted.raw_patch
    return make_patch_from_deltas(project, extracted.deltas)


def extract(project, name, paths=(), base=None) -> bytes:
    extracted = extract_deltas(project, name, paths=paths, base=base)
    return format_patch(project, extracted)


def _check_target(project, name, root):
    if name == "svn":
        project.check_svn_identity(root)
        return project.state()["baseline"]
    project._assert_registered_worktree(name, root)
    project.assert_clean_worktree(name, root)
    return project.assert_aligned_baseline(name)


def _validate_delta_paths(root, paths, *, is_svn, case_root=None):
    ignore_case = is_case_insensitive(case_root or root, is_svn=is_svn)
    norm = str.casefold if ignore_case else (lambda value: value)
    norm_to_path: Dict[str, str] = {}
    norm_to_dir: Dict[str, str] = {}
    for relative in paths:
        contained(root, relative)
        key = norm(relative)
        if key in norm_to_path:
            raise Error(
                f"Case-colliding paths in one patch are unsupported on this target: {norm_to_path[key]}, {relative}"
            )
        norm_to_path[key] = relative
        parent = relative
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0]
            pkey = norm(parent)
            prev_dir = norm_to_dir.get(pkey)
            if prev_dir is not None and prev_dir != parent:
                raise Error(
                    f"Case-colliding directory paths in one patch are unsupported on this target: {prev_dir}, {parent}"
                )
            norm_to_dir[pkey] = parent
    for relative in paths:
        parent = norm(relative)
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0]
            if parent in norm_to_path:
                raise Error(f"File/directory type replacement in one patch is unsupported: {norm_to_path[parent]}")


def _unquote_git_c_path(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    escapes = {
        ord("a"): 7, ord("b"): 8, ord("f"): 12, ord("n"): 10,
        ord("r"): 13, ord("t"): 9, ord("v"): 11, ord("\\"): 92, ord('"'): 34,
    }
    while i < n:
        if raw[i] == 92 and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if i + 3 < n and all(48 <= raw[i + k] <= 55 for k in (1, 2, 3)):
                out.append(int(raw[i + 1:i + 4], 8))
                i += 4
                continue
        out.append(raw[i])
        i += 1
    return out.decode("utf-8", "replace")


def _parse_diff_git_path(line: bytes) -> Optional[str]:
    rest = line[len(b"diff --git "):]
    if (len(rest) - 1) % 2 != 0:
        return None
    half = (len(rest) - 1) // 2
    if rest[half:half + 1] != b" ":
        return None
    left, right = rest[:half], rest[half + 1:]
    if left.startswith(b"a/") and right.startswith(b"b/") and left[2:] == right[2:]:
        return left[2:].decode("utf-8", "replace")
    if left.startswith(b'"a/') and left.endswith(b'"') and right.startswith(b'"b/') and right.endswith(b'"'):
        if left[3:-1] == right[3:-1]:
            return _unquote_git_c_path(left[3:-1])
    return None


def _split_patch_lines(patch: bytes) -> List[bytes]:
    raw_lines = patch.split(b"\n")
    if raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()
    return [line[:-1] if line.endswith(b"\r") else line for line in raw_lines]


def _verify_generated_patch(patch: bytes, deltas: List[FileDelta]):
    if not deltas:
        return
    if not patch:
        missing = ", ".join(sorted(d.path for d in deltas))
        raise Error(f"Generated patch is empty; missing expected delta(s): {missing}")
    lines = _validate_raw_patch(patch)
    expected = {d.path: d for d in deltas}
    seen_paths: Set[str] = set()
    has_hunk: Set[str] = set()
    has_new_file: Set[str] = set()
    has_deleted_file: Set[str] = set()
    current_path: Optional[str] = None
    for line in lines:
        if line.startswith(b"diff --git "):
            current_path = _parse_diff_git_path(line)
            if current_path is None:
                raise Error(f"Generated patch contains an unparseable diff header: {line.decode('utf-8', 'replace')}")
            seen_paths.add(current_path)
        elif current_path is not None:
            if line.startswith(b"@@ "):
                has_hunk.add(current_path)
            elif line.startswith(b"new file mode "):
                has_new_file.add(current_path)
            elif line.startswith(b"deleted file mode "):
                has_deleted_file.add(current_path)
    missing = sorted(set(expected) - seen_paths)
    if missing:
        raise Error(f"Generated patch is missing expected delta(s): {', '.join(missing)}")
    extra = sorted(seen_paths - set(expected))
    if extra:
        raise Error(f"Generated patch contains unexpected delta(s): {', '.join(extra)}")
    for path, delta in expected.items():
        needs_hunk = (
            (delta.before is not None and delta.after is not None)
            or (delta.before is None and bool(delta.after))
            or (delta.after is None and bool(delta.before))
        )
        if needs_hunk and path not in has_hunk:
            raise Error(f"Generated patch is missing text diff hunks for: {path}")
        if delta.before is None and not delta.after and path not in has_new_file:
            raise Error(f"Generated patch is missing new-file header for: {path}")
        if delta.after is None and not delta.before and path not in has_deleted_file:
            raise Error(f"Generated patch is missing deleted-file header for: {path}")


def _validate_raw_patch(patch: bytes) -> List[bytes]:
    if not patch.startswith(b"diff --git "):
        raise Error("This MVP accepts Git unified patches only")
    blocked = (
        b"GIT binary patch", b"Binary files ", b"Property changes on:",
        b"old mode ", b"new mode ", b"rename from ", b"copy from ",
    )
    lines = _split_patch_lines(patch)
    for line in lines:
        if (
            line.startswith(blocked)
            or (line.startswith(b"new file mode ") and line != b"new file mode 100644")
            or (
                line.startswith(b"deleted file mode ")
                and line not in {b"deleted file mode 100644", b"deleted file mode 100755"}
            )
        ):
            raise Error("Binary, property, mode, rename and copy patches are unsupported")
    return lines


def _validate_merge_pair(source: str, target: str):
    if source == target:
        raise Error("Source and target must differ")
    if source != "svn" and target != "svn":
        raise Error(
            f"Direct worktree-to-worktree merge is unsupported ({source} -> {target}); "
            f"use native Git (e.g. 'git merge svnwt/{source}' or 'git cherry-pick') inside the target worktree, "
            f"or 'svnwt diff {source}' to export uncommitted changes"
        )


def validate_merge_args(source: str, target: str, *, force: bool = False):
    _validate_merge_pair(source, target)
    if force and target != "svn":
        raise Error("--force is only supported when merging into 'svn'")


def merge(project, source: str, target: str, paths=(), dry_run: bool = False, force: bool = False) -> dict:
    validate_merge_args(source, target, force=force)
    root = project.workspace(target)
    baseline = _check_target(project, target, root)
    extracted = extract_deltas(
        project, source, paths=paths, include_patch=False, require_aligned_baseline=(source != "svn")
    )
    files = sorted(d.path for d in extracted.deltas)
    transfer = Transfer(source, target, dry_run, files, force=force)
    if not files:
        return transfer.result()
    try:
        _validate_delta_paths(root, files, is_svn=(target == "svn"))
        if target == "svn":
            svn_merge.merge_to_svn(project, extracted, root, transfer)
        else:
            base_modes = svn_api.verify_source_matches_baseline(project, extracted, baseline)
            git_apply.apply_to_worktree(project, root, extracted.deltas, baseline, base_modes, transfer)
    except (Exception, KeyboardInterrupt) as exc:
        if not transfer.execution_started and not isinstance(exc, KeyboardInterrupt):
            if isinstance(exc, Error) and not getattr(exc, "files", None):
                exc.files = files
            raise
        transfer.fail(exc)
    return transfer.result()


def create_from_svn(project, name: str, *, sync: bool = False, paths=()) -> dict:
    paths = PathSelection(paths).paths
    for path in paths:
        contained(project.config.svn_path, path)
    target_path = project.validate_new_worktree(name)
    if sync:
        project.sync()
    baseline = project.state()["baseline"]
    extracted = extract_deltas(project, "svn", paths=paths, include_patch=False)
    files = sorted(d.path for d in extracted.deltas)
    if not files:
        raise Error("No SVN changes matched; worktree was not created")
    _validate_delta_paths(target_path, files, is_svn=False, case_root=project.repo)
    base_modes = svn_api.verify_source_matches_baseline(project, extracted, baseline)
    case_collision = git_apply.find_baseline_case_collision(project.repo, baseline, files)
    if case_collision is not None:
        actual_rel, expected_rel = case_collision
        raise Error(
            f"Case-alias collision with current baseline: '{actual_rel}' vs '{expected_rel}'; "
            f"worktree was not created"
        )
    transfer = Transfer("svn", name, False, files)
    transfer.begin(transfer.prepare(".", files))
    try:
        project.create(name)
        git_apply.apply_to_worktree(project, target_path, extracted.deltas, baseline, base_modes, transfer)
    except (Exception, KeyboardInterrupt) as exc:
        transfer.fail(exc)
    return {
        **transfer.result(),
        "workspace": name,
        "operation": "create",
        "baseline": baseline,
        "from_svn": True,
    }
