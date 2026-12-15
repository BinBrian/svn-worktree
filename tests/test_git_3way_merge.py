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
from svnwt.git_apply import _find_hidden_index_targets
from svnwt.patch import (
    _validate_delta_paths,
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
        (wt_a / "remove.txt").write_bytes(b"unrelated unstaged edit\n")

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

        # Real merge combines both lines via git apply --3way and preserves unrelated unstaged remove.txt.
        out = merge(self.project, "svn", "a")
        self.assertEqual(out["status"], "applied")
        self.assertEqual(out["conflicts"], [])
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"first-from-a\nsecond\nthird-from-svn\n")
        self.assertEqual(git(wt_a, "show", ":app.txt"), b"first-from-a\nsecond\nthird-from-svn\n")
        self.assertEqual((wt_a / "remove.txt").read_bytes(), b"unrelated unstaged edit\n")

    def test_svn_source_unsynced_base_blob_and_uu_conflict_exit_3(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path
        # Advance remote SVN and update ONLY native svn WC so BASE blob is not in .svnwt/repo/.git/objects.
        (self.seed / "app.txt").write_bytes(b"line1\nunsynced-svn-base\nline3\nline4\n")
        svn(self.seed, "commit", "-m", "unsynced svn base")
        svn(svn_dir, "update")
        (svn_dir / "app.txt").write_bytes(b"line1\nsvn-local-edit\nline3\nline4\n")

        (wt_a / "app.txt").write_bytes(b"line1\nwt-local-edit\nline3\nline4\n")
        git(wt_a, "add", "app.txt")

        # Dry-run writes zero objects and returns planned.
        objs_before = {p for p in (self.project.repo / ".git" / "objects").rglob("*") if p.is_file()}
        dry = self._run_cli("merge", "svn", "a", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout.decode("ascii"))["status"], "planned")
        self.assertEqual({p for p in (self.project.repo / ".git" / "objects").rglob("*") if p.is_file()}, objs_before)

        # Actual merge registers native UU conflict and returns EXIT_CONFLICT (3).
        res = self._run_cli("merge", "svn", "a")
        self.assertEqual(res.returncode, EXIT_CONFLICT, res.stderr)
        out = json.loads(res.stdout.decode("ascii"))
        self.assertEqual(out["status"], "conflicted")
        self.assertEqual(out["conflicts"], [{"path": "app.txt", "type": "content"}])
        self.assertIn(b"UU app.txt", git(wt_a, "status", "--porcelain"))
        self.assertEqual(git(wt_a, "show", ":1:app.txt"), b"line1\nunsynced-svn-base\nline3\nline4\n")
        commit_res = subprocess.run(["git", "commit", "-m", "blocked"], cwd=wt_a, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(commit_res.returncode, 0)

        # Pre-existing unrelated UU conflict on app.txt does NOT pollute a clean merge on remove.txt.
        # svn -> worktree injects ONLY distinct non-None `delta.before` blobs (never `after` or adds).
        (svn_dir / "remove.txt").write_bytes(b"clean remove edit\n")
        (svn_dir / "brand_new_svn.txt").write_bytes(b"brand new from svn\n")
        svn(svn_dir, "add", "brand_new_svn.txt")
        with mock_patch("svnwt.git_apply.git", wraps=git) as spy_git:
            clean_other = merge(self.project, "svn", "a", paths=["remove.txt", "brand_new_svn.txt"])
        self.assertEqual(clean_other["status"], "applied")
        self.assertEqual(clean_other["conflicts"], [])
        hash_calls = [c for c in spy_git.call_args_list if "hash-object" in c.args]
        self.assertEqual(len(hash_calls), 1)
        self.assertEqual(hash_calls[0].kwargs["data"], b"remove me\n")

    def test_aa_conflict_unstaged_overlap_delete_modify_and_repeat_conflict_rejection(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) Both sides add same file -> AA conflict (exit code 3).
        (svn_dir / "both.txt").write_bytes(b"from svn\n")
        svn(svn_dir, "add", "both.txt")
        (wt_a / "both.txt").write_bytes(b"from a\n")
        git(wt_a, "add", "both.txt")
        res_aa = self._run_cli("merge", "svn", "a")
        self.assertEqual(res_aa.returncode, EXIT_CONFLICT, res_aa.stderr)
        out_aa = json.loads(res_aa.stdout.decode("ascii"))
        self.assertEqual(out_aa["status"], "conflicted")
        self.assertEqual(out_aa["conflicts"], [{"path": "both.txt", "type": "add_add"}])
        git(wt_a, "rm", "-f", "both.txt")
        svn(svn_dir, "revert", "both.txt")
        (svn_dir / "both.txt").unlink(missing_ok=True)

        # 2) Unstaged overlap on app.txt + clean edit on remove.txt -> formal apply started and failed,
        # so svnwt conservatively reports `incomplete` (never guessing `rejected` from porcelain status) while leaving target untouched.
        (svn_dir / "app.txt").write_bytes(b"first\nsecond-svn\nthird\n")
        (svn_dir / "remove.txt").write_bytes(b"remove-from-svn\n")
        (wt_a / "app.txt").write_bytes(b"first\nunstaged-a\nthird\n")
        before_a = snapshot(wt_a)
        before_porcelain = git(wt_a, "status", "--porcelain")
        res_rej = self._run_cli("merge", "svn", "a", "--path", "app.txt", "--path", "remove.txt")
        self.assertEqual(res_rej.returncode, 1)
        out_rej = json.loads(res_rej.stdout.decode("ascii"))
        self.assertEqual(out_rej["status"], "incomplete")
        self.assertEqual(git(wt_a, "status", "--porcelain"), before_porcelain)
        self.assertEqual(snapshot(wt_a), before_a)
        # Native git stderr must NOT be duplicated in CLI stderr output.
        self.assertEqual(res_rej.stderr.decode("utf-8", "replace").count("does not match index"), 1)

        # 3) delete/modify -> formal git apply fails cleanly (exit code 1, status `incomplete`), target untouched.
        git(wt_a, "checkout", "--", "app.txt")
        svn(svn_dir, "revert", "remove.txt")
        svn(svn_dir, "delete", "remove.txt")
        (wt_a / "remove.txt").write_bytes(b"modified in a\n")
        git(wt_a, "add", "remove.txt")
        git(wt_a, "commit", "-m", "modify remove.txt")
        res_dm = self._run_cli("merge", "svn", "a", "--path", "remove.txt")
        self.assertEqual(res_dm.returncode, 1)
        self.assertEqual(json.loads(res_dm.stdout.decode("ascii"))["status"], "incomplete")
        self.assertEqual((wt_a / "remove.txt").read_bytes(), b"modified in a\n")
        svn(svn_dir, "revert", "remove.txt")

        # 4) Unstaged deletion in target rejected in pre-check for both dry-run and real apply.
        (wt_a / "app.txt").unlink()
        before_del = snapshot(wt_a)
        dry_del = self._run_cli("merge", "svn", "a", "--path", "app.txt", "--dry-run")
        self.assertEqual(dry_del.returncode, 1)
        self.assertEqual(json.loads(dry_del.stdout.decode("ascii"))["status"], "rejected")
        self.assertFalse((wt_a / "app.txt").exists())
        real_del = self._run_cli("merge", "svn", "a", "--path", "app.txt")
        self.assertEqual(real_del.returncode, 1)
        self.assertEqual(json.loads(real_del.stdout.decode("ascii"))["status"], "rejected")
        self.assertEqual(snapshot(wt_a), before_del)

        # 5) Repeating merge onto already-conflicted UU file is caught in pre-check -> `rejected`.
        git(wt_a, "checkout", "--", "app.txt")
        (wt_a / "app.txt").write_bytes(b"first\nconflicting-a\nthird\n")
        git(wt_a, "add", "app.txt")
        self.assertEqual(self._run_cli("merge", "svn", "a", "--path", "app.txt").returncode, EXIT_CONFLICT)
        repeat = self._run_cli("merge", "svn", "a", "--path", "app.txt")
        self.assertEqual(repeat.returncode, 1)
        self.assertEqual(json.loads(repeat.stdout.decode("ascii"))["status"], "rejected")

    def test_post_apply_status_failure_reports_incomplete_never_rejected(self):
        # Once git apply --3way runs and mutates the target, a failure while inspecting
        # final status MUST report `incomplete` (never `rejected`) and preserve affected `files`!
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        (svn_dir / "app.txt").write_bytes(b"written to a\n")

        from svnwt import git_apply as patch_mod
        real_unmerged = patch_mod._git_unmerged_paths
        calls = {"n": 0}

        def fail_second_unmerged(root):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise Error("simulated post-apply git unmerged inspection failure")
            return real_unmerged(root)

        with mock_patch("svnwt.git_apply._git_unmerged_paths", side_effect=fail_second_unmerged):
            res = merge(self.project, "svn", "a")
        self.assertEqual(res["status"], "incomplete")
        self.assertEqual(res["files"], ["app.txt"])
        self.assertIn("simulated post-apply git unmerged inspection failure", res["reason"])
        # Confirm target really was modified by git apply before the status error occurred.
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"written to a\n")

    def test_source_assume_unchanged_explicit_path_and_target_guards_and_dir_case_collision(self):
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

        # Target hidden index flags & parent file obstructions rejected upfront.
        (svn_dir / "app.txt").write_bytes(b"svn edit\n")
        git(wt_a, "update-index", "--skip-worktree", "app.txt")
        rej_sw = merge(self.project, "svn", "a", paths=["app.txt"])
        self.assertEqual(rej_sw["status"], "rejected")
        self.assertIn("skip-worktree", rej_sw["reason"])
        git(wt_a, "update-index", "--no-skip-worktree", "app.txt")

        # Parent path obstructed by regular file in target worktree -> rejected upfront.
        svn(svn_dir, "revert", "app.txt")
        (svn_dir / "parent_obs").mkdir()
        (svn_dir / "parent_obs" / "child.txt").write_bytes(b"inside dir in svn\n")
        svn(svn_dir, "add", "parent_obs")
        (wt_a / "parent_obs").write_bytes(b"plain file in wt\n")
        for dry in (True, False):
            rej_parent = merge(self.project, "svn", "a", paths=["parent_obs/child.txt"], dry_run=dry)
            self.assertEqual(rej_parent["status"], "rejected")
            self.assertIn("parent path is obstructed", rej_parent["reason"])
        (wt_a / "parent_obs").unlink()
        svn(svn_dir, "revert", "-R", "parent_obs")
        (svn_dir / "parent_obs" / "child.txt").unlink()
        (svn_dir / "parent_obs").rmdir()

        # Directory-level case collision (`Folder/a.txt` vs `folder/b.txt`) rejected on case-insensitive target.
        with mock_patch("svnwt.patch.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, "Case-colliding directory paths"):
                _validate_delta_paths(wt_a, ["Folder/a.txt", "folder/b.txt"], is_svn=False)

        # 220 long relative paths (>37,000 chars) chunk safely without WinError 206.
        long_paths = [f"{'d' * 40}/{'s' * 40}/{'p' * 40}/file_{i:04d}_{'x' * 35}.txt" for i in range(220)]
        flagged, missing = _find_hidden_index_targets(wt_a, long_paths)
        self.assertEqual(flagged, [])
        self.assertEqual(missing, [])

    def test_target_directory_obstruction_rejected_before_git_ls_files_and_lock_release_preserves_rejected(self):
        # P1-2 regression: target worktree has directory `foo/` (including tracked binary `foo/binary.dat` or text/untracked)
        # and incoming `svn -> wt` adds file `foo` -> MUST reject upfront as directory obstruction BEFORE `git ls-files`!
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        (svn_dir / "foo").write_bytes(b"incoming file named foo\n")
        svn(svn_dir, "add", "foo")

        # Case 1: target worktree has directory `foo/` containing a tracked binary file `foo/binary.dat`.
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

        # Case 2: target worktree has directory `foo/` containing untracked + tracked text files only.
        git(wt_a, "rm", "foo/binary.dat")
        (wt_a / "foo").mkdir(exist_ok=True)
        (wt_a / "foo" / "tracked.txt").write_bytes(b"tracked text\n")
        git(wt_a, "add", "foo/tracked.txt")
        git(wt_a, "commit", "-m", "replace with text inside foo")
        (wt_a / "foo" / "untracked.txt").write_bytes(b"untracked text\n")

        before_txt_dir = snapshot(wt_a)
        for dry in (True, False):
            res_txt = merge(self.project, "svn", "a", dry_run=dry)
            self.assertEqual(res_txt["status"], "rejected")
            self.assertIn("obstructed by a directory", res_txt["reason"])
        self.assertEqual(snapshot(wt_a), before_txt_dir)

    def test_scan_dir_case_map_fails_closed_on_permission_error_and_ignores_missing(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        # Missing directory and regular file return empty map cleanly.
        self.assertEqual(_scan_dir_case_map(wt_a / "no_such_dir", {}), {})
        self.assertEqual(_scan_dir_case_map(wt_a / "app.txt", {}), {})

        # PermissionError from os.scandir MUST fail closed with Error (never silently return {}).
        with mock_patch("svnwt.files.os.scandir", side_effect=PermissionError("access denied")):
            with self.assertRaisesRegex(Error, r"Cannot inspect directory for case collisions.*access denied"):
                _scan_dir_case_map(wt_a, {})

        # End-to-end merge("svn", "a") on case-insensitive target also fails closed on PermissionError.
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
        self.assertEqual(self._run_cli("merge", "svn", "b").returncode, EXIT_CONFLICT)
        svn(svn_dir, "revert", "app.txt")
        (wt_b / "remove.txt").write_bytes(b"clean b edit\n")
        with self.assertRaisesRegex(Error, "Unmerged Git paths"):
            extract(self.project, "b")
        ok = merge(self.project, "b", "svn", paths=["remove.txt"])
        self.assertEqual(ok["status"], "applied")
        self.assertEqual((svn_dir / "remove.txt").read_bytes(), b"clean b edit\n")

    def test_git_target_binary_or_non_utf8_affected_file_rejected_while_unrelated_binary_allowed(self):
        wt_a = self.initialize()
        svn_dir = self.project.config.svn_path

        (svn_dir / "app.txt").write_bytes(b"first\nfrom-svn\nthird\n")

        # 1) Binary NUL bytes on disk at affected target path -> rejected before writing (dry-run & formal).
        (wt_a / "app.txt").write_bytes(b"bin\x00data\n")
        before_bin = snapshot(wt_a)
        for dry in (True, False):
            res_m = merge(self.project, "svn", "a", dry_run=dry)
            self.assertEqual(res_m["status"], "rejected")
            self.assertIn("Binary", res_m["reason"])
        self.assertEqual(snapshot(wt_a), before_bin)

        # 2) Invalid UTF-8 bytes on disk at affected target path -> rejected before writing.
        (wt_a / "app.txt").write_bytes(b"\xff\xfe\xfd\n")
        before_utf8 = snapshot(wt_a)
        res_utf8 = merge(self.project, "svn", "a")
        self.assertEqual(res_utf8["status"], "rejected")
        self.assertIn("UTF-8", res_utf8["reason"])
        self.assertEqual(snapshot(wt_a), before_utf8)

        # 3) Binary blob staged in target index while working tree file is valid text -> rejected before writing.
        (wt_a / "app.txt").write_bytes(b"staged\x00binary\n")
        git(wt_a, "add", "app.txt")
        (wt_a / "app.txt").write_bytes(b"first\nsecond\nthird\n")
        before_staged = snapshot(wt_a)
        res_staged = merge(self.project, "svn", "a")
        self.assertEqual(res_staged["status"], "rejected")
        self.assertIn("Binary", res_staged["reason"])
        self.assertEqual(snapshot(wt_a), before_staged)

        # 4) Unrelated binary file (binary.dat) in target worktree does NOT interfere with merging app.txt.
        git(wt_a, "reset", "--hard", "HEAD")
        (wt_a / "binary.dat").write_bytes(b"\x00\x01\x02\x03modified-binary")
        res_ok = merge(self.project, "svn", "a")
        self.assertEqual(res_ok["status"], "applied")
        self.assertEqual((wt_a / "app.txt").read_bytes(), b"first\nfrom-svn\nthird\n")
        self.assertEqual((wt_a / "binary.dat").read_bytes(), b"\x00\x01\x02\x03modified-binary")

    def test_git_target_clean_dir_case_collision_and_zero_full_git_status_calls(self):
        # 1) Clean committed `Folder/keep.txt` in target worktree + incoming `folder/new.txt` from SVN MUST reject upfront
        #    on case-insensitive targets (never polluting .git/index with split-case directories!).
        # 2) Git merge runs ZERO `git status` commands.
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
        # Index contains only Folder/keep.txt (no split-case folder/new.txt!).
        tracked = {p.decode("utf-8") for p in git(wt_a, "ls-files", "-z").split(b"\0") if p}
        self.assertIn("Folder/keep.txt", tracked)
        self.assertNotIn("folder/new.txt", tracked)

        # Even when disk dir is renamed to lowercase `folder` while .git/index still records
        # `Folder/keep.txt` (`git status` empty on Windows), incoming `folder/new.txt` MUST still reject upfront!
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

        # Verify clean Git merge invokes zero `git status` commands.
        (svn_dir / "app.txt").write_bytes(b"first\nno-status-scan\nthird\n")
        git_subcommands = []
        real_git = git

        def spy_git(cwd, *args, **kwargs):
            if args:
                git_subcommands.append(args[0])
            return real_git(cwd, *args, **kwargs)

        with mock_patch("svnwt.git_apply.git", side_effect=spy_git):
            ok_res = merge(self.project, "svn", "a", paths=["app.txt"])
        self.assertEqual(ok_res["status"], "applied")
        self.assertNotIn("status", git_subcommands)


if __name__ == "__main__":
    unittest.main()
