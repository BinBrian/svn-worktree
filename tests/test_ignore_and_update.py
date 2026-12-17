import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.cli import _quote_cli_arg

from svnwt.files import (
    assert_no_nested_vcs,
    configure_git,
    render_git_exclude_content,
    validate_local_ignore_pattern,
)
from svnwt.process import Error, git, run, svn

try:
    from tests.support import SvnwtTestCase
except ImportError:
    from support import SvnwtTestCase


class IgnorePatternUnitTests(unittest.TestCase):
    def test_local_ignore_validation_and_exclude_rendering(self):
        self.assertEqual(validate_local_ignore_pattern("__pycache__/"), "__pycache__/")
        self.assertEqual(validate_local_ignore_pattern("!keep.log"), "!keep.log")
        for bad in (
            "", "   ", "a\nb", "a\rb", "a\x00b", "a\tb", "a\x01b", "a\x0bb", "a\x0cb", "a\x1bb", "a\x1fb", "a\x7fb",
            "#comment", "!.svn", "!.svn/", "!**/.svn/", "!*", "!**/*",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(Error):
                    validate_local_ignore_pattern(bad)
        rendered = render_git_exclude_content(["__pycache__/", "*.pyc"]).decode("utf-8")
        self.assertIn("# [local]\n__pycache__/\n*.pyc", rendered)
        self.assertNotIn("# [svn]", rendered)
        # .svn/ must appear at the very end so no earlier local rule can override it.
        self.assertTrue(rendered.rstrip().endswith(".svn/"))


class IgnoreAndUpdateIntegrationTests(SvnwtTestCase):
    def test_cli_ignore_management_update_and_safe_remove(self):
        wt_a = self.initialize()
        self.project.create("b")
        wt_b = self.project.workspace("b")

        # Add explicit local ignore patterns via CLI -> shared immediately across all worktrees.
        add_res = json.loads(
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "ignore", "add", "__pycache__/", "*.pyc"])
        )
        self.assertEqual(add_res["added"], ["__pycache__/", "*.pyc"])
        # Idempotent add returns empty added list.
        add_dup = json.loads(
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "ignore", "add", "__pycache__/"])
        )
        self.assertEqual(add_dup["added"], [])
        listed = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "ignore", "list"]))
        self.assertEqual(listed, {"core": [".svn/"], "local": ["__pycache__/", "*.pyc"]})

        # Ignored cache files in worktrees do NOT block svnwt update!
        (wt_a / "__pycache__").mkdir()
        (wt_a / "__pycache__" / "mod.pyc").write_bytes(b"cache")
        (wt_b / "temp.pyc").write_bytes(b"cache b")
        (self.seed / "app.txt").write_bytes(b"upstream edit\n")
        svn(self.seed, "commit", "-m", "upstream edit")
        self.project.sync()
        self.project.update("a")
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"upstream edit\n")
        self.assertTrue((wt_a / "__pycache__" / "mod.pyc").is_file())

        # Ignore controls visibility only: remove still refuses when ignored files exist.
        with self.assertRaisesRegex(Error, "ignored"):
            self.project.remove("a")
        shutil.rmtree(wt_a / "__pycache__")
        self.project.remove("a")
        self.assertFalse(wt_a.exists())
        git(self.project.repo, "rev-parse", "--verify", "svnwt/a")

        # Removing local ignore pattern makes temp.pyc visible as untracked again in wt_b.
        rm_ign = json.loads(
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "ignore", "remove", "*.pyc"])
        )
        self.assertEqual(rm_ign["removed"], ["*.pyc"])
        self.assertIn(b"?? temp.pyc", git(wt_b, "status", "--porcelain"))

        # ignore_remove validates patterns consistently with ignore_add.
        for bad in ("", "   ", "!.svn", "#comment"):
            with self.subTest(bad=bad), self.assertRaises(Error):
                self.project.ignore_remove([bad])

    def test_remove_refuses_nested_git_and_svn_repos_anywhere_in_worktree(self):
        # P1-1 regression: a nested `.git` repo inside an already-tracked directory (`libs/.git/`)
        # is invisible to outer `git status --ignored`, yet `remove` MUST refuse before deleting history!
        wt = self.initialize()
        nested_git_parent = wt / "libs"
        git(nested_git_parent, "init", "--initial-branch=main")
        (nested_git_parent / "lib.txt").write_bytes(b"lib v1\n")
        git(nested_git_parent, "add", "lib.txt")
        git(nested_git_parent, "commit", "-m", "precious nested repo history")
        # Outer Git reports the worktree as completely clean (even with --ignored!).
        self.assertEqual(git(wt, "status", "--porcelain", "--untracked-files=all", "--ignored"), b"")

        with self.assertRaisesRegex(Error, r"nested version-control metadata \(libs/\.git\)"):
            self.project.remove("a")
        self.assertTrue((nested_git_parent / ".git").is_dir())
        self.assertIn(b"precious nested repo history", git(nested_git_parent, "log", "-1", "--oneline"))

        # Also verify nested `.svn` metadata inside a tracked subdir is refused.
        for walk_root, _walk_dirs, walk_files in os.walk(nested_git_parent / ".git"):
            for fname in walk_files:
                os.chmod(os.path.join(walk_root, fname), stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(nested_git_parent / ".git")
        (nested_git_parent / ".svn").mkdir()
        with self.assertRaisesRegex(Error, r"nested version-control metadata \(libs/\.svn\)"):
            assert_no_nested_vcs(wt)
        shutil.rmtree(nested_git_parent / ".svn")
        self.project.remove("a")
        self.assertFalse(wt.exists())

    def test_update_continue_and_abort_handle_concurrent_sync_and_refuse_user_merges(self):
        wt = self.initialize()
        b1 = self.project.state()["baseline"]
        (wt / "app.txt").write_bytes(b"local a\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "local edit")
        local_head = git(wt, "rev-parse", "HEAD").decode().strip()

        # Advance remote to B2 (conflicting with wt).
        (self.seed / "app.txt").write_bytes(b"remote b2\nsecond\nthird\n")
        svn(self.seed, "commit", "-m", "b2")
        b2 = self.project.sync()

        # P1-1: CLI invoked with -C includes quoted -C in conflict recovery hints;
        # P2-1: neither state.json nor MERGE_MSG is mutated with pending_update / # svnwt-update tokens.
        proc_conflict = subprocess.run(
            [sys.executable, "-m", "svnwt", "-C", str(self.project_root), "update", "a"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(proc_conflict.returncode, 1)
        conflict_err = proc_conflict.stderr.decode("utf-8", "replace")
        expected_c = _quote_cli_arg(str(self.project_root))
        self.assertIn(f"svnwt -C {expected_c} update a --continue", conflict_err)
        self.assertIn(f"svnwt -C {expected_c} update a --abort", conflict_err)
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], b1)
        self.assertNotIn("pending_update", self.project.state()["worktrees"]["a"])
        merge_msg = self.project._git_path(wt, "MERGE_MSG").read_text(encoding="utf-8")
        self.assertNotIn("# svnwt-update:", merge_msg)

        with self.assertRaisesRegex(Error, "Unresolved merge conflicts"):
            self.project.update_continue("a")

        abort_res = json.loads(
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "update", "a", "--abort"])
        )
        self.assertEqual(abort_res["action"], "abort")
        self.assertEqual(abort_res["base"], b1)
        self.assertEqual(git(wt, "rev-parse", "HEAD").decode().strip(), local_head)
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], b1)

        # Re-trigger conflict on B1 -> B2, then concurrently advance baseline to B3 via sync.
        with self.assertRaisesRegex(Error, "--continue"):
            self.project.update("a")
        (self.seed / "later_b3.txt").write_bytes(b"only in b3\n")
        svn(self.seed, "add", "later_b3.txt")
        svn(self.seed, "commit", "-m", "b3")
        b3 = self.project.sync()
        self.assertNotEqual(b3, b2)

        # --continue advances base to B2 (actual merged baseline), NOT B3.
        (wt / "app.txt").write_bytes(b"resolved b2\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        cont_res = json.loads(
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "update", "a", "--continue"])
        )
        self.assertEqual(cont_res["action"], "continue")
        self.assertEqual(cont_res["base"], b2)
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], b2)
        self.assertFalse((wt / "later_b3.txt").exists())
        commit_msg = git(wt, "log", "-1", "--format=%B").decode("utf-8")
        self.assertNotIn("# svnwt-update:", commit_msg)
        self.assertNotIn("# Conflicts:", commit_msg)

        # Recovery when user finishes or aborts an svnwt-initiated update via native git directly:
        # native `git commit --no-edit` leaves zero `# svnwt-update:` marker in history, and
        # --continue / --abort refuse cleanly once MERGE_HEAD is gone.
        (self.seed / "app.txt").write_bytes(b"remote b4\nsecond\nthird\n")
        svn(self.seed, "commit", "-m", "b4")
        b4 = self.project.sync()
        with self.assertRaisesRegex(Error, "--continue"):
            self.project.update("a")
        git(wt, "merge", "--abort")
        with self.assertRaisesRegex(Error, "No in-progress baseline update"):
            self.project.update_continue("a")
        with self.assertRaisesRegex(Error, "No in-progress baseline update"):
            self.project.update_abort("a")

        with self.assertRaisesRegex(Error, "--continue"):
            self.project.update("a")
        (wt / "app.txt").write_bytes(b"resolved b4\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "--no-edit")
        # P2-1: native `git commit --no-edit` never has an `# svnwt-update:` token leaked into commit history!
        native_commit_msg = git(wt, "log", "-1", "--format=%B").decode("utf-8")
        self.assertNotIn("# svnwt-update:", native_commit_msg)
        state_before_refusal = self.project.state_file.read_bytes()
        with self.assertRaisesRegex(Error, "No in-progress baseline update"):
            self.project.update_continue("a")
        with self.assertRaisesRegex(Error, "No in-progress baseline update"):
            self.project.update_abort("a")
        self.assertEqual(self.project.state_file.read_bytes(), state_before_refusal)
        self.assertEqual(self.project.effective_base("a"), b4)
        # Subsequent normal svnwt update advances base cleanly.
        self.project.update("a")
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], b4)

        # User-initiated Git merge of a non-baseline branch MUST NOT be hijacked.
        git(wt, "checkout", "-b", "user-side")
        (wt / "app.txt").write_bytes(b"user side\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "user side")
        git(wt, "checkout", "svnwt/a")
        (wt / "app.txt").write_bytes(b"main side\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "main side")
        git(wt, "merge", "user-side", ok=(0, 1))
        with self.assertRaisesRegex(Error, "not an svnwt baseline update"):
            self.project.update_continue("a")
        with self.assertRaisesRegex(Error, "not an svnwt baseline update"):
            self.project.update_abort("a")
        self.assertTrue(self.project._git_path(wt, "MERGE_HEAD").exists())
        git(wt, "merge", "--abort")

        with self.assertRaisesRegex(Error, "--sync cannot be combined"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "update", "a", "--sync", "--continue"])
        with self.assertRaisesRegex(Error, "--sync cannot be combined"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "update", "a", "--sync", "--abort"])

    def test_exclude_rollback_link_guard_locked_remove_and_sync_recovery(self):
        wt_a = self.initialize()
        self.project.ignore_add(["*.local"])
        # Fault injection during exclude rendering rolls back state.json atomically.
        with mock_patch.object(self.project, "_render_excludes", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.project.ignore_remove(["*.local"])
        self.assertEqual(self.project.ignore_list()["local"], ["*.local"])

        # Manual desync between state.json and .git/info/exclude is caught by doctor and healed by sync.
        exclude_file = self.project.repo / ".git" / "info" / "exclude"
        exclude_file.write_text("# stale\n.svn/\n", encoding="utf-8")
        with self.assertRaisesRegex(Error, "out of sync"):
            self.project.doctor(full=False)
        self.project.sync()
        self.assertTrue(self.project.doctor(full=False)["ok"])

        # Locked worktree is refused by remove.
        git(self.project.repo, "worktree", "lock", str(wt_a))
        try:
            with self.assertRaisesRegex(Error, "locked"):
                self.project.remove("a")
        finally:
            git(self.project.repo, "worktree", "unlock", str(wt_a))

        # Symlinked managed exclude/attributes path is rejected by both project and configure_git before writing.
        info_dir = self.project.repo / ".git" / "info"
        with mock_patch("svnwt.project.is_link", side_effect=lambda p: p == self.project.meta):
            with self.assertRaisesRegex(Error, "Links are unsupported in managed Git exclude path"):
                self.project.ignore_add(["*.cache"])
            with self.assertRaisesRegex(Error, "Links are unsupported in managed Git exclude path"):
                self.project.sync()
        with mock_patch("svnwt.files.is_link", side_effect=lambda p: p == info_dir):
            with self.assertRaisesRegex(Error, "Links are unsupported in managed Git exclude path"):
                self.project.ignore_add(["*.cache"])
            with self.assertRaisesRegex(Error, "Links are unsupported in managed Git exclude path"):
                self.project.sync()
        with mock_patch("svnwt.files.is_link", side_effect=lambda p: p == exclude_file):
            with self.assertRaisesRegex(Error, "Links are unsupported in managed Git exclude path"):
                configure_git(self.project.repo)

        # ignore_add / ignore_remove on an uninitialized state file raise Error (never raw FileNotFoundError).
        saved_state = self.project.state_file.read_bytes()
        self.project.state_file.unlink()
        try:
            with self.assertRaisesRegex(Error, "not initialized"):
                self.project.ignore_add(["*.tmp"])
            with self.assertRaisesRegex(Error, "not initialized"):
                self.project.ignore_remove(["*.tmp"])
        finally:
            self.project.state_file.write_bytes(saved_state)

        # Transient PermissionError during sync's _render_excludes does not split HEAD from state.json,
        # and re-running sync heals `.git/info/exclude`.
        (self.seed / "app.txt").write_bytes(b"b2 upstream\n")
        svn(self.seed, "commit", "-m", "b2 upstream")
        with mock_patch.object(self.project, "_render_excludes", side_effect=PermissionError("locked exclude")):
            with self.assertRaises(PermissionError):
                self.project.sync()
        head_after = git(self.project.repo, "rev-parse", "HEAD").decode().strip()
        self.assertEqual(self.project.state()["baseline"], head_after)
        self.assertEqual(self.project.sync(), head_after)
        self.assertTrue(self.project.doctor(full=False)["ok"])


if __name__ == "__main__":
    unittest.main()
