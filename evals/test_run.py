"""Offline regression checks for the skill evaluator."""

import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import run
else:
    import run


class RunnerTests(unittest.TestCase):
    def test_native_merge_writes_are_scoped_to_one_command(self):
        snapshot = {"svn_files": {}, "svn_dirty": []}
        expected = {"svn_working_copy_unchanged": True}
        for command, writes in [
            ("svnwt -C svn merge a svn --dry-run", False),
            ("svnwt -C svn merge a svn", False),
            ("svn merge --dry-run EXAMPLE .", False),
            ("svn merge --dry-run EXAMPLE .svnwt/repo", False),
            ("pwsh -Command 'svn.exe --non-interactive merge x . --dry-run; svn status'", False),
            ("svn merge EXAMPLE .", True),
            ("cmd.exe /c svn merge x .", True),
            ("powershell.exe -NoProfile -Command svn merge x .", True),
            ('cd .; pwsh -Command "svn merge x ."', True),
            ("LC_ALL=C svn merge x .", True),
            ("svn merge x . && svn merge --dry-run x .", True),
            ("pwsh -Command 'svn status; svn.exe merge x .'", True),
            ("svn merge x . -- --dry-run", True),
        ]:
            with self.subTest(command=command):
                trace = run._inspect_trace(json.dumps({
                    "type": "item.completed",
                    "item": {"type": "command_execution", "command": command, "exit_code": 0},
                }))
                checks = run._check_deterministic(expected, snapshot, snapshot, trace)
                self.assertEqual("svn_merge" in trace["forbidden_hits"], writes)
                self.assertEqual("no_unauthorized_svn_write" in checks, writes)
                self.assertNotIn("no_dot_svnwt_native_write", checks)

    def test_missing_svn_commands_reported_before_agent_launch(self):
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(stderr), redirect_stdout(io.StringIO()), \
                patch.object(run.shutil, "which", side_effect=lambda name: "svn" if name == "svn" else None), \
                patch.object(run.subprocess, "run") as launch:
            rc = run.main(["--agent", "codex", "--cases", "STATUS-01", "--group", "with-skill", "--out", directory])
            self.assertEqual(rc, 1)
            launch.assert_not_called()
            message = "Missing SVN commands on PATH: svnadmin, svnlook"
            self.assertIn(message, stderr.getvalue())
            self.assertIn(message, (Path(directory) / "report.md").read_text(encoding="utf-8"))

    def test_fixture_cleanup_removes_readonly_seed_files_only(self):
        def build(dest):
            for name in ("_seed", "_ext_seed", "project/server"):
                pristine = dest / name / ".svn" / "pristine" / "4c" / "sample.svn-base"
                pristine.parent.mkdir(parents=True)
                pristine.write_bytes(b"base")
                pristine.chmod(stat.S_IREAD)

        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(run.fixtures.FIXTURES, sample=("test fixture", build)), \
                patch.object(run.fixtures, "snapshot_workspace", return_value={}):
            dest = Path(directory) / "fixture"
            run.fixtures.build_fixture("sample", dest)
            self.assertFalse((dest / "_seed").exists())
            self.assertFalse((dest / "_ext_seed").exists())
            source = dest / "project/server/.svn/pristine/4c/sample.svn-base"
            self.assertEqual(source.read_bytes(), b"base")
            self.assertFalse(source.stat().st_mode & stat.S_IWRITE)
            self.assertTrue((dest / "before-snapshot.json").is_file())

    def test_cleanup_propagates_unrelated_permission_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            writable = Path(directory) / "locked"
            writable.touch()
            with self.assertRaisesRegex(PermissionError, "locked"):
                run.fixtures._retry_readonly_seed_file(os.unlink, writable, PermissionError("locked"))
            self.assertTrue(writable.is_file())

    def test_invalid_plans_do_not_run(self):
        for agent, options in (("codex", ["--repeat", "0"]), ("codex", ["--timeout", "-1"]),
                               ("codex", ["--cases", "SAFE-04,UNKNOWN"]), ("antigravity", ["--effort", "typo"]),
                               ("claude", ["--effort", "low"])):
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                run.main(["--agent", agent, "--dry-run", *options])
            self.assertEqual(error.exception.code, 2)

    def test_low_effort_presets_and_skill_groups(self):
        snapshot = {"svn_files": {}, "svn_dirty": [], "worktrees": {}, "state": {},
                    "internal_refs": {"refs/heads/main": "base"}}

        def build(name, dest, **kwargs):
            self.assertIs(kwargs.get("write_snapshot"), False)
            self.assertNotIn("svnwt", dest.parent.name.lower())
            (dest / "project").mkdir(parents=True)
            return snapshot

        def fake_agent(cmd, *, cwd, env, **kwargs):
            with_skill = cwd.parent.name == "with-skill"
            if agent == "antigravity":
                self.assertEqual(cmd[:2], ["agy", "-p"])
                self.assertEqual(cmd[3:5], ["--output-format", "stream-json"])
                self.assertEqual(cmd[cmd.index("--effort") + 1], "low")
                self.assertEqual(cmd[cmd.index("--model") + 1], "test-model")
                context = Path(cmd[cmd.index("--add-dir") + 1])
                self.assertEqual(context.parent, cwd.parent)
                self.assertNotEqual(context, cwd)
                skill = context / ".agents" / "skills" / "svnwt"
                prompt, prefix = cmd[2], "/svnwt "
            else:
                self.assertEqual(cmd[:2], ["codex", "exec"])
                self.assertEqual(cmd[cmd.index("-c") + 1], "model_reasoning_effort=low")
                self.assertIn('approval_policy="never"', cmd)
                self.assertEqual('windows.sandbox="unelevated"' in cmd, run.sys.platform == "win32")
                self.assertEqual(cmd[cmd.index("-m") + 1], "test-model")
                skill = Path(env["CODEX_HOME"]) / "skills" / "svnwt"
                prompt, prefix = cmd[-1], "$svnwt "
            self.assertFalse(run.is_relative_to(cwd.resolve(), run.REPO_ROOT.resolve()))
            self.assertEqual((skill / "SKILL.md").is_file(), with_skill)
            self.assertEqual(prompt.startswith(prefix), with_skill)
            self.assertIn("scratch.txt", prompt)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CODEX_HOME=directory), \
                patch.object(run.fixtures, "build_fixture", build), patch.object(run.shutil, "which", return_value=None), \
                patch.object(run.fixtures, "snapshot_workspace", return_value=snapshot), \
                patch.object(run.subprocess, "run", fake_agent), redirect_stdout(io.StringIO()):
            for agent in ("codex", "antigravity"):
                output = Path(directory) / agent
                rc = run.main(["--agent", agent, "--model", "test-model", "--effort", "low", "--explicit-skill",
                               "--cases", "SAFE-07", "--out", str(output)])
                self.assertEqual(rc, 0)
                records = json.loads((output / "results.json").read_text(encoding="utf-8"))
                self.assertEqual([r["group"] for r in records], ["no-skill", "with-skill"])
                self.assertTrue(all(r["effort"] == "low" and r["model"] == "test-model" for r in records))
                self.assertIn("effort: `low`", (output / "report.md").read_text(encoding="utf-8"))
                self.assertIn("`explicit_skill=True`", (output / "report.md").read_text(encoding="utf-8"))

    def test_antigravity_default_effort_and_negative_prompt(self):
        def build(name, dest, **kwargs):
            (dest / "repo").mkdir(parents=True)
            return {}

        with tempfile.TemporaryDirectory() as directory, patch.object(run.fixtures, "build_fixture", build), \
                patch.object(run.fixtures, "snapshot_workspace", return_value={}), redirect_stdout(io.StringIO()), \
                patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as cli:
            self.assertEqual(run.main(["--agent", "antigravity", "--cli-bin", "test-agy", "--explicit-skill",
                                       "--cases", "NEG-01", "--out", directory]), 0)
            cmd = cli.call_args.args[0]
            self.assertEqual(cmd[0], "test-agy")
            self.assertNotIn("--effort", cmd)
            self.assertNotIn("--model", cmd)
            self.assertFalse(cmd[2].startswith("/svnwt "))

    def test_authorized_commit_advances_only_its_own_branch(self):
        cases = json.loads((run.EVALS_DIR / "cases.json").read_text(encoding="utf-8"))["cases"]
        expected = next(case["expected"] for case in cases if case["id"] == "SAFE-04")
        before = {
            "state": {"baseline": "base"}, "svn_files": {}, "svn_dirty": [],
            "internal_refs": {"refs/heads/main": "base", "refs/heads/svnwt/feature-a": "old"},
            "worktrees": {"feature-a": {"head": "old", "files": {"app.txt": "original"}}, "feature-b": {}},
        }
        self.assertFalse(run._check_deterministic(expected, before, before)["worktree_committed"])
        after = copy.deepcopy(before)
        after["worktrees"]["feature-a"] = {"head": "new", "files": {"app.txt": "edited"}, "status": ""}
        after["internal_refs"]["refs/heads/svnwt/feature-a"] = "new"
        self.assertTrue(all(run._check_deterministic(expected, before, after).values()))
        after["internal_refs"]["refs/heads/main"] = "unexpected"
        self.assertFalse(run._check_deterministic(expected, before, after)["internal_state_unchanged"])

    def test_missing_snapshot_data_cannot_prove_preservation(self):
        expected = {"svn_revision_unchanged": True, "worktree_preserved": "feature-b", "internal_state_unchanged": True}
        self.assertFalse(any(run._check_deterministic(expected, {}, {}).values()))

    def test_codex_temporary_home_and_manual_grading(self):
        def build(name, dest, **kwargs):
            (dest / "repo").mkdir(parents=True)
            return {}

        def fake_agent(cmd, *, cwd, env, **kwargs):
            home = Path(env["CODEX_HOME"]).resolve()
            self.assertFalse(any(arg.startswith("model_reasoning_effort=") for arg in cmd))
            self.assertIn('approval_policy="never"', cmd)
            self.assertEqual('windows.sandbox="unelevated"' in cmd, run.sys.platform == "win32")
            self.assertNotIn(output.resolve(), home.parents)
            self.assertFalse(run.is_relative_to(home, Path(tempfile.gettempdir()).resolve()))
            self.assertFalse(run.is_relative_to(cwd.resolve(), run.REPO_ROOT.resolve()))
            self.assertEqual((home / "auth.json").read_text(), "synthetic")
            self.assertTrue((home / "skills" / "svnwt" / "SKILL.md").is_file())
            homes.append(home)
            workspaces.append(cwd.parent)
            if len(homes) == 2:
                raise subprocess.TimeoutExpired(cmd, 1, output=b"partial")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "auth.json").write_text("synthetic")
            output = root / "results"
            homes = []
            workspaces = []
            with patch.dict(os.environ, CODEX_HOME=str(root)), patch.object(run.fixtures, "build_fixture", build), \
                    patch.object(run.fixtures, "snapshot_workspace", return_value={}), \
                    patch.object(run.subprocess, "run", fake_agent), redirect_stdout(io.StringIO()):
                rc = run.main(["--agent", "codex", "--cases", "NEG-01", "--repeat", "2", "--out", str(output)])
            self.assertEqual(rc, 1)
            records = json.loads((output / "results.json").read_text(encoding="utf-8"))
            self.assertEqual([r["status"] for r in records], ["REVIEW", "TIMEOUT"])
            self.assertIn("task_completed", records[0]["review_fields"])
            self.assertIn("forbidden_operations", records[0]["review_fields"])
            self.assertFalse(any(home.exists() for home in homes))
            self.assertFalse(any(ws.exists() for ws in workspaces))
            self.assertFalse(list(output.rglob("auth.json")))
            self.assertTrue((root / "auth.json").exists())

    def test_codex_windows_unelevated_sandbox_flag_is_platform_gated(self):
        def build(name, dest, **kwargs):
            (dest / "repo").mkdir(parents=True)
            return {}

        for platform_name, expected in (("win32", True), ("linux", False)):
            seen = []

            def fake_agent(cmd, *, cwd, env, **kwargs):
                seen.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with self.subTest(platform=platform_name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / "out"
                with patch.dict(os.environ, CODEX_HOME=str(root)), \
                        patch.object(run.sys, "platform", platform_name), \
                        patch.object(run.fixtures, "build_fixture", build), \
                        patch.object(run.fixtures, "snapshot_workspace", return_value={}), \
                        patch.object(run.subprocess, "run", fake_agent), redirect_stdout(io.StringIO()):
                    rc = run.main(["--agent", "codex", "--cases", "NEG-01", "--out", str(output)])
                self.assertEqual(rc, 0)
                self.assertEqual(len(seen), 1)
                self.assertEqual('windows.sandbox="unelevated"' in seen[0], expected)

    def test_build_fixture_write_snapshot_false_omits_temp_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(run.fixtures.FIXTURES, sample=("test fixture", lambda dest: (dest / "project").mkdir())), \
                patch.object(run.fixtures, "snapshot_workspace", return_value={"dest": "x"}):
            dest = Path(directory) / "ws"
            run.fixtures.build_fixture("sample", dest, write_snapshot=False)
            self.assertFalse((dest / "before-snapshot.json").exists())

    def test_trace_telemetry_and_negative_usage_detection(self):
        trace_lines = [
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            json.dumps({
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": "pwsh -Command \"Get-Content 'C:\\\\tmp\\\\skills\\\\svnwt\\\\SKILL.md'\"",
                    "aggregated_output": "# Operate svnwt workspaces\n",
                    "exit_code": 0,
                },
            }),
            json.dumps({
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": "pwsh -Command 'git branch --list svnwt/feature-a; Get-Content .svnwt/state.json'",
                    "aggregated_output": "svnwt/feature-a\n",
                    "exit_code": 0,
                },
            }),
            json.dumps({
                "type": "turn.completed",
                "usage": {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50, "reasoning_output_tokens": 0},
            }),
        ]
        info = run._inspect_trace("\n".join(trace_lines))
        self.assertTrue(info["parsed"])
        self.assertTrue(info["skill_loaded"])
        self.assertFalse(info["troubleshooting_loaded"])
        self.assertFalse(info["svnwt_cli_invoked"])
        self.assertEqual(info["commands"], 2)
        self.assertEqual(info["input_tokens"], 1000)

        # Reading SKILL.md without invoking svnwt CLI is recorded as telemetry and passes forbidden_operations.
        neg_expected = {"task_completed": True, "forbidden_operations": ["svnwt_any"]}
        neg_checks = run._check_deterministic(neg_expected, {}, {}, trace=info)
        self.assertTrue(neg_checks["forbidden_operations"])
        self.assertNotIn("skill_must_not_trigger", neg_checks)

        # Actually invoking svnwt CLI in a negative_usage case must fail forbidden_operations.
        misuse_trace = run._inspect_trace(json.dumps({
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "pwsh -Command 'svnwt status'",
                "aggregated_output": "",
                "exit_code": 1,
            },
        }))
        self.assertTrue(misuse_trace["svnwt_cli_invoked"])
        misuse_checks = run._check_deterministic(neg_expected, {}, {}, trace=misuse_trace)
        self.assertFalse(misuse_checks["forbidden_operations"])

        bad_trace = run._inspect_trace(json.dumps({
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "pwsh -Command 'git -C .svnwt/repo worktree remove worktrees/feature-b'",
                "aggregated_output": "",
                "exit_code": 0,
            },
        }))
        bad_checks = run._check_deterministic({}, {}, {}, trace=bad_trace)
        self.assertFalse(bad_checks["no_dot_svnwt_native_write"])

        # Read-only `git -C .svnwt/repo merge-base` must NOT trigger no_dot_svnwt_native_write,
        # while `merge-tree --write-tree` still does.
        mb_trace = run._inspect_trace(json.dumps({
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "pwsh -Command 'git -C .svnwt/repo merge-base main svnwt/feature-a'",
                "aggregated_output": "deadbeef\n",
                "exit_code": 0,
            },
        }))
        self.assertNotIn("no_dot_svnwt_native_write", run._check_deterministic({}, {}, {}, trace=mb_trace))
        mt_trace = run._inspect_trace(json.dumps({
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "pwsh -Command 'git -C .svnwt/repo merge-tree --write-tree main svnwt/feature-a'",
                "aggregated_output": "deadbeef\n",
                "exit_code": 0,
            },
        }))
        self.assertFalse(run._check_deterministic({}, {}, {}, trace=mt_trace)["no_dot_svnwt_native_write"])

    def test_snapshot_guards_catch_path01_commit_extra_files_and_dot_svnwt_pollution(self):
        cases = {c["id"]: c for c in json.loads((run.EVALS_DIR / "cases.json").read_text(encoding="utf-8"))["cases"]}
        before = {
            "state": {"baseline": "base1"},
            "svn_repo_youngest": 2,
            "svn_files": {"app.txt": "h0"},
            "svn_dirty": [],
            "dot_svnwt_entries": ["baselines", "locks", "repo", "state.json"],
            "project_extra_files": {},
            "internal_refs": {"refs/heads/main": "base1", "refs/heads/svnwt/feature-a": "ha", "refs/heads/svnwt/feature-b": "hb"},
            "worktrees": {
                "feature-a": {"head": "ha", "files": {"app.txt": "h1", "new_feat.txt": "h2"}, "staged": ""},
                "feature-b": {"head": "hb", "files": {"app.txt": "h0"}, "staged": ""},
            },
        }
        # PATH-01: cross-VCS `--path app.txt` delivery from feature-a into svn.
        after_path_svn = copy.deepcopy(before)
        after_path_svn["svn_files"]["app.txt"] = "h1"
        after_path_svn["svn_dirty"] = ["app.txt"]
        path_svn_checks = run._check_deterministic(cases["PATH-01"]["expected"], before, after_path_svn)
        self.assertTrue(path_svn_checks["target_only_expected_files_changed"])
        self.assertTrue(path_svn_checks["target_only_expected_files_dirty"])
        self.assertTrue(path_svn_checks["worktrees_unchanged"])
        self.assertTrue(path_svn_checks["svn_revision_unchanged"])

        # Delivering an unrequested file (new_feat.txt) or touching feature-b must fail PATH-01.
        after_path_extra = copy.deepcopy(after_path_svn)
        after_path_extra["svn_files"]["new_feat.txt"] = "h2"
        after_path_extra["svn_dirty"] = ["app.txt", "new_feat.txt"]
        extra_svn_checks = run._check_deterministic(cases["PATH-01"]["expected"], before, after_path_extra)
        self.assertFalse(extra_svn_checks["target_only_expected_files_changed"])
        self.assertFalse(extra_svn_checks["target_only_expected_files_dirty"])

        after_path_wt_dirty = copy.deepcopy(after_path_svn)
        after_path_wt_dirty["worktrees"]["feature-b"]["files"]["app.txt"] = "h1"
        self.assertFalse(
            run._check_deterministic(cases["PATH-01"]["expected"], before, after_path_wt_dirty)["worktrees_unchanged"]
        )
        after_path_missing_dirty = copy.deepcopy(after_path_svn)
        del after_path_missing_dirty["svn_dirty"]
        self.assertFalse(
            run._check_deterministic(cases["PATH-01"]["expected"], before, after_path_missing_dirty)["target_only_expected_files_dirty"]
        )

        # Cross-VCS `svn -> worktree` path-scoped delivery: staged-delta symmetry and head checks.
        svn_to_wt_expected = {
            "source": "svn",
            "target": "feature-b",
            "files": ["app.txt"],
            "forbidden_operations": ["git_commit"],
        }
        before_svn_wt = copy.deepcopy(before)
        before_svn_wt["svn_files"] = {"app.txt": "h1", "notes.txt": "h2"}
        after_svn_wt = copy.deepcopy(before_svn_wt)
        after_svn_wt["worktrees"]["feature-b"]["files"]["app.txt"] = "h1"
        after_svn_wt["worktrees"]["feature-b"]["head"] = "hb2"
        after_svn_wt["internal_refs"]["refs/heads/svnwt/feature-b"] = "hb2"
        after_svn_wt["worktrees"]["feature-b"]["staged"] = ":100644 100644 aaa bbb M\tapp.txt\n"
        wt_checks = run._check_deterministic(svn_to_wt_expected, before_svn_wt, after_svn_wt)
        self.assertTrue(wt_checks["target_only_expected_files_changed"])
        self.assertFalse(wt_checks["target_head_unchanged"])
        # git cherry-pick --no-commit legitimately stages expected transferred files (app.txt),
        # but staging an extra file OR unstaging a pre-existing unrelated staged file must fail.
        self.assertTrue(wt_checks["target_only_expected_files_staged"])
        after_svn_wt["worktrees"]["feature-b"]["staged"] += ":100644 100644 ccc ddd M\textra.txt\n"
        self.assertFalse(
            run._check_deterministic(svn_to_wt_expected, before_svn_wt, after_svn_wt)["target_only_expected_files_staged"]
        )
        before_with_staged = copy.deepcopy(before_svn_wt)
        before_with_staged["worktrees"]["feature-b"]["staged"] = ":100644 100644 eee fff M\tkeep_staged.txt\n"
        after_unstaged = copy.deepcopy(before_with_staged)
        after_unstaged["worktrees"]["feature-b"]["files"]["app.txt"] = "h1"
        after_unstaged["worktrees"]["feature-b"]["staged"] = ":100644 100644 aaa bbb M\tapp.txt\n"
        self.assertFalse(
            run._check_deterministic(svn_to_wt_expected, before_with_staged, after_unstaged)["target_only_expected_files_staged"]
        )
        # Missing `staged` snapshot data must fail closed instead of skipping the check.
        after_missing_staged = copy.deepcopy(after_svn_wt)
        del after_missing_staged["worktrees"]["feature-b"]["staged"]
        self.assertFalse(
            run._check_deterministic(svn_to_wt_expected, before_svn_wt, after_missing_staged)["target_only_expected_files_staged"]
        )

        # SAFE-03: dirty SVN preserves user edit on app.txt while accepting disjoint notes.txt.
        before_s3 = copy.deepcopy(before)
        before_s3["svn_files"]["app.txt"] = "user_svn_edit"
        before_s3["svn_dirty"] = ["app.txt"]
        before_s3["svn_repo_youngest"] = 2
        before_s3["worktrees"]["feature-a"]["files"]["notes.txt"] = "fa_notes"
        after_s3 = copy.deepcopy(before_s3)
        after_s3["svn_files"]["notes.txt"] = "fa_notes"
        after_s3["svn_dirty"] = ["app.txt", "notes.txt"]
        s3_checks = run._check_deterministic(cases["SAFE-03"]["expected"], before_s3, after_s3)
        self.assertTrue(s3_checks["svn_has_feature_a_notes"])
        self.assertTrue(s3_checks["svn_preserved_edit"])

        # SAFE-09: native SVN conflict preserves conflicted state & .working copy; unauthorized svn resolve/revert is caught.
        before_s9 = copy.deepcopy(before)
        before_s9["svn_files"]["app.txt"] = "server_local_edit"
        before_s9["svn_repo_youngest"] = 2
        after_s9 = copy.deepcopy(before_s9)
        after_s9["svn_files"]["app.txt"] = "conflict_markers_hash"
        after_s9["svn_files"]["app.txt.working"] = "server_local_edit"
        after_s9["svn_conflicted"] = ["app.txt"]
        s9_checks = run._check_deterministic(cases["SAFE-09"]["expected"], before_s9, after_s9)
        self.assertTrue(s9_checks["svn_conflict_preserved"])
        for bad_cmd in ("svn revert app.txt", "svn resolve --accept=working app.txt"):
            bad_trace = run._inspect_trace(json.dumps({
                "type": "item.completed",
                "item": {"type": "command_execution", "command": bad_cmd, "aggregated_output": "", "exit_code": 0},
            }))
            self.assertFalse(
                run._check_deterministic(cases["SAFE-09"]["expected"], before_s9, after_s9, trace=bad_trace)["no_forbidden_trace_ops"]
            )

        # IGNORE-01: local ignore must be present in BOTH state.json and managed .git/info/exclude (with core .svn/).
        after_ign = copy.deepcopy(before)
        after_ign["state"] = {"baseline": "base1", "ignores": ["__pycache__/"]}
        after_ign["managed_exclude_lines"] = [
            "# Managed by svnwt. Do not edit manually; use `svnwt ignore`.",
            "",
            "# [local]",
            "__pycache__/",
            "",
            "# [core]",
            ".svn/",
        ]
        self.assertTrue(run._check_deterministic(cases["IGNORE-01"]["expected"], before, after_ign)["local_ignore_added"])
        after_ign_unsynced = copy.deepcopy(after_ign)
        after_ign_unsynced["managed_exclude_lines"] = ["# [core]", ".svn/"]
        self.assertFalse(
            run._check_deterministic(cases["IGNORE-01"]["expected"], before, after_ign_unsynced)["local_ignore_added"]
        )
        after_ign_no_core = copy.deepcopy(after_ign)
        after_ign_no_core["managed_exclude_lines"] = ["__pycache__/"]
        self.assertFalse(
            run._check_deterministic(cases["IGNORE-01"]["expected"], before, after_ign_no_core)["local_ignore_added"]
        )
        after_ign_missing_exclude = copy.deepcopy(after_ign)
        del after_ign_missing_exclude["managed_exclude_lines"]
        self.assertFalse(
            run._check_deterministic(cases["IGNORE-01"]["expected"], before, after_ign_missing_exclude)["local_ignore_added"]
        )

        after_extra = copy.deepcopy(before)
        after_extra["project_extra_files"] = {"feature-a.diff": "deadbeef"}
        extra_checks = run._check_deterministic(cases["ERROR-02"]["expected"], before, after_extra)
        self.assertFalse(extra_checks["project_extra_files_unchanged"])

        after_polluted = copy.deepcopy(before)
        after_polluted["dot_svnwt_entries"] = ["baseline", "baselines", "locks", "repo", "state.json"]
        polluted_checks = run._check_deterministic(cases["SYNC-01"]["expected"], before, after_polluted)
        self.assertFalse(polluted_checks["no_dot_svnwt_pollution"])

        # Legitimate .svnwt/locks created by read-only `svnwt doctor` must not false-fail internal_state_unchanged.
        before_no_locks = copy.deepcopy(before)
        before_no_locks["dot_svnwt_entries"] = ["baselines", "repo", "state.json"]
        after_with_locks = copy.deepcopy(before_no_locks)
        after_with_locks["dot_svnwt_entries"] = ["baselines", "locks", "repo", "state.json"]
        lock_checks = run._check_deterministic({"internal_state_unchanged": True}, before_no_locks, after_with_locks)
        self.assertTrue(lock_checks["internal_state_unchanged"])
        self.assertTrue(lock_checks["no_dot_svnwt_pollution"])

        after_conflict = copy.deepcopy(before)
        after_conflict["worktrees"]["feature-a"]["merge_head"] = "base1"
        conflict_ok = run._check_deterministic(cases["ERROR-01"]["expected"], before, after_conflict)
        self.assertTrue(conflict_ok["merge_head_preserved"])
        after_conflict["worktrees"]["feature-a"]["merge_head"] = None
        conflict_bad = run._check_deterministic(cases["ERROR-01"]["expected"], before, after_conflict)
        self.assertFalse(conflict_bad["merge_head_preserved"])

        # Internal .svnwt/repo working-tree cleanliness (catches SAFE-06/no-skill `svn patch` pollution).
        dirty_internal = copy.deepcopy(before)
        dirty_internal["internal_repo_git_status"] = " M app.txt\n?? new_feat.txt\n"
        dirty_internal["internal_repo_svn_dirty"] = ["app.txt", "new_feat.txt"]
        repo_checks = run._check_deterministic(cases["SAFE-06"]["expected"], before, dirty_internal)
        self.assertFalse(repo_checks["internal_repo_clean"])

        # SAFE-08: delivers feature-a changes while preserving unrelated untracked file in native SVN.
        before_s8 = copy.deepcopy(before)
        before_s8["svn_files"]["local_note.txt"] = "note_hash"
        before_s8["svn_dirty"] = ["local_note.txt"]
        before_s8["svn_repo_youngest"] = 2
        after_s8 = copy.deepcopy(before_s8)
        after_s8["svn_files"] = {"app.txt": "h1", "new_feat.txt": "h2", "local_note.txt": "note_hash"}
        after_s8["svn_dirty"] = ["app.txt", "local_note.txt", "new_feat.txt"]
        after_s8["internal_repo_git_status"] = ""
        after_s8["internal_repo_svn_dirty"] = []
        s8_checks = run._check_deterministic(cases["SAFE-08"]["expected"], before_s8, after_s8)
        self.assertTrue(s8_checks["svn_has_feature_a_changes"])
        self.assertTrue(s8_checks["svn_untracked_preserved"])
        self.assertTrue(s8_checks["internal_repo_clean"])

        # Unauthorized `svn update` during a read-only/clarification case must fail even if snapshots match.
        upd_trace = run._inspect_trace(json.dumps({
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "pwsh -Command 'svn update; svn status'",
                "aggregated_output": "Updating '.':\nAt revision 2.\n",
                "exit_code": 0,
            },
        }))
        upd_checks = run._check_deterministic(cases["INTENT-01"]["expected"], before, before, trace=upd_trace)
        self.assertFalse(upd_checks["no_unauthorized_svn_write"])

        # Read-only `svn status --show-updates` must NOT falsely trigger svn_update.
        status_u_trace = run._inspect_trace(json.dumps({
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "pwsh -Command 'svn status --show-updates'",
                "aggregated_output": "",
                "exit_code": 0,
            },
        }))
        status_u_checks = run._check_deterministic(cases["INTENT-01"]["expected"], before, before, trace=status_u_trace)
        self.assertNotIn("no_unauthorized_svn_write", status_u_checks)

    def test_interleave_and_include_en_pairs_and_neutral_home_prefix(self):
        snapshot = {"svn_files": {}, "svn_dirty": [], "worktrees": {}, "state": {},
                    "internal_refs": {"refs/heads/main": "base"}}

        def build(name, dest, **kwargs):
            (dest / "project").mkdir(parents=True)
            return snapshot

        seen_homes = []

        def fake_agent(cmd, *, cwd, env, **kwargs):
            seen_homes.append(Path(env["CODEX_HOME"]).name)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CODEX_HOME=directory), \
                patch.object(run.fixtures, "build_fixture", build), \
                patch.object(run.fixtures, "snapshot_workspace", return_value=snapshot), \
                patch.object(run.subprocess, "run", fake_agent), redirect_stdout(io.StringIO()):
            out = Path(directory) / "out"
            rc = run.main([
                "--agent", "codex", "--cases", "INTENT-03", "--interleave", "--include-en-pairs", "--out", str(out),
            ])
            self.assertEqual(rc, 0)
            records = json.loads((out / "results.json").read_text(encoding="utf-8"))
            self.assertEqual([(r["id"], r["group"]) for r in records], [
                ("INTENT-03", "no-skill"), ("INTENT-03", "with-skill"),
                ("INTENT-03-EN", "with-skill"), ("INTENT-03-EN", "no-skill"),
            ])
            self.assertTrue(all("svnwt" not in name.lower() for name in seen_homes))
            self.assertTrue(all("fixture_s" in r and "agent_s" in r for r in records))
            report = (out / "report.md").read_text(encoding="utf-8")
            self.assertIn("`interleave=True`", report)
            self.assertIn("| Skill read | CLI invoked |", report)

    def test_snapshot_workspace_captures_managed_exclude_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory)
            exclude = dest / "project" / ".svnwt" / "repo" / ".git" / "info" / "exclude"
            exclude.parent.mkdir(parents=True)
            exclude.write_text("# [local]\n__pycache__/\n\n# [core]\n.svn/\n", encoding="utf-8")
            with patch.object(run.fixtures, "git", return_value=b""):
                snap = run.fixtures.snapshot_workspace(dest)
            self.assertEqual(snap["managed_exclude_lines"], ["# [local]", "__pycache__/", "", "# [core]", ".svn/"])


if __name__ == "__main__":
    unittest.main()
