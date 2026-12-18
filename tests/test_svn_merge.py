from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.cli import _cli_prefix, _quote_cli_arg, main as cli_main
from svnwt.config import is_link
from svnwt.patch import merge
from svnwt.process import Error, git, svn, svn_capture
from svnwt.project import Project
from svnwt import svn as svn_api
from svnwt.svn_merge import _merge_env

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot


class MergeLocaleTests(unittest.TestCase):
    def test_english_notifications_preserve_posix_filename_encoding(self):
        for env, expected in (
            ({"LC_ALL": "C.UTF-8", "LANG": "C"}, "C.UTF-8"),
            ({"LC_CTYPE": "en_US.UTF-8", "LANG": "C"}, "en_US.UTF-8"),
            ({"LANG": "en_US.UTF-8", "LANGUAGE": "fr"}, "en_US.UTF-8"),
        ):
            with self.subTest(env=env), mock_patch("svnwt.svn_merge.os") as system:
                system.name = "posix"
                system.environ = env
                overrides = _merge_env()
                self.assertFalse(overrides["LC_ALL"])
                self.assertEqual(overrides["LC_CTYPE"], expected)
                self.assertEqual(overrides["LC_MESSAGES"], "C")
                self.assertEqual(overrides["LANGUAGE"], "C")


