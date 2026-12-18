import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.patch import extract, merge
from svnwt.process import Error, git, run, svn

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot


class WorktreeLifecycleTests(SvnwtTestCase):
    def test_sync_does_not_touch_spaces_and_update_retains_local_history(self):
        wt = self.initialize()
        old_base = self.project.state()["baseline"]
        (wt / "local.txt").write_bytes(b"local commit\n")
        git(wt, "add", "local.txt")
        git(wt, "commit", "-m", "local")
        local_commit = git(wt, "rev-parse", "HEAD").strip().decode()
        svn_dir = self.project.config.svn_path
        before_svn = snapshot(svn_dir)
        (self.seed / "app.txt").write_bytes(b"remote change\n")
        svn(self.seed, "commit", "-m", "remote update")
        self.project.sync()
        self.assertEqual(snapshot(svn_dir), before_svn)
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], old_base)
        self.project.update("a")
        self.assertEqual((wt / "app.txt").read_bytes(), b"remote change\n")
        git(wt, "merge-base", "--is-ancestor", local_commit, "HEAD")
        self.assertNotIn(b"remote change", extract(self.project, "a"))

    def test_remove_preserves_branch_and_refuses_ignored_detached_or_active_merge(self):
        wt = self.initialize()
        (wt / ".gitignore").write_text("ignored.txt\n")
        git(wt, "add", ".gitignore")
        git(wt, "commit", "-m", "ignore")
        (wt / "ignored.txt").write_text("valuable ignored content")
        with self.assertRaisesRegex(Error, "ignored"):
            self.project.remove("a")
        (wt / "ignored.txt").unlink()
        # Detached HEAD with commits must not be silently dropped.
        git(wt, "checkout", "--detach")
        (wt / "app.txt").write_bytes(b"detached work\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "detached commit")
        with self.assertRaisesRegex(Error, "detached"):
            self.project.remove("a")
        git(wt, "checkout", "svnwt/a")
        # Active history-only merge must not be destroyed.
        git(wt, "checkout", "-b", "side")
        git(wt, "commit", "--allow-empty", "-m", "side")
        git(wt, "checkout", "svnwt/a")
        git(wt, "merge", "--no-ff", "--no-commit", "side")
        with self.assertRaisesRegex(Error, "existing Git operation"):
            self.project.remove("a")
        git(wt, "merge", "--abort")
        self.project.remove("a")
        git(self.project.repo, "rev-parse", "--verify", "svnwt/a")

    def test_update_refuses_conflicting_ignored_file_but_allows_unrelated_ignored(self):
        (self.seed / ".gitignore").write_text("secret.local\nbuild.tmp\n")
        svn(self.seed, "add", ".gitignore")
        svn(self.seed, "commit", "-m", "add gitignore")
        wt = self.initialize()
        (wt / "secret.local").write_bytes(b"precious local secret\n")
        (wt / "build.tmp").write_bytes(b"unrelated local cache\n")
        # Remote change unrelated to ignored files must succeed.
        (self.seed / "app.txt").write_bytes(b"remote ok\n")
        svn(self.seed, "commit", "-m", "unrelated remote edit")
        self.project.sync()
        self.project.update("a")
        self.assertEqual((wt / "app.txt").read_bytes(), b"remote ok\n")
        self.assertEqual((wt / "secret.local").read_bytes(), b"precious local secret\n")
        # Remote addition colliding with local ignored file must be refused.
        (self.seed / "secret.local").write_bytes(b"remote overwrite\n")
        svn(self.seed, "add", "secret.local")
        svn(self.seed, "commit", "-m", "add secret in svn")
        self.project.sync()
        with self.assertRaisesRegex(Error, "ignored file"):
            self.project.update("a")
        self.assertEqual((wt / "secret.local").read_bytes(), b"precious local secret\n")

    def test_update_refuses_case_only_ignored_collision_and_allows_wt_deleted_ignored(self):
        (self.seed / ".gitignore").write_text("*.local\nremove.txt\n")
        svn(self.seed, "add", ".gitignore")
        svn(self.seed, "commit", "-m", "add gitignore")
        wt = self.initialize()
        self.project.create("b")
        wt_b = self.project.workspace("b")
        # WT deletes tracked remove.txt and recreates it locally (now ignored); remote only edits app.txt.
        git(wt, "rm", "remove.txt")
        git(wt, "commit", "-m", "delete remove.txt in wt")
        (wt / "remove.txt").write_bytes(b"local ignored replacement\n")
        (wt / "Cache.local").write_bytes(b"precious case-only cache\n")
        (wt_b / "Cache.local").write_bytes(b"ff precious cache\n")
        (self.seed / "app.txt").write_bytes(b"remote app update\n")
        svn(self.seed, "commit", "-m", "edit app only")
        self.project.sync()
        # Must NOT false-positive on remove.txt deleted by WT itself.
        self.project.update("a")
        self.assertEqual((wt / "app.txt").read_bytes(), b"remote app update\n")
        self.assertEqual((wt / "remove.txt").read_bytes(), b"local ignored replacement\n")
        # Now remote adds lowercase cache.local: must refuse BOTH 3-way (wt a) and fast-forward (wt b).
        (self.seed / "cache.local").write_bytes(b"remote overwrite\n")
        svn(self.seed, "add", "cache.local")
        svn(self.seed, "commit", "-m", "add lowercase cache.local")
        self.project.sync()
        if os.name == "nt":
            with self.assertRaisesRegex(Error, "ignored file"):
                self.project.update("a")
            self.assertEqual((wt / "Cache.local").read_bytes(), b"precious case-only cache\n")
            with self.assertRaisesRegex(Error, "ignored file"):
                self.project.update("b")
            self.assertEqual((wt_b / "Cache.local").read_bytes(), b"ff precious cache\n")

    def test_update_and_merge_preserve_an_existing_history_only_merge(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"incoming\n")
        git(wt, "checkout", "-b", "side")
        git(wt, "commit", "--allow-empty", "-m", "history-only change")
        git(wt, "checkout", "svnwt/a")
        git(wt, "merge", "--no-ff", "--no-commit", "side")
        self.assertEqual(git(wt, "status", "--porcelain"), b"")
        pending = Path(git(wt, "rev-parse", "--git-path", "MERGE_HEAD").decode().strip())
        if not pending.is_absolute():
            pending = wt / pending
        before = pending.read_bytes()
        with self.assertRaisesRegex(Error, "existing Git operation"):
            self.project.update("a")
        with self.assertRaisesRegex(Error, "existing Git operation"):
            merge(self.project, "svn", "a")
        self.assertEqual(pending.read_bytes(), before)

    def test_git_user_config_isolation_noprefix_color_and_merge_ff_only(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        self.project.create("b")
        # Simulate aggressive ~/.gitconfig settings inside repo config.
        git(self.project.repo, "config", "diff.noprefix", "true")
        git(self.project.repo, "config", "diff.mnemonicPrefix", "true")
        git(self.project.repo, "config", "color.ui", "always")
        git(self.project.repo, "config", "color.diff", "always")
        git(self.project.repo, "config", "merge.ff", "only")
        (wt / "app.txt").write_bytes(b"config isolated\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "local branch commit")
        data = extract(self.project, "a")
        self.assertTrue(data.startswith(b"diff --git a/app.txt b/app.txt\n"))
        self.assertEqual(merge(self.project, "a", "svn")["status"], "applied")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"config isolated\n")
        self.assertEqual(merge(self.project, "svn", "b")["status"], "applied")
        self.assertEqual((self.project.workspace("b") / "app.txt").read_bytes(), b"config isolated\n")
        (self.seed / "remove.txt").write_bytes(b"remote diverging\n")
        svn(self.seed, "commit", "-m", "diverge")
        self.project.sync()
        self.project.update("a")
        self.assertEqual((wt / "remove.txt").read_bytes(), b"remote diverging\n")

    def test_update_conflict_preserves_state_and_auto_advances_effective_base_after_commit(self):
        wt = self.initialize()
        base1 = self.project.state()["baseline"]
        # Both worktree and remote SVN edit app.txt conflictingly; remote also adds an unrelated file.
        (wt / "app.txt").write_bytes(b"local version\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "local app edit")
        (self.seed / "app.txt").write_bytes(b"remote version\nsecond\nthird\n")
        (self.seed / "upstream_only.txt").write_bytes(b"from upstream\n")
        svn(self.seed, "add", "upstream_only.txt")
        svn(self.seed, "commit", "-m", "conflicting remote edit")
        base2 = self.project.sync()

        # Conflict must keep Git's native merge state (MERGE_HEAD) rather than aborting.
        with self.assertRaisesRegex(Error, "stopped with conflicts"):
            self.project.update("a")
        merge_head = Path(git(wt, "rev-parse", "--git-path", "MERGE_HEAD").decode().strip())
        if not merge_head.is_absolute():
            merge_head = wt / merge_head
        self.assertTrue(merge_head.exists())
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], base1)

        # Manual `git merge --abort` restores the original effective base and clean diff.
        git(wt, "merge", "--abort")
        self.assertFalse(merge_head.exists())
        self.assertEqual(self.project.effective_base("a"), base1)
        self.assertIn(b"+local version", extract(self.project, "a"))

        # Re-trigger conflict, resolve and commit.
        with self.assertRaisesRegex(Error, "stopped with conflicts"):
            self.project.update("a")
        self.assertTrue(merge_head.exists())

        # Even after resolving and staging, extract must refuse until git commit completes the merge.
        (wt / "app.txt").write_bytes(b"resolved both\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        with self.assertRaisesRegex(Error, "existing Git operation"):
            extract(self.project, "a")

        # Once committed, diff/status immediately recognize base2 without a second `svnwt update`.
        git(wt, "commit", "--no-edit")
        self.assertEqual(self.project.effective_base("a"), base2)
        wt_index = Path(git(wt, "rev-parse", "--git-path", "index").decode().strip())
        if not wt_index.is_absolute():
            wt_index = wt / wt_index
        state_bytes_before = self.project.state_file.read_bytes()
        index_bytes_before = wt_index.read_bytes()
        diff_data = extract(self.project, "a")
        self.assertIn(b"+resolved both", diff_data)
        self.assertNotIn(b"upstream_only.txt", diff_data)
        # Read-only status/diff must not mutate state.json or Git index.
        status_out = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "status"]))
        self.assertEqual(status_out["worktrees"]["a"]["base"], base2)
        self.assertEqual(self.project.state_file.read_bytes(), state_bytes_before)
        self.assertEqual(wt_index.read_bytes(), index_bytes_before)

        # Advancing remote again to base3 without updating `a` still keeps effective_base at base2.
        (self.seed / "later.txt").write_bytes(b"later upstream\n")
        svn(self.seed, "add", "later.txt")
        svn(self.seed, "commit", "-m", "third baseline")
        base3 = self.project.sync()
        self.assertEqual(self.project.effective_base("a"), base2)
        self.assertNotIn(b"later.txt", extract(self.project, "a"))

        # Multiple merge-bases must refuse automatic baseline detection and ask for --base.
        real_git = git
        def fake_multi_mb(cwd, *args, **kwargs):
            if args[:2] == ("merge-base", "--all"):
                return f"{base2}\n{base3}\n".encode()
            return real_git(cwd, *args, **kwargs)
        with mock_patch("svnwt.project.git", side_effect=fake_multi_mb):
            with self.assertRaisesRegex(Error, "Multiple merge-bases"):
                self.project.effective_base("a")

        # Default update must NOT trigger remote sync when remote has newer uncommitted-to-baseline changes.
        (self.seed / "sync_flag.txt").write_bytes(b"via --sync\n")
        svn(self.seed, "add", "sync_flag.txt")
        svn(self.seed, "commit", "-m", "fourth baseline")
        self.project.update("a")
        self.assertEqual(self.project.state()["baseline"], base3)
        self.assertFalse((wt / "sync_flag.txt").exists())

        # update(sync=True) fails fast on dirty worktree BEFORE syncing remote SVN.
        (wt / "dirty.txt").write_bytes(b"uncommitted\n")
        with self.assertRaisesRegex(Error, "Commit or preserve"):
            self.project.update("a", sync=True)
        self.assertEqual(self.project.state()["baseline"], base3)
        (wt / "dirty.txt").unlink()

        # update(sync=True) when sync fails must NOT execute git merge.
        with mock_patch.object(self.project, "sync", side_effect=Error("injected sync failure")), \
                mock_patch("svnwt.project.git", wraps=git) as git_calls:
            with self.assertRaisesRegex(Error, "injected sync failure"):
                self.project.update("a", sync=True)
        self.assertFalse(any("merge" in call.args for call in git_calls.call_args_list))

        # update(sync=True) with merge conflict preserves conflict state AND keeps the synced baseline.
        (self.seed / "app.txt").write_bytes(b"remote fifth conflict\nsecond\nthird\n")
        svn(self.seed, "commit", "-m", "fifth conflicting baseline")
        with self.assertRaisesRegex(Error, "stopped with conflicts"):
            self.project.update("a", sync=True)
        self.assertTrue(merge_head.exists())
        base4 = self.project.state()["baseline"]
        self.assertNotEqual(base4, base3)
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], base3)
        git(wt, "merge", "--abort")
        self.assertEqual(self.project.state()["baseline"], base4)

        # Clean non-conflicting update(sync=True) syncs remote and merges in one step.
        (self.seed / "app.txt").write_bytes(b"resolved both\nsecond\nthird\n")
        svn(self.seed, "commit", "-m", "align app.txt for clean sync update")
        self.project.update("a", sync=True)
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], self.project.state()["baseline"])
        self.assertEqual((wt / "sync_flag.txt").read_bytes(), b"via --sync\n")

    def test_remove_refuses_assume_unchanged_and_skip_worktree_hidden_edits(self):
        self.initialize()
        for flag, undo_flag, name in (
            ("--assume-unchanged", "--no-assume-unchanged", "assumed"),
            ("--skip-worktree", "--no-skip-worktree", "skipped"),
        ):
            with self.subTest(flag=flag):
                self.project.create(name)
                wt = self.project.workspace(name)
                original = (wt / "app.txt").read_bytes()
                git(wt, "update-index", flag, "app.txt")
                (wt / "app.txt").write_bytes(b"hidden local edit\n")
                with self.assertRaisesRegex(Error, "assume-unchanged/skip-worktree"):
                    self.project.remove(name)
                self.assertTrue((wt / "app.txt").is_file())
                self.assertEqual((wt / "app.txt").read_bytes(), b"hidden local edit\n")
                git(wt, "update-index", undo_flag, "app.txt")
                (wt / "app.txt").write_bytes(original)
                self.project.remove(name)

    def test_update_overrides_branch_merge_options_and_verifies_integration(self):
        wt = self.initialize()
        (wt / "local.txt").write_bytes(b"local commit\n")
        git(wt, "add", "local.txt")
        git(wt, "commit", "-m", "local branch")
        for idx, opt in enumerate(("--no-commit", "--squash"), start=1):
            (self.seed / "app.txt").write_bytes(f"remote v{idx}\n".encode())
            svn(self.seed, "commit", "-m", f"upstream {idx}")
            latest = self.project.sync()
            git(wt, "config", "branch.svnwt/a.mergeOptions", opt)
            self.project.update("a")
            self.assertEqual(self.project.state()["worktrees"]["a"]["base"], latest)
            git(wt, "merge-base", "--is-ancestor", latest, "HEAD")

        # Post-merge guard: if git merge exits 0 without integrating baseline, base must NOT advance.
        (self.seed / "app.txt").write_bytes(b"remote v3\n")
        svn(self.seed, "commit", "-m", "upstream 3")
        previous = self.project.state()["worktrees"]["a"]["base"]
        self.project.sync()
        real_git = git
        def fake_noop_merge(cwd, *args, **kwargs):
            if args and args[0] == "merge":
                return b""
            return real_git(cwd, *args, **kwargs)
        with mock_patch("svnwt.project.git", side_effect=fake_noop_merge):
            with self.assertRaisesRegex(Error, "without integrating"):
                self.project.update("a")
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], previous)

    def test_readonly_commands_do_not_rewrite_git_index_or_reject_stat_dirty_binary(self):
        wt_a = self.initialize()
        self.project.create("b")
        wt_b = self.project.workspace("b")
        (wt_a / "remove.txt").write_bytes(b"local change\n")
        (self.project.config.svn_path / "remove.txt").write_bytes(b"svn local change\n")
        # Touching binary.dat mtime without changing bytes must not fail diff extraction.
        bin_path = wt_a / "binary.dat"
        bin_stat = bin_path.stat()
        os.utime(bin_path, (bin_stat.st_atime, bin_stat.st_mtime + 10))
        for wt, cmd in (
            (wt_b, ("status",)),
            (wt_a, ("diff", "a")),
            (wt_a, ("merge", "a", "svn", "--dry-run")),
            (wt_b, ("merge", "svn", "b", "--dry-run")),
        ):
            with self.subTest(command=cmd):
                index = Path(git(wt, "rev-parse", "--git-path", "index").decode().strip())
                if not index.is_absolute():
                    index = wt / index
                target_file = wt / "app.txt"
                info = target_file.stat()
                os.utime(target_file, (info.st_atime, info.st_mtime + 10))
                before_index = index.read_bytes()
                before_state = self.project.state_file.read_bytes()
                expected_conflict = cmd == ("merge", "a", "svn", "--dry-run")
                output = run(
                    [sys.executable, "-m", "svnwt", "-C", self.project_root, *cmd],
                    cwd=self.project_root, ok=(3,) if expected_conflict else (0,),
                )
                if expected_conflict:
                    preview = json.loads(output)
                    self.assertEqual(preview["status"], "conflicted")
                    self.assertEqual(preview["conflicts"], [{"path": "remove.txt", "type": "content"}])
                self.assertEqual(self.project.state_file.read_bytes(), before_state)
                self.assertEqual(index.read_bytes(), before_index)


if __name__ == "__main__":
    unittest.main()
