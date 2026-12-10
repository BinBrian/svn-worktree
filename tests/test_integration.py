import json
import os
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch as mock_patch

from svnwt.config import Config
from svnwt.files import scan
from svnwt.patch import apply, extract, recover
from svnwt.process import Error, git, run, svn
from svnwt.project import Project
from svnwt import svn as svn_api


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
        (external_seed / "protocol.txt").write_bytes(b"protocol v1\n")
        svn(external_seed, "add", "protocol.txt")
        svn(external_seed, "commit", "-m", "external content")
        svn(self.root, "checkout", self.url, "seed")
        self.seed = self.root / "seed"
        (self.seed / "app.txt").write_bytes(b"first\nsecond\nthird\n")
        (self.seed / "remove.txt").write_bytes(b"remove me\n")
        (self.seed / "binary.dat").write_bytes(b"\0\1\2")
        svn(self.seed, "add", "app.txt", "remove.txt", "binary.dat")
        definitions = f"{self.external_url} protocs\n-r 2 {self.external_url} fixed\n"
        svn(self.seed, "propset", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "main content and external definitions")
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        config = self.project_root / "svnwt.toml"
        config.write_text(f'[svn]\nurl = "{self.url}"\n', encoding="utf-8")
        self.project = Project(Config.load(config))

    def initialize(self):
        self.project.initialize()
        self.project.create("a")
        return self.project.workspace("a")

    def test_baseline_external_manifest_and_existing_primary_are_independent(self):
        primary = self.project.config.primary
        svn(self.root, "checkout", self.url, str(primary))
        (primary / "app.txt").write_bytes(b"local work must survive\n")
        wt = self.initialize()
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual((primary / "app.txt").read_bytes(), b"local work must survive\n")
        self.assertFalse((wt / "protocs" / ".svn").exists())
        self.assertTrue((self.project.repo / ".svn").is_dir())
        self.assertTrue((self.project.repo / ".git").is_dir())
        self.assertFalse((self.project.meta / "sync-source").exists())
        tracked = git(self.project.repo, "ls-files", "-z").decode().split("\0")
        self.assertFalse(any(".svn" in Path(path).parts or ".git" in Path(path).parts for path in tracked))
        commit = self.project.state()["baseline"]
        manifest = json.loads((self.project.meta / "baselines" / (commit + ".json")).read_text())
        sources = {entry["path"]: entry for entry in manifest["sources"]}
        self.assertEqual(set(sources), {".", "protocs", "fixed"})
        self.assertFalse(sources["protocs"]["external"]["revision_fixed"])
        self.assertTrue(sources["fixed"]["external"]["revision_fixed"])
        self.assertNotEqual(sources["."]["repository_uuid"], sources["protocs"]["repository_uuid"])
        self.assertEqual(self.project.initialize(), commit)

    def test_svn_to_wt_includes_external_changes(self):
        wt = self.initialize()
        server = self.project.config.primary
        (server / "app.txt").write_bytes(b"server edit\n")
        (server / "protocs" / "protocol.txt").write_bytes(b"external edit\n")
        data = extract(self.project, "server")
        apply(self.project, "a", data)
        self.assertEqual((wt / "app.txt").read_bytes(), b"server edit\n")
        self.assertEqual((wt / "protocs" / "protocol.txt").read_bytes(), b"external edit\n")

    def test_wt_to_svn_add_delete_commit_and_untracked(self):
        wt = self.initialize()
        server = self.project.config.primary
        (wt / "app.txt").write_bytes(b"committed\n")
        (wt / "remove.txt").unlink()
        git(wt, "add", "--all")
        git(wt, "commit", "-m", "independent local history")
        (wt / "protocs" / "protocol.txt").write_bytes(b"staged protocol\n")
        git(wt, "add", "protocs/protocol.txt")
        (wt / "protocs" / "protocol.txt").write_bytes(b"unstaged protocol\n")
        (wt / "protocs" / "new-dir").mkdir()
        (wt / "protocs" / "new-dir" / "新文件.txt").write_bytes(b"new\n")
        data = extract(self.project, "a")
        self.assertNotIn("新文件".encode(), data)
        data = extract(self.project, "a", include_untracked=True)
        before = scan(server)
        if os.name == "nt":
            with self.assertRaisesRegex(Error, "ASCII SVN"):
                apply(self.project, "server", data, dry_run=True)
            self.assertEqual(scan(server), before)
            (wt / "protocs" / "new-dir" / "新文件.txt").rename(wt / "protocs" / "new-dir" / "new-file.txt")
            data = extract(self.project, "a", include_untracked=True)
        apply(self.project, "server", data, dry_run=True)
        self.assertEqual(scan(server), before)
        apply(self.project, "server", data)
        self.assertEqual((server / "protocs" / "protocol.txt").read_bytes(), b"unstaged protocol\n")
        states = {path.relative_to(server).as_posix(): status["item"] for path, status in svn_api.statuses(server)}
        self.assertEqual(states["remove.txt"], "deleted")
        added = "protocs/new-dir/new-file.txt" if os.name == "nt" else "protocs/new-dir/新文件.txt"
        self.assertEqual(states[added], "added")
        self.assertEqual(states["app.txt"], "modified")

    def test_wt_to_wt_scopes_and_conflict_leave_target_unchanged(self):
        wt = self.initialize()
        self.project.create("b")
        target = self.project.workspace("b")
        (wt / "app.txt").write_bytes(b"from a\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "commit")
        self.assertEqual(extract(self.project, "a", scope="uncommitted"), b"")
        data = extract(self.project, "a", scope="committed")
        (target / "app.txt").write_bytes(b"existing target work\n")
        before = scan(target)
        with self.assertRaises(Error):
            apply(self.project, "b", data)
        self.assertEqual(scan(target), before)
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
        server = self.project.config.primary
        before_server = scan(server)
        (self.seed / "app.txt").write_bytes(b"remote change\n")
        svn(self.seed, "commit", "-m", "remote update")
        self.project.sync()
        self.assertEqual(scan(server), before_server)
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual(self.project.state()["worktrees"]["a"]["base"], old_base)
        self.project.update("a")
        self.assertEqual((wt / "app.txt").read_bytes(), b"remote change\n")
        git(wt, "merge-base", "--is-ancestor", local_commit, "HEAD")
        self.assertNotIn(b"remote change", extract(self.project, "a"))

    def test_remove_preserves_branch_and_refuses_ignored_data(self):
        wt = self.initialize()
        (wt / ".gitignore").write_text("ignored.txt\n")
        git(wt, "add", ".gitignore")
        git(wt, "commit", "-m", "ignore")
        (wt / "ignored.txt").write_text("valuable ignored content")
        with self.assertRaises(Error):
            self.project.remove("a")
        (wt / "ignored.txt").unlink()
        self.project.remove("a")
        git(self.project.repo, "rev-parse", "--verify", "svnwt/a")

    def test_recovery_restores_partial_svn_application(self):
        wt = self.initialize()
        server = self.project.config.primary
        (wt / "app.txt").write_bytes(b"changed\n")
        (wt / "new.txt").write_bytes(b"added\n")
        data = extract(self.project, "a", include_untracked=True)
        before = scan(server)
        with mock_patch("svnwt.patch.svn", side_effect=Error("injected scheduling failure")):
            with self.assertRaises(Error):
                apply(self.project, "server", data)
        self.assertTrue(self.project.journal.exists())
        recover(self.project)
        self.assertEqual(scan(server), before)
        self.assertFalse(svn_api.dirty_paths(server))

    def test_recovery_refuses_edits_after_interruption(self):
        wt = self.initialize()
        (wt / "new.txt").write_bytes(b"added\n")
        data = extract(self.project, "a", include_untracked=True)
        with mock_patch("svnwt.patch.svn", side_effect=Error("injected failure")):
            with self.assertRaises(Error):
                apply(self.project, "server", data)
        target = self.project.config.primary / "new.txt"
        target.write_bytes(b"user edited after crash\n")
        with self.assertRaises(Error):
            recover(self.project)
        self.assertEqual(target.read_bytes(), b"user edited after crash\n")

    def test_rejects_binary_property_and_unsafe_patch(self):
        wt = self.initialize()
        git(wt, "update-index", "--chmod=+x", "app.txt")
        with self.assertRaisesRegex(Error, "mode changes"):
            extract(self.project, "a")
        git(wt, "update-index", "--chmod=-x", "app.txt")
        (wt / "binary.dat").write_bytes(b"\0new")
        with self.assertRaises(Error):
            extract(self.project, "a")
        server = self.project.config.primary
        svn(server, "propset", "custom", "value", "app.txt")
        with self.assertRaises(Error):
            extract(self.project, "server")
        bad = b"diff --git a/.svn/evil b/.svn/evil\nnew file mode 100644\n--- /dev/null\n+++ b/.svn/evil\n@@ -0,0 +1 @@\n+bad\n"
        with self.assertRaises(Error):
            apply(self.project, "a", bad)
        self.assertFalse((wt / ".svn").exists())

    def test_remote_revision_patch_and_cli_export_import(self):
        wt = self.initialize()
        (self.seed / "app.txt").write_bytes(b"remote revision\n")
        svn(self.seed, "commit", "-m", "remote")
        output = self.root / "remote.patch"
        result = run([sys.executable, "-m", "svnwt", "--config", self.project_root / "svnwt.toml", "export", "svn", "-c", "3", "-o", output])
        self.assertGreater(json.loads(result)["bytes"], 0)
        run([sys.executable, "-m", "svnwt", "--config", self.project_root / "svnwt.toml", "apply", "a", output])
        self.assertEqual((wt / "app.txt").read_bytes(), b"remote revision\n")
        self.assertEqual((wt / "protocs" / "protocol.txt").read_bytes(), b"protocol v1\n")

    def test_external_floating_revision_and_fixed_revision_sync(self):
        wt = self.initialize()
        seed = self.root / "external-seed"
        (seed / "protocol.txt").write_bytes(b"protocol v2\n")
        svn(seed, "commit", "-m", "new external version")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Sync reads code files in Python")):
            commit = self.project.sync()
        manifest = json.loads((self.project.meta / "baselines" / (commit + ".json")).read_text())
        sources = {entry["path"]: entry["revision"] for entry in manifest["sources"]}
        self.assertEqual(sources["protocs"], 3)
        self.assertEqual(sources["fixed"], 2)
        self.assertEqual((wt / "protocs" / "protocol.txt").read_bytes(), b"protocol v1\n")
        self.assertEqual((self.project.repo / "protocs" / "protocol.txt").read_bytes(), b"protocol v2\n")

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
        apply(self.project, "b", extract(self.project, "a", include_untracked=True))
        target = self.project.workspace("b")
        self.assertEqual((target / "empty.txt").read_bytes(), b"")
        self.assertEqual((target / "中文.txt").read_bytes(), b"unicode path\n")

    def test_config_path_safety(self):
        for value in ("../outside", ".SVN", ".git", ".svnwt", "server/nested"):
            config = self.project_root / "bad.toml"
            config.write_text(f'[svn]\nurl = "{self.url}"\n[workspace]\nworktrees = "{value}"\n')
            with self.assertRaises(Error):
                Config.load(config)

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
        (external / "protocol.txt").write_bytes(b"protocol v2\n")
        svn(external, "commit", "-m", "external version 3")
        for revision, expected in ((3, b"protocol v2\n"), (2, b"protocol v1\n")):
            definitions = f"-r 2 {self.external_url} protocs\n-r {revision} {self.external_url} fixed\n"
            svn(self.seed, "propset", "--", "svn:externals", definitions, ".")
            svn(self.seed, "commit", "-m", "change pinned external")
            with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("External update reads code files in Python")):
                self.project.sync()
            self.assertEqual((self.project.repo / "fixed" / "protocol.txt").read_bytes(), expected)

    def test_changed_external_url_updates_shared_working_tree(self):
        self.initialize()
        other = (self.root / "external").as_uri() + "/other"
        svn(self.root, "copy", self.external_url, other, "-m", "alternate external source")
        definitions = f"{other} protocs\n-r 2 {self.external_url} fixed\n"
        svn(self.seed, "propset", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "repoint external")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Repointing external reads code files in Python")):
            commit = self.project.sync()
        manifest = json.loads((self.project.meta / "baselines" / (commit + ".json")).read_text())
        protocol = next(entry for entry in manifest["sources"] if entry["path"] == "protocs")
        self.assertTrue(protocol["url"].endswith("/other"))
        self.assertEqual(git(self.project.repo, "show", "HEAD:protocs/protocol.txt"), b"protocol v1\n")

    def test_patch_scope_wt_extraction_does_not_read_unrelated_files(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"selected change\n")
        original = Path.read_bytes
        def read(path):
            if path == wt / "binary.dat":
                raise AssertionError("Diff reads an unchanged file")
            return original(path)
        with mock_patch.object(Path, "read_bytes", read):
            data = extract(self.project, "a", scope="uncommitted", paths=["app.txt"])
        self.assertIn(b"selected change", data)

    def test_patch_scope_apply_does_not_scan_target_or_run_fsck(self):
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
        with mock_patch.object(Path, "read_bytes", read), mock_patch("svnwt.project.git", wraps=git) as commands:
            apply(self.project, "b", data)
        self.assertFalse(any("fsck" in call.args for call in commands.call_args_list))
        self.assertEqual((target / "app.txt").read_bytes(), b"selected change\n")

    def test_patch_scope_remote_svn_does_not_export_entire_repository(self):
        self.initialize()
        (self.seed / "app.txt").write_bytes(b"remote change\n")
        svn(self.seed, "commit", "-m", "remote")
        with mock_patch("svnwt.patch.svn", wraps=svn) as commands:
            data = extract(self.project, "svn", change=3, paths=["app.txt"])
        exports = [call.args for call in commands.call_args_list if "export" in call.args]
        self.assertFalse(any(self.url + "@3" in call for call in exports), "Remote diff exports the entire source tree")
        self.assertIn(b"remote change", data)

    def test_patch_scope_local_svn_ignores_unrelated_property_changes(self):
        self.initialize()
        server = self.project.config.primary
        (server / "app.txt").write_bytes(b"selected local change\n")
        svn(server, "propset", "custom", "value", "remove.txt")
        data = extract(self.project, "server", paths=["app.txt"])
        self.assertIn(b"selected local change", data)
        self.assertNotIn(b"remove.txt", data)

    def test_patch_scope_untracked_directory_reads_only_selected_path(self):
        self.initialize()
        server = self.project.config.primary
        folder = server / "untracked"
        folder.mkdir()
        (folder / "selected.txt").write_bytes(b"selected\n")
        (folder / "unrelated.dat").write_bytes(b"\0unrelated")
        original = Path.read_bytes
        def read(path):
            if path == folder / "unrelated.dat":
                raise AssertionError("Path filter reads an unrelated untracked file")
            return original(path)
        with mock_patch.object(Path, "read_bytes", read):
            data = extract(self.project, "server", paths=["untracked/selected.txt"], include_untracked=True)
        self.assertIn(b"selected.txt", data)
        self.assertNotIn(b"unrelated.dat", data)

    def test_update_preserves_an_existing_history_only_merge(self):
        wt = self.initialize()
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

    def test_remote_file_additions_deletions_and_reverse_range(self):
        wt = self.initialize()
        (self.seed / "empty.txt").write_bytes(b"")
        svn(self.seed, "add", "empty.txt")
        svn(self.seed, "delete", "remove.txt")
        svn(self.seed, "commit", "-m", "file add and delete")
        apply(self.project, "a", extract(self.project, "svn", change=3))
        self.assertEqual((wt / "empty.txt").read_bytes(), b"")
        self.assertFalse((wt / "remove.txt").exists())
        git(wt, "add", "--all")
        git(wt, "commit", "-m", "accept patch")
        apply(self.project, "a", extract(self.project, "svn", revision="3:2"))
        self.assertFalse((wt / "empty.txt").exists())
        self.assertEqual((wt / "remove.txt").read_bytes(), b"remove me\n")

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


if __name__ == "__main__":
    unittest.main()
