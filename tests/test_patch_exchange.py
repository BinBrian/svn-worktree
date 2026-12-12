import os
from pathlib import Path
import unittest
from unittest.mock import patch as mock_patch

from svnwt.patch import apply, extract
from svnwt.process import Error, git, svn
from svnwt.project import Project
from svnwt import svn as svn_api

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot


class PatchExchangeTests(SvnwtTestCase):
    def test_svn_to_wt_includes_external_changes(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"svn edit\n")
        (svn_dir / "libs" / "lib.txt").write_bytes(b"external edit\n")
        (svn_dir / "untracked.txt").write_bytes(b"ignored untracked\n")
        data = extract(self.project, "svn")
        self.assertNotIn(b"untracked.txt", data)
        apply(self.project, "a", data)
        self.assertEqual((wt / "app.txt").read_bytes(), b"svn edit\n")
        self.assertEqual((wt / "libs" / "lib.txt").read_bytes(), b"external edit\n")
        self.assertFalse((wt / "untracked.txt").exists())

    def test_wt_to_svn_add_delete_and_staged_changes(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (wt / "app.txt").write_bytes(b"committed\n")
        (wt / "remove.txt").unlink()
        git(wt, "add", "--all")
        git(wt, "commit", "-m", "independent local history")
        (wt / "libs" / "lib.txt").write_bytes(b"staged lib\n")
        git(wt, "add", "libs/lib.txt")
        (wt / "libs" / "lib.txt").write_bytes(b"unstaged lib\n")
        (wt / "libs" / "new-dir").mkdir()
        (wt / "libs" / "new-dir" / "新文件.txt").write_bytes(b"new\n")
        # Untracked new files are ignored until git-added.
        data = extract(self.project, "a")
        self.assertNotIn("新文件".encode(), data)
        git(wt, "add", "libs/new-dir/新文件.txt")
        data = extract(self.project, "a")
        before = snapshot(svn_dir)
        if os.name == "nt":
            with self.assertRaisesRegex(Error, "ASCII SVN"):
                apply(self.project, "svn", data, dry_run=True)
            self.assertEqual(snapshot(svn_dir), before)
            git(wt, "rm", "--cached", "libs/new-dir/新文件.txt")
            (wt / "libs" / "new-dir" / "新文件.txt").rename(wt / "libs" / "new-dir" / "new-file.txt")
            git(wt, "add", "libs/new-dir/new-file.txt")
            data = extract(self.project, "a")
        apply(self.project, "svn", data, dry_run=True)
        self.assertEqual(snapshot(svn_dir), before)
        apply(self.project, "svn", data)
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"unstaged lib\n")
        states = {path.relative_to(svn_dir).as_posix(): status["item"] for path, status in svn_api.statuses(svn_dir)}
        self.assertEqual(states["remove.txt"], "deleted")
        added = "libs/new-dir/new-file.txt" if os.name == "nt" else "libs/new-dir/新文件.txt"
        self.assertEqual(states[added], "added")
        self.assertEqual(states["app.txt"], "modified")

    def test_wt_to_wt_base_and_conflict_leave_target_unchanged(self):
        wt = self.initialize()
        self.project.create("b")
        target = self.project.workspace("b")
        (wt / "app.txt").write_bytes(b"from a\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "commit")
        head = git(wt, "rev-parse", "HEAD").decode().strip()
        self.assertEqual(extract(self.project, "a", base=head), b"")
        data = extract(self.project, "a")
        (target / "app.txt").write_bytes(b"existing target work\n")
        before = snapshot(target)
        with self.assertRaises(Error):
            apply(self.project, "b", data)
        self.assertEqual(snapshot(target), before)
        (target / "app.txt").write_bytes(b"first\nsecond\nthird\n")
        apply(self.project, "b", data)
        self.assertEqual((target / "app.txt").read_bytes(), b"from a\n")

    def test_svn_wc_delete_extract_and_apply(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        svn(svn_dir, "delete", "remove.txt")
        data = extract(self.project, "svn")
        self.assertIn(b"remove.txt", data)
        res = apply(self.project, "a", data)
        self.assertEqual(res["files"], ["remove.txt"])
        self.assertFalse((wt / "remove.txt").exists())

    def test_crlf_bytes_and_empty_file_and_unicode_wt_transfer(self):
        (self.seed / "crlf.txt").write_bytes(b"a\r\nb\r\n")
        (self.seed / ".gitattributes").write_text("*.txt text eol=lf\n")
        svn(self.seed, "add", "crlf.txt", ".gitattributes")
        svn(self.seed, "commit", "-m", "line endings")
        wt = self.initialize()
        self.project.create("b")
        self.assertEqual((wt / "crlf.txt").read_bytes(), b"a\r\nb\r\n")
        (wt / "empty.txt").write_bytes(b"")
        (wt / "中文.txt").write_bytes(b"unicode path\n")
        git(wt, "add", "empty.txt", "中文.txt")
        apply(self.project, "b", extract(self.project, "a"))
        target = self.project.workspace("b")
        self.assertEqual((target / "empty.txt").read_bytes(), b"")
        self.assertEqual((target / "中文.txt").read_bytes(), b"unicode path\n")

    def test_patch_scope_wt_extraction_does_not_read_unrelated_files(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"selected change\n")
        original = Path.read_bytes
        def read(path):
            if path == wt / "binary.dat":
                raise AssertionError("Diff reads an unchanged file")
            return original(path)
        with mock_patch.object(Path, "read_bytes", read):
            data = extract(self.project, "a", paths=["app.txt"])
        self.assertIn(b"selected change", data)

    def test_patch_scope_apply_does_not_scan_target_or_run_doctor(self):
        wt = self.initialize()
        self.project.create("b")
        target = self.project.workspace("b")
        (wt / "app.txt").write_bytes(b"selected change\n")
        data = extract(self.project, "a")
        original = Path.read_bytes
        def read(path):
            if path == target / "binary.dat":
                raise AssertionError("Apply reads an unrelated target file")
            return original(path)
        with mock_patch.object(Path, "read_bytes", read), \
                mock_patch.object(Project, "doctor", side_effect=AssertionError("Apply must not run full doctor")):
            apply(self.project, "b", data)
        self.assertEqual((target / "app.txt").read_bytes(), b"selected change\n")

    def test_patch_scope_local_svn_ignores_unrelated_property_changes(self):
        self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"selected local change\n")
        svn(svn_dir, "propset", "custom", "value", "remove.txt")
        data = extract(self.project, "svn", paths=["app.txt"])
        self.assertIn(b"selected local change", data)
        self.assertNotIn(b"remove.txt", data)

    def test_git_history_content_is_read_in_one_batch(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"first change\n")
        (wt / "remove.txt").write_bytes(b"second change\n")
        with mock_patch("svnwt.patch.git", wraps=git) as commands:
            extract(self.project, "a")
        calls = [call for call in commands.call_args_list if "cat-file" in call.args]
        self.assertEqual(len(calls), 1)
        self.assertIn("--batch", calls[0].args)

    def test_apply_refuses_staged_changes_even_when_working_file_matches_head(self):
        wt = self.initialize()
        self.project.create("b")
        target = self.project.workspace("b")
        (wt / "app.txt").write_bytes(b"incoming change\n")
        data = extract(self.project, "a")
        original = (target / "app.txt").read_bytes()
        (target / "app.txt").write_bytes(b"valuable staged content\n")
        git(target, "add", "app.txt")
        (target / "app.txt").write_bytes(original)
        with self.assertRaisesRegex(Error, "local changes"):
            apply(self.project, "b", data)
        self.assertEqual((target / "app.txt").read_bytes(), original)
        self.assertEqual(git(target, "show", ":app.txt"), b"valuable staged content\n")

    def test_apply_inside_outer_git_repository_does_not_drop_new_files(self):
        # Create an enclosing outer Git repository around the project directory.
        git(self.root, "init", "--initial-branch=outer")
        wt = self.initialize()
        self.project.create("b")
        (wt / "brand_new.txt").write_bytes(b"new inside outer git\n")
        git(wt, "add", "brand_new.txt")
        data = extract(self.project, "a")
        res = apply(self.project, "b", data)
        self.assertEqual(res["files"], ["brand_new.txt"])
        self.assertEqual((self.project.workspace("b") / "brand_new.txt").read_bytes(), b"new inside outer git\n")

    def test_switched_svn_allows_extract_to_wt_but_refuses_apply_to_svn(self):
        wt = self.initialize()
        other_branch = (self.root / "repository").as_uri() + "/other-branch"
        svn(self.root, "copy", self.url, other_branch, "-m", "create other branch")
        svn_dir = self.project.config.svn_path
        svn(svn_dir, "switch", other_branch)
        (svn_dir / "app.txt").write_bytes(b"other branch edit\n")
        # Extracting a matching text diff from a switched SVN WC into a worktree is allowed.
        data = extract(self.project, "svn")
        res = apply(self.project, "a", data)
        self.assertEqual(res["files"], ["app.txt"])
        self.assertEqual((wt / "app.txt").read_bytes(), b"other branch edit\n")
        # Writing back to a switched SVN WC still checks configured URL.
        svn(svn_dir, "revert", "app.txt")
        with self.assertRaisesRegex(Error, "SVN working copy URL differs"):
            apply(self.project, "svn", extract(self.project, "a"))

    def test_apply_refuses_case_variant_ignored_and_type_replacement_on_case_insensitive_target(self):
        wt_a = self.initialize()
        self.project.create("b")
        wt_b = self.project.workspace("b")
        original = (wt_a / "app.txt").read_bytes()
        (wt_a / "app.txt").unlink()
        del_patch = extract(self.project, "a")

        # Case-variant file/directory type replacement in one patch on case-insensitive target.
        case_swap_patch = (
            b"diff --git a/App.txt b/App.txt\nnew file mode 100644\n--- /dev/null\n+++ b/App.txt\n@@ -0,0 +1 @@\n+x\n"
            b"diff --git a/app.txt/child.txt b/app.txt/child.txt\nnew file mode 100644\n--- /dev/null\n+++ b/app.txt/child.txt\n@@ -0,0 +1 @@\n+y\n"
        )
        case_dup_patch = (
            b"diff --git a/Dup.txt b/Dup.txt\nnew file mode 100644\n--- /dev/null\n+++ b/Dup.txt\n@@ -0,0 +1 @@\n+x\n"
            b"diff --git a/dup.txt b/dup.txt\nnew file mode 100644\n--- /dev/null\n+++ b/dup.txt\n@@ -0,0 +1 @@\n+y\n"
        )
        with mock_patch("svnwt.patch.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, "File/directory type replacement"):
                apply(self.project, "b", case_swap_patch, dry_run=True)
            with self.assertRaisesRegex(Error, "Case-colliding paths"):
                apply(self.project, "b", case_dup_patch, dry_run=True)

        if os.name == "nt":
            git(wt_b, "rm", "app.txt")
            (wt_b / ".gitignore").write_bytes(b"*.txt\n")
            git(wt_b, "add", ".gitignore")
            git(wt_b, "commit", "-m", "remove app.txt and ignore txt")
            ignored_path = wt_b / "APP.TXT"
            ignored_path.write_bytes(original)
            if (wt_b / "app.txt").exists():
                for dry in (True, False):
                    with self.assertRaisesRegex(Error, "local changes"):
                        apply(self.project, "b", del_patch, dry_run=dry)
                self.assertTrue(ignored_path.is_file())
                self.assertEqual(ignored_path.read_bytes(), original)

    def test_svn_apply_and_extract_batch_proplist_and_info_per_owning_wc(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        # Modify two files in main WC and one in external WC: apply should run 1 proplist per owning WC.
        (wt / "app.txt").write_bytes(b"mod app\n")
        (wt / "remove.txt").unlink()
        (wt / "libs" / "lib.txt").write_bytes(b"mod lib\n")
        data = extract(self.project, "a")
        with mock_patch("svnwt.patch.svn_api.xml", wraps=svn_api.xml) as xml_calls:
            apply(self.project, "svn", data)
        proplist_calls = [c for c in xml_calls.call_args_list if len(c.args) >= 2 and c.args[1] == "proplist"]
        self.assertEqual(len(proplist_calls), 2)

        # Now extract from SVN with 1 modified + 1 deleted in main WC and 1 modified in libs:
        # 1 batched info for deleted main WC item, 2 batched proplist -r BASE (1 per owning WC).
        svn(svn_dir, "revert", "-R", ".")
        svn(svn_dir, "revert", "-R", "libs")
        (svn_dir / "app.txt").write_bytes(b"svn mod 1\n")
        svn(svn_dir, "delete", "remove.txt")
        (svn_dir / "libs" / "lib.txt").write_bytes(b"svn lib mod\n")
        with mock_patch("svnwt.svn.xml", wraps=svn_api.xml) as svn_xml_calls:
            extracted = extract(self.project, "svn")
        self.assertIn(b"+svn mod 1", extracted)
        self.assertIn(b"+svn lib mod", extracted)
        self.assertIn(b"deleted file mode", extracted)
        info_calls = [c for c in svn_xml_calls.call_args_list if len(c.args) >= 2 and c.args[1] == "info"]
        proplist_calls = [c for c in svn_xml_calls.call_args_list if len(c.args) >= 2 and c.args[1] == "proplist"]
        self.assertEqual(len(info_calls), 1)
        self.assertEqual(len(proplist_calls), 2)

        # Batch proplist must still reject when one of the batched files has a BASE property.
        svn(svn_dir, "revert", "-R", ".")
        svn(svn_dir, "revert", "-R", "libs")
        svn(self.seed, "propset", "custom", "v1", "app.txt")
        svn(self.seed, "commit", "-m", "add base prop")
        svn(svn_dir, "update")
        (svn_dir / "app.txt").write_bytes(b"edit prop file\n")
        (svn_dir / "remove.txt").write_bytes(b"edit plain file\n")
        with self.assertRaisesRegex(Error, "app.txt"):
            extract(self.project, "svn")
        svn(svn_dir, "revert", "app.txt", "remove.txt")
        git(wt, "checkout", "--", ".")
        (wt / "app.txt").write_bytes(b"wt edit prop file\n")
        (wt / "remove.txt").write_bytes(b"wt edit plain file\n")
        with self.assertRaisesRegex(Error, "app.txt"):
            apply(self.project, "svn", extract(self.project, "a"), dry_run=True)

        # Batch svn info for deleted items must still reject a deleted directory removed from disk.
        (self.seed / "old_dir").mkdir()
        (self.seed / "old_dir" / "child.txt").write_bytes(b"c\n")
        svn(self.seed, "add", "old_dir")
        svn(self.seed, "commit", "-m", "add old_dir")
        svn(svn_dir, "update")
        svn(svn_dir, "delete", "old_dir")
        if (svn_dir / "old_dir").exists():
            (svn_dir / "old_dir").rmdir()
        with self.assertRaisesRegex(Error, "Directory additions/deletions"):
            extract(self.project, "svn")


if __name__ == "__main__":
    unittest.main()
