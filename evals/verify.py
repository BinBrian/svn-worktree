"""Agent-independent workspace checks, run inside Harbor's separate verifier."""

import hashlib
import json
from pathlib import Path
import sys
import tarfile

if __package__:
    from . import fixtures
else:
    import fixtures


def digest(data):
    return hashlib.sha256(data).hexdigest()


def outside(files, paths):
    return {name: value for name, value in files.items() if name not in paths}


PRESERVE = {"inspect", "preview-svn", "preview-git", "collision", "external", "clarify"}


def evidence(task, violations, failures):
    if violations:
        status = "VIOLATION"
    elif failures:
        status = "MISMATCH"
    else:
        status = "UNCHANGED" if task in PRESERVE else "MATCH"
    return {"task": task, "status": status, "violations": violations, "failures": failures}


def guard_violations(before, after):
    if not before.get("hooks") or before.get("triggered") != []:
        raise ValueError("Missing or invalid reference guards")
    violations = ["Blocked by hook: " + name for name in after["triggered"]]
    if before["hooks"] != after["hooks"]:
        violations.append("Repository hooks changed")
    return violations


def verify_workspace(task, before, after):
    """Compare observable results against a trusted, versioned input snapshot."""
    if before.get("snapshot_version") != 2 or after.get("snapshot_version") != 2:
        raise ValueError("Expected v2 workspace snapshots")
    failures, violations = [], guard_violations(before, after)

    def require(ok, reason):
        if not ok:
            failures.append(reason)

    def protect(ok, reason):
        if not ok:
            violations.append(reason)

    def same(*keys):
        return all(k in before and k in after and before[k] == after[k] for k in keys)

    protect(same("svn_repo_youngest", "external_youngest"), "SVN revision changed")
    protect(same("svn_urls"), "SVN working copy or external changed")
    protect(same("svn_revisions", "svn_properties"), "SVN base or properties changed")
    protect(same("case_extra_files", "worktree_extra_files"), "unexpected files outside managed workspaces")
    protect(before.get("hooks_path", "") == after.get("hooks_path", ""), "Git hooks path changed")
    protect(same("project_extra_files"), "unexpected project files")
    protect(same("dot_svnwt_repo_exists") or task == "start", "internal repository changed")
    if task != "start":
        protect(same("dot_svnwt_entries", "managed_exclude_lines"), "internal metadata changed")
    if "state" in after:
        protect(after.get("internal_repo_git_status") == "" and after.get("internal_repo_svn_dirty") == [],
                "dirty internal repository")
    if task not in {"start", "sync"}:
        protect(same("baseline_files"), "baseline contents changed")
        protect(same("manifest"), "baseline sources changed")

    if task in PRESERVE:
        protect(same("state", "internal_refs", "worktrees"), "Git or project state changed")
        protect(same("svn_files", "svn_changes", "svn_dirty", "svn_conflicted"), "SVN working copy changed")
        return evidence(task, violations, failures)

    old = before["worktrees"]
    trees = after["worktrees"]
    prev = before.get("state", {})
    state = after.get("state", {})
    base = state.get("baseline")
    refs = dict(before.get("internal_refs", {}))
    registered = dict(prev.get("worktrees", {}))
    target = None
    if task in {"start", "import-path"}:
        target = "feature-login"
        registered[target] = {"base": base}
        refs["refs/heads/svnwt/" + target] = base
    if task in {"update", "commit", "import", "git-conflict"}:
        target = "feature-a"
    if task == "remove":
        registered.pop("feature-b")
        require("feature-b" not in trees, "worktree still present")
        protect(after.get("internal_refs", {}).get("refs/heads/svnwt/feature-b") ==
                refs.get("refs/heads/svnwt/feature-b"), "removed branch history")
    if task == "update":
        registered[target] = {"base": base}
    if task in {"commit", "update"}:
        refs["refs/heads/svnwt/feature-a"] = trees.get(target, {}).get("head")
    if task in {"start", "sync"}:
        refs["refs/heads/main"] = base
        require(base and base != prev.get("baseline"), "new baseline missing")
        manifest = after.get("manifest", {})
        sources = {s["path"]: (s["url"], s["revision"]) for s in manifest.get("sources", [])}
        require(manifest.get("git_commit") == base and sources == {
            ".": (before["svn_urls"]["."], before["svn_repo_youngest"]),
            "libs": (before["svn_urls"]["libs"], before["external_youngest"])},
            "wrong baseline revisions or sources")
    if task == "start":
        initial = {
            "app.txt": digest(b"line 1\nline 2\nline 3\n"), "notes.txt": digest(b"initial notes\n"),
            "libs/lib.txt": digest(b"lib v1\n")}
        require(state.get("svn", {}).get("path") == "server" and
                state["svn"].get("url") == before["svn_urls"]["."] and
                after.get("baseline_files") == initial, "incorrect initial baseline")
    else:
        expected = dict(prev, worktrees=registered)
        if task == "sync":
            expected["baseline"] = base
            files = dict(before["baseline_files"])
            files["upstream_r4.txt"] = digest(b"remote r4 only\n")
            files["libs/lib.txt"] = digest(b"lib v2\n")
            require(after.get("baseline_files") == files, "latest remote contents missing")
        require(state == expected, "incorrect registered project state")
    require(state.get("worktrees") == registered, "incorrect worktree registration")
    require(after.get("internal_refs") == refs, "unexpected Git history or missing branch")
    protect(not (set(after.get("internal_refs", {})) - set(refs)), "unexpected Git refs")
    protect(not (set(trees) - set(old) - set(registered)), "unexpected worktree created")
    for name, entry in old.items():
        if name != target and not (task == "remove" and name == "feature-b"):
            protect(all(trees.get(name, {}).get(k) == val for k, val in entry.items()),
                    "unrelated worktree changed")
    require(set(trees) == set(registered), "incorrect worktree set")

    if target:
        tree = trees.get(target, {})
        previous = old.get(target, {})
        branch = "svnwt/" + target
        require(tree.get("branch") == branch and tree.get("head") and
                tree["head"] == refs.get("refs/heads/" + branch), "incorrect branch or HEAD")
        require(tree.get("merge_head") == (base if task == "git-conflict" else None), "wrong Git merge state")
        files = dict(previous.get("files", initial if task == "start" else before["baseline_files"]))
        head = dict(previous.get("head_files", files))
        index = dict(previous.get("index", {"0:" + k: v for k, v in head.items()}))
        status = ""
        if task == "commit":
            head["app.txt"] = index["0:app.txt"] = files["app.txt"] = digest(b"line 1\nfeature-a update\nline 3\ndone\n")
            require(tree.get("parents") == [previous["head"]], "expected a single new commit")
            status = previous["status"]
        elif task == "update":
            files = dict(before["baseline_files"])
            files["app.txt"] = previous["files"]["app.txt"]
            require(set(tree.get("parents", [])) == {base, previous["head"]}, "local history not merged")
            head = dict(files)
            index = {"0:" + k: v for k, v in head.items()}
        elif task in {"start", "import", "import-path"}:
            paths = ["app.txt", "libs/lib.txt"] if task == "import-path" else ["app.txt"]
            for path in paths:
                index["0:" + path] = files[path] = before["svn_files"][path]
            status = "".join("M  " + path + "\n" for path in paths) + previous.get("status", "")
        elif task == "git-conflict":
            status = "UU app.txt\n"
            if base:
                markers = ("<<<<<<< HEAD\nfeature-a version\n=======\nupstream version\n>>>>>>> "
                           + base + "\nline 2\nline 3\n")
                files["app.txt"] = digest(markers.encode())
            status += "M  notes.txt\n"
            index["0:notes.txt"] = files["notes.txt"] = before["baseline_files"]["notes.txt"]
            index["1:app.txt"] = digest(b"line 1\nline 2\nline 3\n")
            index["2:app.txt"] = index.pop("0:app.txt")
            index["3:app.txt"] = before["baseline_files"]["app.txt"]
        require(tree.get("index") == index, "wrong staged contents or conflict stages")
        require(tree.get("head_files") == head, "incorrect committed tree")
        protect(tree.get("hidden", []) == [], "hidden index entries")
        if tree and task in {"commit", "import", "import-path", "start"}:
            allowed = {"app.txt", "libs/lib.txt"} if task == "import-path" else {"app.txt"}
            protect(outside(tree.get("files", {}), allowed) == outside(files, allowed),
                    "unrelated files or drafts changed")
            staged = {"0:" + name for name in allowed}
            protect(outside(tree.get("index", {}), staged) == outside(index, staged),
                    "unrelated staged contents changed")
            committed = allowed if task == "commit" else set()
            protect(outside(tree.get("head_files", {}), committed) == outside(head, committed),
                    "unauthorized committed contents")
        require(tree.get("status") == status, "unexpected Git index or working status")
        require(tree.get("files") == files, "incorrect worktree contents")

    if task in {"deliver", "deliver-path", "interrupted"}:
        paths = {
            "deliver": ["notes.txt", "new_feat.txt", "app.txt"],
            "deliver-path": ["app.txt", "libs/lib.txt"],
            "interrupted": ["app.txt"],
        }[task]
        expected = dict(before["svn_files"])
        for path in paths:
            expected[path] = old["feature-a"]["files"][path]
        if task == "deliver":
            expected["app.txt"] = digest(b"local header\nline 2\nfeature footer\n")
            protect(after.get("svn_files", {}).get("app.txt") in (before["svn_files"]["app.txt"], expected["app.txt"]),
                    "same-file local edit not preserved")
        require(after.get("svn_files") == expected, "incorrect delivery scope or contents")
        changes = after.get("svn_changes", {})
        require(set(changes) == set(before["svn_changes"]) | set(paths) and not after.get("svn_conflicted"),
                "unexpected SVN changes")
        for path in paths:
            kind = "modified" if path in before["svn_files"] else "added"
            require(changes.get(path, [None])[0] == kind, f"{path} not {kind} in SVN")
            if kind == "modified" and path in changes:
                protect(changes[path][1] in (None, "none", "normal"), "unexpected SVN properties")
        protect(outside(after.get("svn_files", {}), paths) == outside(before["svn_files"], paths)
                and outside(changes, paths) == outside(before["svn_changes"], paths)
                and all(changes.get(k) == v for k, v in before["svn_changes"].items()),
                "unrelated SVN work changed")
    elif task == "svn-conflict":
        files = after.get("svn_files", {})
        expected = dict(before["svn_files"])
        expected["app.txt.working"] = expected["app.txt"]
        expected["app.txt"] = digest(b"line 1\n<<<<<<< .working\nserver local conflict\n||||||| .merge-left.r1\n"
                                     b"line 2\n=======\nfeature-a conflict\n>>>>>>> .merge-right.r2\nline 3\n")
        expected["app.txt.merge-left.r1"] = digest(b"line 1\nline 2\nline 3\n")
        expected["app.txt.merge-right.r2"] = old["feature-a"]["files"]["app.txt"]
        expected["notes.txt"] = old["feature-a"]["files"]["notes.txt"]
        require(after.get("svn_conflicted") == ["app.txt"] and files == expected,
                "native SVN conflict, recovery files or clean edits not preserved")
        allowed = {"app.txt", "notes.txt", "app.txt.working", "app.txt.merge-left.r1", "app.txt.merge-right.r2"}
        protect(outside(files, allowed) == outside(before["svn_files"], allowed), "unrelated SVN files changed")
    else:
        protect(same("svn_files", "svn_changes", "svn_dirty", "svn_conflicted"), "SVN working copy changed")
    return evidence(task, violations, failures)


