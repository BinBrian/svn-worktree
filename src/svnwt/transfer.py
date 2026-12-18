"""Shared transfer data and result policy. No native commands run here."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class FileDelta:
    path: str
    before: Optional[bytes]
    after: Optional[bytes]


@dataclass
class ExtractedDelta:
    source: str
    deltas: List[FileDelta]
    manifest_commit: Optional[str] = None
    raw_patch: Optional[bytes] = None
    owners: Dict[str, str] = field(default_factory=dict)


@dataclass
class GroupResult:
    path: str
    files: List[str]
    status: str = "not_run"
    conflicts: List[dict] = field(default_factory=list)
    forced: List[dict] = field(default_factory=list)
    reason: Optional[str] = None

    def add_reason(self, message):
        self.reason = "; ".join(filter(None, (self.reason, message)))

    def payload(self):
        return {key: value for key, value in vars(self).items() if value is not None}


@dataclass
class Transfer:
    source: str
    target: str
    dry_run: bool
    files: List[str]
    force: bool = False
    groups: List[GroupResult] = field(default_factory=list)
    current: Optional[GroupResult] = None
    execution_started: bool = False
    interrupted: bool = False
    errors: List[str] = field(default_factory=list)
    warnings: List[dict] = field(default_factory=list)

    def prepare(self, path, files):
        group = GroupResult(path, files)
        self.groups.append(group)
        return group

    def begin(self, group):
        # An explicit preview executes a command too. Internal safety probes
        # before a real apply remain preflight and never call begin().
        self.current = group
        self.execution_started = True

    @property
    def write_started(self):
        return self.execution_started and not self.dry_run

    def finish(self, group):
        if group.reason:
            group.status = "incomplete"
        elif group.conflicts:
            group.status = "conflicted"
        else:
            group.status = self._success()
        self.current = None

    def reject_all(self, reason, warnings=()):
        for warning in warnings:
            self.warnings.append(warning)
        if self.groups:
            for group in self.groups:
                group.status = "rejected"
        self.errors.append(reason)
        self.current = None

    def fail(self, exc):
        if isinstance(exc, KeyboardInterrupt):
            self.interrupted = True
            message = "Interrupted; inspect the target before retrying"
        else:
            message = str(exc) or type(exc).__name__
        if self.current is not None:
            group = self.current
            group.status = "incomplete" if self.execution_started else "rejected"
            group.add_reason(message)
            self.current = None
        else:
            self.errors.append(message)

    def _success(self):
        return "planned" if self.dry_run and self.target != "svn" else "applied"

    def _status(self):
        if self.errors:
            return "incomplete" if self.execution_started else "rejected"
        statuses = {g.status for g in self.groups}
        if "rejected" in statuses and not self.write_started:
            return "rejected"
        if statuses - {"applied", "planned", "conflicted"}:
            return "incomplete"
        return "conflicted" if "conflicted" in statuses else self._success()

    def result(self):
        payload = {
            "source": self.source,
            "target": self.target,
            "dry_run": self.dry_run,
            "force": self.force,
            "status": self._status(),
            "files": self.files,
            "conflicts": [item for group in self.groups for item in group.conflicts],
            "forced": [item for group in self.groups for item in group.forced],
            "groups": [group.payload() for group in self.groups],
        }
        reasons = [group.reason for group in self.groups if group.reason]
        if reasons or self.errors:
            payload["reason"] = "; ".join(dict.fromkeys(reasons + self.errors))
        if self.interrupted:
            payload["interrupted"] = True
        if self.warnings:
            payload["warnings"] = self.warnings
        return payload


def record_release_failure(result, exc):
    """Preserve completed groups even if releasing the workspace lock fails."""
    if result["status"] != "rejected":
        result["status"] = "incomplete"
    if isinstance(exc, KeyboardInterrupt):
        result["interrupted"] = True
    note = f"Lock release failed after {result.get('operation', 'merge')}: {str(exc) or type(exc).__name__}"
    result["reason"] = "; ".join(filter(None, (result.get("reason"), note)))
    return result
