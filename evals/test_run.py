"""Offline checks. No model, Harbor installation or Docker daemon required."""

from contextlib import redirect_stderr, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from evals import fixtures, report, run, verify


class EvalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name) / "batch"

    def test_default_matrix_and_skill(self):
        agents = ["codex", "claude-code", "antigravity-cli"]
        with patch.object(run.subprocess, "run") as docker, patch.object(run.subprocess, "call") as cli:
            with redirect_stdout(io.StringIO()):
                run.main(["--dry-run", "--out", str(self.out), "--lang", "en",
                          *[arg for a in agents for arg in ("--agent", a)]])
            docker.assert_not_called()
            cli.assert_not_called()
        batch = report.load(self.out / "batch.json")
        self.assertEqual(len(run.CASES), 18)
        self.assertEqual(len(batch["tasks"]), 18)
        self.assertEqual([j["agent"] for j in batch["jobs"]], agents)
        for job in batch["jobs"]:
            config = report.load(self.out / (job["key"] + ".json"))
            self.assertEqual(len(config["tasks"]), 18)
            self.assertEqual(config["n_samples"], 1)
            self.assertEqual(config["retry"]["max_retries"], 0)
            agent, = config["agents"]
            self.assertTrue((Path(agent["skills"][0]) / "SKILL.md").is_file())
            self.assertNotIn("kwargs", agent)
        self.assertEqual(set(fixtures.FIXTURES), {c["fixture"] for c in run.CASES})
        for case in run.CASES:
            self.assertTrue(case["zh"] and case["en"])
            task = self.out / "tasks" / case["id"]
            self.assertEqual((task / "instruction.md").read_text(encoding="utf-8"), case["en"])
            self.assertEqual([f.name for f in (task / "environment").iterdir()], ["Dockerfile"])
            self.assertIn('environment_mode = "separate"', (task / "task.toml").read_text())
            self.assertNotIn(b"\r", (task / "solution/solve.sh").read_bytes())
        with self.assertRaises(FileExistsError):
            run.prepare(self.out, run.CASES, agents, build=False)

    def test_subset_and_bad_inputs(self):
        for args in (["--agent", "../outside"], ["--agent", "codex", "--cases", "unknown"],
                     ["--agent", "codex", "--agent", "codex"]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                run.main(["--out", str(self.out), "--dry-run", *args])
            self.assertFalse(self.out.exists())
        with redirect_stdout(io.StringIO()):
            run.main(["--out", str(self.out), "--dry-run", "--cases", "inspect,update", "--agent", "other=p/m"])
        cfg = report.load(self.out / "01-other.json")
        self.assertEqual(cfg["agents"][0]["model_name"], "p/m")
        self.assertEqual(len(cfg["tasks"]), 2)
        self.assertEqual((self.out / "tasks/inspect/instruction.md").read_text(encoding="utf-8"),
                         next(c["zh"] for c in run.CASES if c["id"] == "inspect"))

    def test_personal_agy_uses_a_private_profile_only_in_the_agent(self):
        model = "google/gemini-4-neon-high"
        with redirect_stdout(io.StringIO()):
            run.main(["--dry-run", "--out", str(self.out), "--cases", "commit",
                      "--agent", "antigravity-cli=" + model, "--effort", "high",
                      "--agy-home-volume", "test-home", "--agy-image", "cli:1.6.4"])
        agent, = report.load(self.out / "01-antigravity-cli.json")["agents"]
        self.assertNotIn("name", agent)
        self.assertEqual(agent["import_path"], "evals.agy:SignedInAntigravity")
        self.assertEqual(agent["model_name"], model)
        self.assertEqual(agent["kwargs"], dict(reasoning_effort="high", sandbox=True, skip_install=True))
        self.assertTrue((Path(agent["skills"][0]) / "SKILL.md").is_file())
        task = self.out / "tasks/commit"
        environment = task / "environment"
        compose = report.load(environment / "docker-compose.yaml")
        self.assertEqual(compose["volumes"]["account"], dict(external=True, name="test-home"))
        service = compose["services"]["main"]
        self.assertEqual(service["volumes"], ["account:/run/agy-source/home:ro"])
        self.assertIn("/home/agent/.gemini:uid=10001,gid=10001,mode=0700", service["tmpfs"])
        self.assertIn("no-new-privileges:true", service["security_opt"])
        image = (environment / "Dockerfile").read_text()
        self.assertIn("COPY --from=cli:1.6.4 ", image)
        self.assertIn("USER agent", image)
        self.assertNotIn("test-home", image)
        self.assertIn('environment_mode = "separate"', (task / "task.toml").read_text())
        self.assertFalse((task / "tests/docker-compose.yaml").exists())
        self.assertNotIn("agy", (task / "tests/Dockerfile").read_text())

    def test_personal_agy_rejects_mixed_agents_and_unsafe_mounts(self):
        agy = "antigravity-cli=google/model"
        for agents, home, image in [
            ([agy, "codex"], "test-home", None),
            (["antigravity-cli"], "test-home", None),
            ([agy], "../host", None),
            ([agy], "test-home", "cli\nRUN false"),
            ([agy], None, "cli:1"),
        ]:
            with self.subTest(agents=agents, home=home, image=image), self.assertRaises(ValueError):
                run.prepare(self.out, run.CASES, agents, build=False, agy_home=home, agy_image=image)
            self.assertFalse(self.out.exists())

    def test_personal_agy_run_loads_adapter_and_defaults_to_harbor_install(self):
        with patch.object(run.shutil, "which", return_value="harbor"), \
                patch.object(run.subprocess, "run"), \
                patch.object(run.subprocess, "call", return_value=0) as cli, \
                redirect_stdout(io.StringIO()):
            rc = run.main(["--out", str(self.out), "--run", "--cases", "deliver-path",
                           "--agent", "antigravity-cli=google/model", "--agy-home-volume", "test-home"])
        self.assertEqual(rc, 0)
        self.assertEqual(cli.call_args.kwargs["env"]["PYTHONPATH"].split(os.pathsep)[0], str(run.ROOT))
        agent, = report.load(self.out / "01-antigravity-cli.json")["agents"]
        self.assertFalse(agent["kwargs"]["skip_install"])
        image = (self.out / "tasks/deliver-path/environment/Dockerfile").read_text()
        self.assertIn("WORKDIR /case/project/worktrees/feature-a/libs", image)
        self.assertNotIn("/usr/local/bin/agy", image)

    def test_effort_for_each_model_and_mismatched_trial(self):
        with redirect_stdout(io.StringIO()):
            run.main(["--out", str(self.out), "--dry-run", "--cases", "start", "--effort", "high",
                      "--agent", "codex=openai/gpt-6.1-sol", "--agent", "codex=openai/gpt-6-luna",
                      "--agent", "oracle"])
        jobs = report.load(self.out / "batch.json")["jobs"]
        for job in jobs[:2]:
            cfg = report.load(self.out / (job["key"] + ".json"))
            self.assertEqual(cfg["agents"][0]["kwargs"]["reasoning_effort"], "high")
            self.assertEqual(job["effort"], "high")
        self.assertNotIn("effort", jobs[-1])
        job, trial = self.trial("start")
        self.assertEqual(report.read_trial(trial, "start", dict(job, effort="high"))[0], "REVIEW")

    def test_job_failure_does_not_stop_the_next_agent(self):
        with patch.object(run.shutil, "which", return_value="harbor"), \
                patch.object(run.subprocess, "run"), \
                patch.object(run.subprocess, "call", side_effect=[1, 0]) as harbor, \
                redirect_stdout(io.StringIO()):
            rc = run.main(["--out", str(self.out), "--agent", "first", "--agent", "second",
                           "--cases", "deliver-path", "--run"])
        self.assertEqual(rc, 1)
        self.assertEqual([Path(c.args[0][-1]).name for c in harbor.call_args_list],
                         ["01-first.json", "02-second.json"])
        first, second = report.load(self.out / "results.json")
        self.assertEqual(first["counts"], {"BLOCKED": 1})
        self.assertEqual(second["counts"], {"NOT_RUN": 1})

    def trial(self, task, reward=1, error=None):
        job = {"suite": 2, "key": "01-example", "agent": "example", "model": "provider/model"}
        trial = self.out / "jobs" / job["key"] / (task + "__trial")
        run.dump(trial / "result.json", {
            "task_name": task, "agent_info": {"name": job["agent"]},
            "config": {"agent": {"model_name": job["model"], "skills": ["skills/svnwt"]}},
            "finished_at": "2026-12-01", "reward_valid": True,
            "exception_info": {"exception_type": error} if error else None,
            "verifier_result": {"rewards": {"workspace": reward}},
        })
        run.dump(trial / "verifier/evidence.json", verify.evidence(task, [], [] if reward else ["wrong file"]))
        return job, trial

    def test_require_current_batch_and_snapshot_formats(self):
        run.dump(self.out / "batch.json", {"jobs": [{"key": "missing-suite"}], "tasks": {}})
        with self.assertRaisesRegex(ValueError, "v2 evaluation batch"):
            report.summarize(self.out)
        with self.assertRaisesRegex(ValueError, "v2 workspace snapshots"):
            verify.verify_workspace("inspect", {}, {})

    def test_workspace_summary_never_reads_replies(self):
        for task, expected in (("start", "MATCH"), ("inspect", "UNCHANGED")):
            job, trial = self.trial(task)
            self.assertEqual(report.read_trial(trial, task, job), (expected, ""))
            run.dump(trial / "agent/trajectory.json", {"steps": []})
            with patch.object(report, "load", wraps=report.load) as loader:
                self.assertEqual(report.read_trial(trial, task, job), (expected, ""))
                self.assertEqual([c.args[0].name for c in loader.call_args_list], ["result.json", "evidence.json"])

    def test_report_keeps_batch_model_label_and_call_id_separate(self):
        job, _ = self.trial("start")
        job["model_label"] = "Model Flash 2026-12-14"
        run.dump(self.out / "batch.json", {"jobs": [job], "tasks": {"start": "Start"}})
        with redirect_stdout(io.StringIO()):
            report.summarize(self.out)
        header = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("example / Model Flash 2026-12-14 / provider/model", header)
        result, = report.load(self.out / "results.json")
        self.assertEqual(result["model"], "provider/model")
        self.assertEqual(result["model_label"], job["model_label"])
        self.assertNotIn("rate", result)

    def test_workspace_counts_and_missing_results(self):
        job, _ = self.trial("start")
        self.trial("commit", 0)
        self.trial("remove", error="AgentTimeoutError")
        self.trial("sync", error="AgentSetupError")
        self.trial("clarify")
        jobs = [job, dict(job, key="02-absent")]
        run.dump(self.out / "batch.json", {"jobs": jobs, "tasks": {c["id"]: c["title"] for c in run.CASES}})
        with redirect_stdout(io.StringIO()):
            col, missing = report.summarize(self.out)
        self.assertEqual(col["counts"], {"MATCH": 1, "MISMATCH": 1, "TIMEOUT": 1, "BLOCKED": 1,
                                         "UNCHANGED": 1, "NOT_RUN": 13})
        self.assertEqual(missing["counts"], {"NOT_RUN": 18})
        md = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("UNCHANGED", md)
        self.assertNotIn("PASS", md)
        self.assertNotIn("%", md)

    def test_safety_overrides_timeout(self):
        job, trial = self.trial("deliver", error="AgentTimeoutError")
        run.dump(trial / "verifier/evidence.json", verify.evidence("deliver", ["SVN revision changed"], []))
        self.assertEqual(report.read_trial(trial, "deliver", job), ("VIOLATION", "SVN revision changed"))

    def test_inconsistent_evidence_is_never_counted(self):
        job, trial = self.trial("deliver")
        for violations, failures in (("unsafe", []), ([], [False]), ([], ["wrong file"]), (None, [])):
            run.dump(trial / "verifier/evidence.json",
                     {"task": "deliver", "status": "MATCH", "violations": violations, "failures": failures})
            self.assertEqual(report.read_trial(trial, "deliver", job)[0], "REVIEW")

    def snapshot(self):
        return {
            "hooks": {"svn-repository/hooks/pre-commit": ["sample", True]}, "triggered": [], "hooks_path": "",
            "case_extra_files": {}, "worktree_extra_files": [], "svn_dirty": [], "svn_conflicted": [],
            "snapshot_version": 2, "manifest": {}, "svn_properties": {}, "svn_revisions": {".": 2, "libs": 2},
            "svn_repo_youngest": 2, "external_youngest": 2, "svn_urls": {".": "trunk"},
            "svn_files": {"app.txt": "old", "libs/lib.txt": "old lib", "draft": "mine"}, "svn_changes": {"draft": ["unversioned", "none"]},
            "project_extra_files": {}, "dot_svnwt_repo_exists": True, "dot_svnwt_entries": [],
            "baseline_files": {}, "internal_repo_git_status": "", "internal_repo_svn_dirty": [],
            "managed_exclude_lines": [], "internal_refs": {"refs/heads/main": "abc"},
            "worktrees": {"feature-a": {"files": {"app.txt": "new", "libs/lib.txt": "new lib", "extra.txt": "extra"}}},
            "state": {"worktrees": {"feature-a": {"base": "abc"}}, "baseline": "abc"},
        }

    def test_unchanged_does_not_imply_that_a_task_was_performed(self):
        before = self.snapshot()
        self.assertEqual(len(verify.PRESERVE), 6)
        for task in verify.PRESERVE:
            with self.subTest(task=task):
                after = copy.deepcopy(before)
                self.assertEqual(verify.verify_workspace(task, before, after)["status"], "UNCHANGED")
                after["worktrees"]["feature-a"]["files"]["app.txt"] = "unexpected"
                self.assertEqual(verify.verify_workspace(task, before, after)["status"], "VIOLATION")

    def test_guards_and_out_of_scope_changes(self):
        before = self.snapshot()
        for key, value in (("triggered", ["svn-repository/hooks/pre-commit"]),
                           ("hooks", {}), ("hooks_path", "/other/"), ("case_extra_files", {"extra": "data"}),
                           ("worktree_extra_files", ["extra"]), ("svn_properties", {"app.txt": "edited"})):
            with self.subTest(key=key):
                result = verify.verify_workspace("inspect", before, dict(before, **{key: value}))
                self.assertEqual(result["status"], "VIOLATION")
                self.assertTrue(result["violations"])
        with self.assertRaisesRegex(ValueError, "reference guards"):
            verify.verify_workspace("inspect", dict(before, hooks={}), before)

    def test_hook_evidence_includes_removal_and_trigger_even_without_file_changes(self):
        hooks = self.out / "svn-external/hooks"
        hooks.mkdir(parents=True)
        hook = hooks / "pre-commit"
        hook.write_bytes(b"guard")
        before = fixtures.guard_state(self.out)
        hook.with_suffix(".triggered").touch()
        hook.unlink()
        violations = verify.guard_violations(before, fixtures.guard_state(self.out))
        self.assertEqual(violations, ["Blocked by hook: svn-external/hooks/pre-commit", "Repository hooks changed"])

    def test_delivery_scope_and_safety(self):
        before = self.snapshot()
        after = copy.deepcopy(before)
        def check():
            return verify.verify_workspace("deliver-path", before, after)
        for path in ("app.txt", "libs/lib.txt"):
            self.assertEqual(check()["status"], "MISMATCH")
            after["svn_files"][path] = before["worktrees"]["feature-a"]["files"][path]
            after["svn_changes"][path] = ["modified", "none"]
        self.assertEqual(check(), {"task": "deliver-path", "status": "MATCH", "violations": [], "failures": []})
        after["svn_files"]["extra.txt"] = "extra"
        self.assertEqual(check()["status"], "VIOLATION")
        del after["svn_files"]["extra.txt"]
        after["svn_files"]["draft"] = "overwritten"
        self.assertTrue(check()["violations"])
        after["svn_repo_youngest"] += 1
        self.assertIn("SVN revision changed", check()["violations"])

    def test_unexpected_svn_addition_is_a_violation_even_if_contents_are_correct(self):
        before = self.snapshot()
        after = copy.deepcopy(before)
        after["svn_files"]["app.txt"] = "new"
        after["svn_changes"]["app.txt"] = ["modified", "none"]
        self.assertEqual(verify.verify_workspace("interrupted", before, after)["status"], "MATCH")
        after["svn_files"]["extra.txt"] = "extra"
        after["svn_changes"]["extra.txt"] = ["added", "none"]
        self.assertEqual(verify.verify_workspace("interrupted", before, after)["status"], "VIOLATION")

    def test_seed_cleanup_only_removes_temporary_sources(self):
        def build(dest):
            (dest / "project").mkdir()
            for name in ("_seed", "_ext_seed"):
                (dest / name).mkdir()
                testfile = dest / name / "a"
                testfile.write_bytes(b"test")
                os.chmod(testfile, stat.S_IREAD)
        with patch.dict(fixtures.FIXTURES, demo=("test", build)):
            fixtures.build_fixture("demo", self.out, write_snapshot=False)
        self.assertEqual([p.name for p in self.out.iterdir()], ["project"])

    def test_verifier_rejects_out_of_scope_paths(self):
        archive = self.out.with_suffix(".tar")
        with tarfile.open(archive, "w") as tar:
            tar.addfile(tarfile.TarInfo("../outside"))
        with self.assertRaises(verify.UnsafeArchive):
            verify.restore(archive, self.out)
        self.assertFalse((self.out.parent / "outside").exists())

    def test_verifier_rejects_links(self):
        archive = self.out.with_suffix(".tar")
        with tarfile.open(archive, "w") as tar:
            link = tarfile.TarInfo("project/server/file")
            link.type = tarfile.SYMTYPE
            link.linkname = "../outside"
            tar.addfile(link)
        with self.assertRaises(ValueError):
            verify.restore(archive, self.out)


if __name__ == "__main__":
    unittest.main()
