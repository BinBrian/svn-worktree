"""Check SVN transfer authorization, recovery and native result evidence."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot

from svnwt import svn as svn_api
from svnwt.cli import main
from svnwt.config import Config, Project
from svnwt.process import CommandResult, Error, git, svn, svn_capture
from svnwt.delta import FileDelta
from svnwt.svn_merge import _expected_notifications
from svnwt.svn_plan import PlannedDelta, plan_groups


class PlanContractTests(unittest.TestCase):
    def test_empty_file_and_absence_are_distinct(self):
        created = FileDelta("zero", None, b"")
        deleted = FileDelta("zero", b"", None)
        self.assertEqual(_expected_notifications(PlannedDelta(created, native=True)), ("added",))
        self.assertEqual(_expected_notifications(PlannedDelta(deleted, native=True, merge_r1=b"")), ("deleted",))
        self.assertEqual(_expected_notifications(PlannedDelta(created, native=False)), ())


class SvnMergeSafetyTests(SvnwtTestCase):
    def setUp(self):
        super().setUp()
        with redirect_stderr(io.StringIO()):
            self.wt = self.initialize()

    def transfer(self, *args):
        out, log = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(log):
            code = main(["-C", str(self.project_root), "merge", "a", "svn", *args])
        self.assertTrue(out.getvalue(), log.getvalue())
        return code, json.loads(out.getvalue()), log.getvalue()

    def test_plan_declares_authorized_files_and_only_necessary_parents(self):
        (self.wt / "folder").mkdir()
        (self.wt / "folder/empty").write_bytes(b"")
        (self.wt / "pending").write_bytes(b"same\n")
        (self.svn_path / "pending").write_bytes(b"same\n")
        (self.wt / "remove.txt").unlink()
        git(self.wt, "add", "-A")
        plans = []

        def inspect(*args, **kwargs):
            plans.extend(plan_groups(*args, **kwargs))
            return plans

        before = snapshot(self.svn_path)
        with patch("svnwt.svn_merge.plan_groups", inspect):
            code, result, _ = self.transfer("--dry-run", "--force")
        self.assertEqual(code, 0, result)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].added_dirs, {"folder"})
        self.assertEqual(plans[0].added_files, {"folder/empty", "pending"})
        self.assertEqual(plans[0].deleted_files, {"remove.txt"})
        self.assertEqual(before, snapshot(self.svn_path))
        self.assertEqual(self.transfer("--force")[0], 0)

    def test_warnings_block_other_groups(self):
        (self.wt / "app.txt").write_bytes(b"clean change\n")
        (self.wt / "libs/lib.txt").unlink()
        (self.svn_path / "libs/lib.txt").write_bytes(b"unique local content\n")
        before = snapshot(self.svn_path)
        code, result, _ = self.transfer()
        self.assertEqual((code, result["status"]), (1, "rejected"))
        self.assertEqual(result["warnings"][0]["path"], "libs/lib.txt")
        self.assertEqual(snapshot(self.svn_path), before)

    def test_ignored_external_leaf_or_parent_blocks_all_groups(self):
        (self.wt / "app.txt").write_bytes(b"clean change\n")
        root = self.svn_path / "libs"
        svn(root, "propset", "svn:ignore", "blocked*", ".")
        (root / "blocked.txt").write_bytes(b"private\n")
        (root / "blocked_dir").mkdir()
        (self.wt / "libs/blocked.txt").write_bytes(b"new\n")
        (self.wt / "libs/blocked_dir").mkdir()
        (self.wt / "libs/blocked_dir/new.txt").write_bytes(b"new\n")
        git(self.wt, "add", "libs")
        before = snapshot(self.svn_path), svn_api.wc_status_map(root, no_ignore=True)
        for path in ["blocked.txt", "blocked_dir/new.txt"]:
            for flags in [(), ("--dry-run",), ("--force",), ("--dry-run", "--force")]:
                code, data, _ = self.transfer("--path", "app.txt", "--path", "libs/" + path, *flags)
                self.assertEqual((code, data["status"]), (1, "rejected"), data)
                self.assertIn("Ignored SVN path", data["reason"])
                self.assertEqual((snapshot(self.svn_path), svn_api.wc_status_map(root, no_ignore=True)), before)

    def test_file_becoming_directory_after_planning_cannot_be_force_deleted(self):
        from svnwt.svn_merge import _execute_forced_action
        (self.wt / "remove.txt").unlink()
        target = self.svn_path / "remove.txt"
        target.write_bytes(b"local edit\n")

        def change_type(*args):
            target.unlink()
            target.mkdir()
            (target / "sibling").write_bytes(b"keep\n")
            return _execute_forced_action(*args)

        with patch("svnwt.svn_merge._execute_forced_action", side_effect=change_type):
            code, result, _ = self.transfer("--force")
        self.assertEqual((code, result["status"], result["forced"]), (1, "incomplete", []))
        self.assertIn("regular SVN target file", result["reason"])
        self.assertEqual((target / "sibling").read_bytes(), b"keep\n")

    def test_missing_directory_is_not_a_file_deletion(self):
        (self.wt / "remove.txt").unlink()
        svn(self.seed, "delete", "remove.txt")
        directory = self.seed / "remove.txt"
        directory.mkdir()
        (directory / "child.txt").write_bytes(b"retained child\n")
        svn(self.seed, "add", "remove.txt")
        svn(self.seed, "propset", "example", "value", "remove.txt/child.txt")
        svn(self.seed, "commit", "-m", "replace a file by a directory")
        svn(self.svn_path, "update")
        target = self.svn_path / "remove.txt"
        (target / "child.txt").unlink()
        target.rmdir()
        self.assertIn(b'kind="dir"', svn(self.svn_path, "info", "--xml", "remove.txt"))
        before = svn_api.wc_status_map(self.svn_path)
        self.assertEqual(before["remove.txt"]["item"], "missing")
        for flags in [("--force", "--dry-run"), ("--force",)]:
            code, rejected, _ = self.transfer(*flags)
            self.assertEqual((code, rejected["status"]), (1, "rejected"))
            self.assertEqual(svn_api.wc_status_map(self.svn_path), before)
        preview = self.transfer("--dry-run")[1]
        result = self.transfer()[1]
        diff = svn(self.svn_path, "diff", "--summarize", "remove.txt")
        self.assertEqual((preview["status"], result["status"]), ("rejected", "rejected"), diff)
        self.assertEqual(svn_api.wc_status_map(self.svn_path), before)

    def test_force_rejects_three_nontext_targets(self):
        git(self.wt, "rm", "app.txt", "remove.txt")
        svn(self.svn_path, "delete", "--keep-local", "app.txt")
        svn(self.svn_path, "delete", "remove.txt")
        svn(self.svn_path, "commit", "-m", "remove one file", "remove.txt")
        (self.wt / "extra").mkdir()
        (self.wt / "extra/sub.txt").write_bytes(b"git\n")
        git(self.wt, "add", "extra/sub.txt")
        files = {"app.txt": b"\0kept", "remove.txt": b"\xffnot utf8", "extra": b"\0ancestor"}
        for name, content in files.items():
            (self.svn_path / name).write_bytes(content)
        for name, content in files.items():
            with self.subTest(name=name):
                normal = self.transfer("--path", name)[1]
                self.assertEqual(normal["status"], "rejected")
                self.assertNotIn("warnings", normal)
                flags = ["--force", "--path", name]
                preview = self.transfer("--dry-run", *flags)[1]
                result = self.transfer(*flags)[1]
                self.assertEqual((preview["status"], result["status"]), ("rejected", "rejected"), result)
                self.assertEqual((self.svn_path / name).read_bytes(), content)

    def test_keep_local_survives_interruption_between_revert_and_restore(self):
        (self.wt / "app.txt").write_bytes(b"new\nsecond\nthird\n")
        svn(self.svn_path, "delete", "--keep-local", "app.txt")
        kept = b"first\nsecond\nmy unique local edit\n"
        (self.svn_path / "app.txt").write_bytes(kept)

        def stop_after_revert(cwd, *args, **kwargs):
            output = svn(cwd, *args, **kwargs)
            # The CLI resolves the project root, which may alias the test's temp directory.
            if args[0] == "revert" and self.svn_path.samefile(cwd):
                raise KeyboardInterrupt
            return output

        with patch("svnwt.svn_merge.svn", side_effect=stop_after_revert):
            code, result, _ = self.transfer("--force")
        self.assertEqual((code, result["status"]), (130, "incomplete"), result)
        self.assertTrue(result["interrupted"])
        self.assertEqual(result["forced"], [])
        self.assert_recovery_copy(result, kept)

    def assert_recovery_copy(self, result, kept):
        backups = list(self.svn_path.glob(".svnwt-keep-*.bak"))
        self.assertEqual(len(backups), 1, result)
        self.assertEqual(backups[0].read_bytes(), kept)
        self.assertIn(backups[0].name, result["reason"])

    def test_keep_local_disjoint_lines_preview(self):
        (self.wt / "app.txt").write_bytes(b"git\nsecond\nthird\n")
        svn(self.svn_path, "delete", "--keep-local", "app.txt")
        (self.svn_path / "app.txt").write_bytes(b"first\nsecond\nsvn\n")
        before = snapshot(self.svn_path)
        preview = self.transfer("--force", "--dry-run")
        self.assertEqual(snapshot(self.svn_path), before)
        result = self.transfer("--force")
        self.assertEqual(result[0], 0, result)
        self.assertEqual((self.svn_path / "app.txt").read_bytes(), b"git\nsecond\nsvn\n")
        self.assertEqual((preview[0], preview[1]["conflicts"]), (0, []))
        self.assertFalse(list(self.svn_path.glob(".svnwt-keep-*.bak")))

    def test_keep_local_overlap_and_normal_change_preview(self):
        (self.wt / "app.txt").write_bytes(b"git\nsecond\nthird\n")
        (self.wt / "remove.txt").write_bytes(b"ordinary update\n")
        svn(self.svn_path, "delete", "--keep-local", "app.txt")
        kept = b"svn\nsecond\nthird\n"
        (self.svn_path / "app.txt").write_bytes(kept)
        before = snapshot(self.svn_path)
        status = svn_api.wc_status_map(self.svn_path)
        for flags in [("--dry-run", "--force"), ("--force",)]:
            code, result, _ = self.transfer(*flags)
            self.assertEqual((code, result["status"]), (3, "conflicted"), result)
            self.assertEqual(result["conflicts"], [{"path": "app.txt", "type": "content"}])
            if result["dry_run"]:
                self.assertEqual(snapshot(self.svn_path), before)
                self.assertEqual(svn_api.wc_status_map(self.svn_path), status)
            self.assertFalse(list(self.project.meta.glob("svnmerge-*")))
        self.assertEqual((self.svn_path / "app.txt.working").read_bytes(), kept)
        self.assertEqual((self.svn_path / "remove.txt").read_bytes(), b"ordinary update\n")

    def test_status_failure_retains_native_conflict(self):
        (self.wt / "app.txt").write_bytes(b"first\ngit\nthird\n")
        (self.svn_path / "app.txt").write_bytes(b"first\nsvn\nthird\n")
        with patch("svnwt.svn_merge.svn_api.wc_status_map", side_effect=Error("status failed")):
            code, result, log = self.transfer()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("C    app.txt", log)
        self.assertEqual(svn_api.wc_status_map(self.svn_path)["app.txt"]["item"], "conflicted")
        self.assertEqual(result["conflicts"], [{"path": "app.txt", "type": "content"}])
        self.assertEqual(result["groups"][0]["conflicts"], result["conflicts"])

    def test_mismatched_preview_notification_is_not_deletion_evidence(self):
        (self.wt / "remove.txt").unlink()

        def wrong_notification(cwd, *args, **kwargs):
            if args[0] == "merge":
                return CommandResult(0, b"U    remove.txt\n", b"")
            return svn_capture(cwd, *args, **kwargs)

        with patch("svnwt.svn_merge.svn_capture", side_effect=wrong_notification):
            code, result, _ = self.transfer("--dry-run")
        self.assertEqual((code, result["status"]), (1, "incomplete"))

    def test_unexpected_conflict_notification_must_be_investigated(self):
        (self.wt / "app.txt").write_bytes(b"git\nsecond\nthird\n")

        def extra_conflict(cwd, *args, **kwargs):
            result = svn_capture(cwd, *args, **kwargs)
            if args[0] == "merge":
                result.stdout += b"C    unexpected.txt\n"
            return result

        with patch("svnwt.svn_merge.svn_capture", side_effect=extra_conflict):
            code, result, _ = self.transfer()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("unexpected.txt", result["reason"])


    def test_failed_atomic_restore_reports_kept_file(self):
        (self.wt / "app.txt").write_bytes(b"git\n")
        svn(self.svn_path, "delete", "--keep-local", "app.txt")
        kept = b"my uncommitted edit\n"
        (self.svn_path / "app.txt").write_bytes(kept)
        with patch("svnwt.svn_merge.atomic_write_bytes", side_effect=OSError("disk full")):
            code, result, _ = self.transfer("--force")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("disk full", result["reason"])
        self.assertEqual(result["forced"], [])
        self.assert_recovery_copy(result, kept)

    def test_missing_file_requires_authorization_to_schedule_deletion(self):
        (self.wt / "remove.txt").unlink()
        (self.svn_path / "remove.txt").unlink()
        for flags in [(), ("--dry-run",)]:
            code, result, _ = self.transfer(*flags)
            self.assertEqual((code, result["status"]), (1, "rejected"))
            self.assertEqual(result["warnings"][0]["kind"], "delete_missing")
            self.assertEqual(svn_api.wc_status_map(self.svn_path)["remove.txt"]["item"], "missing")
        code, result, _ = self.transfer("--force")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["forced"][0]["action"], "delete_missing")
        self.assertEqual(svn_api.wc_status_map(self.svn_path)["remove.txt"]["item"], "deleted")

    def test_local_edit_equal_to_old_preimage_still_blocks_deletion(self):
        (self.seed / "remove.txt").write_bytes(b"new upstream content\n")
        svn(self.seed, "commit", "-m", "change upstream file")
        svn(self.svn_path, "update")
        (self.svn_path / "remove.txt").write_bytes((self.wt / "remove.txt").read_bytes())
        self.assertEqual(svn_api.wc_status_map(self.svn_path)["remove.txt"]["item"], "modified")
        (self.wt / "remove.txt").unlink()
        (self.wt / "app.txt").write_bytes(b"independent change\n")
        before = snapshot(self.svn_path)
        for flags in [("--dry-run",), ()]:
            code, result, _ = self.transfer(*flags)
            self.assertEqual((code, result["status"]), (1, "rejected"))
            self.assertEqual(result["warnings"][0]["kind"], "delete_vs_edit")
            self.assertEqual(snapshot(self.svn_path), before)

    def test_local_add_equal_to_preimage_requires_force_to_delete(self):
        svn(self.svn_path, "delete", "remove.txt")
        svn(self.svn_path, "commit", "-m", "delete file")
        (self.svn_path / "remove.txt").write_bytes((self.wt / "remove.txt").read_bytes())
        svn(self.svn_path, "add", "remove.txt")
        (self.wt / "remove.txt").unlink()
        self.assertEqual(self.transfer()[1]["status"], "rejected")
        self.assertEqual(svn_api.wc_status_map(self.svn_path)["remove.txt"]["item"], "added")
        code, result, _ = self.transfer("--force")
        self.assertEqual(code, 0, result)
        self.assertFalse((self.svn_path / "remove.txt").exists())
        self.assertNotIn("remove.txt", svn_api.wc_status_map(self.svn_path))

    def test_missing_subtree_blocks_forced_directory_replacement(self):
        sub = self.seed / "obs/sub"
        sub.mkdir(parents=True)
        (sub / "hidden.txt").write_bytes(b"tracked\n")
        svn(self.seed, "add", "obs")
        svn(self.seed, "commit", "-m", "add a directory tree")
        svn(self.svn_path, "update")
        (self.svn_path / "obs/sub/hidden.txt").unlink()
        (self.svn_path / "obs/sub").rmdir()
        (self.wt / "obs").write_bytes(b"new file\n")
        git(self.wt, "add", "obs")
        status = svn_api.wc_status_map(self.svn_path)
        for flags in [("--dry-run", "--force"), ("--force",)]:
            code, result, _ = self.transfer(*flags)
            self.assertEqual((code, result["status"]), (1, "rejected"))
            self.assertIn("target directory: obs", result["reason"])
            self.assertEqual(svn_api.wc_status_map(self.svn_path), status)

    def test_equal_target_cannot_change_despite_update_notification(self):
        for root in (self.wt, self.svn_path):
            (root / "app.txt").write_bytes(b"same edit\n")

        def unexpected_update(cwd, *args, **kwargs):
            if args[0] == "merge":
                (self.svn_path / "app.txt").write_bytes(b"unexpected\n")
                return CommandResult(0, b"U    app.txt\n", b"")
            return svn_capture(cwd, *args, **kwargs)

        with patch("svnwt.svn_merge.svn_capture", side_effect=unexpected_update):
            code, result, _ = self.transfer()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("app.txt", result["reason"])

    def test_empty_edit_requires_authorization_and_preserves_native_conflict(self):
        (self.wt / "app.txt").write_bytes(b"")
        (self.svn_path / "app.txt").write_bytes(b"first\nmine\nthird\n")
        before = snapshot(self.svn_path)
        for flags in [(), ("--dry-run",)]:
            code, result, _ = self.transfer(*flags)
            self.assertEqual((code, result["status"]), (1, "rejected"))
            self.assertEqual(result["warnings"][0]["kind"], "empty_edit_onto_nonempty")
            self.assertEqual(snapshot(self.svn_path), before)
        for flags in [("--dry-run", "--force"), ("--force",)]:
            code, result, _ = self.transfer(*flags)
            self.assertEqual((code, result["status"]), (3, "conflicted"), result)
        self.assertEqual((self.svn_path / "app.txt.working").read_bytes(), before["app.txt"])

    def test_binary_collateral_blocks_force_before_other_writes(self):
        (self.wt / "app.txt").write_bytes(b"git\n")
        (self.wt / "obstacle").write_bytes(b"git\n")
        git(self.wt, "add", "obstacle")
        (self.svn_path / "obstacle").mkdir()
        (self.svn_path / "obstacle/data.tmp").write_bytes(b"\0local")
        before = snapshot(self.svn_path)
        for flags in [(), ("--dry-run",), ("--force", "--dry-run"), ("--force",)]:
            code, result, _ = self.transfer(*flags)
            self.assertEqual((code, result["status"]), (1, "rejected"))
            self.assertNotIn("warnings", result)
            self.assertIn("target directory: obstacle", result["reason"])
            self.assertEqual(snapshot(self.svn_path), before)

    def test_preview_preparation_interrupt_and_cleanup_error_keep_both_causes(self):
        (self.wt / "app.txt").write_bytes(b"git\n")
        from svnwt.files import rmtree_readonly

        def fail_after_cleanup(path):
            rmtree_readonly(path)
            raise OSError("cleanup failed")

        for failure, code in [(KeyboardInterrupt(), 130), (Error("preparation failed"), 1)]:
            with self.subTest(code=code), patch("svnwt.svn_merge._build_delta_repo", side_effect=failure), \
                    patch("svnwt.svn_merge.rmtree_readonly", side_effect=fail_after_cleanup):
                rc, result, _ = self.transfer("--dry-run")
                self.assertEqual((rc, result["status"]), (code, "incomplete"))
                self.assertEqual(result["groups"][0]["status"], "incomplete")
                self.assertIn("cleanup failed", result["reason"])
                self.assertIn("Interrupted" if code == 130 else "preparation failed", result["reason"])

        with patch("svnwt.svn_merge._build_delta_repo", side_effect=Error("preparation failed")), \
                patch("svnwt.svn_merge.rmtree_readonly", side_effect=fail_after_cleanup):
            rc, result, _ = self.transfer()
            self.assertEqual((rc, result["status"]), (1, "rejected"))
            self.assertIn("preparation failed", result["reason"])
            self.assertIn("cleanup failed", result["reason"])


class LongMergePathTests(SvnwtTestCase):
    def test_pristine_beyond_windows_max_path_removed_after_conflict(self):
        root = self.root / ("p" * max(1, 164 - len(str(self.root))))
        root.mkdir()
        self.svn_path = root / "checkout"
        self.project = Project(Config.build(root, self.url, self.repo_uuid, "checkout"))
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"git\n")
        (self.svn_path / "app.txt").write_bytes(b"svn\n")
        for flags in [("--dry-run",), ()]:
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                code = main(["-C", str(root), "merge", "a", "svn", *flags])
            self.assertEqual(code, 3, out.getvalue())
            self.assertFalse(list(self.project.meta.glob("svnmerge-*")))
