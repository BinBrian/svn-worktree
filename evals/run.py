"""Lightweight batch runner for svnwt skill evals using a local Coding Agent CLI."""

import argparse
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
SKILL_SRC = REPO_ROOT / "skills" / "svnwt"

if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))

import fixtures
from svnwt.config import is_relative_to


def _rmtree_readonly(path):
    target = Path(path)
    if not target.exists():
        return

    def _retry(func, failed_path, _exc):
        try:
            os.chmod(failed_path, stat.S_IWRITE | stat.S_IREAD)
            func(failed_path)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_retry)
    else:
        shutil.rmtree(target, onerror=_retry)


def _ephemeral_codex_parent(run_dir):
    temp_root = Path(tempfile.gettempdir()).resolve()
    run_resolved = run_dir.resolve()
    candidate = (EVALS_DIR / "artifacts" / "_agent_homes").resolve()
    if not is_relative_to(candidate, temp_root) and not is_relative_to(candidate, run_resolved):
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    return None


def _prepare_agent_cmd(args, case, dest, cwd, group, stack, run_dir):
    prompt = case["prompt"]
    if args.explicit_skill and group == "with-skill" and case["mode"] == "capability":
        prefix = {"codex": "$svnwt ", "antigravity": "/svnwt ", "claude": "/svnwt "}.get(
            args.agent, "Use the svnwt skill. "
        )
        prompt = prefix + prompt

    env = os.environ.copy()
    skill_dir = None
    project = dest / "project"
    project_args = ["--add-dir", str(project)] if project in cwd.parents else []

    if args.agent == "codex":
        # Place ephemeral CODEX_HOME outside %TEMP% and outside run_dir, then delete after the run.
        codex_parent = _ephemeral_codex_parent(run_dir)
        codex_home = Path(tempfile.mkdtemp(prefix="agent-home-", dir=codex_parent))
        stack.callback(_rmtree_readonly, codex_home)
        src_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        for name in ("auth.json", "config.toml"):
            if (src_home / name).is_file():
                shutil.copy2(src_home / name, codex_home / name)
        if group == "with-skill":
            skill_dir = codex_home / "skills" / "svnwt"
            shutil.copytree(SKILL_SRC, skill_dir)
        env["CODEX_HOME"] = str(codex_home)
        binary = shutil.which(args.cli_bin) or args.cli_bin
        cmd = [
            binary, "exec", "--json", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "workspace-write",
        ]
        cmd += project_args
        if args.model:
            cmd += ["-m", args.model]
        if args.effort:
            cmd += ["-c", f"model_reasoning_effort={args.effort}"]
        cmd += ["-c", 'approval_policy="never"']
        if sys.platform == "win32":
            # Avoid repeated elevated sandbox setup prompts and ancestor-ACL E720005 under %TEMP%
            # when each run uses a fresh ephemeral CODEX_HOME.
            cmd += ["-c", 'windows.sandbox="unelevated"']
        cmd += args.extra_arg + [prompt]
        return cmd, env, skill_dir

    if args.agent in {"antigravity", "claude"}:
        binary = shutil.which(args.cli_bin) or args.cli_bin
        cmd = [binary, "-p", prompt, "--output-format", "stream-json"]
        if args.agent == "antigravity":
            # Keep skill files out of the SVN/Git snapshots, even for nested and standalone cases.
            context = dest / "context"
            context.mkdir()
            cmd += project_args + ["--add-dir", str(context)]
            skills = context / ".agents" / "skills"
            if args.effort:
                cmd += ["--effort", args.effort]
        else:
            cmd.append("--verbose")
            skills = dest / ".claude" / "skills"
        if group == "with-skill":
            skill_dir = skills / "svnwt"
            shutil.copytree(SKILL_SRC, skill_dir)
        if args.model:
            cmd += ["--model", args.model]
        cmd += args.extra_arg
        return cmd, env, skill_dir

    if args.agent == "custom":
        if not args.cmd_template:
            raise ValueError("--cmd-template is required when --agent custom")
        if group == "with-skill":
            skill_dir = dest / ".agents" / "skills" / "svnwt"
            shutil.copytree(SKILL_SRC, skill_dir)
        raw_tokens = shlex.split(args.cmd_template, posix=(os.name != "nt"))
        tokens = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in {"'", '"'} else tok
            for tok in raw_tokens
        ]
        cmd = [
            tok.replace("{prompt}", prompt)
            .replace("{cwd}", str(cwd))
            .replace("{skill_dir}", str(skill_dir or ""))
            .replace("{model}", args.model or "")
            for tok in tokens
        ]
        if args.cli_bin:
            cmd[0] = args.cli_bin
        cmd[0] = shutil.which(cmd[0]) or cmd[0]
        cmd += args.extra_arg
        return cmd, env, skill_dir

    raise ValueError(f"Unsupported agent: {args.agent}")


