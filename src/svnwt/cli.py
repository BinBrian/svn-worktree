import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys

from . import __version__, exchange, patch
from .baseline import sync
from .config import Config, resolve_abs
from .maintenance import doctor, ignore_add, ignore_list, ignore_remove, initialize, prepare_project, status
from .process import Error, phase, write_progress
from .state import open_project
from .worktree import create, remove, update, update_abort, update_continue

EXIT_CONFLICT = 3
_SAFE_CLI_TOKEN = re.compile(r"[A-Za-z0-9_./:=-]+")


def _quote_cli_arg(value):
    token = str(value)
    if token and _SAFE_CLI_TOKEN.fullmatch(token):
        return token
    if os.name == "nt":
        # PowerShell literal single-quoted string: no $var or backtick expansion; only single quotes double.
        return "'" + token.replace("'", "''") + "'"
    return shlex.quote(token)


def _cli_prefix(project_arg):
    if not project_arg:
        return "svnwt"
    quoted = _quote_cli_arg(project_arg)
    if str(project_arg).startswith("-"):
        return f"svnwt -C={quoted}"
    return f"svnwt -C {quoted}"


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
    commands.add_parser("status", help="Show SVN changes and worktree registrations, current branches, effective bases and Git status")
    commands.add_parser("doctor", help="Run full repository, baseline manifest, and worktree integrity checks")

    for name, help_text in (
        ("create", "Create a new Git worktree from the current baseline (optionally syncing and transferring SVN edits)"),
        ("update", "Merge the latest baseline into a clean worktree, or continue/abort a pending baseline merge"),
        ("remove", "Remove a clean worktree directory while preserving its Git branch history"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("name", help="Target worktree name")
        if name == "create":
            command.add_argument("--sync", action="store_true", help="Sync internal baseline from remote SVN before creating the worktree")
            command.add_argument("--from-svn", action="store_true", help="Transfer matching local SVN changes into the newly created worktree")
            command.add_argument("--path", action="append", default=[], help="Filter SVN paths to transfer with --from-svn, relative to the SVN root (repeatable)")
        elif name == "update":
            command.add_argument("--sync", action="store_true", help="Sync internal baseline from remote SVN before updating the worktree")
            mode_group = command.add_mutually_exclusive_group()
            mode_group.add_argument("--continue", dest="continue_update", action="store_true", help="Complete a resolved baseline merge and advance the worktree base")
            mode_group.add_argument("--abort", dest="abort_update", action="store_true", help="Abort an in-progress baseline merge and restore the worktree")

    ignore_cmd = commands.add_parser("ignore", help="Inspect or manage explicit local Git exclude rules shared across worktrees")
    ignore_sub = ignore_cmd.add_subparsers(dest="ignore_action", required=True, metavar="ACTION")
    ignore_sub.add_parser("list", help="List core and local ignore patterns")
    ignore_add_cmd = ignore_sub.add_parser("add", help="Add one or more local ignore patterns")
    ignore_add_cmd.add_argument("patterns", nargs="+", metavar="PATTERN", help="Git exclude pattern(s) to add")
    ignore_rm_cmd = ignore_sub.add_parser("remove", help="Remove one or more local ignore patterns")
    ignore_rm_cmd.add_argument("patterns", nargs="+", metavar="PATTERN", help="Local pattern(s) to remove")

    for name, help_text in (
        ("diff", "Extract a text-only unified diff from svn or a worktree"),
        ("merge", "Transfer text-only changes across the SVN/Git boundary (worktree <-> svn) for baseline-aligned worktrees"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("source", help="Source workspace name ('svn' or a worktree name)")
        if name == "merge":
            command.add_argument("target", help="Target workspace name ('svn' or a worktree name; one side must be 'svn')")
            command.add_argument(
                "--dry-run", action="store_true",
                help="Preview without writing. SVN previews exit 3 on predicted conflicts. A Git plan does not predict conflicts.",
            )
            command.add_argument(
                "--force", action="store_true",
                help="Authorize file-level conflicts on selected SVN targets only. Ignored paths and directory replacements stay blocked.",
            )
        command.add_argument("--path", action="append", default=[], help="Filter by path relative to the source workspace root (repeatable)")
        if name == "diff":
            command.add_argument("--base", help="Explicit Git diff base commit for a worktree")
    return cli


def _project_dir(raw):
    path = Path.cwd() if raw is None else Path(raw)
    if not path.is_dir():
        raise Error(f"Project directory does not exist: {path}")
    return resolve_abs(path)


def _open_project(args):
    try:
        root = Config.discover_root() if args.project is None else _project_dir(args.project)
        return open_project(root)
    except (Error, OSError, ValueError, KeyboardInterrupt) as exc:
        if args.command == "merge":
            raise exchange.TransferRejected.before_start(
                exc, args.source, args.target, dry_run=args.dry_run, force=args.force,
            ) from exc
        if args.command == "create" and args.from_svn:
            raise exchange.TransferRejected.before_start(exc, "svn", args.name, create=True) from exc
        raise


def execute(args):
    command = args.command
    if command == "init":
        project = prepare_project(_project_dir(args.project), args.svn_path, args.worktrees)
        initial_state = None
    else:
        project, initial_state = _open_project(args)
    if command == "merge":
        return exchange.merge(
            project, args.source, args.target, paths=args.path, dry_run=args.dry_run, force=args.force,
            state=initial_state,
        )
    if command == "create" and args.from_svn:
        return exchange.create_from_svn(project, args.name, sync=args.sync, paths=args.path)
    with phase(f"Run {command}"):
        if command == "update" and args.sync and (args.continue_update or args.abort_update):
            raise Error("--sync cannot be combined with --continue or --abort")
        if command == "create" and args.path:
            raise Error("--path can only be used with --from-svn")
        if command == "init":
            baseline = initialize(project)
            result = {
                "baseline": baseline,
                "svn": {
                    "path": project.config.svn_rel,
                    "url": project.config.url,
                    "repository_uuid": project.config.repository_uuid,
                },
                "worktrees_dir": project.config.worktrees_rel,
            }
        elif command == "sync":
            result = {"baseline": sync(project)}
        elif command == "doctor":
            result = doctor(project)
        elif command == "ignore":
            if args.ignore_action == "list":
                result = ignore_list(project, state=initial_state)
            elif args.ignore_action == "add":
                result = ignore_add(project, args.patterns)
            elif args.ignore_action == "remove":
                result = ignore_remove(project, args.patterns)
            else:
                raise Error("Unknown ignore action")
        elif command == "update":
            if args.continue_update:
                base = update_continue(project, args.name)
                result = {"workspace": args.name, "operation": "update", "action": "continue", "base": base}
            elif args.abort_update:
                base = update_abort(project, args.name)
                result = {"workspace": args.name, "operation": "update", "action": "abort", "base": base}
            else:
                update(project, args.name, sync=args.sync, cli_prefix=_cli_prefix(getattr(args, "project", None)))
                result = {"workspace": args.name, "operation": command}
        elif command == "create":
            baseline = create(project, args.name, sync=args.sync)
            result = {"workspace": args.name, "operation": command, "baseline": baseline}
        elif command == "remove":
            remove(project, args.name)
            result = {"workspace": args.name, "operation": command}
        elif command == "status":
            result = status(project, state=initial_state)
        elif command == "diff":
            sys.stdout.buffer.write(patch.extract(project, args.source, args.path, args.base, state=initial_state))
            result = None
        else:
            raise Error("Unknown command")
    return result


def _is_transfer_result(command, result):
    return isinstance(result, dict) and (command == "merge" or (command == "create" and result.get("from_svn")))


def exit_code_for_result(command, result):
    if not _is_transfer_result(command, result):
        return 0
    status = result.get("status")
    if result.get("interrupted"):
        return 130
    if status == "applied" or (result.get("dry_run") and status == "planned"):
        return 0
    if status == "conflicted":
        return EXIT_CONFLICT
    return 1


def _report_merge_summary(args, result, code):
    status = result.get("status")
    target = result.get("target")
    vcs = "SVN" if target == "svn" else "Git"
    if code == 130:
        write_progress("svnwt: interrupted; inspect JSON groups and target before retrying\n")
        return
    if code == EXIT_CONFLICT:
        count = len(result.get("conflicts", []))
        if result.get("dry_run"):
            write_progress(
                f"svnwt: merge dry-run predicted {count} native {vcs} conflict(s); no files were modified\n"
            )
            return
        resolver = "'svn resolve' or TortoiseSVN" if target == "svn" else "native git tools"
        write_progress(
            f"svnwt: merge completed with {count} native {vcs} conflict(s); resolve using {resolver}\n"
        )
        return
    warnings = result.get("warnings") or []
    forced = result.get("forced") or []
    dry_run = bool(result.get("dry_run"))
    prefix = "merge dry-run" if dry_run else "merge"
    if status == "rejected":
        if warnings:
            write_progress(
                f"svnwt: {prefix} rejected with {len(warnings)} file conflict warning(s); "
                "inspect JSON warnings or retry with --force\n"
            )
        else:
            write_progress(f"svnwt: {prefix} rejected; see JSON output for details\n")
        return
    if dry_run:
        if status == "incomplete":
            write_progress("svnwt: merge dry-run incomplete; inspect JSON reason and groups\n")
        elif status == "applied" and forced:
            write_progress(
                f"svnwt: merge dry-run planned {len(forced)} authorized file action(s); no files were modified\n"
            )
        return
    if status == "incomplete":
        conflicts = result.get("conflicts") or []
        parts = []
        if conflicts:
            parts.append(f"conflicts={len(conflicts)}")
        if forced:
            parts.append(f"forced={len(forced)}")
        if parts:
            write_progress(f"svnwt: merge incomplete ({'; '.join(parts)}); inspect JSON reason and groups\n")
        else:
            write_progress("svnwt: merge incomplete; see command output above and JSON output for details\n")
    elif status == "applied" and forced:
        write_progress(
            f"svnwt: merge applied with {len(forced)} authorized file action(s); inspect JSON 'forced' for details\n"
        )


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args)
    except (Error, OSError, ValueError, KeyboardInterrupt) as exc:
        interrupted = isinstance(exc, KeyboardInterrupt)
        message = "interrupted; check git status / svn status before retrying" if interrupted else (
            getattr(exc, "summary", None) or str(exc)
        )
        if isinstance(exc, exchange.TransferRejected):
            interrupted = bool(exc.payload.get("interrupted"))
            try:
                print(json.dumps(exc.payload, ensure_ascii=True, indent=2))
            except (OSError, ValueError):
                pass
        write_progress(f"svnwt: {message}\n")
        return 130 if interrupted else 1

    code = exit_code_for_result(args.command, result)
    if result is not None:
        try:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        except (OSError, ValueError) as exc:
            write_progress(
                f"svnwt: command finished but failed to write JSON output ({exc}); "
                f"inspect workspace state before retrying\n"
            )
            return 130 if code == 130 else 1
    if args.command == "merge" and isinstance(result, dict):
        _report_merge_summary(args, result, code)
    elif args.command == "create" and args.from_svn and code:
        write_progress(
            f"svnwt: create --from-svn {result['status']}; inspect workspace '{args.name}' "
            "and JSON groups before retrying\n"
        )
    return code
