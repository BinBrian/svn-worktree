import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import sys

from . import __version__
from .config import Config, _resolve_abs, is_link, meta_dir, project_path, state_path
from .process import Error, git, write_progress
from .project import Project, phase
from . import patch
from . import svn as svn_api


def parser():
    cli = argparse.ArgumentParser(
        prog="svnwt",
        description="Local Git worktree extension for SVN working copies (text-only MVP)",
    )
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    cli.add_argument(
        "-C", "--project", default=None, metavar="DIR",
        help="Project root directory containing .svnwt (default: current directory for init, search parent directories otherwise)",
    )
    commands = cli.add_subparsers(dest="command", required=True, metavar="COMMAND")

    init_cmd = commands.add_parser("init", help="Attach an existing native SVN working copy and initialize the internal baseline")
    init_cmd.add_argument(
        "svn_path", nargs="?", default=None, metavar="SVN_PATH",
        help="Path to an existing native SVN working copy inside the project root (omit to verify an initialized project)",
    )
    init_cmd.add_argument(
        "--worktrees", default=None, metavar="DIR",
        help="Container directory for Git worktrees inside the project root (default: worktrees)",
    )
    commands.add_parser("sync", help="Update internal baseline from remote SVN without touching user workspaces")
    commands.add_parser("status", help="Show current baseline and dirty status of svn and worktrees")
    commands.add_parser("doctor", help="Run full repository, baseline manifest, and worktree integrity checks")

    for name, help_text in (
        ("create", "Create a new Git worktree from the current baseline"),
        ("update", "Merge the latest baseline into a clean worktree"),
        ("remove", "Remove a clean worktree directory while preserving its Git branch history"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("name", help="Target worktree name")
        if name == "update":
            command.add_argument("--sync", action="store_true", help="Sync internal baseline from remote SVN before updating the worktree")

    for name, help_text in (
        ("diff", "Extract a text-only unified diff from svn or a worktree"),
        ("merge", "Transfer text-only changes between svn and worktrees after preflight checks"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("source", help="Source workspace name ('svn' or a worktree name)")
        if name == "merge":
            command.add_argument("target", help="Target workspace name ('svn' or a worktree name)")
            command.add_argument("--dry-run", action="store_true", help="Run preflight checks without writing files")
        command.add_argument("--path", action="append", default=[], help="Filter by path relative to the source workspace root (repeatable)")
        command.add_argument("--base", help="Explicit Git diff base commit for a worktree")
    return cli


def _project_dir(raw):
    path = Path.cwd() if raw is None else Path(raw)
    if not path.is_dir():
        raise Error(f"Project directory does not exist: {path}")
    return _resolve_abs(path)


def _init_project(args):
    root = _project_dir(args.project)
    meta = meta_dir(root)
    for parent in root.parents:
        if (parent / ".svnwt").exists() or is_link(parent / ".svnwt"):
            raise Error(f"Already inside svnwt project at {parent}; run 'svnwt init' from {parent} or pass -C {parent}")
    if state_path(meta).exists():
        project = Project.open(root)
        if args.svn_path is not None and project_path(root, args.svn_path) != project.config.svn_path:
            raise Error(f"Project is already initialized with SVN path '{project.config.svn_rel}'")
        if args.worktrees is not None and project_path(root, args.worktrees) != project.config.worktrees:
            raise Error(f"Project is already initialized with worktrees '{project.config.worktrees_rel}'")
        return project, False
    # A concurrent init may still be checking out repo. Only decide whether
    # that checkout was interrupted under the project lock for a valid init.
    if args.svn_path is None and (meta / "repo").exists():
        raise Error("Incomplete initialization: preserve .svnwt/repo for inspection")
    for ancestor in (root, *root.parents):
        if (ancestor / ".svn").is_dir():
            raise Error(f"Cannot initialize inside an SVN working copy ({ancestor}); run 'svnwt init {ancestor.name}' from {ancestor.parent}")
    if args.svn_path is None:
        raise Error("SVN working copy path is required; usage: svnwt init <svn-path> [--worktrees DIR]")
    worktrees_raw = "worktrees" if args.worktrees is None else args.worktrees
    svn_dir = project_path(root, args.svn_path)
    if not svn_dir.exists():
        raise Error(f"Not an existing SVN working copy root: {svn_dir} (check it out with native 'svn checkout' first)")
    identity = svn_api.wc_root_info(svn_dir)
    return Project(Config.build(root, identity["url"], identity["repository_uuid"], args.svn_path, worktrees_raw)), True


def execute(args):
    command = args.command
    if command == "init":
        project, create_meta = _init_project(args)
    else:
        project = Project.open(Config.discover_root() if args.project is None else _project_dir(args.project))
        create_meta = False
    with ExitStack() as stack:
        if command in {"init", "sync", "create", "update", "remove", "doctor"}:
            stack.enter_context(project.lock(create_meta=create_meta))
        if command in {"update", "remove"}:
            project.workspace(args.name)
            stack.enter_context(project.workspace_lock(args.name))
        elif command == "merge" and not args.dry_run:
            if args.source == args.target:
                raise Error("Source and target must differ")
            project.workspace(args.source)
            project.workspace(args.target)
            for workspace_name in sorted({args.source, args.target}):
                stack.enter_context(project.workspace_lock(workspace_name))
        stack.enter_context(phase(f"Run {command}"))
        if command == "init":
            baseline = project.initialize()
            return {
                "baseline": baseline,
                "svn": {
                    "path": project.config.svn_rel,
                    "url": project.config.url,
                    "repository_uuid": project.config.repository_uuid,
                },
                "worktrees_dir": project.config.worktrees_rel,
            }
        if command == "sync":
            return {"baseline": project.sync()}
        if command == "doctor":
            return project.doctor()
        if command == "update":
            project.update(args.name, sync=args.sync)
            return {"workspace": args.name, "operation": command}
        if command in {"create", "remove"}:
            getattr(project, command)(args.name)
            return {"workspace": args.name, "operation": command}
        if command == "status":
            state = project.state()
            worktrees = {}
            for name, entry in state["worktrees"].items():
                wt_path = project.workspace(name, state)
                try:
                    base = project.effective_base(name, state)
                except Error:
                    base = entry["base"]
                worktrees[name] = {
                    **entry,
                    "base": base,
                    "status": git(wt_path, "status", "--short", no_optional_locks=True).decode("utf-8", "replace"),
                }
            return {
                "baseline": state["baseline"],
                "svn": sorted(svn_api.dirty_paths(project.config.svn_path)),
                "worktrees": worktrees,
            }
        # Recheck both workspaces after waiting for any concurrent writers.
        project.state()
        if command == "merge":
            if args.source == args.target:
                raise Error("Source and target must differ")
            project.workspace(args.target)
        data = patch.extract(project, args.source, args.path, args.base)
        if command == "diff":
            sys.stdout.buffer.write(data)
            return None
        if command == "merge":
            return patch.apply(project, args.target, data, args.dry_run)
        raise Error("Unknown command")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    except (Error, OSError, ValueError) as exc:
        write_progress(f"svnwt: {getattr(exc, 'summary', None) or str(exc)}\n")
        return 1
    except KeyboardInterrupt:
        write_progress("svnwt: interrupted; check git status / svn status before retrying\n")
        return 130