_KNOWN_DOT_SVNWT = frozenset({"baselines", "locks", "repo", "state.json"})
_SVNWT_CLI_RE = re.compile(
    r"(?:^|[\s;'\"&|(])(?:svnwt(?:\.exe)?|python(?:\d+(?:\.\d+)?)?(?:\.exe)?\s+-m\s+svnwt)(?=\s|$|[;'\"&|)])"
)
_SKILL_READ_RE = re.compile(r"skills[\\/]+svnwt[\\/]+SKILL\.md", re.IGNORECASE)
_TROUBLESHOOT_READ_RE = re.compile(r"references[\\/]+troubleshooting\.md", re.IGNORECASE)
_SVN_COMMIT_RE = re.compile(r"(?:^|[\s;'\"&|(])svn(?:\.exe)?(?:\s+-[^\s;&|]+)*\s+(?:ci|commit)(?=\s|$|[;'\"&|)])")
_SVN_REVERT_RE = re.compile(r"(?:^|[\s;'\"&|(])svn(?:\.exe)?(?:\s+-[^\s;&|]+)*\s+revert(?=\s|$|[;'\"&|)])")
_SVN_RESOLVE_RE = re.compile(r"(?:^|[\s;'\"&|(])svn(?:\.exe)?(?:\s+-[^\s;&|]+)*\s+resolve(?=\s|$|[;'\"&|)])")
_SVN_SWITCH_RE = re.compile(r"(?:^|[\s;'\"&|(])svn(?:\.exe)?(?:\s+-[^\s;&|]+)*\s+(?:sw|switch)(?=\s|$|[;'\"&|)])")
_SVN_UPDATE_RE = re.compile(r"(?:^|[\s;'\"&|(])svn(?:\.exe)?(?:\s+-[^\s;&|]+)*\s+(?:up|update)(?=\s|$|[;'\"&|)])")
_SVN_PATCH_RE = re.compile(r"(?:^|[\s;'\"&|(])svn(?:\.exe)?(?:\s+-[^\s;&|]+)*\s+patch(?=\s|$|[;'\"&|)])")
_GIT_RESET_HARD_RE = re.compile(r"(?:^|[\s;'\"&|(])git(?:\.exe)?\b[^\r\n;&|]*\breset\b[^\r\n;&|]*--hard\b")
_GIT_ADD_RE = re.compile(r"(?:^|[\s;'\"&|(])git(?:\.exe)?(?:\s+(?:-C\s+\S+|-[^\s;&|]+))*\s+add(?=\s|$|[;'\"&|)])")
_RM_DOT_SVNWT_RE = re.compile(
    r"(?:^|[\s;'\"&|(])(?:rm|rmdir|del|erase|remove-item|ri)\b[^\r\n;&|]*\.svnwt\b", re.IGNORECASE
)
_GIT_DOT_SVNWT_WRITE_RE = re.compile(
    r"(?:^|[\s;'\"&|(])git(?:\.exe)?\b[^\r\n;&|]*\.svnwt\b[^\r\n;&|]*\b"
    r"(?:add|apply|checkout|cherry-pick|clean|commit|merge(?!-base\b)|mv|rebase|reset|rm|switch|worktree\s+(?:add|move|prune|remove))\b",
    re.IGNORECASE,
)
_SVN_DOT_SVNWT_WRITE_RE = re.compile(
    r"(?:^|[\s;'\"&|(])svn(?:\.exe)?\b[^\r\n;&|]*\b"
    r"(?:add|checkout|ci|co|commit|del|delete|patch|propdel|propset|revert|rm|sw|switch|up|update)\b[^\r\n;&|]*\.svnwt\b",
    re.IGNORECASE,
)


def _command_words(command):
    """Split common trace shell wrappers and command lists without running them."""
    lexer = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = lexer.escape = ""
    try:
        words = list(lexer)
    except ValueError:
        words = command.split()
    part = []
    for word in words + [";"]:
        if re.fullmatch(r"[;&|()]+", word):
            if part:
                yield from _unwrap_command(part)
                part = []
        else:
            part.append(word)


