"""Read-only authorization and planning for all affected SVN working copies."""
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
import xml.etree.ElementTree as ET

from . import svn as svn_api
from .config import contained, is_link
from .delta import FileDelta
from .files import (
    PathSelection, ancestors_top_down, find_disk_case_collision, is_case_insensitive, path_and_ancestors, text_change,
)
from .process import Error, decode_output, svn_capture


class Action(str, Enum):
    DELETE_MISSING = "delete_missing"
    DELETE_VS_KEPT_LOCAL = "delete_vs_kept_local"
    DELETE_VS_UNVERSIONED = "delete_vs_unversioned"
    DELETE_VS_EDIT = "delete_vs_edit"
    EDIT_VS_DELETE_ADD = "edit_vs_delete_add"
    EDIT_VS_DELETE_RESTORE = "edit_vs_delete_restore"
    SCHEDULED_DELETED_RESTORE = "scheduled_deleted_restore"
    SCHEDULED_DELETED_KEEP_LOCAL_RESTORE = "scheduled_deleted_keep_local_restore"
    TRUNCATE_EMPTY_ADD = "truncate_empty_add"
    EDIT_VS_UNVERSIONED_ADD = "edit_vs_unversioned_add"
    ADD_VS_UNVERSIONED = "add_vs_unversioned"


@dataclass(frozen=True)
class ForcedAction:
    path: str
    action: Action
    delta: FileDelta
    detail: Optional[str] = None
    adds_file: bool = False
    kept_bytes: Optional[bytes] = None
    parents: Tuple[str, ...] = ()

    @property
    def local_rel(self) -> str:
        return self.delta.path

    def payload(self) -> dict:
        data = {"path": self.path, "action": self.action.value}
        if self.detail:
            data["detail"] = self.detail
        return data


@dataclass(frozen=True)
class PlannedDelta:
    delta: FileDelta
    target_bytes: Optional[bytes] = None
    native: bool = False
    merge_r1: Optional[bytes] = None
    conflict_type: str = "content"
    uses_dry_run_merge: bool = False


@dataclass
class _WcGroupInput:
    wc_rel: str
    wc_path: Path
    status_map: dict
    ci_map: Optional[Dict[str, List[Tuple[str, dict]]]]
    local_deltas: List[FileDelta]


@dataclass
class SvnGroupPlan:
    wc_rel: str
    wc_path: Path
    files: List[str]
    before_status: Dict[str, dict]
    ignore_case: bool
    planned_deltas: List[PlannedDelta] = field(default_factory=list)
    forced_actions: List[ForcedAction] = field(default_factory=list)
    warnings: List[dict] = field(default_factory=list)
    already_versioned_dirs: Set[str] = field(default_factory=set)
    added_files: Set[str] = field(default_factory=set)
    added_dirs: Set[str] = field(default_factory=set)
    deleted_files: Set[str] = field(default_factory=set)

    def expect_addition(self, delta: FileDelta, parents) -> None:
        self.added_files.add(delta.path)
        self.added_dirs.update(parents)

    @property
    def versioned_dirs_before_merge(self) -> Set[str]:
        return self.already_versioned_dirs | {path for act in self.forced_actions for path in act.parents}

    @property
    def formal_merge_deltas(self) -> List[PlannedDelta]:
        return [pd for pd in self.planned_deltas if pd.native]

    @property
    def kept_edits(self) -> List[PlannedDelta]:
        kept = {act.local_rel for act in self.forced_actions if act.kept_bytes is not None}
        return [
            pd for pd in self.formal_merge_deltas if pd.delta.path in kept and pd.conflict_type == "content"
        ]

    @property
    def dry_run_deltas(self) -> List[PlannedDelta]:
        return [pd for pd in self.planned_deltas if pd.uses_dry_run_merge]


def to_project_rel(wc_rel: str, local_rel: str) -> str:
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


def plan_groups(sources: List[dict], deltas: List[FileDelta], svn_root: Path, *, force: bool) -> List[SvnGroupPlan]:
    groups = _group_by_working_copy(sources, deltas, svn_root)
    return [_GroupPlanner(group, force).build() for group in groups]


