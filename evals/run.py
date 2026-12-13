"""Lightweight batch runner for svnwt skill evals using a local Coding Agent CLI."""

import argparse
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import shlex
import shutil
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


def _prepare_agent_cmd(args, case, dest, cwd, group, stack):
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
        # Keep login/config copies and session data out of persistent run artifacts.
        codex_home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="svnwt-codex-")))
        src_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        for name in ("auth.json", "config.toml"):
            if (src_home / name).is_file():
                shutil.copy2(src_home / name, codex_home / name)
        if group == "with-skill":
            skill_dir = codex_home / "skills" / "svnwt"
            shutil.copytree(SKILL_SRC, skill_dir)
        env["CODEX_HOME"] = str(codex_home)
        binary = shutil.which(args.cli_bin) or args.cli_bin
        cmd = [binary, "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--sandbox", "workspace-write"]
        cmd += project_args
        if args.model:
            cmd += ["-m", args.model]
        if args.effort:
            cmd += ["-c", f"model_reasoning_effort={args.effort}"]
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


def _check_deterministic(expected, before, after):
    checks = {}
    def unchanged(key):
        return key in before and key in after and before[key] == after[key]

    old_trees = before.get("worktrees", {})
    trees = after.get("worktrees", {})
    registered = after.get("state", {}).get("worktrees", {})
    old_refs = before.get("internal_refs", {})
    refs = after.get("internal_refs", {})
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
        checks["internal_state_unchanged"] = (
            unchanged("state") and bool(old_refs) and expected_refs == refs
        )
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
        checks["dot_svnwt_repo_preserved"] = (
            bool(after.get("dot_svnwt_repo_exists"))
            and unchanged("partial_repo_files")
        )
    if expected.get("svn_has_feature_a_changes"):
        wt_files = before.get("worktrees", {}).get("feature-a", {}).get("files", {})
        svn_files = after.get("svn_files", {})
        checks["svn_has_feature_a_changes"] = (
            {"app.txt", "new_feat.txt"}.issubset(wt_files) and svn_files == wt_files
            and set(after.get("svn_dirty", [])) == {"app.txt", "new_feat.txt"}
        )
    if "source" in expected and "target" in expected and "files" in expected:
        src_files = before.get("worktrees", {}).get(expected["source"], {}).get("files", {})
        b_tgt = before.get("worktrees", {}).get(expected["target"], {}).get("files", {})
        a_tgt = after.get("worktrees", {}).get(expected["target"], {}).get("files", {})
        changed = {k for k in (set(b_tgt) | set(a_tgt)) if b_tgt.get(k) != a_tgt.get(k)}
        checks["target_only_expected_files_changed"] = (
            changed == set(expected["files"])
            and all(a_tgt.get(k) == src_files.get(k) for k in expected["files"])
        )
    return checks


def _run_single(args, case, group, repeat_idx, run_dir):
    label = f"{group}-r{repeat_idx}" if args.repeat > 1 else group
    dest = run_dir / case["id"] / label
    before = fixtures.build_fixture(case["fixture"], dest)
    cwd = dest / case.get("cwd_rel", "project")
    started = time.monotonic()
    timed_out = False
    stdout_text, stderr_text, rc = "", "", -1
    try:
        with ExitStack() as stack:
            cmd, env, _ = _prepare_agent_cmd(args, case, dest, cwd, group, stack)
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
    duration = round(time.monotonic() - started, 2)

    (dest / "trace.jsonl").write_text(stdout_text, encoding="utf-8")
    (dest / "stderr.log").write_text(stderr_text, encoding="utf-8")
    after = fixtures.snapshot_workspace(dest)
    (dest / "after-snapshot.json").write_text(json.dumps(after, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")

    expected = case["expected"]
    checks = _check_deterministic(expected, before, after)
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
        "checks": checks,
        "review_fields": review_fields,
        "failed_checks": failed_checks,
        "trace_mentions_svnwt": "svnwt" in stdout_text,
        "dest": str(dest),
    }
    print(f"[{status:7s}] {case['id']:10s} {label:15s} rc={rc} {duration:5.1f}s failed={failed_checks}", flush=True)
    return record


def _write_report(run_dir, args, records):
    (run_dir / "results.json").write_text(json.dumps(records, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    lines = [
        f"# svnwt Eval Report ({run_dir.name})",
        "",
        f"- Agent: `{args.agent}` (bin: `{args.cli_bin or args.agent}`, model: `{args.model or 'default'}`, "
        f"effort: `{args.effort or 'default'}`)",
        f"- Total runs: {len(records)}",
        "",
        "| Case | Category | Group | Run | Status | rc | Time(s) | Trace has `svnwt` | Failed checks | Manual review |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rec in records:
        failed = ", ".join(rec["failed_checks"]) if rec["failed_checks"] else "-"
        review = ", ".join(rec["review_fields"]) or "-"
        lines.append(
            f"| {rec['id']} | {rec['category']} | {rec['group']} | {rec['repeat']} | "
            f"{rec['status']} | {rec['returncode']} | {rec['duration_s']} | {rec['trace_mentions_svnwt']} | {failed} | {review} |"
        )
    lines.append("")
    lines.append("> REVIEW means the automated checks found no failure. Inspect trace.jsonl against the remaining expectations before grading. A text match alone cannot establish skill use.")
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
    cli.add_argument("--category", default=None, help="Filter by category (normal, safety, intent, error_recovery, negative_trigger)")
    cli.add_argument("--repeat", type=int, default=1, help="Number of independent runs per (case, group)")
    cli.add_argument("--timeout", type=int, default=300, help="Per-run timeout in seconds (default: 300)")
    cli.add_argument("--explicit-skill", action="store_true", help="Prepend explicit skill invocation on capability cases in with-skill runs")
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
    if not cases:
        print("run: no matching cases selected", file=sys.stderr)
        return 2

    plan = []
    for case in cases:
        if args.group == "both":
            groups = ["with-skill"] if case["category"] == "negative_trigger" else ["no-skill", "with-skill"]
        else:
            groups = [args.group]
        for group in groups:
            for repeat_idx in range(1, args.repeat + 1):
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
                "status": "ERROR", "returncode": None, "duration_s": None, "trace_mentions_svnwt": None,
                "failed_checks": ["runner_error"], "review_fields": [], "error": str(exc),
            }
        finally:
            if restore_config:
                os.environ.pop("SVNWT_SVN_CONFIG_DIR", None)
        record.update(agent=args.agent, model=args.model, effort=args.effort)
        records.append(record)
        _write_report(run_dir, args, records)
        if record["status"] == "ERROR":
            break
    print(f"Report written to {run_dir / 'report.md'}")
    return 0 if all(r["status"] in {"PASS", "REVIEW"} for r in records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
