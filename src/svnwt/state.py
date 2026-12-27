"""Project state validation, opening, persistence and worktree registrations."""
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import time
from typing import Dict, Tuple

from .config import (
    Config, Project, meta_dir, reject_json_constant, resolve_abs, state_path, valid_worktree_name,
)
from .files import atomic_write_bytes, validate_local_ignore_pattern
from .process import Error

STATE_SCHEMA = 5
COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def config_from_state(root, state) -> Config:
    try:
        svn_cfg = state["svn"]
        raw_path, raw_wt = svn_cfg["path"], state["worktrees_dir"]
        if not isinstance(raw_path, str) or Path(raw_path).is_absolute():
            raise ValueError("svn.path must be a project-relative path")
        if not isinstance(raw_wt, str) or Path(raw_wt).is_absolute():
            raise ValueError("worktrees_dir must be a project-relative path")
        return Config.build(root, svn_cfg["url"], svn_cfg["repository_uuid"], raw_path, raw_wt)
    except (KeyError, TypeError, ValueError) as exc:
        raise Error(f"Invalid project state: {exc}") from exc


def _check_commit(commit, label: str, *, expected_len=None) -> str:
    if not isinstance(commit, str) or not COMMIT_ID.fullmatch(commit):
        raise Error(f"Invalid state file: {label}")
    if expected_len is not None and len(commit) != expected_len:
        raise Error(f"Invalid state file: {label}")
    return commit


@dataclass(frozen=True)
class ProjectState:
    """One validated registration snapshot. Only this module knows the disk layout."""

    config: Config
    baseline: str
    ignores: Tuple[str, ...] = ()
    worktrees: Dict[str, str] = field(default_factory=dict)

    def payload(self) -> dict:
        config = self.config
        return {
            "schema": STATE_SCHEMA,
            "svn": {"path": config.svn_rel, "url": config.url, "repository_uuid": config.repository_uuid},
            "worktrees_dir": config.worktrees_rel,
            "ignores": list(self.ignores),
            "worktrees": {name: {"base": base} for name, base in self.worktrees.items()},
            "baseline": self.baseline,
        }

    def recorded_base(self, name: str) -> str:
        if name not in self.worktrees:
            raise Error(f"Unknown workspace: {name}")
        return self.worktrees[name]

    def workspace(self, name: str) -> Path:
        if name == "svn":
            return self.config.svn_path
        self.recorded_base(name)
        return self.config.worktree_path(name)

    def registered(self, name: str, base: str) -> "ProjectState":
        if not valid_worktree_name(name):
            raise Error(f"Invalid state file: invalid worktree entry {name!r}")
        _check_commit(base, f"worktree {name!r} has an invalid base", expected_len=len(self.baseline))
        return replace(self, worktrees={**self.worktrees, name: base})

    def unregistered(self, name: str) -> "ProjectState":
        self.recorded_base(name)
        worktrees = dict(self.worktrees)
        del worktrees[name]
        return replace(self, worktrees=worktrees)


def _decode_state(root, state) -> ProjectState:
    config = config_from_state(root, state)
    baseline = _check_commit(state.get("baseline"), "expected a full baseline commit ID")
    raw_ignores = state.get("ignores")
    if not isinstance(raw_ignores, list) or not all(isinstance(item, str) for item in raw_ignores):
        raise Error("Invalid state file: ignores must be a list of strings")
    ignores = tuple(validate_local_ignore_pattern(pattern) for pattern in raw_ignores)
    raw_worktrees = state.get("worktrees")
    if not isinstance(raw_worktrees, dict):
        raise Error("Invalid state file: worktrees must be a JSON object")
    worktrees: Dict[str, str] = {}
    for name, entry in raw_worktrees.items():
        if not valid_worktree_name(name) or not isinstance(entry, dict):
            raise Error(f"Invalid state file: invalid worktree entry {name!r}")
        if set(entry) != {"base"}:
            raise Error(f"Invalid state file: worktree {name!r} must contain only base")
        worktrees[name] = _check_commit(
            entry["base"], f"worktree {name!r} has an invalid base", expected_len=len(baseline),
        )
    return ProjectState(config, baseline, ignores, worktrees)


def save(path: Path, value) -> None:
    payload = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload)


def read_state_file(root: Path, state_file: Path) -> ProjectState:
    raw = None
    for attempt in range(10):
        try:
            raw = state_file.read_text(encoding="utf-8")
            break
        except FileNotFoundError as exc:
            raise Error("Project is not initialized; run svnwt init") from exc
        except PermissionError:
            if os.name != "nt" or attempt == 9:
                raise
            time.sleep(0.01)
    try:
        state = json.loads(raw, parse_constant=reject_json_constant)
    except ValueError as exc:
        raise Error(f"Invalid state file {state_file}: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema") != STATE_SCHEMA:
        raise Error(
            f"Unsupported or corrupted state schema (expected schema {STATE_SCHEMA}); "
            f"preserve .svnwt and its Git history, and use a matching svnwt version for this project"
        )
    return _decode_state(root, state)


def open_project(root) -> Tuple[Project, ProjectState]:
    root = resolve_abs(root)
    meta = meta_dir(root)
    sf = state_path(meta)
    if not sf.exists():
        if (meta / "repo").exists():
            raise Error("Incomplete initialization: preserve .svnwt/repo for inspection")
        raise Error("Project is not initialized; run svnwt init")
    state = read_state_file(root, sf)
    return Project(state.config), state


def read_state(project: Project) -> ProjectState:
    state = read_state_file(project.config.root, project.state_file)
    if state.config != project.config:
        raise Error("Project state configuration differs from initialized project")
    return state


def write_state(project: Project, state: ProjectState) -> None:
    if state.config != project.config:
        raise Error("Cannot write state for another project")
    save(project.state_file, state.payload())