def _group_by_working_copy(sources: List[dict], deltas: List[FileDelta], svn_root: Path) -> List[_WcGroupInput]:
    manifest_sources = {entry["path"]: entry for entry in sources}

    copies, _, missing_externals = svn_api.discover_wcs(svn_root, no_ignore=True, strict_externals=False)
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
    for delta in deltas:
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
            if actual_owner == ".":
                svn_api.check_wc_identity(
                    actual_wc, expected_src["url"], expected_src["repository_uuid"],
                    mismatch_prefix="SVN working copy", mismatch_suffix="differs from initialized project",
                )
            else:
                svn_api.check_wc_identity(
                    actual_wc, expected_src["url"], expected_src["repository_uuid"],
                    mismatch_prefix=f"SVN external identity mismatch at '{actual_owner}':",
                    mismatch_suffix="differs from baseline",
                )
            verified_wcs.add(actual_owner)
        local_rel = _to_wc_rel(actual_owner, delta.path)
        grouped.setdefault(actual_owner, []).append(
            FileDelta(path=local_rel, before=delta.before, after=delta.after)
        )

    ordered_keys = sorted(grouped.keys(), key=lambda key: (0 if key == "." else 1, key))
    result: List[_WcGroupInput] = []
    for wc_rel in ordered_keys:
        wc, smap, ci_map = actual_wcs[wc_rel]
        result.append(_WcGroupInput(wc_rel, wc, smap, ci_map, grouped[wc_rel]))
    return result


def _assert_expected_svn_info_stderr(res) -> None:
    if res.returncode != 0:
        stderr_text = decode_output(res.stderr)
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
    env = svn_api.merge_env()
    found: Dict[str, dict] = {}
    for chunk in svn_api.chunk_entries(entries):
        res = svn_capture(wc_path, "info", "--xml", *(arg for _, arg in chunk), extra_env=env, progress=False)
        if decode_output(res.stdout).strip():
            try:
                doc = ET.fromstring(res.stdout)
            except ET.ParseError as exc:
                raise Error(f"Unexpected SVN info XML while checking target paths: {exc}") from exc
            for entry in doc.findall("entry"):
                rel = svn_api.resolve_xml_target(wc_path, entry.attrib.get("path", ""), by_key)
                found[rel] = {
                    "kind": entry.attrib.get("kind"),
                    "depth": entry.findtext("wc-info/depth"),
                }
        _assert_expected_svn_info_stderr(res)
    return found


def _check_sparse_wc(group_in: _WcGroupInput) -> Dict[str, dict]:
    """Inspect versioned ancestors, missing leaves and possible depth=exclude nodes."""
    wc_rel, wc_path = group_in.wc_rel, group_in.wc_path
    inspected_nodes = {".": wc_path}
    absent_targets = set()
    for delta in group_in.local_deltas:
        for rel in ancestors_top_down(delta.path) + [delta.path]:
            item = group_in.status_map.get(rel, {}).get("item")
            path = wc_path / rel
            if path.is_dir() and rel == delta.path:
                break
            if path.exists() and rel != delta.path and not path.is_dir():
                raise Error(f"File blocks SVN parent directory: {to_project_rel(wc_rel, rel)}")
            if item == "unversioned":
                break
            if path.is_dir() or item in {"deleted", "missing"}:
                inspected_nodes[rel] = path
            elif not path.exists() and not item:
                absent_targets.add(rel)

    known_wc_info: Dict[str, dict] = {}
    entries = sorted(inspected_nodes.items())
    by_key = svn_api.build_path_index(entries)
    for chunk in svn_api.chunk_entries(entries):
        doc = svn_api.xml(wc_path, "info", *(arg for _, arg in chunk))
        for entry in doc.findall("entry"):
            rel = svn_api.resolve_xml_target(wc_path, entry.attrib.get("path", ""), by_key)
            depth = entry.findtext("wc-info/depth")
            if depth and depth != "infinity":
                proj_rel = to_project_rel(wc_rel, rel)
                raise Error(f"Sparse SVN working copy (depth={depth}) is unsupported: {proj_rel}")
            known_wc_info[rel] = {
                "kind": entry.attrib.get("kind"),
                "depth": depth,
            }

    if absent_targets:
        found_absent = _probe_wc_info(wc_path, sorted(absent_targets))
        for rel, meta in sorted(found_absent.items()):
            depth = meta.get("depth") or "exclude"
            proj_rel = to_project_rel(wc_rel, rel)
            raise Error(f"Sparse SVN working copy (depth={depth}) is unsupported: {proj_rel}")

    return known_wc_info


def _check_svn_properties(
    wc_path: Path,
    working_entries: List[Tuple[str, Path]],
    base_entries: List[Tuple[str, Path]],
) -> None:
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


def assert_zero_properties(wc_path: Path, wc_rel: str, local_paths: List[str]) -> None:
    entries = [(to_project_rel(wc_rel, rel), wc_path / rel) for rel in sorted(set(local_paths))]
    _check_svn_properties(wc_path, entries, [])


