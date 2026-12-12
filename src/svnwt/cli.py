import argparse
from contextlib import ExitStack
import json
import sys

from . import __version__
from .config import Config
from .process import Error, git, write_progress
from .project import Project, phase
from . import patch
from . import svn as svn_api


def parser():
    cli = argparse.ArgumentParser(
        prog="svnwt",
        description="Config-driven local Git worktrees for SVN projects (text-only MVP)",
    )
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    cli.add_argument(
        "--config",
        default=None,
        help="Path to svnwt.json (default: search current and parent directories)",
    )
    commands = cli.add_subparsers(dest="command", required=True, metavar="COMMAND")

    commands.add_parser("init", help="Initialize baseline repo and attach or check out the native SVN workspace")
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
            command.add_argument(
                "--sync",
                action="store_true",
                help="Sync internal baseline from remote SVN before updating the worktree",
            )

    for name, help_text in (
        ("diff", "Extract a text-only unified diff from svn or a worktree"),
        ("merge", "Transfer text-only changes between svn and worktrees after preflight checks"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("source", help="Source workspace name ('svn' or a worktree name)")
        if name == "merge":
            command.add_argument("target", help="Target workspace name ('svn' or a worktree name)")
            command.add_argument("--dry-run", action="store_true", help="Run preflight checks without writing files")
        command.add_argument("--path", action="append", default=[], help="Filter by project-relative path (repeatable)")
        command.add_argument("--base", help="Explicit Git diff base commit for a worktree")
    return cli


def execute(args):
    config_path = Config.discover() if args.config is None else args.config
    project = Project(Config.load(config_path))
    command = args.command
    with ExitStack() as stack:
        if command in {"init", "sync", "create", "update", "remove", "doctor"}:
            stack.enter_context(project.lock(create_meta=command == "init"))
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
            return {"baseline": project.initialize()}
        project.state()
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
                wt_path = project.workspace(name)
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
