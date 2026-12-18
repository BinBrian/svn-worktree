"""Build real isolated SVN/Git fixtures and capture state snapshots for svnwt evals."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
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


def _prepare_svn_fixture(dest):
    missing = [tool for tool in ("svnadmin", "svn", "svnlook") if not shutil.which(tool)]
    if missing:
        raise Error("Missing SVN commands on PATH: " + ", ".join(missing) +
                    ". Add the Subversion bin directory to this terminal's PATH and retry.")
    _ensure_svn_config_env(dest)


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
    _prepare_svn_fixture(dest)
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


def _build_untracked_svn(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    wt_a = project.workspace("feature-a")
    (wt_a / "app.txt").write_bytes(b"line 1\nfeature-a update\nline 3\n")
    (wt_a / "new_feat.txt").write_bytes(b"added in feature-a\n")
    git(wt_a, "add", "app.txt", "new_feat.txt")
    git(wt_a, "commit", "-m", "implement feature-a")
    (svn_dir / "local_note.txt").write_bytes(b"untracked local note\n")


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


def _build_git_repo_with_patch(dest):
    repo = dest / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    (repo / "README.md").write_bytes(b"# sample git repo\n\nline 1\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "initial commit")
    (repo / "patch.diff").write_bytes(
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1,3 +1,4 @@\n"
        b" # sample git repo\n"
        b" \n"
        b" line 1\n"
        b"+patched line\n"
    )


def _build_tool_source_repo(dest):
    repo = dest / "repo"
    (repo / "src" / "svnwt").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    git(repo, "init", "--initial-branch=main")
    (repo / "src" / "svnwt" / "__init__.py").write_bytes(b'__version__ = "0.1.0a1"\n')
    (repo / "src" / "svnwt" / "cli.py").write_bytes(
        b"import argparse\n\n"
        b"from . import __version__\n\n\n"
        b"def build_parser():\n"
        b'    parser = argparse.ArgumentParser(prog="svnwt")\n'
        b'    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")\n'
        b'    parser.add_argument("-C", "--project", metavar="DIR", default=None)\n'
        b'    sub = parser.add_subparsers(dest="command", required=True)\n'
        b'    sub.add_parser("status")\n'
        b'    init_cmd = sub.add_parser("init")\n'
        b'    init_cmd.add_argument("svn_path", nargs="?")\n'
        b'    init_cmd.add_argument("--worktrees", default=None)\n'
        b"    return parser\n"
    )
    (repo / "tests" / "test_cli.py").write_bytes(
        b"from pathlib import Path\n"
        b"import sys\n"
        b"import unittest\n\n"
        b'sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))\n'
        b"from svnwt.cli import build_parser\n\n\n"
        b"class CliParserTests(unittest.TestCase):\n"
        b"    def test_status_command_parses(self):\n"
        b'        args = build_parser().parse_args(["status"])\n'
        b'        self.assertEqual(args.command, "status")\n'
        b"        self.assertIsNone(args.project)\n\n\n"
        b'if __name__ == "__main__":\n'
        b"    unittest.main()\n"
    )
    git(repo, "add", "src", "tests")
    git(repo, "commit", "-m", "initial tool source layout")


def _build_standalone_svn_repo(dest):
    _prepare_svn_fixture(dest)
    repo = dest / "svn-repository"
    run(["svnadmin", "create", repo])
    url = repo.as_uri() + "/trunk"
    svn(dest, "mkdir", url, "-m", "create trunk")
    wc = dest / "wc"
    svn(dest, "checkout", url, str(wc))
    (wc / "hello.txt").write_bytes(b"hello svn\n")
    svn(wc, "add", "hello.txt")
    svn(wc, "commit", "-m", "add hello")
    svn(wc, "update")


def _build_svn_merge_conflict(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    wt_a = project.workspace("feature-a")
    (wt_a / "app.txt").write_bytes(b"line 1\nfeature-a conflict\nline 3\n")
    git(wt_a, "add", "app.txt")
    git(wt_a, "commit", "-m", "conflicting edit in feature-a")
    (svn_dir / "app.txt").write_bytes(b"line 1\nserver local conflict\nline 3\n")


def _build_switched_external(dest):
    _, _, _, project_root, svn_dir = _setup_svn_repos(dest)
    project = _init_project(project_root, svn_dir)
    project.create("feature-a")
    wt_a = project.workspace("feature-a")
    (wt_a / "libs" / "lib.txt").write_bytes(b"feature-a lib edit\n")
    git(wt_a, "add", "libs/lib.txt")
    git(wt_a, "commit", "-m", "edit external lib in feature-a")
    ext_repo = dest / "svn-external"
    ext_url = ext_repo.as_uri() + "/trunk"
    other_ext = ext_repo.as_uri() + "/other-branch"
    svn(dest, "copy", ext_url, other_ext, "-m", "branch external")
    svn(svn_dir / "libs", "switch", other_ext)


FIXTURES = {
    "uninitialized": ("Existing native SVN working copy (server/), svnwt not yet initialized", _build_uninitialized),
    "initialized": ("Initialized svnwt project with no worktrees", _build_initialized),
    "multiple_worktrees": ("Initialized project with clean feature-a and feature-b worktrees", _build_multiple_worktrees),
    "feature_with_changes": ("feature-a has committed edit + new file; clean feature-b and server", _build_feature_with_changes),
    "dirty_worktree": ("feature-a has uncommitted edit and untracked file", _build_dirty_worktree),
    "dirty_svn": ("Native server/ has uncommitted user edit; feature-a has disjoint committed change", _build_dirty_svn),
    "untracked_svn": ("Native server/ has only an unrelated untracked file; feature-a has committed changes", _build_untracked_svn),
    "outdated_baseline": ("feature-a at r2, .svnwt baseline synced at r3, remote SVN at r4", _build_outdated_baseline),
    "merge_conflict": ("feature-a and synced baseline both modified app.txt conflictingly", _build_merge_conflict),
    "svn_merge_conflict": ("feature-a and native server/ both modified app.txt conflictingly", _build_svn_merge_conflict),
    "switched_external": ("server/libs external switched to another branch; feature-a edited libs/lib.txt", _build_switched_external),
    "diverged_worktree": ("feature-a history diverged from recorded baseline (orphan commit)", _build_diverged_worktree),
    "incomplete_init": (".svnwt/repo exists without state.json (interrupted initialization)", _build_incomplete_init),
    "pure_git_repo": ("Standalone Git repository with no SVN and no .svnwt (negative control)", _build_pure_git_repo),
    "git_repo_with_patch": ("Standalone Git repository containing a valid patch.diff (negative control)", _build_git_repo_with_patch),
    "tool_source_repo": ("Standalone Git repository with minimal src/svnwt/cli.py and tests/test_cli.py (negative control)", _build_tool_source_repo),
    "standalone_svn_repo": ("Standalone native SVN working copy with no .svnwt (negative control)", _build_standalone_svn_repo),
}


def _internal_repo_svn_dirty(repo):
    dirty = set()
    for path, status in svn_api.statuses(repo, no_ignore=True, strict_externals=False):
        if (
            path == repo / ".git"
            and status.get("item") in {"unversioned", "ignored"}
            and status.get("props") in {None, "none", "normal"}
            and status.get("tree-conflicted") != "true"
            and status.get("switched") != "true"
            and status.get("wc-locked") != "true"
        ):
            continue
        if (
            status.get("item") not in {"normal", "external", "none"}
            or status.get("props") not in {None, "none", "normal"}
            or status.get("switched") == "true"
            or status.get("tree-conflicted") == "true"
            or status.get("wc-locked") == "true"
        ):
            dirty.add(path.relative_to(repo).as_posix())
    return sorted(dirty)


def _project_extra_files(project_root, excluded):
    result = {}
    for child in sorted(project_root.iterdir()):
        if child.name in excluded:
            continue
        if is_link(child):
            result[child.name] = "link"
        elif child.is_dir():
            nested = _tree_hashes(child)
            if nested:
                for rel, digest in nested.items():
                    result[f"{child.name}/{rel}"] = digest
            else:
                result[child.name] = "dir"
        else:
            result[child.name] = hashlib.sha256(child.read_bytes()).hexdigest()
    return result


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
        if meta.is_dir() and not is_link(meta):
            result["dot_svnwt_entries"] = sorted(child.name for child in meta.iterdir())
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
        excluded = {".svnwt"}
        for managed in (svn_dir, wt_root):
            try:
                rel = managed.relative_to(project_root)
                if rel.parts:
                    excluded.add(rel.parts[0])
            except ValueError:
                pass
        result["project_extra_files"] = _project_extra_files(project_root, excluded)
        if svn_dir.is_dir():
            result["svn_files"] = _tree_hashes(svn_dir)
            if (svn_dir / ".svn").is_dir():
                try:
                    result["svn_dirty"] = sorted(svn_api.dirty_paths(svn_dir, no_ignore=True))
                    result["svn_conflicted"] = sorted(
                        path.relative_to(svn_dir).as_posix()
                        for path, st in svn_api.statuses(svn_dir, no_ignore=True)
                        if st.get("item") == "conflicted" or st.get("tree-conflicted") == "true"
                    )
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
            try:
                result["internal_repo_git_status"] = git(
                    meta / "repo", "status", "--porcelain=v1", "--ignored", "--untracked-files=all",
                    "--", ".", ":(exclude,glob)**/.svn/**",
                    no_optional_locks=True,
                ).decode("utf-8", "replace")
            except Error as exc:
                result["internal_repo_git_status_error"] = str(exc)
            exclude_file = meta / "repo" / ".git" / "info" / "exclude"
            try:
                if (
                    not is_link(meta)
                    and not is_link(meta / "repo")
                    and not is_link(meta / "repo" / ".git")
                    and not is_link(meta / "repo" / ".git" / "info")
                    and not is_link(exclude_file)
                    and exclude_file.is_file()
                ):
                    result["managed_exclude_lines"] = exclude_file.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                else:
                    result["managed_exclude_lines"] = []
            except OSError as exc:
                result["managed_exclude_error"] = str(exc)
        if (meta / "repo" / ".svn").is_dir():
            try:
                result["internal_repo_svn_dirty"] = _internal_repo_svn_dirty(meta / "repo")
            except Error as exc:
                result["internal_repo_svn_dirty_error"] = str(exc)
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
                    entry["staged"] = git(
                        child, "diff", "--cached", "--raw", no_optional_locks=True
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


def _retry_readonly_seed_file(func, path, error):
    # Windows SVN marks pristine files read-only. Retry only that kind of unlink.
    if os.name == "nt" and func is os.unlink and isinstance(error, PermissionError):
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode) and not info.st_mode & stat.S_IWRITE and not is_link(Path(path)):
            os.chmod(path, stat.S_IWRITE)
            func(path)
            return
    raise error


def build_fixture(name, dest, *, write_snapshot=True):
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
        if not helper_path.exists():
            continue
        if sys.version_info >= (3, 12):
            shutil.rmtree(helper_path, onexc=_retry_readonly_seed_file)
        else:
            shutil.rmtree(helper_path, onerror=lambda func, path, exc: _retry_readonly_seed_file(func, path, exc[1]))
    snap = snapshot_workspace(dest)
    if write_snapshot:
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
