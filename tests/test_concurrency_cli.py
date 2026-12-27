from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.cli import main
from svnwt.worktree import create, effective_base, remove
from svnwt.locks import workspace_lock
from svnwt.maintenance import initialize
from svnwt.state import read_state, read_state_file
from svnwt.patch import extract
from svnwt.exchange import merge
from svnwt.process import CommandResult, Error, git, run, svn, svn_capture
from svnwt.files import atomic_write_bytes

try:
    from tests.support import SvnwtTestCase
except ImportError:
    from support import SvnwtTestCase


class ConcurrencyAndCliTests(SvnwtTestCase):
    def test_readonly_commands_read_state_file_once(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"single-read edit\n")
        for argv, expected_reads in (
            (["status"], 1),
            (["ignore", "list"], 1),
            (["diff", "a"], 1),
            (["merge", "a", "svn", "--dry-run"], 1),
            (["merge", "a", "svn"], 2),
        ):
            with self.subTest(argv=argv):
                calls = []

                def count_read(*args, **kwargs):
                    calls.append(1)
                    return read_state_file(*args, **kwargs)

                out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
                err = io.StringIO()
                with mock_patch("svnwt.state.read_state_file", side_effect=count_read), \
                        redirect_stdout(out), redirect_stderr(err):
                    code = main(["-C", str(self.project_root), *argv])
                self.assertEqual(code, 0, err.getvalue())
                self.assertEqual(len(calls), expected_reads)

    def test_diff_handles_removal_between_lookup_and_comparison(self):
        wt = self.initialize()
        state_file = self.project.state_file
        after_remove = {}

        def remove_before_base(project, name, *args, **kwargs):
            remove(project, name)
            after_remove["state"] = state_file.read_bytes()
            return effective_base(project, name, *args, **kwargs)

        with mock_patch("svnwt.patch.effective_base", side_effect=remove_before_base) as compare:
            for _ in range(2):
                out, err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8"), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = main(["-C", str(self.project_root), "diff", "a"])
                self.assertEqual(code, 1)
                self.assertFalse(out.buffer.getvalue())
                self.assertIn("workspace", err.getvalue().lower())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertFalse(wt.exists())
                self.assertEqual(state_file.read_bytes(), after_remove["state"])
            compare.assert_called_once()

    def test_merge_loads_registration_only_after_both_locks(self):
        wt = self.initialize()
        held = []
        reads = []

        @contextmanager
        def wait_for_lock(project, name):
            if name == "a":
                remove(project, name)
            with workspace_lock(project, name):
                held.append(name)
                try:
                    yield
                finally:
                    held.pop()

        def observe_read(project):
            reads.append(tuple(held))
            return read_state(project)

        with mock_patch("svnwt.exchange.workspace_lock", wait_for_lock), \
                mock_patch("svnwt.exchange.read_state", observe_read):
            with self.assertRaisesRegex(Error, "Unknown workspace"):
                merge(self.project, "svn", "a")
        self.assertEqual(reads, [("a", "svn")])
        self.assertFalse(wt.exists())
        self.assertFalse(held)

    def test_sync_then_failed_creation_preserves_new_snapshot(self):
        self.initialize()
        old = read_state(self.project)
        git(self.project.repo, "branch", "svnwt/b")
        (self.seed / "app.txt").write_bytes(b"fresh snapshot\n")
        svn(self.seed, "commit", "app.txt", "-m", "advance")
        with self.assertRaises(Error):
            create(self.project, "b", sync=True)
        current = read_state(self.project)
        self.assertNotEqual(current.baseline, old.baseline)
        self.assertEqual(current.baseline, git(self.project.repo, "rev-parse", "HEAD").decode().strip())
        self.assertEqual(current.worktrees, old.worktrees)
        self.assertFalse((self.project.config.worktrees / "b").exists())

    def test_cli_end_to_end_and_uninitialized_does_not_create_meta(self):
        # Running status or invalid init before checkout must fail without leaving .svnwt/ behind.
        with self.assertRaises(Error):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "status"])
        with self.assertRaisesRegex(Error, "SVN working copy path is required"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init"])
        with self.assertRaisesRegex(Error, "Not an existing SVN working copy root"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "checkout"])
        self.assertFalse((self.project_root / ".svnwt").exists())

        self.checkout_svn()
        init_out = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "checkout"]))
        self.assertIn("baseline", init_out)
        self.assertEqual(init_out["svn"], {"path": "checkout", "url": self.url, "repository_uuid": self.repo_uuid})
        self.assertEqual(init_out["worktrees_dir"], "worktrees")
        # Idempotent re-init without args and with matching args succeeds; conflicting args fail.
        reinit_out = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init"]))
        self.assertEqual(reinit_out, init_out)
        reinit_same = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "checkout"]))
        self.assertEqual(reinit_same, init_out)
        with self.assertRaisesRegex(Error, "already initialized"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "other"])
        with self.assertRaisesRegex(Error, "already initialized"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "checkout", "--worktrees", "other"])

        run([sys.executable, "-m", "svnwt", "-C", self.project_root, "create", "feat"])
        status = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "status"]))
        self.assertEqual(status["baseline"], init_out["baseline"])
        self.assertIn("feat", status["worktrees"])
        wt = read_state(self.project).workspace("feat")
        (wt / "app.txt").write_bytes(b"cli edit\n")
        diff_out = run([sys.executable, "-m", "svnwt", "-C", self.project_root, "diff", "feat"])
        self.assertIn(b"+cli edit", diff_out)
        dry = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "feat", "svn", "--dry-run"]))
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["files"], ["app.txt"])
        self.assertEqual((self.project.config.svn_path / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        merged = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "feat", "svn"]))
        self.assertFalse(merged["dry_run"])
        self.assertEqual((self.project.config.svn_path / "app.txt").read_bytes(), b"cli edit\n")
        # Diverged base must report a clear message mentioning --base, not "git -c failed:".
        git(wt, "checkout", "--orphan", "unrelated")
        git(wt, "rm", "-rf", ".")
        git(wt, "commit", "--allow-empty", "-m", "orphan")
        with self.assertRaisesRegex(Error, "--base"):
            extract(self.project, "feat")
        for source, target in (("feat", "svn"), ("svn", "feat")):
            with self.assertRaisesRegex(Error, "history diverged") as raised:
                merge(self.project, source, target, dry_run=True)
            self.assertNotIn("--base", str(raised.exception))
        doc = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "doctor"]))
        self.assertTrue(doc["ok"])

    def test_os_lock_auto_releases_after_hard_kill_and_readonly_does_not_block(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"parallel edit\n")
        holder_script = """
import sys, time
from svnwt.state import open_project
from svnwt.locks import project_lock
project, _ = open_project(sys.argv[1])
with project_lock(project):
    print("LOCKED", flush=True)
    time.sleep(30)
"""
        env = os.environ.copy()
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(self.project_root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            # Read-only commands and merges targeting a different lock must NOT block on project.lock.
            status = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "status"]))
            self.assertIn("a", status["worktrees"])
            diff_out = run([sys.executable, "-m", "svnwt", "-C", self.project_root, "diff", "a"])
            self.assertIn(b"+parallel edit", diff_out)
            dry = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "a", "svn", "--dry-run"]))
            self.assertEqual(dry["files"], ["app.txt"])
            merged = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "a", "svn"]))
            self.assertEqual(merged["files"], ["app.txt"])
            # A competing project-lock writer times out cleanly without telling users to delete lock files.
            old_timeout = os.environ.get("SVNWT_LOCK_TIMEOUT")
            os.environ["SVNWT_LOCK_TIMEOUT"] = "0.2"
            try:
                with self.assertRaises(Error) as ctx:
                    run([sys.executable, "-m", "svnwt", "-C", self.project_root, "create", "b"])
                self.assertIn("Timed out waiting for project lock", str(ctx.exception))
                self.assertNotIn("removing", str(ctx.exception).lower())
            finally:
                if old_timeout is None:
                    os.environ.pop("SVNWT_LOCK_TIMEOUT", None)
                else:
                    os.environ["SVNWT_LOCK_TIMEOUT"] = old_timeout
        finally:
            # Force-kill the holder without running Python finally blocks.
            holder.kill()
            holder.wait()
            if holder.stdout:
                holder.stdout.close()
            if holder.stderr:
                holder.stderr.close()
        # OS kernel must immediately release the lock after hard kill; no manual lock cleanup needed.
        created = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "create", "b"]))
        self.assertEqual(created["workspace"], "b")

    def test_concurrent_init_reuses_only_the_winning_configuration(self):
        self.checkout_svn()
        args = [sys.executable, "-m", "svnwt", "-C", str(self.project_root), "init", "checkout"]
        procs = [
            (folder, subprocess.Popen(args + ["--worktrees", folder], stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            for folder in ("one", "two", "one", "two")
        ]
        results = [(folder, proc, proc.communicate(timeout=60)) for folder, proc in procs]
        state = json.loads(self.project.state_file.read_text(encoding="utf-8"))
        self.assertIn(state["worktrees_dir"], {"one", "two"})
        for folder, proc, (out, err) in results:
            if folder == state["worktrees_dir"]:
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(json.loads(out)["baseline"], state["baseline"])
            else:
                self.assertNotEqual(proc.returncode, 0)
                self.assertRegex(err, b"already initialized|configuration differs")

    def test_concurrent_cli_creates_serialize_cleanly_without_lost_updates(self):
        self.checkout_svn()
        initialize(self.project)
        names = ("agent-1", "agent-2", "agent-3")
        procs = [
            subprocess.Popen(
                [sys.executable, "-m", "svnwt", "-C", str(self.project_root), "create", name],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for name in names
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, f"Concurrent create failed: {err}")
            self.assertIn("workspace", out)
        state = read_state(self.project)
        self.assertEqual(set(state.worktrees), set(names))

    def test_svn_merge_allows_stacking_disjoint_uncommitted_changes(self):
        wt_a = self.initialize()
        create(self.project, "b")
        wt_b = read_state(self.project).workspace("b")
        # Agent A adds two files in a new subdir and deletes remove.txt.
        (wt_a / "batch").mkdir()
        (wt_a / "batch" / "one.txt").write_bytes(b"one\n")
        (wt_a / "batch" / "two.txt").write_bytes(b"two\n")
        (wt_a / "remove.txt").unlink()
        git(wt_a, "add", "--all")
        # Agent B edits a completely disjoint file.
        (wt_b / "app.txt").write_bytes(b"from agent b\n")
        # Unrelated untracked file in svn working copy must survive both merges.
        svn_dir = self.project.config.svn_path
        (svn_dir / "scratch.log").write_bytes(b"local log\n")
        res_a = merge(self.project, "a", "svn")
        self.assertEqual(res_a["status"], "applied")
        # Agent B cleanly stacks disjoint changes onto the dirty SVN working copy via Foreign-Repository svn merge.
        res_b = merge(self.project, "b", "svn")
        self.assertEqual(res_b["status"], "applied")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"from agent b\n")
        self.assertEqual((svn_dir / "batch" / "one.txt").read_bytes(), b"one\n")
        self.assertEqual((svn_dir / "scratch.log").read_bytes(), b"local log\n")

    def test_chained_concurrent_merge_serializes_shared_workspace_and_allows_disjoint(self):
        wt_a = self.initialize()
        create(self.project, "b")
        wt_b = read_state(self.project).workspace("b")
        (wt_a / "app.txt").write_bytes(b"from a\n")
        (wt_b / "remove.txt").write_bytes(b"from b\n")
        holder_script = """
import sys, time
from svnwt.state import open_project
from svnwt.locks import workspace_lock
project, _ = open_project(sys.argv[1])
with workspace_lock(project, "a"):
    print("LOCKED", flush=True)
    time.sleep(30)
"""
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(self.project_root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            # Disjoint merge (b -> svn) must NOT be blocked by lock on a.
            res = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "b", "svn"]))
            self.assertEqual(res["files"], ["remove.txt"])
            # Merge reading from a (a -> svn) MUST wait on a's lock instead of reading partial writes.
            old_timeout = os.environ.get("SVNWT_LOCK_TIMEOUT")
            os.environ["SVNWT_LOCK_TIMEOUT"] = "0.2"
            try:
                with self.assertRaisesRegex(Error, "Timed out waiting for workspace 'a' lock"):
                    run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "a", "svn"])
            finally:
                if old_timeout is None:
                    os.environ.pop("SVNWT_LOCK_TIMEOUT", None)
                else:
                    os.environ["SVNWT_LOCK_TIMEOUT"] = old_timeout
        finally:
            holder.kill()
            holder.wait()
            if holder.stdout:
                holder.stdout.close()
            if holder.stderr:
                holder.stderr.close()
        res_asvn = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "a", "svn"]))
        self.assertEqual(res_asvn["files"], ["app.txt"])

    def test_atomic_write_long_filename_and_multi_wc_partial_failure_reporting(self):
        # Filename near the OS path/component limit must succeed via short temp prefix.
        name_len = min(240, max(40, 250 - len(str(self.root)) - 5)) if os.name == "nt" else 240
        long_target = self.root / ("x" * name_len + ".txt")
        atomic_write_bytes(long_target, b"long filename ok\n")
        self.assertEqual(long_target.read_bytes(), b"long filename ok\n")
        # Multi-WC merge failing on group 2 (fixed) must report group 1 applied, group 2 incomplete, group 3 not_run!
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"main edit\n")
        (wt / "fixed" / "lib.txt").write_bytes(b"fixed edit\n")
        (wt / "libs" / "lib.txt").write_bytes(b"libs edit\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "three wcs")
        fixed_wc = (self.project.config.svn_path / "fixed").resolve()
        def fail_on_fixed(cwd, *args, **kwargs):
            if cwd.resolve() == fixed_wc and args and args[0] == "merge" and "--dry-run" not in args:
                return CommandResult(1, b"", b"svn: injected external merge failure\n")
            return svn_capture(cwd, *args, **kwargs)
        with mock_patch("svnwt.svn_merge.svn_capture", side_effect=fail_on_fixed):
            res = merge(self.project, "a", "svn")
        self.assertEqual(res["status"], "incomplete")
        by_group = {g["path"]: g["status"] for g in res["groups"]}
        self.assertEqual(by_group, {".": "applied", "fixed": "incomplete", "libs": "not_run"})
        # libs was never touched because loop stopped on failure in fixed.
        self.assertEqual((self.project.config.svn_path / "libs" / "lib.txt").read_bytes(), b"lib v1\n")

    def test_cli_discovers_config_from_nested_worktree_and_svn_subdirs_and_supports_update_sync(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (wt / "app.txt").write_bytes(b"nested cli edit\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "edit in wt")

        # Running without -C inside a deep worktree subdir discovers parent .svnwt/.
        deep_dir = wt / "libs" / "deep" / "nested"
        deep_dir.mkdir(parents=True)
        status = json.loads(run([sys.executable, "-m", "svnwt", "status"], cwd=deep_dir))
        self.assertIn("a", status["worktrees"])

        # Explicit missing or uninitialized -C inside a valid project must fail without falling back to discovery.
        with self.assertRaisesRegex(Error, "Project directory does not exist"):
            run([sys.executable, "-m", "svnwt", "-C", "missing-dir", "status"], cwd=deep_dir)
        with self.assertRaisesRegex(Error, "Project is not initialized"):
            run([sys.executable, "-m", "svnwt", "-C", deep_dir, "status"], cwd=deep_dir)
        self.assertFalse((deep_dir / ".svnwt").exists())

        # Running init inside a subdirectory of an existing project must be refused.
        with self.assertRaisesRegex(Error, "Already inside svnwt project"):
            run([sys.executable, "-m", "svnwt", "init"], cwd=deep_dir)
        with self.assertRaisesRegex(Error, "Already inside svnwt project"):
            run([sys.executable, "-m", "svnwt", "init"], cwd=svn_dir)

        # Running without -C inside the native SVN working copy also discovers .svnwt/.
        diff_out = run([sys.executable, "-m", "svnwt", "diff", "a"], cwd=svn_dir)
        self.assertIn(b"+nested cli edit", diff_out)

        # `svnwt update a --sync` from inside the worktree syncs remote SVN and updates `a` in one step.
        (self.seed / "from_sync.txt").write_bytes(b"pulled via cli --sync\n")
        svn(self.seed, "add", "from_sync.txt")
        svn(self.seed, "commit", "-m", "remote for cli update --sync")
        updated = json.loads(run([sys.executable, "-m", "svnwt", "update", "a", "--sync"], cwd=wt))
        self.assertEqual(updated, {"workspace": "a", "operation": "update"})
        self.assertEqual((wt / "from_sync.txt").read_bytes(), b"pulled via cli --sync\n")

        # Custom --worktrees and project-internal absolute svn path normalize cleanly during CLI init.
        custom_root = self.root / "custom-project"
        custom_root.mkdir()
        custom_svn = custom_root / "my-svn"
        svn(self.root, "checkout", self.url, str(custom_svn))
        custom_init = json.loads(
            run(
                [sys.executable, "-m", "svnwt", "init", str(custom_svn), "--worktrees", str(custom_root / "wts")],
                cwd=custom_root,
            )
        )
        self.assertEqual(custom_init["svn"]["path"], "my-svn")
        self.assertEqual(custom_init["worktrees_dir"], "wts")
        run([sys.executable, "-m", "svnwt", "create", "feat"], cwd=custom_root)
        self.assertTrue((custom_root / "wts" / "feat" / "app.txt").is_file())

        # Outside any project directory, discovery reports a clear error.
        isolated = self.root / "no-project-here"
        isolated.mkdir()
        with self.assertRaisesRegex(Error, r"\.svnwt not found"):
            run([sys.executable, "-m", "svnwt", "status"], cwd=isolated)


if __name__ == "__main__":
    unittest.main()