def _check_node_status(wc_path: Path, proj_actual: str, st: dict, *, kind: str = "path") -> None:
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
    proj_actual = to_project_rel(wc_rel, actual_key)
    _check_node_status(wc_path, proj_actual, st, kind="path" if anc == delta_path else "directory")
    if actual_key != anc:
        raise Error(
            f"Case-alias collision in target SVN working copy: '{proj_actual}' vs '{to_project_rel(wc_rel, anc)}'"
        )
    if anc == delta_path and st.get("props") == "modified":
        raise Error(f"Target SVN file has local property changes: {to_project_rel(wc_rel, delta_path)}")
    if st.get("item") == "ignored":
        raise Error(f"Ignored SVN path is outside merge scope: {proj_actual}")
    if anc != delta_path and st.get("item") in {"deleted", "missing"}:
        raise Error(f"Cannot restore {st['item']} SVN ancestor: {proj_actual}")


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

    def native(self, before: Optional[bytes], *, direct: bool = False, add_add: bool = False) -> PlannedDelta:
        return PlannedDelta(
            self.delta, self.content, native=True, merge_r1=before,
            conflict_type="add_add" if add_add else "content",
            uses_dry_run_merge=direct,
        )


class _GroupPlanner:
    """Collect hard guards first, then choose only actions allowed by the request."""

    def __init__(self, group: _WcGroupInput, force: bool):
        self.group = group
        self.force = force
        files = sorted(self.project_path(delta.path) for delta in group.local_deltas)
        self.plan = SvnGroupPlan(group.wc_rel, group.wc_path, files, group.status_map, group.ci_map is not None)
        self.working_props: List[Tuple[str, Path]] = []
        self.base_props: List[Tuple[str, Path]] = []

    def project_path(self, rel: str) -> str:
        return to_project_rel(self.group.wc_rel, rel)

    def warn(self, path: str, kind: str, message: str) -> None:
        self.plan.warnings.append({
            "path": path, "kind": kind, "message": f"{message}: {path}; inspect or retry with --force",
        })

    def build(self) -> SvnGroupPlan:
        group = self.group
        if group.ci_map is not None:
            collision = find_disk_case_collision(group.wc_path, [d.path for d in group.local_deltas])
            if collision:
                actual, expected = collision
                raise Error(
                    f"Case-alias collision in target SVN working copy: "
                    f"'{self.project_path(actual)}' vs '{self.project_path(expected)}'"
                )
        for delta in group.local_deltas:
            for rel in path_and_ancestors(delta.path):
                for key, status in _lookup_svn_status(rel, group.status_map, group.ci_map):
                    _check_target_or_ancestor_status(group.wc_rel, group.wc_path, delta.path, rel, key, status)

        wc_info = _check_sparse_wc(group)
        for delta in group.local_deltas:
            planned = self.plan_delta(delta, wc_info)
            if planned is not None:
                self.plan.planned_deltas.append(planned)
        _check_svn_properties(group.wc_path, self.working_props, self.base_props)

        return self.plan

    def plan_delta(self, delta: FileDelta, wc_info: Dict[str, dict]) -> Optional[PlannedDelta]:
        group = self.group
        path = contained(group.wc_path, delta.path)
        ancestors = ancestors_top_down(delta.path)
        parents = []
        under_unversioned = False
        for rel in ancestors:
            parent = group.wc_path / rel
            if parent.exists() and not parent.is_dir():
                raise Error(f"File blocks SVN parent directory: {self.project_path(rel)}")
            if group.status_map.get(rel, {}).get("item") == "unversioned":
                under_unversioned = True
            if under_unversioned or not parent.exists():
                parents.append(rel)
            else:
                self.plan.already_versioned_dirs.add(rel)

        project_path = self.project_path(delta.path)
        item = group.status_map.get(delta.path, {}).get("item")
        if path.is_dir():
            raise Error(f"Cannot replace SVN target directory: {project_path}")
        # SVN does not enumerate children of an unversioned directory.
        if under_unversioned and path.exists() and not item:
            raise Error(f"Unknown SVN status below unversioned directory: {project_path}")
        unversioned = item == "unversioned"
        if item in {"deleted", "missing"}:
            kind = wc_info.get(delta.path, {}).get("kind")
            if kind != "file":
                raise Error(f"Missing or inconsistent SVN node type ({kind}): {project_path}")
            self.base_props.append((project_path, path))
        elif not unversioned and path.exists():
            self.working_props.append((project_path, path))

        content = _target_text(path, project_path) if path.exists() else None
        target = _FileTarget(delta, project_path, item, content, unversioned, tuple(parents))
        if delta.after is None:
            self.plan.deleted_files.add(delta.path)
            return self._delete(target)
        if item in {"deleted", "missing"}:
            return self._restore(target)
        if content is None:
            if delta.before is None:
                self.plan.expect_addition(delta, parents)
                return target.native(None, direct=not parents)
            if not self.force:
                self.warn(project_path, "edit_vs_delete", "Worktree edits a file absent from SVN")
                return None
            return self._forced(target, Action.EDIT_VS_DELETE_ADD, "re-adds a file deleted in SVN")
        if delta.before is None or unversioned:
            return self._merge_existing_add(target)
        if content and not delta.after and not self.force:
            self.warn(project_path, "empty_edit_onto_nonempty", "Empty edit would clear a non-empty SVN file")
            return None
        return target.native(delta.before, direct=True)

    def _forced(self, target: _FileTarget, action: Action, detail: str, *, keep: bool = False, merge: bool = False):
        delta = target.delta
        parents = target.parents if delta.after is not None else ()
        adds_file = action == Action.EDIT_VS_DELETE_ADD or (target.unversioned and delta.after is not None)
        forced = ForcedAction(
            target.path, action, delta=delta, detail=detail,
            adds_file=adds_file, parents=parents,
            kept_bytes=target.content if keep else None,
        )
        self.plan.forced_actions.append(forced)
        if adds_file:
            self.plan.expect_addition(delta, parents)
        if merge:
            add_add = delta.before is None or target.unversioned
            return target.native(b"" if add_add else delta.before, add_add=add_add)
        return PlannedDelta(delta, target.content)

    def _delete(self, target: _FileTarget) -> Optional[PlannedDelta]:
        if target.item == "missing":
            action, detail = Action.DELETE_MISSING, "schedules deletion of a missing SVN file"
        elif target.content is None:
            return PlannedDelta(target.delta)
        elif target.item == "deleted":
            action, detail = Action.DELETE_VS_KEPT_LOCAL, "removes a kept local file on an already-deleted SVN path"
        elif target.unversioned:
            action, detail = Action.DELETE_VS_UNVERSIONED, "deletes an unversioned file at the deleted path"
        elif target.item in {"modified", "added"} or target.content != target.delta.before:
            action, detail = Action.DELETE_VS_EDIT, "deletes an edited or locally added SVN file"
        else:
            return target.native(target.delta.before, direct=True)
        if not self.force:
            self.warn(target.path, action.value, f"Incoming deletion {detail}")
            return None
        return self._forced(target, action, detail)

    def _restore(self, target: _FileTarget) -> Optional[PlannedDelta]:
        incoming_add = target.delta.before is None
        kept = target.content is not None
        if not self.force:
            kind = "scheduled_deleted_target" if incoming_add else "edit_vs_delete"
            if kept:
                kind = "scheduled_deleted_with_local_file"
            self.warn(target.path, kind, f"SVN target is {target.item}" + (" with a kept local file" if kept else ""))
            return None
        if not kept:
            action = Action.SCHEDULED_DELETED_RESTORE if incoming_add else Action.EDIT_VS_DELETE_RESTORE
            return self._forced(target, action, f"restores {target.item} file and writes incoming content")
        if incoming_add and not target.delta.after and target.content:
            return self._forced(target, Action.TRUNCATE_EMPTY_ADD, "restores and clears a kept local file", keep=True)
        return self._forced(
            target, Action.SCHEDULED_DELETED_KEEP_LOCAL_RESTORE, "restores a file preserving its kept local content",
            keep=True, merge=target.content != target.delta.after,
        )

    def _merge_existing_add(self, target: _FileTarget) -> Optional[PlannedDelta]:
        incoming_edit = target.delta.before is not None
        same = target.content == target.delta.after
        if target.unversioned and not self.force:
            kind = "edit_vs_unversioned" if incoming_edit else Action.ADD_VS_UNVERSIONED.value
            self.warn(target.path, kind, "Incoming change would register an unversioned file")
            return None
        if not same and not target.delta.after:
            if not self.force:
                self.warn(target.path, "empty_add_onto_nonempty", "Incoming empty file would clear a non-empty file")
                return None
            return self._forced(target, Action.TRUNCATE_EMPTY_ADD, "clears existing file to match empty incoming file")
        if target.unversioned:
            action = Action.EDIT_VS_UNVERSIONED_ADD if incoming_edit else Action.ADD_VS_UNVERSIONED
            return self._forced(target, action, "versions unversioned file", merge=not same)
        if same:
            return PlannedDelta(target.delta, target.content)
        return target.native(b"", direct=True, add_add=True)
