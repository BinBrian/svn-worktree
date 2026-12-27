"""Prepare temporary SVN repositories, apply native merges and verify the result."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from . import svn as svn_api
from .config import contained, is_link
from .delta import FileDelta
from .files import ancestors_top_down, atomic_write_bytes, path_and_ancestors, rmtree_readonly
from .process import Error, check_svn_paths, decode_output, phase, require_svnadmin, svn, svn_capture, svnadmin
from .svn_plan import (
    Action, ForcedAction, PlannedDelta, SvnGroupPlan, assert_zero_properties, plan_groups, to_project_rel,
)
from .transfer import GroupResult, Transfer

_COMMITTED_REV_RE = re.compile(r"Committed revision (\d+)\.")
_SVN_MERGE_NOTIFY_RE = re.compile(r"^([UAGDRC ])([UAGDRC ])([ B])([ C]) (.+)$")
_SVN_CONFLICTS_SUMMARY_RE = re.compile(r"^\s*(Text|Property|Tree) conflicts:\s+(\d+)\s*$")
_SVN_SKIPPED_SUMMARY_RE = re.compile(r"^\s*Skipped paths:\s+(\d+)\s*$")
_SVN_SKIPPED_LINE_RE = re.compile(r"^\s*Skipped\b")


def _peg(value) -> str:
    return str(value) + "@"


def _clean_svn_rel(raw: str) -> str:
    local = raw.replace("\\", "/")
    if local.startswith("./"):
        local = local[2:]
    return local.strip("/")


def _expected_notifications(pd: PlannedDelta) -> Tuple[str, ...]:
    if not pd.native:
        return ()
    if pd.delta.after is None:
        return ("deleted",)
    if pd.merge_r1 is None:
        return ("added",)
    return ("updated", "text_conflicts")


def _batch_svn_add_dirs(wc_path: Path, local_dirs: List[str], env: dict) -> None:
    ordered = sorted(set(local_dirs), key=lambda p: (p.count("/"), p))
    for rel in ordered:
        svn(wc_path, "add", "--depth=empty", "--no-ignore", "--no-auto-props", "--", _peg(rel), extra_env=env)


def _batch_svn_add_files(wc_path: Path, local_files: List[str], env: dict) -> None:
    entries = [(rel, Path(rel)) for rel in sorted(set(local_files))]
    for chunk in svn_api.chunk_entries(entries):
        svn(
            wc_path, "add", "--no-ignore", "--no-auto-props", "--", *(arg for _, arg in chunk),
            extra_env=env,
        )


def _commit_and_expect_rev(wc_path: Path, message: str, expected_rev: int, env: dict) -> None:
    out = decode_output(svn(wc_path, "commit", "-m", message, extra_env=env))
    match = _COMMITTED_REV_RE.search(out)
    if not match or int(match.group(1)) != expected_rev:
        raise Error(
            f"Unexpected temporary SVN repository commit revision (expected r{expected_rev}): {out.strip()}"
        )


def _build_delta_repo(
    tmp_root: Path,
    tag: str,
    deltas_for_merge: List[PlannedDelta],
    versioned_dirs: Set[str],
    env: dict,
) -> str:
    """Create an ephemeral SVN repo with fixed payload/ root so r1 and r2 always exist."""
    repo_dir = tmp_root / f"repo-{tag}"
    wc_dir = tmp_root / f"wc-{tag}"
    svnadmin(tmp_root, "create", str(repo_dir), extra_env=env)
    repo_url = repo_dir.as_uri()
    # Do NOT append '@' to the local checkout destination directory path!
    svn(tmp_root, "checkout", _peg(repo_url), str(wc_dir), extra_env=env)

    payload_root = wc_dir / "payload"
    payload_root.mkdir()

    # r1: always create payload/, versioned parent directory skeletons, and all before-images.
    r1_dirs: Set[str] = set()
    for pd in deltas_for_merge:
        for anc in ancestors_top_down(pd.delta.path):
            if anc in versioned_dirs or pd.merge_r1 is not None:
                r1_dirs.add(anc)
    for rel_dir in sorted(r1_dirs, key=lambda p: (p.count("/"), p)):
        (payload_root / rel_dir).mkdir(parents=True, exist_ok=True)
    for pd in deltas_for_merge:
        if pd.merge_r1 is not None:
            file_path = payload_root / pd.delta.path
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(pd.merge_r1)

    svn(wc_dir, "add", "--no-ignore", "--no-auto-props", "--", _peg("payload"), extra_env=env)
    assert_zero_properties(
        wc_dir,
        ".",
        [
            "payload",
            *(f"payload/{d}" for d in r1_dirs),
            *(f"payload/{pd.delta.path}" for pd in deltas_for_merge if pd.merge_r1 is not None),
        ],
    )
    _commit_and_expect_rev(wc_dir, "r1", 1, env)

    # r2: apply additions, modifications, and file-only deletions (never deleting parent dirs).
    r2_new_dirs: Set[str] = set()
    r2_new_files: List[str] = []
    r2_delete_files: List[str] = []
    for pd in deltas_for_merge:
        rel = pd.delta.path
        target = payload_root / rel
        if pd.delta.after is None:
            r2_delete_files.append(f"payload/{rel}")
        elif pd.merge_r1 is None:
            for anc in ancestors_top_down(rel):
                if anc not in r1_dirs:
                    r2_new_dirs.add(anc)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(pd.delta.after)
            r2_new_files.append(f"payload/{rel}")
        else:
            target.write_bytes(pd.delta.after)

    if r2_new_dirs:
        r2_dir_paths = [f"payload/{d}" for d in r2_new_dirs]
        _batch_svn_add_dirs(wc_dir, r2_dir_paths, env)
        assert_zero_properties(wc_dir, ".", r2_dir_paths)
    if r2_new_files:
        _batch_svn_add_files(wc_dir, r2_new_files, env)
        assert_zero_properties(wc_dir, ".", r2_new_files)
    if r2_delete_files:
        entries = [(p, Path(p)) for p in sorted(set(r2_delete_files))]
        for chunk in svn_api.chunk_entries(entries):
            svn(wc_dir, "delete", "--", *(arg for _, arg in chunk), extra_env=env)

    _commit_and_expect_rev(wc_dir, "r2", 2, env)
    return _peg(repo_url + "/payload")


def _parse_svn_merge_output(result) -> dict:
    """Parse native svn merge stdout/stderr notifications and conflict/skip summaries."""
    text_conflicts_notified: Set[str] = set()
    tree_conflicts_notified: Set[str] = set()
    prop_conflicts_notified: Set[str] = set()
    updated_notified: Set[str] = set()
    added_notified: Set[str] = set()
    replaced_notified: Set[str] = set()
    deleted_notified: Set[str] = set()
    skipped_lines: List[str] = []
    summary_conflicts: Dict[str, int] = {}
    summary_skips = 0

    combined = decode_output(result.stdout) + "\n" + decode_output(result.stderr)
    for raw_line in combined.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line or line.startswith("--- "):
            continue
        m_sum_c = _SVN_CONFLICTS_SUMMARY_RE.match(line)
        if m_sum_c:
            kind, count = m_sum_c.groups()
            summary_conflicts[kind] = max(summary_conflicts.get(kind, 0), int(count))
            continue
        m_sum_s = _SVN_SKIPPED_SUMMARY_RE.match(line)
        if m_sum_s:
            summary_skips = max(summary_skips, int(m_sum_s.group(1)))
            continue
        if _SVN_SKIPPED_LINE_RE.match(line):
            skipped_lines.append(line.strip())
            continue
        m_notif = _SVN_MERGE_NOTIFY_RE.match(line)
        if m_notif:
            c1, c2, c3, c4, raw_path = m_notif.groups()
            if not (c1.strip() or c2.strip() or c3.strip() or c4.strip()):
                continue
            local = _clean_svn_rel(raw_path)
            if not local:
                continue
            if c4 == "C":
                tree_conflicts_notified.add(local)
            if c2 == "C":
                prop_conflicts_notified.add(local)
            if c1 == "C":
                text_conflicts_notified.add(local)
            elif c1 in {"U", "G"}:
                updated_notified.add(local)
            elif c1 == "R":
                replaced_notified.add(local)
            elif c1 == "A":
                added_notified.add(local)
            elif c1 == "D":
                deleted_notified.add(local)

    return {
        "text_conflicts": text_conflicts_notified,
        "tree_conflicts": tree_conflicts_notified,
        "prop_conflicts": prop_conflicts_notified,
        "updated": updated_notified,
        "added": added_notified,
        "replaced": replaced_notified,
        "deleted": deleted_notified,
        "skipped_lines": skipped_lines,
        "summary_conflicts": summary_conflicts,
        "summary_skips": summary_skips,
    }


def _ensure_versioned_dirs(wc_path: Path, wc_rel: str, local_dirs: List[str], versioned_tracker: Set[str], env: dict):
    to_add = []
    for rel in sorted(set(local_dirs), key=lambda p: (p.count("/"), p)):
        if rel in versioned_tracker:
            continue
        dir_path = contained(wc_path, rel)
        if is_link(dir_path) or (dir_path.exists() and not dir_path.is_dir()):
            raise Error(f"Expected SVN parent directory: {to_project_rel(wc_rel, rel)}")
        if not dir_path.exists():
            dir_path.mkdir(parents=True, exist_ok=True)
        to_add.append(rel)
    if to_add:
        _batch_svn_add_dirs(wc_path, to_add, env)
        assert_zero_properties(wc_path, wc_rel, to_add)
        versioned_tracker.update(to_add)


def _svn_add_single_zero_props(wc_path: Path, wc_rel: str, local_rel: str, env: dict) -> None:
    svn(wc_path, "add", "--depth=empty", "--no-ignore", "--no-auto-props", "--", _peg(local_rel), extra_env=env)
    assert_zero_properties(wc_path, wc_rel, [local_rel])


@contextmanager
def _protect_kept_file(plan: SvnGroupPlan, act: ForcedAction, group: GroupResult):
    """Keep an independent, durable copy through revert and atomic restoration."""
    if act.kept_bytes is None:
        yield
        return

    target = contained(plan.wc_path, act.local_rel)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=".svnwt-keep-", suffix=".bak", delete=False,
    ) as stream:
        backup = Path(stream.name)
        try:
            stream.write(act.kept_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            backup.unlink()
            raise
    try:
        if backup.read_bytes() != act.kept_bytes or target.read_bytes() != act.kept_bytes:
            raise Error(f"Kept file changed or backup verification failed: {act.path}")
        yield
        expected = b"" if act.action == Action.TRUNCATE_EMPTY_ADD else act.kept_bytes
        if target.read_bytes() != expected:
            raise Error(f"Kept file restoration could not be verified: {act.path}")
        backup.unlink()
    except (Exception, KeyboardInterrupt):
        group.add_reason(f"Recovery copy for '{act.path}': {backup}")
        raise


def _execute_forced_action(
    plan: SvnGroupPlan,
    act: ForcedAction,
    versioned_dirs: Set[str],
    env: dict,
) -> None:
    wc_path = plan.wc_path
    wc_rel = plan.wc_rel
    target_path = contained(wc_path, act.local_rel)

    if is_link(target_path) or (target_path.exists() and not target_path.is_file()):
        raise Error(f"Expected a regular SVN target file: {act.path}")
    if act.action in {Action.EDIT_VS_DELETE_ADD, Action.EDIT_VS_DELETE_RESTORE, Action.SCHEDULED_DELETED_RESTORE}:
        if target_path.exists():
            raise Error(f"Absent target reappeared before write: {act.path}")

    if act.action == Action.DELETE_MISSING:
        if target_path.exists():
            raise Error(f"Missing file reappeared before deletion: {act.path}")
        svn(wc_path, "delete", "--", _peg(act.local_rel), extra_env=env)
        return

    if act.action == Action.DELETE_VS_EDIT:
        svn(wc_path, "delete", "--force", "--", _peg(act.local_rel), extra_env=env)
        if target_path.exists():
            target_path.unlink()
        return

    if act.action in {Action.DELETE_VS_UNVERSIONED, Action.DELETE_VS_KEPT_LOCAL}:
        if not target_path.is_file():
            raise Error(f"Target file changed before forced deletion: {act.path}")
        target_path.unlink()
        return

    if act.action == Action.EDIT_VS_DELETE_ADD:
        _ensure_versioned_dirs(wc_path, wc_rel, list(act.parents), versioned_dirs, env)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(act.delta.after)
        _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env)
        return

    if act.action in {Action.EDIT_VS_DELETE_RESTORE, Action.SCHEDULED_DELETED_RESTORE}:
        svn(wc_path, "revert", "--", _peg(act.local_rel), extra_env=env)
        target_path.write_bytes(act.delta.after)
        return

    if act.action == Action.SCHEDULED_DELETED_KEEP_LOCAL_RESTORE:
        svn(wc_path, "revert", "--", _peg(act.local_rel), extra_env=env)
        atomic_write_bytes(target_path, act.kept_bytes)
        return

    if act.action in {Action.ADD_VS_UNVERSIONED, Action.EDIT_VS_UNVERSIONED_ADD}:
        _ensure_versioned_dirs(wc_path, wc_rel, list(act.parents), versioned_dirs, env)
        _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env)
        return

    if act.action == Action.TRUNCATE_EMPTY_ADD:
        if act.adds_file:
            _ensure_versioned_dirs(wc_path, wc_rel, list(act.parents), versioned_dirs, env)
            _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env)
        elif act.kept_bytes is not None:
            svn(wc_path, "revert", "--", _peg(act.local_rel), extra_env=env)
        atomic_write_bytes(target_path, b"")
        return

    raise Error(f"Unsupported forced action '{act.action}' for {act.path}")


def _record_conflicts(group: GroupResult, wc_rel: str, deltas: List[PlannedDelta], paths: Set[str]) -> None:
    for pd in deltas:
        if pd.delta.path in paths:
            group.record_conflict(to_project_rel(wc_rel, pd.delta.path), pd.conflict_type)


def _check_notifications(
    plan: SvnGroupPlan, group: GroupResult, deltas: List[PlannedDelta], result, parsed: dict, *, preview: bool,
) -> None:
    """Validate notifications by operation, preserving diagnostics before further WC queries."""
    issues = []
    if result.returncode:
        detail = decode_output(result.stderr or result.stdout).strip()
        issues.append(detail or f"svn merge failed with exit code {result.returncode}")
    for key, label in (("tree_conflicts", "Tree"), ("prop_conflicts", "Property")):
        if parsed[key] or parsed["summary_conflicts"].get(label, 0):
            paths = ", ".join(sorted(to_project_rel(plan.wc_rel, p) for p in parsed[key]))
            issues.append(f"Unexpected SVN {label.lower()} conflict" + (f": {paths}" if paths else ""))
    if parsed["skipped_lines"] or parsed["summary_skips"]:
        issues.append("SVN merge reported skipped path(s): " + ", ".join(parsed["skipped_lines"] or ["unknown"]))

    conflicts = parsed["text_conflicts"]
    _record_conflicts(group, plan.wc_rel, deltas, conflicts)
    if parsed["summary_conflicts"].get("Text", len(conflicts)) != len(conflicts):
        issues.append("SVN reported unconfirmed text conflict(s)")
    expected = {pd.delta.path: pd for pd in deltas}
    parents = plan.added_dirs
    for key, label in (("replaced", "replacement"), ("deleted", "deletion"), ("added", "addition"), ("updated", "update"),
                       ("text_conflicts", "text conflict")):
        for path in sorted(parsed[key]):
            if key == "added" and path in parents:
                continue
            pd = expected.get(path)
            if pd is None or key not in _expected_notifications(pd):
                issues.append(f"Unexpected SVN {label}: {to_project_rel(plan.wc_rel, path)}")
    for pd in deltas:
        path = pd.delta.path
        if path in conflicts and path in parsed["updated"]:
            issues.append(f"Contradictory SVN notifications: {to_project_rel(plan.wc_rel, path)}")
        if preview and not any(path in parsed[key] for key in _expected_notifications(pd)):
            if pd.target_bytes is None or pd.target_bytes != pd.delta.after:
                issues.append(f"SVN dry-run did not confirm: {to_project_rel(plan.wc_rel, path)}")
    if issues:
        group.add_reason("; ".join(dict.fromkeys(issues)))


def _verify_formal_group(plan: SvnGroupPlan, group: GroupResult, merge_res, parsed: Optional[dict]) -> None:
    wc_rel = plan.wc_rel
    wc_path = plan.wc_path
    added_local_paths = plan.added_files | plan.added_dirs
    notified = set()
    if parsed is not None:
        _check_notifications(plan, group, plan.formal_merge_deltas, merge_res, parsed, preview=False)
        notified = parsed["text_conflicts"]

    try:
        after_status = svn_api.wc_status_map(wc_path, no_ignore=True)
    except (Exception, KeyboardInterrupt):
        if notified:
            group.add_reason("Native SVN conflict notifications could not be verified against working copy status")
        raise

    issues = []
    before_status = plan.before_status
    normalize = str.casefold if plan.ignore_case else str
    before_deleted = {normalize(p) for p, st in before_status.items() if st.get("item") == "deleted"}
    new_conflicts = set()
    for path, st in after_status.items():
        before = before_status.get(path, {})
        if st.get("tree-conflicted") == "true" and before.get("tree-conflicted") != "true":
            issues.append(f"Unexpected SVN tree conflict: {to_project_rel(wc_rel, path)}")
        if st.get("props") == "conflicted" and before.get("props") != "conflicted":
            issues.append(f"Unexpected SVN property conflict: {to_project_rel(wc_rel, path)}")
        if st.get("item") == "replaced" and before.get("item") != "replaced":
            issues.append(f"Unexpected SVN replacement: {to_project_rel(wc_rel, path)}")
        if st.get("item") == "added" and before.get("item") != "added" and path not in added_local_paths:
            issues.append(f"Unexpected SVN addition: {to_project_rel(wc_rel, path)}")
        if st.get("item") == "conflicted" and before.get("item") != "conflicted":
            new_conflicts.add(path)
        if st.get("item") == "deleted" and path not in plan.deleted_files:
            if not any(normalize(p) in before_deleted for p in path_and_ancestors(path)):
                issues.append(f"Unexpected SVN deletion: {to_project_rel(wc_rel, path)}")

    _record_conflicts(group, wc_rel, plan.planned_deltas, new_conflicts)
    for local in sorted(new_conflicts ^ notified):
        issues.append(f"SVN conflict notification/status mismatch: {to_project_rel(wc_rel, local)}")

    prop_check_paths = [
        p for p in sorted(added_local_paths)
        if (wc_path / p).exists() and after_status.get(p, {}).get("item") not in {"unversioned", "ignored", "deleted"}
    ]
    if prop_check_paths:
        try:
            assert_zero_properties(wc_path, wc_rel, prop_check_paths)
        except Error as exc:
            issues.append(str(exc))

    updates = parsed["updated"] if parsed is not None else set()
    for pd in plan.planned_deltas:
        local = pd.delta.path
        proj_rel = to_project_rel(wc_rel, local)
        target = wc_path / local
        item = after_status.get(local, {}).get("item")
        if local in new_conflicts:
            continue
        if pd.delta.after is None:
            if target.exists() or item not in {None, "deleted"}:
                issues.append(f"Unconfirmed SVN deletion: {proj_rel}")
        elif not target.is_file() or item in {"unversioned", "ignored", "deleted", "missing"}:
            issues.append(f"Unconfirmed SVN write: {proj_rel}")
        elif target.read_bytes() != pd.delta.after:
            # A real three-way merge may retain independent local edits.
            if pd.merge_r1 is None or pd.target_bytes in (pd.merge_r1, pd.delta.after) or local not in updates:
                issues.append(f"SVN did not confirm content: {proj_rel}")
    if issues:
        group.add_reason("; ".join(dict.fromkeys(issues)))


def _preview_kept_edits(tmp_root: Path, tag: str, deltas: List[PlannedDelta], env: dict) -> Tuple[Path, str]:
    """Run native diff3 in the disposable r1 checkout with the exact kept bytes."""
    url = _build_delta_repo(tmp_root, tag, deltas, set(), env)
    wc_dir = tmp_root / f"wc-{tag}"
    svn(wc_dir, "update", "-r", "1", "payload", extra_env=env)
    root = wc_dir / "payload"
    for pd in deltas:
        (root / pd.delta.path).write_bytes(pd.target_bytes)
    return root, url


def _preview_group(
    plan: SvnGroupPlan,
    group: GroupResult,
    url: Optional[str],
    kept_preview: Optional[Tuple[Path, str]],
    env: dict,
) -> None:
    for act in plan.forced_actions:
        group.record_forced(act.payload())
    # Different non-empty additions against an empty r1 necessarily overlap.
    predicted = {
        pd.delta.path for pd in plan.planned_deltas
        if pd.conflict_type == "add_add" and not pd.uses_dry_run_merge and pd.target_bytes
    }
    _record_conflicts(group, plan.wc_rel, plan.planned_deltas, predicted)
    commands = []
    if url is not None:
        commands.append((plan.wc_path, url, plan.dry_run_deltas, ()))
    if kept_preview:
        root, kept_url = kept_preview
        commands.append((root, kept_url, plan.kept_edits, ("--ignore-ancestry",)))
    for cwd, source, deltas, options in commands:
        with phase(f"Preview SVN merge for '{group.path}' ({len(deltas)} file(s))"):
            res = svn_capture(
                cwd, "merge", "--dry-run", "-c", "2", *options,
                "--accept=postpone", "--allow-mixed-revisions", source, ".",
                extra_env=env, progress=True,
            )
        _check_notifications(plan, group, deltas, res, _parse_svn_merge_output(res), preview=True)
        if group.reason:
            break


def _apply_formal_group(plan: SvnGroupPlan, group: GroupResult, payload_url: Optional[str], env: dict) -> None:
    versioned_dirs = set(plan.already_versioned_dirs)
    # 1) Execute authorized --force actions; record them only after each action completes.
    for act in plan.forced_actions:
        with _protect_kept_file(plan, act, group):
            _execute_forced_action(plan, act, versioned_dirs, env)
        group.record_forced(act.payload())

    # 2) Execute the native foreign-repository merge.
    merge_res = None
    parsed = None
    if payload_url is not None:
        with phase(f"Apply SVN merge for '{group.path}' ({len(group.files)} file(s))"):
            merge_res = svn_capture(
                plan.wc_path, "merge", "-c", "2",
                "--accept=postpone", "--allow-mixed-revisions",
                payload_url, ".",
                extra_env=env, progress=True,
            )
        parsed = _parse_svn_merge_output(merge_res)

    # 3) Verify post-merge state via XML + native output + disk bytes.
    _verify_formal_group(plan, group, merge_res, parsed)


def merge_to_svn(
    meta_dir: Path,
    sources: List[dict],
    deltas: List[FileDelta],
    svn_root: Path,
    transfer: Transfer,
) -> None:
    require_svnadmin()
    check_svn_paths([svn_root, *(svn_root / rel for rel in transfer.files)])

    plans = plan_groups(sources, deltas, svn_root, force=transfer.force)
    groups = [transfer.add_group(plan.wc_rel, plan.files) for plan in plans]

    # Authorize all groups before preparing any temporary repository.
    all_warnings = [warning for plan in plans for warning in plan.warnings]
    if all_warnings:
        summary_paths = ", ".join(dict.fromkeys(w["path"] for w in all_warnings[:5]))
        extra = f" (+{len(all_warnings) - 5} more)" if len(all_warnings) > 5 else ""
        reason = (
            f"File conflict(s) require confirmation before writing to SVN ({summary_paths}{extra}); "
            "inspect warnings or retry with --force"
        )
        transfer.reject_all(reason, all_warnings)
        return

    dry_run = transfer.dry_run
    env = svn_api.merge_env()
    tmp_root: Optional[Path] = None

    def ensure_tmp() -> Path:
        nonlocal tmp_root
        if tmp_root is None:
            tmp_root = Path(tempfile.mkdtemp(dir=meta_dir, prefix="svnmerge-"))
        return tmp_root

    try:
        if dry_run:
            for idx, (plan, group) in enumerate(zip(plans, groups)):
                with transfer.run_group(group):
                    deltas_for_repo = plan.dry_run_deltas
                    kept = plan.kept_edits
                    payload_url = (
                        _build_delta_repo(ensure_tmp(), f"g{idx}", deltas_for_repo, plan.already_versioned_dirs, env)
                        if deltas_for_repo else None
                    )
                    kept_preview = _preview_kept_edits(ensure_tmp(), f"k{idx}", kept, env) if kept else None
                    _preview_group(plan, group, payload_url, kept_preview, env)
                if group.status == "incomplete" or transfer.interrupted:
                    break
        else:
            # Prepare ALL ephemeral SVN repositories lazily BEFORE any formal write begins.
            prepared = []
            for idx, plan in enumerate(plans):
                deltas_for_repo = plan.formal_merge_deltas
                payload_url = (
                    _build_delta_repo(ensure_tmp(), f"g{idx}", deltas_for_repo, plan.versioned_dirs_before_merge, env)
                    if deltas_for_repo else None
                )
                prepared.append((plan, groups[idx], payload_url))

            for plan, group, payload_url in prepared:
                with transfer.run_group(group):
                    _apply_formal_group(plan, group, payload_url, env)
                if group.status == "incomplete" or transfer.interrupted:
                    break
    finally:
        if tmp_root is not None:
            try:
                rmtree_readonly(tmp_root)
            except (Exception, KeyboardInterrupt) as exc:
                transfer.fail(
                    exc if isinstance(exc, KeyboardInterrupt)
                    else f"Temporary merge repository cleanup failed: {exc}"
                )