class SvnMergeTests(SvnwtTestCase):
    def _run_cli(self, *args, env=None):
        return subprocess.run(
            [sys.executable, "-m", "svnwt", "-C", str(self.project_root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )

    def test_single_root_add_new_dir_dry_run_and_mixed_conflict_dry_run(self):
        """P0: pure root add guarantees r1/r2; brand-new dir dry-run avoids E155010 and preserves conflict detection."""
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) P0: Single root-level added file only (no existing dirs or modified files -> payload/ guarantees r1 & r2).
        (wt / "root_only.txt").write_bytes(b"hello root\n")
        git(wt, "add", "root_only.txt")
        git(wt, "commit", "-m", "root add only")

        before = snapshot(svn_dir)
        dry_root = self._run_cli("merge", "a", "svn", "--dry-run")
        self.assertEqual(dry_root.returncode, 0, dry_root.stderr)
        dry_root_json = json.loads(dry_root.stdout.decode("ascii"))
        self.assertEqual(dry_root_json["status"], "applied")
        self.assertTrue(dry_root_json["dry_run"])
        self.assertEqual(snapshot(svn_dir), before)

        res_root = self._run_cli("merge", "a", "svn")
        self.assertEqual(res_root.returncode, 0, res_root.stderr)
        self.assertEqual(json.loads(res_root.stdout.decode("ascii"))["status"], "applied")
        self.assertEqual((svn_dir / "root_only.txt").read_bytes(), b"hello root\n")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["root_only.txt"]["item"], "added")
        svn(svn_dir, "revert", "root_only.txt")
        (svn_dir / "root_only.txt").unlink()
        git(wt, "reset", "--hard", "HEAD~1")

        # 2) P0: Brand-new directory add only -> dry-run succeeds cleanly (no E155010) with zero writes!
        (wt / "brandnew" / "sub").mkdir(parents=True)
        (wt / "brandnew" / "sub" / "leaf.txt").write_bytes(b"new dir file\n")
        git(wt, "add", "brandnew/sub/leaf.txt")
        git(wt, "commit", "-m", "brandnew dir add")

        before_dir = snapshot(svn_dir)
        dry_dir = self._run_cli("merge", "a", "svn", "--dry-run")
        self.assertEqual(dry_dir.returncode, 0, dry_dir.stderr)
        dry_dir_json = json.loads(dry_dir.stdout.decode("ascii"))
        self.assertEqual(dry_dir_json["status"], "applied")
        self.assertEqual(dry_dir_json["files"], ["brandnew/sub/leaf.txt"])
        self.assertEqual(snapshot(svn_dir), before_dir)
        self.assertFalse((svn_dir / "brandnew").exists())

        # 3) P0: Brand-new directory add MIXED with existing-file text conflict -> dry-run predicts conflict (exit 3)!
        (wt / "app.txt").write_bytes(b"first\nfrom-wt\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "conflict edit alongside new dir")
        (svn_dir / "app.txt").write_bytes(b"first\nfrom-svn\nthird\n")

        before_mixed = snapshot(svn_dir)
        dry_mix = self._run_cli("merge", "a", "svn", "--dry-run")
        self.assertEqual(dry_mix.returncode, 3, dry_mix.stdout + dry_mix.stderr)
        dry_mix_json = json.loads(dry_mix.stdout.decode("ascii"))
        self.assertEqual(dry_mix_json["status"], "conflicted")
        self.assertTrue(dry_mix_json["dry_run"])
        self.assertEqual(dry_mix_json["conflicts"], [{"path": "app.txt", "type": "content"}])
        self.assertEqual(snapshot(svn_dir), before_mixed)
        self.assertFalse((svn_dir / "brandnew").exists())
        # Dry-run stderr must clearly say predicted conflict and NOT tell the user to run `svn resolve`.
        stderr_mix = dry_mix.stderr.decode("utf-8", "replace")
        self.assertIn("predicted 1 native SVN conflict", stderr_mix)
        self.assertNotIn("svn resolve", stderr_mix)

        # Formal merge applies brandnew/sub/leaf.txt cleanly AND registers native SVN C conflict on app.txt!
        res_mix = self._run_cli("merge", "a", "svn")
        self.assertEqual(res_mix.returncode, 3, res_mix.stdout + res_mix.stderr)
        mix_json = json.loads(res_mix.stdout.decode("ascii"))
        self.assertEqual(mix_json["status"], "conflicted")
        self.assertEqual(mix_json["conflicts"], [{"path": "app.txt", "type": "content"}])
        self.assertEqual((svn_dir / "brandnew" / "sub" / "leaf.txt").read_bytes(), b"new dir file\n")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["app.txt"]["item"], "conflicted")
        # Zero temporary merge repos remain in .svnwt/.
        self.assertEqual(list(self.project.meta.glob("svnmerge-*")), [])
        self.assertFalse((self.project.meta / "merge-deltas").exists())

    def test_true_3way_merge_native_svn_conflict_commit_block_resolve_and_no_mergeinfo(self):
        """Rows 4-6: clean apply, near-line 3-way merge (G), native C conflict (exit 3), commit block, post-cleanup resolve."""
        (self.seed / "near.txt").write_bytes(b"l1\nl2\nl3\nl4\nl5\n")
        (self.seed / "crlf.txt").write_bytes(b"r1\r\nr2\r\nr3\r\n")
        (self.seed / "onlydir").mkdir()
        (self.seed / "onlydir" / "last.txt").write_bytes(b"last\n")
        (self.seed / " lone.txt").write_bytes(b"top\nmid\nbot\n")
        svn(self.seed, "add", "near.txt", "crlf.txt", "onlydir", " lone.txt")
        svn(self.seed, "commit", "-m", "seed 3way and empty-dir files")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Near-line edits: SVN edits line 1, worktree edits line 3 (within 3-line patch context -> svn patch would reject!).
        (svn_dir / "near.txt").write_bytes(b"l1-svn\nl2\nl3\nl4\nl5\n")
        (svn_dir / "app.txt").write_bytes(b"first\nsvn-conflict\nthird\n")
        (svn_dir / " lone.txt").write_bytes(b"top\nsvn-space\nbot\n")

        (wt / "near.txt").write_bytes(b"l1\nl2\nl3-wt\nl4\nl5\n")
        (wt / "crlf.txt").write_bytes(b"r1\r\nr2-wt\r\nr3\r\n")
        (wt / "app.txt").write_bytes(b"first\nwt-conflict\nthird\n")
        (wt / " lone.txt").write_bytes(b"top\nwt-space\nbot\n")
        (wt / "onlydir" / "last.txt").unlink()
        (wt / "dir@1").mkdir()
        (wt / "dir@1" / "file@2.txt").write_bytes(b"at-file\n")
        (wt / "libs" / "lib.txt").write_bytes(b"ext-clean\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "3way, conflict, delete last file, external")

        res = self._run_cli("merge", "a", "svn")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        out = json.loads(res.stdout.decode("ascii"))
        self.assertEqual(out["status"], "conflicted")
        self.assertEqual(
            out["conflicts"],
            [{"path": " lone.txt", "type": "content"}, {"path": "app.txt", "type": "content"}],
        )
        self.assertEqual({g["path"]: g["status"] for g in out["groups"]}, {".": "conflicted", "libs": "applied"})

        # True 3-way merge succeeded on near.txt!
        self.assertEqual((svn_dir / "near.txt").read_bytes(), b"l1-svn\nl2\nl3-wt\nl4\nl5\n")
        self.assertEqual((svn_dir / "crlf.txt").read_bytes(), b"r1\r\nr2-wt\r\nr3\r\n")
        self.assertEqual((svn_dir / "dir@1" / "file@2.txt").read_bytes(), b"at-file\n")
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"ext-clean\n")
        # Deleting the last file inside onlydir/ keeps onlydir/ intact (unlike svn patch!).
        self.assertFalse((svn_dir / "onlydir" / "last.txt").exists())
        self.assertTrue((svn_dir / "onlydir").is_dir())
        self.assertEqual(svn_api.wc_status_map(svn_dir)["onlydir/last.txt"]["item"], "deleted")
        self.assertNotIn("onlydir", svn_api.wc_status_map(svn_dir))

        # No svn:mergeinfo pollution on main WC or external WC.
        for wc in (svn_dir, svn_dir / "libs"):
            prop = svn_capture(wc, "propget", "svn:mergeinfo", ".")
            self.assertNotEqual(prop.returncode, 0)

        # Native SVN commit is HARD BLOCKED while conflicts exist (even after temp repo is deleted!).
        self.assertEqual(list(self.project.meta.glob("svnmerge-*")), [])
        commit_res = svn_capture(svn_dir, "commit", "-m", "must fail")
        self.assertNotEqual(commit_res.returncode, 0)
        self.assertIn(b"E155015", commit_res.stderr)

        # Native `svn resolve --accept=theirs-full` and `mine-full` work cleanly after temp repo is gone!
        svn(svn_dir, "resolve", "--accept=theirs-full", "app.txt")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nwt-conflict\nthird\n")
        svn(svn_dir, "resolve", "--accept=mine-full", "--", " lone.txt@")
        self.assertEqual((svn_dir / " lone.txt").read_bytes(), b"top\nsvn-space\nbot\n")

    def test_unversioned_parent_dir_and_add_vs_add_preversioning_and_revert_roundtrip(self):
        """P0 + Rows 1-3: unversioned parent dir mixing preversion_merge, preversion_same, merge_add, and untracked sibling."""
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Worktree adds 4 files under `udir/` plus 2 files matching existing versioned files.
        (wt / "udir").mkdir()
        (wt / "udir" / "new.txt").write_bytes(b"brand new in udir\n")
        (wt / "udir" / "same.txt").write_bytes(b"identical content\n")
        (wt / "udir" / "diff.txt").write_bytes(b"wt diff content\n")
        (wt / "udir" / "empty_local.txt").write_bytes(b"filled by wt\n")
        (wt / "ver_same.txt").write_bytes(b"already same\n")
        (wt / "ver_diff.txt").write_bytes(b"wt ver diff\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "udir mixed adds and versioned add-vs-add")

        # Seed remote SVN with ver_same.txt and ver_diff.txt (committed after baseline) and update WC.
        (self.seed / "ver_same.txt").write_bytes(b"already same\n")
        (self.seed / "ver_diff.txt").write_bytes(b"svn ver diff\n")
        svn(self.seed, "add", "ver_same.txt", "ver_diff.txt")
        svn(self.seed, "commit", "-m", "remote add-vs-add")
        svn(svn_dir, "update")

        # Create unversioned `udir/` with same.txt, diff.txt, empty_local.txt, and an unrelated sibling keep.txt!
        (svn_dir / "udir").mkdir()
        (svn_dir / "udir" / "keep.txt").write_bytes(b"untouched untracked sibling\n")
        (svn_dir / "udir" / "same.txt").write_bytes(b"identical content\n")
        (svn_dir / "udir" / "diff.txt").write_bytes(b"local unversioned content\n")
        (svn_dir / "udir" / "empty_local.txt").write_bytes(b"")

        # 1) --dry-run predicts BOTH add_add conflicts without touching `udir` or adding anything to SVN!
        before = snapshot(svn_dir)
        dry = self._run_cli("merge", "a", "svn", "--dry-run")
        self.assertEqual(dry.returncode, 3, dry.stdout + dry.stderr)
        dry_json = json.loads(dry.stdout.decode("ascii"))
        self.assertEqual(dry_json["status"], "conflicted")
        self.assertEqual(
            dry_json["conflicts"],
            [
                {"path": "udir/diff.txt", "type": "add_add"},
                {"path": "ver_diff.txt", "type": "add_add"},
            ],
        )
        self.assertEqual(snapshot(svn_dir), before)
        self.assertEqual(svn_api.wc_status_map(svn_dir)["udir"]["item"], "unversioned")

        # 2) Formal merge versions udir (--depth=empty), adds new.txt & same.txt, fills empty_local.txt,
        #    turns diff.txt & ver_diff.txt into native SVN C conflicts, and keeps udir/keep.txt unversioned!
        res = self._run_cli("merge", "a", "svn")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        out = json.loads(res.stdout.decode("ascii"))
        self.assertEqual(out["status"], "conflicted")
        self.assertEqual(
            out["conflicts"],
            [
                {"path": "udir/diff.txt", "type": "add_add"},
                {"path": "ver_diff.txt", "type": "add_add"},
            ],
        )
        smap = svn_api.wc_status_map(svn_dir)
        self.assertEqual(smap["udir"]["item"], "added")
        self.assertEqual(smap["udir/new.txt"]["item"], "added")
        self.assertEqual(smap["udir/same.txt"]["item"], "added")
        self.assertEqual(smap["udir/empty_local.txt"]["item"], "added")
        self.assertEqual(smap["udir/diff.txt"]["item"], "conflicted")
        self.assertEqual(smap["udir/keep.txt"]["item"], "unversioned")
        self.assertEqual(smap["ver_diff.txt"]["item"], "conflicted")
        self.assertNotIn("ver_same.txt", smap)

        self.assertEqual((svn_dir / "udir" / "new.txt").read_bytes(), b"brand new in udir\n")
        self.assertEqual((svn_dir / "udir" / "same.txt").read_bytes(), b"identical content\n")
        self.assertEqual((svn_dir / "udir" / "empty_local.txt").read_bytes(), b"filled by wt\n")
        self.assertEqual((svn_dir / "udir" / "keep.txt").read_bytes(), b"untouched untracked sibling\n")

        # 3) Reversible undo: mine-full + svn revert restores original unversioned file byte-for-byte as `?`!
        svn(svn_dir, "resolve", "--accept=mine-full", "udir/diff.txt")
        svn(svn_dir, "revert", "udir/diff.txt")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["udir/diff.txt"]["item"], "unversioned")
        self.assertEqual((svn_dir / "udir" / "diff.txt").read_bytes(), b"local unversioned content\n")

        # Resolving ver_diff.txt to theirs-full yields exact worktree content without temp repo.
        svn(svn_dir, "resolve", "--accept=theirs-full", "ver_diff.txt")
        self.assertEqual((svn_dir / "ver_diff.txt").read_bytes(), b"wt ver diff\n")

    def test_structural_conflicts_warn_upfront_and_force_resolves_safely(self):
        """Delete vs Edit, Edit vs Delete (remote/D/D-ancestor/!-ancestor), and empty-add-onto-nonempty."""
        (self.seed / "deldir").mkdir()
        (self.seed / "deldir" / "a.txt").write_bytes(b"dir a\n")
        (self.seed / "deldir" / "sibling.txt").write_bytes(b"dir sibling\n")
        (self.seed / "missdir").mkdir()
        (self.seed / "missdir" / "m.txt").write_bytes(b"miss m\n")
        (self.seed / "missdir" / "other.txt").write_bytes(b"miss other\n")
        (self.seed / "remote_del.txt").write_bytes(b"remote base\n")
        (self.seed / "edit_unver.txt").write_bytes(b"eu base\n")
        svn(self.seed, "add", "deldir", "missdir", "remote_del.txt", "edit_unver.txt")
        svn(self.seed, "commit", "-m", "seed structural cases")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Worktree edits/deletes/adds:
        # 1) Delete remove.txt (SVN modifies -> Delete vs Edit)
        # 2) Edit remote_del.txt (SVN remote deletes -> Edit vs Delete)
        # 3) Edit deldir/a.txt (SVN deletes deldir -> D ancestor + D target)
        # 4) Edit missdir/m.txt (SVN removes missdir -> ! ancestor + ! target)
        # 5) Edit edit_unver.txt (SVN remote deletes + user creates unversioned file -> Edit vs Unversioned)
        # 6) Add empty_over.txt as 0 bytes (SVN already has non-empty -> empty_add_onto_nonempty)
        # 7) Clean edit app.txt (must NOT be written when normal mode rejects!)
        (wt / "remove.txt").unlink()
        (wt / "remote_del.txt").write_bytes(b"wt edited deleted file\n")
        (wt / "deldir" / "a.txt").write_bytes(b"wt edited in deldir\n")
        (wt / "missdir" / "m.txt").write_bytes(b"wt edited in missdir\n")
        (wt / "edit_unver.txt").write_bytes(b"wt edited vs unver\n")
        (wt / "empty_over.txt").write_bytes(b"")
        (wt / "app.txt").write_bytes(b"first\nclean-wt\nthird\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "structural conflict set")

        # Set up target SVN states:
        svn(self.seed, "delete", "remote_del.txt", "edit_unver.txt")
        (self.seed / "empty_over.txt").write_bytes(b"non-empty target\n")
        svn(self.seed, "add", "empty_over.txt")
        svn(self.seed, "commit", "-m", "remote deletions and empty_over")
        svn(svn_dir, "update")

        (svn_dir / "remove.txt").write_bytes(b"precious local svn edit\n")
        svn(svn_dir, "delete", "deldir")
        shutil.rmtree(svn_dir / "missdir")
        (svn_dir / "edit_unver.txt").write_bytes(b"local unversioned replacement\n")

        # Normal mode (both --dry-run and formal): ENTIRE batch rejected upfront with zero writes and full warnings!
        before = snapshot(svn_dir)
        for flag in (["--dry-run"], []):
            res = self._run_cli("merge", "a", "svn", *flag)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            out = json.loads(res.stdout.decode("ascii"))
            self.assertEqual(out["status"], "rejected")
            self.assertFalse(out["force"])
            self.assertEqual(out["forced"], [])
            warning_kinds = {(w["path"], w["kind"]) for w in out["warnings"]}
            self.assertIn(("remove.txt", "delete_vs_edit"), warning_kinds)
            self.assertIn(("remote_del.txt", "edit_vs_delete"), warning_kinds)
            self.assertIn(("deldir", "scheduled_deleted_ancestor"), warning_kinds)
            self.assertIn(("missdir", "missing_ancestor_directory"), warning_kinds)
            self.assertIn(("edit_unver.txt", "edit_vs_unversioned"), warning_kinds)
            self.assertIn(("empty_over.txt", "empty_add_onto_nonempty"), warning_kinds)
            self.assertIn("--force", res.stderr.decode("utf-8", "replace"))
            self.assertEqual(snapshot(svn_dir), before)

        # --dry-run --force plans all forced actions and predicts edit_unver.txt conflict with ZERO writes!
        dry_f = self._run_cli("merge", "a", "svn", "--dry-run", "--force")
        self.assertEqual(dry_f.returncode, 3, dry_f.stdout + dry_f.stderr)
        dry_f_out = json.loads(dry_f.stdout.decode("ascii"))
        self.assertTrue(dry_f_out["force"])
        self.assertEqual(dry_f_out["status"], "conflicted")
        self.assertEqual(dry_f_out["conflicts"], [{"path": "edit_unver.txt", "type": "add_add"}])
        self.assertTrue(any(f["path"] == "remove.txt" and f["action"] == "delete_vs_edit" for f in dry_f_out["forced"]))
        self.assertEqual(snapshot(svn_dir), before)

        # Formal --force resolves every structural conflict, preserves sibling D/! states, and keeps native C on edit_unver.txt!
        res_f = self._run_cli("merge", "a", "svn", "--force")
        self.assertEqual(res_f.returncode, 3, res_f.stdout + res_f.stderr)
        out_f = json.loads(res_f.stdout.decode("ascii"))
        self.assertTrue(out_f["force"])
        self.assertEqual(out_f["status"], "conflicted")
        self.assertEqual(out_f["conflicts"], [{"path": "edit_unver.txt", "type": "add_add"}])
        forced_map = {(f["path"], f["action"]) for f in out_f["forced"]}
        self.assertIn(("remove.txt", "delete_vs_edit"), forced_map)
        self.assertIn(("remote_del.txt", "edit_vs_delete_add"), forced_map)
        self.assertIn(("deldir", "revert_deleted_ancestor"), forced_map)
        self.assertIn(("missdir", "revert_missing_ancestor"), forced_map)
        self.assertIn(("empty_over.txt", "truncate_empty_add"), forced_map)

        smap = svn_api.wc_status_map(svn_dir)
        self.assertFalse((svn_dir / "remove.txt").exists())
        self.assertEqual(smap["remove.txt"]["item"], "deleted")
        self.assertEqual((svn_dir / "remote_del.txt").read_bytes(), b"wt edited deleted file\n")
        self.assertEqual(smap["remote_del.txt"]["item"], "added")
        self.assertEqual((svn_dir / "deldir" / "a.txt").read_bytes(), b"wt edited in deldir\n")
        # Shallow revert of deldir preserved sibling.txt's scheduled deletion!
        self.assertEqual(smap["deldir/sibling.txt"]["item"], "deleted")
        self.assertEqual((svn_dir / "missdir" / "m.txt").read_bytes(), b"wt edited in missdir\n")
        # Shallow revert of missdir preserved other.txt's missing state!
        self.assertEqual(smap["missdir/other.txt"]["item"], "missing")
        self.assertEqual((svn_dir / "empty_over.txt").read_bytes(), b"")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nclean-wt\nthird\n")
        self.assertEqual(smap["edit_unver.txt"]["item"], "conflicted")

    def test_force_type_obstruction_strict_nested_vcs_junction_collateral_and_ancestor_file(self):
        """P0-3: strict dir check rejects root .git file & junctions; previews collateral & records actual obstacle path."""
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Commit obsdir/ and file_anc in remote SVN AFTER baseline and update target WC so target has type obstructions
        # while worktree adds plain file `obsdir` and `file_anc/child.txt` (single-delta-batch valid!).
        (self.seed / "obsdir").mkdir()
        (self.seed / "obsdir" / "tracked.txt").write_bytes(b"tracked\n")
        (self.seed / "file_anc").write_bytes(b"i was a file\n")
        svn(self.seed, "add", "obsdir", "file_anc")
        svn(self.seed, "commit", "-m", "remote obsdir and file_anc")
        svn(svn_dir, "update")

        (wt / "obsdir").write_bytes(b"obsdir is now a file\n")
        (wt / "file_anc").mkdir()
        (wt / "file_anc" / "child.txt").write_bytes(b"child inside replaced file\n")
        git(wt, "add", "obsdir", "file_anc/child.txt")
        git(wt, "commit", "-m", "add obsdir file and file_anc/child.txt")

        # 1) P0-3: Root `.git` regular file (Git linked worktree!) inside obstructing dir MUST be hard rejected even with --force!
        (svn_dir / "obsdir" / ".git").write_bytes(b"gitdir: /some/linked/worktree\n")
        before_git = snapshot(svn_dir)
        res_git = self._run_cli("merge", "a", "svn", "--path", "obsdir", "--force")
        self.assertEqual(res_git.returncode, 1)
        out_git = json.loads(res_git.stdout.decode("ascii"))
        self.assertEqual(out_git["status"], "rejected")
        self.assertIn("nested version-control metadata", out_git["reason"])
        self.assertEqual(snapshot(svn_dir), before_git)
        (svn_dir / "obsdir" / ".git").unlink()

        # 2) P0-3: Directory link/junction inside obstructing dir MUST be hard rejected even with --force!
        link_sub = svn_dir / "obsdir" / "sub_link"
        outside_target = self.root / "outside_dir"
        outside_target.mkdir()
        (outside_target / "precious.txt").write_bytes(b"precious outside\n")
        created_link = False
        if os.name == "nt":
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_sub), str(outside_target)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            created_link = mk.returncode == 0
        else:
            try:
                link_sub.symlink_to(outside_target)
                created_link = True
            except OSError:
                created_link = False
        # Exercise the real junction detector whenever the platform allows it.
        link_check = nullcontext()
        if not created_link:
            link_sub.mkdir()
            link_check = mock_patch("svnwt.files.is_link", side_effect=lambda p: p == link_sub or is_link(p))
        try:
            with link_check, self.assertRaisesRegex(Error, "symbolic link or junction"):
                merge(self.project, "a", "svn", paths=["obsdir"], force=True)
            self.assertTrue(link_sub.is_dir())
            self.assertEqual((outside_target / "precious.txt").read_bytes(), b"precious outside\n")
        finally:
            if created_link and os.name != "nt":
                link_sub.unlink()
            elif link_sub.exists() or os.path.islink(link_sub):
                os.rmdir(link_sub)

        # 3) Untracked & ignored siblings inside obsdir: normal mode & --dry-run --force clearly report collateral files!
        (svn_dir / "obsdir" / "untracked.txt").write_bytes(b"untracked sibling\n")
        (svn_dir / "obsdir" / "ignored.tmp").write_bytes(b"ignored sibling\n")
        svn(svn_dir, "propset", "svn:ignore", "*.tmp\n", "obsdir")
        # Directory property on obsdir must ALSO block force deletion!
        with self.assertRaisesRegex(Error, "local property changes|properties are unsupported"):
            merge(self.project, "a", "svn", paths=["obsdir"], force=True)
        svn(svn_dir, "revert", "obsdir")

        res_warn = self._run_cli("merge", "a", "svn", "--path", "obsdir")
        self.assertEqual(res_warn.returncode, 1)
        out_warn = json.loads(res_warn.stdout.decode("ascii"))
        self.assertEqual(out_warn["status"], "rejected")
        self.assertIn("3 file(s) inside", out_warn["warnings"][0]["message"])

        dry_obs = self._run_cli("merge", "a", "svn", "--path", "obsdir", "--dry-run", "--force")
        self.assertEqual(dry_obs.returncode, 0, dry_obs.stderr)
        dry_obs_out = json.loads(dry_obs.stdout.decode("ascii"))
        self.assertEqual(dry_obs_out["forced"][0]["path"], "obsdir")
        self.assertEqual(dry_obs_out["forced"][0]["action"], "replace_dir_with_file")
        self.assertIn("3 file(s)", dry_obs_out["forced"][0]["detail"])
        self.assertTrue((svn_dir / "obsdir").is_dir())

        # Formal --force replaces obsdir with file (`R`)!
        ok_obs = self._run_cli("merge", "a", "svn", "--path", "obsdir", "--force")
        self.assertEqual(ok_obs.returncode, 0, ok_obs.stdout + ok_obs.stderr)
        ok_obs_out = json.loads(ok_obs.stdout.decode("ascii"))
        self.assertEqual(ok_obs_out["status"], "applied")
        self.assertTrue((svn_dir / "obsdir").is_file())
        self.assertEqual((svn_dir / "obsdir").read_bytes(), b"obsdir is now a file\n")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["obsdir"]["item"], "replaced")

        # 4) P0-3: `--path file_anc/child.txt --force` records actual obstructing ancestor `file_anc` in `forced`!
        warn_anc = self._run_cli("merge", "a", "svn", "--path", "file_anc/child.txt")
        self.assertEqual(warn_anc.returncode, 1)
        warn_anc_out = json.loads(warn_anc.stdout.decode("ascii"))
        self.assertEqual(warn_anc_out["warnings"][0]["path"], "file_anc")

        ok_anc = self._run_cli("merge", "a", "svn", "--path", "file_anc/child.txt", "--force")
        self.assertEqual(ok_anc.returncode, 0, ok_anc.stdout + ok_anc.stderr)
        ok_anc_out = json.loads(ok_anc.stdout.decode("ascii"))
        self.assertEqual(ok_anc_out["status"], "applied")
        self.assertEqual(ok_anc_out["forced"][0]["path"], "file_anc")
        self.assertEqual(ok_anc_out["forced"][0]["action"], "replace_file_with_dir")
        self.assertEqual((svn_dir / "file_anc" / "child.txt").read_bytes(), b"child inside replaced file\n")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["file_anc"]["item"], "replaced")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["file_anc/child.txt"]["item"], "added")

    def test_auto_props_isolation_base_props_keep_local_sparse_wc_noop_and_partial_forced_error(self):
        """P1-1..P1-4: auto-props isolation, D BASE props, keep-local edit, sparse WC, already-equal target, mid-force error."""
        (self.seed / "keep.txt").write_bytes(b"keep base\n")
        (self.seed / "prop_d.txt").write_bytes(b"prop base\n")
        (self.seed / "ex.txt").write_bytes(b"excluded base\n")
        (self.seed / "sparsedir").mkdir()
        (self.seed / "sparsedir" / "inner.txt").write_bytes(b"inner base\n")
        svn(self.seed, "add", "keep.txt", "prop_d.txt", "ex.txt", "sparsedir")
        svn(self.seed, "propset", "svn:auto-props", "*.txt = svn:eol-style=native;svn:keywords=Id\n", ".")
        svn(self.seed, "propset", "custom", "precious", "prop_d.txt")
        svn(self.seed, "commit", "-m", "seed p1 edge cases")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) P1-1: Hostile client auto-props + inherited svn:auto-props MUST NOT attach properties on merge_add or preversion!
        cfg_dir = self.root / "svn-auto-cfg"
        cfg_dir.mkdir()
        (cfg_dir / "config").write_text(
            "[miscellany]\nenable-auto-props = yes\n[auto-props]\n*.txt = svn:eol-style=native;svn:keywords=Id\n",
            encoding="utf-8",
        )
        (wt / "auto_new.txt").write_bytes(b"new with auto props\n")
        (wt / "auto_pre.txt").write_bytes(b"preversion with auto props\n")
        git(wt, "add", "auto_new.txt", "auto_pre.txt")
        git(wt, "commit", "-m", "auto-props test")
        (svn_dir / "auto_pre.txt").write_bytes(b"preversion with auto props\n")

        env_auto = {**os.environ, "SVNWT_SVN_CONFIG_DIR": str(cfg_dir)}
        res_auto = self._run_cli("merge", "a", "svn", "--path", "auto_new.txt", "--path", "auto_pre.txt", env=env_auto)
        self.assertEqual(res_auto.returncode, 0, res_auto.stdout + res_auto.stderr)
        for name in ("auto_new.txt", "auto_pre.txt"):
            pl = svn_api.xml(svn_dir, "proplist", str(svn_dir / name) + "@")
            self.assertIsNone(pl.find(".//property"), f"Unexpected auto-prop leaked onto {name}")

        # 2) P1-3: Scheduled-deleted `D` file carrying BASE property MUST be hard rejected even with `--force`!
        svn(svn_dir, "delete", "prop_d.txt")
        (wt / "prop_d.txt").write_bytes(b"wt edit prop_d\n")
        git(wt, "add", "prop_d.txt")
        git(wt, "commit", "-m", "edit prop_d")
        for flag in ((), ("--force",)):
            res_prop = self._run_cli("merge", "a", "svn", "--path", "prop_d.txt", *flag)
            self.assertEqual(res_prop.returncode, 1)
            out_prop = json.loads(res_prop.stdout.decode("ascii"))
            self.assertEqual(out_prop["status"], "rejected")
            self.assertIn("propert", out_prop["reason"].lower())

        # 3) P1-2: `svn delete --keep-local` followed by local edit MUST NOT be clobbered by revert under `--force`!
        svn(svn_dir, "delete", "--keep-local", "keep.txt")
        (svn_dir / "keep.txt").write_bytes(b"kept and locally edited\n")
        (wt / "keep.txt").write_bytes(b"wt edited keep\n")
        git(wt, "add", "keep.txt")
        git(wt, "commit", "-m", "edit keep.txt")

        res_kl_warn = self._run_cli("merge", "a", "svn", "--path", "keep.txt")
        self.assertEqual(res_kl_warn.returncode, 1)
        out_kl_warn = json.loads(res_kl_warn.stdout.decode("ascii"))
        self.assertEqual(out_kl_warn["status"], "rejected")
        self.assertEqual(out_kl_warn["warnings"][0]["kind"], "scheduled_deleted_with_local_file")
        self.assertEqual((svn_dir / "keep.txt").read_bytes(), b"kept and locally edited\n")

        res_kl_force = self._run_cli("merge", "a", "svn", "--path", "keep.txt", "--force")
        self.assertEqual(res_kl_force.returncode, 3, res_kl_force.stdout + res_kl_force.stderr)
        out_kl_force = json.loads(res_kl_force.stdout.decode("ascii"))
        self.assertEqual(out_kl_force["status"], "conflicted")
        self.assertEqual(out_kl_force["conflicts"], [{"path": "keep.txt", "type": "content"}])
        # Both kept local edits AND worktree edits survive inside the native SVN conflict!
        conflict_bytes = (svn_dir / "keep.txt").read_bytes()
        self.assertIn(b"kept and locally edited", conflict_bytes)
        self.assertIn(b"wt edited keep", conflict_bytes)
        svn(svn_dir, "resolve", "--accept=mine-full", "keep.txt")
        self.assertEqual((svn_dir / "keep.txt").read_bytes(), b"kept and locally edited\n")

        # 4) P1-2: Sparse WC (`depth=exclude` on file AND `depth=empty` on ancestor dir) hard rejected even with --force!
        svn(svn_dir, "update", "--set-depth", "exclude", "ex.txt")
        svn(svn_dir, "update", "--set-depth", "empty", "sparsedir")
        (wt / "ex.txt").write_bytes(b"wt edit excluded\n")
        (wt / "sparsedir" / "inner.txt").write_bytes(b"wt edit sparse inner\n")
        git(wt, "add", "ex.txt", "sparsedir/inner.txt")
        git(wt, "commit", "-m", "edit sparse paths")
        for target_rel in ("ex.txt", "sparsedir/inner.txt"):
            for flag in ((), ("--force",)):
                res_sp = self._run_cli("merge", "a", "svn", "--path", target_rel, *flag)
                self.assertEqual(res_sp.returncode, 1)
                out_sp = json.loads(res_sp.stdout.decode("ascii"))
                self.assertEqual(out_sp["status"], "rejected")
                self.assertIn("Sparse SVN working copy", out_sp["reason"])

        # 5) P1-4: Target already equals after-image (SVN emits no U/G notice) -> verified as `applied`!
        (wt / "app.txt").write_bytes(b"first\nalready-synced\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "same content edit")
        (svn_dir / "app.txt").write_bytes(b"first\nalready-synced\nthird\n")
        for flag in (("--dry-run",), ()):
            res_eq = self._run_cli("merge", "a", "svn", "--path", "app.txt", *flag)
            self.assertEqual(res_eq.returncode, 0, res_eq.stdout + res_eq.stderr)
            self.assertEqual(json.loads(res_eq.stdout.decode("ascii"))["status"], "applied")

        # 6) P1-4: Mid-execution failure during multiple `--force` actions preserves ONLY completed `forced` entries!
        (svn_dir / "remove.txt").write_bytes(b"modified remove\n")
        (wt / "remove.txt").unlink()
        (wt / "remote_new_mod.txt").write_bytes(b"base\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "delete remove")
        # Create two forced actions in one group: delete_vs_edit (remove.txt) and edit_vs_delete_add (app.txt deleted remotely).
        svn(self.seed, "delete", "app.txt")
        svn(self.seed, "commit", "-m", "delete app remotely")
        svn(svn_dir, "revert", "app.txt")
        svn(svn_dir, "update", "app.txt")
        self.assertFalse((svn_dir / "app.txt").exists())

        from svnwt.svn_merge import _execute_forced_action as real_exec_forced
        calls = {"n": 0}

        def fail_second_forced(plan, act, versioned_dirs, env):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full on second forced action")
            return real_exec_forced(plan, act, versioned_dirs, env)

        with mock_patch("svnwt.svn_merge._execute_forced_action", side_effect=fail_second_forced):
            res_mid = merge(self.project, "a", "svn", paths=["app.txt", "remove.txt"], force=True)
        self.assertEqual(res_mid["status"], "incomplete")
        self.assertEqual(len(res_mid["forced"]), 1)
        self.assertIn("disk full on second forced action", res_mid["reason"])

    def test_guards_local_move_case_alias_replaced_missing_svnadmin_force_on_git_and_cleanup_error(self):
        """Preserved hard safety regressions: local move, case-alias, R, missing svnadmin, --force on Git, cleanup/lock/stdout errors."""
        (self.seed / "Dir").mkdir()
        (self.seed / "Dir" / "keep.txt").write_bytes(b"keep\n")
        svn(self.seed, "add", "Dir")
        svn(self.seed, "commit", "-m", "seed Dir")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) --force on svn -> worktree is rejected upfront!
        (svn_dir / "app.txt").write_bytes(b"svn mod\n")
        res_bad_force = self._run_cli("merge", "svn", "a", "--force")
        self.assertEqual(res_bad_force.returncode, 1)
        out_bf = json.loads(res_bad_force.stdout.decode("ascii"))
        self.assertEqual(out_bf["status"], "rejected")
        self.assertTrue(out_bf["force"])
        self.assertIn("only supported when merging into 'svn'", out_bf["reason"])
        svn(svn_dir, "revert", "app.txt")

        # 2) Missing svnadmin reports clear error without touching target.
        (wt / "app.txt").write_bytes(b"first\nwt-edit\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "edit app")
        real_which = shutil.which
        with mock_patch("shutil.which", side_effect=lambda name: None if name == "svnadmin" else real_which(name)):
            with self.assertRaisesRegex(Error, "svnadmin is required"):
                merge(self.project, "a", "svn")

        # 3) Local move (`moved-to`/`moved-from`) refused even with --force.
        svn(svn_dir, "move", "app.txt", "moved-app.txt")
        with self.assertRaisesRegex(Error, r"uncommitted local move.*app\.txt"):
            merge(self.project, "a", "svn", paths=["app.txt"], force=True)
        svn(svn_dir, "revert", "-R", ".")
        (svn_dir / "moved-app.txt").unlink(missing_ok=True)

        # 4) Case-alias collision on clean committed Dir and deleted Dir refused upfront!
        git(wt, "rm", "-r", "-f", "Dir")
        (wt / "dir").mkdir()
        (wt / "dir" / "add.txt").write_bytes(b"lower dir\n")
        git(wt, "add", "dir/add.txt")
        before_case = snapshot(svn_dir)
        with mock_patch("svnwt.svn_merge.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, r"Case-alias collision.*Dir.*dir"):
                merge(self.project, "a", "svn", paths=["dir/add.txt"])
        self.assertEqual(snapshot(svn_dir), before_case)
        svn(svn_dir, "delete", "Dir")
        with mock_patch("svnwt.svn_merge.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, r"Case-alias collision.*Dir.*dir"):
                merge(self.project, "a", "svn", paths=["dir/add.txt"], force=True)
        svn(svn_dir, "revert", "-R", "Dir")
        git(wt, "reset", "--hard", "HEAD")

        # 5) Scheduled `R` (replaced) target file is hard rejected even with `--force`!
        svn(svn_dir, "delete", "app.txt")
        (svn_dir / "app.txt").write_bytes(b"locally replaced\n")
        svn(svn_dir, "add", "app.txt")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["app.txt"]["item"], "replaced")
        with self.assertRaisesRegex(Error, r"scheduled for replacement.*app\.txt"):
            merge(self.project, "a", "svn", paths=["app.txt"], force=True)
        svn(svn_dir, "revert", "app.txt")

        # 6) Temporary merge repo cleanup failure after formal write reports `incomplete` preserving applied groups!
        from svnwt.files import rmtree_readonly as real_rmtree
        leaked = []

        def fail_cleanup(path):
            if Path(path).name.startswith("svnmerge-"):
                leaked.append(Path(path))
                raise PermissionError("locked temp repo db")
            return real_rmtree(path)

        out_buf, err_buf = io.StringIO(), io.StringIO()
        try:
            with mock_patch("svnwt.svn_merge.rmtree_readonly", side_effect=fail_cleanup), \
                    redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = cli_main(["-C", str(self.project_root), "merge", "a", "svn", "--path", "app.txt"])
        finally:
            for p in leaked:
                real_rmtree(p)
        self.assertEqual(rc, 1)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["status"], "incomplete")
        self.assertEqual(payload["groups"][0]["status"], "applied")
        self.assertIn("locked temp repo db", payload["reason"])
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nwt-edit\nthird\n")
        svn(svn_dir, "revert", "app.txt")

        # 7) Workspace lock release failure after real SVN merge preserves `incomplete` + applied group.
        real_ws_lock = Project.workspace_lock

        @contextmanager
        def fail_on_unlock(proj_self, ws_name, timeout=None):
            with real_ws_lock(proj_self, ws_name, timeout=timeout):
                yield
            if ws_name == "svn":
                raise OSError("injected lock release failure")

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock_patch.object(Project, "workspace_lock", fail_on_unlock), \
                redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli_main(["-C", str(self.project_root), "merge", "a", "svn", "--path", "app.txt"])
        self.assertEqual(rc, 1)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["status"], "incomplete")
        self.assertEqual(payload["groups"][0]["status"], "applied")
        self.assertIn("Lock release failed", payload["reason"])

        # 8) PowerShell CLI argument quoting regression.
        prefix = _cli_prefix(r"C:\team\$reviewMissing5")
        at_prefix = _cli_prefix("@proj")
        arg_var = f"--path={_quote_cli_arg('$reviewMissing5.txt')}"
        arg_space = f"--path={_quote_cli_arg('my file.txt')}"
        arg_hyphen = f"--path={_quote_cli_arg('-note.txt')}"
        quote_name = "O'Brien.txt"
        arg_quote = f"--path={_quote_cli_arg(quote_name)}"
        arg_at_base = _quote_cli_arg("@")
        arg_at_path = f"--path={_quote_cli_arg('dir@1/file@2.txt')}"
        if os.name == "nt":
            self.assertEqual(arg_at_base, "'@'")
            self.assertEqual(at_prefix, "svnwt -C '@proj'")
            ps_bin = shutil.which("pwsh") or shutil.which("powershell")
            self.assertIsNotNone(ps_bin)
            ps_script = (
                f"& '{sys.executable}' -c 'import sys, json; print(json.dumps(sys.argv[1:]))' "
                f"{prefix[len('svnwt '):]} diff a --base {arg_at_base} {arg_var} {arg_space} {arg_hyphen} {arg_quote} {arg_at_path}"
            )
            parsed = json.loads(subprocess.check_output([ps_bin, "-NoProfile", "-Command", ps_script]).decode("utf-8"))
            self.assertEqual(parsed, [
                "-C", r"C:\team\$reviewMissing5", "diff", "a", "--base", "@",
                "--path=$reviewMissing5.txt", "--path=my file.txt", "--path=-note.txt",
                "--path=O'Brien.txt", "--path=dir@1/file@2.txt",
            ])

    def test_missing_or_removed_external_case_alias_refused_before_writing_main_repo(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        from svnwt.files import rmtree_readonly

        git(wt, "rm", "-r", "-f", "libs")
        (wt / "Libs").mkdir()
        (wt / "Libs" / "new.txt").write_bytes(b"wrong-repo payload\n")
        (wt / "app.txt").write_bytes(b"first\nmain-only-edit\nthird\n")
        git(wt, "add", "Libs/new.txt", "app.txt")
        git(wt, "commit", "-m", "add Libs/new.txt and edit app.txt")

        rmtree_readonly(svn_dir / "libs")

        before = snapshot(svn_dir)
        with mock_patch("svnwt.svn_merge.is_case_insensitive", return_value=True):
            for dry in (True, False):
                with self.assertRaisesRegex(Error, r"External checkout is missing"):
                    merge(self.project, "a", "svn", paths=["Libs/new.txt"], dry_run=dry)
                self.assertEqual(snapshot(svn_dir), before)

        ok_main = merge(self.project, "a", "svn", paths=["app.txt"])
        self.assertEqual(ok_main["status"], "applied")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nmain-only-edit\nthird\n")
        svn(svn_dir, "revert", "app.txt")

        svn(svn_dir, "propset", "svn:externals", "--", f"-r 2 {self.external_url} fixed\n", ".")
        with mock_patch("svnwt.svn_merge.is_case_insensitive", return_value=True):
            for dry in (True, False):
                with self.assertRaisesRegex(Error, r"Case-alias collision with SVN external path.*libs.*Libs"):
                    merge(self.project, "a", "svn", paths=["Libs/new.txt"], dry_run=dry)

    def test_multi_wc_prep_failure_leaves_all_wcs_untouched_and_apply_failure_reports_incomplete(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        (wt / "app.txt").write_bytes(b"main wc edit\n")
        (wt / "fixed" / "lib.txt").write_bytes(b"fixed ext edit\n")
        (wt / "libs" / "lib.txt").write_bytes(b"libs ext edit\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "edit three wcs")

        # 1) Prep failure on second group leaves first WC untouched and rejects upfront.
        before = snapshot(svn_dir)
        from svnwt.svn_merge import _build_delta_repo as real_build
        prep_calls = {"n": 0}

        def fail_second_prep(*args, **kwargs):
            prep_calls["n"] += 1
            if prep_calls["n"] == 2:
                raise Error("injected prep failure on second external")
            return real_build(*args, **kwargs)

        with mock_patch("svnwt.svn_merge._build_delta_repo", side_effect=fail_second_prep):
            with self.assertRaisesRegex(Error, "injected prep failure on second external"):
                merge(self.project, "a", "svn")
        self.assertEqual(snapshot(svn_dir), before)

        # 2) Apply failure on second group reports incomplete, keeps first applied and third not_run.
        fixed_wc = (svn_dir / "fixed").resolve()

        def fail_apply_second(cwd, *args, **kwargs):
            if cwd.resolve() == fixed_wc and args and args[0] == "merge":
                raise Error("injected apply error on fixed")
            return svn_capture(cwd, *args, **kwargs)

        with mock_patch("svnwt.svn_merge.svn_capture", side_effect=fail_apply_second):
            res = merge(self.project, "a", "svn")
        self.assertEqual(res["status"], "incomplete")
        self.assertEqual(
            {g["path"]: g["status"] for g in res["groups"]},
            {".": "applied", "fixed": "incomplete", "libs": "not_run"},
        )
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"main wc edit\n")
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"lib v1\n")

    def test_nested_unversioned_dirs_pure_merge_add_and_skip_temp_repo_when_no_native_dry_run(self):
        """Regressions: >=2-level unversioned dirs, pure merge_add into unversioned dir, and lazy mkdtemp skip."""
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) Pure merge_add (no preversion_* sibling) into a 2-level existing unversioned dir `pure_u/sub/`:
        #    dry-run must NOT call tempfile.mkdtemp (no native dry-run paths); formal run auto-versions both levels!
        (wt / "pure_u" / "sub").mkdir(parents=True)
        (wt / "pure_u" / "sub" / "only_new.txt").write_bytes(b"pure add in 2-level udir\n")
        git(wt, "add", "pure_u/sub/only_new.txt")
        git(wt, "commit", "-m", "pure merge_add under 2-level udir")

        (svn_dir / "pure_u" / "sub").mkdir(parents=True)
        (svn_dir / "pure_u" / "sub" / "keep.log").write_bytes(b"keep untracked log\n")

        before_pure = snapshot(svn_dir)
        with mock_patch("svnwt.svn_merge.tempfile.mkdtemp") as mkdtemp_spy:
            dry_pure = merge(self.project, "a", "svn", paths=["pure_u/sub/only_new.txt"], dry_run=True)
            mkdtemp_spy.assert_not_called()
        self.assertEqual(dry_pure["status"], "applied")
        self.assertEqual(snapshot(svn_dir), before_pure)

        ok_pure = self._run_cli("merge", "a", "svn", "--path", "pure_u/sub/only_new.txt")
        self.assertEqual(ok_pure.returncode, 0, ok_pure.stdout + ok_pure.stderr)
        self.assertEqual(json.loads(ok_pure.stdout.decode("ascii"))["status"], "applied")
        smap_pure = svn_api.wc_status_map(svn_dir)
        self.assertEqual(smap_pure["pure_u"]["item"], "added")
        self.assertEqual(smap_pure["pure_u/sub"]["item"], "added")
        self.assertEqual(smap_pure["pure_u/sub/only_new.txt"]["item"], "added")
        self.assertEqual(smap_pure["pure_u/sub/keep.log"]["item"], "unversioned")
        self.assertEqual((svn_dir / "pure_u" / "sub" / "only_new.txt").read_bytes(), b"pure add in 2-level udir\n")

        # 2) Mixed 2-level unversioned dir `nested_u/deep/` with preversion_same, preversion_merge, merge_add,
        #    and an unversioned obstructing dir `nested_u/deep/obsdir` replaced via `--force`!
        (wt / "nested_u" / "deep").mkdir(parents=True)
        (wt / "nested_u" / "deep" / "same.txt").write_bytes(b"same deep\n")
        (wt / "nested_u" / "deep" / "diff.txt").write_bytes(b"wt deep\n")
        (wt / "nested_u" / "deep" / "added.txt").write_bytes(b"added deep\n")
        (wt / "nested_u" / "deep" / "obsdir").write_bytes(b"replaced unversioned dir\n")
        git(wt, "add", "nested_u")
        git(wt, "commit", "-m", "nested 2-level udir mixed")

        (svn_dir / "nested_u" / "deep" / "obsdir").mkdir(parents=True)
        (svn_dir / "nested_u" / "deep" / "obsdir" / "junk.txt").write_bytes(b"junk\n")
        (svn_dir / "nested_u" / "deep" / "same.txt").write_bytes(b"same deep\n")
        (svn_dir / "nested_u" / "deep" / "diff.txt").write_bytes(b"local deep\n")
        (svn_dir / "nested_u" / "deep" / "stay.tmp").write_bytes(b"stay untracked\n")

        before_nested = snapshot(svn_dir)
        with mock_patch("svnwt.svn_merge.tempfile.mkdtemp") as mkdtemp_spy:
            dry_nested = merge(self.project, "a", "svn", paths=["nested_u"], dry_run=True, force=True)
            mkdtemp_spy.assert_not_called()
        self.assertEqual(dry_nested["status"], "conflicted")
        self.assertEqual(dry_nested["conflicts"], [{"path": "nested_u/deep/diff.txt", "type": "add_add"}])
        self.assertEqual(dry_nested["forced"][0]["path"], "nested_u/deep/obsdir")
        self.assertEqual(snapshot(svn_dir), before_nested)

        res_nested = self._run_cli("merge", "a", "svn", "--path", "nested_u", "--force")
        self.assertEqual(res_nested.returncode, 3, res_nested.stdout + res_nested.stderr)
        out_nested = json.loads(res_nested.stdout.decode("ascii"))
        self.assertEqual(out_nested["status"], "conflicted")
        self.assertEqual(out_nested["conflicts"], [{"path": "nested_u/deep/diff.txt", "type": "add_add"}])
        smap_nested = svn_api.wc_status_map(svn_dir)
        self.assertEqual(smap_nested["nested_u"]["item"], "added")
        self.assertEqual(smap_nested["nested_u/deep"]["item"], "added")
        self.assertEqual(smap_nested["nested_u/deep/same.txt"]["item"], "added")
        self.assertEqual(smap_nested["nested_u/deep/added.txt"]["item"], "added")
        self.assertEqual(smap_nested["nested_u/deep/obsdir"]["item"], "added")
        self.assertEqual(smap_nested["nested_u/deep/diff.txt"]["item"], "conflicted")
        self.assertEqual(smap_nested["nested_u/deep/stay.tmp"]["item"], "unversioned")
        self.assertEqual((svn_dir / "nested_u" / "deep" / "obsdir").read_bytes(), b"replaced unversioned dir\n")

    def test_sparse_excluded_ancestor_and_sparse_obstructing_dir_rejected_even_with_force(self):
        """Regressions: ancestor dir depth=exclude and obstructing dir containing depth=exclude child."""
        (self.seed / "ex_anc").mkdir()
        (self.seed / "ex_anc" / "tracked.txt").write_bytes(b"tracked\n")
        svn(self.seed, "add", "ex_anc")
        svn(self.seed, "commit", "-m", "seed ex_anc")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Commit sparse_obs directory in remote SVN after baseline so worktree can add file `sparse_obs`.
        (self.seed / "sparse_obs" / "sub").mkdir(parents=True)
        (self.seed / "sparse_obs" / "visible.txt").write_bytes(b"vis\n")
        (self.seed / "sparse_obs" / "sub" / "hidden.txt").write_bytes(b"hid\n")
        svn(self.seed, "add", "sparse_obs")
        svn(self.seed, "commit", "-m", "seed sparse_obs")
        svn(svn_dir, "update")

        svn(svn_dir, "update", "--set-depth", "exclude", "ex_anc")
        svn(svn_dir, "update", "--set-depth", "exclude", "sparse_obs/sub/hidden.txt")
        self.assertFalse((svn_dir / "ex_anc").exists())
        self.assertFalse((svn_dir / "sparse_obs" / "sub" / "hidden.txt").exists())

        (wt / "ex_anc" / "sub").mkdir(parents=True)
        (wt / "ex_anc" / "sub" / "brand_new.txt").write_bytes(b"under excluded anc\n")
        (wt / "sparse_obs").write_bytes(b"would delete excluded child if allowed\n")
        git(wt, "add", "ex_anc/sub/brand_new.txt", "sparse_obs")
        git(wt, "commit", "-m", "touch excluded ancestor and sparse obstructing dir")

        before = snapshot(svn_dir)
        for target_rel, expected_sparse_path in (
            ("ex_anc/sub/brand_new.txt", "ex_anc"),
            ("sparse_obs", "sparse_obs/sub/hidden.txt"),
        ):
            for flag in ((), ("--force",), ("--dry-run", "--force")):
                res = self._run_cli("merge", "a", "svn", "--path", target_rel, *flag)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                out = json.loads(res.stdout.decode("ascii"))
                self.assertEqual(out["status"], "rejected")
                self.assertIn("Sparse SVN working copy (depth=exclude)", out["reason"])
                self.assertIn(expected_sparse_path, out["reason"])
                self.assertEqual(snapshot(svn_dir), before)

    def test_delete_vs_unversioned_kept_local_obstructed_d_keep_local_type_obstructions_and_error_files(self):
        """Regressions: delete_vs_unversioned/kept_local, mixed groups[].files, ~ obstructed, D/! file & D-keep-local type obstructions, CLI error files."""
        (self.seed / "del_unver.txt").write_bytes(b"du base\n")
        (self.seed / "del_kept.txt").write_bytes(b"dk base\n")
        (self.seed / "tilde.txt").write_bytes(b"tilde base\n")
        svn(self.seed, "add", "del_unver.txt", "del_kept.txt", "tilde.txt")
        svn(self.seed, "commit", "-m", "seed delete & tilde cases")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Seed remote type-obstruction nodes after baseline so worktree can add files/dirs at those paths.
        (self.seed / "prop_f_anc").write_bytes(b"prop file anc\n")
        (self.seed / "gone_f_anc").write_bytes(b"gone file anc\n")
        (self.seed / "deldir_kl" / "obs_sub").mkdir(parents=True)
        (self.seed / "deldir_kl" / "obs_sub" / "x.txt").write_bytes(b"x\n")
        (self.seed / "deldir_kl" / "obs_file").write_bytes(b"of\n")
        (self.seed / "deldir_kl" / "stay_del.txt").write_bytes(b"stay del\n")
        svn(self.seed, "add", "prop_f_anc", "gone_f_anc", "deldir_kl")
        svn(self.seed, "propset", "custom", "block-force", "prop_f_anc")
        svn(self.seed, "delete", "del_unver.txt")
        svn(self.seed, "commit", "-m", "remote type obstructions and delete del_unver")
        svn(svn_dir, "update")

        # Worktree changes:
        (wt / "app.txt").write_bytes(b"first\nmixed-clean\nthird\n")
        (wt / "del_unver.txt").unlink()
        (wt / "del_kept.txt").unlink()
        (wt / "tilde.txt").write_bytes(b"wt edit tilde\n")
        (wt / "prop_f_anc").mkdir()
        (wt / "prop_f_anc" / "c.txt").write_bytes(b"blocked by base prop\n")
        (wt / "gone_f_anc").mkdir()
        (wt / "gone_f_anc" / "c.txt").write_bytes(b"under scheduled-deleted file anc\n")
        (wt / "deldir_kl").mkdir()
        (wt / "deldir_kl" / "obs_file").mkdir()
        (wt / "deldir_kl" / "obs_file" / "c.txt").write_bytes(b"under D-keep-local file->dir\n")
        (wt / "deldir_kl" / "obs_sub").write_bytes(b"under D-keep-local dir->file\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "mixed deletes and obstructions")

        # 1) `~` (`item == "obstructed"`) hard rejected even with `--force`!
        (svn_dir / "tilde.txt").unlink()
        (svn_dir / "tilde.txt").mkdir()
        self.assertEqual(svn_api.wc_status_map(svn_dir)["tilde.txt"]["item"], "obstructed")
        for flag in ((), ("--force",)):
            res_t = self._run_cli("merge", "a", "svn", "--path", "tilde.txt", *flag)
            self.assertEqual(res_t.returncode, 1)
            self.assertIn("obstructed ('~' status)", json.loads(res_t.stdout.decode("ascii"))["reason"])
        (svn_dir / "tilde.txt").rmdir()
        svn(svn_dir, "revert", "tilde.txt")

        # 2) `D --keep-local` obstructing file carrying BASE property MUST be hard rejected even with `--force`!
        svn(svn_dir, "delete", "--keep-local", "prop_f_anc")
        for flag in ((), ("--force",)):
            res_pf = self._run_cli("merge", "a", "svn", "--path", "prop_f_anc/c.txt", *flag)
            self.assertEqual(res_pf.returncode, 1)
            self.assertIn("properties are unsupported (BASE): prop_f_anc", json.loads(res_pf.stdout.decode("ascii"))["reason"])
        svn(svn_dir, "revert", "prop_f_anc")

        # 3) `delete_vs_unversioned` + `delete_vs_kept_local` mixed with clean `app.txt`:
        #    normal rejection MUST preserve ALL files in `groups[0]["files"]` (matching top-level `files`)!
        (svn_dir / "del_unver.txt").write_bytes(b"local unversioned at deleted path\n")
        svn(svn_dir, "delete", "--keep-local", "del_kept.txt")
        res_mix_warn = self._run_cli(
            "merge", "a", "svn", "--path", "app.txt", "--path", "del_unver.txt", "--path", "del_kept.txt"
        )
        self.assertEqual(res_mix_warn.returncode, 1)
        out_mix_warn = json.loads(res_mix_warn.stdout.decode("ascii"))
        self.assertEqual(out_mix_warn["status"], "rejected")
        self.assertEqual(out_mix_warn["files"], ["app.txt", "del_kept.txt", "del_unver.txt"])
        self.assertEqual(out_mix_warn["groups"][0]["files"], ["app.txt", "del_kept.txt", "del_unver.txt"])
        warn_set = {(w["path"], w["kind"]) for w in out_mix_warn["warnings"]}
        self.assertEqual(
            warn_set,
            {("del_unver.txt", "delete_vs_unversioned"), ("del_kept.txt", "delete_vs_kept_local")},
        )

        ok_mix_del = self._run_cli(
            "merge", "a", "svn", "--path", "app.txt", "--path", "del_unver.txt", "--path", "del_kept.txt", "--force"
        )
        self.assertEqual(ok_mix_del.returncode, 0, ok_mix_del.stdout + ok_mix_del.stderr)
        out_mix_del = json.loads(ok_mix_del.stdout.decode("ascii"))
        self.assertEqual(out_mix_del["status"], "applied")
        self.assertFalse((svn_dir / "del_unver.txt").exists())
        self.assertFalse((svn_dir / "del_kept.txt").exists())
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nmixed-clean\nthird\n")
        self.assertEqual(
            {(f["path"], f["action"]) for f in out_mix_del["forced"]},
            {("del_unver.txt", "delete_vs_unversioned"), ("del_kept.txt", "delete_vs_kept_local")},
        )

        # 4) Scheduled-deleted `D` file ancestor (`gone_f_anc`, absent from disk) & `D --keep-local` dir ancestor
        #    with nested type obstructions (`deldir_kl/obs_file/c.txt` and `deldir_kl/obs_sub`)!
        svn(svn_dir, "delete", "gone_f_anc")
        svn(svn_dir, "delete", "--keep-local", "deldir_kl")

        warn_kl_obs = self._run_cli(
            "merge", "a", "svn", "--path", "gone_f_anc/c.txt", "--path", "deldir_kl"
        )
        self.assertEqual(warn_kl_obs.returncode, 1)
        warn_kl_kinds = {(w["path"], w["kind"]) for w in json.loads(warn_kl_obs.stdout.decode("ascii"))["warnings"]}
        self.assertIn(("gone_f_anc", "type_obstruction"), warn_kl_kinds)
        self.assertNotIn(("gone_f_anc", "scheduled_deleted_ancestor"), warn_kl_kinds)
        self.assertIn(("deldir_kl", "scheduled_deleted_ancestor"), warn_kl_kinds)
        self.assertIn(("deldir_kl/obs_file", "type_obstruction"), warn_kl_kinds)
        self.assertIn(("deldir_kl/obs_sub", "type_obstruction"), warn_kl_kinds)

        ok_kl_obs = self._run_cli(
            "merge", "a", "svn", "--path", "gone_f_anc/c.txt", "--path", "deldir_kl", "--force"
        )
        self.assertEqual(ok_kl_obs.returncode, 0, ok_kl_obs.stdout + ok_kl_obs.stderr)
        smap_kl = svn_api.wc_status_map(svn_dir)
        self.assertEqual(smap_kl["gone_f_anc"]["item"], "replaced")
        self.assertEqual(smap_kl["gone_f_anc/c.txt"]["item"], "added")
        self.assertEqual(smap_kl["deldir_kl/obs_file"]["item"], "replaced")
        self.assertEqual(smap_kl["deldir_kl/obs_file/c.txt"]["item"], "added")
        self.assertEqual(smap_kl["deldir_kl/obs_sub"]["item"], "replaced")
        self.assertEqual((svn_dir / "deldir_kl" / "obs_sub").read_bytes(), b"under D-keep-local dir->file\n")
        # Sibling deletion under deldir_kl is preserved!
        self.assertEqual(smap_kl["deldir_kl/stay_del.txt"]["item"], "deleted")

        # 5) `_validate_delta_paths` preflight error in `patch.merge()` preserves `files` in CLI error JSON!
        (wt / "remove.txt").unlink()
        (wt / "remove.txt").mkdir()
        (wt / "remove.txt" / "swap.txt").write_bytes(b"single patch file->dir swap\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "single patch swap")
        res_swap = self._run_cli("merge", "a", "svn", "--path", "remove.txt")
        self.assertEqual(res_swap.returncode, 1)
        out_swap = json.loads(res_swap.stdout.decode("ascii"))
        self.assertEqual(out_swap["status"], "rejected")
        self.assertEqual(out_swap["files"], ["remove.txt", "remove.txt/swap.txt"])
        self.assertIn("File/directory type replacement in one patch is unsupported", out_swap["reason"])


if __name__ == "__main__":
    unittest.main()
