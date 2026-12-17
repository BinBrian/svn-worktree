from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch as mock_patch

from svnwt.cli import _cli_prefix, _quote_cli_arg, main as cli_main, parser as cli_parser
from svnwt.patch import FileDelta, make_patch_from_deltas, merge
from svnwt.svn_patch import _collect_reject_files, _list_dir_rej_buckets, _patch_env, _snapshot_rej_files
from svnwt.process import CommandResult, Error, git, svn, svn_capture
from svnwt import svn as svn_api

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot


class PatchLocaleTests(unittest.TestCase):
    def test_english_notifications_preserve_posix_filename_encoding(self):
        for env, expected in (
            ({"LC_ALL": "C.UTF-8", "LANG": "C"}, "C.UTF-8"),
            ({"LC_CTYPE": "en_US.UTF-8", "LANG": "C"}, "en_US.UTF-8"),
            ({"LANG": "en_US.UTF-8", "LANGUAGE": "fr"}, "en_US.UTF-8"),
        ):
            with self.subTest(env=env), mock_patch("svnwt.svn_patch.os") as system:
                system.name = "posix"
                system.environ = env
                overrides = _patch_env()
                self.assertFalse(overrides["LC_ALL"])
                self.assertEqual(overrides["LC_CTYPE"], expected)
                self.assertEqual(overrides["LC_MESSAGES"], "C")
                self.assertEqual(overrides["LANGUAGE"], "C")


