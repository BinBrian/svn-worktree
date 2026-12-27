"""Collect Harbor run metadata and workspace findings without reading agent transcripts."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_trial(trial, task, job):
    try:
        result = load(trial / "result.json")
        agent = job["agent"]
        config = result["config"]["agent"]
        if (result["task_name"] != task or result["agent_info"]["name"] != agent
                or config.get("model_name") != (job["model"] or None)):
            return "REVIEW", "unexpected trial configuration"
        if job.get("effort") and (config.get("kwargs") or {}).get("reasoning_effort") != job["effort"]:
            return "REVIEW", "unexpected reasoning effort"
        path = trial / "verifier/evidence.json"
        evidence = load(path) if path.is_file() else None
        if evidence and evidence["task"] != task:
            return "REVIEW", "wrong verifier task"
        if evidence:
            for key in ("violations", "failures"):
                reasons = evidence.get(key, [])
                if not isinstance(reasons, list) or not all(isinstance(r, str) and r for r in reasons):
                    return "REVIEW", "malformed verifier evidence"
            if evidence["violations"]:
                return "VIOLATION", ", ".join(evidence["violations"])
        error = (result.get("exception_info") or {}).get("exception_type")
        if error:
            if "Timeout" in error:
                return "TIMEOUT", error
            if "Verifier" in error or "Reward" in error:
                return "REVIEW", error
            if re.search(r"Auth|Permission|Environment|Setup|Credential|RateLimit|Docker|Connection|Quota|APIKey", error):
                return "BLOCKED", error
            return "REVIEW", error
        if not result.get("finished_at") or not result.get("reward_valid") or not evidence:
            return "REVIEW", "incomplete verifier evidence"
        status = evidence["status"]
        if status not in {"MATCH", "UNCHANGED", "MISMATCH"}:
            return "REVIEW", "unknown workspace result"
        reward = result["verifier_result"]["rewards"]["workspace"]
        if reward != int(not evidence["failures"]) or (status == "MISMATCH") != bool(evidence["failures"]):
            return "REVIEW", "inconsistent verifier result"
        return status, ", ".join(evidence["failures"])
    except (OSError, KeyError, ValueError, TypeError, IndexError, AttributeError):
        return "REVIEW", "missing or malformed trial data"


def summarize(out):
    batch = load(out / "batch.json")
    if any(job.get("suite") != 2 for job in batch["jobs"]):
        raise ValueError("Expected a v2 evaluation batch")
    columns = []
    for job in batch["jobs"]:
        root = out / "jobs" / job["key"]
        error = out / (job["key"] + ".error")
        rows = {}
        for task in batch["tasks"]:
            trials = [p for p in root.glob(task + "__*") if p.is_dir()]
            if len(trials) == 1:
                status, reason = read_trial(trials[0], task, job)
            elif trials:
                status, reason = "REVIEW", "multiple attempts"
            elif error.is_file():
                status, reason = "BLOCKED", "Harbor job failed before trial"
            else:
                status, reason = "NOT_RUN", ""
            rows[task] = {"status": status, "reason": reason}
        counts = Counter(r["status"] for r in rows.values())
        columns.append({**job, "rows": rows, "counts": counts})

    def row(cells):
        return "| " + " | ".join(s.replace("|", r"\|").replace("\n", " ") for s in cells) + " |"

    def cell(entry):
        return entry["status"] + (" · " + entry["reason"] if entry["reason"] else "")

    def heading(job):
        # A provider alias may point to different releases in different batches.
        name = job["agent"]
        if job.get("model_label"):
            name += " / " + " ".join(job["model_label"].split())
        if job["model"]:
            name += " / " + job["model"]
        return name

    names = [heading(c) for c in columns]
    lines = ["# Workspace verification", "",
             "MATCH confirms the expected changes. UNCHANGED confirms preservation only. "
             "Neither verifies the agent's answer or proves it performed a read-only task.", "",
             row(["Scenario", *names]), row(["---"] * (len(names) + 1))]
    for task, title in batch["tasks"].items():
        lines.append(row([title, *[cell(c["rows"][task]) for c in columns]]))
    (out / "results.json").write_text(json.dumps(columns, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(out / "report.md")
    return columns


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    summarize(parser.parse_args().batch)
