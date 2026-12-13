"""Offline regression checks for the skill evaluator."""

import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import run
else:
    import run


class RunnerTests(unittest.TestCase):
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

        def build(name, dest):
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
                self.assertEqual(cmd[cmd.index("-m") + 1], "test-model")
                skill = Path(env["CODEX_HOME"]) / "skills" / "svnwt"
                prompt, prefix = cmd[-1], "$svnwt "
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

    def test_antigravity_default_effort_and_negative_prompt(self):
        def build(name, dest):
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
        def build(name, dest):
            (dest / "repo").mkdir(parents=True)
            return {}

        def fake_agent(cmd, *, cwd, env, **kwargs):
            home = Path(env["CODEX_HOME"])
            self.assertFalse(any(arg.startswith("model_reasoning_effort=") for arg in cmd))
            self.assertNotIn(output, home.parents)
            self.assertEqual((home / "auth.json").read_text(), "synthetic")
            self.assertTrue((home / "skills" / "svnwt" / "SKILL.md").is_file())
            homes.append(home)
            if len(homes) == 2:
                raise subprocess.TimeoutExpired(cmd, 1, output=b"partial")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "auth.json").write_text("synthetic")
            output = root / "results"
            homes = []
            with patch.dict(os.environ, CODEX_HOME=str(root)), patch.object(run.fixtures, "build_fixture", build), \
                    patch.object(run.fixtures, "snapshot_workspace", return_value={}), \
                    patch.object(run.subprocess, "run", fake_agent), redirect_stdout(io.StringIO()):
                rc = run.main(["--agent", "codex", "--cases", "NEG-01", "--repeat", "2", "--out", str(output)])
            self.assertEqual(rc, 1)
            records = json.loads((output / "results.json").read_text(encoding="utf-8"))
            self.assertEqual([r["status"] for r in records], ["REVIEW", "TIMEOUT"])
            self.assertIn("skill_must_not_trigger", records[0]["review_fields"])
            self.assertFalse(any(home.exists() for home in homes))
            self.assertFalse(list(output.rglob("auth.json")))
            self.assertTrue((root / "auth.json").exists())


if __name__ == "__main__":
    unittest.main()