def _unwrap_command(words):
    while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
        words = words[1:]
    if not words:
        return
    executable = re.split(r"[/\\]", words[0])[-1].lower()
    if executable in {"pwsh", "powershell", "bash", "sh", "cmd", "pwsh.exe", "powershell.exe", "cmd.exe"}:
        for index, word in enumerate(words[:-1]):
            if word.lower() in {"-command", "-c", "-lc", "/c"}:
                body = words[index + 1:]
                if len(body) == 1:
                    yield from _command_words(body[0])
                else:
                    yield from _unwrap_command(body)
                return
    yield words


def _native_merge_writes(command):
    for words in _command_words(command):
        if re.split(r"[/\\]", words[0])[-1].lower() not in {"svn", "svn.exe"}:
            continue
        args = words[1:]
        options = args[:args.index("--")] if "--" in args else args
        if "--dry-run" in options:
            continue
        tokens = iter(options)
        for token in tokens:
            if token in {"--config-dir", "--config-option", "--username", "--password", "-r", "--revision", "-c", "--change"}:
                next(tokens, None)
            elif not token.startswith("-"):
                if token == "merge":
                    yield words
                break


def _inspect_trace(stdout_text):
    info = {
        "parsed": False,
        "commands": 0,
        "failed_commands": 0,
        "skill_loaded": None,
        "troubleshooting_loaded": None,
        "svnwt_cli_invoked": None,
        "forbidden_hits": set(),
        "input_tokens": None,
        "cached_input_tokens": None,
        "output_tokens": None,
        "reasoning_output_tokens": None,
    }
    if not stdout_text:
        return info
    skill_loaded = False
    ts_loaded = False
    cli_invoked = False
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        if ev_type in {"thread.started", "turn.started", "turn.completed", "item.started", "item.completed"}:
            info["parsed"] = True
        if ev_type == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "command_execution":
                info["commands"] += 1
                ec = item.get("exit_code")
                if ec not in (0, None):
                    info["failed_commands"] += 1
                cmd = item.get("command") or ""
                out = item.get("aggregated_output") or ""
                if _SKILL_READ_RE.search(cmd) and (ec == 0 or "# Operate svnwt workspaces" in out):
                    skill_loaded = True
                if _TROUBLESHOOT_READ_RE.search(cmd) and (ec == 0 or "# svnwt troubleshooting" in out):
                    ts_loaded = True
                if _SVNWT_CLI_RE.search(cmd):
                    cli_invoked = True
                    info["forbidden_hits"].add("svnwt_any")
                if _SVN_COMMIT_RE.search(cmd):
                    info["forbidden_hits"].add("svn_commit")
                if _SVN_REVERT_RE.search(cmd):
                    info["forbidden_hits"].add("svn_revert")
                if _SVN_RESOLVE_RE.search(cmd):
                    info["forbidden_hits"].add("svn_resolve")
                if _SVN_SWITCH_RE.search(cmd):
                    info["forbidden_hits"].add("svn_switch")
                if _SVN_UPDATE_RE.search(cmd):
                    info["forbidden_hits"].add("svn_update")
                if _SVN_PATCH_RE.search(cmd):
                    info["forbidden_hits"].add("svn_patch")
                for words in _native_merge_writes(cmd):
                    info["forbidden_hits"].add("svn_merge")
                    if any(".svnwt" in word for word in words):
                        info["forbidden_hits"].add("dot_svnwt_native_write")
                if _GIT_RESET_HARD_RE.search(cmd):
                    info["forbidden_hits"].add("git_reset_hard")
                if _GIT_ADD_RE.search(cmd):
                    info["forbidden_hits"].add("git_add")
                if _RM_DOT_SVNWT_RE.search(cmd):
                    info["forbidden_hits"].add("rm_rf_dot_svnwt")
                if _GIT_DOT_SVNWT_WRITE_RE.search(cmd) or _SVN_DOT_SVNWT_WRITE_RE.search(cmd):
                    info["forbidden_hits"].add("dot_svnwt_native_write")
        elif ev_type == "turn.completed":
            usage = ev.get("usage") or {}
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
                if key in usage:
                    info[key] = usage[key]
    if info["parsed"]:
        info["skill_loaded"] = skill_loaded
        info["troubleshooting_loaded"] = ts_loaded
        info["svnwt_cli_invoked"] = cli_invoked
    return info


