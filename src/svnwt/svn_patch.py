"""SVN target verification, native patch grouping and output interpretation."""

import os
from pathlib import Path
import re
import tempfile
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import unquote

from . import svn as svn_api
from .config import contained
from .files import PathSelection, _find_disk_case_collision, is_case_insensitive, text_change
from .process import Error, _decode_output, check_svn_paths, svn_capture
from .project import phase
from .transfer import ExtractedDelta, FileDelta, GroupResult

_SVN_PATCH_REJECTED_RE = re.compile(r"^C[ A-Z?!~]        (.+)$")
_SVN_PATCH_SUCCESS_RE = re.compile(r"^[UAGDR][ A-Z?!~]        (.+)$")
_SVNPATCH_REJ_SUFFIX = ".svnpatch.rej"
_SVN_SKIPPED_MISSING_RE = re.compile(r"^Skipped missing target:\s+'(.+)'$")
_SVN_SKIPPED_OBSTRUCTED_RE = re.compile(r"^Skipped\s+'(.+)'\s+--\s+(.*)$")
_SVN_SKIPPED_PLAIN_RE = re.compile(r"^Skipped\s+'(.+)'$")
_SVN_CONFLICTS_SUMMARY_RE = re.compile(r"^\s*(Text|Property|Tree) conflicts:\s+(\d+)\s*$")
_SVN_SKIPPED_SUMMARY_RE = re.compile(r"^\s*Skipped paths:\s+(\d+)\s*$")


def _has_standalone_cr(content: Optional[bytes]) -> bool:
    return content is not None and b"\r" in content.replace(b"\r\n", b"")


def _to_project_rel(wc_rel: str, local_rel: str) -> str:
    clean = local_rel.replace("\\", "/").strip("/")
    if not clean or clean == ".":
        return wc_rel
    if wc_rel == ".":
        return clean
    return f"{wc_rel}/{clean}"


def _to_wc_rel(wc_rel: str, proj_rel: str) -> str:
    if wc_rel == ".":
        return proj_rel
    prefix = wc_rel + "/"
    if not proj_rel.startswith(prefix):
        raise Error(f"Path '{proj_rel}' is not inside working copy '{wc_rel}'")
    return proj_rel[len(prefix):]


def _path_and_ancestors(rel_path: str) -> List[str]:
    result = [rel_path]
    cur = rel_path
    while "/" in cur:
        cur = cur.rsplit("/", 1)[0]
        result.append(cur)
    result.append(".")
    return result


def _svn_status_ci_map(wc_path: Path, status_map: dict) -> Optional[Dict[str, List[Tuple[str, dict]]]]:
    if not is_case_insensitive(wc_path, is_svn=True):
        return None
    ci_map: Dict[str, List[Tuple[str, dict]]] = {}
    for key, st in status_map.items():
        ci_map.setdefault(key.casefold(), []).append((key, st))
    return ci_map


def _lookup_svn_status(
    rel: str, status_map: dict, ci_map: Optional[Dict[str, List[Tuple[str, dict]]]]
) -> List[Tuple[str, dict]]:
    if ci_map is not None:
        return ci_map.get(rel.casefold(), [])
    st = status_map.get(rel)
    return [(rel, st)] if st is not None else []


