import argparse
from contextlib import ExitStack
import json
import sys

from .config import Config
from .process import Error, git
from .project import Project, phase
from . import patch
from . import svn as svn_api


def parser():
    cli = argparse.ArgumentParser(prog="svnwt", description="Local worktrees for SVN projects (text-only MVP)")
    cli.add_argument("--config", default="svnwt.toml")
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("init", "sync", "status", "doctor"):
        commands.add_parser(name)
    for name in ("create", "update", "remove"):
        command = commands.add_parser(name)
        command.add_argument("name")
    for name in ("diff", "merge"):
        command = commands.add_parser(name)
        command.add_argument("source")
        if name == "merge":
            command.add_argument("target")
            command.add_argument("--dry-run", action="store_true")
        command.add_argument("--path", action="append", default=[])
        command.add_argument("--base", help="Explicit Git diff base after changing local history")
    return cli


def execute(args):
    project = Project(Config.load(args.config))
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
        if command in {"create", "update", "remove"}:
            getattr(project, command)(args.name)
            return {"workspace": args.name, "operation": command}
        if command == "status":
            state = project.state()
            return {
                "baseline": state["baseline"],
                "svn": sorted(svn_api.dirty_paths(project.config.svn_path)),
                "worktrees": {
                    name: {**entry, "status": git(project.workspace(name), "status", "--short").decode("utf-8", "replace")}
                    for name, entry in state["worktrees"].items()
                },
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
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (Error, OSError, ValueError) as exc:
        print(f"svnwt: {getattr(exc, 'summary', None) or str(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("svnwt: interrupted; check git status / svn status before retrying", file=sys.stderr)
        return 130
