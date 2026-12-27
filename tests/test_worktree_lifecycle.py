import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.worktree import create, effective_base, remove, update, update_abort, update_continue
from svnwt.maintenance import status
from svnwt.baseline import sync
from svnwt.state import open_project, read_state
from svnwt.patch import extract
from svnwt.exchange import merge
from svnwt.process import Error, git, run, svn

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot


class WorktreeLifecycleTests(SvnwtTestCase):
    def test_developer_merge_commit_policy_and_recovery(self):
        wt = self.initialize()
        original = create(self.project, "ff")
        git(wt, "commit", "--allow-empty", "-m", "local commit")
        hooks = self.root / "hooks"
        hooks.mkdir()
        git(wt, "config", "core.hooksPath", str(hooks))
        git(wt, "config", "commit.gpgSign", "true")
        git(wt, "config", "gpg.program", str(self.root / "missing-signer"))
        (self.seed / "app.txt").write_bytes(b"upstream\n")
        svn(self.seed, "commit", "-m", "change upstream")
        latest = sync(self.project)
        identity = ("log", "-1", "--format=%an <%ae> %cn <%ce>")
        self.assertEqual(git(self.project.repo, *identity).strip(), b"svnwt <svnwt@localhost> svnwt <svnwt@localhost>")
        update(self.project, "ff")
        self.assertEqual(git(read_state(self.project).workspace("ff"), "rev-parse", "HEAD").decode().strip(), latest)
        # Git may retain MERGE_HEAD when the commit fails without any content conflict.
        with self.assertRaisesRegex(Error, "Baseline merge failed"):
            update(self.project, "a")
        self.assertEqual(read_state(self.project).recorded_base("a"), original)
        self.assertFalse(git(wt, "ls-files", "-u"))
        with self.assertRaisesRegex(Error, "git commit failed"):
            update_continue(self.project, "a")
        self.assertEqual(read_state(self.project).recorded_base("a"), original)
        git(wt, "config", "commit.gpgSign", "false")
        update_abort(self.project, "a")
        for name in ("pre-merge-commit", "pre-commit"):
            hook = hooks / name
            hook.write_bytes(b"#!/bin/sh\necho invoked > hook-proof\nexit 1\n")
            hook.chmod(0o755)
        with self.assertRaisesRegex(Error, "Baseline merge failed"):
            update(self.project, "a")
        proof = wt / "hook-proof"
        self.assertTrue(proof.exists())
        proof.unlink()
        with self.assertRaisesRegex(Error, "git commit failed"):
            update_continue(self.project, "a")
        self.assertTrue(proof.exists())
        proof.unlink()
        self.assertEqual(read_state(self.project).recorded_base("a"), original)
        git(wt, "config", "--unset", "core.hooksPath")
        update_continue(self.project, "a")
        operator = b"Test Operator <operator@example.test> Test Operator <operator@example.test>"
        self.assertEqual(git(wt, *identity).strip(), operator)
        self.assertEqual(read_state(self.project).recorded_base("a"), latest)

    def test_automatic_merge_uses_operator_and_requires_identity(self):
        wt = self.initialize()
        original = git(wt, "rev-parse", "HEAD")
        git(wt, "commit", "--allow-empty", "-m", "local commit")
        (self.seed / "app.txt").write_bytes(b"upstream\n")
        svn(self.seed, "commit", "-m", "change upstream")
        latest = sync(self.project)
        git(wt, "config", "user.useConfigOnly", "true")
        config = self.root / ".gitconfig"
        saved = config.read_bytes()
        config.write_bytes(b"")
        with self.assertRaisesRegex(Error, "Baseline merge failed"):
            update(self.project, "a")
        self.assertEqual(read_state(self.project).recorded_base("a"), original.decode().strip())
        config.write_bytes(saved)
        with mock_patch.dict(os.environ, {"GIT_INDEX_FILE": "bad", "GIT_DIR": "bad"}):
            update(self.project, "a")
        self.assertEqual(git(wt, "log", "-1", "--format=%ae %ce").strip(),
                         b"operator@example.test operator@example.test")
        self.assertEqual(git(wt, "rev-parse", "HEAD^2").decode().strip(), latest)

    def test_status_separates_registration_from_live_git_facts(self):
        self.checkout_svn()
        run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "checkout", "--worktrees", "dev/trees"])
        project, _ = open_project(self.project_root)
        baseline = create(project, "a")
        create(project, "b")
        state = open_project(self.project_root)[1].payload()
        self.assertEqual(state["schema"], 5)
        self.assertEqual(state["worktrees"], {"a": {"base": baseline}, "b": {"base": baseline}})
        path = read_state(project).workspace("a")
        git(path, "switch", "-c", "other")
        git(path, "tag", "other")
        git(read_state(project).workspace("b"), "switch", "--detach")
        index = Path(git(path, "rev-parse", "--git-path", "index").decode().strip())
        before = project.state_file.read_bytes(), (path / index).read_bytes()
        facts = status(project)["worktrees"]
        self.assertEqual(facts["a"]["path"], "dev/trees/a")
        self.assertEqual(facts["a"]["branch"], "svnwt/a")
        self.assertEqual(facts["a"]["current_branch"], "other")
        self.assertIsNone(facts["b"]["current_branch"])
        self.assertEqual(facts["b"]["base"], baseline)
        with mock_patch("svnwt.worktree.git", wraps=git) as calls:
            def fail_one_merge_base(root, *args, **kwargs):
                if root == path and args[0] == "merge-base":
                    raise Error("failed to query ancestry")
                return git(root, *args, **kwargs)
            calls.side_effect = fail_one_merge_base
            partial = status(project)["worktrees"]
        self.assertIsNone(partial["a"]["base"])
        self.assertTrue(partial["a"]["base_error"])
        self.assertEqual(partial["b"]["base"], baseline)
        (project.meta / "baselines" / (baseline + ".json")).unlink()
        missing = status(project)["worktrees"]
        for name in ["a", "b"]:
            self.assertEqual(missing[name]["recorded_base"], baseline)
            self.assertIsNone(missing[name]["base"])
            self.assertIn("manifest", missing[name]["base_error"])
        self.assertEqual((project.state_file.read_bytes(), (path / index).read_bytes()), before)

    def test_update_refuses_hidden_index_flags_before_sync_or_merge(self):
        wt = self.initialize()
        create(self.project, "b")
        other = read_state(self.project).workspace("b")
        (wt / "local.txt").write_bytes(b"independent commit\n")
        git(wt, "add", "local.txt")
        git(wt, "commit", "-m", "local")
        (self.seed / "app.txt").write_bytes(b"upstream\n")
        svn(self.seed, "commit", "-m", "upstream")
        sync(self.project)
        (self.seed / "app.txt").write_bytes(b"newer upstream\n")
        svn(self.seed, "commit", "-m", "more upstream")
        state = self.project.state_file.read_bytes()
        for name, root in (("a", wt), ("b", other)):
            head = git(root, "rev-parse", "HEAD")
            index = Path(git(root, "rev-parse", "--git-path", "index").decode().strip())
            if not index.is_absolute():
                index = root / index
            for flag, path in (("assume-unchanged", "app.txt"), ("skip-worktree", "remove.txt")):
                target = root / path
                original = target.read_bytes()
                git(root, "update-index", "--" + flag, path)
                for edit in (True, False):
                    content = b"unrecorded local change\n" if edit else original
                    target.write_bytes(content)
                    saved_index = index.read_bytes()
                    for with_sync in (False, True):
                        with self.subTest(name=name, flag=flag, edit=edit, sync=with_sync):
                            with self.assertRaisesRegex(Error, "assume-unchanged.*" + path):
                                update(self.project, name, sync=with_sync)
                            self.assertEqual(target.read_bytes(), content)
                            self.assertEqual(index.read_bytes(), saved_index)
                            self.assertEqual(git(root, "rev-parse", "HEAD"), head)
                            self.assertEqual(self.project.state_file.read_bytes(), state)
                            self.assertFalse((index.parent / "MERGE_HEAD").exists())
                git(root, "update-index", "--no-" + flag, path)

    def test_sync_does_not_touch_spaces_and_update_retains_local_history(self):
        wt = self.initialize()
        old_base = read_state(self.project).baseline
        (wt / "local.txt").write_bytes(b"local commit\n")
        git(wt, "add", "local.txt")
        git(wt, "commit", "-m", "local")
        local_commit = git(wt, "rev-parse", "HEAD").strip().decode()
        svn_dir = self.project.config.svn_path
        before_svn = snapshot(svn_dir)
        (self.seed / "app.txt").write_bytes(b"remote change\n")
        svn(self.seed, "commit", "-m", "remote update")
        sync(self.project)
        self.assertEqual(snapshot(svn_dir), before_svn)
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual(read_state(self.project).recorded_base("a"), old_base)
        update(self.project, "a")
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
            remove(self.project, "a")
        (wt / "ignored.txt").unlink()
        # Detached HEAD with commits must not be silently dropped.
        git(wt, "checkout", "--detach")
        (wt / "app.txt").write_bytes(b"detached work\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "detached commit")
        with self.assertRaisesRegex(Error, "detached"):
            remove(self.project, "a")
        git(wt, "checkout", "svnwt/a")
        # Active history-only merge must not be destroyed.
        git(wt, "checkout", "-b", "side")
        git(wt, "commit", "--allow-empty", "-m", "side")
        git(wt, "checkout", "svnwt/a")
        git(wt, "merge", "--no-ff", "--no-commit", "side")
        with self.assertRaisesRegex(Error, "existing Git operation"):
            remove(self.project, "a")
        git(wt, "merge", "--abort")
        remove(self.project, "a")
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
        sync(self.project)
        update(self.project, "a")
        self.assertEqual((wt / "app.txt").read_bytes(), b"remote ok\n")
        self.assertEqual((wt / "secret.local").read_bytes(), b"precious local secret\n")
        # Remote addition colliding with local ignored file must be refused.
        (self.seed / "secret.local").write_bytes(b"remote overwrite\n")
        svn(self.seed, "add", "secret.local")
        svn(self.seed, "commit", "-m", "add secret in svn")
        sync(self.project)
        with self.assertRaisesRegex(Error, "ignored file"):
            update(self.project, "a")
        self.assertEqual((wt / "secret.local").read_bytes(), b"precious local secret\n")

    def test_update_refuses_case_only_ignored_collision_and_allows_wt_deleted_ignored(self):
        (self.seed / ".gitignore").write_text("*.local\nremove.txt\n")
        svn(self.seed, "add", ".gitignore")
        svn(self.seed, "commit", "-m", "add gitignore")
        wt = self.initialize()
        create(self.project, "b")
        wt_b = read_state(self.project).workspace("b")
        # WT deletes tracked remove.txt and recreates it locally (now ignored); remote only edits app.txt.
        git(wt, "rm", "remove.txt")
        git(wt, "commit", "-m", "delete remove.txt in wt")
        (wt / "remove.txt").write_bytes(b"local ignored replacement\n")
        (wt / "Cache.local").write_bytes(b"precious case-only cache\n")
        (wt_b / "Cache.local").write_bytes(b"ff precious cache\n")
        (self.seed / "app.txt").write_bytes(b"remote app update\n")
        svn(self.seed, "commit", "-m", "edit app only")
        sync(self.project)
        # Must NOT false-positive on remove.txt deleted by WT itself.
        update(self.project, "a")
        self.assertEqual((wt / "app.txt").read_bytes(), b"remote app update\n")
        self.assertEqual((wt / "remove.txt").read_bytes(), b"local ignored replacement\n")
        # Now remote adds lowercase cache.local: must refuse BOTH 3-way (wt a) and fast-forward (wt b).
        (self.seed / "cache.local").write_bytes(b"remote overwrite\n")
        svn(self.seed, "add", "cache.local")
        svn(self.seed, "commit", "-m", "add lowercase cache.local")
        sync(self.project)
        if os.name == "nt":
            with self.assertRaisesRegex(Error, "ignored file"):
                update(self.project, "a")
            self.assertEqual((wt / "Cache.local").read_bytes(), b"precious case-only cache\n")
            with self.assertRaisesRegex(Error, "ignored file"):
                update(self.project, "b")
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
            update(self.project, "a")
        with self.assertRaisesRegex(Error, "existing Git operation"):
            merge(self.project, "svn", "a")
        self.assertEqual(pending.read_bytes(), before)

    def test_git_user_config_isolation_noprefix_color_and_merge_ff_only(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        create(self.project, "b")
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
        self.assertEqual((read_state(self.project).workspace("b") / "app.txt").read_bytes(), b"config isolated\n")
        (self.seed / "remove.txt").write_bytes(b"remote diverging\n")
        svn(self.seed, "commit", "-m", "diverge")
        sync(self.project)
        update(self.project, "a")
        self.assertEqual((wt / "remove.txt").read_bytes(), b"remote diverging\n")

    def test_update_conflict_preserves_state_and_auto_advances_effective_base_after_commit(self):
        wt = self.initialize()
        base1 = read_state(self.project).baseline
        # Both worktree and remote SVN edit app.txt conflictingly; remote also adds an unrelated file.
        (wt / "app.txt").write_bytes(b"local version\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "local app edit")
        (self.seed / "app.txt").write_bytes(b"remote version\nsecond\nthird\n")
        (self.seed / "upstream_only.txt").write_bytes(b"from upstream\n")
        svn(self.seed, "add", "upstream_only.txt")
        svn(self.seed, "commit", "-m", "conflicting remote edit")
        base2 = sync(self.project)

        # Conflict must keep Git's native merge state (MERGE_HEAD) rather than aborting.
        with self.assertRaisesRegex(Error, "stopped with conflicts"):
            update(self.project, "a")
        merge_head = Path(git(wt, "rev-parse", "--git-path", "MERGE_HEAD").decode().strip())
        if not merge_head.is_absolute():
            merge_head = wt / merge_head
        self.assertTrue(merge_head.exists())
        self.assertEqual(read_state(self.project).recorded_base("a"), base1)

        # Manual `git merge --abort` restores the original effective base and clean diff.
        git(wt, "merge", "--abort")
        self.assertFalse(merge_head.exists())
        self.assertEqual(effective_base(self.project, "a", read_state(self.project)), base1)
        self.assertIn(b"+local version", extract(self.project, "a"))

        # Re-trigger conflict, resolve and commit.
        with self.assertRaisesRegex(Error, "stopped with conflicts"):
            update(self.project, "a")
        self.assertTrue(merge_head.exists())

        # Even after resolving and staging, extract must refuse until git commit completes the merge.
        (wt / "app.txt").write_bytes(b"resolved both\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        with self.assertRaisesRegex(Error, "existing Git operation"):
            extract(self.project, "a")

        # Once committed, diff/status immediately recognize base2 without a second `svnwt update`.
        git(wt, "commit", "--no-edit")
        self.assertEqual(effective_base(self.project, "a", read_state(self.project)), base2)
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
        self.assertEqual(status_out["worktrees"]["a"]["recorded_base"], base1)
        self.assertEqual(status_out["worktrees"]["a"]["current_branch"], "svnwt/a")
        self.assertEqual(self.project.state_file.read_bytes(), state_bytes_before)
        self.assertEqual(wt_index.read_bytes(), index_bytes_before)

        # Advancing remote again to base3 without updating `a` still keeps effective_base at base2.
        (self.seed / "later.txt").write_bytes(b"later upstream\n")
        svn(self.seed, "add", "later.txt")
        svn(self.seed, "commit", "-m", "third baseline")
        base3 = sync(self.project)
        self.assertEqual(effective_base(self.project, "a", read_state(self.project)), base2)
        self.assertNotIn(b"later.txt", extract(self.project, "a"))

        # Multiple merge-bases must refuse automatic baseline detection and ask for --base.
        real_git = git
        def fake_multi_mb(cwd, *args, **kwargs):
            if args[:2] == ("merge-base", "--all"):
                return f"{base2}\n{base3}\n".encode()
            return real_git(cwd, *args, **kwargs)
        with mock_patch("svnwt.worktree.git", side_effect=fake_multi_mb):
            with self.assertRaisesRegex(Error, "Multiple merge-bases"):
                effective_base(self.project, "a", read_state(self.project))
            facts = status(self.project)["worktrees"]["a"]
            self.assertIsNone(facts["base"])
            self.assertIn("Multiple merge-bases", facts["base_error"])

        # Default update must NOT trigger remote sync when remote has newer uncommitted-to-baseline changes.
        (self.seed / "sync_flag.txt").write_bytes(b"via --sync\n")
        svn(self.seed, "add", "sync_flag.txt")
        svn(self.seed, "commit", "-m", "fourth baseline")
        update(self.project, "a")
        self.assertEqual(read_state(self.project).baseline, base3)
        self.assertFalse((wt / "sync_flag.txt").exists())

        # update(sync=True) fails fast on dirty worktree BEFORE syncing remote SVN.
        (wt / "dirty.txt").write_bytes(b"uncommitted\n")
        with self.assertRaisesRegex(Error, "Commit or preserve"):
            update(self.project, "a", sync=True)
        self.assertEqual(read_state(self.project).baseline, base3)
        (wt / "dirty.txt").unlink()

        # update(sync=True) when sync fails must NOT execute git merge.
        with mock_patch("svnwt.worktree.sync_locked", side_effect=Error("injected sync failure")), \
                mock_patch("svnwt.worktree.git", wraps=git) as git_calls:
            with self.assertRaisesRegex(Error, "injected sync failure"):
                update(self.project, "a", sync=True)
        self.assertFalse(any("merge" in call.args for call in git_calls.call_args_list))

        # update(sync=True) with merge conflict preserves conflict state AND keeps the synced baseline.
        (self.seed / "app.txt").write_bytes(b"remote fifth conflict\nsecond\nthird\n")
        svn(self.seed, "commit", "-m", "fifth conflicting baseline")
        with self.assertRaisesRegex(Error, "stopped with conflicts"):
            update(self.project, "a", sync=True)
        self.assertTrue(merge_head.exists())
        base4 = read_state(self.project).baseline
        self.assertNotEqual(base4, base3)
        self.assertEqual(read_state(self.project).recorded_base("a"), base3)
        git(wt, "merge", "--abort")
        self.assertEqual(read_state(self.project).baseline, base4)

        # Clean non-conflicting update(sync=True) syncs remote and merges in one step.
        (self.seed / "app.txt").write_bytes(b"resolved both\nsecond\nthird\n")
        svn(self.seed, "commit", "-m", "align app.txt for clean sync update")
        update(self.project, "a", sync=True)
        self.assertEqual(read_state(self.project).recorded_base("a"), read_state(self.project).baseline)
        self.assertEqual((wt / "sync_flag.txt").read_bytes(), b"via --sync\n")

    def test_remove_refuses_assume_unchanged_and_skip_worktree_hidden_edits(self):
        self.initialize()
        for flag, undo_flag, name in (
            ("--assume-unchanged", "--no-assume-unchanged", "assumed"),
            ("--skip-worktree", "--no-skip-worktree", "skipped"),
        ):
            with self.subTest(flag=flag):
                create(self.project, name)
                wt = read_state(self.project).workspace(name)
                original = (wt / "app.txt").read_bytes()
                git(wt, "update-index", flag, "app.txt")
                (wt / "app.txt").write_bytes(b"hidden local edit\n")
                with self.assertRaisesRegex(Error, "assume-unchanged/skip-worktree"):
                    remove(self.project, name)
                self.assertTrue((wt / "app.txt").is_file())
                self.assertEqual((wt / "app.txt").read_bytes(), b"hidden local edit\n")
                git(wt, "update-index", undo_flag, "app.txt")
                (wt / "app.txt").write_bytes(original)
                remove(self.project, name)

    def test_update_overrides_branch_merge_options_and_verifies_integration(self):
        wt = self.initialize()
        (wt / "local.txt").write_bytes(b"local commit\n")
        git(wt, "add", "local.txt")
        git(wt, "commit", "-m", "local branch")
        for idx, opt in enumerate(("--no-commit", "--squash"), start=1):
            (self.seed / "app.txt").write_bytes(f"remote v{idx}\n".encode())
            svn(self.seed, "commit", "-m", f"upstream {idx}")
            latest = sync(self.project)
            git(wt, "config", "branch.svnwt/a.mergeOptions", opt)
            update(self.project, "a")
            self.assertEqual(read_state(self.project).recorded_base("a"), latest)
            git(wt, "merge-base", "--is-ancestor", latest, "HEAD")

        # Post-merge guard: if git merge exits 0 without integrating baseline, base must NOT advance.
        (self.seed / "app.txt").write_bytes(b"remote v3\n")
        svn(self.seed, "commit", "-m", "upstream 3")
        previous = read_state(self.project).recorded_base("a")
        sync(self.project)
        real_git = git
        def fake_noop_merge(cwd, *args, **kwargs):
            if args and args[0] == "merge":
                return b""
            return real_git(cwd, *args, **kwargs)
        with mock_patch("svnwt.worktree.git", side_effect=fake_noop_merge):
            with self.assertRaisesRegex(Error, "without integrating"):
                update(self.project, "a")
        self.assertEqual(read_state(self.project).recorded_base("a"), previous)

    def test_readonly_commands_do_not_rewrite_git_index_or_reject_stat_dirty_binary(self):
        wt_a = self.initialize()
        create(self.project, "b")
        wt_b = read_state(self.project).workspace("b")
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
