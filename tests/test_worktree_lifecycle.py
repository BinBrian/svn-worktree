import os
from pathlib import Path
import unittest

from svnwt.patch import apply, extract
from svnwt.process import Error, git, svn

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

    def test_update_and_apply_preserve_an_existing_history_only_merge(self):
        wt = self.initialize()
        self.project.create("b")
        (self.project.workspace("b") / "app.txt").write_bytes(b"incoming\n")
        incoming = extract(self.project, "b")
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
            apply(self.project, "a", incoming)
        self.assertEqual(pending.read_bytes(), before)

    def test_git_user_config_isolation_noprefix_color_and_merge_ff_only(self):
        wt = self.initialize()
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
        apply(self.project, "b", data)
        self.assertEqual((self.project.workspace("b") / "app.txt").read_bytes(), b"config isolated\n")
        (self.seed / "remove.txt").write_bytes(b"remote diverging\n")
        svn(self.seed, "commit", "-m", "diverge")
        self.project.sync()
        self.project.update("a")
        self.assertEqual((wt / "remove.txt").read_bytes(), b"remote diverging\n")


if __name__ == "__main__":
    unittest.main()
