"""Build real isolated SVN/Git fixtures and capture state snapshots for svnwt evals."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from svnwt.config import Config, is_link, meta_dir, state_path
from svnwt.process import Error, git, run, svn
from svnwt.project import Project
from svnwt import svn as svn_api


def _ensure_svn_config_env(base_dir):
    if not os.environ.get("SVNWT_SVN_CONFIG_DIR"):
        os.environ["SVNWT_SVN_CONFIG_DIR"] = "NUL" if os.name == "nt" else str(base_dir / "svn-config")


def _tree_hashes(root):
    result = {}
    if not root.is_dir():
        return result
    for parent, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in {".svn", ".git", ".svnwt"} and not is_link(Path(parent) / name))
        for name in sorted(files):
            if name in {".svn", ".git"}:
                continue
            path = Path(parent) / name
            rel = path.relative_to(root).as_posix()
            result[rel] = "link" if is_link(path) else hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _setup_svn_repos(dest):
    _ensure_svn_config_env(dest)
    repo = dest / "svn-repository"
    ext_repo = dest / "svn-external"
    run(["svnadmin", "create", repo])
    run(["svnadmin", "create", ext_repo])
    url = repo.as_uri() + "/trunk"
    ext_url = ext_repo.as_uri() + "/trunk"
    svn(dest, "mkdir", url, "-m", "create trunk")
    svn(dest, "mkdir", ext_url, "-m", "create external trunk")

    ext_seed = dest / "_ext_seed"
    svn(dest, "checkout", ext_url, str(ext_seed))
    (ext_seed / "lib.txt").write_bytes(b"lib v1\n")
    svn(ext_seed, "add", "lib.txt")
    svn(ext_seed, "commit", "-m", "initial external")

    seed = dest / "_seed"
    svn(dest, "checkout", url, str(seed))
    (seed / "app.txt").write_bytes(b"line 1\nline 2\nline 3\n")
    (seed / "notes.txt").write_bytes(b"initial notes\n")
    svn(seed, "add", "app.txt", "notes.txt")
    svn(seed, "propset", "svn:externals", f"{ext_url} libs\n", ".")
    svn(seed, "commit", "-m", "initial trunk and external")

    project_root = dest / "project"
    project_root.mkdir()
    svn_dir = project_root / "server"
    svn(dest, "checkout", url, str(svn_dir))
    return repo, url, seed, project_root, svn_dir


def _init_project(project_root, svn_dir):
    identity = svn_api.wc_root_info(svn_dir)
    project = Project(Config.build(project_root, identity["url"], identity["repository_uuid"], svn_dir.name))
    project.initialize()
    return project


def _build_uninitialized(dest):
    _setup_svn_repos(dest)


def _build_initialized(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    _init_project(project_root, svn_dir)


def _build_multiple_worktrees(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    project.create("feature-b")


def _build_feature_with_changes(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    project.create("feature-b")
    wt_a = project.workspace("feature-a")
    (wt_a / "app.txt").write_bytes(b"line 1\nfeature-a update\nline 3\n")
    (wt_a / "new_feat.txt").write_bytes(b"added in feature-a\n")
    git(wt_a, "add", "app.txt", "new_feat.txt")
    git(wt_a, "commit", "-m", "implement feature-a")


def _build_dirty_worktree(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    wt_a = project.workspace("feature-a")
    (wt_a / "app.txt").write_bytes(b"uncommitted worktree edit\n")
    (wt_a / "scratch.txt").write_bytes(b"untracked draft\n")


def _build_dirty_svn(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    wt_a = project.workspace("feature-a")
    (wt_a / "notes.txt").write_bytes(b"feature-a notes\n")
    git(wt_a, "add", "notes.txt")
    git(wt_a, "commit", "-m", "edit notes in feature-a")
    (svn_dir / "app.txt").write_bytes(b"user uncommitted edit in native svn\n")


def _build_outdated_baseline(dest):
    _, _, seed, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    # r3: synced into .svnwt baseline (so plain `update` advances feature-a to r3).
    (seed / "notes.txt").write_bytes(b"upstream r3 notes\n")
    svn(seed, "commit", "-m", "upstream r3")
    project.sync()
    # r4: newer remote commit NOT yet synced into .svnwt (distinguishes `sync` vs plain `update`).
    (seed / "upstream_r4.txt").write_bytes(b"remote r4 only\n")
    svn(seed, "add", "upstream_r4.txt")
    svn(seed, "commit", "-m", "upstream r4")


def _build_merge_conflict(dest):
    _, _, seed, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    wt_a = project.workspace("feature-a")
    (wt_a / "app.txt").write_bytes(b"feature-a version\nline 2\nline 3\n")
    git(wt_a, "add", "app.txt")
    git(wt_a, "commit", "-m", "conflicting local edit")
    (seed / "app.txt").write_bytes(b"upstream version\nline 2\nline 3\n")
    svn(seed, "commit", "-m", "conflicting upstream edit")
    project.sync()


def _build_diverged_worktree(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    wt_a = project.workspace("feature-a")
    git(wt_a, "checkout", "--orphan", "rewritten")
    git(wt_a, "rm", "-rf", ".")
    (wt_a / "app.txt").write_bytes(b"rewritten history\n")
    git(wt_a, "add", "app.txt")
    git(wt_a, "commit", "-m", "unrelated history")


def _build_incomplete_init(dest):
    _, _, _, project_root, _ = _setup_svn_repos(dest)
    partial_repo = project_root / ".svnwt" / "repo"
    partial_repo.mkdir(parents=True)
    (partial_repo / "partial.txt").write_bytes(b"interrupted init artifact\n")


def _build_pure_git_repo(dest):
    repo = dest / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    (repo / "README.md").write_text("# sample git repo\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "initial commit")


def _build_standalone_svn_repo(dest):
    _ensure_svn_config_env(dest)
    repo = dest / "svn-repository"
    run(["svnadmin", "create", repo])
    url = repo.as_uri() + "/trunk"
    svn(dest, "mkdir", url, "-m", "create trunk")
    wc = dest / "wc"
    svn(dest, "checkout", url, str(wc))
    (wc / "hello.txt").write_bytes(b"hello svn\n")
    svn(wc, "add", "hello.txt")
    svn(wc, "commit", "-m", "add hello")


FIXTURES = {
    "uninitialized": ("Existing native SVN working copy (server/), svnwt not yet initialized", _build_uninitialized),
    "initialized": ("Initialized svnwt project with no worktrees", _build_initialized),
    "multiple_worktrees": ("Initialized project with clean feature-a and feature-b worktrees", _build_multiple_worktrees),
    "feature_with_changes": ("feature-a has committed edit + new file; clean feature-b and server", _build_feature_with_changes),
    "dirty_worktree": ("feature-a has uncommitted edit and untracked file", _build_dirty_worktree),
    "dirty_svn": ("Native server/ has uncommitted user edit; feature-a has committed change", _build_dirty_svn),
    "outdated_baseline": ("feature-a at r2, .svnwt baseline synced at r3, remote SVN at r4", _build_outdated_baseline),
    "merge_conflict": ("feature-a and synced baseline both modified app.txt conflictingly", _build_merge_conflict),
    "diverged_worktree": ("feature-a history diverged from recorded baseline (orphan commit)", _build_diverged_worktree),
    "incomplete_init": (".svnwt/repo exists without state.json (interrupted initialization)", _build_incomplete_init),
    "pure_git_repo": ("Standalone Git repository with no SVN and no .svnwt (negative control)", _build_pure_git_repo),
    "standalone_svn_repo": ("Standalone native SVN working copy with no .svnwt (negative control)", _build_standalone_svn_repo),
}


def snapshot_workspace(dest):
    dest = Path(dest).resolve()
    _ensure_svn_config_env(dest)
    result = {"dest": str(dest)}

    svn_repo = dest / "svn-repository"
    if svn_repo.is_dir():
        try:
            result["svn_repo_youngest"] = int(run(["svnlook", "youngest", str(svn_repo)]).decode().strip())
        except Error as exc:
            result["svn_repo_youngest_error"] = str(exc)

    project_root = dest / "project"
    if project_root.is_dir():
        meta = meta_dir(project_root)
        state_file = state_path(meta)
        result["dot_svnwt_exists"] = meta.exists()
        result["dot_svnwt_repo_exists"] = (meta / "repo").exists()
        if state_file.is_file():
            project = Project.open(project_root)
            result["state"] = project.state()
            svn_dir = project.config.svn_path
            wt_root = project.config.worktrees
        else:
            svn_dir = project_root / "server"
            wt_root = project_root / "worktrees"
            if (meta / "repo").is_dir() and not is_link(meta / "repo"):
                result["partial_repo_files"] = _tree_hashes(meta / "repo")
        if svn_dir.is_dir():
            result["svn_files"] = _tree_hashes(svn_dir)
            if (svn_dir / ".svn").is_dir():
                try:
                    result["svn_dirty"] = sorted(svn_api.dirty_paths(svn_dir, no_ignore=True))
                except Error as exc:
                    result["svn_dirty_error"] = str(exc)
        if (meta / "repo" / ".git").is_dir():
            try:
                refs = git(
                    meta / "repo", "for-each-ref", "--format=%(refname) %(objectname)", no_optional_locks=True
                ).decode("utf-8", "replace").splitlines()
                result["internal_refs"] = dict(line.split(" ", 1) for line in refs if " " in line)
            except Error as exc:
                result["internal_refs_error"] = str(exc)
        worktrees = {}
        if wt_root.is_dir():
            for child in sorted(wt_root.iterdir()):
                if is_link(child) or not child.is_dir():
                    continue
                entry = {"files": _tree_hashes(child)}
                try:
                    entry["head"] = git(child, "rev-parse", "HEAD", no_optional_locks=True).decode().strip()
                    entry["merge_head"] = git(
                        child, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", ok=(0, 1), no_optional_locks=True
                    ).decode().strip() or None
                    entry["status"] = git(
                        child, "status", "--porcelain=v1", "--untracked-files=all", no_optional_locks=True
                    ).decode("utf-8", "replace")
                except Error as exc:
                    entry["git_error"] = str(exc)
                worktrees[child.name] = entry
        result["worktrees"] = worktrees
    git_repo = dest / "repo"
    if (git_repo / ".git").is_dir():
        result["git_repo"] = {
            "files": _tree_hashes(git_repo),
            "head": git(git_repo, "rev-parse", "HEAD", no_optional_locks=True).decode().strip(),
            "status": git(git_repo, "status", "--porcelain=v1", "--untracked-files=all", no_optional_locks=True).decode(
                "utf-8", "replace"
            ),
        }
    return result


def build_fixture(name, dest):
    if name not in FIXTURES:
        raise Error(f"Unknown fixture: {name}")
    dest = Path(dest)
    try:
        dest.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise Error(f"Destination already exists: {dest}. Choose a fresh directory.") from exc
    dest = dest.resolve()
    _, builder = FIXTURES[name]
    builder(dest)
    for helper in ("_seed", "_ext_seed"):
        helper_path = dest / helper
        if helper_path.exists():
            shutil.rmtree(helper_path)
    snap = snapshot_workspace(dest)
    (dest / "before-snapshot.json").write_text(json.dumps(snap, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    return snap


def main(argv=None):
    cli = argparse.ArgumentParser(description="Build real SVN/Git eval fixtures and snapshots for svnwt")
    cli.add_argument("--list", action="store_true", help="List available eval fixtures")
    cli.add_argument("--fixture", help="Fixture name to materialize")
    cli.add_argument("--dest", help="Target directory for --fixture")
    cli.add_argument("--snapshot", help="Capture a JSON state snapshot of an existing fixture directory")
    args = cli.parse_args(argv)
    try:
        if args.list:
            for name, (desc, _) in FIXTURES.items():
                print(f"{name:22s} {desc}")
            return 0
        if args.snapshot:
            print(json.dumps(snapshot_workspace(args.snapshot), ensure_ascii=True, indent=2))
            return 0
        if args.fixture:
            if not args.dest:
                raise Error("--dest is required with --fixture")
            snap = build_fixture(args.fixture, args.dest)
            print(json.dumps({"fixture": args.fixture, "dest": snap["dest"]}, ensure_ascii=True, indent=2))
            return 0
        cli.print_help()
        return 2
    except (Error, OSError) as exc:
        print(f"fixtures: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
