"""Shared transfer data and result policy. No native commands run here."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class GroupResult:
    path: str
    files: List[str]
    status: str = "not_run"
    reason: Optional[str] = None
    _conflicts: Dict[str, str] = field(default_factory=dict, init=False)
    _forced: List[dict] = field(default_factory=list, init=False)

    def add_reason(self, message: str) -> None:
        self.reason = "; ".join(filter(None, (self.reason, message)))

    def record_conflict(self, path: str, kind: str) -> None:
        self._conflicts.setdefault(path, kind)

    def record_forced(self, action: dict) -> None:
        self._forced.append(action)

    @property
    def conflicted(self) -> bool:
        return bool(self._conflicts)

    def payload(self) -> dict:
        result = {
            "path": self.path, "files": self.files, "status": self.status,
            "conflicts": [{"path": p, "type": self._conflicts[p]} for p in sorted(self._conflicts)],
            "forced": list(self._forced),
        }
        if self.reason is not None:
            result["reason"] = self.reason
        return result


@dataclass
class Transfer:
    source: str
    target: str
    dry_run: bool
    force: bool = False
    files: List[str] = field(default_factory=list, init=False)
    _groups: List[GroupResult] = field(default_factory=list, init=False)
    execution_started: bool = field(default=False, init=False)
    interrupted: bool = field(default=False, init=False)
    _errors: List[str] = field(default_factory=list, init=False)
    _warnings: List[dict] = field(default_factory=list, init=False)
    _release_failed: bool = field(default=False, init=False)

    def select(self, paths) -> List[str]:
        self.files = sorted(paths)
        return self.files

    def add_group(self, path: str, files: List[str]) -> GroupResult:
        group = GroupResult(path, files)
        self._groups.append(group)
        return group

    @property
    def write_started(self) -> bool:
        return self.execution_started and not self.dry_run

    @contextmanager
    def run_group(self, group: GroupResult):
        """Scope execution of one target group so status and failure evidence stay bound to it."""
        self.execution_started = True
        try:
            yield group
        except (Exception, KeyboardInterrupt) as exc:
            self.fail(exc, group=group)
        else:
            if group.reason:
                group.status = "incomplete"
            elif group.conflicted:
                group.status = "conflicted"
            else:
                group.status = self._success()

    def reject_group(self, group: GroupResult, reason: str) -> None:
        group.status = "rejected"
        group.add_reason(reason)

    def reject_all(self, reason: str, warnings=()) -> None:
        self._warnings.extend(warnings)
        for group in self._groups:
            group.status = "rejected"
        self._errors.append(reason)

    def fail(self, exc, *, group: Optional[GroupResult] = None) -> None:
        if isinstance(exc, KeyboardInterrupt):
            self.interrupted = True
            message = "Interrupted; inspect the target before retrying"
        else:
            message = str(exc) or type(exc).__name__
        if group is not None:
            group.status = "incomplete" if self.execution_started else "rejected"
            group.add_reason(message)
        else:
            self._errors.append(message)

    def release_failed(self, exc, *, operation: str = "merge") -> None:
        # Keep completed groups intact, including native conflict evidence.
        self._release_failed = self._status() != "rejected"
        if isinstance(exc, KeyboardInterrupt):
            self.interrupted = True
        self._errors.append(f"Lock release failed after {operation}: {str(exc) or type(exc).__name__}")

    def _success(self) -> str:
        return "planned" if self.dry_run and self.target != "svn" else "applied"

    def _status(self) -> str:
        if self._release_failed:
            return "incomplete"
        if self._errors:
            return "incomplete" if self.execution_started else "rejected"
        statuses = {g.status for g in self._groups}
        if "rejected" in statuses and not self.write_started:
            return "rejected"
        if statuses - {"applied", "planned", "conflicted"}:
            return "incomplete"
        return "conflicted" if "conflicted" in statuses else self._success()

    def result(self) -> dict:
        groups = [group.payload() for group in self._groups]
        payload = {
            "source": self.source,
            "target": self.target,
            "dry_run": self.dry_run,
            "force": self.force,
            "status": self._status(),
            "files": self.files,
            "conflicts": [item for group in groups for item in group["conflicts"]],
            "forced": [item for group in groups for item in group["forced"]],
            "groups": groups,
        }
        reasons = [group.reason for group in self._groups if group.reason]
        if reasons or self._errors:
            payload["reason"] = "; ".join(dict.fromkeys(reasons + self._errors))
        if self.interrupted:
            payload["interrupted"] = True
        if self._warnings:
            payload["warnings"] = self._warnings
        return payload