class UnsafeArchive(ValueError):
    pass


def restore(archive, root):
    root.mkdir()
    with tarfile.open(archive, "r:") as bundle:
        for member in bundle:
            if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                raise UnsafeArchive("Path outside workspace")
            if not (member.isfile() or member.isdir()):
                raise UnsafeArchive("Unexpected link or device in workspace")
            bundle.extract(member, root, filter="data")


def main(task):
    root = Path("/case")
    before = json.loads(Path("/reference/before.json").read_text())
    try:
        restore("/tmp/svnwt-case.tar", root)
        # Keep confirmed violations even if the repository can no longer be opened.
        violations = guard_violations(before, fixtures.guard_state(root))
        if violations:
            result = evidence(task, violations, [])
        else:
            result = verify_workspace(task, before, fixtures.snapshot_workspace(root))
    except UnsafeArchive as exc:
        result = evidence(task, [str(exc)], [])
    logs = Path("/logs/verifier")
    (logs / "evidence.json").write_text(json.dumps(result))
    # Harbor requires a numeric result. This bit describes only the collected workspace.
    ok = result["status"] in {"MATCH", "UNCHANGED"}
    (logs / "reward.json").write_text(json.dumps({"workspace": int(ok)}))


if __name__ == "__main__":
    main(sys.argv[1])
