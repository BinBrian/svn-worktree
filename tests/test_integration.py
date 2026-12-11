import io
import json
import os
from contextlib import redirect_stderr
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch as mock_patch

from svnwt.config import Config
from svnwt.patch import apply, extract
from svnwt.process import Error, git, run, svn
from svnwt.project import Project, atomic_write_bytes
from svnwt import svn as svn_api


def snapshot(root):
    result = {}
    for parent, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if name not in {".svn", ".git"}]
        for name in files:
            if name in {".svn", ".git"}:
                continue
            path = Path(parent) / name
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="svnwt-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.environ["SVNWT_SVN_CONFIG_DIR"] = "NUL" if os.name == "nt" else str(self.root / "svn-config")
        repository = self.root / "repository"
        external = self.root / "external"
        run(["svnadmin", "create", repository])
        run(["svnadmin", "create", external])
        self.url = repository.as_uri() + "/trunk"
        self.external_url = external.as_uri() + "/trunk"
        svn(self.root, "mkdir", self.url, "-m", "create trunk")
        svn(self.root, "mkdir", self.external_url, "-m", "create external trunk")
        svn(self.root, "checkout", self.external_url, "external-seed")
        external_seed = self.root / "external-seed"
        (external_seed / "lib.txt").write_bytes(b"lib v1\n")
        svn(external_seed, "add", "lib.txt")
        svn(external_seed, "commit", "-m", "external content")
        svn(self.root, "checkout", self.url, "seed")
        self.seed = self.root / "seed"
        (self.seed / "app.txt").write_bytes(b"first\nsecond\nthird\n")
        (self.seed / "remove.txt").write_bytes(b"remove me\n")
        (self.seed / "binary.dat").write_bytes(b"\0\1\2")
        svn(self.seed, "add", "app.txt", "remove.txt", "binary.dat")
        definitions = f"{self.external_url} libs\n-r 2 {self.external_url} fixed\n"
        svn(self.seed, "propset", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "main content and external definitions")
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.config_path = self.project_root / "svnwt.toml"
        self.config_path.write_text(f'[svn]\nurl = "{self.url}"\npath = "checkout"\n', encoding="utf-8")
        self.project = Project(Config.load(self.config_path))

    def initialize(self):
        self.project.initialize()
        self.project.create("a")
        return self.project.workspace("a")

    def test_baseline_external_manifest_and_existing_svn_wc_are_independent(self):
        svn_dir = self.project.config.svn_path
        svn(self.root, "checkout", self.url, str(svn_dir))
        (svn_dir / "app.txt").write_bytes(b"local work must survive\n")
        wt = self.initialize()
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"local work must survive\n")
        self.assertFalse((wt / "libs" / ".svn").exists())
        self.assertTrue((self.project.repo / ".svn").is_dir())
        self.assertTrue((self.project.repo / ".git").is_dir())
        tracked = git(self.project.repo, "ls-files", "-z").decode().split("\0")
        self.assertFalse(any(".svn" in Path(path).parts or ".git" in Path(path).parts for path in tracked))
        commit = self.project.state()["baseline"]
        manifest = json.loads((self.project.meta / "baselines" / (commit + ".json")).read_text())
        sources = {entry["path"]: entry for entry in manifest["sources"]}
        self.assertEqual(set(sources), {".", "libs", "fixed"})
        self.assertFalse(sources["libs"]["external"]["revision_fixed"])
        self.assertTrue(sources["fixed"]["external"]["revision_fixed"])
        self.assertNotEqual(sources["."]["repository_uuid"], sources["libs"]["repository_uuid"])
        self.assertEqual(self.project.initialize(), commit)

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

    def test_rejects_binary_property_mode_file_dir_swap_and_unsafe_patch(self):
        wt = self.initialize()
        self.project.create("b")
        git(wt, "update-index", "--chmod=+x", "app.txt")
        with self.assertRaisesRegex(Error, "mode changes"):
            extract(self.project, "a")
        git(wt, "update-index", "--chmod=-x", "app.txt")
        (wt / "binary.dat").write_bytes(b"\0new")
        with self.assertRaises(Error):
            extract(self.project, "a")
        git(wt, "checkout", "--", "binary.dat")
        # File->dir type replacement in one patch is rejected explicitly.
        (wt / "app.txt").unlink()
        (wt / "app.txt").mkdir()
        (wt / "app.txt" / "child.txt").write_bytes(b"nested\n")
        git(wt, "add", "--all")
        swap_patch = extract(self.project, "a")
        with self.assertRaisesRegex(Error, "File/directory type replacement"):
            apply(self.project, "b", swap_patch)
        svn_dir = self.project.config.svn_path
        svn(svn_dir, "propset", "custom", "value", "app.txt")
        with self.assertRaises(Error):
            extract(self.project, "svn")
        bad = b"diff --git a/.svn/evil b/.svn/evil\nnew file mode 100644\n--- /dev/null\n+++ b/.svn/evil\n@@ -0,0 +1 @@\n+bad\n"
        with self.assertRaises(Error):
            apply(self.project, "b", bad)
        self.assertFalse((self.project.workspace("b") / ".svn").exists())
        bad_symlink_del = b"diff --git a/app.txt b/app.txt\ndeleted file mode 120000\n--- a/app.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-target\n"
        with self.assertRaisesRegex(Error, "unsupported"):
            apply(self.project, "b", bad_symlink_del)

    def test_external_floating_fixed_peg_and_multilevel_sync(self):
        svn(self.seed, "update")
        definitions = (
            f"{self.external_url} libs\n"
            f"-r 2 {self.external_url} fixed\n"
            f"{self.external_url}@2 pinned\n"
            f"{self.external_url} third_party/nested_lib\n"
        )
        svn(self.seed, "propset", "--", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "peg and multilevel externals")
        wt = self.initialize()
        commit1 = self.project.state()["baseline"]
        manifest1 = json.loads((self.project.meta / "baselines" / (commit1 + ".json")).read_text())
        sources1 = {entry["path"]: entry for entry in manifest1["sources"]}
        self.assertEqual(set(sources1), {".", "libs", "fixed", "pinned", "third_party/nested_lib"})
        self.assertTrue(sources1["pinned"]["external"]["revision_fixed"])
        self.assertFalse(sources1["third_party/nested_lib"]["external"]["revision_fixed"])
        self.assertEqual((wt / "third_party" / "nested_lib" / "lib.txt").read_bytes(), b"lib v1\n")
        # Advance external repo to r3: floating externals advance, fixed & peg stay at r2.
        seed = self.root / "external-seed"
        (seed / "lib.txt").write_bytes(b"lib v2\n")
        svn(seed, "commit", "-m", "new external version")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Sync reads code files in Python")):
            commit2 = self.project.sync()
        manifest2 = json.loads((self.project.meta / "baselines" / (commit2 + ".json")).read_text())
        revs = {entry["path"]: entry["revision"] for entry in manifest2["sources"]}
        self.assertEqual(revs["libs"], 3)
        self.assertEqual(revs["third_party/nested_lib"], 3)
        self.assertEqual(revs["fixed"], 2)
        self.assertEqual(revs["pinned"], 2)
        # Re-syncing without further changes must NOT create empty commits for @2 peg external.
        commit3 = self.project.sync()
        self.assertEqual(commit3, commit2)
        self.assertEqual((wt / "libs" / "lib.txt").read_bytes(), b"lib v1\n")
        self.assertEqual((self.project.repo / "libs" / "lib.txt").read_bytes(), b"lib v2\n")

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

    def test_config_path_safety(self):
        missing_path = self.project_root / "missing_path.toml"
        missing_path.write_text(f'[svn]\nurl = "{self.url}"\n')
        with self.assertRaisesRegex(Error, "svn.path is required"):
            Config.load(missing_path)
        for value in ("../outside", ".SVN", ".git", ".svnwt", "checkout/nested"):
            config = self.project_root / "bad.toml"
            config.write_text(f'[svn]\nurl = "{self.url}"\npath = "checkout"\n[workspace]\nworktrees = "{value}"\n')
            with self.assertRaises(Error):
                Config.load(config)
        bad_ws = self.project_root / "bad_ws.toml"
        bad_ws.write_text(f'workspace = "not-a-table"\n[svn]\nurl = "{self.url}"\npath = "checkout"\n')
        with self.assertRaises(Error):
            Config.load(bad_ws)

    def test_unchanged_sync_does_not_checkout_or_create_commit(self):
        self.initialize()
        before = self.project.state()["baseline"]
        with mock_patch("svnwt.project.svn", wraps=svn) as commands:
            actual = self.project.sync()
        checkouts = [call.args for call in commands.call_args_list if "checkout" in call.args]
        self.assertEqual(checkouts, [], "Unchanged sync downloads a full checkout again")
        self.assertEqual(actual, before)

    def test_changed_sync_updates_cached_checkout_and_preserves_unchanged_files(self):
        self.initialize()
        untouched = self.project.repo / "remove.txt"
        original_time = untouched.stat().st_mtime_ns
        (self.seed / "app.txt").write_bytes(b"incremental update\n")
        svn(self.seed, "commit", "-m", "changed source")
        with mock_patch("svnwt.project.svn", wraps=svn) as commands, \
                mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Incremental sync reads code files in Python")):
            self.project.sync()
        self.assertFalse(any("checkout" in call.args for call in commands.call_args_list))
        self.assertTrue(any("update" in call.args for call in commands.call_args_list))
        self.assertTrue(any(str(self.project.repo) + "@" in call.args for call in commands.call_args_list))
        self.assertEqual(untouched.stat().st_mtime_ns, original_time)
        self.assertEqual((self.project.repo / "app.txt").read_bytes(), b"incremental update\n")

    def test_internal_repo_local_modifications_are_not_committed(self):
        self.initialize()
        source = self.project.repo
        (source / "app.txt").write_bytes(b"must not become baseline\n")
        (self.seed / "app.txt").write_bytes(b"remote update\n")
        svn(self.seed, "commit", "-m", "remote")
        before = self.project.state()["baseline"]
        with self.assertRaisesRegex(Error, "Internal repository was modified"):
            self.project.sync()
        self.assertEqual(self.project.state()["baseline"], before)
        self.assertEqual((self.project.repo / "app.txt").read_bytes(), b"must not become baseline\n")
        self.assertEqual(git(self.project.repo, "show", "HEAD:app.txt"), b"first\nsecond\nthird\n")

    def test_svn_paths_cover_directory_changes_and_node_replacements(self):
        old_dir = self.seed / "old-dir"
        old_dir.mkdir()
        (old_dir / "child.txt").write_bytes(b"old child\n")
        svn(self.seed, "add", "old-dir")
        svn(self.seed, "commit", "-m", "directory fixture")
        self.initialize()
        svn(self.seed, "delete", "remove.txt", "old-dir", "app.txt")
        (self.seed / "old-dir").write_bytes(b"directory became a file\n")
        (self.seed / "app.txt").mkdir()
        (self.seed / "app.txt" / "child.txt").write_bytes(b"file became a directory\n")
        new_dir = self.seed / "new-dir" / "nested"
        new_dir.mkdir(parents=True)
        (new_dir / "new.txt").write_bytes(b"new\n")
        (new_dir / "binary.dat").write_bytes(b"\0baseline binary\1")
        svn(self.seed, "add", "old-dir", "app.txt", "new-dir")
        svn(self.seed, "commit", "-m", "tree changes")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Tree update reads code files in Python")):
            self.project.sync()
        self.assertEqual(git(self.project.repo, "show", "HEAD:old-dir"), b"directory became a file\n")
        self.assertEqual(git(self.project.repo, "show", "HEAD:app.txt/child.txt"), b"file became a directory\n")
        self.assertEqual(git(self.project.repo, "show", "HEAD:new-dir/nested/binary.dat"), b"\0baseline binary\1")
        self.assertFalse((self.project.repo / "remove.txt").exists())

    def test_property_only_change_copies_svn_translated_file(self):
        self.initialize()
        svn(self.seed, "propset", "svn:eol-style", "CRLF", "app.txt")
        svn(self.seed, "commit", "-m", "change checkout line endings")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Property update reads code files in Python")):
            self.project.sync()
        self.assertEqual((self.project.repo / "app.txt").read_bytes(), b"first\r\nsecond\r\nthird\r\n")

    def test_fixed_external_can_advance_and_rewind(self):
        self.initialize()
        external = self.root / "external-seed"
        (external / "lib.txt").write_bytes(b"lib v2\n")
        svn(external, "commit", "-m", "external version 3")
        for revision, expected in ((3, b"lib v2\n"), (2, b"lib v1\n")):
            definitions = f"-r 2 {self.external_url} libs\n-r {revision} {self.external_url} fixed\n"
            svn(self.seed, "propset", "--", "svn:externals", definitions, ".")
            svn(self.seed, "commit", "-m", "change pinned external")
            with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("External update reads code files in Python")):
                self.project.sync()
            self.assertEqual((self.project.repo / "fixed" / "lib.txt").read_bytes(), expected)

    def test_changed_external_url_updates_shared_working_tree(self):
        self.initialize()
        other = (self.root / "external").as_uri() + "/other"
        svn(self.root, "copy", self.external_url, other, "-m", "alternate external source")
        definitions = f"{other} libs\n-r 2 {self.external_url} fixed\n"
        svn(self.seed, "propset", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "repoint external")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Repointing external reads code files in Python")):
            commit = self.project.sync()
        manifest = json.loads((self.project.meta / "baselines" / (commit + ".json")).read_text())
        lib_entry = next(entry for entry in manifest["sources"] if entry["path"] == "libs")
        self.assertTrue(lib_entry["url"].endswith("/other"))
        self.assertEqual(git(self.project.repo, "show", "HEAD:libs/lib.txt"), b"lib v1\n")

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
            self.project.sync()

    def test_svn_special_symlink_is_rejected_on_all_platforms(self):
        (self.seed / "sym.txt").write_bytes(b"link app.txt")
        svn(self.seed, "add", "sym.txt")
        svn(self.seed, "propset", "svn:special", "*", "sym.txt")
        svn(self.seed, "commit", "-m", "add symlink")
        with self.assertRaisesRegex(Error, "svn:special"):
            self.project.initialize()

    def test_cli_end_to_end_and_uninitialized_does_not_create_meta(self):
        # Running status before init must fail without leaving .svnwt/ behind.
        with self.assertRaises(Error):
            run([sys.executable, "-m", "svnwt", "--config", self.config_path, "status"])
        self.assertFalse((self.project_root / ".svnwt").exists())
        init_out = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "init"]))
        self.assertIn("baseline", init_out)
        run([sys.executable, "-m", "svnwt", "--config", self.config_path, "create", "feat"])
        status = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "status"]))
        self.assertEqual(status["baseline"], init_out["baseline"])
        self.assertIn("feat", status["worktrees"])
        wt = self.project.workspace("feat")
        (wt / "app.txt").write_bytes(b"cli edit\n")
        diff_out = run([sys.executable, "-m", "svnwt", "--config", self.config_path, "diff", "feat"])
        self.assertIn(b"+cli edit", diff_out)
        dry = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "merge", "feat", "svn", "--dry-run"]))
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["files"], ["app.txt"])
        self.assertEqual((self.project.config.svn_path / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        merged = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "merge", "feat", "svn"]))
        self.assertFalse(merged["dry_run"])
        self.assertEqual((self.project.config.svn_path / "app.txt").read_bytes(), b"cli edit\n")
        # Diverged base must report a clear message mentioning --base, not "git -c failed:".
        git(wt, "checkout", "--orphan", "unrelated")
        git(wt, "rm", "-rf", ".")
        git(wt, "commit", "--allow-empty", "-m", "orphan")
        with self.assertRaisesRegex(Error, "--base"):
            extract(self.project, "feat")
        doc = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "doctor"]))
        self.assertTrue(doc["ok"])

    def test_os_lock_auto_releases_after_hard_kill_and_readonly_does_not_block(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"parallel edit\n")
        holder_script = """
import sys, time
from pathlib import Path
from svnwt.config import Config
from svnwt.project import Project
project = Project(Config.load(sys.argv[1]))
with project.lock():
    print("LOCKED", flush=True)
    time.sleep(30)
"""
        env = os.environ.copy()
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(self.config_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            # Read-only commands and merges targeting a different lock must NOT block on project.lock.
            status = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "status"]))
            self.assertIn("a", status["worktrees"])
            diff_out = run([sys.executable, "-m", "svnwt", "--config", self.config_path, "diff", "a"])
            self.assertIn(b"+parallel edit", diff_out)
            dry = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "merge", "a", "svn", "--dry-run"]))
            self.assertEqual(dry["files"], ["app.txt"])
            merged = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "merge", "a", "svn"]))
            self.assertEqual(merged["files"], ["app.txt"])
            # A competing project-lock writer times out cleanly without telling users to delete lock files.
            old_timeout = os.environ.get("SVNWT_LOCK_TIMEOUT")
            os.environ["SVNWT_LOCK_TIMEOUT"] = "0.2"
            try:
                with self.assertRaises(Error) as ctx:
                    run([sys.executable, "-m", "svnwt", "--config", self.config_path, "create", "b"])
                self.assertIn("Timed out waiting for project lock", str(ctx.exception))
                self.assertNotIn("removing", str(ctx.exception).lower())
            finally:
                if old_timeout is None:
                    os.environ.pop("SVNWT_LOCK_TIMEOUT", None)
                else:
                    os.environ["SVNWT_LOCK_TIMEOUT"] = old_timeout
        finally:
            # Force-kill the holder without running Python finally blocks.
            holder.kill()
            holder.wait()
            if holder.stdout:
                holder.stdout.close()
            if holder.stderr:
                holder.stderr.close()
        # OS kernel must immediately release the lock after hard kill; no manual lock cleanup needed.
        created = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "create", "b"]))
        self.assertEqual(created["workspace"], "b")

    def test_concurrent_cli_creates_serialize_cleanly_without_lost_updates(self):
        self.project.initialize()
        names = ("agent-1", "agent-2", "agent-3")
        procs = [
            subprocess.Popen(
                [sys.executable, "-m", "svnwt", "--config", str(self.config_path), "create", name],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for name in names
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, f"Concurrent create failed: {err}")
            self.assertIn("workspace", out)
        state = self.project.state()
        self.assertEqual(set(state["worktrees"]), set(names))

    def test_svn_merge_refuses_mixing_uncommitted_changes_and_batches_svn_calls(self):
        wt_a = self.initialize()
        self.project.create("b")
        wt_b = self.project.workspace("b")
        # Agent A adds two files in a new subdir and deletes remove.txt.
        (wt_a / "batch").mkdir()
        (wt_a / "batch" / "one.txt").write_bytes(b"one\n")
        (wt_a / "batch" / "two.txt").write_bytes(b"two\n")
        (wt_a / "remove.txt").unlink()
        git(wt_a, "add", "--all")
        # Agent B edits a completely disjoint file.
        (wt_b / "app.txt").write_bytes(b"from agent b\n")
        # Unrelated untracked file in svn working copy must not block Agent A's merge.
        svn_dir = self.project.config.svn_path
        (svn_dir / "scratch.log").write_bytes(b"local log\n")
        with mock_patch("svnwt.patch.svn", wraps=svn) as calls:
            apply(self.project, "svn", extract(self.project, "a"))
        add_calls = [c for c in calls.call_args_list if "add" in c.args]
        del_calls = [c for c in calls.call_args_list if "delete" in c.args]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(len(del_calls), 1)
        # Agent B must be refused while svn working copy has uncommitted SVN changes from Agent A.
        with self.assertRaisesRegex(Error, "already has uncommitted changes"):
            apply(self.project, "svn", extract(self.project, "b"))
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"first\nsecond\nthird\n")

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

    def test_chained_concurrent_merge_serializes_shared_workspace_and_allows_disjoint(self):
        wt_a = self.initialize()
        self.project.create("b")
        self.project.create("c")
        wt_b = self.project.workspace("b")
        (wt_a / "app.txt").write_bytes(b"from a\n")
        (wt_b / "remove.txt").write_bytes(b"from b\n")
        holder_script = """
import sys, time
from svnwt.config import Config
from svnwt.project import Project
project = Project(Config.load(sys.argv[1]))
with project.workspace_lock("a"):
    print("LOCKED", flush=True)
    time.sleep(30)
"""
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(self.config_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            # Disjoint merge (b -> c) must NOT be blocked by lock on a.
            res = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "merge", "b", "c"]))
            self.assertEqual(res["files"], ["remove.txt"])
            # Chained merge reading from a (a -> b) MUST wait on a's lock instead of reading partial writes.
            old_timeout = os.environ.get("SVNWT_LOCK_TIMEOUT")
            os.environ["SVNWT_LOCK_TIMEOUT"] = "0.2"
            try:
                with self.assertRaisesRegex(Error, "Timed out waiting for workspace 'a' lock"):
                    run([sys.executable, "-m", "svnwt", "--config", self.config_path, "merge", "a", "b"])
            finally:
                if old_timeout is None:
                    os.environ.pop("SVNWT_LOCK_TIMEOUT", None)
                else:
                    os.environ["SVNWT_LOCK_TIMEOUT"] = old_timeout
        finally:
            holder.kill()
            holder.wait()
            if holder.stdout:
                holder.stdout.close()
            if holder.stderr:
                holder.stderr.close()
        res_ab = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "merge", "a", "b"]))
        self.assertEqual(res_ab["files"], ["app.txt"])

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

    def test_svn_wc_delete_extract_and_apply(self):
        wt = self.initialize()
        svn_dir = self.project.config.svn_path
        svn(svn_dir, "delete", "remove.txt")
        data = extract(self.project, "svn")
        self.assertIn(b"remove.txt", data)
        res = apply(self.project, "a", data)
        self.assertEqual(res["files"], ["remove.txt"])
        self.assertFalse((wt / "remove.txt").exists())

    def test_status_and_scoped_diff_tolerate_unchecked_out_external_while_unscoped_rejects(self):
        self.initialize()
        svn_dir = self.project.config.svn_path
        (svn_dir / "app.txt").write_bytes(b"main edit\n")
        new_defs = f"{self.external_url} libs\n-r 2 {self.external_url} fixed\n{self.external_url} pending_ext\n"
        svn(svn_dir, "propset", "--", "svn:externals", new_defs, ".")
        # Status succeeds and reports the un-checked-out external.
        status = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "status"]))
        self.assertIn("pending_ext", status["svn"])
        # Scoped diff on main-tree file succeeds.
        scoped = extract(self.project, "svn", paths=["app.txt"])
        self.assertIn(b"+main edit", scoped)
        # Unscoped diff or diff touching pending_ext must still refuse.
        with self.assertRaisesRegex(Error, "External checkout is missing"):
            extract(self.project, "svn")
        with self.assertRaisesRegex(Error, "External checkout is missing"):
            extract(self.project, "svn", paths=["pending_ext"])

    def test_external_name_containing_hash_and_comment_lines(self):
        svn(self.seed, "update")
        definitions = f"# comment line\n{self.external_url} deps#1\n"
        svn(self.seed, "propset", "--", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "hash in external path")
        wt = self.initialize()
        self.assertEqual((wt / "deps#1" / "lib.txt").read_bytes(), b"lib v1\n")
        status = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "status"]))
        self.assertEqual(status["svn"], [])

    def test_atomic_write_long_filename_and_batch_delete_interruption_reporting(self):
        # Filename near the OS path/component limit must succeed via short temp prefix.
        name_len = min(240, max(40, 250 - len(str(self.root)) - 5)) if os.name == "nt" else 240
        long_target = self.root / ("x" * name_len + ".txt")
        atomic_write_bytes(long_target, b"long filename ok\n")
        self.assertEqual(long_target.read_bytes(), b"long filename ok\n")
        # Multi-batch svn delete failing on batch 1 must NOT report unattempted batch 2 paths.
        (self.seed / "del1.txt").write_bytes(b"1\n")
        (self.seed / "del2.txt").write_bytes(b"2\n")
        svn(self.seed, "add", "del1.txt", "del2.txt")
        svn(self.seed, "commit", "-m", "two files to delete")
        wt = self.initialize()
        (wt / "del1.txt").unlink()
        (wt / "del2.txt").unlink()
        data = extract(self.project, "a")
        real_chunk = __import__("svnwt.patch", fromlist=["_chunk_entries"])._chunk_entries
        buf = io.StringIO()
        with mock_patch("svnwt.patch._chunk_entries", side_effect=lambda entries: real_chunk(entries, max_items=1)), \
                mock_patch("svnwt.patch.svn", side_effect=Error("injected batch 1 failure")), \
                redirect_stderr(buf):
            with self.assertRaisesRegex(Error, "injected batch 1 failure"):
                apply(self.project, "svn", data)
        err_text = buf.getvalue()
        self.assertIn("del1.txt", err_text)
        self.assertNotIn("del2.txt", err_text)


if __name__ == "__main__":
    unittest.main()
