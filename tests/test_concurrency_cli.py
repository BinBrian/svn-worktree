from contextlib import redirect_stderr
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.patch import apply, extract
from svnwt.process import Error, git, run, svn
from svnwt.project import atomic_write_bytes

try:
    from tests.support import SvnwtTestCase
except ImportError:
    from support import SvnwtTestCase


class ConcurrencyAndCliTests(SvnwtTestCase):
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
        wt = self.project.workspace("feat")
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
        doc = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "doctor"]))
        self.assertTrue(doc["ok"])

    def test_os_lock_auto_releases_after_hard_kill_and_readonly_does_not_block(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"parallel edit\n")
        holder_script = """
import sys, time
from svnwt.project import Project
project = Project.open(sys.argv[1])
with project.lock():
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
        self.project.initialize()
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
        state = self.project.state()
        self.assertEqual(set(state["worktrees"]), set(names))

    def test_svn_merge_refuses_mixing_uncommitted_changes_and_batches_svn_calls(self):
        wt_a = self.initialize()
        self.project.create("b")
        wt_b = self.project.workspace("b")
        # Agent A adds two files in a new subdir and deletes remove.txt.
        (wt_a / "batch").mkdir()
        (wt_a / "batch" / "one.txt").write_bytes(b"one\n")
        (wt_a / "batch" / "two.txt").write_bytes(b"two\n")
        (wt_a / "remove.txt").unlink()
        git(wt_a, "add", "--all")
        # Agent B edits a completely disjoint file.
        (wt_b / "app.txt").write_bytes(b"from agent b\n")
        # Unrelated untracked file in svn working copy must not block Agent A's merge.
        svn_dir = self.project.config.svn_path
        (svn_dir / "scratch.log").write_bytes(b"local log\n")
        with mock_patch("svnwt.patch.svn", wraps=svn) as calls:
            apply(self.project, "svn", extract(self.project, "a"))
        add_calls = [c for c in calls.call_args_list if "add" in c.args]
        del_calls = [c for c in calls.call_args_list if "delete" in c.args]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(len(del_calls), 1)
        # Agent B must be refused while svn working copy has uncommitted SVN changes from Agent A.
        with self.assertRaisesRegex(Error, "already has uncommitted changes"):
            apply(self.project, "svn", extract(self.project, "b"))
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nsecond\nthird\n")

    def test_chained_concurrent_merge_serializes_shared_workspace_and_allows_disjoint(self):
        wt_a = self.initialize()
        self.project.create("b")
        self.project.create("c")
        wt_b = self.project.workspace("b")
        (wt_a / "app.txt").write_bytes(b"from a\n")
        (wt_b / "remove.txt").write_bytes(b"from b\n")
        holder_script = """
import sys, time
from svnwt.project import Project
project = Project.open(sys.argv[1])
with project.workspace_lock("a"):
    print("LOCKED", flush=True)
    time.sleep(30)
"""
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(self.project_root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            # Disjoint merge (b -> c) must NOT be blocked by lock on a.
            res = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "b", "c"]))
            self.assertEqual(res["files"], ["remove.txt"])
            # Chained merge reading from a (a -> b) MUST wait on a's lock instead of reading partial writes.
            old_timeout = os.environ.get("SVNWT_LOCK_TIMEOUT")
            os.environ["SVNWT_LOCK_TIMEOUT"] = "0.2"
            try:
                with self.assertRaisesRegex(Error, "Timed out waiting for workspace 'a' lock"):
                    run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "a", "b"])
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
        res_ab = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "merge", "a", "b"]))
        self.assertEqual(res_ab["files"], ["app.txt"])

    def test_atomic_write_long_filename_and_batch_delete_interruption_reporting(self):
        # Filename near the OS path/component limit must succeed via short temp prefix.
        name_len = min(240, max(40, 250 - len(str(self.root)) - 5)) if os.name == "nt" else 240
        long_target = self.root / ("x" * name_len + ".txt")
        atomic_write_bytes(long_target, b"long filename ok\n")
        self.assertEqual(long_target.read_bytes(), b"long filename ok\n")
        # Multi-batch svn delete failing on batch 1 must NOT report unattempted batch 2 paths.
        (self.seed / "del1.txt").write_bytes(b"1\n")
        (self.seed / "del2.txt").write_bytes(b"2\n")
        svn(self.seed, "add", "del1.txt", "del2.txt")
        svn(self.seed, "commit", "-m", "two files to delete")
        wt = self.initialize()
        (wt / "del1.txt").unlink()
        (wt / "del2.txt").unlink()
        data = extract(self.project, "a")
        real_chunk = __import__("svnwt.patch", fromlist=["_chunk_entries"])._chunk_entries
        buf = io.StringIO()
        with mock_patch("svnwt.patch._chunk_entries", side_effect=lambda entries: real_chunk(entries, max_items=1)), \
                mock_patch("svnwt.patch.svn", side_effect=Error("injected batch 1 failure")), \
                redirect_stderr(buf):
            with self.assertRaisesRegex(Error, "injected batch 1 failure"):
                apply(self.project, "svn", data)
        err_text = buf.getvalue()
        self.assertIn("del1.txt", err_text)
        self.assertNotIn("del2.txt", err_text)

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
