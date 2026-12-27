from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import tempfile
from unittest.mock import patch

from svnwt.files import git_path
from svnwt.maintenance import ignore_add
from svnwt.state import read_state
from svnwt.cli import main
from svnwt.patch import extract
from svnwt.exchange import merge
from svnwt.process import CommandResult, git, git_capture, svn, svn_capture
from svnwt import locks

try:
    from tests.support import SvnwtTestCase, snapshot
except ImportError:
    from support import SvnwtTestCase, snapshot


class TransferReliabilityTests(SvnwtTestCase):
    def run_merge(self, *args):
        return self.run_transfer("merge", *args)

    def run_transfer(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["-C", str(self.project_root), *args])
        self.assertTrue(out.getvalue(), err.getvalue())
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_interrupt_during_final_progress_preserves_completed_transfers(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"from Git\n")

        def interrupt_on_completion(text):
            if "done in " in text and text.rstrip().endswith(("Run merge", "Run create")):
                raise KeyboardInterrupt

        with patch("svnwt.process.write_progress", side_effect=interrupt_on_completion):
            code, merged, _ = self.run_merge("a", "svn")
            self.assertEqual((self.svn_path / "app.txt").read_bytes(), b"from Git\n")
            self.assertEqual(code, 130)
            code, created, _ = self.run_transfer("create", "b", "--from-svn")
            state = read_state(self.project)
            self.assertEqual(git(state.workspace("b"), "show", ":app.txt"), b"from Git\n")
            self.assertEqual(code, 130)

        for result in (merged, created):
            self.assertEqual(result["status"], "incomplete")
            self.assertTrue(result["interrupted"])
            self.assertEqual(result["files"], ["app.txt"])
            self.assertEqual(result["groups"][0]["status"], "applied")
        self.assertEqual(created["baseline"], state.baseline)
        self.assertEqual(created["workspace"], "b")
        self.assertTrue(created["from_svn"])

    def test_both_imports_retain_selected_files_on_preflight_rejection(self):
        wt = self.initialize()
        (self.seed / "app.txt").write_bytes(b"upstream\n")
        svn(self.seed, "commit", "app.txt", "-m", "advance source only")
        svn(self.svn_path, "update", "app.txt")
        for path in ("app.txt", "remove.txt", "libs/lib.txt"):
            (self.svn_path / path).write_bytes(b"local\n")
        state = self.project.state_file.read_bytes()
        refs = git(wt, "show-ref")
        before = snapshot(wt)
        for cmd in (("merge", "svn", "a"), ("create", "b", "--from-svn")):
            with self.subTest(cmd=cmd):
                code, result, _ = self.run_transfer(*cmd, "--path", "remove.txt", "--path", "app.txt")
                self.assertEqual(code, 1)
                self.assertEqual(result["status"], "rejected")
                self.assertIn("BASE differs", result["reason"])
                self.assertEqual(result["files"], ["app.txt", "remove.txt"])
                self.assertEqual(result["groups"], [])
                self.assertNotIn("baseline", result)
                self.assertFalse((wt.parent / "b").exists())
                self.assertEqual(self.project.state_file.read_bytes(), state)
                self.assertEqual(git(wt, "show-ref"), refs)
                self.assertEqual(snapshot(wt), before)
        code, result, _ = self.run_transfer("merge", "svn", "missing")
        self.assertEqual((code, result["files"]), (1, []))

    def test_lock_close_failure_preserves_preflight_and_completed_evidence(self):
        wt = self.initialize()
        (self.svn_path / "app.txt").write_bytes(b"local edit\n")
        original_open, original_close = locks.os.open, locks.os.close
        watched = set()

        def remember(path, *args, **kwargs):
            fd = original_open(path, *args, **kwargs)
            if str(path).endswith("wt-a.lock"):
                watched.add(fd)
            return fd

        def close(fd):
            original_close(fd)
            if fd in watched:
                watched.remove(fd)
                raise OSError("failed to close worktree lock")

        with patch("svnwt.locks.os.open", remember), patch("svnwt.locks.os.close", close):
            with patch("svnwt.git_apply.verify_svn_source", side_effect=OSError("cannot read BASE")):
                code, result, _ = self.run_merge("svn", "a")
            self.assertEqual((code, result["status"]), (1, "rejected"))
            self.assertEqual(result["files"], ["app.txt"])
            self.assertIn("cannot read BASE", result["reason"])
            self.assertIn("failed to close worktree lock", result["reason"])
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertEqual(result["groups"][0]["status"], "applied")
        self.assertIn("failed to close worktree lock", result["reason"])
        self.assertEqual(git(wt, "show", ":app.txt"), b"local edit\n")

    def test_target_rename_cannot_redirect_selected_edit(self):
        wt = self.initialize()
        git(wt, "mv", "app.txt", "renamed.txt")
        git(wt, "commit", "-m", "rename app")
        original = snapshot(wt)
        (self.svn_path / "app.txt").write_bytes(b"svn edit\n")
        code, result, _ = self.run_merge("svn", "a", "--path", "app.txt")
        self.assertEqual((wt / "renamed.txt").read_bytes(), original["renamed.txt"])
        self.assertEqual((code, result["status"]), (3, "conflicted"))
        self.assertEqual(result["conflicts"], [{"path": "app.txt", "type": "modify_delete"}])
        self.assertEqual(git(wt, "diff", "--cached", "--name-only", "--no-renames"), b"app.txt\n")
        git(wt, "reset", "--merge")
        self.assertEqual(snapshot(wt), original)

    def test_directory_rename_cannot_overwrite_ignored_file(self):
        wt = self.initialize()
        git(wt, "mv", "libs", "moved")
        git(wt, "commit", "-m", "move directory")
        ignore_add(self.project, ["moved/added.txt"])
        local = wt / "moved/added.txt"
        local.write_bytes(b"local ignored\n")
        original = snapshot(wt)
        (self.svn_path / "libs/added.txt").write_bytes(b"svn add\n")
        svn(self.svn_path / "libs", "add", "added.txt")
        for setting in (None, "true"):
            with self.subTest(directory_renames=setting):
                if setting:
                    git(wt, "config", "--local", "merge.directoryRenames", setting)
                code, result, _ = self.run_merge("svn", "a", "--path", "libs/added.txt")
                self.assertEqual(local.read_bytes(), b"local ignored\n")
                self.assertEqual((code, result["status"]), (0, "applied"))
                self.assertEqual(git(wt, "diff", "--cached", "--name-only"), b"libs/added.txt\n")
                git(wt, "reset", "--merge")
                self.assertEqual(snapshot(wt), original)

    def test_successful_native_noop_is_accepted_even_for_different_content(self):
        wt = self.initialize()
        before = snapshot(wt)
        (self.svn_path / "app.txt").write_bytes(b"different SVN edit\n")
        with patch("svnwt.git_apply.git_capture", return_value=CommandResult(0, b"", b"")):
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (0, "applied"))
        self.assertEqual(result["files"], ["app.txt"])
        self.assertFalse(git(wt, "diff", "--cached", "--name-only"))
        self.assertEqual(snapshot(wt), before)

    def test_unexpected_staged_path_prevents_success(self):
        wt = self.initialize()
        (self.svn_path / "app.txt").write_bytes(b"svn edit\n")

        def extra_write(cwd, *args, **kwargs):
            result = git_capture(cwd, *args, **kwargs)
            (wt / "extra.txt").write_bytes(b"unexpected\n")
            git(wt, "add", "extra.txt")
            return result

        with patch("svnwt.git_apply.git_capture", side_effect=extra_write):
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("extra.txt", result["reason"])
        self.assertEqual(result["groups"][0]["status"], "incomplete")

    def test_transfer_commit_cleanup_failure_preserves_group(self):
        wt = self.initialize()
        before = snapshot(wt)
        (self.svn_path / "app.txt").write_bytes(b"new blob\n")

        class CleanupError(tempfile.TemporaryDirectory):
            def __exit__(self, *args):
                super().__exit__(*args)
                raise OSError("index cleanup failed")

        with patch("svnwt.git_apply.tempfile.TemporaryDirectory", CleanupError):
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertEqual(result["files"], ["app.txt"])
        self.assertEqual(result["groups"][0]["status"], "incomplete")
        self.assertIn("index cleanup failed", result["reason"])
        self.assertEqual(snapshot(wt), before)

    def test_create_from_svn_preserves_failures_and_interrupts(self):
        self.initialize()
        (self.svn_path / "app.txt").write_bytes(b"svn edit\n")
        for name, exc, expected in (("failed", OSError("query failed"), 1), ("stopped", KeyboardInterrupt(), 130)):
            with self.subTest(name=name), patch("svnwt.git_apply.unmerged_paths", side_effect=exc):
                code, result, _ = self.run_transfer("create", name, "--from-svn")
                self.assertEqual((code, result["status"]), (expected, "incomplete"))
                self.assertEqual(result.get("interrupted", False), expected == 130)
                self.assertEqual(result["workspace"], name)
                self.assertEqual(result["baseline"], read_state(self.project).baseline)
                self.assertEqual(result["files"], ["app.txt"])
                self.assertEqual(result["groups"][0]["status"], "incomplete")
                self.assertEqual(git(read_state(self.project).workspace(name), "show", ":app.txt"), b"svn edit\n")

    def test_create_from_svn_unlock_failure_preserves_applied_group(self):
        self.initialize()
        (self.svn_path / "app.txt").write_bytes(b"svn edit\n")
        original_lock = locks.workspace_lock

        @contextmanager
        def fail_on_release(project, name):
            with original_lock(project, name):
                yield
            raise OSError("unlock failed")

        with patch("svnwt.exchange.workspace_lock", fail_on_release):
            code, result, _ = self.run_transfer("create", "created", "--from-svn")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertEqual(result["groups"][0]["status"], "applied")
        self.assertIn("unlock failed", result["reason"])
        self.assertEqual(git(read_state(self.project).workspace("created"), "show", ":app.txt"), b"svn edit\n")

    def test_reverse_identity_check_is_scoped_and_blocks_mismatched_external(self):
        wt = self.initialize()
        other = (self.root / "external").as_uri() + "/branch"
        svn(self.root, "copy", self.external_url, other, "-m", "create branch")
        svn(self.svn_path / "libs", "switch", other)
        (self.svn_path / "libs/lib.txt").write_bytes(b"branch edit\n")
        (self.svn_path / "app.txt").write_bytes(b"main edit\n")
        code, main_only, _ = self.run_merge("svn", "a", "--dry-run", "--path", "app.txt")
        self.assertEqual((code, main_only["status"]), (0, "planned"))
        self.assertNotIn("warnings", main_only)
        before_wt = snapshot(wt)
        for flags in (("--dry-run",), ()):
            code, payload, _ = self.run_merge("svn", "a", "--path", "libs", *flags)
            self.assertEqual((code, payload["status"]), (1, "rejected"))
            self.assertIn("URL differs", payload["reason"])
            self.assertIn("'libs'", payload["reason"])
            self.assertNotIn(other, payload["reason"])
        self.assertEqual(snapshot(wt), before_wt)

    def test_reverse_unverifiable_source_rejected_and_git_interrupt(self):
        wt = self.initialize()
        (self.svn_path / "app.txt").write_bytes(b"changed\n")
        before = snapshot(wt)
        with patch("svnwt.svn.wc_root_info", side_effect=OSError("cannot inspect")):
            code, result, _ = self.run_merge("svn", "a", "--dry-run")
        self.assertEqual((code, result["status"]), (1, "rejected"))
        self.assertIn("Cannot verify", result["reason"])

        def interrupt(cwd, *args, **kwargs):
            if "cherry-pick" in args:
                raise KeyboardInterrupt
            return git_capture(cwd, *args, **kwargs)

        with patch("svnwt.git_apply.git_capture", side_effect=interrupt):
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (130, "incomplete"))
        self.assertTrue(result["interrupted"])
        self.assertEqual(result["groups"][0]["status"], "incomplete")
        self.assertEqual(snapshot(wt), before)

    def test_svn_scope_preserves_spelling_and_directory_boundaries(self):
        wt = self.initialize()
        for folder in ("Src", "SrcExtra"):
            (self.svn_path / folder).mkdir()
            (self.svn_path / folder / "Login.py").write_bytes(b"login\n")
            svn(self.svn_path, "add", folder)
        with patch("svnwt.svn.is_case_insensitive", return_value=False):
            self.assertEqual(extract(self.project, "svn", paths=["src"]), b"")
        with patch("svnwt.svn.is_case_insensitive", return_value=True):
            raw = extract(self.project, "svn", paths=["src"])
            self.assertIn(b"Src/Login.py", raw)
            self.assertNotIn(b"SrcExtra", raw)
            result = merge(self.project, "svn", "a", paths=["src"])
        self.assertEqual(result["files"], ["Src/Login.py"])
        self.assertEqual((wt / "Src/Login.py").read_bytes(), b"login\n")
        self.assertFalse((wt / "SrcExtra").exists())

    def test_git_scope_uses_one_case_policy_for_guards_diff_and_merge(self):
        wt = self.initialize()
        for folder in ("Src", "SrcExtra"):
            (wt / folder).mkdir()
            (wt / folder / "Login.py").write_bytes(b"login\n")
        git(wt, "add", "Src", "SrcExtra")
        with patch("svnwt.delta.is_case_insensitive", return_value=False):
            self.assertEqual(extract(self.project, "a", paths=["src"]), b"")
        with patch("svnwt.delta.is_case_insensitive", return_value=True):
            raw = extract(self.project, "a", paths=["src"])
            self.assertIn(b"Src/Login.py", raw)
            self.assertNotIn(b"SrcExtra", raw)
            git(wt, "update-index", "--assume-unchanged", "Src/Login.py")
            code, payload, _ = self.run_merge("a", "svn", "--path", "src")
            self.assertEqual((code, payload["status"]), (1, "rejected"))
            self.assertIn("assume-unchanged", payload["reason"])
            git(wt, "update-index", "--no-assume-unchanged", "Src/Login.py")
            code, payload, _ = self.run_merge("a", "svn", "--path", "src/login.py")
        self.assertEqual((code, payload["files"]), (0, ["Src/Login.py"]))
        self.assertEqual((self.svn_path / "Src/Login.py").read_bytes(), b"login\n")
        self.assertFalse((self.svn_path / "SrcExtra").exists())

    def test_last_property_removal_and_ancestor_property_conflict_block_writes(self):
        (self.seed / "dir").mkdir()
        (self.seed / "dir/a.txt").write_bytes(b"old\n")
        svn(self.seed, "add", "dir")
        svn(self.seed, "propset", "sample", "precious", "remove.txt")
        svn(self.seed, "commit", "-m", "property and directory")
        wt = self.initialize()
        (wt / "remove.txt").unlink()
        (wt / "dir/a.txt").write_bytes(b"edit\n")
        svn(self.svn_path, "propdel", "sample", "remove.txt")
        svn(self.seed, "propset", "sample", "theirs", "dir")
        svn(self.seed, "commit", "-m", "change directory property")
        svn(self.svn_path, "propset", "sample", "mine", "dir")
        svn(self.svn_path, "update", "--accept", "postpone", "dir")
        self.assertIn(b'props="conflicted"', svn(self.svn_path, "status", "--xml", "dir"))
        before = snapshot(self.svn_path)
        for path in ("dir/a.txt", "remove.txt"):
            for flags in ((), ("--dry-run",)):
                with self.subTest(path=path, flags=flags), patch("svnwt.svn_merge._build_delta_repo") as build_repo:
                    code, result, _ = self.run_merge("a", "svn", "--path", path, *flags)
                    build_repo.assert_not_called()
                    self.assertEqual((code, result["status"]), (1, "rejected"))
                    self.assertIn("propert", result["reason"])
        self.assertEqual(snapshot(self.svn_path), before)

    def test_unexpected_svn_deletion_and_unconfirmed_modification_mark_incomplete(self):
        (self.seed / "last").mkdir()
        for name in ("a", "b"):
            (self.seed / "last" / name).write_bytes(b"file\n")
        svn(self.seed, "add", "last")
        svn(self.seed, "commit", "-m", "two siblings")
        wt = self.initialize()
        (wt / "last/a").unlink()
        (wt / "libs/lib.txt").write_bytes(b"ext edit\n")

        def remove_sibling(cwd, *args, **kwargs):
            result = svn_capture(cwd, *args, **kwargs)
            if args and args[0] == "merge" and cwd.resolve() == self.svn_path.resolve():
                svn(self.svn_path, "delete", "last/b")
            return result

        with patch("svnwt.svn_merge.svn_capture", side_effect=remove_sibling):
            code, result, _ = self.run_merge("a", "svn")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("Unexpected SVN deletion", result["groups"][0]["reason"])
        self.assertIn("last/b", result["reason"])
        self.assertEqual([g["status"] for g in result["groups"]], ["incomplete", "not_run"])
        self.assertEqual((self.svn_path / "libs/lib.txt").read_bytes(), b"lib v1\n")

    def test_preview_failure_keeps_completed_and_unrun_groups(self):
        wt = self.initialize()
        for path in ("app.txt", "fixed/lib.txt", "libs/lib.txt"):
            (wt / path).write_bytes(b"from git\n")
        responses = [
            CommandResult(0, b"U    app.txt\n", b""),
            CommandResult(1, b"Skipped 'lib.txt'\n", b"svn: failed\n"),
        ]
        real_capture = svn_capture

        def fake_capture(cwd, *args, **kwargs):
            if args and args[0] == "merge":
                return responses.pop(0)
            return real_capture(cwd, *args, **kwargs)

        with patch("svnwt.svn_merge.svn_capture", side_effect=fake_capture):
            code, result, _ = self.run_merge("a", "svn", "--dry-run")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertEqual([g["status"] for g in result["groups"]], ["applied", "incomplete", "not_run"])
        self.assertIn("svn: failed", result["reason"])

    def test_preexisting_unrelated_conflict_is_not_attributed_to_current_merge(self):
        wt = self.initialize()
        # Create a real pre-existing conflict on remove.txt via an unrelated merge/update.
        (self.seed / "remove.txt").write_bytes(b"remote conflict\n")
        svn(self.seed, "commit", "-m", "remote edit remove")
        (self.svn_path / "remove.txt").write_bytes(b"local conflict\n")
        svn(self.svn_path, "update", "--accept=postpone", "remove.txt")
        self.assertIn(b'item="conflicted"', svn(self.svn_path, "status", "--xml", "remove.txt"))

        # Merging an unrelated file `app.txt` succeeds and MUST NOT misattribute remove.txt's old conflict!
        (wt / "app.txt").write_bytes(b"first\nclean-app\nthird\n")
        code, result, _ = self.run_merge("a", "svn", "--path", "app.txt")
        self.assertEqual((code, result["status"]), (0, "applied"))
        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.svn_path / "app.txt").read_bytes(), b"first\nclean-app\nthird\n")

    def test_nested_external_selection_and_reverse_delivery(self):
        external = self.root / "external-seed"
        nested_url = (self.root / "external").as_uri() + "/nested"
        svn(self.root, "copy", self.external_url, nested_url, "-m", "create nested source")
        svn(external, "update")
        svn(external, "propset", "svn:externals", f"{nested_url} Nested\n", ".")
        svn(external, "commit", "-m", "nested definition")
        wt = self.initialize()
        nested = "libs/Nested/lib.txt"
        (self.svn_path / nested).write_bytes(b"nested edit\n")
        (self.svn_path / "libs/lib.txt").write_bytes(b"parent edit\n")
        with patch("svnwt.svn.is_case_insensitive", return_value=True):
            result = merge(self.project, "svn", "a", paths=["LIBS/nested"])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["files"], [nested])
        self.assertNotIn("warnings", result)
        self.assertEqual((wt / nested).read_bytes(), b"nested edit\n")
        self.assertEqual((wt / "libs/lib.txt").read_bytes(), b"lib v1\n")
        svn(self.svn_path / "libs/Nested", "revert", "lib.txt")
        back = merge(self.project, "a", "svn")
        self.assertEqual(back["status"], "applied")
        self.assertEqual([g["path"] for g in back["groups"]], ["libs/Nested"])
        self.assertEqual((self.svn_path / "libs/lib.txt").read_bytes(), b"parent edit\n")
        self.assertEqual((self.svn_path / nested).read_bytes(), b"nested edit\n")

    def test_partial_svn_evidence_never_implies_success(self):
        wt = self.initialize()
        (wt / "app.txt").write_bytes(b"change\n")
        for evidence in (
            b"  Text conflicts: 1\n",
            b"U    app.txt\n  Property conflicts: 1\n",
            b"U    app.txt\n  Tree conflicts: 1\n",
            b"Skipped 'app.txt'\n",
            b"  Skipped paths: 2\n",
            b"",
        ):
            def fake_capture(cwd, *args, _evidence=evidence, **kwargs):
                if args and args[0] == "merge":
                    return CommandResult(0, _evidence, b"")
                return svn_capture(cwd, *args, **kwargs)

            with self.subTest(evidence=evidence), patch("svnwt.svn_merge.svn_capture", side_effect=fake_capture):
                code, result, err = self.run_merge("a", "svn", "--dry-run")
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(code, 1)
                self.assertTrue(result["groups"][0]["reason"])
                self.assertNotIn("0 conflicts", err)

    def test_interrupt_preserves_completed_current_and_pending_groups(self):
        wt = self.initialize()
        for path in ("app.txt", "fixed/lib.txt", "libs/lib.txt"):
            (wt / path).write_bytes(b"changed\n")

        def interrupt(cwd, *args, **kwargs):
            if cwd.name == "fixed" and args and args[0] == "merge":
                raise KeyboardInterrupt
            return svn_capture(cwd, *args, **kwargs)

        with patch("svnwt.svn_merge.svn_capture", side_effect=interrupt):
            code, result, _ = self.run_merge("a", "svn")
        self.assertEqual((code, result["status"]), (130, "incomplete"))
        self.assertEqual([(g["path"], g["status"]) for g in result["groups"]],
                         [(".", "applied"), ("fixed", "incomplete"), ("libs", "not_run")])
        self.assertEqual((self.svn_path / "app.txt").read_bytes(), b"changed\n")
        self.assertEqual((self.svn_path / "libs/lib.txt").read_bytes(), b"lib v1\n")

    def test_dirty_target_rejected_upfront_and_conflict_with_execution_error(self):
        wt = self.initialize()
        (self.svn_path / "app.txt").write_bytes(b"svn\n")
        (wt / "remove.txt").write_bytes(b"unrelated\n")
        before = snapshot(wt)
        with patch("svnwt.git_apply.git_capture") as run:
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (1, "rejected"))
        self.assertIn("uncommitted or untracked changes", result["reason"])
        run.assert_not_called()
        self.assertEqual(snapshot(wt), before)

        git(wt, "checkout", "--", "remove.txt")
        (wt / "app.txt").write_bytes(b"git\n")
        git(wt, "add", "app.txt")
        git(wt, "commit", "-m", "conflicting commit in a")

        def mixed(cwd, *args, **kwargs):
            result = git_capture(cwd, *args, **kwargs)
            if "cherry-pick" in args:
                return CommandResult(1, b"error: write failed\n", result.stderr + b"\nconflict details\n")
            return result

        with patch("svnwt.git_apply.git_capture", side_effect=mixed):
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("write failed", result["reason"])
        self.assertIn("conflict details", result["reason"])
        self.assertEqual(result["conflicts"], [{"path": "app.txt", "type": "content"}])
        self.assertIn(b"app.txt", git(wt, "ls-files", "-u"))

    def test_native_index_lock_reports_incomplete_without_modifying_worktree(self):
        wt = self.initialize()
        (self.svn_path / "app.txt").write_bytes(b"from svn\n")
        index = git_path(wt, "index")
        original = index.read_bytes()
        lock = index.with_name("index.lock")
        with lock.open("xb"):
            code, result, _ = self.run_merge("svn", "a")
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIn("index.lock", result["reason"])
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual((wt / "app.txt").read_bytes(), b"first\nsecond\nthird\n")
