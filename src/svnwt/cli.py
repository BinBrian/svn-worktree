import argparse
import json
from pathlib import Path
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
    for name in ("init", "sync", "status", "doctor", "list", "recover"):
        commands.add_parser(name)
    for name in ("create", "update", "remove"):
        command = commands.add_parser(name)
        command.add_argument("name")
    for name in ("diff", "export", "merge"):
        command = commands.add_parser(name)
        command.add_argument("source")
        if name == "merge":
            command.add_argument("target")
            command.add_argument("--dry-run", action="store_true")
        if name == "export":
            command.add_argument("-o", "--output", required=True, type=Path)
        command.add_argument("--scope", choices=("all", "committed", "uncommitted"), default="all")
        command.add_argument("--include-untracked", action="store_true")
        command.add_argument("--path", action="append", default=[])
        command.add_argument("--base", help="Explicit Git diff base after changing local history")
        revisions = command.add_mutually_exclusive_group()
        revisions.add_argument("-c", "--change", type=int)
        revisions.add_argument("-r", "--revision")
    command = commands.add_parser("apply")
    command.add_argument("target")
    command.add_argument("patch", type=Path)
    command.add_argument("--dry-run", action="store_true")
    return cli


def execute(args):
    project = Project(Config.load(args.config))
    with project.lock(recover=args.command == "recover"), phase(f"Run {args.command}"):
        command = args.command
        if command == "init":
            return {"baseline": project.initialize()}
        if command == "recover":
            return patch.recover(project)
        project.state()
        if command == "sync":
            return {"baseline": project.sync()}
        if command == "doctor":
            return project.doctor()
        if command in {"create", "update", "remove"}:
            getattr(project, command)(args.name)
            return {"workspace": args.name, "operation": command}
        if command == "list":
            return project.state()["worktrees"]
        if command == "status":
            state = project.state()
            return {
                "baseline": state["baseline"],
                "server": sorted(svn_api.dirty_paths(project.config.primary)),
                "worktrees": {
                    name: {**entry, "status": git(project.workspace(name), "status", "--short").decode("utf-8", "replace")}
                    for name, entry in state["worktrees"].items()
                },
            }
        if command == "apply":
            return patch.apply(project, args.target, args.patch.read_bytes(), args.dry_run)
        if command == "merge":
            if args.source == args.target:
                raise Error("Source and target must differ")
            project.workspace(args.target)
        if command == "export" and (args.output.exists() or args.output.is_symlink()):
            raise Error(f"Patch output already exists: {args.output}")
        data = patch.extract(project, args.source, args.scope, args.include_untracked, args.path, args.base, args.revision, args.change)
        if command == "diff":
            sys.stdout.buffer.write(data)
            return None
        if command == "export":
            with args.output.open("xb") as stream:
                stream.write(data)
            return {"patch": str(args.output), "bytes": len(data)}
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
        print("svnwt: interrupted; check .svnwt/pending.json before retrying", file=sys.stderr)
        return 130
