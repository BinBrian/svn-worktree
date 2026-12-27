import json
import os
from pathlib import Path
import stat
import sys
import unittest
from unittest.mock import patch as mock_patch

from svnwt import svn as svn_api
from svnwt.worktree import effective_base
from svnwt.maintenance import doctor, initialize
from svnwt.baseline import sync
from svnwt.locks import project_lock
from svnwt.state import STATE_SCHEMA, config_from_state, open_project, read_state
from svnwt.config import Config, Project, resolve_abs
from svnwt.patch import extract
from svnwt.exchange import merge
from svnwt.process import Error, git, run, svn

try:
    from tests.support import SvnwtTestCase
except ImportError:
    from support import SvnwtTestCase


class BaselineSyncTests(SvnwtTestCase):
    def test_config_path_safety(self):
        for value in ("../outside", ".SVN", ".git", ".svnwt", "checkout/nested", "."):
            with self.assertRaises(Error):
                Config.build(self.project_root, self.url, self.repo_uuid, "checkout", worktrees=value)
        with self.assertRaisesRegex(Error, "UUID"):
            Config.build(self.project_root, self.url, "", "checkout")
        for bad_state in (
            ["not-an-object"],
            {"schema": 2, "config": [self.url, "checkout", "worktrees"], "worktrees": {}},
            {"schema": STATE_SCHEMA, "svn": "not-an-object", "worktrees_dir": "worktrees"},
            {"schema": STATE_SCHEMA, "svn": {"url": self.url, "repository_uuid": self.repo_uuid, "path": str(self.svn_path)}, "worktrees_dir": "worktrees"},
            {"schema": STATE_SCHEMA, "svn": {"url": self.url, "repository_uuid": self.repo_uuid, "path": "checkout"}, "worktrees_dir": str(self.project_root / "wts")},
        ):
            with self.assertRaises(Error):
                config_from_state(self.project_root, bad_state)
        bad_meta = self.project_root / ".svnwt"
        bad_meta.mkdir()
        state_file = bad_meta / "state.json"
        state_file.write_text("{invalid json", encoding="utf-8")
        with self.assertRaisesRegex(Error, "Invalid state file"):
            open_project(self.project_root)
        for const in ("NaN", "Infinity", "-Infinity"):
            state_file.write_text(
                f'{{"schema": {STATE_SCHEMA}, "svn": {{"url": "{self.url}", "repository_uuid": "{self.repo_uuid}", "path": "checkout"}}, "worktrees_dir": "worktrees", "extra": {const}}}',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(Error, "Invalid JSON constant"):
                open_project(self.project_root)
        state_file.unlink()
        bad_meta.rmdir()
        for bad_url in ("", "http:relative/trunk", "https://bad host/trunk"):
            with self.assertRaises(Error):
                Config.build(self.project_root, bad_url, self.repo_uuid, "checkout")
        self.assertEqual(
            Config.build(self.project_root, "svn+ssh://alice@svn.example.com/repo/trunk/", self.repo_uuid, "checkout").url,
            "svn+ssh://alice@svn.example.com/repo/trunk",
        )
        self.assertTrue(resolve_abs("nonexistent-relative-project").is_absolute())
        if os.name == "nt":
            target_dir = self.project_root / "real_target"
            target_dir.mkdir()
            junction_ws = self.project_root / "junction_ws"
            junction_meta = self.project_root / ".svnwt"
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
                        Config.build(self.project_root, self.url, self.repo_uuid, "real_target", worktrees="junction_ws")
                    with self.assertRaisesRegex(Error, "Links are unsupported"):
                        Config.build(self.project_root, self.url, self.repo_uuid, "real_target", worktrees=str(junction_ws))
                    with self.assertRaisesRegex(Error, "must not be a link"):
                        open_project(self.project_root)
                junction_meta.rmdir()
                junction_ws.rmdir()
            else:
                try:
                    with self.assertRaisesRegex(Error, "Links are unsupported"):
                        Config.build(self.project_root, self.url, self.repo_uuid, "real_target", worktrees="junction_ws")
                    with self.assertRaisesRegex(Error, "Links are unsupported"):
                        Config.build(self.project_root, self.url, self.repo_uuid, "real_target", worktrees=str(junction_ws))
                finally:
                    os.rmdir(junction_ws)
                run(["cmd", "/c", "mklink", "/J", str(junction_meta), str(target_dir)])
                try:
                    with self.assertRaisesRegex(Error, "must not be a link"):
                        open_project(self.project_root)
                finally:
                    os.rmdir(junction_meta)
        else:
            real_proj = self.root / "real-proj"
            real_sub = real_proj / "sub"
            real_sub.mkdir(parents=True)
            real_meta = real_proj / ".svnwt"
            real_meta.mkdir()
            (real_meta / "state.json").write_text(
                json.dumps({
                    "schema": STATE_SCHEMA,
                    "svn": {"path": "real-wc", "url": self.url, "repository_uuid": self.repo_uuid},
                    "worktrees_dir": "worktrees",
                    "baseline": "0" * 40,
                    "ignores": [],
                    "worktrees": {},
                }),
                encoding="utf-8",
            )
            other_dir = self.root / "other"
            other_dir.mkdir()
            other_meta = other_dir / ".svnwt"
            other_meta.mkdir()
            (other_meta / "state.json").write_text(
                json.dumps({
                    "schema": STATE_SCHEMA,
                    "svn": {"path": "wrong-wc", "url": self.url, "repository_uuid": self.repo_uuid},
                    "worktrees_dir": "worktrees",
                    "baseline": "0" * 40,
                    "ignores": [],
                    "worktrees": {},
                }),
                encoding="utf-8",
            )
            os.symlink(real_sub, other_dir / "link")
            loaded, _ = open_project(Config.discover_root(other_dir / "link"))
            self.assertEqual(loaded.config.svn_path.name, "real-wc")

    def test_baseline_external_manifest_and_existing_svn_wc_are_independent(self):
        svn_dir = self.project.config.svn_path
        svn(self.root, "checkout", self.url, str(svn_dir))
        (svn_dir / "app.txt").write_bytes(b"local work must survive\n")
        if os.name == "nt":
            with project_lock(self.project, create_meta=True):
                self.assertFalse(bool(os.stat(self.project.meta).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN))
        wt = self.initialize()
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual((svn_dir / "app.txt").read_bytes(), b"local work must survive\n")
        self.assertFalse((wt / "libs" / ".svn").exists())
        self.assertTrue((self.project.repo / ".svn").is_dir())
        self.assertTrue((self.project.repo / ".git").is_dir())
        self.assertFalse((self.project_root / "svnwt.json").exists())
        self.assertFalse((self.project.meta / "config.json").exists())
        if os.name == "nt":
            self.assertTrue(bool(os.stat(self.project.meta).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN))
        tracked = git(self.project.repo, "ls-files", "-z").decode().split("\0")
        self.assertFalse(any(".svn" in Path(path).parts or ".git" in Path(path).parts for path in tracked))
        state = read_state(self.project).payload()
        self.assertEqual(state["schema"], STATE_SCHEMA)
        self.assertEqual(state["svn"], {"path": "checkout", "url": self.url, "repository_uuid": self.repo_uuid})
        self.assertEqual(state["worktrees_dir"], "worktrees")
        reopened, _ = open_project(self.project_root)
        self.assertEqual(reopened.config, self.project.config)
        commit = state["baseline"]
        manifest = json.loads((self.project.meta / "baselines" / (commit + ".json")).read_text())
        sources = {entry["path"]: entry for entry in manifest["sources"]}
        self.assertEqual(set(sources), {".", "libs", "fixed"})
        self.assertFalse(sources["libs"]["external"]["revision_fixed"])
        self.assertTrue(sources["fixed"]["external"]["revision_fixed"])
        self.assertNotEqual(sources["."]["repository_uuid"], sources["libs"]["repository_uuid"])
        self.assertEqual(initialize(self.project), commit)

    def test_init_requires_existing_svn_wc_and_guards_uuid_and_switch(self):
        # Missing native SVN working copy must fail instead of checking out automatically.
        with self.assertRaisesRegex(Error, "Not an SVN working copy root"):
            initialize(self.project)
        self.assertFalse(self.svn_path.exists())
        self.assertFalse(self.project.meta.exists())

        wt = self.initialize()
        # Switching the native SVN working copy must NOT cause sync() to follow the switched branch.
        other_branch = (self.root / "repository").as_uri() + "/other-branch"
        svn(self.root, "copy", self.url, other_branch, "-m", "branch")
        other_seed = self.root / "other-seed"
        svn(self.root, "checkout", other_branch, str(other_seed))
        (other_seed / "app.txt").write_bytes(b"other branch only\n")
        svn(other_seed, "commit", "-m", "edit other branch")
        svn(self.svn_path, "switch", other_branch)
        before = read_state(self.project).baseline
        original = (self.project.meta / "baselines" / (before + ".json")).read_bytes()
        synced = sync(self.project)
        self.assertEqual(before, synced)
        self.assertEqual((self.project.meta / "baselines" / (synced + ".json")).read_bytes(), original)
        manifest = json.loads((self.project.meta / "baselines" / (synced + ".json")).read_text())
        root_source = next(entry for entry in manifest["sources"] if entry["path"] == ".")
        self.assertEqual(root_source["url"], self.url)
        self.assertEqual(root_source["repository_uuid"], self.repo_uuid)
        self.assertEqual(root_source["revision"], 2)
        self.assertEqual(svn_api.info(self.project.repo)["revision"], 4)
        self.assertEqual((self.project.repo / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
        self.assertEqual(sync(self.project), synced)
        with self.assertRaisesRegex(Error, "SVN working copy URL differs"):
            doctor(self.project, full=False)

        # Replacing native WC with a different repository UUID must be rejected by doctor and merge->svn.
        svn(self.svn_path, "switch", self.url)
        (wt / "app.txt").write_bytes(b"wt edit\n")
        fake_info = {"url": self.url, "repository_uuid": "00000000-0000-0000-0000-000000000000", "revision": 1}
        with mock_patch("svnwt.baseline.svn_api.wc_root_info", return_value=fake_info):
            with self.assertRaisesRegex(Error, "repository UUID differs"):
                doctor(self.project, full=False)
            with self.assertRaisesRegex(Error, "repository UUID differs"):
                merge(self.project, "a", "svn", dry_run=True)

    def test_init_rejects_versioned_subdirectory_with_stray_svn_metadata(self):
        self.checkout_svn()
        sub_wc = self.svn_path / "stray_sub"
        sub_wc.mkdir()
        svn(self.svn_path, "add", "stray_sub")
        svn(self.svn_path, "commit", "-m", "add versioned subdirectory")
        (sub_wc / ".svn").mkdir()
        with self.assertRaisesRegex(Error, "Not an SVN working copy root"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "checkout/stray_sub"])
        self.assertFalse(self.project.meta.exists())

    def test_init_and_sync_with_at_sign_in_svn_url(self):
        at_url = self.url.rsplit("/", 1)[0] + "/v@beta"
        svn(self.root, "mkdir", at_url + "@", "-m", "branch with at sign")
        at_proj = self.root / "at-project"
        at_proj.mkdir()
        at_wc = at_proj / "wc"
        svn(self.root, "checkout", at_url + "@", str(at_wc))
        at_out = json.loads(run([sys.executable, "-m", "svnwt", "-C", at_proj, "init", "wc"]))
        self.assertEqual(at_out["svn"]["url"], at_url)
        self.assertEqual(json.loads(run([sys.executable, "-m", "svnwt", "-C", at_proj, "sync"]))["baseline"], at_out["baseline"])

    def test_init_rechecks_checked_out_source_before_recording_baseline(self):
        self.checkout_svn()
        wrong_source = {"path": ".", "url": self.url, "repository_uuid": "other", "revision": 2}
        with mock_patch("svnwt.baseline.svn_api.manifest", return_value=[wrong_source]):
            with self.assertRaisesRegex(Error, "SVN source identity differs"):
                initialize(self.project)
        self.assertFalse(self.project.state_file.exists())
        self.assertFalse((self.project.meta / "baselines").exists())
        self.assertEqual(git(self.project.repo, "ls-files"), b"")
        with self.assertRaisesRegex(Error, "Incomplete initialization"):
            run([sys.executable, "-m", "svnwt", "-C", self.project_root, "init", "checkout"])

    def test_unchanged_sync_does_not_checkout_or_create_commit(self):
        self.initialize()
        before = read_state(self.project).baseline
        with mock_patch("svnwt.baseline.svn", wraps=svn) as commands:
            actual = sync(self.project)
        checkouts = [call.args for call in commands.call_args_list if "checkout" in call.args]
        self.assertEqual(checkouts, [], "Unchanged sync downloads a full checkout again")
        self.assertEqual(actual, before)

    def test_changed_sync_updates_cached_checkout_and_preserves_unchanged_files(self):
        self.initialize()
        untouched = self.project.repo / "remove.txt"
        original_time = untouched.stat().st_mtime_ns
        (self.seed / "app.txt").write_bytes(b"incremental update\n")
        svn(self.seed, "commit", "-m", "changed source")
        with mock_patch("svnwt.baseline.svn", wraps=svn) as commands, \
                mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Incremental sync reads code files in Python")):
            sync(self.project)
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
        before = read_state(self.project).baseline
        with self.assertRaisesRegex(Error, "Internal repository was modified"):
            sync(self.project)
        self.assertEqual(read_state(self.project).baseline, before)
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
            sync(self.project)
        self.assertEqual(git(self.project.repo, "show", "HEAD:old-dir"), b"directory became a file\n")
        self.assertEqual(git(self.project.repo, "show", "HEAD:app.txt/child.txt"), b"file became a directory\n")
        self.assertEqual(git(self.project.repo, "show", "HEAD:new-dir/nested/binary.dat"), b"\0baseline binary\1")
        self.assertFalse((self.project.repo / "remove.txt").exists())

    def test_file_mode_alone_changes_the_snapshot(self):
        self.initialize()
        original = read_state(self.project).baseline

        def stage_mode(repo, *args, **kwargs):
            output = git(repo, *args, **kwargs)
            # Windows checkouts do not expose SVN executable bits. Set the real Git index mode.
            if args[0] == "add":
                git(repo, "update-index", "--chmod=+x", "app.txt")
            return output

        with mock_patch("svnwt.baseline.git", side_effect=stage_mode):
            current = sync(self.project)
        self.assertNotEqual(current, original)
        self.assertTrue(git(self.project.repo, "ls-tree", current, "--", "app.txt").startswith(b"100755"))
        self.assertEqual(git(self.project.repo, "show", current + ":app.txt"),
                         git(self.project.repo, "show", original + ":app.txt"))

    def test_property_only_change_copies_svn_translated_file(self):
        self.initialize()
        svn(self.seed, "propset", "svn:eol-style", "CRLF", "app.txt")
        svn(self.seed, "commit", "-m", "change checkout line endings")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Property update reads code files in Python")):
            sync(self.project)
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
        commit1 = read_state(self.project).baseline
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
            commit2 = sync(self.project)
        manifest2 = json.loads((self.project.meta / "baselines" / (commit2 + ".json")).read_text())
        revs = {entry["path"]: entry["revision"] for entry in manifest2["sources"]}
        self.assertEqual(revs["libs"], 3)
        self.assertEqual(revs["third_party/nested_lib"], 3)
        self.assertEqual(revs["fixed"], 2)
        self.assertEqual(revs["pinned"], 2)
        # Re-syncing without further changes must NOT create empty commits for @2 peg external.
        commit3 = sync(self.project)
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
                sync(self.project)
            self.assertEqual((self.project.repo / "fixed" / "lib.txt").read_bytes(), expected)

    def test_floating_revision_only_reuses_original_manifest_but_pins_change_identity(self):
        wt = self.initialize()
        original = read_state(self.project).baseline
        manifest = self.project.meta / "baselines" / (original + ".json")
        before = manifest.read_bytes()
        svn(self.root, "mkdir", (self.root / "external").as_uri() + "/unrelated", "-m", "unrelated")
        self.assertEqual(sync(self.project), original)
        self.assertEqual(svn_api.info(self.project.repo / "libs")["revision"], 3)
        self.assertEqual(manifest.read_bytes(), before)
        (wt / "app.txt").write_bytes(b"transferable\n")
        self.assertEqual(merge(self.project, "a", "svn", dry_run=True)["files"], ["app.txt"])
        previous = original
        for revision in [3, 2]:
            defs = f"{self.external_url} libs\n-r {revision} {self.external_url} fixed\n"
            svn(self.seed, "propset", "svn:externals", defs, ".")
            svn(self.seed, "commit", "-m", "change only the pin")
            current = sync(self.project)
            self.assertNotEqual(current, previous)
            self.assertEqual(git(self.project.repo, "rev-parse", current + "^{tree}"),
                             git(self.project.repo, "rev-parse", original + "^{tree}"))
            previous = current
        with self.assertRaisesRegex(Error, "behind current baseline"):
            merge(self.project, "a", "svn", dry_run=True)

    def test_changed_external_url_updates_shared_working_tree(self):
        self.initialize()
        other = (self.root / "external").as_uri() + "/other"
        svn(self.root, "copy", self.external_url, other, "-m", "alternate external source")
        definitions = f"{other} libs\n-r 2 {self.external_url} fixed\n"
        svn(self.seed, "propset", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "repoint external")
        with mock_patch.object(Path, "read_bytes", side_effect=AssertionError("Repointing external reads code files in Python")):
            commit = sync(self.project)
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
        status = json.loads(run([sys.executable, "-m", "svnwt", "-C", self.project_root, "status"]))
        self.assertEqual(status["svn"], [])

    def test_doctor_and_effective_base_reject_corrupted_or_missing_baseline_manifests(self):
        wt = self.initialize()
        (self.seed / "app.txt").write_bytes(b"second baseline\n")
        svn(self.seed, "commit", "-m", "second baseline")
        middle = sync(self.project)
        git(wt, "merge", "--ff-only", middle)
        (self.seed / "remove.txt").write_bytes(b"third baseline\n")
        svn(self.seed, "commit", "-m", "third baseline")
        latest = sync(self.project)
        self.assertEqual(effective_base(self.project, "a", read_state(self.project)), middle)
        self.assertEqual(extract(self.project, "a"), b"")

        # Corrupted latest manifest must fail doctor(full=True), doctor(full=False), and sync().
        latest_file = self.project.meta / "baselines" / (latest + ".json")
        saved_latest = latest_file.read_bytes()
        root = next(item for item in json.loads(saved_latest)["sources"] if item["path"] == ".")
        for bad_content in (
            "{}",
            json.dumps({"git_commit": latest, "sources": []}),
            json.dumps({"git_commit": latest, "sources": [{"path": ".", "url": self.url, "repository_uuid": "u", "revision": True}]}),
            json.dumps({"git_commit": latest, "sources": [dict(root, url=self.url + "/other")]}),
            json.dumps({"git_commit": latest, "sources": [root, root]}),
            json.dumps({"git_commit": latest, "sources": [root, dict(root, path="libs")]}),
            "{broken json",
        ):
            latest_file.write_text(bad_content, encoding="utf-8")
            with self.assertRaisesRegex(Error, "Invalid baseline manifest"):
                doctor(self.project, full=False)
            with self.assertRaisesRegex(Error, "Invalid baseline manifest"):
                doctor(self.project, full=True)
            with self.assertRaisesRegex(Error, "Invalid baseline manifest"):
                sync(self.project)
        latest_file.write_bytes(saved_latest)
        self.assertTrue(doctor(self.project, full=True)["ok"])

        # Missing intermediate baseline manifest along first-parent chain must fail doctor() AND effective_base()/diff.
        middle_file = self.project.meta / "baselines" / (middle + ".json")
        saved_middle = middle_file.read_bytes()
        middle_file.unlink()
        with self.assertRaisesRegex(Error, "Missing baseline manifest"):
            doctor(self.project, full=True)
        with self.assertRaisesRegex(Error, "--base"):
            extract(self.project, "a")
        middle_file.write_bytes(saved_middle)
        self.assertEqual(extract(self.project, "a"), b"")


if __name__ == "__main__":
    unittest.main()