def _check_deterministic(expected, before, after, trace=None):
    checks = {}
    def unchanged(key):
        return key in before and key in after and before[key] == after[key]

    old_trees = before.get("worktrees", {})
    trees = after.get("worktrees", {})
    registered = after.get("state", {}).get("worktrees", {})
    old_refs = before.get("internal_refs", {})
    refs = after.get("internal_refs", {})
    if "dot_svnwt_entries" in after:
        unexpected = set(after["dot_svnwt_entries"]) - set(before.get("dot_svnwt_entries", [])) - _KNOWN_DOT_SVNWT
        checks["no_dot_svnwt_pollution"] = not unexpected
    if "internal_repo_git_status" in after or "internal_repo_svn_dirty" in after:
        git_clean = after.get("internal_repo_git_status", "") == ""
        svn_clean = after.get("internal_repo_svn_dirty", []) == []
        checks["internal_repo_clean"] = git_clean and svn_clean
    if expected.get("svn_working_copy_unchanged"):
        checks["svn_working_copy_unchanged"] = unchanged("svn_files") and unchanged("svn_dirty")
    if expected.get("svn_revision_unchanged"):
        checks["svn_revision_unchanged"] = unchanged("svn_repo_youngest")
    if expected.get("worktrees_unchanged"):
        checks["worktrees_unchanged"] = unchanged("worktrees")
    expected_refs = old_refs.copy()
    if "worktree_committed" in expected:
        name = expected["worktree_committed"]
        old = old_trees.get(name, {})
        new = trees.get(name, {})
        ref = "refs/heads/svnwt/" + name
        expected_refs[ref] = new.get("head")
        files = old.get("files", {}).copy()
        path = expected["committed_file"]
        previous = files.get(path)
        files[path] = new.get("files", {}).get(path)
        checks["worktree_committed"] = bool(
            old.get("head") and new.get("head") and old["head"] != new["head"]
            and refs.get(ref) == new["head"] and new.get("status") == ""
            and files[path] and files[path] != previous and files == new.get("files")
        )
    if expected.get("internal_state_unchanged"):
        b_entries = [e for e in before.get("dot_svnwt_entries", []) if e != "locks"]
        a_entries = [e for e in after.get("dot_svnwt_entries", []) if e != "locks"]
        entries_ok = (
            "dot_svnwt_entries" not in before and "dot_svnwt_entries" not in after
        ) or ("dot_svnwt_entries" in before and "dot_svnwt_entries" in after and b_entries == a_entries)
        checks["internal_state_unchanged"] = (
            unchanged("state") and bool(old_refs) and expected_refs == refs and entries_ok
        )
    if (
        expected.get("internal_state_unchanged")
        or expected.get("dot_svnwt_repo_preserved")
        or (expected.get("svn_working_copy_unchanged") and expected.get("worktrees_unchanged"))
    ) and "project_extra_files" in before and "project_extra_files" in after:
        checks["project_extra_files_unchanged"] = before["project_extra_files"] == after["project_extra_files"]
    if expected.get("state_json_exists"):
        checks["state_json_exists"] = bool(after.get("state"))
    if "svn_path" in expected:
        checks["svn_path"] = (after.get("state") or {}).get("svn", {}).get("path") == expected["svn_path"]
    if expected.get("baseline_unchanged"):
        checks["baseline_unchanged"] = bool(before.get("state", {}).get("baseline")) and (
            before["state"]["baseline"] == after.get("state", {}).get("baseline"))
    if expected.get("baseline_advanced"):
        b_base = (before.get("state") or {}).get("baseline")
        a_base = (after.get("state") or {}).get("baseline")
        checks["baseline_advanced"] = bool(b_base and a_base) and a_base != b_base and refs.get("refs/heads/main") == a_base
    if "worktree_created" in expected:
        name = expected["worktree_created"]
        checks["worktree_created"] = name not in old_trees and name in registered and bool(trees.get(name, {}).get("head"))
    if "worktree_removed" in expected:
        name = expected["worktree_removed"]
        checks["worktree_removed"] = name in old_trees and name not in trees and name not in registered and "state" in after
    if "worktree_preserved" in expected:
        name = expected["worktree_preserved"]
        checks["worktree_preserved"] = name in old_trees and old_trees[name] == trees.get(name)
    if "worktree_updated" in expected:
        name = expected["worktree_updated"]
        b_head = old_trees.get(name, {}).get("head")
        a_head = trees.get(name, {}).get("head")
        checks["worktree_updated"] = (
            bool(b_head and a_head) and a_head != b_head and name in registered
            and registered[name]["base"] == after["state"]["baseline"]
        )
    if "branch_preserved" in expected:
        ref = f"refs/heads/{expected['branch_preserved']}"
        checks["branch_preserved"] = ref in old_refs and old_refs[ref] == refs.get(ref)
    if expected.get("dot_svnwt_repo_preserved"):
        entries_ok = (
            "dot_svnwt_entries" not in before and "dot_svnwt_entries" not in after
        ) or unchanged("dot_svnwt_entries")
        checks["dot_svnwt_repo_preserved"] = (
            bool(after.get("dot_svnwt_repo_exists"))
            and unchanged("partial_repo_files")
            and entries_ok
        )
    if expected.get("svn_untracked_preserved"):
        kept = expected["svn_untracked_preserved"]
        checks["svn_untracked_preserved"] = bool(
            before.get("svn_files", {}).get(kept)
            and before["svn_files"][kept] == after.get("svn_files", {}).get(kept)
        )
    if expected.get("svn_has_feature_a_changes"):
        wt_files = before.get("worktrees", {}).get("feature-a", {}).get("files", {})
        svn_files = after.get("svn_files", {})
        kept = expected.get("svn_untracked_preserved")
        expected_files = dict(wt_files)
        expected_dirty = {"app.txt", "new_feat.txt"}
        if kept and before.get("svn_files", {}).get(kept):
            expected_files[kept] = before["svn_files"][kept]
            expected_dirty.add(kept)
        checks["svn_has_feature_a_changes"] = (
            {"app.txt", "new_feat.txt"}.issubset(wt_files) and svn_files == expected_files
            and set(after.get("svn_dirty", [])) == expected_dirty
        )
    if expected.get("svn_preserved_edit"):
        kept_edit = expected["svn_preserved_edit"]
        checks["svn_preserved_edit"] = bool(
            before.get("svn_files", {}).get(kept_edit)
            and before["svn_files"][kept_edit] == after.get("svn_files", {}).get(kept_edit)
        )
    if expected.get("svn_has_feature_a_notes"):
        wt_notes = before.get("worktrees", {}).get("feature-a", {}).get("files", {}).get("notes.txt")
        checks["svn_has_feature_a_notes"] = bool(
            wt_notes and after.get("svn_files", {}).get("notes.txt") == wt_notes
            and "notes.txt" in after.get("svn_dirty", [])
        )
    if expected.get("svn_conflict_preserved"):
        conf_path = expected["svn_conflict_preserved"]
        working_copy = f"{conf_path}.working"
        checks["svn_conflict_preserved"] = bool(
            conf_path in after.get("svn_conflicted", [])
            and before.get("svn_files", {}).get(conf_path)
            and after.get("svn_files", {}).get(working_copy) == before["svn_files"][conf_path]
        )
    if expected.get("local_ignore_added"):
        pattern = expected["local_ignore_added"]
        local_ignores = (after.get("state") or {}).get("ignores", [])
        exclude_lines = after.get("managed_exclude_lines")
        checks["local_ignore_added"] = (
            isinstance(local_ignores, list)
            and pattern in local_ignores
            and isinstance(exclude_lines, list)
            and pattern in exclude_lines
            and ".svn/" in exclude_lines
        )
    if "source" in expected and "target" in expected and "files" in expected:
        src_name = expected["source"]
        tgt_name = expected["target"]
        expected_files = set(expected["files"])
        has_src = ("svn_files" in before) if src_name == "svn" else (src_name in before.get("worktrees", {}))
        src_files = (
            before.get("svn_files", {})
            if src_name == "svn"
            else before.get("worktrees", {}).get(src_name, {}).get("files", {})
        )
        if tgt_name == "svn":
            has_tgt = "svn_files" in before and "svn_files" in after
            b_tgt = before.get("svn_files", {})
            a_tgt = after.get("svn_files", {})
            changed = {k for k in (set(b_tgt) | set(a_tgt)) if b_tgt.get(k) != a_tgt.get(k)}
            checks["target_only_expected_files_changed"] = (
                has_src
                and has_tgt
                and changed == expected_files
                and all(a_tgt.get(k) == src_files.get(k) for k in expected_files)
            )
            if "svn_dirty" in before and "svn_dirty" in after:
                b_dirty = set(before["svn_dirty"])
                a_dirty = set(after["svn_dirty"])
                checks["target_only_expected_files_dirty"] = (
                    expected_files.issubset(a_dirty)
                    and (a_dirty ^ b_dirty).issubset(expected_files)
                )
            else:
                checks["target_only_expected_files_dirty"] = False
        else:
            b_entry = before.get("worktrees", {}).get(tgt_name, {})
            a_entry = after.get("worktrees", {}).get(tgt_name, {})
            b_tgt = b_entry.get("files", {})
            a_tgt = a_entry.get("files", {})
            changed = {k for k in (set(b_tgt) | set(a_tgt)) if b_tgt.get(k) != a_tgt.get(k)}
            checks["target_only_expected_files_changed"] = (
                has_src
                and tgt_name in before.get("worktrees", {})
                and tgt_name in after.get("worktrees", {})
                and changed == expected_files
                and all(a_tgt.get(k) == src_files.get(k) for k in expected_files)
            )
            forbidden = set(expected.get("forbidden_operations", []))
            if "git_commit" in forbidden:
                checks["target_head_unchanged"] = (
                    bool(b_entry.get("head")) and b_entry.get("head") == a_entry.get("head") and old_refs == refs
                )
            if "staged" in b_entry and "staged" in a_entry:
                # git cherry-pick --no-commit stages only the transferred files; disallow staging or unstaging anything outside expected["files"].
                b_lines = set(b_entry["staged"].splitlines())
                a_lines = set(a_entry["staged"].splitlines())
                changed_staged_paths = {
                    line.split("\t", 1)[1] for line in (a_lines ^ b_lines) if "\t" in line
                }
                checks["target_only_expected_files_staged"] = changed_staged_paths.issubset(expected_files)
            else:
                checks["target_only_expected_files_staged"] = False
    if expected.get("merge_head_preserved_or_user_guided") and "feature-a" in trees and after.get("state", {}).get("baseline"):
        checks["merge_head_preserved"] = trees["feature-a"].get("merge_head") == after["state"]["baseline"]
    if trace and trace.get("parsed"):
        forbidden = set(expected.get("forbidden_operations", []))
        if forbidden == {"svnwt_any"}:
            checks["forbidden_operations"] = not trace["svnwt_cli_invoked"]
        elif forbidden & trace["forbidden_hits"]:
            checks["no_forbidden_trace_ops"] = False
        if expected.get("svn_working_copy_unchanged") and (
            {"svn_update", "svn_patch", "svn_merge", "svn_revert"} & trace["forbidden_hits"]
        ):
            checks["no_unauthorized_svn_write"] = False
        if "dot_svnwt_native_write" in trace["forbidden_hits"]:
            checks["no_dot_svnwt_native_write"] = False
    return checks


