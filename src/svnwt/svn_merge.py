"""SVN target verification, Foreign-Repository svn merge orchestration, and XML verification."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import tempfile
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import unquote
import xml.etree.ElementTree as ET

from . import svn as svn_api
from .config import contained, is_link
from .files import (
    PathSelection,
    _find_disk_case_collision,
    assert_no_nested_vcs,
    atomic_write_bytes,
    is_case_insensitive,
    rmtree_readonly,
    text_change,
)
from .process import Error, _decode_output, check_svn_paths, require_svnadmin, svn, svn_capture, svnadmin
from .project import phase
from .transfer import ExtractedDelta, FileDelta

_COMMITTED_REV_RE = re.compile(r"Committed revision (\d+)\.")
_SVN_MERGE_NOTIFY_RE = re.compile(r"^([UAGDRC ])([UAGDRC ])([ B])([ C]) (.+)$")
_SVN_CONFLICTS_SUMMARY_RE = re.compile(r"^\s*(Text|Property|Tree) conflicts:\s+(\d+)\s*$")
_SVN_SKIPPED_SUMMARY_RE = re.compile(r"^\s*Skipped paths:\s+(\d+)\s*$")
_SVN_SKIPPED_LINE_RE = re.compile(r"^\s*Skipped\b")


@dataclass
class ForcedAction:
    path: str
    local_rel: str
    action: str
    delta: Optional[FileDelta] = None
    detail: Optional[str] = None
    is_versioned: bool = True
    must_exist_on_disk: bool = True
    kept_bytes: Optional[bytes] = None
    preversion_dirs: Tuple[str, ...] = ()

    def payload(self) -> dict:
        data = {"path": self.path, "action": self.action}
        if self.detail:
            data["detail"] = self.detail
        return data


@dataclass
class PlannedDelta:
    delta: FileDelta
    kind: str
    target_bytes: Optional[bytes] = None
    preversion_dirs: Tuple[str, ...] = ()
    merge_r1: Optional[bytes] = None
    merge_r2: Optional[bytes] = None
    conflict_type: str = "content"
    uses_dry_run_merge: bool = False

    @property
    def notifications(self):
        if self.kind == "merge_delete":
            return ("deleted",)
        if self.kind == "merge_add":
            return ("added",)
        return ("updated", "text_conflicts")


@dataclass
class _WcGroupInput:
    wc_rel: str
    wc_path: Path
    status_map: dict
    ci_map: Optional[Dict[str, List[Tuple[str, dict]]]]
    local_deltas: List[FileDelta]
    external_rels: Set[str]


@dataclass
class SvnGroupPlan:
    wc_rel: str
    wc_path: Path
    before_status: Dict[str, dict]
    ci_map: Optional[Dict[str, List[Tuple[str, dict]]]]
    planned_deltas: List[PlannedDelta] = field(default_factory=list)
    forced_actions: List[ForcedAction] = field(default_factory=list)
    warnings: List[dict] = field(default_factory=list)
    already_versioned_dirs: Set[str] = field(default_factory=set)
    versioned_dirs_before_merge: Set[str] = field(default_factory=set)
    obstructed_dirs: Set[str] = field(default_factory=set)
    obstructed_files: Set[str] = field(default_factory=set)

    @property
    def formal_merge_deltas(self) -> List[PlannedDelta]:
        return [pd for pd in self.planned_deltas if pd.merge_r1 is not None or pd.merge_r2 is not None]

    @property
    def kept_edits(self) -> List[PlannedDelta]:
        return [pd for pd in self.planned_deltas if pd.kind == "forced_merge" and pd.conflict_type == "content"]

    @property
    def dry_run_deltas(self) -> List[PlannedDelta]:
        return [pd for pd in self.planned_deltas if pd.uses_dry_run_merge]


def _merge_env():
    # Keep notifications in English without forcing POSIX paths through ASCII.
    if os.name == "nt":
        return {"LC_ALL": "C", "LANG": "C"}
    ctype = os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE") or os.environ.get("LANG", "")
    return {"LC_ALL": "", "LC_CTYPE": ctype, "LC_MESSAGES": "C", "LANGUAGE": "C"}


def _peg(value) -> str:
    return str(value) + "@"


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


def _clean_svn_rel(raw: str) -> str:
    local = raw.replace("\\", "/")
    if local.startswith("./"):
        local = local[2:]
    return local.strip("/")


def _path_and_ancestors(rel_path: str) -> List[str]:
    result = [rel_path]
    cur = rel_path
    while "/" in cur:
        cur = cur.rsplit("/", 1)[0]
        result.append(cur)
    result.append(".")
    return result


def _ancestors_top_down(rel_path: str) -> List[str]:
    parts = rel_path.split("/")
    return ["/".join(parts[:depth]) for depth in range(1, len(parts))]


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

    all_external_paths = set(missing_rels)
    all_external_paths.update(k for k in manifest_sources if k != ".")
    all_external_paths.update(k for k in actual_wcs if k != ".")

    external_prefixes: Dict[str, Set[str]] = {}
    if ignore_case:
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
        actual_wc, _, _ = actual_wcs[actual_owner]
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
    result: List[_WcGroupInput] = []
    for wc_rel in ordered_keys:
        child_externals: Set[str] = set()
        for ext_rel in all_external_paths:
            if wc_rel == ".":
                child_externals.add(ext_rel)
            elif ext_rel.startswith(wc_rel + "/"):
                child_externals.add(ext_rel[len(wc_rel) + 1:])
        wc, smap, ci_map = actual_wcs[wc_rel]
        result.append(_WcGroupInput(wc_rel, wc, smap, ci_map, grouped[wc_rel], child_externals))
    return result


def _assert_expected_svn_info_stderr(res):
    if res.returncode != 0:
        stderr_text = _decode_output(res.stderr)
        unexpected = [
            line.strip()
            for line in stderr_text.splitlines()
            if line.strip() and not any(code in line for code in ("W155010", "E200009"))
        ]
        if unexpected:
            raise Error(f"Failed to inspect SVN target path(s): {'; '.join(unexpected)}")


def _probe_wc_info(wc_path: Path, rel_paths: List[str]) -> Dict[str, dict]:
    """Query `svn info --xml` for candidate paths; returns metadata for paths present in wc.db."""
    if not rel_paths:
        return {}
    entries = [(rel, wc_path / rel) for rel in sorted(set(rel_paths))]
    by_key = svn_api.build_path_index(entries)
    env = _merge_env()
    found: Dict[str, dict] = {}
    for chunk in svn_api.chunk_entries(entries):
        res = svn_capture(wc_path, "info", "--xml", *(arg for _, arg in chunk), extra_env=env, progress=False)
        if _decode_output(res.stdout).strip():
            try:
                doc = ET.fromstring(res.stdout)
            except ET.ParseError as exc:
                raise Error(f"Unexpected SVN info XML while checking target paths: {exc}") from exc
            for entry in doc.findall("entry"):
                rel = svn_api.resolve_xml_target(wc_path, entry.attrib.get("path", ""), by_key)
                found[rel] = {
                    "kind": entry.attrib.get("kind"),
                    "depth": entry.findtext("wc-info/depth"),
                    "schedule": entry.findtext("wc-info/schedule"),
                }
        _assert_expected_svn_info_stderr(res)
    return found


def _probe_obstructing_dirs_info(wc_rel: str, wc_path: Path, rel_dirs: List[str]) -> Dict[str, dict]:
    """Recursively inspect obstructing directories via `svn info --xml -R` to reject sparse depth and index wc.db nodes."""
    if not rel_dirs:
        return {}
    env = _merge_env()
    found_entries: Dict[str, dict] = {}
    for rel_dir in sorted(set(rel_dirs)):
        res = svn_capture(wc_path, "info", "--xml", "-R", "--", _peg(rel_dir), extra_env=env, progress=False)
        if _decode_output(res.stdout).strip():
            try:
                doc = ET.fromstring(res.stdout)
            except ET.ParseError as exc:
                raise Error(f"Unexpected SVN info XML while checking target paths: {exc}") from exc
            for entry in doc.findall("entry"):
                raw_path = entry.attrib.get("path", "")
                entry_target = Path(raw_path)
                if entry_target.is_absolute():
                    try:
                        entry_rel = entry_target.relative_to(wc_path).as_posix()
                    except ValueError:
                        entry_rel = _clean_svn_rel(raw_path)
                else:
                    entry_rel = _clean_svn_rel(raw_path)
                depth = entry.findtext("wc-info/depth")
                if depth and depth != "infinity":
                    proj_entry = _to_project_rel(wc_rel, entry_rel)
                    raise Error(f"Sparse SVN working copy (depth={depth}) is unsupported: {proj_entry}")
                found_entries[entry_rel] = {
                    "kind": entry.attrib.get("kind"),
                    "depth": depth,
                    "schedule": entry.findtext("wc-info/schedule"),
                }
        _assert_expected_svn_info_stderr(res)
    return found_entries


def _check_sparse_wc(group_in: _WcGroupInput) -> Tuple[Dict[str, dict], Dict[str, dict]]:
    """Detect sparse SVN working copies and collect wc.db metadata for ancestors and D/! children."""
    wc_rel = group_in.wc_rel
    wc_path = group_in.wc_path
    status_map = group_in.status_map
    ci_map = group_in.ci_map
    inspected_nodes: Dict[str, Path] = {".": wc_path}
    absent_targets: List[str] = []
    deleted_anc_children: List[str] = []
    obstructing_dirs: List[str] = []

    for delta in group_in.local_deltas:
        unversioned_anc = False
        file_anc_blocked = False
        has_deleted_or_missing_anc = False
        for anc in _ancestors_top_down(delta.path):
            matches = _lookup_svn_status(anc, status_map, ci_map)
            items = {st.get("item") for _, st in matches}
            if items & {"unversioned", "ignored"}:
                unversioned_anc = True
                break
            anc_path = wc_path / anc
            if items & {"deleted", "missing"}:
                has_deleted_or_missing_anc = True
                inspected_nodes[anc] = anc_path
            elif has_deleted_or_missing_anc and not matches:
                deleted_anc_children.append(anc)
            elif anc_path.is_dir() or items & {"replaced"}:
                inspected_nodes[anc] = anc_path
            elif not anc_path.exists() and not matches:
                absent_targets.append(anc)
            if anc_path.exists() and not anc_path.is_dir():
                file_anc_blocked = True
                break
        if unversioned_anc or file_anc_blocked:
            continue
        target_path = wc_path / delta.path
        target_matches = _lookup_svn_status(delta.path, status_map, ci_map)
        target_items = {st.get("item") for _, st in target_matches}
        target_is_unver = bool(target_items & {"unversioned", "ignored"})
        if target_path.is_dir() and not target_is_unver:
            obstructing_dirs.append(delta.path)
        elif target_items & {"deleted", "missing"}:
            inspected_nodes[delta.path] = target_path
        elif has_deleted_or_missing_anc and not target_matches:
            deleted_anc_children.append(delta.path)
        elif not target_is_unver and not target_path.exists() and not target_matches:
            absent_targets.append(delta.path)

    known_wc_info: Dict[str, dict] = {}
    if inspected_nodes:
        entries = [(rel, path) for rel, path in sorted(inspected_nodes.items())]
        by_key = svn_api.build_path_index(entries)
        for chunk in svn_api.chunk_entries(entries):
            doc = svn_api.xml(wc_path, "info", *(arg for _, arg in chunk))
            for entry in doc.findall("entry"):
                rel = svn_api.resolve_xml_target(wc_path, entry.attrib.get("path", ""), by_key)
                depth = entry.findtext("wc-info/depth")
                if depth and depth != "infinity":
                    proj_rel = _to_project_rel(wc_rel, rel)
                    raise Error(f"Sparse SVN working copy (depth={depth}) is unsupported: {proj_rel}")
                known_wc_info[rel] = {
                    "kind": entry.attrib.get("kind"),
                    "depth": depth,
                    "schedule": entry.findtext("wc-info/schedule"),
                }

    if obstructing_dirs:
        known_wc_info.update(_probe_obstructing_dirs_info(wc_rel, wc_path, obstructing_dirs))

    if absent_targets:
        found_absent = _probe_wc_info(wc_path, absent_targets)
        for rel, meta in sorted(found_absent.items()):
            depth = meta.get("depth") or "exclude"
            proj_rel = _to_project_rel(wc_rel, rel)
            raise Error(f"Sparse SVN working copy (depth={depth}) is unsupported: {proj_rel}")

    probed_children = _probe_wc_info(wc_path, deleted_anc_children)
    for rel, meta in sorted(probed_children.items()):
        depth = meta.get("depth")
        if depth and depth != "infinity":
            proj_rel = _to_project_rel(wc_rel, rel)
            raise Error(f"Sparse SVN working copy (depth={depth}) is unsupported: {proj_rel}")
    known_wc_info.update(probed_children)
    return known_wc_info, probed_children


def _check_svn_properties(
    wc_path: Path,
    working_entries: List[Tuple[str, Path]],
    base_entries: List[Tuple[str, Path]],
):
    for entries, revision in ((working_entries, ()), (base_entries, ("-r", "BASE"))):
        if not entries:
            continue
        dedup = list(dict.fromkeys(entries))
        by_key = svn_api.build_path_index(dedup)
        for chunk in svn_api.chunk_entries(dedup):
            doc = svn_api.xml(wc_path, "proplist", *revision, *(arg for _, arg in chunk))
            for target in doc.findall("target"):
                if next(target.iter("property"), None) is not None:
                    rel = svn_api.resolve_xml_target(wc_path, target.attrib.get("path", ""), by_key)
                    suffix = " (BASE)" if revision else ""
                    raise Error(f"SVN file properties are unsupported{suffix}: {rel}")


def _assert_zero_properties(wc_path: Path, wc_rel: str, local_paths: List[str]):
    entries = [(_to_project_rel(wc_rel, rel), wc_path / rel) for rel in sorted(set(local_paths))]
    _check_svn_properties(wc_path, entries, [])


def _inspect_collateral(target_dir: Path, project_dir: str) -> str:
    def _on_error(exc):
        raise Error(f"Cannot inspect obstructing directory {target_dir}: {exc}") from exc

    count = 0
    sample = []
    for parent, dirs, files in os.walk(target_dir, followlinks=False, onerror=_on_error):
        dirs.sort()
        for name in sorted(files):
            child = Path(parent) / name
            rel = child.relative_to(target_dir).as_posix()
            _target_text(child, f"{project_dir}/{rel}")
            count += 1
            if count <= 5:
                sample.append(rel)
    if not count:
        return "empty obstructing directory"
    return f"obstructing directory with {count} file(s) inside (e.g. {', '.join(sample)})"


def _validate_obstructing_dir_for_force(
    wc_rel: str,
    wc_path: Path,
    local_dir: str,
    status_map: dict,
    known_wc_info: Dict[str, dict],
    external_rels: Set[str],
    working_proplist: List[Tuple[str, Path]],
    base_proplist: List[Tuple[str, Path]],
    *,
    target_is_unver: bool,
) -> str:
    """Strictly validate an entire obstructing directory subtree before allowing --force deletion."""
    target_dir = contained(wc_path, local_dir)
    proj_dir = _to_project_rel(wc_rel, local_dir)
    ignore_case = is_case_insensitive(wc_path, is_svn=True)
    dir_sel = PathSelection([local_dir], ignore_case=ignore_case)
    for ext_rel in sorted(external_rels):
        if dir_sel.overlaps(ext_rel):
            raise Error(
                f"Cannot force-delete directory '{proj_dir}': overlaps SVN external '{_to_project_rel(wc_rel, ext_rel)}'"
            )

    # Strict walk: no root .git file exception, no symlinks/junctions anywhere, no unreadable dirs.
    assert_no_nested_vcs(
        target_dir, allow_root_git_file=False, allow_links=False, subject=f"Obstructing directory '{proj_dir}'"
    )

    if not target_is_unver:
        for rel, st in sorted(status_map.items()):
            if not dir_sel.matches(rel):
                continue
            project_entry = _to_project_rel(wc_rel, rel)
            _check_node_status(wc_path, project_entry, st)
            if st.get("item") == "missing":
                raise Error(f"Cannot remove '{proj_dir}': missing SVN node '{project_entry}'")
            if st.get("copied") == "true":
                raise Error(f"Cannot remove '{proj_dir}': copied path '{project_entry}'")
            if st.get("props") == "modified":
                raise Error(f"Cannot remove '{proj_dir}': local property changes at '{project_entry}'")
        for entry_rel, meta in sorted(known_wc_info.items()):
            if not dir_sel.matches(entry_rel):
                continue
            proj_entry = _to_project_rel(wc_rel, entry_rel)
            schedule = meta.get("schedule")
            if schedule == "replace":
                raise Error(f"Cannot force-delete directory '{proj_dir}': replaced path '{proj_entry}' is unsupported")
            entry_path = wc_path / entry_rel
            kind = meta.get("kind")
            if kind not in {"file", "dir"} or (kind == "dir") != entry_path.is_dir():
                raise Error(f"Missing or inconsistent SVN node type ({kind}): {proj_entry}")
            if schedule == "delete" or not entry_path.exists():
                base_proplist.append((proj_entry, entry_path))
            else:
                working_proplist.append((proj_entry, entry_path))

    return _inspect_collateral(target_dir, proj_dir)


def _check_node_status(wc_path, proj_actual, st, *, kind="path"):
    if st.get("wc-locked") == "true":
        raise Error(f"SVN working copy is locked at {wc_path}; run 'svn cleanup' before continuing")
    if st.get("switched") == "true":
        raise Error(f"Target SVN path is switched to a different URL: {proj_actual}")
    if st.get("props") == "conflicted":
        raise Error(f"Unresolved SVN property conflict: {proj_actual}")
    if st.get("tree-conflicted") == "true" or st.get("item") == "conflicted":
        raise Error(f"Target SVN path already has an unresolved conflict: {proj_actual}; resolve it before merging")
    if st.get("item") == "obstructed":
        raise Error(
            f"Target SVN path is obstructed ('~' status): {proj_actual}; resolve or revert it before merging"
        )
    if st.get("moved-to") or st.get("moved-from"):
        raise Error(
            f"Target SVN path has an uncommitted local move: {proj_actual}; commit or revert it before merging"
        )
    if st.get("item") == "replaced":
        raise Error(f"Target SVN {kind} is scheduled for replacement: {proj_actual}; resolve it before merging")


def _check_target_or_ancestor_status(wc_rel: str, wc_path: Path, delta_path: str, anc: str, actual_key: str, st: dict):
    proj_actual = _to_project_rel(wc_rel, actual_key)
    _check_node_status(wc_path, proj_actual, st, kind="path" if anc == delta_path else "directory")
    if actual_key != anc:
        raise Error(
            f"Case-alias collision in target SVN working copy: '{proj_actual}' vs '{_to_project_rel(wc_rel, anc)}'"
        )
    if anc == delta_path and st.get("props") == "modified":
        raise Error(f"Target SVN file has local property changes: {_to_project_rel(wc_rel, delta_path)}")
    if anc != "." and anc != delta_path and st.get("props") == "modified":
        if st.get("item") in {"deleted", "missing"}:
            raise Error(f"Target SVN ancestor directory has local property changes: {proj_actual}")


def _target_text(path: Path, project_path: str) -> bytes:
    """Apply the same non-negotiable content check before any destructive action."""
    if is_link(path) or not path.is_file():
        raise Error(f"Expected a regular SVN target file: {project_path}")
    try:
        content = path.read_bytes()
        text_change(content, None)
    except (Error, OSError) as exc:
        raise Error(f"Unsupported SVN target '{project_path}': {exc}") from exc
    return content


@dataclass
class _FileTarget:
    delta: FileDelta
    path: str
    item: Optional[str]
    content: Optional[bytes]
    unversioned: bool
    parents: Tuple[str, ...]

    def native(self, kind, before, *, direct=False, add_add=False):
        return PlannedDelta(
            self.delta, kind, self.content, self.parents,
            merge_r1=before, merge_r2=self.delta.after,
            conflict_type="add_add" if add_add else "content",
            uses_dry_run_merge=direct,
        )


class _GroupPlanner:
    """Collect hard guards first, then choose only actions allowed by the request."""

    def __init__(self, group: _WcGroupInput, force: bool):
        self.group = group
        self.force = force
        self.plan = SvnGroupPlan(group.wc_rel, group.wc_path, group.status_map, group.ci_map)
        self.working_props: List[Tuple[str, Path]] = []
        self.base_props: List[Tuple[str, Path]] = []
        self.reverts: Dict[str, ForcedAction] = {}
        self.replacements: Dict[str, Tuple[ForcedAction, List[str]]] = {}
        self.checked_files: Set[str] = set()

    def project_path(self, rel):
        return _to_project_rel(self.group.wc_rel, rel)

    def warn(self, path, kind, message):
        self.plan.warnings.append({
            "path": path, "kind": kind, "message": f"{message}: {path}; inspect or retry with --force",
        })

    def build(self):
        group = self.group
        if group.ci_map is not None:
            collision = _find_disk_case_collision(group.wc_path, [d.path for d in group.local_deltas])
            if collision:
                actual, expected = collision
                raise Error(
                    f"Case-alias collision in target SVN working copy: "
                    f"'{self.project_path(actual)}' vs '{self.project_path(expected)}'"
                )
        for delta in group.local_deltas:
            for rel in _path_and_ancestors(delta.path):
                for key, status in _lookup_svn_status(rel, group.status_map, group.ci_map):
                    _check_target_or_ancestor_status(group.wc_rel, group.wc_path, delta.path, rel, key, status)

        self.info, self.under_deleted = _check_sparse_wc(group)
        for delta in group.local_deltas:
            planned = self.plan_delta(delta)
            if planned is not None:
                self.plan.planned_deltas.append(planned)
        _check_svn_properties(group.wc_path, self.working_props, self.base_props)

        # Restore ancestors before replacing blocking files and acting on leaf paths.
        def top_down(path):
            return path.count("/"), path

        actions = [self.reverts[key] for key in sorted(self.reverts, key=top_down)]
        for key in sorted(self.replacements, key=top_down):
            action, blocked = self.replacements[key]
            sample = ", ".join(blocked[:5])
            suffix = f" (+{len(blocked) - 5} more)" if len(blocked) > 5 else ""
            action.detail = f"replaces obstructing file with directory (unblocks {sample}{suffix})"
            actions.append(action)
        self.plan.forced_actions[:0] = actions
        self.plan.versioned_dirs_before_merge.update(self.plan.already_versioned_dirs)
        return self.plan

    def _inspect_ancestors(self, delta, ancestors):
        """Classify parents from the root, including children hidden by a deleted parent."""
        unversioned = False
        deleted_parent = None
        obstacle = None
        for rel in ancestors:
            path = self.group.wc_path / rel
            status = self.group.status_map.get(rel, {})
            item = status.get("item")
            if not item and deleted_parent:
                if rel in self.under_deleted:
                    item = deleted_parent
                else:
                    unversioned = True
            if item in {"unversioned", "ignored"}:
                unversioned = True
            kind = self.info.get(rel, {}).get("kind")
            absent = item in {"deleted", "missing"}
            if absent and kind not in {"dir", "file"}:
                raise Error(f"Cannot verify SVN ancestor type: {self.project_path(rel)}")
            if (path.exists() and not path.is_dir()) or (absent and kind == "file"):
                if kind == "dir" or path.is_dir():
                    raise Error(f"SVN ancestor node type differs from disk: {self.project_path(rel)}")
                obstacle = (rel, item, unversioned)
                break
            if unversioned:
                continue
            if absent:
                deleted_parent = item
                project_path = self.project_path(rel)
                self.base_props.append((project_path, path))
                if not self.force:
                    warning = "scheduled_deleted_ancestor" if item == "deleted" else "missing_ancestor_directory"
                    self.warn(project_path, warning, f"SVN ancestor is {item} (blocking '{self.project_path(delta.path)}')")
                elif delta.after is not None:
                    self.plan.versioned_dirs_before_merge.add(rel)
                    self.reverts.setdefault(rel, ForcedAction(
                        project_path, rel, f"revert_{item}_ancestor",
                        detail=f"shallowly restores {item} ancestor directory",
                    ))
            elif path.is_dir():
                self.plan.already_versioned_dirs.add(rel)
        return unversioned, deleted_parent, obstacle

    def _file_obstacle(self, delta, rel, item, unversioned):
        project_path = self.project_path(rel)
        path = self.group.wc_path / rel
        if rel not in self.checked_files:
            if path.exists():
                _target_text(path, project_path)
            if not unversioned:
                if self.group.status_map.get(rel, {}).get("props") == "modified":
                    raise Error(f"Target SVN file has local property changes: {project_path}")
                props = self.base_props if item in {"deleted", "missing"} else self.working_props
                props.append((project_path, path))
            self.checked_files.add(rel)
        if not self.force:
            self.warn(project_path, "type_obstruction", f"File blocks '{self.project_path(delta.path)}'")
            return None
        if delta.after is None:
            return PlannedDelta(delta, "delete_noop")
        if rel not in self.replacements:
            parents = self._new_parents(_ancestors_top_down(rel))
            action = ForcedAction(
                project_path, rel, "replace_file_with_dir", is_versioned=not unversioned,
                must_exist_on_disk=path.exists(), preversion_dirs=parents,
            )
            self.replacements[rel] = (action, [])
            self.plan.obstructed_files.add(rel)
            self.plan.versioned_dirs_before_merge.update((*parents, rel))
        self.replacements[rel][1].append(self.project_path(delta.path))
        return PlannedDelta(delta, "merge_add", merge_r2=delta.after)

    def _new_parents(self, ancestors):
        return tuple(p for p in ancestors if p not in self.plan.already_versioned_dirs and p not in self.reverts)

    def _directory_obstacle(self, target):
        group = self.group
        rel = target.delta.path
        detail = _validate_obstructing_dir_for_force(
            group.wc_rel, group.wc_path, rel, group.status_map, self.info, group.external_rels,
            self.working_props, self.base_props, target_is_unver=target.unversioned,
        )
        if not self.force:
            self.warn(target.path, "type_obstruction", f"Cannot overwrite {detail}")
            return None
        self.plan.obstructed_dirs.add(rel)
        action = "delete_obstructing_dir" if target.delta.after is None else "replace_dir_with_file"
        return self._forced(target, action, f"deletes {detail}")

    def plan_delta(self, delta):
        path = contained(self.group.wc_path, delta.path)
        ancestors = _ancestors_top_down(delta.path)
        unversioned, deleted_parent, obstacle = self._inspect_ancestors(delta, ancestors)
        if obstacle:
            return self._file_obstacle(delta, *obstacle)

        project_path = self.project_path(delta.path)
        item = self.group.status_map.get(delta.path, {}).get("item")
        if not item and deleted_parent:
            if delta.path in self.under_deleted:
                item = deleted_parent
            else:
                unversioned = True
        unversioned = unversioned or item in {"unversioned", "ignored"}
        directory = path.is_dir()
        if item in {"deleted", "missing"}:
            kind = self.info.get(delta.path, {}).get("kind")
            if kind not in {"file", "dir"} or (kind == "dir") != directory:
                # Never schedule a recursive deletion or restore a directory as a file.
                raise Error(f"Missing or inconsistent SVN node type ({kind}): {project_path}")
            self.base_props.append((project_path, path))
        elif not directory and not unversioned and path.exists():
            self.working_props.append((project_path, path))

        content = _target_text(path, project_path) if not directory and path.exists() else None
        target = _FileTarget(delta, project_path, item, content, unversioned, self._new_parents(ancestors))
        if directory:
            return self._directory_obstacle(target)
        if deleted_parent and not self.force:
            return None
        if delta.after is None:
            return self._delete(target)
        if item in {"deleted", "missing"}:
            return self._restore(target)
        if content is None:
            if delta.before is None:
                direct = all(p in self.plan.already_versioned_dirs for p in ancestors)
                return target.native("merge_add", None, direct=direct)
            if not self.force:
                self.warn(project_path, "edit_vs_delete", "Worktree edits a file absent from SVN")
                return None
            return self._forced(target, "edit_vs_delete_add", "re-adds a file deleted in SVN")
        if delta.before is None or unversioned:
            return self._add_or_preversion(target)
        if content and not delta.after and not self.force:
            self.warn(project_path, "empty_edit_onto_nonempty", "Empty edit would clear a non-empty SVN file")
            return None
        return target.native("merge_modify", delta.before, direct=True)

    def _forced(self, target, action, detail, *, keep=False, merge=False):
        delta = target.delta
        parents = target.parents if delta.after is not None else ()
        self.plan.versioned_dirs_before_merge.update(parents)
        self.plan.forced_actions.append(ForcedAction(
            target.path, delta.path, action, delta=delta, detail=detail,
            is_versioned=not target.unversioned, preversion_dirs=parents,
            kept_bytes=target.content if keep else None,
        ))
        if merge:
            add_add = delta.before is None or target.unversioned
            return target.native("forced_merge", b"" if add_add else delta.before, add_add=add_add)
        kind = "forced_delete" if delta.after is None else "forced_write"
        return PlannedDelta(delta, kind, target.content)

    def _delete(self, target):
        if target.item == "missing":
            action, detail = "delete_missing", "schedules deletion of a missing SVN file"
        elif target.content is None:
            return PlannedDelta(target.delta, "delete_noop")
        elif target.item == "deleted":
            action, detail = "delete_vs_kept_local", "removes a kept local file on an already-deleted SVN path"
        elif target.unversioned:
            action, detail = "delete_vs_unversioned", "deletes an unversioned file at the deleted path"
        elif target.item in {"modified", "added"} or target.content != target.delta.before:
            action, detail = "delete_vs_edit", "deletes an edited or locally added SVN file"
        else:
            return target.native("merge_delete", target.delta.before, direct=True)
        if not self.force:
            self.warn(target.path, action, f"Incoming deletion {detail}")
            return None
        return self._forced(target, action, detail)

    def _restore(self, target):
        incoming_add = target.delta.before is None
        kept = target.content is not None
        if not self.force:
            kind = "scheduled_deleted_target" if incoming_add else "edit_vs_delete"
            if kept:
                kind = "scheduled_deleted_with_local_file"
            self.warn(target.path, kind, f"SVN target is {target.item}" + (" with a kept local file" if kept else ""))
            return None
        if not kept:
            action = "scheduled_deleted_restore" if incoming_add else "edit_vs_delete_restore"
            return self._forced(target, action, f"restores {target.item} file and writes incoming content")
        if incoming_add and not target.delta.after and target.content:
            return self._forced(target, "truncate_empty_add", "restores and clears a kept local file", keep=True)
        return self._forced(
            target, "scheduled_deleted_keep_local_restore", "restores a file preserving its kept local content",
            keep=True, merge=target.content != target.delta.after,
        )

    def _add_or_preversion(self, target):
        incoming_edit = target.delta.before is not None
        same = target.content == target.delta.after
        if incoming_edit and not self.force:
            self.warn(target.path, "edit_vs_unversioned", "Worktree edits an unversioned file")
            return None
        if not same and not target.delta.after:
            if not self.force:
                self.warn(target.path, "empty_add_onto_nonempty", "Incoming empty file would clear a non-empty file")
                return None
            return self._forced(target, "truncate_empty_add", "clears existing file to match empty incoming file")
        if incoming_edit:
            return self._forced(target, "edit_vs_unversioned_add", "versions unversioned file", merge=not same)
        if target.unversioned:
            self.plan.versioned_dirs_before_merge.update(target.parents)
        if same:
            kind = "preversion_same" if target.unversioned else "versioned_add_same"
            return PlannedDelta(target.delta, kind, target.content, target.parents)
        kind = "preversion_merge" if target.unversioned else "versioned_add_merge"
        return target.native(kind, b"", direct=not target.unversioned, add_add=True)


def _batch_svn_add_dirs(wc_path: Path, local_dirs: List[str], env: dict):
    ordered = sorted(set(local_dirs), key=lambda p: (p.count("/"), p))
    for rel in ordered:
        svn(wc_path, "add", "--depth=empty", "--no-ignore", "--no-auto-props", "--", _peg(rel), extra_env=env)


def _batch_svn_add_files(wc_path: Path, local_files: List[str], env: dict):
    entries = [(rel, Path(rel)) for rel in sorted(set(local_files))]
    for chunk in svn_api.chunk_entries(entries):
        svn(
            wc_path, "add", "--no-ignore", "--no-auto-props", "--", *(arg for _, arg in chunk),
            extra_env=env,
        )


def _commit_and_expect_rev(wc_path: Path, message: str, expected_rev: int, env: dict):
    out = _decode_output(svn(wc_path, "commit", "-m", message, extra_env=env))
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
        for anc in _ancestors_top_down(pd.delta.path):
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
    _assert_zero_properties(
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
        if pd.merge_r2 is None:
            r2_delete_files.append(f"payload/{rel}")
        elif pd.merge_r1 is None:
            for anc in _ancestors_top_down(rel):
                if anc not in r1_dirs:
                    r2_new_dirs.add(anc)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(pd.merge_r2)
            r2_new_files.append(f"payload/{rel}")
        else:
            target.write_bytes(pd.merge_r2)

    if r2_new_dirs:
        r2_dir_paths = [f"payload/{d}" for d in r2_new_dirs]
        _batch_svn_add_dirs(wc_dir, r2_dir_paths, env)
        _assert_zero_properties(wc_dir, ".", r2_dir_paths)
    if r2_new_files:
        _batch_svn_add_files(wc_dir, r2_new_files, env)
        _assert_zero_properties(wc_dir, ".", r2_new_files)
    if r2_delete_files:
        entries = [(p, Path(p)) for p in sorted(set(r2_delete_files))]
        for chunk in svn_api.chunk_entries(entries):
            svn(wc_dir, "delete", "--", *(arg for _, arg in chunk), extra_env=env)

    _commit_and_expect_rev(wc_dir, "r2", 2, env)
    return _peg(repo_url + "/payload")


def _parse_svn_merge_output(result):
    """Parse native svn merge stdout/stderr notifications and conflict/skip summaries."""
    text_conflicts_notified: Set[str] = set()
    tree_conflicts_notified: Set[str] = set()
    prop_conflicts_notified: Set[str] = set()
    updated_notified: Set[str] = set()
    added_notified: Set[str] = set()
    deleted_notified: Set[str] = set()
    skipped_lines: List[str] = []
    summary_conflicts: Dict[str, int] = {}
    summary_skips = 0

    combined = _decode_output(result.stdout) + "\n" + _decode_output(result.stderr)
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
            elif c1 in {"A", "R"}:
                added_notified.add(local)
            elif c1 == "D":
                deleted_notified.add(local)

    return {
        "text_conflicts": text_conflicts_notified,
        "tree_conflicts": tree_conflicts_notified,
        "prop_conflicts": prop_conflicts_notified,
        "updated": updated_notified,
        "added": added_notified,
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
        dir_path = wc_path / rel
        if not dir_path.exists():
            dir_path.mkdir(parents=True, exist_ok=True)
        to_add.append(rel)
    if to_add:
        _batch_svn_add_dirs(wc_path, to_add, env)
        _assert_zero_properties(wc_path, wc_rel, to_add)
        versioned_tracker.update(to_add)


def _svn_add_single_zero_props(
    wc_path: Path, wc_rel: str, local_rel: str, env: dict, *, empty_dir: bool = False
):
    extra_flags = ("--depth=empty",) if empty_dir else ()
    svn(wc_path, "add", *extra_flags, "--no-ignore", "--no-auto-props", "--", _peg(local_rel), extra_env=env)
    _assert_zero_properties(wc_path, wc_rel, [local_rel])


@contextmanager
def _protect_kept_file(plan, act, group):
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
        expected = b"" if act.action == "truncate_empty_add" else act.kept_bytes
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
):
    wc_path = plan.wc_path
    wc_rel = plan.wc_rel
    target_path = contained(wc_path, act.local_rel)

    if act.action in {"revert_deleted_ancestor", "revert_missing_ancestor"}:
        if is_link(target_path):
            raise Error(f"Links are unsupported in target SVN working copy: {act.path}")
        svn(wc_path, "revert", "--depth=empty", "--", _peg(act.local_rel), extra_env=env)
        versioned_dirs.add(act.local_rel)
        return

    if act.action == "replace_file_with_dir":
        if is_link(target_path) or target_path.is_dir():
            raise Error(f"Obstructing file changed before forced replacement: {act.path}")
        if act.must_exist_on_disk and not target_path.is_file():
            raise Error(f"Obstructing file changed before forced replacement: {act.path}")
        if act.is_versioned:
            svn(wc_path, "delete", "--force", "--", _peg(act.local_rel), extra_env=env)
        if target_path.exists():
            target_path.unlink()
        _ensure_versioned_dirs(wc_path, wc_rel, list(act.preversion_dirs), versioned_dirs, env)
        target_path.mkdir()
        _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env, empty_dir=True)
        versioned_dirs.add(act.local_rel)
        return

    if act.action in {"replace_dir_with_file", "delete_obstructing_dir"}:
        if is_link(target_path) or not target_path.is_dir():
            raise Error(f"Obstructing directory changed before forced deletion: {act.path}")
        assert_no_nested_vcs(
            target_path, allow_root_git_file=False, allow_links=False, subject=f"Obstructing directory '{act.path}'"
        )
        if act.is_versioned:
            svn(wc_path, "delete", "--force", "--", _peg(act.local_rel), extra_env=env)
            if target_path.exists():
                rmtree_readonly(target_path)
        else:
            rmtree_readonly(target_path)
        if act.action == "replace_dir_with_file":
            _ensure_versioned_dirs(wc_path, wc_rel, list(act.preversion_dirs), versioned_dirs, env)
            target_path.write_bytes(act.delta.after)
            _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env)
        return

    if act.action == "delete_missing":
        if target_path.exists():
            raise Error(f"Missing file reappeared before deletion: {act.path}")
        svn(wc_path, "delete", "--", _peg(act.local_rel), extra_env=env)
        return

    if act.action == "delete_vs_edit":
        if is_link(target_path):
            raise Error(f"Links are unsupported in target SVN working copy: {act.path}")
        svn(wc_path, "delete", "--force", "--", _peg(act.local_rel), extra_env=env)
        if target_path.exists():
            target_path.unlink()
        return

    if act.action in {"delete_vs_unversioned", "delete_vs_kept_local"}:
        if is_link(target_path) or not target_path.is_file():
            raise Error(f"Target file changed before forced deletion: {act.path}")
        target_path.unlink()
        return

    if act.action == "edit_vs_delete_add":
        _ensure_versioned_dirs(wc_path, wc_rel, list(act.preversion_dirs), versioned_dirs, env)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(act.delta.after)
        _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env)
        return

    if act.action in {"edit_vs_delete_restore", "scheduled_deleted_restore"}:
        svn(wc_path, "revert", "--", _peg(act.local_rel), extra_env=env)
        target_path.write_bytes(act.delta.after)
        return

    if act.action == "scheduled_deleted_keep_local_restore":
        svn(wc_path, "revert", "--", _peg(act.local_rel), extra_env=env)
        atomic_write_bytes(target_path, act.kept_bytes)
        return

    if act.action == "edit_vs_unversioned_add":
        _ensure_versioned_dirs(wc_path, wc_rel, list(act.preversion_dirs), versioned_dirs, env)
        _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env)
        return

    if act.action == "truncate_empty_add":
        if not act.is_versioned:
            _ensure_versioned_dirs(wc_path, wc_rel, list(act.preversion_dirs), versioned_dirs, env)
            _svn_add_single_zero_props(wc_path, wc_rel, act.local_rel, env)
        elif act.kept_bytes is not None:
            svn(wc_path, "revert", "--", _peg(act.local_rel), extra_env=env)
        atomic_write_bytes(target_path, b"")
        return

    raise Error(f"Unsupported forced action '{act.action}' for {act.path}")


def _record_conflicts(group, wc_rel, deltas, paths):
    known = {entry["path"] for entry in group.conflicts}
    for pd in deltas:
        if pd.delta.path in paths:
            path = _to_project_rel(wc_rel, pd.delta.path)
            if path not in known:
                group.conflicts.append({"path": path, "type": pd.conflict_type})
                known.add(path)
    group.conflicts.sort(key=lambda c: c["path"])


def _check_notifications(plan, group, deltas, result, parsed, *, preview):
    """Validate notifications by operation, preserving diagnostics before further WC queries."""
    issues = []
    if result.returncode:
        detail = _decode_output(result.stderr or result.stdout).strip()
        issues.append(detail or f"svn merge failed with exit code {result.returncode}")
    for key, label in (("tree_conflicts", "Tree"), ("prop_conflicts", "Property")):
        if parsed[key] or parsed["summary_conflicts"].get(label, 0):
            paths = ", ".join(sorted(_to_project_rel(plan.wc_rel, p) for p in parsed[key]))
            issues.append(f"Unexpected SVN {label.lower()} conflict" + (f": {paths}" if paths else ""))
    if parsed["skipped_lines"] or parsed["summary_skips"]:
        issues.append("SVN merge reported skipped path(s): " + ", ".join(parsed["skipped_lines"] or ["unknown"]))

    conflicts = parsed["text_conflicts"]
    _record_conflicts(group, plan.wc_rel, deltas, conflicts)
    if parsed["summary_conflicts"].get("Text", len(conflicts)) != len(conflicts):
        issues.append("SVN reported unconfirmed text conflict(s)")
    expected = {pd.delta.path: pd for pd in deltas}
    parents = {p for pd in deltas if pd.kind == "merge_add" for p in _ancestors_top_down(pd.delta.path)}
    for key, label in (("deleted", "deletion"), ("added", "addition"), ("updated", "update"),
                       ("text_conflicts", "text conflict")):
        for path in sorted(parsed[key]):
            if key == "added" and path in parents:
                continue
            pd = expected.get(path)
            if pd is None or key not in pd.notifications:
                issues.append(f"Unexpected SVN {label}: {_to_project_rel(plan.wc_rel, path)}")
    for pd in deltas:
        path = pd.delta.path
        if path in conflicts and path in parsed["updated"]:
            issues.append(f"Contradictory SVN notifications: {_to_project_rel(plan.wc_rel, path)}")
        if preview and not any(path in parsed[key] for key in pd.notifications):
            if pd.target_bytes is None or pd.target_bytes != pd.delta.after:
                issues.append(f"SVN dry-run did not confirm: {_to_project_rel(plan.wc_rel, path)}")
    if issues:
        group.add_reason("; ".join(dict.fromkeys(issues)))


def _verify_formal_group(plan: SvnGroupPlan, group, merge_res, parsed: Optional[dict], added_local_paths: Set[str]):
    wc_rel = plan.wc_rel
    wc_path = plan.wc_path
    expected_delete_locals = {pd.delta.path for pd in plan.planned_deltas if pd.delta.after is None}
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
    normalize = str.casefold if plan.ci_map is not None else str
    before_deleted = {normalize(p) for p, st in before_status.items() if st.get("item") == "deleted"}
    allowed_subtrees = before_deleted | {normalize(p) for p in plan.obstructed_dirs}
    allowed_deletes = expected_delete_locals | plan.obstructed_files
    new_conflicts = set()
    for path, st in after_status.items():
        before = before_status.get(path, {})
        if st.get("tree-conflicted") == "true" and before.get("tree-conflicted") != "true":
            issues.append(f"Unexpected SVN tree conflict: {_to_project_rel(wc_rel, path)}")
        if st.get("props") == "conflicted" and before.get("props") != "conflicted":
            issues.append(f"Unexpected SVN property conflict: {_to_project_rel(wc_rel, path)}")
        if st.get("item") == "conflicted" and before.get("item") != "conflicted":
            new_conflicts.add(path)
        if st.get("item") == "deleted" and path not in allowed_deletes:
            if not any(normalize(p) in allowed_subtrees for p in _path_and_ancestors(path)):
                issues.append(f"Unexpected SVN deletion: {_to_project_rel(wc_rel, path)}")

    _record_conflicts(group, wc_rel, plan.planned_deltas, new_conflicts)
    for local in sorted(new_conflicts ^ notified):
        issues.append(f"SVN conflict notification/status mismatch: {_to_project_rel(wc_rel, local)}")

    prop_check_paths = [
        p for p in sorted(added_local_paths)
        if (wc_path / p).exists() and after_status.get(p, {}).get("item") not in {"unversioned", "ignored", "deleted"}
    ]
    if prop_check_paths:
        try:
            _assert_zero_properties(wc_path, wc_rel, prop_check_paths)
        except Error as exc:
            issues.append(str(exc))

    updates = parsed["updated"] if parsed is not None else set()
    for pd in plan.planned_deltas:
        local = pd.delta.path
        proj_rel = _to_project_rel(wc_rel, local)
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


def _preview_kept_edits(tmp_root, tag, deltas, env):
    """Run native diff3 in the disposable r1 checkout with the exact kept bytes."""
    url = _build_delta_repo(tmp_root, tag, deltas, set(), env)
    wc_dir = tmp_root / f"wc-{tag}"
    svn(wc_dir, "update", "-r", "1", "payload", extra_env=env)
    root = wc_dir / "payload"
    for pd in deltas:
        (root / pd.delta.path).write_bytes(pd.target_bytes)
    return root, url


def _preview_group(plan, group, url, kept_preview, env):
    group.forced.extend(act.payload() for act in plan.forced_actions)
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


def merge_to_svn(project, extracted: ExtractedDelta, svn_root: Path, transfer):
    require_svnadmin()
    check_svn_paths([svn_root, *(svn_root / rel for rel in transfer.files)])

    raw_groups = _plan_svn_groups(project, extracted, svn_root)
    plans = [_GroupPlanner(group_in, transfer.force).build() for group_in in raw_groups]

    for group_in, plan in zip(raw_groups, plans):
        transfer.prepare(
            plan.wc_rel,
            sorted(_to_project_rel(plan.wc_rel, d.path) for d in group_in.local_deltas),
        )

    # Normal mode (no --force): reject the entire transfer upfront (zero writes) if any structural warning exists.
    all_warnings = [warning for plan in plans for warning in plan.warnings]
    if all_warnings:
        summary_paths = ", ".join(dict.fromkeys(w["path"] for w in all_warnings[:5]))
        extra = f" (+{len(all_warnings) - 5} more)" if len(all_warnings) > 5 else ""
        reason = (
            f"Structural conflict(s) require confirmation before writing to SVN ({summary_paths}{extra}); "
            "inspect warnings or retry with --force"
        )
        transfer.reject_all(reason, all_warnings)
        return

    dry_run = transfer.dry_run
    env = _merge_env()
    tmp_root: Optional[Path] = None
    preparation_error = None
    try:
        # Prepare ALL ephemeral SVN repositories lazily BEFORE any formal write begins.
        prepared = []
        for idx, plan in enumerate(plans):
            group = transfer.groups[idx]
            deltas_for_repo = plan.dry_run_deltas if dry_run else plan.formal_merge_deltas
            kept = plan.kept_edits if dry_run else []
            if dry_run and (deltas_for_repo or kept):
                transfer.begin(group)
            if (deltas_for_repo or kept) and tmp_root is None:
                tmp_root = Path(tempfile.mkdtemp(dir=project.meta, prefix="svnmerge-"))
            payload_url = None
            if deltas_for_repo:
                dir_skeleton = plan.already_versioned_dirs if dry_run else plan.versioned_dirs_before_merge
                payload_url = _build_delta_repo(tmp_root, f"g{idx}", deltas_for_repo, dir_skeleton, env)
            kept_preview = _preview_kept_edits(tmp_root, f"k{idx}", kept, env) if kept else None
            prepared.append((plan, group, payload_url, kept_preview))
            transfer.current = None

        for plan, group, payload_url, kept_preview in prepared:
            transfer.begin(group)
            if dry_run:
                _preview_group(plan, group, payload_url, kept_preview, env)
                transfer.finish(group)
                if group.status == "incomplete":
                    break
                continue

            # Formal execution for this WC group.
            versioned_dirs = set(plan.already_versioned_dirs)
            added_local_paths: Set[str] = set()

            # 1) Execute authorized --force actions; append to group.forced ONLY after each action completes.
            for act in plan.forced_actions:
                with _protect_kept_file(plan, act, group):
                    _execute_forced_action(plan, act, versioned_dirs, env)
                group.forced.append(act.payload())
                if act.action in {
                    "replace_file_with_dir", "replace_dir_with_file", "edit_vs_delete_add",
                    "edit_vs_unversioned_add", "truncate_empty_add",
                }:
                    added_local_paths.add(act.local_rel)

            # 2) Pre-version unversioned Add-vs-Add parents (--depth=empty) and files (--no-auto-props).
            pre_dirs: List[str] = []
            pre_files: List[str] = []
            for pd in plan.planned_deltas:
                if pd.kind in {"preversion_same", "preversion_merge"}:
                    pre_dirs.extend(pd.preversion_dirs)
                    pre_files.append(pd.delta.path)
            if pre_dirs:
                _ensure_versioned_dirs(plan.wc_path, plan.wc_rel, pre_dirs, versioned_dirs, env)
                added_local_paths.update(pre_dirs)
            if pre_files:
                _batch_svn_add_files(plan.wc_path, pre_files, env)
                _assert_zero_properties(plan.wc_path, plan.wc_rel, pre_files)
                added_local_paths.update(pre_files)

            # 3) Execute native Foreign-Repository svn merge if this group has merge deltas.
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
                added_local_paths.update(parsed["added"])
                for pd in plan.formal_merge_deltas:
                    if pd.kind == "merge_add":
                        added_local_paths.add(pd.delta.path)

            # 4) Verify post-merge state via XML + native output + disk bytes.
            _verify_formal_group(plan, group, merge_res, parsed, added_local_paths)
            transfer.finish(group)
            if group.status == "incomplete":
                break
    except (Exception, KeyboardInterrupt) as exc:
        if not transfer.execution_started and not isinstance(exc, KeyboardInterrupt):
            preparation_error = exc
        else:
            transfer.fail(exc)
    finally:
        if tmp_root is not None:
            try:
                rmtree_readonly(tmp_root)
            except (Exception, KeyboardInterrupt) as exc:
                if preparation_error is not None:
                    transfer.fail(preparation_error)
                    preparation_error = None
                if isinstance(exc, KeyboardInterrupt):
                    transfer.fail(exc)
                else:
                    transfer.fail(f"Temporary merge repository cleanup failed: {exc}")
    if preparation_error is not None:
        raise preparation_error
