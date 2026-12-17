from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.cli import EXIT_CONFLICT, main as cli_main
from svnwt.files import _scan_dir_case_map
from svnwt.patch import (
    _validate_delta_paths,
    create_from_svn,
    extract,
    merge,
)
from svnwt.process import Error, git, svn
from svnwt.project import Project

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot


class Git3WayMergeTests(SvnwtTestCase):
    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "svnwt", "-C", str(self.project_root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def test_direct_worktree_to_worktree_merge_is_rejected_with_native_git_guidance(self):
        wt_a = self.initialize()
        self.project.create("b")
        wt_b = self.project.workspace("b")

        (wt_a / "app.txt").write_bytes(b"from a\n")
        git(wt_a, "add", "app.txt")
        git(wt_a, "commit", "-m", "a edit")

        before_a = snapshot(wt_a)
        before_b = snapshot(wt_b)

        for dry in (True, False):
            with self.assertRaisesRegex(Error, r"Direct worktree-to-worktree merge is unsupported.*git merge svnwt/a.*git cherry-pick"):
                merge(self.project, "a", "b", dry_run=dry)
            cli_args = ("merge", "a", "b", "--dry-run") if dry else ("merge", "a", "b")
            res = self._run_cli(*cli_args)
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout.decode("ascii"))
            self.assertEqual(payload["status"], "rejected")
            self.assertEqual(payload["dry_run"], dry)
            self.assertIn("git merge svnwt/a", payload["reason"])
            self.assertIn("git cherry-pick", payload["reason"])
            self.assertIn("svnwt diff a", payload["reason"])

        self.assertEqual(snapshot(wt_a), before_a)
        self.assertEqual(snapshot(wt_b), before_b)

    def test_dry_run_is_readonly_plan_without_touching_objects_or_mtimes_and_real_merge_succeeds(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        (svn_dir / "app.txt").write_bytes(b"first\nsecond\nthird-from-svn\n")

        (wt_a / "app.txt").write_bytes(b"first-from-a\nsecond\nthird\n")
        git(wt_a, "add", "app.txt")
        git(wt_a, "commit", "-m", "non-overlapping edit in a")

        # Set old mtime on all loose objects and verify --dry-run touches NOTHING (not even object mtimes!).
        obj_root = self.project.repo / ".git" / "objects"
        old_ts = 1_600_000_000
        mtimes_before = {}
        for p in obj_root.rglob("*"):
            if p.is_file():
                os.utime(p, (old_ts, old_ts))
                mtimes_before[p] = p.stat().st_mtime_ns
        wt_index = self.project._git_path(wt_a, "index")
        index_before = wt_index.read_bytes()

        dry = self._run_cli("merge", "svn", "a", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_json = json.loads(dry.stdout.decode("ascii"))
        self.assertTrue(dry_json["dry_run"])
        self.assertEqual(dry_json["status"], "planned")
        self.assertEqual(dry_json["files"], ["app.txt"])
        mtimes_after = {p: p.stat().st_mtime_ns for p in obj_root.rglob("*") if p.is_file()}
        self.assertEqual(mtimes_before, mtimes_after)
        self.assertEqual(wt_index.read_bytes(), index_before)

        # Real merge combines both lines cleanly via native git cherry-pick --no-commit.
        out = merge(self.project, "svn", "a")
        self.assertEqual(out["status"], "applied")
        self.assertEqual(out["conflicts"], [])
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"first-from-a\nsecond\nthird-from-svn\n")
        self.assertEqual(git(wt_a, "show", ":app.txt"), b"first-from-a\nsecond\nthird-from-svn\n")
        self.assertFalse(self.project._git_path(wt_a, "CHERRY_PICK_HEAD").exists())
        self.assertTrue(self.project.doctor()["ok"])

    def test_baseline_alignment_and_local_svn_base_match_and_no_merge_base_flag(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) `merge --base` is no longer accepted by CLI (only `diff --base` exists).
        bad_flag = self._run_cli("merge", "a", "svn", "--base", "HEAD")
        self.assertEqual(bad_flag.returncode, 2)

        # 2) Local SVN BASE == R check:
        # Advance remote SVN on `app.txt` ONLY and update native svn WC (without running `svnwt sync`).
        (self.seed / "app.txt").write_bytes(b"line1\nunsynced-svn-base\nline3\nline4\n")
        svn(self.seed, "commit", "-m", "unsynced svn base on app.txt")
        svn(svn_dir, "update")
        (svn_dir / "app.txt").write_bytes(b"line1\nsvn-local-edit\nline3\nline4\n")
        (svn_dir / "libs" / "lib.txt").write_bytes(b"lib edit with matching BASE\n")

        # Affected file `app.txt` has BASE != R -> rejected upfront (both dry-run and real merge).
        for dry in (True, False):
            cli_args = ("merge", "svn", "a", "--path", "app.txt", "--dry-run") if dry else ("merge", "svn", "a", "--path", "app.txt")
            res = self._run_cli(*cli_args)
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout.decode("ascii"))
            self.assertEqual(payload["status"], "rejected")
            self.assertIn("SVN source BASE differs from current baseline", payload["reason"])
            self.assertIn("app.txt", payload["reason"])

        # Unrelated file `libs/lib.txt` whose BASE still equals R succeeds even though svn root is at a newer revision!
        ok_unmodified_base = merge(self.project, "svn", "a", paths=["libs/lib.txt"])
        self.assertEqual(ok_unmodified_base["status"], "applied")
        self.assertEqual((wt_a / "libs" / "lib.txt").read_bytes(), b"lib edit with matching BASE\n")
        git(wt_a, "reset", "--hard", "HEAD")
        svn(svn_dir, "revert", "libs/lib.txt")

        # 3) W == R enforcement on BOTH `worktree -> svn` and `svn -> worktree`:
        self.project.sync()
        for cmd in (
            ("merge", "a", "svn", "--dry-run"),
            ("merge", "a", "svn"),
            ("merge", "svn", "a", "--dry-run"),
            ("merge", "svn", "a"),
        ):
            res = self._run_cli(*cmd)
            self.assertEqual(res.returncode, 1, cmd)
            payload = json.loads(res.stdout.decode("ascii"))
            self.assertEqual(payload["status"], "rejected")
            self.assertIn("behind current baseline", payload["reason"])
            self.assertIn("svnwt update a", payload["reason"])

        # Once `a` updates to latest baseline R, `svn -> a` with `app.txt` succeeds cleanly!
        self.project.update("a")
        ok_after_update = merge(self.project, "svn", "a", paths=["app.txt"])
        self.assertEqual(ok_after_update["status"], "applied")
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"line1\nsvn-local-edit\nline3\nline4\n")

    def test_committed_uu_aa_modify_delete_identical_and_dirty_target_guards(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) Dirty target worktree (unstaged, staged, untracked, unstaged delete, skip-worktree) rejected upfront.
        (svn_dir / "app.txt").write_bytes(b"first\nsecond-svn\nthird\n")

        # Unstaged edit
        (wt_a / "remove.txt").write_bytes(b"unrelated unstaged\n")
        for dry in (True, False):
            cli_args = ("merge", "svn", "a", "--dry-run") if dry else ("merge", "svn", "a")
            res = self._run_cli(*cli_args)
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout.decode("ascii"))
            self.assertEqual(payload["status"], "rejected")
            self.assertIn("uncommitted or untracked changes", payload["reason"])
        git(wt_a, "checkout", "--", "remove.txt")

        # Untracked file
        (wt_a / "scratch.txt").write_bytes(b"untracked\n")
        with self.assertRaisesRegex(Error, "uncommitted or untracked changes"):
            merge(self.project, "svn", "a")
        (wt_a / "scratch.txt").unlink()

        # Unstaged deletion
        (wt_a / "app.txt").unlink()
        before_del = snapshot(wt_a)
        for dry in (True, False):
            cli_args = ("merge", "svn", "a", "--dry-run") if dry else ("merge", "svn", "a")
            res = self._run_cli(*cli_args)
            self.assertEqual(res.returncode, 1)
            self.assertEqual(json.loads(res.stdout.decode("ascii"))["status"], "rejected")
        self.assertEqual(snapshot(wt_a), before_del)
        git(wt_a, "checkout", "--", "app.txt")

        # skip-worktree hidden index flag
        git(wt_a, "update-index", "--skip-worktree", "app.txt")
        with self.assertRaisesRegex(Error, "skip-worktree"):
            merge(self.project, "svn", "a")
        git(wt_a, "update-index", "--no-skip-worktree", "app.txt")

        # 2) Committed conflicting edit on app.txt -> native UU conflict (exit 3), repeatable rejection, clean reset --merge.
        (wt_a / "app.txt").write_bytes(b"first\nsecond-wt\nthird\n")
        git(wt_a, "add", "app.txt")
        git(wt_a, "commit", "-m", "conflicting edit in a")

        res_uu = self._run_cli("merge", "svn", "a")
        self.assertEqual(res_uu.returncode, EXIT_CONFLICT, res_uu.stderr)
        out_uu = json.loads(res_uu.stdout.decode("ascii"))
        self.assertEqual(out_uu["status"], "conflicted")
        self.assertEqual(out_uu["conflicts"], [{"path": "app.txt", "type": "content"}])
        self.assertIn(b"UU app.txt", git(wt_a, "status", "--porcelain"))
        commit_res = subprocess.run(["git", "commit", "-m", "blocked"], cwd=wt_a, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(commit_res.returncode, 0)

        # Repeating merge onto conflicted worktree is rejected upfront.
        repeat = self._run_cli("merge", "svn", "a")
        self.assertEqual(repeat.returncode, 1)
        rep_json = json.loads(repeat.stdout.decode("ascii"))
        self.assertEqual(rep_json["status"], "rejected")
        self.assertIn("unresolved Git conflicts", rep_json["reason"])

        git(wt_a, "reset", "--merge")
        self.assertEqual(git(wt_a, "status", "--porcelain"), b"")

        # 3) Identical change committed in wt_a and edited in svn -> clean applied (exit 0).
        (svn_dir / "app.txt").write_bytes(b"first\nsecond-wt\nthird\n")
        ok_same = merge(self.project, "svn", "a", paths=["app.txt"])
        self.assertEqual(ok_same["status"], "applied")
        self.assertEqual(ok_same["conflicts"], [])
        svn(svn_dir, "revert", "app.txt")

        # 4) Both sides add same file -> AA conflict (exit 3).
        (svn_dir / "both.txt").write_bytes(b"from svn\n")
        svn(svn_dir, "add", "both.txt")
        (wt_a / "both.txt").write_bytes(b"from a\n")
        git(wt_a, "add", "both.txt")
        git(wt_a, "commit", "-m", "add both.txt in a")
        res_aa = self._run_cli("merge", "svn", "a", "--path", "both.txt")
        self.assertEqual(res_aa.returncode, EXIT_CONFLICT, res_aa.stderr)
        out_aa = json.loads(res_aa.stdout.decode("ascii"))
        self.assertEqual(out_aa["status"], "conflicted")
        self.assertEqual(out_aa["conflicts"], [{"path": "both.txt", "type": "add_add"}])
        git(wt_a, "reset", "--merge")
        svn(svn_dir, "revert", "both.txt")
        (svn_dir / "both.txt").unlink(missing_ok=True)

        # 5) SVN deletes remove.txt while wt_a committed edit to remove.txt -> native modify_delete conflict (exit 3).
        svn(svn_dir, "delete", "remove.txt")
        (wt_a / "remove.txt").write_bytes(b"modified in a\n")
        git(wt_a, "add", "remove.txt")
        git(wt_a, "commit", "-m", "modify remove.txt in a")
        res_dm = self._run_cli("merge", "svn", "a", "--path", "remove.txt")
        self.assertEqual(res_dm.returncode, EXIT_CONFLICT, res_dm.stderr)
        out_dm = json.loads(res_dm.stdout.decode("ascii"))
        self.assertEqual(out_dm["status"], "conflicted")
        self.assertEqual(out_dm["conflicts"], [{"path": "remove.txt", "type": "modify_delete"}])
        git(wt_a, "reset", "--merge")
        svn(svn_dir, "revert", "remove.txt")

    def test_post_apply_status_failure_reports_incomplete_never_rejected(self):
        # Once git cherry-pick runs and mutates the target, a failure while inspecting
        # final status MUST report `incomplete` (never `rejected`) and preserve affected `files`!
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        (svn_dir / "app.txt").write_bytes(b"written to a\n")

        with mock_patch(
            "svnwt.git_apply._git_unmerged_paths",
            side_effect=Error("simulated post-apply git unmerged inspection failure"),
        ):
            res = merge(self.project, "svn", "a")
        self.assertEqual(res["status"], "incomplete")
        self.assertEqual(res["files"], ["app.txt"])
        self.assertIn("simulated post-apply git unmerged inspection failure", res["reason"])
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"written to a\n")

    def test_source_assume_unchanged_parent_obstruction_case_collision_and_batch_chunking(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        # Explicit `--path app.txt` with `assume-unchanged` local edit in source MUST be rejected,
        # never silently returning empty files!
        git(wt_a, "update-index", "--assume-unchanged", "app.txt")
        (wt_a / "app.txt").write_bytes(b"hidden local edit in source\n")
        with self.assertRaisesRegex(Error, "assume-unchanged"):
            merge(self.project, "a", "svn", paths=["app.txt"])
        with self.assertRaisesRegex(Error, "assume-unchanged"):
            extract(self.project, "a", paths=["app.txt"])
        # Scoped --path on an unrelated clean file (`remove.txt`) still succeeds.
        (wt_a / "remove.txt").write_bytes(b"clean edit on remove\n")
        ok_scoped = merge(self.project, "a", "svn", paths=["remove.txt"])
        self.assertEqual(ok_scoped["status"], "applied")
        self.assertEqual((svn_dir / "remove.txt").read_bytes(), b"clean edit on remove\n")
        git(wt_a, "update-index", "--no-assume-unchanged", "app.txt")
        git(wt_a, "checkout", "--", "app.txt", "remove.txt")
        svn(svn_dir, "revert", "remove.txt")

        # Parent path obstructed by committed regular file in target worktree -> rejected upfront.
        (svn_dir / "parent_obs").mkdir()
        (svn_dir / "parent_obs" / "child.txt").write_bytes(b"inside dir in svn\n")
        svn(svn_dir, "add", "parent_obs")
        (wt_a / "parent_obs").write_bytes(b"plain file in wt\n")
        git(wt_a, "add", "parent_obs")
        git(wt_a, "commit", "-m", "add regular file parent_obs")
        for dry in (True, False):
            rej_parent = merge(self.project, "svn", "a", paths=["parent_obs/child.txt"], dry_run=dry)
            self.assertEqual(rej_parent["status"], "rejected")
            self.assertIn("parent path is obstructed", rej_parent["reason"])
        git(wt_a, "rm", "parent_obs")
        git(wt_a, "commit", "-m", "remove parent_obs")
        svn(svn_dir, "revert", "-R", "parent_obs")
        (svn_dir / "parent_obs" / "child.txt").unlink()
        (svn_dir / "parent_obs").rmdir()

        # Directory-level case collision (`Folder/a.txt` vs `folder/b.txt`) rejected on case-insensitive target.
        with mock_patch("svnwt.patch.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, "Case-colliding directory paths"):
                _validate_delta_paths(wt_a, ["Folder/a.txt", "folder/b.txt"], is_svn=False)

        # Comma/space filename transfers cleanly via 3-arg --cacheinfo.
        (svn_dir / "a,b space.txt").write_bytes(b"comma and space\n")
        svn(svn_dir, "add", "a,b space.txt")
        res_special = merge(self.project, "svn", "a", paths=["a,b space.txt"])
        self.assertEqual(res_special["status"], "applied")
        self.assertEqual((wt_a / "a,b space.txt").read_bytes(), b"comma and space\n")

    def test_target_directory_obstruction_and_ignored_file_and_lock_release_preserves_rejected(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        (svn_dir / "foo").write_bytes(b"incoming file named foo\n")
        svn(svn_dir, "add", "foo")

        # Case 1: target worktree has committed directory `foo/` containing tracked binary `foo/binary.dat`.
        (wt_a / "foo").mkdir()
        (wt_a / "foo" / "binary.dat").write_bytes(b"\x00\x01\x02binary-inside-dir")
        git(wt_a, "add", "foo/binary.dat")
        git(wt_a, "commit", "-m", "add foo/binary.dat")

        before_bin_dir = snapshot(wt_a)
        for dry in (True, False):
            res = merge(self.project, "svn", "a", dry_run=dry)
            self.assertEqual(res["status"], "rejected")
            self.assertIn("obstructed by a directory", res["reason"])
            self.assertNotIn("binary.dat", res["reason"])
            self.assertNotIn("Binary", res["reason"])
            cli_args = ("merge", "svn", "a", "--dry-run") if dry else ("merge", "svn", "a")
            proc = self._run_cli(*cli_args)
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout.decode("ascii"))
            self.assertEqual(payload["status"], "rejected")
            self.assertIn("obstructed by a directory", payload["reason"])
        self.assertEqual(snapshot(wt_a), before_bin_dir)

        # Lock-release failure after an upfront `rejected` merge MUST preserve `status == "rejected"` (never `"incomplete"`!).
        real_ws_lock = Project.workspace_lock

        @contextmanager
        def fail_on_unlock(proj_self, ws_name, timeout=None):
            with real_ws_lock(proj_self, ws_name, timeout=timeout):
                yield
            if ws_name == "a":
                raise OSError("injected lock release failure after reject")

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock_patch.object(Project, "workspace_lock", fail_on_unlock), \
                redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli_main(["-C", str(self.project_root), "merge", "svn", "a"])
        self.assertEqual(rc, 1)
        lock_payload = json.loads(out_buf.getvalue())
        self.assertEqual(lock_payload["status"], "rejected")
        self.assertIn("obstructed by a directory", lock_payload["reason"])
        self.assertIn("Lock release failed", lock_payload["reason"])
        self.assertEqual(snapshot(wt_a), before_bin_dir)

        # Case 2: local ignored file colliding with incoming SVN add is rejected upfront without overwriting it.
        git(wt_a, "rm", "foo/binary.dat")
        git(wt_a, "commit", "-m", "remove foo dir")
        self.project.ignore_add(["foo"])
        (wt_a / "foo").write_bytes(b"precious local ignored foo\n")
        for dry in (True, False):
            res_ign = merge(self.project, "svn", "a", dry_run=dry)
            self.assertEqual(res_ign["status"], "rejected")
            self.assertIn("local ignored file", res_ign["reason"])
        self.assertEqual((wt_a / "foo").read_bytes(), b"precious local ignored foo\n")

    def test_scan_dir_case_map_fails_closed_on_permission_error_and_ignores_missing(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        self.assertEqual(_scan_dir_case_map(wt_a / "no_such_dir", {}), {})
        self.assertEqual(_scan_dir_case_map(wt_a / "app.txt", {}), {})

        with mock_patch("svnwt.files.os.scandir", side_effect=PermissionError("access denied")):
            with self.assertRaisesRegex(Error, r"Cannot inspect directory for case collisions.*access denied"):
                _scan_dir_case_map(wt_a, {})

        (svn_dir / "app.txt").write_bytes(b"svn edit\n")
        real_scandir = os.scandir

        def fail_wt_scandir(p):
            if Path(p) == wt_a:
                raise PermissionError("access denied")
            return real_scandir(p)

        with mock_patch("svnwt.git_apply.is_case_insensitive", return_value=True), \
                mock_patch("svnwt.files.os.scandir", side_effect=fail_wt_scandir):
            with self.assertRaisesRegex(Error, "Cannot inspect directory for case collisions"):
                merge(self.project, "svn", "a")

    def test_mislinked_same_repo_worktree_git_file_and_source_unmerged_conflict_rejected(self):
        wt_a = self.initialize()
        self.project.create("b")
        self.project.create("c")
        wt_b = self.project.workspace("b")
        wt_c = self.project.workspace("c")
        svn_dir = self.project.config.svn_path

        (svn_dir / "app.txt").write_bytes(b"first\nfrom-svn\nthird\n")

        # Mislinked c/.git pointing to b's private gitdir must be rejected for source and target.
        orig_c_git = (wt_c / ".git").read_bytes()
        b_git_bytes = (wt_b / ".git").read_bytes()
        (wt_c / ".git").unlink()
        (wt_c / ".git").write_bytes(b_git_bytes)
        try:
            with self.assertRaisesRegex(Error, "another worktree"):
                merge(self.project, "svn", "c")
            self.assertEqual(git(wt_b, "status", "--porcelain"), b"")
            with self.assertRaisesRegex(Error, "another worktree"):
                extract(self.project, "c")
            with self.assertRaisesRegex(Error, "another worktree"):
                merge(self.project, "c", "svn")
        finally:
            (wt_c / ".git").unlink()
            (wt_c / ".git").write_bytes(orig_c_git)

        # Unresolved UU conflict in source b blocks extracting b, while unrelated --path succeeds.
        (wt_b / "app.txt").write_bytes(b"first\nfrom-b\nthird\n")
        git(wt_b, "add", "app.txt")
        git(wt_b, "commit", "-m", "conflicting commit in b")
        self.assertEqual(self._run_cli("merge", "svn", "b").returncode, EXIT_CONFLICT)
        svn(svn_dir, "revert", "app.txt")
        (wt_b / "remove.txt").write_bytes(b"clean b edit\n")
        with self.assertRaisesRegex(Error, "Unmerged Git paths"):
            extract(self.project, "b")
        ok = merge(self.project, "b", "svn", paths=["remove.txt"])
        self.assertEqual(ok["status"], "applied")
        self.assertEqual((svn_dir / "remove.txt").read_bytes(), b"clean b edit\n")

    def test_git_target_binary_or_non_utf8_committed_affected_file_rejected_while_unrelated_binary_allowed(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        (svn_dir / "app.txt").write_bytes(b"first\nfrom-svn\nthird\n")

        # 1) Committed binary NUL bytes at affected target path -> rejected before writing (dry-run & formal).
        (wt_a / "app.txt").write_bytes(b"bin\x00data\n")
        git(wt_a, "add", "app.txt")
        git(wt_a, "commit", "-m", "commit binary app.txt")
        before_bin = snapshot(wt_a)
        for dry in (True, False):
            res_m = merge(self.project, "svn", "a", dry_run=dry)
            self.assertEqual(res_m["status"], "rejected")
            self.assertIn("Binary", res_m["reason"])
        self.assertEqual(snapshot(wt_a), before_bin)

        # 2) Committed invalid UTF-8 bytes at affected target path -> rejected before writing.
        (wt_a / "app.txt").write_bytes(b"\xff\xfe\xfd\n")
        git(wt_a, "add", "app.txt")
        git(wt_a, "commit", "-m", "commit non-utf8 app.txt")
        before_utf8 = snapshot(wt_a)
        res_utf8 = merge(self.project, "svn", "a")
        self.assertEqual(res_utf8["status"], "rejected")
        self.assertIn("UTF-8", res_utf8["reason"])
        self.assertEqual(snapshot(wt_a), before_utf8)

        # 3) Unrelated committed binary file (binary.dat) in target worktree does NOT interfere with merging app.txt.
        git(wt_a, "reset", "--hard", self.project.state()["baseline"])
        (wt_a / "binary.dat").write_bytes(b"\x00\x01\x02\x03modified-binary")
        git(wt_a, "add", "binary.dat")
        git(wt_a, "commit", "-m", "modify unrelated binary")
        res_ok = merge(self.project, "svn", "a")
        self.assertEqual(res_ok["status"], "applied")
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"first\nfrom-svn\nthird\n")
        self.assertEqual((wt_a / "binary.dat").read_bytes(), b"\x00\x01\x02\x03modified-binary")

    def test_git_target_clean_dir_case_collision(self):
        (self.seed / "Folder").mkdir()
        (self.seed / "Folder" / "keep.txt").write_bytes(b"keep\n")
        svn(self.seed, "add", "Folder")
        svn(self.seed, "commit", "-m", "add Folder")

        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        # Remove Folder in SVN repo and add lowercase `folder/new.txt` as an SVN local addition.
        svn(self.seed, "delete", "Folder")
        svn(self.seed, "commit", "-m", "remove Folder in remote svn")
        svn(svn_dir, "update")
        (svn_dir / "folder").mkdir()
        (svn_dir / "folder" / "new.txt").write_bytes(b"incoming lowercase dir\n")
        svn(svn_dir, "add", "folder")

        before_a = snapshot(wt_a)
        with mock_patch("svnwt.git_apply.is_case_insensitive", return_value=True):
            for dry in (True, False):
                res = merge(self.project, "svn", "a", paths=["folder/new.txt"], dry_run=dry)
                self.assertEqual(res["status"], "rejected")
                self.assertIn("case-alias collision", res["reason"])
                self.assertIn("Folder", res["reason"])
        self.assertEqual(snapshot(wt_a), before_a)
        tracked = {p.decode("utf-8") for p in git(wt_a, "ls-files", "-z").split(b"\0") if p}
        self.assertIn("Folder/keep.txt", tracked)
        self.assertNotIn("folder/new.txt", tracked)

        # Even when disk dir is renamed to lowercase `folder` while .git/index still records `Folder/keep.txt`,
        # incoming `folder/new.txt` MUST still reject upfront!
        tmp_rename = wt_a / "_folder_case_tmp"
        (wt_a / "Folder").rename(tmp_rename)
        tmp_rename.rename(wt_a / "folder")
        try:
            with mock_patch("svnwt.git_apply.is_case_insensitive", return_value=True):
                for dry in (True, False):
                    res_idx = merge(self.project, "svn", "a", paths=["folder/new.txt"], dry_run=dry)
                    self.assertEqual(res_idx["status"], "rejected")
                    self.assertIn("case-alias collision", res_idx["reason"])
                    self.assertIn("Folder", res_idx["reason"])
            tracked_after = {p.decode("utf-8") for p in git(wt_a, "ls-files", "-z").split(b"\0") if p}
            self.assertIn("Folder/keep.txt", tracked_after)
            self.assertNotIn("folder/new.txt", tracked_after)
        finally:
            (wt_a / "folder").rename(tmp_rename)
            tmp_rename.rename(wt_a / "Folder")

        # create --from-svn MUST also catch baseline case-alias collision BEFORE creating the worktree!
        with mock_patch("svnwt.git_apply.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, "Case-alias collision.*worktree was not created"):
                create_from_svn(self.project, "case-bad", paths=["folder/new.txt"])
        self.assertNotIn("case-bad", self.project.state()["worktrees"])
        self.assertFalse((self.project.config.worktrees / "case-bad").exists())

    def test_create_sync_and_from_svn_workflow_and_preflight_guards(self):
        self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) --path without --from-svn is rejected cleanly without creating a worktree.
        bad_path = self._run_cli("create", "nope", "--path", "app.txt")
        self.assertEqual(bad_path.returncode, 1)
        self.assertIn("--path can only be used with --from-svn", bad_path.stderr.decode("utf-8", "replace"))
        self.assertNotIn("nope", self.project.state()["worktrees"])

        # 2) --from-svn with zero matching SVN changes rejects BEFORE creating any worktree or branch.
        empty_res = self._run_cli("create", "empty-wt", "--from-svn")
        self.assertEqual(empty_res.returncode, 1)
        self.assertEqual(json.loads(empty_res.stdout)["status"], "rejected")
        self.assertIn("No SVN changes matched", empty_res.stderr.decode("utf-8", "replace"))
        self.assertNotIn("empty-wt", self.project.state()["worktrees"])
        self.assertFalse((self.project.config.worktrees / "empty-wt").exists())

        # 3) --from-svn with --path transfers ONLY selected edits (M, A, D, External) while leaving other server edits untouched.
        (svn_dir / "app.txt").write_bytes(b"parked edit for urgent split\n")
        (svn_dir / "new_from_svn.txt").write_bytes(b"brand new file\n")
        svn(svn_dir, "add", "new_from_svn.txt")
        svn(svn_dir, "delete", "remove.txt")
        (svn_dir / "libs" / "lib.txt").write_bytes(b"stay in server\n")
        (svn_dir / "local_untracked.txt").write_bytes(b"untracked stays\n")

        # Typo in --path matches 0 changes -> rejects without creating worktree.
        typo_res = self._run_cli("create", "typo-wt", "--from-svn", "--path", "no_such_file.txt")
        self.assertEqual(typo_res.returncode, 1)
        self.assertIn("No SVN changes matched", typo_res.stderr.decode("utf-8", "replace"))
        self.assertNotIn("typo-wt", self.project.state()["worktrees"])

        created = self._run_cli(
            "create", "urgent", "--from-svn",
            "--path", "app.txt", "--path", "new_from_svn.txt", "--path", "remove.txt",
        )
        self.assertEqual(created.returncode, 0, created.stderr)
        payload = json.loads(created.stdout.decode("ascii"))
        self.assertEqual(payload["workspace"], "urgent")
        self.assertEqual(payload["operation"], "create")
        self.assertTrue(payload["from_svn"])
        self.assertEqual(payload["status"], "applied")
        self.assertEqual(payload["files"], ["app.txt", "new_from_svn.txt", "remove.txt"])

        wt_urgent = self.project.workspace("urgent")
        self.assertEqual((wt_urgent / "app.txt").read_bytes(), b"parked edit for urgent split\n")
        self.assertEqual((wt_urgent / "new_from_svn.txt").read_bytes(), b"brand new file\n")
        self.assertFalse((wt_urgent / "remove.txt").exists())
        # Unselected server edits and untracked files remain untouched in server and omitted from urgent.
        self.assertEqual((wt_urgent / "libs" / "lib.txt").read_bytes(), b"lib v1\n")
        self.assertFalse((wt_urgent / "local_untracked.txt").exists())
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"stay in server\n")
        self.assertEqual((svn_dir / "local_untracked.txt").read_bytes(), b"untracked stays\n")

        # 4) --from-svn rejects BEFORE creating worktree when affected file BASE != R,
        #    and `--sync --from-svn` syncs baseline first so creation + transfer succeed!
        svn(svn_dir, "revert", "-R", ".")
        (svn_dir / "new_from_svn.txt").unlink(missing_ok=True)
        (self.seed / "app.txt").write_bytes(b"remote r3 base\n")
        svn(self.seed, "commit", "-m", "advance app.txt to r3")
        svn(svn_dir, "update")
        (svn_dir / "app.txt").write_bytes(b"r3 local edit\n")

        drift_res = self._run_cli("create", "drift-wt", "--from-svn", "--path", "app.txt")
        self.assertEqual(drift_res.returncode, 1)
        self.assertIn("SVN source BASE differs from current baseline", drift_res.stderr.decode("utf-8", "replace"))
        self.assertNotIn("drift-wt", self.project.state()["worktrees"])
        self.assertFalse((self.project.config.worktrees / "drift-wt").exists())

        synced_res = self._run_cli("create", "synced-wt", "--sync", "--from-svn", "--path", "app.txt")
        self.assertEqual(synced_res.returncode, 0, synced_res.stderr)
        synced_payload = json.loads(synced_res.stdout.decode("ascii"))
        self.assertEqual(synced_payload["files"], ["app.txt"])
        self.assertEqual(synced_payload["baseline"], self.project.state()["baseline"])
        wt_synced = self.project.workspace("synced-wt")
        self.assertEqual((wt_synced / "app.txt").read_bytes(), b"r3 local edit\n")

        # 5) Plain `create --sync` (without --from-svn) advances baseline and creates clean worktree.
        (self.seed / "fresh.txt").write_bytes(b"fresh remote\n")
        svn(self.seed, "add", "fresh.txt")
        svn(self.seed, "commit", "-m", "add fresh.txt")
        plain_sync = self._run_cli("create", "plain-synced", "--sync")
        self.assertEqual(plain_sync.returncode, 0, plain_sync.stderr)
        self.assertEqual((self.project.workspace("plain-synced") / "fresh.txt").read_bytes(), b"fresh remote\n")
        self.assertTrue(self.project.doctor()["ok"])


if __name__ == "__main__":
    unittest.main()