class SvnPatchMergeTests(SvnwtTestCase):
    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "svnwt", "-C", str(self.project_root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def test_clean_dirty_svn_merge_empty_files_crlf_siblings_and_no_svnadmin_dependency(self):
        # Seed CRLF, empty file, multi-line file, and directory with sibling.
        (self.seed / "crlf.txt").write_bytes(b"r1\r\nr2\r\nr3\r\n")
        (self.seed / "empty_del.txt").write_bytes(b"")
        (self.seed / "multi.txt").write_bytes(b"l1\nl2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\nl10\n")
        (self.seed / "keepdir").mkdir()
        (self.seed / "keepdir" / "gone.txt").write_bytes(b"bye\n")
        (self.seed / "keepdir" / "stay.txt").write_bytes(b"stay\n")
        svn(self.seed, "add", "crlf.txt", "empty_del.txt", "multi.txt", "keepdir")
        svn(self.seed, "commit", "-m", "seed extra files")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Dirty SVN working copy has non-overlapping edit on multi.txt + unrelated edit on app.txt + untracked file.
        (svn_dir / "multi.txt").write_bytes(b"l1-local\nl2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\nl10\n")
        (svn_dir / "keepdir" / "untracked.txt").write_bytes(b"keep untracked\n")

        # Worktree edits CRLF, non-overlapping bottom of multi.txt, adds empty file + nested dir + '@' path, deletes files.
        (wt / "crlf.txt").write_bytes(b"r1\r\nr2-wt\r\nr3\r\n")
        (wt / "multi.txt").write_bytes(b"l1\nl2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\nl10-wt\n")
        (wt / "empty_new.txt").write_bytes(b"")
        (wt / "empty_del.txt").unlink()
        (wt / "keepdir" / "gone.txt").unlink()
        (wt / "dir@1").mkdir()
        (wt / "dir@1" / "file@2.txt").write_bytes(b"at-file\n")
        (wt / "libs" / "lib.txt").write_bytes(b"lib-from-wt\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "wt changes")

        # --dry-run uses native `svn patch --dry-run` and writes zero files.
        before = snapshot(svn_dir)
        dry = self._run_cli("merge", "a", "svn", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_out = json.loads(dry.stdout.decode("ascii"))
        self.assertTrue(dry_out["dry_run"])
        self.assertEqual(dry_out["status"], "applied")
        self.assertEqual(snapshot(svn_dir), before)

        # Runtime merge -> svn must NOT require svnadmin!
        real_which = shutil.which
        with mock_patch("shutil.which", side_effect=lambda name: None if name == "svnadmin" else real_which(name)):
            res = merge(self.project, "a", "svn")
        self.assertEqual(res["status"], "applied")
        self.assertEqual(res["rejected"], [])
        self.assertEqual(res["reject_files"], [])
        self.assertEqual(res["skipped"], [])
        self.assertEqual({g["path"]: g["status"] for g in res["groups"]}, {".": "applied", "libs": "applied"})

        self.assertEqual((svn_dir / "crlf.txt").read_bytes(), b"r1\r\nr2-wt\r\nr3\r\n")
        self.assertEqual((svn_dir / "multi.txt").read_bytes(), b"l1-local\nl2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\nl10-wt\n")
        self.assertEqual((svn_dir / "empty_new.txt").read_bytes(), b"")
        self.assertFalse((svn_dir / "empty_del.txt").exists())
        self.assertFalse((svn_dir / "keepdir" / "gone.txt").exists())
        self.assertEqual((svn_dir / "keepdir" / "stay.txt").read_bytes(), b"stay\n")
        self.assertEqual((svn_dir / "keepdir" / "untracked.txt").read_bytes(), b"keep untracked\n")
        self.assertEqual((svn_dir / "dir@1" / "file@2.txt").read_bytes(), b"at-file\n")
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"lib-from-wt\n")
        # Zero temporary merge-deltas directories exist in .svnwt/.
        self.assertFalse((self.project.meta / "merge-deltas").exists())

    def test_rejected_hunk_preserves_applied_changes_reports_rej_files_and_exits_nonzero(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Worktree edits app.txt (will conflict), remove.txt (clean), and libs/lib.txt (separate external, clean).
        (wt / "app.txt").write_bytes(b"first\nfrom-wt\nthird\n")
        (wt / "remove.txt").write_bytes(b"clean remove update\n")
        (wt / "libs" / "lib.txt").write_bytes(b"clean external update\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "mixed changes")

        # Server edits same line in app.txt -> svn patch rejects hunk & writes app.txt.svnpatch.rej (while returning rc=0!).
        (svn_dir / "app.txt").write_bytes(b"first\nfrom-server\nthird\n")

        # Dry-run predicts the rejection without modifying server or creating .svnpatch.rej.
        before = snapshot(svn_dir)
        dry = self._run_cli("merge", "a", "svn", "--dry-run")
        self.assertEqual(dry.returncode, 1, dry.stderr)
        dry_out = json.loads(dry.stdout.decode("ascii"))
        self.assertEqual(dry_out["status"], "incomplete")
        self.assertEqual(dry_out["rejected"], ["app.txt"])
        self.assertEqual(dry_out["reject_files"], [])
        self.assertEqual(snapshot(svn_dir), before)

        # Formal merge applies clean files, keeps external running, preserves .svnpatch.rej, and MUST exit 1!
        res = self._run_cli("merge", "a", "svn")
        self.assertEqual(res.returncode, 1)
        out = json.loads(res.stdout.decode("ascii"))
        self.assertEqual(out["status"], "incomplete")
        self.assertEqual(out["rejected"], ["app.txt"])
        self.assertEqual(out["reject_files"], ["app.txt.svnpatch.rej"])
        self.assertEqual({g["path"]: g["status"] for g in out["groups"]}, {".": "incomplete", "libs": "applied"})
        # Clean changes in both main WC and external WC were applied and preserved.
        self.assertEqual((svn_dir / "remove.txt").read_bytes(), b"clean remove update\n")
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"clean external update\n")
        # Server's original edit and native .svnpatch.rej are both preserved.
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nfrom-server\nthird\n")
        self.assertTrue((svn_dir / "app.txt.svnpatch.rej").is_file())
        self.assertIn(b"+from-wt", (svn_dir / "app.txt.svnpatch.rej").read_bytes())
        # Stderr explicitly reports the hidden .svnpatch.rej path.
        self.assertIn(b"app.txt.svnpatch.rej", res.stderr)

        # Repeated rejection when app.txt.svnpatch.rej already exists reports the newly created numbered .rej file.
        res2 = self._run_cli("merge", "a", "svn", "--path", "app.txt")
        self.assertEqual(res2.returncode, 1)
        out2 = json.loads(res2.stdout.decode("ascii"))
        self.assertEqual(out2["status"], "incomplete")
        self.assertEqual(len(out2["reject_files"]), 1)
        self.assertTrue((svn_dir / out2["reject_files"][0]).is_file())

    def test_skipped_unversioned_obstruction_reports_incomplete_and_diff_hint(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        (wt / "obstructed.txt").write_bytes(b"incoming new file\n")
        (wt / "my file.txt").write_bytes(b"incoming spaced file\n")
        (wt / "-note.txt").write_bytes(b"incoming leading hyphen file\n")
        git(wt, "add", "--", "obstructed.txt", "my file.txt", "-note.txt")
        git(wt, "commit", "-m", "add obstructed files")

        (svn_dir / "obstructed.txt").write_bytes(b"precious unversioned local file\n")
        (svn_dir / "my file.txt").write_bytes(b"precious unversioned spaced file\n")
        (svn_dir / "-note.txt").write_bytes(b"precious unversioned hyphen file\n")

        res = self._run_cli("merge", "a", "svn")
        self.assertEqual(res.returncode, 1)
        out = json.loads(res.stdout.decode("ascii"))
        self.assertEqual(out["status"], "incomplete")
        self.assertEqual(sorted(s["path"] for s in out["skipped"]), ["-note.txt", "my file.txt", "obstructed.txt"])
        self.assertEqual(out["reject_files"], [])
        # Unversioned files must survive untouched.
        self.assertEqual((svn_dir / "obstructed.txt").read_bytes(), b"precious unversioned local file\n")
        self.assertEqual((svn_dir / "my file.txt").read_bytes(), b"precious unversioned spaced file\n")
        self.assertEqual((svn_dir / "-note.txt").read_bytes(), b"precious unversioned hyphen file\n")
        # P3-1 / P2-3 regression: stderr preserves -C, quotes spaced paths, and uses `--path=` for leading-hyphen names.
        stderr_text = res.stderr.decode("utf-8", "replace")
        expected_c = _quote_cli_arg(str(self.project_root))
        expected_spaced = _quote_cli_arg("my file.txt")
        self.assertIn(f"svnwt -C {expected_c} diff a ", stderr_text)
        self.assertIn("--path=obstructed.txt", stderr_text)
        self.assertIn("--path=-note.txt", stderr_text)
        self.assertIn(f"--path={expected_spaced}", stderr_text)
        self.assertNotEqual(expected_spaced, "my file.txt")
        parsed_hint = cli_parser().parse_args(["diff", "a", "--path=-note.txt", "--path=my file.txt"])
        self.assertEqual(parsed_hint.path, ["-note.txt", "my file.txt"])

    def test_safety_guards_scheduled_deleted_dir_switched_external_and_unversioned_dir_proplist(self):
        (self.seed / "deldir").mkdir()
        (self.seed / "deldir" / "old.txt").write_bytes(b"old\n")
        svn(self.seed, "add", "deldir")
        svn(self.seed, "commit", "-m", "add deldir")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) Scheduled-deleted directory (`D deldir`) MUST be refused so svn patch never silently resurrects it as `R`!
        svn(svn_dir, "delete", "deldir")
        (wt / "deldir" / "sub").mkdir(parents=True)
        (wt / "deldir" / "sub" / "new.txt").write_bytes(b"inside deleted dir\n")
        git(wt, "add", "deldir/sub/new.txt")
        git(wt, "commit", "-m", "add inside deldir")

        res_deldir = self._run_cli("merge", "a", "svn")
        self.assertEqual(res_deldir.returncode, 1)
        out_deldir = json.loads(res_deldir.stdout.decode("ascii"))
        self.assertEqual(out_deldir["status"], "rejected")
        self.assertIn("scheduled for deletion", out_deldir["reason"])
        # Confirm deldir remained `deleted` (NOT turned into `replaced`!).
        smap = svn_api.wc_status_map(svn_dir)
        self.assertEqual(smap["deldir"]["item"], "deleted")
        svn(svn_dir, "revert", "-R", "deldir")

        # 2) Unversioned directory containing an unversioned file at incoming add path must NOT crash proplist;
        # svn patch skips it cleanly and preserves the unversioned file.
        (wt / "udir").mkdir()
        (wt / "udir" / "x.txt").write_bytes(b"wt x\n")
        git(wt, "add", "udir/x.txt")
        git(wt, "commit", "-m", "add udir/x.txt")
        (svn_dir / "udir").mkdir()
        (svn_dir / "udir" / "x.txt").write_bytes(b"local unversioned x\n")
        res_udir = self._run_cli("merge", "a", "svn", "--path", "udir/x.txt")
        self.assertEqual(res_udir.returncode, 1)
        out_udir = json.loads(res_udir.stdout.decode("ascii"))
        self.assertEqual(out_udir["status"], "incomplete")
        self.assertEqual([s["path"] for s in out_udir["skipped"]], ["udir/x.txt"])
        self.assertEqual((svn_dir / "udir" / "x.txt").read_bytes(), b"local unversioned x\n")

        # 3) Switched external is rejected before touching any files.
        (wt / "libs" / "lib.txt").write_bytes(b"ext edit\n")
        git(wt, "add", "libs/lib.txt")
        git(wt, "commit", "-m", "edit libs")
        other_ext = (self.root / "external").as_uri() + "/other-ext"
        svn(self.root, "copy", self.external_url, other_ext, "-m", "branch ext")
        svn(svn_dir / "libs", "switch", other_ext)
        before_libs = snapshot(svn_dir / "libs")
        with self.assertRaisesRegex(Error, "SVN external identity mismatch"):
            merge(self.project, "a", "svn", paths=["libs/lib.txt"])
        self.assertEqual(snapshot(svn_dir / "libs"), before_libs)

    def test_svn_deletion_refuses_modified_target_and_preserves_missing_or_unversioned_skip(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Worktree deletes remove.txt and edits app.txt.
        (wt / "remove.txt").unlink()
        (wt / "app.txt").write_bytes(b"first\nwt-edit\nthird\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "delete remove.txt and edit app.txt")

        # 1) Uncommitted local edit in target SVN remove.txt -> rejected upfront before touching app.txt!
        (svn_dir / "remove.txt").write_bytes(b"precious local svn edit\n")
        before = snapshot(svn_dir)
        for flag in (["--dry-run"], []):
            res = self._run_cli("merge", "a", "svn", *flag)
            self.assertEqual(res.returncode, 1)
            out = json.loads(res.stdout.decode("ascii"))
            self.assertEqual(out["status"], "rejected")
            self.assertIn("remove.txt", out["reason"])
            self.assertEqual(snapshot(svn_dir), before)

        # 2) Missing target on disk (`!` missing in svn status) preserves svn patch skip behavior (`incomplete`).
        svn(svn_dir, "revert", "remove.txt")
        (svn_dir / "remove.txt").unlink()
        res_miss = self._run_cli("merge", "a", "svn", "--path", "remove.txt")
        self.assertEqual(res_miss.returncode, 1)
        out_miss = json.loads(res_miss.stdout.decode("ascii"))
        self.assertEqual(out_miss["status"], "incomplete")
        self.assertEqual([s["path"] for s in out_miss["skipped"]], ["remove.txt"])

        # 3) Once target is restored and matches preimage, deletion succeeds cleanly.
        svn(svn_dir, "revert", "remove.txt")
        ok = merge(self.project, "a", "svn", paths=["remove.txt"])
        self.assertEqual(ok["status"], "applied")
        self.assertFalse((svn_dir / "remove.txt").exists())

        # 4) Unversioned file at a committed-deleted path is skipped by svn patch without deleting or overwriting it.
        svn(svn_dir, "commit", "-m", "commit remove.txt deletion")
        (svn_dir / "remove.txt").write_bytes(b"precious unversioned replacement\n")
        res_unver = self._run_cli("merge", "a", "svn", "--path", "remove.txt")
        self.assertEqual(res_unver.returncode, 1)
        out_unver = json.loads(res_unver.stdout.decode("ascii"))
        self.assertEqual(out_unver["status"], "incomplete")
        self.assertEqual([s["path"] for s in out_unver["skipped"]], ["remove.txt"])
        self.assertEqual((svn_dir / "remove.txt").read_bytes(), b"precious unversioned replacement\n")

    def test_svn_empty_directory_deletion_rejected_upfront_while_sibling_deletion_succeeds(self):
        (self.seed / "onlydir" / "nested").mkdir(parents=True)
        (self.seed / "onlydir" / "nested" / "leaf.txt").write_bytes(b"only leaf\n")
        (self.seed / "keepdir").mkdir()
        (self.seed / "keepdir" / "gone.txt").write_bytes(b"gone\n")
        (self.seed / "keepdir" / "stay.txt").write_bytes(b"stay\n")
        svn(self.seed, "add", "onlydir", "keepdir")
        svn(self.seed, "commit", "-m", "seed onlydir and keepdir")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Edit app.txt AND delete the last file inside onlydir/nested.
        (wt / "app.txt").write_bytes(b"first\nwt-edit\nthird\n")
        (wt / "onlydir" / "nested" / "leaf.txt").unlink()
        (wt / "keepdir" / "gone.txt").unlink()
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "deletions and edit")

        # Deleting onlydir/nested/leaf.txt would cause svn patch to delete emptied dirs -> rejected upfront!
        before = snapshot(svn_dir)
        for flag in (["--dry-run"], []):
            res = self._run_cli("merge", "a", "svn", *flag)
            self.assertEqual(res.returncode, 1)
            out = json.loads(res.stdout.decode("ascii"))
            self.assertEqual(out["status"], "rejected")
            self.assertIn("onlydir", out["reason"])
            self.assertEqual(snapshot(svn_dir), before)

        # Deleting keepdir/gone.txt while keepdir/stay.txt remains succeeds cleanly!
        ok_sib = merge(self.project, "a", "svn", paths=["keepdir/gone.txt"])
        self.assertEqual(ok_sib["status"], "applied")
        self.assertFalse((svn_dir / "keepdir" / "gone.txt").exists())
        self.assertEqual((svn_dir / "keepdir" / "stay.txt").read_bytes(), b"stay\n")

        # Non-deletion merge must NOT invoke extra `svn patch --dry-run`!
        with mock_patch("svnwt.svn_patch.svn_capture", wraps=svn_capture) as spy:
            ok_edit = merge(self.project, "a", "svn", paths=["app.txt"])
        self.assertEqual(ok_edit["status"], "applied")
        self.assertFalse(any("--dry-run" in call.args for call in spy.call_args_list))

    def test_multi_wc_prep_failure_before_first_write_leaves_all_wcs_untouched_and_rejected(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        (wt / "app.txt").write_bytes(b"main wc edit\n")
        (wt / "fixed" / "lib.txt").write_bytes(b"fixed ext edit\n")
        (wt / "libs" / "lib.txt").write_bytes(b"libs ext edit\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "edit three wcs")

        # 1) Patch preparation failure on second group (`fixed`) MUST happen BEFORE first group (`.`) is modified.
        before = snapshot(svn_dir)
        prep_calls = {"n": 0}

        def fail_second_prep(project, deltas):
            prep_calls["n"] += 1
            if prep_calls["n"] == 2:
                raise Error("injected prep failure on second external")
            return make_patch_from_deltas(project, deltas)

        with mock_patch("svnwt.patch.make_patch_from_deltas", side_effect=fail_second_prep):
            with self.assertRaisesRegex(Error, "injected prep failure on second external"):
                merge(self.project, "a", "svn")
        # First WC (app.txt) was NEVER touched!
        self.assertEqual(snapshot(svn_dir), before)

        # 2) Failure AFTER formal apply starts (exception on group 2) MUST report incomplete (never rejected).
        fixed_wc = (svn_dir / "fixed").resolve()

        def fail_apply_second(cwd, *args, **kwargs):
            if cwd.resolve() == fixed_wc and args and args[0] == "patch":
                raise Error("injected apply error on fixed")
            return svn_capture(cwd, *args, **kwargs)

        with mock_patch("svnwt.svn_patch.svn_capture", side_effect=fail_apply_second):
            res = merge(self.project, "a", "svn")
        self.assertEqual(res["status"], "incomplete")
        self.assertEqual(
            {g["path"]: g["status"] for g in res["groups"]},
            {".": "applied", "fixed": "incomplete", "libs": "not_run"},
        )
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"main wc edit\n")
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"lib v1\n")

    def test_reject_file_collection_caches_parent_dir_scans_and_avoids_prefix_collision(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Create unrelated `app.txt.bak.svnpatch.rej` alongside real `app.txt.svnpatch.rej` and numbered `app.txt.2.svnpatch.rej`.
        (svn_dir / "app.txt.bak.svnpatch.rej").write_bytes(b"unrelated backup reject\n")
        (svn_dir / "app.txt.svnpatch.rej").write_bytes(b"old reject\n")

        deltas = [
            FileDelta("app.txt", b"a", b"b"),
            FileDelta("remove.txt", b"a", b"b"),
            FileDelta("extra.txt", b"a", b"b"),
        ]
        real_iterdir = Path.iterdir
        snap_calls = []

        def count_iterdir(self_path):
            snap_calls.append(self_path)
            return real_iterdir(self_path)

        with mock_patch.object(Path, "iterdir", count_iterdir):
            before_snap = _snapshot_rej_files(svn_dir, deltas)
        # All 3 files share the same parent directory -> iterdir() called ONCE, not 3 times!
        self.assertEqual(len(snap_calls), 1)
        self.assertEqual(before_snap["app.txt"], {"app.txt.svnpatch.rej"})
        self.assertNotIn("app.txt.bak.svnpatch.rej", before_snap["app.txt"])

        # Simulate a new numbered reject file for app.txt and a reject for remove.txt; unrelated bak reject must be ignored.
        (svn_dir / "app.txt.2.svnpatch.rej").write_bytes(b"new numbered reject\n")
        (svn_dir / "remove.txt.svnpatch.rej").write_bytes(b"remove reject\n")
        collect_calls = []

        def count_collect_iterdir(self_path):
            collect_calls.append(self_path)
            return real_iterdir(self_path)

        with mock_patch.object(Path, "iterdir", count_collect_iterdir):
            found = _collect_reject_files(".", svn_dir, ["app.txt", "remove.txt"], before_snap)
        self.assertEqual(len(collect_calls), 1)
        self.assertEqual(found, ["app.txt.2.svnpatch.rej", "remove.txt.svnpatch.rej"])

        # Simplification 3 regression: O(1) bucket cache filters non-.svnpatch.rej files once and scales across 200 deltas.
        cache = {}
        buckets = _list_dir_rej_buckets(svn_dir, cache)
        self.assertEqual(buckets["app.txt"], ["app.txt.2.svnpatch.rej", "app.txt.svnpatch.rej"])
        self.assertEqual(buckets["remove.txt"], ["remove.txt.svnpatch.rej"])
        self.assertEqual(buckets["app.txt.bak"], ["app.txt.bak.svnpatch.rej"])
        many_deltas = [FileDelta(f"f{i:03d}.txt", b"a", b"b") for i in range(200)] + [FileDelta("app.txt", b"a", b"b")]
        many_calls = []
        with mock_patch.object(Path, "iterdir", lambda p: (many_calls.append(p), real_iterdir(p))[1]):
            many_snap = _snapshot_rej_files(svn_dir, many_deltas)
        self.assertEqual(len(many_calls), 1)
        self.assertEqual(many_snap["app.txt"], {"app.txt.2.svnpatch.rej", "app.txt.svnpatch.rej"})
        self.assertEqual(many_snap["f000.txt"], set())

    def test_svn_merge_guards_local_move_standalone_cr_case_alias_leading_space_and_cleanup_error(self):
        # Seed a case-sensitive directory (`Dir`) and a leading-space file (` lone.txt`, plus ` spdir/ lone.txt`).
        (self.seed / "Dir").mkdir()
        (self.seed / "Dir" / "old.txt").write_bytes(b"dir old\n")
        (self.seed / " lone.txt").write_bytes(b"top\nmid\nbot\n")
        (self.seed / " spdir").mkdir()
        (self.seed / " spdir" / " leaf.txt").write_bytes(b"leaf\n")
        svn(self.seed, "add", "Dir", " lone.txt", " spdir")
        svn(self.seed, "commit", "-m", "seed Dir and leading-space paths")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) P1-4 regression: real `svn move app.txt moved-app.txt` + prop + binary bytes -> refused upfront, untouched!
        (wt / "app.txt").write_bytes(b"first\nwt-edit\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "wt edit app")
        svn(svn_dir, "move", "app.txt", "moved-app.txt")
        svn(svn_dir, "propset", "custom", "v1", "moved-app.txt")
        moved_bytes = (svn_dir / "moved-app.txt").read_bytes() + b"\x00\x01binary-tail"
        (svn_dir / "moved-app.txt").write_bytes(moved_bytes)
        with self.assertRaisesRegex(Error, r"uncommitted local move.*app\.txt"):
            merge(self.project, "a", "svn", paths=["app.txt"])
        self.assertEqual((svn_dir / "moved-app.txt").read_bytes(), moved_bytes)
        # Also refuse targeting the move destination (`moved-from`).
        (wt / "moved-app.txt").write_bytes(b"incoming at move dest\n")
        git(wt, "add", "moved-app.txt")
        with self.assertRaisesRegex(Error, r"uncommitted local move.*moved-app\.txt"):
            merge(self.project, "a", "svn", paths=["moved-app.txt"])
        self.assertEqual((svn_dir / "moved-app.txt").read_bytes(), moved_bytes)
        git(wt, "rm", "-f", "moved-app.txt")
        svn(svn_dir, "revert", "-R", ".")
        (svn_dir / "moved-app.txt").unlink(missing_ok=True)

        # 2) P1-5 regression: standalone CR (`\r`) in source or target is refused upfront at SVN boundary.
        (wt / "cr_file.txt").write_bytes(b"first\rsecond\rthird\r")
        git(wt, "add", "cr_file.txt")
        before_cr = snapshot(svn_dir)
        with self.assertRaisesRegex(Error, "Standalone CR line endings"):
            merge(self.project, "a", "svn", paths=["cr_file.txt"])
        self.assertEqual(snapshot(svn_dir), before_cr)
        git(wt, "rm", "-f", "cr_file.txt")
        # Standalone CR already in target SVN file is also refused upfront.
        (svn_dir / "app.txt").write_bytes(b"first\rsecond\rthird\r")
        before_target_cr = snapshot(svn_dir)
        with self.assertRaisesRegex(Error, "Standalone CR line endings"):
            merge(self.project, "a", "svn", paths=["app.txt"])
        self.assertEqual(snapshot(svn_dir), before_target_cr)
        svn(svn_dir, "revert", "app.txt")

        # 3) P2-2 regression: case-alias `svn delete Dir` + incoming `dir/add.txt` refused upfront without touching WC!
        svn(svn_dir, "delete", "Dir")
        git(wt, "rm", "-r", "-f", "Dir")
        (wt / "dir").mkdir()
        (wt / "dir" / "add.txt").write_bytes(b"incoming lower dir\n")
        git(wt, "add", "dir/add.txt")
        before_case = snapshot(svn_dir)
        with mock_patch("svnwt.svn_patch.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, r"Case-alias collision.*Dir.*dir"):
                merge(self.project, "a", "svn", paths=["dir/add.txt"])
        self.assertEqual(snapshot(svn_dir), before_case)
        self.assertEqual(svn_api.wc_status_map(svn_dir)["Dir"]["item"], "deleted")
        svn(svn_dir, "revert", "-R", "Dir")
        git(wt, "reset", "--hard", "HEAD")

        # 4) P2-3 regression: leading-space filename `" lone.txt"` rejected by svn patch preserves exact path & .rej path!
        (wt / " lone.txt").write_bytes(b"top\nfrom-wt\nbot\n")
        (wt / " spdir" / " leaf.txt").unlink()
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "edit leading-space file and empty leading-space dir")
        # Empty leading-space directory deletion is caught upfront too (`D` parsing preserves leading space).
        with self.assertRaisesRegex(Error, r"emptied directory.* spdir"):
            merge(self.project, "a", "svn", paths=[" spdir/ leaf.txt"])
        (svn_dir / " lone.txt").write_bytes(b"top\nfrom-svn\nbot\n")
        res_sp = merge(self.project, "a", "svn", paths=[" lone.txt"])
        self.assertEqual(res_sp["status"], "incomplete")
        self.assertEqual(res_sp["rejected"], [" lone.txt"])
        self.assertEqual(res_sp["reject_files"], [" lone.txt.svnpatch.rej"])
        self.assertTrue((svn_dir / " lone.txt.svnpatch.rej").is_file())
        svn(svn_dir, "revert", " lone.txt")
        (svn_dir / " lone.txt.svnpatch.rej").unlink()

        # 5) P1-3 regression: PermissionError during TemporaryDirectory.cleanup() after real svn patch succeeds
        # MUST return status=`incomplete` with real `files` & `groups` preserved (never `rejected` with empty groups!).
        real_cleanup = tempfile.TemporaryDirectory.cleanup
        leaked_dirs = []

        def fail_svnpatch_cleanup(td_self):
            if Path(td_self.name).name.startswith("svnpatch-"):
                leaked_dirs.append(td_self)
                raise PermissionError("locked temp patch file")
            return real_cleanup(td_self)

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        try:
            with mock_patch.object(tempfile.TemporaryDirectory, "cleanup", fail_svnpatch_cleanup), \
                    redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = cli_main(["-C", str(self.project_root), "merge", "a", "svn", "--path", "app.txt"])
        finally:
            for td in leaked_dirs:
                real_cleanup(td)
        self.assertEqual(rc, 1)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["status"], "incomplete")
        self.assertEqual(payload["files"], ["app.txt"])
        self.assertEqual(len(payload["groups"]), 1)
        self.assertEqual(payload["groups"][0]["path"], ".")
        self.assertEqual(payload["groups"][0]["status"], "applied")
        self.assertIn("locked temp patch file", payload["reason"])
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nwt-edit\nthird\n")

        # A completed preview must survive a later cleanup failure.
        svn(svn_dir, "revert", "app.txt")
        dry_leaked = []

        def fail_dry_cleanup(td_self):
            if Path(td_self.name).name.startswith("svnpatch-"):
                dry_leaked.append(td_self)
                raise PermissionError("locked dry-run temp dir")
            return real_cleanup(td_self)

        try:
            with mock_patch.object(tempfile.TemporaryDirectory, "cleanup", fail_dry_cleanup):
                preview = merge(self.project, "a", "svn", paths=["app.txt"], dry_run=True)
                self.assertEqual(preview["status"], "incomplete")
                self.assertEqual(preview["groups"][0]["status"], "applied")
                self.assertIn("locked dry-run temp dir", preview["reason"])
        finally:
            for td in dry_leaked:
                real_cleanup(td)

    def test_svn_clean_dir_case_collision_versioned_rej_exclusion_empty_add_guard_and_stdout_error(self):
        # P2-4 (SVN clean dir), P2-5 (versioned *.svnpatch.rej), P2-6 (empty add onto non-empty file), P2-2 (stdout OSError).
        (self.seed / "Dir").mkdir()
        (self.seed / "Dir" / "keep.txt").write_bytes(b"keep\n")
        svn(self.seed, "add", "Dir")
        svn(self.seed, "commit", "-m", "seed clean Dir")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # 1) P2-4: clean committed `Dir/keep.txt` (NOT deleted!) + incoming `dir/add.txt` MUST reject upfront!
        git(wt, "rm", "-r", "-f", "Dir")
        (wt / "dir").mkdir()
        (wt / "dir" / "add.txt").write_bytes(b"lower dir file\n")
        git(wt, "add", "dir/add.txt")
        before_svn = snapshot(svn_dir)
        with mock_patch("svnwt.svn_patch.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, r"Case-alias collision.*Dir.*dir"):
                merge(self.project, "a", "svn", paths=["dir/add.txt"])
        self.assertEqual(snapshot(svn_dir), before_svn)
        git(wt, "reset", "--hard", "HEAD")

        # 2) P2-5: normal versioned `app.txt.2.svnpatch.rej` added in same patch as rejected `app.txt`
        # must NOT be misreported inside `reject_files`!
        (wt / "app.txt").write_bytes(b"first\nfrom-wt\nthird\n")
        (wt / "app.txt.2.svnpatch.rej").write_bytes(b"normal versioned business file\n")
        git(wt, "add", "app.txt", "app.txt.2.svnpatch.rej")
        git(wt, "commit", "-m", "edit app and add versioned rej-named file")
        (svn_dir / "app.txt").write_bytes(b"first\nfrom-svn-conflict\nthird\n")
        res_rej = merge(self.project, "a", "svn")
        self.assertEqual(res_rej["status"], "incomplete")
        self.assertEqual(res_rej["rejected"], ["app.txt"])
        self.assertEqual(res_rej["reject_files"], ["app.txt.svnpatch.rej"])
        self.assertEqual((svn_dir / "app.txt.2.svnpatch.rej").read_bytes(), b"normal versioned business file\n")
        svn(svn_dir, "revert", "-R", ".")
        (svn_dir / "app.txt.svnpatch.rej").unlink()
        (svn_dir / "app.txt.2.svnpatch.rej").unlink()

        # 3) P2-6: empty new file onto existing non-empty versioned SVN file MUST reject upfront (never silent `applied`)!
        (self.seed / "exist.txt").write_bytes(b"non-empty versioned content\n")
        svn(self.seed, "add", "exist.txt")
        svn(self.seed, "commit", "-m", "add exist.txt in svn")
        svn(svn_dir, "update")
        (wt / "exist.txt").write_bytes(b"")
        git(wt, "add", "exist.txt")
        git(wt, "commit", "-m", "add empty exist.txt")
        with self.assertRaisesRegex(Error, "empty-file addition onto existing non-empty SVN file"):
            merge(self.project, "a", "svn", paths=["exist.txt"])
        self.assertEqual((svn_dir / "exist.txt").read_bytes(), b"non-empty versioned content\n")

        # 4) P2-2: stdout OSError AFTER execute() finishes real SVN merge MUST NOT emit fake `rejected` JSON or crash!
        (wt / "app.txt").write_bytes(b"first\nstdout-fail-applied\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "edit app for stdout error test")

        class FailOnceStdout(io.StringIO):
            def __init__(self):
                super().__init__()
                self.failed = False

            def write(self, s):
                if not self.failed:
                    self.failed = True
                    raise OSError("injected stdout display failure")
                return super().write(s)

        out_buf = FailOnceStdout()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli_main(["-C", str(self.project_root), "merge", "a", "svn", "--path", "app.txt"])
        self.assertEqual(rc, 1)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertIn("failed to write JSON output", err_buf.getvalue())
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nstdout-fail-applied\nthird\n")

    def test_unversioned_junction_delete_guard_lock_release_reject_scan_and_powershell_quoting(self):
        # 1) P1-1: unversioned Junction/symlink `zzz_link -> Dir` must NEVER poison `status_map["Dir"]`
        #    or bypass SVN modified-file deletion preimage protection!
        (self.seed / "Dir").mkdir()
        (self.seed / "Dir" / "app.txt").write_bytes(b"dir base\n")
        (self.seed / "Dir" / "keep.txt").write_bytes(b"dir keep\n")
        svn(self.seed, "add", "Dir")
        svn(self.seed, "commit", "-m", "seed Dir")

        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "Dir" / "app.txt").write_bytes(b"dir base\nprecious local svn edit\n")
        (wt / "Dir" / "app.txt").unlink()
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "delete Dir/app.txt")

        link_path = svn_dir / "zzz_link"
        created_real_link = False
        if os.name == "nt":
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(svn_dir / "Dir")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            created_real_link = (mk.returncode == 0)
        else:
            try:
                link_path.symlink_to(svn_dir / "Dir")
                created_real_link = True
            except OSError:
                created_real_link = False

        if not created_real_link:
            # Restricted sandboxes block OS reparse-point creation; simulate a Junction whose Path.resolve() targets Dir.
            link_path.mkdir()

        real_resolve = Path.resolve

        def fake_resolve(p_self, strict=False):
            if not created_real_link and p_self == link_path:
                return real_resolve(svn_dir / "Dir", strict=strict)
            return real_resolve(p_self, strict=strict)

        try:
            with mock_patch.object(Path, "resolve", fake_resolve):
                smap = svn_api.wc_status_map(svn_dir, no_ignore=True)
                self.assertEqual(smap.get("zzz_link", {}).get("item"), "unversioned")
                self.assertNotEqual(smap.get("Dir", {}).get("item"), "unversioned")
                with self.assertRaisesRegex(Error, r"Refusing to delete modified target SVN file: Dir/app\.txt"):
                    merge(self.project, "a", "svn", paths=["Dir/app.txt"])
            self.assertEqual((svn_dir / "Dir" / "app.txt").read_bytes(), b"dir base\nprecious local svn edit\n")
        finally:
            if created_real_link and os.name != "nt":
                link_path.unlink()
            elif link_path.exists() or os.path.islink(link_path):
                os.rmdir(link_path)
        svn(svn_dir, "revert", "-R", ".")
        git(wt, "reset", "--hard", "HEAD~1")

        # 2) P2-5: PermissionError while scanning `.svnpatch.rej` files preserves already-parsed `rejected` & `skipped`!
        (wt / "app.txt").write_bytes(b"first\nfrom-wt\nthird\n")
        (wt / "other.txt").write_bytes(b"incoming other\n")
        git(wt, "add", "app.txt", "other.txt")
        git(wt, "commit", "-m", "edit app and add other")
        (svn_dir / "app.txt").write_bytes(b"first\nfrom-svn-conflict\nthird\n")
        (svn_dir / "other.txt").write_bytes(b"local unversioned other\n")
        with mock_patch("svnwt.svn_patch._collect_reject_files", side_effect=PermissionError("cannot scan rej dir")):
            res_scan = merge(self.project, "a", "svn", paths=["app.txt", "other.txt"])
        self.assertEqual(res_scan["status"], "incomplete")
        self.assertEqual(res_scan["rejected"], ["app.txt"])
        self.assertEqual([s["path"] for s in res_scan["skipped"]], ["other.txt"])
        self.assertIn("cannot scan rej dir", res_scan["reason"])
        svn(svn_dir, "revert", "-R", ".")
        (svn_dir / "app.txt.svnpatch.rej").unlink(missing_ok=True)
        (svn_dir / "other.txt").unlink()

        # 3) P2-2: OSError during workspace lock release AFTER real SVN merge succeeds MUST preserve
        #    status=`incomplete`, real `files`, and completed `groups` (never `rejected` with empty lists!).
        from svnwt.project import Project
        real_ws_lock = Project.workspace_lock

        @contextmanager
        def fail_on_unlock(proj_self, ws_name, timeout=None):
            with real_ws_lock(proj_self, ws_name, timeout=timeout):
                yield
            if ws_name == "svn":
                raise OSError("injected lock release failure")

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock_patch.object(Project, "workspace_lock", fail_on_unlock), \
                redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli_main(["-C", str(self.project_root), "merge", "a", "svn", "--path", "app.txt"])
        self.assertEqual(rc, 1)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["status"], "incomplete")
        self.assertEqual(payload["files"], ["app.txt"])
        self.assertEqual(len(payload["groups"]), 1)
        self.assertEqual(payload["groups"][0]["status"], "applied")
        self.assertIn("Lock release failed", payload["reason"])
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nfrom-wt\nthird\n")

        # 4) P2-1 & '@' PowerShell literal single-quote escaping prevents `$var` expansion and `@` splatting on Windows!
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
            self.assertEqual(_quote_cli_arg("@proj"), "'@proj'")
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
            ps_at_script = (
                f"& '{sys.executable}' -c 'import sys, json; print(json.dumps(sys.argv[1:]))' "
                f"{at_prefix[len('svnwt '):]} diff a"
            )
            parsed_at = json.loads(subprocess.check_output([ps_bin, "-NoProfile", "-Command", ps_at_script]).decode("utf-8"))
            self.assertEqual(parsed_at, ["-C", "@proj", "diff", "a"])

    def test_missing_or_removed_external_case_alias_refused_before_writing_main_repo(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        def _force_rmtree(path: Path):
            def _on_err(func, p, exc_info):
                os.chmod(p, 0o700)
                func(p)
            shutil.rmtree(path, onerror=_on_err)

        # Source worktree creates `Libs/new.txt` (case-alias of `libs` external) plus an unrelated main-repo edit.
        git(wt, "rm", "-r", "-f", "libs")
        (wt / "Libs").mkdir()
        (wt / "Libs" / "new.txt").write_bytes(b"wrong-repo payload\n")
        (wt / "app.txt").write_bytes(b"first\nmain-only-edit\nthird\n")
        git(wt, "add", "Libs/new.txt", "app.txt")
        git(wt, "commit", "-m", "add Libs/new.txt and edit app.txt")

        # Remove `libs` external checkout in target SVN so it becomes a missing external.
        _force_rmtree(svn_dir / "libs")

        # 1) Missing `libs` external + incoming `Libs/new.txt` MUST be rejected in both --dry-run and formal merge
        #    on case-insensitive targets (never registered into main SVN repo!).
        before = snapshot(svn_dir)
        with mock_patch("svnwt.svn_patch.is_case_insensitive", return_value=True):
            for dry in (True, False):
                with self.assertRaisesRegex(Error, r"External checkout is missing"):
                    merge(self.project, "a", "svn", paths=["Libs/new.txt"], dry_run=dry)
                self.assertEqual(snapshot(svn_dir), before)
                self.assertFalse((svn_dir / "Libs").exists())

        # Also verify real CLI on Windows (without mocking is_case_insensitive).
        if os.name == "nt":
            for flag in (["--dry-run"], []):
                res = self._run_cli("merge", "a", "svn", "--path", "Libs/new.txt", *flag)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                out = json.loads(res.stdout.decode("ascii"))
                self.assertEqual(out["status"], "rejected")
                self.assertIn("External checkout is missing", out["reason"])
                self.assertEqual(snapshot(svn_dir), before)
                self.assertFalse((svn_dir / "Libs").exists())

        # 2) Even if an unversioned `Libs/` directory exists on disk while `libs` external is missing,
        #    BOTH `Libs/new.txt` and `libs/lib.txt` must be rejected (ext.relative_to preserves declared name).
        (svn_dir / "Libs").mkdir()
        try:
            with mock_patch("svnwt.svn_patch.is_case_insensitive", return_value=True):
                with self.assertRaisesRegex(Error, r"External checkout is missing"):
                    merge(self.project, "a", "svn", paths=["Libs/new.txt"])
                with self.assertRaisesRegex(Error, r"External checkout is missing"):
                    merge(self.project, "a", "svn", paths=["libs/lib.txt"])
            # Reverse direction: `svnwt diff svn --path Libs` also reports missing external on case-insensitive FS.
            with mock_patch("svnwt.svn.is_case_insensitive", return_value=True):
                with self.assertRaisesRegex(Error, r"External checkout is missing"):
                    svn_api.local_changes(svn_dir, ("Libs",))
        finally:
            _force_rmtree(svn_dir / "Libs")

        # 3) Unrelated main-repo file (`app.txt`) still merges cleanly while `libs` external is missing.
        ok_main = merge(self.project, "a", "svn", paths=["app.txt"])
        self.assertEqual(ok_main["status"], "applied")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nmain-only-edit\nthird\n")
        svn(svn_dir, "revert", "app.txt")

        # 4) Even if `libs` external definition is removed from target SVN (no longer in missing_rels or actual_wcs,
        #    but still present in the source baseline manifest), `Libs/new.txt` MUST still be rejected on case-insensitive FS!
        svn(svn_dir, "propset", "svn:externals", "--", f"-r 2 {self.external_url} fixed\n", ".")
        before_removed = snapshot(svn_dir)
        with mock_patch("svnwt.svn_patch.is_case_insensitive", return_value=True):
            for dry in (True, False):
                with self.assertRaisesRegex(Error, r"Case-alias collision with SVN external path.*libs.*Libs"):
                    merge(self.project, "a", "svn", paths=["Libs/new.txt"], dry_run=dry)
                self.assertEqual(snapshot(svn_dir), before_removed)
                self.assertFalse((svn_dir / "Libs").exists())

        # 5) Multi-segment missing external (`vendor/sub`): case-alias parent (`Vendor/other.txt`) is rejected,
        #    while exact-case sibling (`vendor/other.txt`) merges cleanly into the main repo.
        svn(svn_dir, "propset", "svn:externals", "--", f"-r 2 {self.external_url} fixed\n{self.external_url} vendor/sub\n", ".")
        (wt / "Vendor").mkdir()
        (wt / "Vendor" / "other.txt").write_bytes(b"case-alias parent\n")
        git(wt, "add", "Vendor/other.txt")
        git(wt, "commit", "-m", "add Vendor/other.txt")
        before_nested = snapshot(svn_dir)
        with mock_patch("svnwt.svn_patch.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, r"Case-alias collision with SVN external path.*vendor.*Vendor"):
                merge(self.project, "a", "svn", paths=["Vendor/other.txt"], dry_run=True)
            with self.assertRaisesRegex(Error, r"Case-alias collision with SVN external path.*vendor.*Vendor"):
                merge(self.project, "a", "svn", paths=["Vendor/other.txt"], dry_run=False)
        self.assertEqual(snapshot(svn_dir), before_nested)
        git(wt, "rm", "-r", "-f", "Vendor")
        (wt / "vendor").mkdir()
        (wt / "vendor" / "other.txt").write_bytes(b"exact parent sibling\n")
        git(wt, "add", "vendor/other.txt")
        git(wt, "commit", "-m", "add exact vendor/other.txt")
        ok_sibling = merge(self.project, "a", "svn", paths=["vendor/other.txt"])
        self.assertEqual(ok_sibling["status"], "applied")
        self.assertEqual((svn_dir / "vendor" / "other.txt").read_bytes(), b"exact parent sibling\n")

    def test_scheduled_deleted_or_replaced_target_svn_file_refused_upfront_never_resurrected(self):
        # P1-1 regression: target SVN file locally scheduled as `D` (deleted) or `R` (replaced)
        # MUST be refused upfront (both with and without BASE SVN properties), never resurrected to `R`!
        wt = self.initialize()
        svn_dir = self.project.config.svn_path

        # Commit two files in remote SVN AFTER baseline so worktree sees them as additions while SVN WC has them versioned:
        # plain_del.txt (no properties) and prop_del.txt (has BASE custom SVN property).
        (self.seed / "plain_del.txt").write_bytes(b"remote plain\n")
        (self.seed / "prop_del.txt").write_bytes(b"remote with prop\n")
        svn(self.seed, "add", "plain_del.txt", "prop_del.txt")
        svn(self.seed, "propset", "custom", "v1", "prop_del.txt")
        svn(self.seed, "commit", "-m", "add plain_del and prop_del in remote svn")
        svn(svn_dir, "update")

        # Locally schedule both target SVN files for deletion (`D`).
        svn(svn_dir, "delete", "plain_del.txt", "prop_del.txt")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["plain_del.txt"]["item"], "deleted")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["prop_del.txt"]["item"], "deleted")

        # Worktree adds both files and edits an unrelated file app.txt.
        (wt / "plain_del.txt").write_bytes(b"wt added plain\n")
        (wt / "prop_del.txt").write_bytes(b"wt added prop\n")
        (wt / "app.txt").write_bytes(b"first\nwt-edit\nthird\n")
        git(wt, "add", "plain_del.txt", "prop_del.txt", "app.txt")
        git(wt, "commit", "-m", "add files colliding with scheduled-deleted svn targets")

        before = snapshot(svn_dir)
        for target_name in ("plain_del.txt", "prop_del.txt"):
            for dry in (True, False):
                with self.assertRaisesRegex(Error, r"scheduled for deletion or replacement.*" + target_name):
                    merge(self.project, "a", "svn", paths=[target_name, "app.txt"], dry_run=dry)
                cli_args = ("merge", "a", "svn", "--path", target_name, "--path", "app.txt")
                if dry:
                    cli_args += ("--dry-run",)
                proc = self._run_cli(*cli_args)
                self.assertEqual(proc.returncode, 1)
                payload = json.loads(proc.stdout.decode("ascii"))
                self.assertEqual(payload["status"], "rejected")
                self.assertIn("scheduled for deletion", payload["reason"])
                self.assertIn(target_name, payload["reason"])

        # Both target files MUST stay `deleted` (`D`, NEVER silently turned into `R`!), and app.txt stayed untouched.
        smap = svn_api.wc_status_map(svn_dir)
        self.assertEqual(smap["plain_del.txt"]["item"], "deleted")
        self.assertEqual(smap["prop_del.txt"]["item"], "deleted")
        self.assertEqual(snapshot(svn_dir), before)

        # Also verify a locally replaced (`R`) target SVN file is refused upfront.
        (svn_dir / "plain_del.txt").write_bytes(b"locally replaced\n")
        svn(svn_dir, "add", "plain_del.txt")
        self.assertEqual(svn_api.wc_status_map(svn_dir)["plain_del.txt"]["item"], "replaced")
        before_replaced = snapshot(svn_dir)
        with self.assertRaisesRegex(Error, r"scheduled for deletion or replacement.*plain_del\.txt"):
            merge(self.project, "a", "svn", paths=["plain_del.txt"])
        self.assertEqual(snapshot(svn_dir), before_replaced)


if __name__ == "__main__":
    unittest.main()
