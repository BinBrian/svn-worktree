import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch as mock_patch
import xml.etree.ElementTree as ET

from svnwt.cli import _init_project, execute, parser
from svnwt.config import Config, STATE_SCHEMA, _resolve_abs, project_path, workspace_paths
from svnwt import patch as patch_api
from svnwt.process import Error
from svnwt.project import Project
from svnwt import svn as svn_api

FAKE_URL = "https://svn.example.com/project/trunk"
FAKE_UUID = "11111111-2222-3333-4444-555555555555"
FAKE_BASELINE = "a" * 40


def _write_state(root, *, svn_path="my-project", worktrees_dir="worktrees", schema=STATE_SCHEMA):
    meta = root / ".svnwt"
    meta.mkdir(exist_ok=True)
    (meta / "state.json").write_text(
        json.dumps({
            "schema": schema,
            "svn": {"path": svn_path, "url": FAKE_URL, "repository_uuid": FAKE_UUID},
            "worktrees_dir": worktrees_dir,
            "baseline": FAKE_BASELINE,
            "ignores": [],
            "worktrees": {},
        }),
        encoding="utf-8",
    )


class ConfigStateAndCliInitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="svnwt-unit-")
        self.addCleanup(self.temp.cleanup)
        self.root = _resolve_abs(self.temp.name)
        self.project_root = self.root / "project"
        self.project_root.mkdir()

    def test_paths_discovery_and_state_schema_guards(self):
        cfg = Config.build(self.project_root, FAKE_URL + "/", FAKE_UUID, "./sub/wc", str(self.project_root / "wts"))
        self.assertEqual((cfg.url, cfg.svn_rel, cfg.worktrees_rel), (FAKE_URL, "sub/wc", "wts"))
        for bad in ("", ".", "../out", ".svn", ".git", ".svnwt", str(self.root / "out"), str(self.project_root)):
            with self.assertRaises(Error):
                project_path(self.project_root, bad)
        with self.assertRaises(Error):
            Config.build(self.project_root, FAKE_URL, FAKE_UUID, "wc", "wc/nested")

        # Existing file ancestor in worktrees path is rejected (M1).
        (self.project_root / "plain_file").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(Error, "Worktrees path is not a directory"):
            workspace_paths(self.project_root, "wc", "plain_file/nested")

        # Case-insensitive / alias overlap via samefile is rejected (H1).
        existing_wc = self.project_root / "Checkout"
        existing_wc.mkdir()
        alias_dir = self.project_root / "checkout_alias"
        alias_dir.mkdir()
        real_samefile = os.path.samefile
        with mock_patch(
            "svnwt.config.os.path.samefile",
            side_effect=lambda a, b: True if {Path(a), Path(b)} == {alias_dir, existing_wc} else real_samefile(a, b),
        ):
            with self.assertRaisesRegex(Error, "separate non-root directories"):
                workspace_paths(self.project_root, "Checkout", "checkout_alias/sub")

        if os.name == "nt":
            # Trailing dot/space Windows path aliases are rejected (H1).
            for win_alias in ("Checkout.", "Checkout ", ".svnwt.", "..."):
                with self.assertRaisesRegex(Error, "Unsafe project path"):
                    project_path(self.project_root, win_alias)
            # Windows 8.3 short name (when enabled on volume) must not bypass overlap check (H1).
            long_wc = self.project_root / "very_long_checkout_directory_name"
            long_wc.mkdir()
            import ctypes
            buf = ctypes.create_unicode_buffer(512)
            if ctypes.windll.kernel32.GetShortPathNameW(str(long_wc), buf, len(buf)):
                short_name = Path(buf.value).name
                if short_name.casefold() != long_wc.name.casefold():
                    with self.assertRaisesRegex(Error, "separate non-root directories"):
                        workspace_paths(self.project_root, long_wc.name, short_name)
                    with self.assertRaisesRegex(Error, "separate non-root directories"):
                        workspace_paths(self.project_root, long_wc.name, short_name + "/nested")

        with self.assertRaisesRegex(Error, "not initialized"):
            Project.open(self.project_root)
        self.assertFalse((self.project_root / ".svnwt").exists())
        (self.project_root / ".svnwt" / "repo").mkdir(parents=True)
        with self.assertRaisesRegex(Error, "Incomplete initialization"):
            Project.open(self.project_root)
        _write_state(self.project_root, schema=3)
        with self.assertRaisesRegex(Error, r"Unsupported or corrupted state schema.*preserve \.svnwt.*matching svnwt version") as cm:
            Project.open(self.project_root)
        self.assertNotIn("reinitialize", str(cm.exception).lower())

        _write_state(self.project_root)
        deep = self.project_root / "my-project" / "sub"
        deep.mkdir(parents=True)
        self.assertEqual(Config.discover_root(deep), self.project_root)
        # Broken child .svnwt stops upward discovery instead of falling through to parent.
        sub = self.project_root / "broken-child"
        (sub / ".svnwt" / "locks").mkdir(parents=True)
        self.assertEqual(Config.discover_root(sub), sub)
        with self.assertRaisesRegex(Error, "not initialized"):
            Project.open(sub)
        # state.json symlink (including dangling) is rejected (M3).
        state_file = self.project_root / ".svnwt" / "state.json"
        with mock_patch("svnwt.config.is_link", side_effect=lambda p: Path(p) == state_file):
            with self.assertRaisesRegex(Error, "Invalid state file"):
                Project.open(self.project_root)
            with self.assertRaisesRegex(Error, "Invalid state file"):
                _init_project(parser().parse_args(["-C", str(self.project_root), "init"]))
        if os.name == "nt":
            jdir = self.project_root / "junction_ws"
            jdir.mkdir()
            real_lstat = os.lstat
            fake_stat = type("FakeStat", (), {"st_reparse_tag": 0xA0000003})()
            with mock_patch("svnwt.config.os.lstat", side_effect=lambda p: fake_stat if Path(p) == jdir else real_lstat(p)):
                for raw in ("junction_ws", str(jdir)):
                    with self.assertRaisesRegex(Error, "Links are unsupported"):
                        project_path(self.project_root, raw)

    def test_invalid_worktree_records_are_rejected_before_git_or_locks(self):
        _write_state(self.project_root, worktrees_dir="custom/trees")
        project = Project.open(self.project_root)
        state = project.state()
        valid = {"path": "custom/trees/a", "branch": "svnwt/a", "base": FAKE_BASELINE}
        for name, entry, error in (
            ("svn", valid, "entry"),
            ("../a", valid, "entry"),
            ("a", None, "entry"),
            ("a", {}, "path"),
            ("a", dict(valid, path="my-project"), "path"),
            ("a", dict(valid, path="custom/trees/b"), "path"),
            ("a", dict(valid, branch="svnwt/b"), "branch"),
            ("a", dict(valid, base=None), "base"),
            ("a", dict(valid, base="HEAD"), "base"),
        ):
            with self.subTest(name=name, entry=entry):
                state["worktrees"] = {name: entry}
                project.state_file.write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaisesRegex(Error, "Invalid state file: .*" + error):
                    execute(parser().parse_args(["-C", str(self.project_root), "doctor"]))
                with self.assertRaisesRegex(Error, "Invalid state file"):
                    project.state()
                self.assertFalse(project.locks_dir.exists())

    @unittest.skipIf(os.name == "nt", "Creating symlinks requires privileges on Windows")
    def test_state_link_inserted_after_open_is_rejected_on_read_and_write(self):
        _write_state(self.project_root)
        project = Project.open(self.project_root)
        state = project.state()
        outside = self.root / "outside.json"
        project.state_file.rename(outside)
        project.state_file.symlink_to(outside)
        for dangling in (False, True):
            if dangling:
                outside.unlink()
            with self.assertRaisesRegex(Error, "Invalid state file"):
                project.state()
            with self.assertRaisesRegex(Error, "Invalid state file"):
                project.store(state)
            self.assertTrue(project.state_file.is_symlink())

    def test_cli_init_guards_idempotency_and_output(self):
        for argv, pattern in (
            (["-C", str(self.project_root), "init"], "SVN working copy path is required"),
            (["-C", str(self.project_root), "init", "missing"], "Not an existing SVN working copy root"),
        ):
            with self.assertRaisesRegex(Error, pattern):
                _init_project(parser().parse_args(argv))
        self.assertFalse((self.project_root / ".svnwt").exists())

        wc = self.project_root / "my-project"
        (wc / ".svn").mkdir(parents=True)
        sub = wc / "sub"
        sub.mkdir()
        with self.assertRaisesRegex(Error, "Not an SVN working copy root"):
            _init_project(parser().parse_args(["-C", str(self.project_root), "init", "my-project/sub"]))
        # Subdir with stray .svn/ whose SVN wcroot-abspath points to parent WC is rejected (H2).
        (sub / ".svn").mkdir()
        parent_wc_xml = ET.fromstring(
            f'<info><entry revision="5"><url>{FAKE_URL}/sub</url>'
            f'<repository><uuid>{FAKE_UUID}</uuid></repository>'
            f'<wc-info><wcroot-abspath>{wc}</wcroot-abspath></wc-info></entry></info>'
        )
        with mock_patch("svnwt.svn.xml", return_value=parent_wc_xml):
            with self.assertRaisesRegex(Error, "Not an SVN working copy root"):
                _init_project(parser().parse_args(["-C", str(self.project_root), "init", "my-project/sub"]))
        self.assertFalse((self.project_root / ".svnwt").exists())
        # Real WC root passes wc_root_info when wcroot-abspath matches the target directory.
        root_wc_xml = ET.fromstring(
            f'<info><entry revision="5"><url>{FAKE_URL}</url>'
            f'<repository><uuid>{FAKE_UUID}</uuid></repository>'
            f'<wc-info><wcroot-abspath>{wc}</wcroot-abspath></wc-info></entry></info>'
        )
        with mock_patch("svnwt.svn.xml", return_value=root_wc_xml):
            self.assertEqual(svn_api.wc_root_info(wc), {"url": FAKE_URL, "repository_uuid": FAKE_UUID, "revision": 5})
        with self.assertRaisesRegex(Error, "Cannot initialize inside an SVN working copy"):
            _init_project(parser().parse_args(["-C", str(sub), "init", "x"]))

        fake_info = {"url": FAKE_URL + "/", "repository_uuid": FAKE_UUID, "revision": 5}
        args = parser().parse_args(["-C", str(self.project_root), "init", str(wc), "--worktrees", "wts"])
        with mock_patch("svnwt.cli.svn_api.wc_root_info", return_value=fake_info), \
                mock_patch.object(Project, "initialize", return_value=FAKE_BASELINE):
            out = execute(args)
        self.assertEqual(out, {
            "baseline": FAKE_BASELINE,
            "svn": {"path": "my-project", "url": FAKE_URL, "repository_uuid": FAKE_UUID},
            "worktrees_dir": "wts",
        })

        _write_state(self.project_root, worktrees_dir="wts")
        for ok_argv in (
            ["-C", str(self.project_root), "init"],
            ["-C", str(self.project_root), "init", "my-project"],
            ["-C", str(self.project_root), "init", str(wc), "--worktrees", "wts"],
        ):
            self.assertFalse(_init_project(parser().parse_args(ok_argv))[1])
        for bad_argv in (
            ["-C", str(self.project_root), "init", "other"],
            ["-C", str(self.project_root), "init", "--worktrees", "other"],
        ):
            with self.assertRaisesRegex(Error, "already initialized"):
                _init_project(parser().parse_args(bad_argv))
        with self.assertRaisesRegex(Error, "Already inside svnwt project"):
            _init_project(parser().parse_args(["-C", str(sub), "init"]))

    def test_initialize_sync_and_patch_target_identity_with_real_git(self):
        wc = self.project_root / "my-project"
        (wc / ".svn").mkdir(parents=True)
        at_url = "https://svn.example.com/project/v@beta"
        project = Project(Config.build(self.project_root, at_url, FAKE_UUID, "my-project", "wts"))
        remote_xml = ET.fromstring(
            f'<info><entry revision="12"><url>{at_url}</url>'
            f'<repository><uuid>{FAKE_UUID}</uuid></repository></entry></info>'
        )
        fake_info = {"url": at_url, "repository_uuid": FAKE_UUID, "revision": 12}
        fake_manifest = [{"path": ".", "url": at_url, "repository_uuid": FAKE_UUID, "revision": 12}]

        def fake_svn(cwd, *args, **kwargs):
            if args and args[0] == "checkout":
                target = Path(args[-1])
                (target / ".svn").mkdir(parents=True, exist_ok=True)
                (target / "app.txt").write_bytes(b"hello\n")
            return b""

        with mock_patch("svnwt.project.svn_api.wc_root_info", return_value=fake_info), \
                mock_patch("svnwt.project.svn_api.xml", return_value=remote_xml) as mock_xml, \
                mock_patch("svnwt.project.svn_api.manifest", return_value=fake_manifest), \
                mock_patch("svnwt.project.svn_api.assert_clean"), \
                mock_patch("svnwt.project.svn", side_effect=fake_svn):
            commit = project.initialize()
            # Remote svn info must append trailing '@' so URLs containing '@' work (M2).
            self.assertEqual(mock_xml.call_args.args[1:], ("info", at_url + "@"))
            reopened = Project.open(self.project_root)
            self.assertEqual(reopened.config, project.config)
            self.assertEqual(reopened.initialize(), commit)
            with self.assertRaisesRegex(Error, "configuration differs"):
                Project(Config.build(self.project_root, at_url, FAKE_UUID, "my-project", "worktrees")).initialize()
            patch_api._check_target(reopened, "svn", wc)

        switched = {"url": "https://svn.example.com/project/branches/other", "repository_uuid": FAKE_UUID, "revision": 12}
        wrong_uuid = {"url": at_url, "repository_uuid": "99999999-9999-9999-9999-999999999999", "revision": 12}
        bad_remote = ET.fromstring(
            f'<info><entry revision="13"><url>{at_url}</url>'
            f'<repository><uuid>{wrong_uuid["repository_uuid"]}</uuid></repository></entry></info>'
        )
        with mock_patch("svnwt.project.svn_api.assert_clean"), mock_patch("svnwt.project.svn_api.xml", return_value=bad_remote):
            with self.assertRaisesRegex(Error, "Remote SVN source identity differs"):
                reopened.sync()
        with mock_patch("svnwt.project.svn_api.assert_clean"), \
                mock_patch("svnwt.project.svn_api.xml", return_value=remote_xml), \
                mock_patch("svnwt.project.svn_api.info", return_value=switched):
            with self.assertRaisesRegex(Error, "belongs to a different source"):
                reopened.sync()
        with mock_patch("svnwt.project.svn_api.wc_root_info", return_value=switched):
            with self.assertRaisesRegex(Error, "SVN working copy URL differs"):
                patch_api._check_target(reopened, "svn", wc)
        with mock_patch("svnwt.project.svn_api.wc_root_info", return_value=wrong_uuid):
            with self.assertRaisesRegex(Error, "repository UUID differs"):
                patch_api._check_target(reopened, "svn", wc)


if __name__ == "__main__":
    unittest.main()
