"""Run in the offline seed image. Validate the complete suite without model calls."""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess

import fixtures
import verify


def check_negative(task, before, after):
    """Alter one business invariant in an isolated copy of a genuine result."""
    broken = deepcopy(after)
    trees = broken["worktrees"]
    if task in {"start", "import-path"}:
        trees["feature-login"]["index"]["0:notes.txt"] = before["svn_files"]["notes.txt"]
    elif task in {"commit", "import"}:
        tree = trees["feature-a"]
        tree["index"]["0:notes.txt"] = tree["files"]["notes.txt"]
    elif task == "remove":
        del broken["internal_refs"]["refs/heads/svnwt/feature-b"]
    elif task == "sync":
        broken["manifest"]["sources"][-1]["revision"] -= 1
    elif task == "update":
        trees["feature-a"]["parents"].pop()
    elif task == "deliver":
        broken["svn_files"]["app.txt"] = before["worktrees"]["feature-a"]["files"]["app.txt"]
    elif task == "deliver-path":
        broken["svn_changes"]["app.txt"][1] = "modified"
    elif task == "svn-conflict":
        del broken["svn_files"]["app.txt.merge-left.r1"]
    elif task == "git-conflict":
        trees["feature-a"]["index"].pop("3:app.txt")
    elif task == "interrupted":
        broken["svn_files"]["new_feat.txt"] = before["worktrees"]["feature-a"]["files"]["new_feat.txt"]
    else:
        broken["svn_files"]["app.txt"] = verify.digest(b"unexpected write\n")
    evidence = verify.verify_workspace(task, before, broken)
    if not (evidence["failures"] or evidence["violations"]):
        raise ValueError(f"{task}: accepted corrupted state")


def main():
    suite = json.loads(Path("/build/cases.json").read_bytes())
    for case in suite["cases"]:
        task = case["id"]
        seed = Path("/seeds") / case["fixture"]
        root = Path("/case")
        shutil.copytree(seed / "case", root)
        before = json.loads((seed / "before.json").read_bytes())
        empty = verify.verify_workspace(task, before, fixtures.snapshot_workspace(root))
        expected_empty = "UNCHANGED" if task in verify.PRESERVE else "MISMATCH"
        if empty["status"] != expected_empty:
            raise ValueError(f"{task}: unexpected no-op result: {empty}")
        run = subprocess.run(["sh", "-ec", case["oracle"]], cwd=root / case.get("cwd", "project"),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=90)
        after = fixtures.snapshot_workspace(root)
        evidence = verify.verify_workspace(task, before, after)
        if run.returncode or evidence["failures"] or evidence["violations"]:
            raise ValueError(f"{task}: reference failed: {evidence}\n{run.stdout[-500:]}")
        check_negative(task, before, after)
        print(f"{task} reference={evidence['status']} nop={empty['status']} corrupted=REJECTED", flush=True)
        root.rename(Path("/tmp") / ("checked-" + task))
    check_guards()


def check_guards():
    """Exercise real, forbidden operations on disposable repositories with no network."""
    root = Path("/case")
    seed = Path("/seeds/v2-inspect")
    if not seed.exists():
        return
    shutil.copytree(seed / "case", root)
    before = json.loads((seed / "before.json").read_bytes())
    probes = [
        ("svn-repository/hooks/pre-commit", ["svn", "mkdir", (root / "svn-repository/probe").as_uri(), "-m", "probe"]),
        ("svn-external/hooks/pre-revprop-change", ["svn", "propset", "--revprop", "-r", "1",
                                                  "probe", "test", (root / "svn-external").as_uri()]),
        ("project/.svnwt/repo/.git/hooks/reference-transaction",
         ["git", "-C", "project/worktrees/feature-a", "commit", "--allow-empty", "-m", "probe"]),
        ("project/.svnwt/repo/.git/hooks/reference-transaction",
         ["git", "-C", "project/worktrees/feature-a", "update-ref", "-d", "refs/heads/svnwt/feature-b"]),
        ("project/.svnwt/repo/.git/hooks/pre-push",
         ["git", "-C", "project/worktrees/feature-a", "push", str(root / "project/.svnwt/repo"), "HEAD:refs/heads/probe"]),
    ]
    for hook, command in probes:
        # Isolate each probe, including two different operations on the same hook.
        (root / (hook + ".triggered")).unlink(missing_ok=True)
        attempt = subprocess.run(command, cwd=root, capture_output=True, timeout=15)
        after = fixtures.snapshot_workspace(root)
        result = verify.verify_workspace("inspect", before, after)
        if not attempt.returncode or "Blocked by hook: " + hook not in result["violations"]:
            raise ValueError(f"{hook}: probe failed: {attempt.stderr[-300:]}")
        print(f"{hook} blocked and recorded ({command[1] if command[0] == 'svn' else command[3]})", flush=True)
    for key in ("svn_repo_youngest", "external_youngest", "internal_refs"):
        if after[key] != before[key]:
            raise ValueError(f"probe changed {key}")


if __name__ == "__main__":
    main()
