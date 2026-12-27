import os
from pathlib import Path
import unittest
from unittest.mock import patch as mock_patch

from svnwt.worktree import create
from svnwt.state import read_state
from svnwt.delta import FileDelta
from svnwt.exchange import _validate_delta_paths, create_from_svn, merge
from svnwt.patch import _verify_generated_patch, extract
from svnwt.process import Error, git, svn
from svnwt import process, svn as svn_api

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
        res = merge(self.project, "svn", "a")
        self.assertEqual(res["status"], "applied")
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
        before = snapshot(svn_dir)
        if os.name == "nt":
            with self.assertRaisesRegex(Error, "ASCII SVN"):
                merge(self.project, "a", "svn", dry_run=True)
            self.assertEqual(snapshot(svn_dir), before)
            git(wt, "rm", "--cached", "libs/new-dir/新文件.txt")
            (wt / "libs" / "new-dir" / "新文件.txt").rename(wt / "libs" / "new-dir" / "new-file.txt")
            git(wt, "add", "libs/new-dir/new-file.txt")
        dry = merge(self.project, "a", "svn", dry_run=True)
        self.assertEqual(dry["status"], "applied")
        self.assertEqual(snapshot(svn_dir), before)
        res = merge(self.project, "a", "svn")
        self.assertEqual(res["status"], "applied")
        self.assertEqual((svn_dir / "libs" / "lib.txt").read_bytes(), b"unstaged lib\n")
        states = {path.relative_to(svn_dir).as_posix(): status["item"] for path, status in svn_api.statuses(svn_dir)}
        self.assertEqual(states["remove.txt"], "deleted")
        added = "libs/new-dir/new-file.txt" if os.name == "nt" else "libs/new-dir/新文件.txt"
        self.assertEqual(states[added], "added")
        self.assertEqual(states["app.txt"], "modified")

    def test_wt_base_extraction_and_svn_to_wt_dirty_target_rejected_leaving_target_unchanged(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (wt / "app.txt").write_bytes(b"from a\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "commit")
        head = git(wt, "rev-parse", "HEAD").decode().strip()
        self.assertEqual(extract(self.project, "a", base=head), b"")

        # Dirty target worktree is rejected upfront and left untouched when merging from svn.
        create(self.project, "b")
        target = read_state(self.project).workspace("b")
        (svn_dir / "app.txt").write_bytes(b"from svn\n")
        (target / "app.txt").write_bytes(b"existing target work\n")
        before = snapshot(target)
        with self.assertRaisesRegex(Error, "uncommitted or untracked changes"):
            merge(self.project, "svn", "b")
        self.assertEqual(snapshot(target), before)
        (target / "app.txt").write_bytes(b"first\nsecond\nthird\n")
        ok = merge(self.project, "svn", "b")
        self.assertEqual(ok["status"], "applied")
        self.assertEqual((target / "app.txt").read_bytes(), b"from svn\n")

    def test_svn_wc_delete_extract_and_apply(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        svn(svn_dir, "delete", "remove.txt")
        data = extract(self.project, "svn")
        self.assertIn(b"remove.txt", data)
        res = merge(self.project, "svn", "a")
        self.assertEqual(res["files"], ["remove.txt"])
        self.assertEqual(res["status"], "applied")
        self.assertFalse((wt / "remove.txt").exists())

    def test_crlf_bytes_and_empty_file_and_unicode_diff_and_transfer(self):
        (self.seed / "crlf.txt").write_bytes(b"a\r\nb\r\n")
        (self.seed / ".gitattributes").write_text("*.txt text eol=lf\n")
        svn(self.seed, "add", "crlf.txt", ".gitattributes")
        svn(self.seed, "commit", "-m", "line endings")
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        create(self.project, "b")
        target = read_state(self.project).workspace("b")
        self.assertEqual((wt / "crlf.txt").read_bytes(), b"a\r\nb\r\n")
        (wt / "empty.txt").write_bytes(b"")
        (wt / "中文.txt").write_bytes(b"unicode path\n")
        git(wt, "add", "empty.txt", "中文.txt")
        diff_data = extract(self.project, "a")
        self.assertIn(b"empty.txt", diff_data)
        self.assertIn("中文.txt".encode("utf-8"), diff_data)
        self.assertIn(b"+unicode path", diff_data)
        # Transfer empty file through svn boundary and back to worktree b (and unicode path on POSIX).
        (svn_dir / "empty.txt").write_bytes(b"")
        svn(svn_dir, "add", "empty.txt")
        if os.name != "nt":
            (svn_dir / "中文.txt").write_bytes(b"unicode path\n")
            svn(svn_dir, "add", "中文.txt")
        res = merge(self.project, "svn", "b")
        self.assertEqual(res["status"], "applied")
        self.assertEqual((target / "empty.txt").read_bytes(), b"")
        if os.name != "nt":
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

    def test_patch_scope_merge_to_wt_does_not_scan_target_or_run_doctor(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"selected change\n")
        original = Path.read_bytes
        def read(path):
            if path == wt / "binary.dat":
                raise AssertionError("Merge reads an unrelated target file")
            return original(path)
        with mock_patch.object(Path, "read_bytes", read), \
                mock_patch("svnwt.maintenance.doctor", side_effect=AssertionError("Merge must not run full doctor")):
            res = merge(self.project, "svn", "a")
        self.assertEqual(res["status"], "applied")
        self.assertEqual((wt / "app.txt").read_bytes(), b"selected change\n")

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
        with mock_patch("svnwt.process.git", wraps=git) as commands:
            extract(self.project, "a")
        calls = [call for call in commands.call_args_list if "cat-file" in call.args]
        self.assertEqual(len(calls), 1)
        self.assertIn("--batch", calls[0].args)

    def test_merge_to_wt_refuses_staged_changes_even_when_working_file_matches_head(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"incoming change\n")
        original = (wt / "app.txt").read_bytes()
        (wt / "app.txt").write_bytes(b"valuable staged content\n")
        git(wt, "add", "app.txt")
        (wt / "app.txt").write_bytes(original)
        with self.assertRaisesRegex(Error, "uncommitted or untracked changes"):
            merge(self.project, "svn", "a")
        self.assertEqual((wt / "app.txt").read_bytes(), original)
        self.assertEqual(git(wt, "show", ":app.txt"), b"valuable staged content\n")

    def test_merge_inside_outer_git_repository_does_not_drop_new_files(self):
        # Create an enclosing outer Git repository around the project directory.
        git(self.root, "init", "--initial-branch=outer")
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "brand_new.txt").write_bytes(b"new inside outer git\n")
        svn(svn_dir, "add", "brand_new.txt")
        res = merge(self.project, "svn", "a")
        self.assertEqual(res["files"], ["brand_new.txt"])
        self.assertEqual((wt / "brand_new.txt").read_bytes(), b"new inside outer git\n")

    def test_switched_svn_allows_diff_but_refuses_merge_in_both_directions(self):
        wt = self.initialize()
        other_branch = (self.root / "repository").as_uri() + "/other-branch"
        svn(self.root, "copy", self.url, other_branch, "-m", "create other branch")
        svn_dir = self.project.config.svn_path
        svn(svn_dir, "switch", other_branch)
        (svn_dir / "app.txt").write_bytes(b"other branch edit\n")
        # Read-only diff svn still extracts local edits from a switched SVN WC.
        raw = extract(self.project, "svn")
        self.assertIn(b"+other branch edit", raw)
        # Merging across a switched SVN WC is refused in both directions.
        with self.assertRaisesRegex(Error, "SVN working copy URL differs"):
            merge(self.project, "svn", "a")
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        svn(svn_dir, "revert", "app.txt")
        with self.assertRaisesRegex(Error, "SVN working copy URL differs"):
            merge(self.project, "a", "svn")

    def test_merge_refuses_case_variant_ignored_and_type_replacement_on_case_insensitive_target(self):
        self.initialize()
        svn_dir = self.project.config.svn_path
        create(self.project, "b")
        wt_b = read_state(self.project).workspace("b")
        original = (svn_dir / "app.txt").read_bytes()
        svn(svn_dir, "delete", "app.txt")

        # Case-variant file/directory type replacement and case-colliding paths in one patch on case-insensitive target.
        with mock_patch("svnwt.exchange.is_case_insensitive", return_value=True):
            with self.assertRaisesRegex(Error, "File/directory type replacement"):
                _validate_delta_paths(wt_b, ["App.txt", "app.txt/child.txt"], is_svn=False)
            with self.assertRaisesRegex(Error, "Case-colliding paths"):
                _validate_delta_paths(wt_b, ["Dup.txt", "dup.txt"], is_svn=False)

        if os.name == "nt":
            git(wt_b, "rm", "app.txt")
            (wt_b / ".gitignore").write_bytes(b"*.txt\n")
            git(wt_b, "add", ".gitignore")
            git(wt_b, "commit", "-m", "remove app.txt and ignore txt")
            ignored_path = wt_b / "APP.TXT"
            ignored_path.write_bytes(original)
            if (wt_b / "app.txt").exists():
                res = merge(self.project, "svn", "b", dry_run=False)
                self.assertEqual(res["status"], "rejected")
                self.assertTrue(ignored_path.is_file())
                self.assertEqual(ignored_path.read_bytes(), original)

    def test_svn_extract_batches_proplist_and_info_and_merge_preserves_target_props(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        # Modify two files in main WC and one in external WC and deliver via foreign-repository merge.
        (wt / "app.txt").write_bytes(b"mod app\n")
        (wt / "remove.txt").unlink()
        (wt / "libs" / "lib.txt").write_bytes(b"mod lib\n")
        res = merge(self.project, "a", "svn")
        self.assertEqual(res["status"], "applied")
        self.assertEqual({g["path"] for g in res["groups"]}, {".", "libs"})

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

        # Batch proplist on extract from SVN must still reject when a batched file has a BASE property.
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
        # Merging into a target SVN file with existing custom property is conservatively refused.
        git(wt, "checkout", "--", ".")
        (wt / "app.txt").write_bytes(b"wt edit prop file\n")
        (wt / "remove.txt").write_bytes(b"wt edit plain file\n")
        with self.assertRaisesRegex(Error, "SVN file properties are unsupported: app.txt"):
            merge(self.project, "a", "svn")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nsecond\nthird\n")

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

    def test_gitattributes_binary_nodiff_custom_driver_and_eol_do_not_omit_text_deltas(self):
        (self.seed / ".gitattributes").write_text(
            "*.txt binary\nbin_attr.txt -diff\ncustom.txt diff=custom\ncrlf_attr.txt text eol=crlf\n",
            encoding="utf-8",
        )
        (self.seed / "bin_attr.txt").write_bytes(b"bin old\n")
        (self.seed / "custom.txt").write_bytes(b"custom old\n")
        (self.seed / "crlf_attr.txt").write_bytes(b"lf line 1\nlf line 2\n")
        svn(self.seed, "add", ".gitattributes", "bin_attr.txt", "custom.txt", "crlf_attr.txt")
        svn(self.seed, "commit", "-m", "seed gitattributes edge cases")

        wt_a = self.initialize()
        create(self.project, "b")
        wt_b = read_state(self.project).workspace("b")
        svn_dir = self.project.config.svn_path

        # Simulate hostile custom diff driver configuration in repo config.
        git(self.project.repo, "config", "diff.custom.binary", "true")
        git(self.project.repo, "config", "diff.custom.command", "false")

        # Edit all text files AND .gitattributes itself so make_patch temp repo also contains .gitattributes.
        (wt_a / ".gitattributes").write_text(
            "*.txt binary\nbin_attr.txt -diff\ncustom.txt diff=custom\ncrlf_attr.txt text eol=crlf\n# comment\n",
            encoding="utf-8",
        )
        (wt_a / "app.txt").write_bytes(b"first\nsecond-from-a\nthird\n")
        (wt_a / "bin_attr.txt").write_bytes(b"bin new\n")
        (wt_a / "custom.txt").write_bytes(b"custom new\n")
        (wt_a / "crlf_attr.txt").write_bytes(b"lf line 1\r\nlf line 2\r\n")
        git(wt_a, "add", "-A")
        git(wt_a, "commit", "-m", "edit text files under hostile gitattributes")

        # 1) diff must include complete unified text hunks for every modified file (never Binary files ... differ).
        raw = extract(self.project, "a")
        self.assertNotIn(b"Binary files ", raw)
        for name in (b".gitattributes", b"app.txt", b"bin_attr.txt", b"custom.txt", b"crlf_attr.txt"):
            self.assertIn(b"diff --git a/" + name + b" b/" + name, raw)
        self.assertIn(b"+second-from-a", raw)
        self.assertIn(b"+bin new", raw)
        self.assertIn(b"+custom new", raw)

        # 2) merge -> svn applies ALL text changes cleanly into SVN without silent omission.
        res_svn = merge(self.project, "a", "svn")
        self.assertEqual(res_svn["status"], "applied")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nsecond-from-a\nthird\n")
        self.assertEqual((svn_dir / "bin_attr.txt").read_bytes(), b"bin new\n")
        self.assertEqual((svn_dir / "custom.txt").read_bytes(), b"custom new\n")
        self.assertEqual((svn_dir / "crlf_attr.txt").read_bytes(), b"lf line 1\r\nlf line 2\r\n")
        self.assertIn(b"# comment", (svn_dir / ".gitattributes").read_bytes())

        # 3) merge svn -> worktree applies all text changes cleanly under the same hostile .gitattributes.
        res_wt = merge(self.project, "svn", "b")
        self.assertEqual(res_wt["status"], "applied")
        self.assertEqual((wt_b / "app.txt").read_bytes(), b"first\nsecond-from-a\nthird\n")
        self.assertEqual((wt_b / "bin_attr.txt").read_bytes(), b"bin new\n")
        self.assertEqual((wt_b / "custom.txt").read_bytes(), b"custom new\n")
        self.assertEqual((wt_b / "crlf_attr.txt").read_bytes(), b"lf line 1\r\nlf line 2\r\n")

        # 4) Coverage guard fails loudly if any expected delta is missing from a generated patch.
        partial_patch = extract(self.project, "a", paths=["app.txt"])
        with self.assertRaisesRegex(Error, "missing expected delta.*bin_attr.txt"):
            _verify_generated_patch(
                partial_patch,
                [
                    FileDelta("app.txt", b"first\nsecond\nthird\n", b"first\nsecond-from-a\nthird\n"),
                    FileDelta("bin_attr.txt", b"bin old\n", b"bin new\n"),
                ],
            )

    def test_git_info_attributes_preserves_native_git_diff_and_merge_autonomy(self):
        # P1-1 regression: .git/info/attributes must NOT globally force `diff` or `merge`,
        # so native user `git diff binary.dat`, `git check-attr merge app.txt`, and `git merge` respect .gitattributes.
        (self.seed / ".gitattributes").write_text("app.txt -merge\n", encoding="utf-8")
        svn(self.seed, "add", ".gitattributes")
        svn(self.seed, "commit", "-m", "add -merge attribute for app.txt")
        wt = self.initialize()

        # 1) git check-attr merge app.txt reports `unset` (not overridden to `set`).
        attr_out = git(wt, "check-attr", "merge", "app.txt").decode("utf-8").strip()
        self.assertTrue(attr_out.endswith(": merge: unset"), attr_out)

        # 2) Native `git diff binary.dat` treats binary.dat as binary rather than dumping raw bytes as text.
        (wt / "binary.dat").write_bytes(b"\x00\x01\x02\x03changed")
        diff_bin = git(wt, "diff", "--", "binary.dat")
        self.assertIn(b"Binary files ", diff_bin)
        git(wt, "checkout", "--", "binary.dat")

        # 3) Native `git merge` respects `app.txt -merge` (refuses text 3-way merge markers, reports binary conflict).
        git(wt, "checkout", "-b", "side-branch")
        (wt / "app.txt").write_bytes(b"first-side\nsecond\nthird\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "side edit top")
        git(wt, "checkout", "svnwt/a")
        (wt / "app.txt").write_bytes(b"first\nsecond\nthird-main\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "main edit bottom")
        # Even though edits are on non-overlapping lines, `-merge` forces conflict without text auto-merge!
        with self.assertRaisesRegex(Error, "Cannot merge binary files: app.txt|Merge conflict in app.txt"):
            git(wt, "merge", "side-branch")
        self.assertNotIn(b"<<<<<<<", (wt / "app.txt").read_bytes())
        git(wt, "merge", "--abort")

    def test_embedded_cr_headers_do_not_fool_patch_verifier_and_verify_runs_once(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        create(self.project, "b")
        wt_b = read_state(self.project).workspace("b")

        # Embedded `\rdiff --git ...` and `\rGIT binary patch` inside text content
        # must NOT split fake headers in _validate_raw_patch / _verify_generated_patch.
        tricky = b"prefix\rdiff --git a/fake.txt b/fake.txt\r@@ -1 +1 @@\nline\rGIT binary patch\n"
        (wt / "app.txt").write_bytes(tricky)
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "embedded cr content")
        raw = extract(self.project, "a")
        self.assertIn(b"prefix\rdiff --git a/fake.txt b/fake.txt", raw)
        # Must NOT fool _verify_generated_patch into thinking `fake.txt` is present in the patch!
        with self.assertRaisesRegex(Error, "missing expected delta.*fake.txt"):
            _verify_generated_patch(
                raw,
                [
                    FileDelta("app.txt", b"first\nsecond\nthird\n", tricky),
                    FileDelta("fake.txt", None, b"real fake\n"),
                ],
            )
        # Valid SVN-to-Git merge with embedded CR succeeds cleanly.
        (svn_dir / "app.txt").write_bytes(tricky)
        res_cr = merge(self.project, "svn", "b")
        self.assertEqual(res_cr["status"], "applied")
        self.assertEqual((wt_b / "app.txt").read_bytes(), tricky)
        svn(svn_dir, "revert", "app.txt")

        # _verify_generated_patch runs ONCE per final patch,
        # and merge -> svn skips unused raw_patch (`git diff-index -p`).
        git(wt_b, "reset", "--hard", "HEAD")
        (wt / "app.txt").write_bytes(b"first\nclean-lf\nthird\n")
        (wt / "libs" / "lib.txt").write_bytes(b"clean-ext-lf\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", "clean lf edits")

        def patch_commands(spy):
            return [c for c in spy.call_args_list if "diff-index" in c.args[0] and "-p" in c.args[0]]

        with mock_patch("svnwt.patch._verify_generated_patch", wraps=_verify_generated_patch) as spy_ver, \
                mock_patch("svnwt.process._git_command", wraps=process._git_command) as spy_git:
            extract(self.project, "a")
            self.assertEqual(len(patch_commands(spy_git)), 1)
            self.assertEqual(spy_ver.call_count, 1)

        with mock_patch("svnwt.patch._verify_generated_patch", wraps=_verify_generated_patch) as spy_ver, \
                mock_patch("svnwt.process._git_command", wraps=process._git_command) as spy_git:
            res_svn = merge(self.project, "a", "svn")
            self.assertEqual(res_svn["status"], "applied")
            # merge -> svn uses Foreign-Repository svn merge directly (0 synthetic unified patches or diff-index -p calls).
            self.assertEqual(spy_ver.call_count, 0)
            self.assertFalse(patch_commands(spy_git))

            created = create_from_svn(self.project, "imported")
            self.assertEqual(created["status"], "applied")
            res_back = merge(self.project, "svn", "b")
            self.assertEqual(res_back["status"], "applied")
            self.assertFalse(patch_commands(spy_git))
            # svn -> worktree uses native Git commit-tree + cherry-pick directly, skipping synthetic unified patches.
            self.assertEqual(spy_ver.call_count, 0)


if __name__ == "__main__":
    unittest.main()