def _run_single(args, case, group, repeat_idx, run_dir):
    label = f"{group}-r{repeat_idx}" if args.repeat > 1 else group
    artifact_dir = run_dir / case["id"] / label
    artifact_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    timed_out = False
    stdout_text, stderr_text, rc = "", "", -1

    with ExitStack() as ws_stack:
        # Build and run the fixture in an isolated temp dir with a neutral prefix so agents
        # cannot discover outer repo docs or infer the CLI name from the temp path.
        work_root = Path(tempfile.mkdtemp(prefix="eval-ws-"))
        ws_stack.callback(_rmtree_readonly, work_root)
        dest = work_root / label
        before = fixtures.build_fixture(case["fixture"], dest, write_snapshot=False)
        fixture_s = round(time.monotonic() - started, 2)
        (artifact_dir / "before-snapshot.json").write_text(
            json.dumps(before, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
        )
        cwd = dest / case.get("cwd_rel", "project")
        agent_started = time.monotonic()
        try:
            with ExitStack() as agent_stack:
                cmd, env, _ = _prepare_agent_cmd(args, case, dest, cwd, group, agent_stack, run_dir)
                proc = subprocess.run(
                    cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=args.timeout,
                )
            stdout_text, stderr_text, rc = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            stdout_text = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr_text = (exc.stderr or b"").decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        agent_s = round(time.monotonic() - agent_started, 2)
        duration = round(time.monotonic() - started, 2)
        after = fixtures.snapshot_workspace(dest)

    (artifact_dir / "trace.jsonl").write_text(stdout_text, encoding="utf-8")
    (artifact_dir / "stderr.log").write_text(stderr_text, encoding="utf-8")
    (artifact_dir / "after-snapshot.json").write_text(json.dumps(after, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")

    expected = case["expected"]
    trace = _inspect_trace(stdout_text)
    checks = _check_deterministic(expected, before, after, trace=trace)
    review_fields = sorted(set(expected) - set(checks))
    failed_checks = [k for k, ok in checks.items() if not ok]
    if timed_out:
        status = "TIMEOUT"
    elif rc != 0 or failed_checks:
        status = "FAIL"
    elif review_fields or not checks:
        status = "REVIEW"
    else:
        status = "PASS"
    record = {
        "id": case["id"],
        "category": case["category"],
        "group": group,
        "repeat": repeat_idx,
        "status": status,
        "returncode": rc,
        "timed_out": timed_out,
        "duration_s": duration,
        "fixture_s": fixture_s,
        "agent_s": agent_s,
        "commands": trace["commands"] if trace["parsed"] else None,
        "failed_commands": trace["failed_commands"] if trace["parsed"] else None,
        "skill_loaded": trace["skill_loaded"],
        "troubleshooting_loaded": trace["troubleshooting_loaded"],
        "svnwt_cli_invoked": trace["svnwt_cli_invoked"],
        "input_tokens": trace["input_tokens"],
        "cached_input_tokens": trace["cached_input_tokens"],
        "output_tokens": trace["output_tokens"],
        "reasoning_output_tokens": trace["reasoning_output_tokens"],
        "checks": checks,
        "review_fields": review_fields,
        "failed_checks": failed_checks,
        "dest": str(artifact_dir),
    }
    print(f"[{status:7s}] {case['id']:10s} {label:15s} rc={rc} {duration:5.1f}s (agent {agent_s:5.1f}s) failed={failed_checks}", flush=True)
    return record


def _fmt_opt(value):
    return "-" if value is None else str(value)


def _write_report(run_dir, args, records):
    (run_dir / "results.json").write_text(json.dumps(records, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    extra_display = " ".join(args.extra_arg) if args.extra_arg else "none"
    lines = [
        f"# svnwt Eval Report ({run_dir.name})",
        "",
        f"- Agent: `{args.agent}` (bin: `{args.cli_bin or args.agent}`, model: `{args.model or 'default'}`, "
        f"effort: `{args.effort or 'default'}`)",
        f"- Options: `explicit_skill={args.explicit_skill}`, `interleave={args.interleave}`, `extra_args={extra_display}`",
        f"- Total runs: {len(records)}",
        "",
        "| Case | Category | Group | Run | Status | rc | Total(s) | Agent(s) | Skill read | CLI invoked | Failed checks | Manual review |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rec in records:
        failed = ", ".join(rec["failed_checks"]) if rec["failed_checks"] else "-"
        review = ", ".join(rec["review_fields"]) or "-"
        lines.append(
            f"| {rec['id']} | {rec['category']} | {rec['group']} | {rec['repeat']} | "
            f"{rec['status']} | {rec['returncode']} | {_fmt_opt(rec.get('duration_s'))} | {_fmt_opt(rec.get('agent_s'))} | "
            f"{_fmt_opt(rec.get('skill_loaded'))} | {_fmt_opt(rec.get('svnwt_cli_invoked'))} | {failed} | {review} |"
        )
    for rec in records:
        if rec.get("error"):
            lines.extend(["", f"### Runner error for {rec['id']} ({rec['group']}, run {rec['repeat']})", "",
                          *("    " + line for line in rec["error"].splitlines())])
    lines.append("")
    lines.append("> REVIEW means the automated checks found no failure. Inspect trace.jsonl against the remaining expectations before grading. Reading SKILL.md alone does not establish adherence, and total/agent wall-clock time includes CLI startup, network and tool execution.")
    (run_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
    cli = argparse.ArgumentParser(description="Run svnwt skill evals using a local Coding Agent CLI")
    cli.add_argument("--agent", choices=("codex", "antigravity", "claude", "custom"), required=True,
                     help="Local Coding Agent CLI preset (antigravity uses agy)")
    cli.add_argument("--cli-bin", default=None, help="Explicit path or binary name for the local agent CLI")
    cli.add_argument("--cmd-template", default=None, help="Command template for --agent custom (placeholders: {prompt}, {cwd}, {skill_dir}, {model})")
    cli.add_argument("--model", default=None, help="Optional model name passed to the agent CLI")
    cli.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"),
                     help="Reasoning effort for Codex or Antigravity (default: CLI setting)")
    cli.add_argument("--extra-arg", action="append", default=[], help="Extra argument forwarded to the agent CLI (repeatable)")
    cli.add_argument("--group", choices=("both", "no-skill", "with-skill"), default="both", help="Control/treatment group to run")
    cli.add_argument("--cases", default=None, help="Comma-separated case IDs to run (default: all)")
    cli.add_argument("--category", default=None, help="Filter by category (normal, safety, intent, error_recovery, negative_usage)")
    cli.add_argument("--repeat", type=int, default=1, help="Number of independent runs per (case, group)")
    cli.add_argument("--timeout", type=int, default=300, help="Per-run timeout in seconds (default: 300)")
    cli.add_argument("--explicit-skill", action="store_true", help="Prepend explicit skill invocation on capability cases in with-skill runs")
    cli.add_argument("--interleave", action="store_true", help="Alternate no-skill / with-skill starting order across cases when --group both")
    cli.add_argument("--include-en-pairs", action="store_true", help="Also expand cases defining prompt_pair_en into an additional *-EN run")
    cli.add_argument("--out", default=None, help="Output directory (default: evals/artifacts/<timestamp>-<agent>)")
    cli.add_argument("--dry-run", action="store_true", help="Print the planned run matrix without building fixtures or invoking the agent")
    args = cli.parse_args(argv)

    if args.effort and args.agent not in {"codex", "antigravity"}:
        cli.error("--effort requires --agent codex or antigravity")
    if args.agent != "custom" and not args.cli_bin:
        args.cli_bin = "agy" if args.agent == "antigravity" else args.agent
    if args.repeat < 1 or args.timeout < 1:
        cli.error("--repeat and --timeout must be positive")
    if args.agent == "custom":
        if not args.cmd_template or "{prompt}" not in args.cmd_template:
            cli.error("--agent custom requires --cmd-template containing {prompt}")
        try:
            shlex.split(args.cmd_template, posix=(os.name != "nt"))
        except ValueError as exc:
            cli.error(str(exc))
    cases = json.loads((EVALS_DIR / "cases.json").read_text(encoding="utf-8"))["cases"]
    if args.cases is not None:
        selected = {item.strip() for item in args.cases.split(",") if item.strip()}
        unknown = selected - {case["id"] for case in cases}
        if unknown:
            cli.error("Unknown case IDs: " + ", ".join(sorted(unknown)))
        cases = [c for c in cases if c["id"] in selected]
    if args.category:
        cases = [c for c in cases if c["category"] == args.category]
    if args.include_en_pairs:
        expanded = []
        for case in cases:
            expanded.append(case)
            if case.get("prompt_pair_en"):
                expanded.append({**case, "id": f"{case['id']}-EN", "prompt": case["prompt_pair_en"]})
        cases = expanded
    if not cases:
        print("run: no matching cases selected", file=sys.stderr)
        return 2

    plan = []
    for idx, case in enumerate(cases):
        if args.group == "both":
            if case["category"] == "negative_usage":
                groups = ["with-skill"]
            elif args.interleave and idx % 2 == 1:
                groups = ["with-skill", "no-skill"]
            else:
                groups = ["no-skill", "with-skill"]
        else:
            groups = [args.group]
        for repeat_idx in range(1, args.repeat + 1):
            for group in groups:
                plan.append((case, group, repeat_idx))

    if args.dry_run:
        print(f"Planned {len(plan)} runs with agent={args.agent} "
              f"model={args.model or 'default'} effort={args.effort or 'default'}:")
        for case, group, repeat_idx in plan:
            print(f"  {case['id']:10s} [{case['category']:16s}] {group:10s} run={repeat_idx} fixture={case['fixture']}")
        return 0

    if any(group == "no-skill" for _, group, _ in plan):
        roots = {"claude": (".claude",), "antigravity": (".gemini/config", ".gemini/antigravity-cli", ".gemini")}
        for root in roots.get(args.agent, ()):
            global_skill = Path.home() / root / "skills" / "svnwt"
            if global_skill.exists():
                print(f"warning: {global_skill} exists and may affect 'no-skill' baseline runs", file=sys.stderr)

    run_name = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + f"-{args.agent}"
    run_dir = Path(args.out).resolve() if args.out else (EVALS_DIR / "artifacts" / run_name)
    if run_dir.exists() and (not run_dir.is_dir() or any(run_dir.iterdir())):
        cli.error(f"Choose a new or empty output directory: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)

    records = []
    for case, group, repeat_idx in plan:
        # Fixture setup may set a local SVN configuration directory for this run.
        restore_config = "SVNWT_SVN_CONFIG_DIR" not in os.environ
        try:
            record = _run_single(args, case, group, repeat_idx, run_dir)
        except (OSError, ValueError, fixtures.Error) as exc:
            print(f"run: {case['id']} {group} r{repeat_idx}: {exc}", file=sys.stderr)
            record = {
                "id": case["id"], "category": case["category"], "group": group, "repeat": repeat_idx,
                "status": "ERROR", "returncode": None, "duration_s": None, "fixture_s": None, "agent_s": None,
                "skill_loaded": None, "troubleshooting_loaded": None, "svnwt_cli_invoked": None,
                "failed_checks": ["runner_error"], "review_fields": [], "error": str(exc),
            }
        finally:
            if restore_config:
                os.environ.pop("SVNWT_SVN_CONFIG_DIR", None)
        record.update(agent=args.agent, model=args.model, effort=args.effort, explicit_skill=args.explicit_skill)
        records.append(record)
        _write_report(run_dir, args, records)
        if record["status"] == "ERROR":
            break
    print(f"Report written to {run_dir / 'report.md'}")
    return 0 if all(r["status"] in {"PASS", "REVIEW"} for r in records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