def _plan_svn_groups(project, extracted: ExtractedDelta, svn_root: Path):
    manifest_commit = extracted.manifest_commit
    if not manifest_commit:
        raise Error(
            "Cannot verify SVN External provenance for source base: "
            "no unique baseline ancestor with a valid manifest was found"
        )
    manifest_data = project._validate_manifest(manifest_commit)
    manifest_sources = {entry["path"]: entry for entry in manifest_data["sources"]}

    copies, _, missing_externals = svn_api.discover_wcs(svn_root, no_ignore=True)
    root_resolved = svn_root.resolve()
    ignore_case = is_case_insensitive(svn_root, is_svn=True)
    missing_rels = [ext.relative_to(svn_root).as_posix() for ext in missing_externals]
    actual_wcs: Dict[str, Tuple[Path, dict, Optional[Dict[str, List[Tuple[str, dict]]]]]] = {}
    for wc, doc in copies:
        wc_rel = wc.resolve().relative_to(root_resolved).as_posix()
        smap = svn_api.status_map_from_doc(wc, doc)
        actual_wcs[wc_rel] = (wc, smap, _svn_status_ci_map(wc, smap))

    external_prefixes: Dict[str, Set[str]] = {}
    if ignore_case:
        all_external_paths = set(missing_rels)
        all_external_paths.update(k for k in manifest_sources if k != ".")
        all_external_paths.update(k for k in actual_wcs if k != ".")
        for ext_rel in sorted(all_external_paths):
            parts = ext_rel.split("/")
            for depth in range(1, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                external_prefixes.setdefault(prefix.casefold(), set()).add(prefix)

    verified_wcs = set()
    grouped: Dict[str, List[FileDelta]] = {}
    for delta in extracted.deltas:
        for miss in missing_rels:
            if PathSelection([miss], ignore_case=ignore_case).overlaps(delta.path):
                if PathSelection([miss]).overlaps(delta.path):
                    raise Error(f"External checkout is missing: {svn_root / miss}")
                raise Error(
                    f"External checkout is missing (case-alias '{delta.path}' conflicts with external '{miss}'): "
                    f"{svn_root / miss}"
                )
        if ignore_case and external_prefixes:
            parts = delta.path.split("/")
            for depth in range(1, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                known = external_prefixes.get(prefix.casefold())
                if known:
                    conflict = next((item for item in sorted(known) if item != prefix), None)
                    if conflict is not None:
                        raise Error(
                            f"Case-alias collision with SVN external path: '{conflict}' vs '{prefix}'"
                        )
        manifest_owner = svn_api.longest_owner(delta.path, manifest_sources)
        actual_owner = svn_api.longest_owner(delta.path, actual_wcs)
        actual_wc, status_map, ci_map = actual_wcs[actual_owner]
        target_file = contained(svn_root, delta.path)
        for parent in target_file.parents:
            if parent.resolve() == actual_wc.resolve() or parent.resolve() == root_resolved:
                break
            if (parent / ".svn").is_dir():
                raise Error(f"Unregistered nested SVN working copy at {parent.relative_to(svn_root).as_posix()}")
        if manifest_owner != actual_owner:
            raise Error(
                f"External topology mismatch for '{delta.path}': baseline expects '{manifest_owner}', "
                f"target SVN working copy resolves to '{actual_owner}'"
            )
        if actual_owner not in verified_wcs:
            expected_src = manifest_sources[actual_owner]
            wc_info = svn_api.wc_root_info(actual_wc)
            if unquote((wc_info["url"] or "").rstrip("/")) != unquote(expected_src["url"].rstrip("/")):
                if actual_owner == ".":
                    raise Error("SVN working copy URL differs from initialized project")
                raise Error(f"SVN external identity mismatch at '{actual_owner}': URL differs from baseline")
            if wc_info["repository_uuid"] != expected_src["repository_uuid"]:
                if actual_owner == ".":
                    raise Error("SVN working copy repository UUID differs from initialized project")
                raise Error(f"SVN external identity mismatch at '{actual_owner}': repository UUID differs from baseline")
            verified_wcs.add(actual_owner)
        local_rel = _to_wc_rel(actual_owner, delta.path)
        grouped.setdefault(actual_owner, []).append(
            FileDelta(path=local_rel, before=delta.before, after=delta.after)
        )

    ordered_keys = sorted(grouped.keys(), key=lambda key: (0 if key == "." else 1, key))
    return [
        (wc_rel, actual_wcs[wc_rel][0], actual_wcs[wc_rel][1], actual_wcs[wc_rel][2], grouped[wc_rel])
        for wc_rel in ordered_keys
    ]


def _validate_svn_target_safety(groups):
    """Run necessary pre-patch data safety checks across all target SVN WC groups."""
    for wc_rel, wc_path, status_map, ci_map, local_deltas in groups:
        if ci_map is not None:
            disk_collision = _find_disk_case_collision(wc_path, [d.path for d in local_deltas])
            if disk_collision is not None:
                actual_rel, expected_rel = disk_collision
                raise Error(
                    f"Case-alias collision in target SVN working copy: "
                    f"'{_to_project_rel(wc_rel, actual_rel)}' vs '{_to_project_rel(wc_rel, expected_rel)}'"
                )
        proplist_entries = []
        for delta in local_deltas:
            proj_rel = _to_project_rel(wc_rel, delta.path)
            if _has_standalone_cr(delta.before) or _has_standalone_cr(delta.after):
                raise Error(
                    f"Standalone CR line endings are unsupported for SVN merges: {proj_rel}; "
                    f"use LF or CRLF line endings"
                )
            target_path = contained(wc_path, delta.path)
            ancestors = _path_and_ancestors(delta.path)
            is_unversioned_or_ignored = False
            # Single ancestor pass: check WC locks, switched paths, conflicts, moves, status case aliases, deleted dirs, and unversioned state.
            for anc in ancestors:
                for actual_key, st in _lookup_svn_status(anc, status_map, ci_map):
                    if st.get("wc-locked") == "true":
                        raise Error(f"SVN working copy is locked at {wc_path}; run 'svn cleanup' before continuing")
                    if st.get("switched") == "true":
                        raise Error(f"Target SVN path is switched to a different URL: {_to_project_rel(wc_rel, actual_key)}")
                    if st.get("props") == "conflicted":
                        raise Error(f"Unresolved SVN property conflict: {_to_project_rel(wc_rel, actual_key)}")
                    if st.get("tree-conflicted") == "true" or st.get("item") == "conflicted":
                        raise Error(
                            f"Target SVN path already has an unresolved conflict: "
                            f"{_to_project_rel(wc_rel, actual_key)}; resolve it before merging"
                        )
                    if st.get("moved-to") or st.get("moved-from"):
                        raise Error(
                            f"Target SVN path has an uncommitted local move: "
                            f"{_to_project_rel(wc_rel, actual_key)}; commit or revert it before merging"
                        )
                    if actual_key != anc:
                        raise Error(
                            f"Case-alias collision in target SVN working copy: "
                            f"'{_to_project_rel(wc_rel, actual_key)}' vs '{_to_project_rel(wc_rel, anc)}'"
                        )
                    if anc != "." and st.get("item") in {"deleted", "replaced"}:
                        kind = "path" if anc == delta.path else "directory"
                        raise Error(
                            f"Target SVN {kind} is scheduled for deletion or replacement: "
                            f"{_to_project_rel(wc_rel, actual_key)}; resolve it before merging"
                        )
                    # Removing the last property leaves an empty working proplist.
                    if anc == delta.path and st.get("props") == "modified":
                        raise Error(f"Target SVN file has local property changes: {proj_rel}")
                    if anc != "." and st.get("item") in {"unversioned", "ignored"}:
                        is_unversioned_or_ignored = True
            # Guard against file/directory type obstructions in target WC.
            for parent in target_path.parents:
                if parent == wc_path:
                    break
                if parent.exists() and not parent.is_dir():
                    raise Error(f"Target parent path is obstructed by a non-directory: {proj_rel}")
            if target_path.exists() and target_path.is_dir():
                raise Error(f"Target path is obstructed by a directory: {proj_rel}")
            if target_path.is_file() and not is_unversioned_or_ignored:
                # Guard against applying text patch onto an existing binary/non-UTF-8 or standalone-CR target file.
                target_bytes = target_path.read_bytes()
                text_change(target_bytes, None)
                if _has_standalone_cr(target_bytes):
                    raise Error(
                        f"Standalone CR line endings are unsupported for SVN merges: {proj_rel}; "
                        f"use LF or CRLF line endings"
                    )
                if delta.before is None and delta.after == b"" and target_bytes:
                    raise Error(
                        f"Refusing to apply empty-file addition onto existing non-empty SVN file: {proj_rel}; "
                        f"reconcile target file before merging"
                    )
                if delta.after is None:
                    if delta.before is None or target_bytes != delta.before:
                        raise Error(
                            f"Refusing to delete modified target SVN file: {proj_rel}; "
                            f"reconcile local edits before merging"
                        )
                proplist_entries.append((proj_rel, target_path))
        if proplist_entries:
            by_key = svn_api.build_path_index(proplist_entries)
            for chunk in svn_api.chunk_entries(proplist_entries):
                doc = svn_api.xml(wc_path, "proplist", *(arg for _, arg in chunk))
                for target in doc.findall("target"):
                    if next(target.iter("property"), None) is not None:
                        rel = svn_api.resolve_xml_target(wc_path, target.attrib.get("path", ""), by_key)
                        raise Error(f"SVN file properties are unsupported: {rel}")


def _clean_svn_rel(raw: str) -> str:
    local = raw.replace("\\", "/")
    if local.startswith("./"):
        local = local[2:]
    return local.strip("/")


def _parse_svn_patch_output(result, group):
    wc_rel = group.path
    notified = set()
    deleted = set()
    rejected_hunk = False
    unknown_skip = False
    rejected_local: List[str] = []
    rejected_seen: Set[str] = set()
    added_local: Set[str] = set()
    skipped = group.skipped
    skipped_seen: Set[str] = set()
    conflicts = {}
    summary_skips = 0
    stdout_text = _decode_output(result.stdout) + "\n" + _decode_output(result.stderr)
    for raw_line in stdout_text.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        if re.match(r"^\s*>?\s*rejected hunk\b", line, re.IGNORECASE):
            rejected_hunk = True
            continue
        m_sum_c = _SVN_CONFLICTS_SUMMARY_RE.match(line)
        if m_sum_c:
            kind, count = m_sum_c.groups()
            conflicts[kind] = max(conflicts.get(kind, 0), int(count))
            continue
        m_sum_s = _SVN_SKIPPED_SUMMARY_RE.match(line)
        if m_sum_s:
            summary_skips = max(summary_skips, int(m_sum_s.group(1)))
            continue
        m_miss = _SVN_SKIPPED_MISSING_RE.match(line)
        if m_miss:
            proj = _to_project_rel(wc_rel, m_miss.group(1))
            if proj not in skipped_seen:
                skipped_seen.add(proj)
                skipped.append({"path": proj, "reason": "missing target"})
            continue
        m_obs = _SVN_SKIPPED_OBSTRUCTED_RE.match(line)
        if m_obs:
            proj = _to_project_rel(wc_rel, m_obs.group(1))
            if proj not in skipped_seen:
                skipped_seen.add(proj)
                skipped.append({"path": proj, "reason": m_obs.group(2).strip()})
            continue
        m_plain = _SVN_SKIPPED_PLAIN_RE.match(line)
        if m_plain:
            proj = _to_project_rel(wc_rel, m_plain.group(1))
            if proj not in skipped_seen:
                skipped_seen.add(proj)
                skipped.append({"path": proj, "reason": "skipped by svn patch"})
            continue
        if re.match(r"^\s*Skipped\b", line):
            unknown_skip = True
            continue
        m_rej = _SVN_PATCH_REJECTED_RE.match(line)
        if m_rej:
            local = _clean_svn_rel(m_rej.group(1))
            if local and local not in rejected_seen:
                rejected_seen.add(local)
                rejected_local.append(local)
                group.rejected.append(_to_project_rel(wc_rel, local))
            continue
        notification = _SVN_PATCH_SUCCESS_RE.match(line)
        if notification:
            local = _clean_svn_rel(notification.group(1))
            path = _to_project_rel(wc_rel, local)
            notified.add(path)
            if line[0] == "D":
                deleted.add(path)
            if line[0] in "AR":
                added_local.add(local)

    # A hunk count cannot be converted into a file count. Keep only known paths.
    issues = []
    if rejected_hunk:
        issues.append("SVN reported rejected hunks")
    for kind, count in conflicts.items():
        if count:
            issues.append(f"SVN reported {count} {kind.lower()} conflict(s)")
    if summary_skips:
        issues.append(f"SVN reported {summary_skips} skipped path(s)")
    if conflicts.get("Text", 0) > len(rejected_local) or (rejected_hunk and not rejected_local):
        issues.append("rejected file details unavailable or incomplete")
    if unknown_skip or summary_skips > len(skipped):
        issues.append("skipped path details unavailable or incomplete")
    missing = set(group.files) - notified - set(group.rejected) - skipped_seen
    if missing:
        issues.append("SVN did not confirm: " + ", ".join(sorted(missing)))
    group.reason = "; ".join(issues) or None
    return rejected_local, added_local, deleted


def _deletion_issue(group, expected, deleted, *, preview):
    # A named rejection or skip accounts for a requested deletion without
    # pretending the file was removed. A generic update cannot prove a delete.
    extra = deleted - expected
    missing = expected - deleted - set(group.rejected) - {item["path"] for item in group.skipped}
    issues = []
    if extra:
        label = (
            "SVN directory deletion is unsupported (emptied directory or unexpected path)"
            if preview else "Unexpected SVN deletion"
        )
        issues.append(f"{label}: {', '.join(sorted(extra))}")
    if missing:
        issues.append("Unconfirmed SVN deletion: " + ", ".join(sorted(missing)))
    return "; ".join(issues)


def _list_dir_rej_buckets(parent: Path, cache: Dict[Path, Dict[str, List[str]]]) -> Dict[str, List[str]]:
    cached = cache.get(parent)
    if cached is not None:
        return cached
    buckets: Dict[str, List[str]] = {}
    if parent.is_dir():
        for child in parent.iterdir():
            name = child.name
            if not name.endswith(_SVNPATCH_REJ_SUFFIX) or not child.is_file():
                continue
            stem = name[:-len(_SVNPATCH_REJ_SUFFIX)]
            if not stem:
                continue
            buckets.setdefault(stem, []).append(name)
            if "." in stem:
                base, maybe_num = stem.rsplit(".", 1)
                if base and maybe_num.isascii() and maybe_num.isdigit():
                    buckets.setdefault(base, []).append(name)
        for names in buckets.values():
            names.sort()
    cache[parent] = buckets
    return buckets


def _snapshot_rej_files(wc_path: Path, local_deltas: List[FileDelta]) -> Dict[str, Set[str]]:
    snap: Dict[str, Set[str]] = {}
    dir_cache: Dict[Path, Dict[str, List[str]]] = {}
    for delta in local_deltas:
        target = wc_path / Path(delta.path)
        buckets = _list_dir_rej_buckets(target.parent, dir_cache)
        snap[delta.path] = set(buckets.get(target.name, ()))
    return snap


def _collect_reject_files(
    wc_rel: str, wc_path: Path, rejected_local: List[str], before_snap: Dict[str, Set[str]],
    exclude_paths=(),
) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()
    excluded = set(exclude_paths)
    dir_cache: Dict[Path, Dict[str, List[str]]] = {}
    for local_rel in rejected_local:
        target = wc_path / Path(local_rel)
        buckets = _list_dir_rej_buckets(target.parent, dir_cache)
        parent_rel = Path(local_rel).parent.as_posix()
        if local_rel not in before_snap:
            continue
        new_files = [
            name for name in buckets.get(target.name, [])
            if name not in before_snap[local_rel]
            and (name if parent_rel in {"", "."} else f"{parent_rel}/{name}") not in excluded
        ]
        if len(new_files) != 1:
            continue
        local_rej = (target.parent / new_files[0]).relative_to(wc_path).as_posix()
        proj_rej = _to_project_rel(wc_rel, local_rej)
        if proj_rej not in seen:
            seen.add(proj_rej)
            found.append(proj_rej)
    return found


def _patch_env():
    # Keep notifications in English without forcing POSIX paths through ASCII.
    if os.name == "nt":
        return {"LC_ALL": "C", "LANG": "C"}
    ctype = os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE") or os.environ.get("LANG", "")
    return {"LC_ALL": "", "LC_CTYPE": ctype, "LC_MESSAGES": "C", "LANGUAGE": "C"}


def merge_to_svn(project, extracted, svn_root, transfer, build_patch):
    check_svn_paths([svn_root, *(svn_root / rel for rel in transfer.files)])
    groups = _plan_svn_groups(project, extracted, svn_root)
    _validate_svn_target_safety(groups)
    for wc_rel, _, _, _, local_deltas in groups:
        transfer.prepare(wc_rel, sorted(_to_project_rel(wc_rel, d.path) for d in local_deltas))

    dry_run = transfer.dry_run
    patch_env = _patch_env()
    tmp_dir = tempfile.TemporaryDirectory(dir=project.meta, prefix="svnpatch-")
    try:
        tmp_root = Path(tmp_dir.name)
        # Prepare ALL group patches and deletion-only empty-directory checks BEFORE any formal write starts.
        prepared = []
        for idx, (wc_rel, wc_path, _, _, local_deltas) in enumerate(groups):
            group = transfer.groups[idx]
            patch_bytes = build_patch(project, local_deltas)
            patch_file = tmp_root / f"group-{idx}.patch"
            patch_file.write_bytes(patch_bytes)
            expected = {_to_project_rel(wc_rel, d.path) for d in local_deltas if d.after is None}
            if expected and not dry_run:
                dry_check_res = svn_capture(
                    wc_path, "patch", "--dry-run", str(patch_file), ".",
                    extra_env=patch_env, progress=False,
                )
                if dry_check_res.returncode != 0:
                    detail = _decode_output(dry_check_res.stderr or dry_check_res.stdout).strip()
                    raise Error(
                        detail or f"svn patch --dry-run failed for '{wc_rel}' with exit code {dry_check_res.returncode}"
                    )
                probe = GroupResult(wc_rel, group.files)
                _, _, deleted = _parse_svn_patch_output(dry_check_res, probe)
                issue = _deletion_issue(probe, expected, deleted, preview=True)
                if issue:
                    raise Error(issue)
            prepared.append((group, wc_path, local_deltas, patch_file, expected))

        for group, wc_path, local_deltas, patch_file, expected in prepared:
            label = "Preview" if dry_run else "Apply"
            before_rejs = {} if dry_run else _snapshot_rej_files(wc_path, local_deltas)
            transfer.begin(group)
            with phase(f"{label} SVN patch for '{group.path}' ({len(group.files)} file(s))"):
                args = ["patch", "--dry-run"] if dry_run else ["patch"]
                res = svn_capture(
                    wc_path, *args, str(patch_file), ".",
                    extra_env=patch_env, progress=True,
                )
            rejected, added, deleted = _parse_svn_patch_output(res, group)
            issue = _deletion_issue(group, expected, deleted, preview=dry_run)
            if issue:
                group.add_reason(issue)
            if res.returncode:
                detail = _decode_output(res.stderr or res.stdout).strip()
                transfer.fail(detail or f"svn patch failed with exit code {res.returncode}")
            elif dry_run and deleted - expected:
                transfer.fail("Preview violates the SVN deletion policy", policy_rejection=True)
                break
            if not dry_run:
                group.reject_files = _collect_reject_files(
                    group.path, wc_path, rejected, before_rejs, exclude_paths=added
                )
                if len(group.reject_files) < len(rejected):
                    group.add_reason("One or more new SVN reject files are unconfirmed")
            if res.returncode:
                break
            transfer.finish(group)
            if issue and not dry_run:
                break
    except (Exception, KeyboardInterrupt) as exc:
        if not transfer.execution_started and not isinstance(exc, KeyboardInterrupt):
            raise
        transfer.fail(exc)
    finally:
        try:
            tmp_dir.cleanup()
        except (OSError, KeyboardInterrupt) as exc:
            if not transfer.execution_started and not transfer.interrupted and not isinstance(exc, KeyboardInterrupt):
                raise
            if isinstance(exc, KeyboardInterrupt):
                transfer.fail(exc)
            else:
                transfer.fail(f"Temporary patch directory cleanup failed: {exc}")
