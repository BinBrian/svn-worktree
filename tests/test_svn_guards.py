import json
import os
import sys
import unittest
from unittest.mock import patch as mock_patch
import xml.etree.ElementTree as ET

from svnwt.worktree import create
from svnwt.maintenance import initialize
from svnwt.baseline import sync
from svnwt.state import read_state
from svnwt.exchange import _validate_delta_paths, merge
from svnwt.patch import _validate_raw_patch, extract
from svnwt.process import Error, git, run, svn
from svnwt import svn as svn_api

try:
    from tests.support import SvnwtTestCase
except ImportError:
    from support import SvnwtTestCase


class SourceIdentityTests(unittest.TestCase):
    def test_identity_checks_both_normalized_url_and_uuid(self):
        expected = "file:///repo/a%20b/"
        self.assertIsNone(svn_api.identity_mismatch("file:///repo/a b", "one", expected, "one"))
        self.assertEqual(svn_api.identity_mismatch(expected, "other", expected, "one"), "repository UUID")
        self.assertEqual(svn_api.identity_mismatch("file:///repo/A%20b", "one", expected, "one"), "URL")


class SvnGuardTests(SvnwtTestCase):
    def test_rejects_binary_property_mode_file_dir_swap_and_unsafe_patch(self):
        wt = self.initialize()
        create(self.project, "b")
        if os.name == "nt":
            git(wt, "update-index", "--chmod=+x", "app.txt")
        else:
            (wt / "app.txt").chmod(0o755)
        with self.assertRaisesRegex(Error, "mode changes"):
            extract(self.project, "a")
        if os.name == "nt":
            git(wt, "update-index", "--chmod=-x", "app.txt")
        else:
            (wt / "app.txt").chmod(0o644)
        (wt / "binary.dat").write_bytes(b"\0new")
        with self.assertRaises(Error):
            extract(self.project, "a")
        git(wt, "checkout", "--", "binary.dat")
        # File->dir type replacement in one patch is rejected explicitly.
        (wt / "app.txt").unlink()
        (wt / "app.txt").mkdir()
        (wt / "app.txt" / "child.txt").write_bytes(b"nested\n")
        git(wt, "add", "--all")
        with self.assertRaisesRegex(Error, "File/directory type replacement"):
            merge(self.project, "a", "svn")
        with self.assertRaisesRegex(Error, "File/directory type replacement"):
            _validate_delta_paths(read_state(self.project).workspace("b"), ["app.txt", "app.txt/child.txt"], is_svn=False)
        svn_dir = self.project.config.svn_path
        svn(svn_dir, "propset", "custom", "value", "app.txt")
        with self.assertRaises(Error):
            extract(self.project, "svn")
        with self.assertRaises(Error):
            _validate_delta_paths(read_state(self.project).workspace("b"), [".svn/evil"], is_svn=False)
        self.assertFalse((read_state(self.project).workspace("b") / ".svn").exists())
        bad_symlink_del = b"diff --git a/app.txt b/app.txt\ndeleted file mode 120000\n--- a/app.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-target\n"
        with self.assertRaisesRegex(Error, "unsupported"):
            _validate_raw_patch(bad_symlink_del)

    def test_svn_rejects_special_symlink_nested_git_and_detects_prop_conflict(self):
        self.initialize()
        svn_dir = self.project.config.svn_path
        # Property conflict must appear in dirty_paths for the file itself.
        svn(svn_dir, "propset", "k", "v1", "app.txt")
        svn(self.seed, "propset", "k", "v2", "app.txt")
        svn(self.seed, "commit", "-m", "prop conflict")
        svn(svn_dir, "update", "--accept", "postpone")
        self.assertIn("app.txt", svn_api.dirty_paths(svn_dir))
        with self.assertRaisesRegex(Error, "unsupported"):
            extract(self.project, "svn", paths=["app.txt"])
        # Nested .git committed to SVN must be rejected during sync.
        (self.seed / "sub" / ".git").mkdir(parents=True)
        (self.seed / "sub" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        svn(self.seed, "add", "sub")
        svn(self.seed, "commit", "-m", "nested git")
        with self.assertRaisesRegex(Error, "nested Git"):
            sync(self.project)

    def test_svn_special_symlink_is_rejected_on_all_platforms(self):
        self.checkout_svn()
        if os.name == "nt":
            (self.seed / "sym.txt").write_bytes(b"link app.txt")
            svn(self.seed, "add", "sym.txt")
            svn(self.seed, "propset", "svn:special", "*", "sym.txt")
        else:
            os.symlink("app.txt", self.seed / "sym.txt")
            svn(self.seed, "add", "sym.txt")
        svn(self.seed, "commit", "-m", "add symlink")
        with self.assertRaisesRegex(Error, "svn:special"):
            initialize(self.project)

    def test_status_and_scoped_diff_tolerate_unchecked_out_external_while_unscoped_rejects(self):
        self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"main edit\n")
        new_defs = f"{self.external_url} libs\n-r 2 {self.external_url} fixed\n{self.external_url} pending_ext\n"
        svn(svn_dir, "propset", "--", "svn:externals", new_defs, ".")
        # Status succeeds and reports the un-checked-out external.
        status = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "status"]))
        self.assertIn("pending_ext", status["svn"])
        # Scoped diff on main-tree file succeeds.
        scoped = extract(self.project, "svn", paths=["app.txt"])
        self.assertIn(b"+main edit", scoped)
        # Unscoped diff or diff touching pending_ext must still refuse.
        with self.assertRaisesRegex(Error, "External checkout is missing"):
            extract(self.project, "svn")
        with self.assertRaisesRegex(Error, "External checkout is missing"):
            extract(self.project, "svn", paths=["pending_ext"])

    def test_svn_local_changes_rejects_move_source_and_wc_locked_before_path_filter(self):
        self.initialize()
        svn_dir = self.project.config.svn_path
        # svn move must be rejected even when scoped only to the move source or destination.
        svn(svn_dir, "move", "app.txt", "renamed.txt")
        (svn_dir / "remove.txt").write_bytes(b"unrelated edit\n")
        with self.assertRaisesRegex(Error, "unsupported"):
            extract(self.project, "svn", paths=["app.txt"])
        with self.assertRaisesRegex(Error, "unsupported"):
            extract(self.project, "svn", paths=["renamed.txt"])
        with self.assertRaisesRegex(Error, "unsupported"):
            extract(self.project, "svn")
        # Unrelated path remains extractable.
        unrelated = extract(self.project, "svn", paths=["remove.txt"])
        self.assertIn(b"+unrelated edit", unrelated)
        svn(svn_dir, "revert", "-R", ".")
        if (svn_dir / "renamed.txt").exists():
            (svn_dir / "renamed.txt").unlink()

        # wc-locked="true" on root WC must refuse even when scoped to a child file.
        (svn_dir / "app.txt").write_bytes(b"edit under lock\n")
        real_xml = svn_api.xml
        def locked_root_xml(wc, *args):
            doc = real_xml(wc, *args)
            if args and args[0] == "status" and wc.resolve() == svn_dir.resolve():
                target = doc.find("target")
                entry = ET.SubElement(target, "entry", {"path": str(svn_dir)})
                ET.SubElement(entry, "wc-status", {"item": "normal", "props": "none", "wc-locked": "true"})
            return doc
        with mock_patch("svnwt.svn.xml", side_effect=locked_root_xml):
            with self.assertRaisesRegex(Error, "locked"):
                extract(self.project, "svn", paths=["app.txt"])
            with self.assertRaisesRegex(Error, "locked"):
                extract(self.project, "svn")

        # wc-locked="true" on external WC refuses unscoped and external-scoped, allows unrelated main file.
        def locked_ext_xml(wc, *args):
            doc = real_xml(wc, *args)
            if args and args[0] == "status" and wc.resolve() == (svn_dir / "libs").resolve():
                target = doc.find("target")
                entry = ET.SubElement(target, "entry", {"path": str(svn_dir / "libs")})
                ET.SubElement(entry, "wc-status", {"item": "normal", "props": "none", "wc-locked": "true"})
            return doc
        with mock_patch("svnwt.svn.xml", side_effect=locked_ext_xml):
            with self.assertRaisesRegex(Error, "locked"):
                extract(self.project, "svn")
            with self.assertRaisesRegex(Error, "locked"):
                extract(self.project, "svn", paths=["libs/lib.txt"])
            scoped = extract(self.project, "svn", paths=["app.txt"])
            self.assertIn(b"+edit under lock", scoped)

    def test_svn_local_changes_case_insensitive_path_rejects_switched_tree_conflict_and_props(self):
        self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"unrelated clean edit\n")
        (svn_dir / "libs" / "untracked.txt").write_bytes(b"unversioned ignored by guard\n")
        real_xml = svn_api.xml

        for label, extra_attrs in (
            ("switched", {"item": "normal", "props": "none", "switched": "true"}),
            ("tree-conflicted", {"item": "normal", "props": "none", "tree-conflicted": "true"}),
            ("props", {"item": "normal", "props": "modified"}),
        ):
            with self.subTest(case=label):
                def injected_xml(wc, *args, _attrs=extra_attrs):
                    doc = real_xml(wc, *args)
                    if args and args[0] == "status" and wc.resolve() == (svn_dir / "libs").resolve():
                        target = doc.find("target")
                        entry = ET.SubElement(target, "entry", {"path": str(svn_dir / "libs")})
                        ET.SubElement(entry, "wc-status", _attrs)
                    return doc

                with mock_patch("svnwt.svn.is_case_insensitive", return_value=True), \
                        mock_patch("svnwt.svn.xml", side_effect=injected_xml):
                    with self.assertRaisesRegex(Error, "unsupported"):
                        svn_api.local_changes(svn_dir, ("Libs",))
                    with self.assertRaisesRegex(Error, "unsupported"):
                        svn_api.local_changes(svn_dir, ("Libs/lib.txt",))
                    # Unrelated path remains extractable.
                    before, after = svn_api.local_changes(svn_dir, ("app.txt",))
                    self.assertEqual(after.get("app.txt"), b"unrelated clean edit\n")

        # Plain unversioned file inside libs does NOT trigger rejection when scoped to Libs.
        with mock_patch("svnwt.svn.is_case_insensitive", return_value=True):
            before, after = svn_api.local_changes(svn_dir, ("Libs",))
            self.assertEqual((before, after), ({}, {}))


if __name__ == "__main__":
    unittest.main()
