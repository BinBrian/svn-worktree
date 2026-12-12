import json
import os
from pathlib import Path
import stat
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt.config import Config, _resolve_abs
from svnwt.process import Error, git, run, svn
from svnwt.project import Project

try:
    from tests.support import SvnwtTestCase
except ImportError:
    from support import SvnwtTestCase


class BaselineSyncTests(SvnwtTestCase):
    def test_config_path_safety(self):
        missing_path = self.project_root / "missing_path.json"
        missing_path.write_text(json.dumps({"svn": {"url": self.url}}), encoding="utf-8")
        with self.assertRaisesRegex(Error, "svn.path is required"):
            Config.load(missing_path)
        for value in ("../outside", ".SVN", ".git", ".svnwt", "checkout/nested"):
            config = self.project_root / "bad.json"
            config.write_text(
                json.dumps({"svn": {"url": self.url, "path": "checkout"}, "workspace": {"worktrees": value}}),
                encoding="utf-8",
            )
            with self.assertRaises(Error):
                Config.load(config)
        bad_ws = self.project_root / "bad_ws.json"
        bad_ws.write_text(
            json.dumps({"workspace": "not-an-object", "svn": {"url": self.url, "path": "checkout"}}),
            encoding="utf-8",
        )
        with self.assertRaises(Error):
            Config.load(bad_ws)
        bad_root = self.project_root / "bad_root.json"
        bad_root.write_text('["not-an-object"]', encoding="utf-8")
        with self.assertRaisesRegex(Error, "JSON object"):
            Config.load(bad_root)
        malformed = self.project_root / "malformed.json"
        malformed.write_text("{invalid json", encoding="utf-8")
        with self.assertRaises(Error):
            Config.load(malformed)
        for const in ("NaN", "Infinity", "-Infinity"):
            bad_const = self.project_root / "bad_const.json"
            bad_const.write_text(
                f'{{"svn": {{"url": "{self.url}", "path": "checkout"}}, "extra": {const}}}',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(Error, "Invalid JSON constant"):
                Config.load(bad_const)
        for bad_url in (
            "https:///trunk",
            "https://svn.example.com:bad/trunk",
            "https://svn.example.com:99999/trunk",
            "https://svn.example.com:0/trunk",
            "https://svn.example.com:/trunk",
            "https://svn.example.com/trunk?",
            "https://svn.example.com/trunk#",
            "https://user:pass@svn.example.com/trunk",
            "https://@svn.example.com/trunk",
            "https://bad host/trunk",
            "file:///",
            "file://localhost:bad/trunk",
            "file://localhost:8080/trunk",
            "file://@localhost/trunk",
            "file://bad host/trunk",
            "http:relative/trunk",
        ):
            bad_url_cfg = self.project_root / "bad_url.json"
            bad_url_cfg.write_text(
                json.dumps({"svn": {"url": bad_url, "path": "checkout"}}),
                encoding="utf-8",
            )
            with self.assertRaises(Error, msg=f"Should reject URL: {bad_url}"):
                Config.load(bad_url_cfg)
        for good_file_url in (
            "file:///C:/repo/trunk",
            "file://localhost/repo/trunk",
            "file://server/share/repo",
        ):
            good_cfg = self.project_root / "good_url.json"
            good_cfg.write_text(
                json.dumps({"svn": {"url": good_file_url, "path": "checkout"}}),
                encoding="utf-8",
            )
            self.assertEqual(Config.load(good_cfg).url, good_file_url)
        self.assertTrue(_resolve_abs("nonexistent-relative-svnwt.json").is_absolute())
        if os.name == "nt":
            target_dir = self.project_root / "real_target"
            target_dir.mkdir()
            junction_ws = self.project_root / "junction_ws"
            junction_meta = self.project_root / ".svnwt"
            jcfg = self.project_root / "jcfg.json"
            jcfg.write_text(
                json.dumps({"svn": {"url": self.url, "path": "real_target"}, "workspace": {"worktrees": "junction_ws"}}),
                encoding="utf-8",
            )
            try:
                run(["cmd", "/c", "mklink", "/J", str(junction_ws), str(target_dir)])
            except Error:
                # Restricted sandboxes may disallow creating NTFS reparse points; verify lstat tag detection directly.
                junction_ws.mkdir()
                junction_meta.mkdir()
                fake_stat = type("FakeStat", (), {"st_reparse_tag": 0xA0000003})()
                real_lstat = os.lstat
                def fake_lstat(p):
                    if Path(p) in {junction_ws, junction_meta}:
                        return fake_stat
                    return real_lstat(p)
                with mock_patch("svnwt.config.os.lstat", side_effect=fake_lstat):
                    with self.assertRaisesRegex(Error, "Links are unsupported"):
                        Config.load(jcfg)
                    with self.assertRaisesRegex(Error, "must not be a link"):
                        Project(Config.load(self.config_path))
                junction_meta.rmdir()
            else:
                try:
                    with self.assertRaisesRegex(Error, "Links are unsupported"):
                        Config.load(jcfg)
                finally:
                    os.rmdir(junction_ws)
                run(["cmd", "/c", "mklink", "/J", str(junction_meta), str(target_dir)])
                try:
                    with self.assertRaisesRegex(Error, "must not be a link"):
                        Project(Config.load(self.config_path))
                finally:
                    os.rmdir(junction_meta)
        else:
            real_proj = self.root / "real-proj"
            real_sub = real_proj / "sub"
            real_sub.mkdir(parents=True)
            real_cfg = real_proj / "svnwt.json"
            real_cfg.write_text(json.dumps({"svn": {"url": self.url, "path": "real-wc"}}), encoding="utf-8")
            other_dir = self.root / "other"
            other_dir.mkdir()
            (other_dir / "svnwt.json").write_text(json.dumps({"svn": {"url": self.url, "path": "wrong-wc"}}), encoding="utf-8")
            os.symlink(real_sub, other_dir / "link")
            loaded = Config.load(other_dir / "link" / ".." / "svnwt.json")
            self.assertEqual(loaded.svn_path.name, "real-wc")

    def test_baseline_external_manifest_and_existing_svn_wc_are_independent(self):
        svn_dir = self.project.config.svn_path
        svn(self.root, "checkout", self.url, str(svn_dir))
        (svn_dir / "app.txt").write_bytes(b"local work must survive\n")
        if os.name == "nt":
            with self.project.lock(create_meta=True):
                self.assertFalse(bool(os.stat(self.project.meta).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN))
        wt = self.initialize()
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"local work must survive\n")
        self.assertFalse((wt / "libs" / ".svn").exists())
        self.assertTrue((self.project.repo / ".svn").is_dir())
        self.assertTrue((self.project.repo / ".git").is_dir())
        if os.name == "nt":
            self.assertTrue(bool(os.stat(self.project.meta).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN))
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

    def test_external_name_containing_hash_and_comment_lines(self):
        svn(self.seed, "update")
        definitions = f"# comment line\n{self.external_url} deps#1\n"
        svn(self.seed, "propset", "--", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "hash in external path")
        wt = self.initialize()
        self.assertEqual((wt / "deps#1" / "lib.txt").read_bytes(), b"lib v1\n")
        status = json.loads(run([sys.executable, "-m", "svnwt", "--config", self.config_path, "status"]))
        self.assertEqual(status["svn"], [])

    def test_doctor_and_effective_base_reject_corrupted_or_missing_baseline_manifests(self):
        from svnwt.patch import extract
        wt = self.initialize()
        (self.seed / "app.txt").write_bytes(b"second baseline\n")
        svn(self.seed, "commit", "-m", "second baseline")
        middle = self.project.sync()
        git(wt, "merge", "--ff-only", middle)
        (self.seed / "remove.txt").write_bytes(b"third baseline\n")
        svn(self.seed, "commit", "-m", "third baseline")
        latest = self.project.sync()
        self.assertEqual(self.project.effective_base("a"), middle)
        self.assertEqual(extract(self.project, "a"), b"")

        # Corrupted latest manifest must fail doctor(full=True), doctor(full=False), and sync().
        latest_file = self.project.meta / "baselines" / (latest + ".json")
        saved_latest = latest_file.read_bytes()
        for bad_content in (
            "{}",
            json.dumps({"git_commit": latest, "sources": []}),
            json.dumps({"git_commit": latest, "sources": [{"path": ".", "url": self.url, "repository_uuid": "u", "revision": True}]}),
            "{broken json",
        ):
            latest_file.write_text(bad_content, encoding="utf-8")
            with self.assertRaisesRegex(Error, "Invalid baseline manifest"):
                self.project.doctor(full=False)
            with self.assertRaisesRegex(Error, "Invalid baseline manifest"):
                self.project.doctor(full=True)
            with self.assertRaisesRegex(Error, "Invalid baseline manifest"):
                self.project.sync()
        latest_file.write_bytes(saved_latest)
        self.assertTrue(self.project.doctor(full=True)["ok"])

        # Missing intermediate baseline manifest along first-parent chain must fail doctor() AND effective_base()/diff.
        middle_file = self.project.meta / "baselines" / (middle + ".json")
        saved_middle = middle_file.read_bytes()
        middle_file.unlink()
        with self.assertRaisesRegex(Error, "Missing baseline manifest"):
            self.project.doctor(full=True)
        with self.assertRaisesRegex(Error, "--base"):
            extract(self.project, "a")
        middle_file.write_bytes(saved_middle)
        self.assertEqual(extract(self.project, "a"), b"")


if __name__ == "__main__":
    unittest.main()
