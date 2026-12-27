from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import sys
import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch

from svnwt import __version__
from svnwt.files import find_path_conflict
from svnwt.process import Error, git, run, run_capture
from svnwt.maintenance import _hide_dir_on_windows
from svnwt.cli import main, parser


class ProcessOutputTests(unittest.TestCase):
    def test_progress_preserves_all_native_lines_exactly_once(self):
        lines = ["A    source/one.txt", "A    source/two.txt", "Checked out revision 10."]
        script = "\n".join(f"print({line!r}, flush=True)" for line in lines)
        output = io.StringIO()
        with redirect_stderr(output):
            run([sys.executable, "-c", script], progress=True)
        self.assertEqual(output.getvalue().splitlines(), lines)

    def test_progress_preserves_error_diagnostics(self):
        script = "import sys; print('A    source/one.txt', flush=True); print('svn: test error', file=sys.stderr, flush=True); sys.exit(3)"
        output = io.StringIO()
        with redirect_stderr(output), self.assertRaisesRegex(Error, "svn: test error"):
            run([sys.executable, "-c", script], progress=True)
        self.assertEqual(output.getvalue().splitlines(), ["A    source/one.txt", "svn: test error"])

    def test_progress_does_not_repeat_single_line(self):
        output = io.StringIO()
        with redirect_stderr(output):
            run([sys.executable, "-c", "print('Checked out revision 10.')"], progress=True)
        self.assertEqual(output.getvalue().splitlines(), ["Checked out revision 10."])

    def test_carriage_return_progress_is_forwarded_before_process_finishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            flag = Path(temporary) / "progress-seen"
            class Output(io.StringIO):
                def write(self, text):
                    if "working" in text:
                        flag.touch()
                    return super().write(text)
            script = f"""import pathlib, sys, time
flag = pathlib.Path({str(flag)!r})
sys.stdout.write('working\\r')
sys.stdout.flush()
deadline = time.monotonic() + 2
while not flag.exists() and time.monotonic() < deadline:
    time.sleep(0.005)
sys.exit(0 if flag.exists() else 3)
"""
            output = Output()
            with redirect_stderr(output):
                run([sys.executable, "-c", script], progress=True)
            self.assertEqual(output.getvalue(), "working\r")

    def test_cli_does_not_replay_already_streamed_error_output(self):
        output = io.StringIO()
        def execute(args):
            return run([sys.executable, "-c", "import sys; print('native diagnostic', flush=True); sys.exit(3)"], progress=True)
        with patch("svnwt.cli.execute", side_effect=execute), redirect_stderr(output):
            self.assertEqual(main(["init"]), 1)
        self.assertEqual(output.getvalue().count("native diagnostic"), 1)

    def test_native_crlf_is_not_translated_into_duplicate_carriage_returns(self):
        buffer = io.BytesIO()
        output = io.TextIOWrapper(buffer, encoding="utf-8", newline="\r\n")
        try:
            with redirect_stderr(output):
                run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'one\\r\\ntwo\\r\\n')"], progress=True)
            output.flush()
            self.assertEqual(buffer.getvalue(), b"one\r\ntwo\r\n")
        finally:
            output.detach()

    def test_internal_commits_isolate_explicit_author_and_committer_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            git(repo, "init")
            for role in ("author", "committer"):
                git(repo, "config", role + ".name", role.title())
                git(repo, "config", role + ".email", role + "@example.test")
            identity = ("log", "-1", "--format=%an <%ae> %cn <%ce>")
            git(repo, "commit", "--allow-empty", "-m", "snapshot")
            self.assertEqual(git(repo, *identity).strip(), b"svnwt <svnwt@localhost> svnwt <svnwt@localhost>")
            git(repo, "config", "commit.gpgSign", "false")
            git(repo, "config", "core.hooksPath", str(repo / "no-hooks"))
            git(repo, "commit", "--allow-empty", "-m", "developer", developer=True)
            self.assertEqual(git(repo, *identity).strip(), b"Author <author@example.test> Committer <committer@example.test>")

    def test_git_error_reports_subcommand_not_config_flag(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(Error) as ctx:
                git(Path(temporary), "rev-parse", "--verify", "nonexistent")
            self.assertIn("git rev-parse failed:", str(ctx.exception))
            self.assertNotIn("git -c failed", str(ctx.exception))

    def test_cli_version_and_help_describe_all_commands(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            parser().parse_args(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"svnwt {__version__}")

        help_text = parser().format_help()
        for command in ("init", "sync", "status", "doctor", "create", "update", "remove", "ignore", "diff", "merge"):
            self.assertIn(command, help_text)
        self.assertIn("Attach an existing native SVN working copy", help_text)
        self.assertRegex(help_text, r"-C(?: DIR)?, --project DIR")
        self.assertNotIn("--config", help_text)
        self.assertNotIn("svnwt.json", help_text)
        self.assertIn("Transfer text-only changes", help_text)
        init_help = io.StringIO()
        with redirect_stdout(init_help), self.assertRaises(SystemExit) as ctx:
            parser().parse_args(["init", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("SVN_PATH", init_help.getvalue())
        self.assertIn("--worktrees", init_help.getvalue())
        update_help = io.StringIO()
        with redirect_stdout(update_help), self.assertRaises(SystemExit) as ctx:
            parser().parse_args(["update", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--sync", update_help.getvalue())
        self.assertIn("--continue", update_help.getvalue())
        self.assertIn("--abort", update_help.getvalue())
        remove_help = io.StringIO()
        with redirect_stdout(remove_help), self.assertRaises(SystemExit) as ctx:
            parser().parse_args(["remove", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertNotIn("--clean-ignored", remove_help.getvalue())

        for argv in (["create"], ["update"], ["update", "--sync"], ["remove"], ["merge"], ["merge", "a"]):
            err = io.StringIO()
            with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                parser().parse_args(argv)
            self.assertNotEqual(ctx.exception.code, 0)

    def test_hide_dir_warns_to_stderr_on_failure_without_raising(self):
        if os.name != "nt":
            return
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "does-not-exist"
            err = io.StringIO()
            with redirect_stderr(err):
                _hide_dir_on_windows(missing)
            self.assertIn("warning:", err.getvalue())
            self.assertIn("could not read attributes", err.getvalue())

    def test_git_no_optional_locks_flags_env_and_error_label(self):
        with patch("svnwt.process.run", return_value=b"") as mock_run:
            git(Path("."), "status", "--short", no_optional_locks=True)
        args = mock_run.call_args.args[0]
        self.assertEqual(args[:2], ["git", "--no-optional-locks"])
        self.assertEqual(mock_run.call_args.kwargs["label"], "git status")
        self.assertEqual(mock_run.call_args.kwargs["extra_env"], {"GIT_OPTIONAL_LOCKS": "0"})
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(Error) as ctx:
                git(Path(temporary), "rev-parse", "--verify", "nonexistent", no_optional_locks=True)
            self.assertIn("git rev-parse failed:", str(ctx.exception))
            self.assertNotIn("--no-optional-locks", str(ctx.exception))

    def test_find_path_conflict_exact_ancestor_descendant_and_case_folding(self):
        self.assertIsNone(find_path_conflict(["a/bc.txt", "other.txt"], ["a/b", "x/y.txt"]))
        self.assertEqual(find_path_conflict(["a/b.txt"], ["a/b.txt"]), "a/b.txt")
        self.assertEqual(find_path_conflict(["a/b/c.txt"], ["a/b/"]), "a/b/c.txt")
        self.assertEqual(find_path_conflict(["a/b"], ["a/b/c.txt"]), "a/b")
        self.assertIsNone(find_path_conflict(["app.txt"], ["APP.TXT"], ignore_case=False))
        self.assertEqual(find_path_conflict(["app.txt"], ["APP.TXT"], ignore_case=True), "app.txt")
        self.assertEqual(find_path_conflict(["dir/file.txt"], ["DIR/"], ignore_case=True), "dir/file.txt")
        self.assertEqual(find_path_conflict(["DIR"], ["dir/nested/file.txt"], ignore_case=True), "DIR")

    def test_transfer_discovery_failures_are_preflight_rejections(self):
        for args in (["merge", "a", "svn", "--force", "--dry-run"], ["create", "b", "--from-svn"]):
            out = io.StringIO()
            with self.subTest(args=args), tempfile.TemporaryDirectory() as root, \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["-C", root, *args]), 1)
                result = json.loads(out.getvalue())
                self.assertEqual(result["status"], "rejected")
                self.assertEqual((result["files"], result["groups"]), ([], []))
                if args[0] == "merge":
                    self.assertTrue(result["force"] and result["dry_run"])
                else:
                    self.assertEqual(result["workspace"], "b")
                    self.assertTrue(result["from_svn"])
                    self.assertNotIn("baseline", result)

    def test_failed_json_write_preserves_interrupt_exit_code(self):
        out = io.StringIO()
        out.close()
        with patch("svnwt.cli.execute", return_value={"status": "incomplete", "interrupted": True}), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["merge", "a", "svn"]), 130)

    def test_cli_json_stdout_and_error_stderr_survive_strict_cp936(self):
        emoji_name = "file-\U0001f600.txt"
        out_buf = io.BytesIO()
        out_wrap = io.TextIOWrapper(out_buf, encoding="cp936", errors="strict")
        try:
            with patch("svnwt.cli.execute", return_value={"files": [emoji_name], "dry_run": False}), \
                    redirect_stdout(out_wrap):
                self.assertEqual(main(["status"]), 0)
            out_wrap.flush()
            raw_out = out_buf.getvalue()
            self.assertTrue(raw_out.isascii())
            self.assertEqual(json.loads(raw_out.decode("ascii"))["files"], [emoji_name])
        finally:
            out_wrap.detach()

        err_buf = io.BytesIO()
        err_wrap = io.TextIOWrapper(err_buf, encoding="cp936", errors="strict")
        try:
            with patch("svnwt.cli.execute", side_effect=Error(f"conflict at {emoji_name}")), \
                    redirect_stderr(err_wrap):
                self.assertEqual(main(["status"]), 1)
            err_wrap.flush()
            decoded = err_buf.getvalue().decode("cp936")
            self.assertIn("svnwt: conflict at file-", decoded)
        finally:
            err_wrap.detach()

    def test_run_capture_progress_forwards_safely_and_cli_merge_does_not_replay_errors(self):
        # run_capture(progress=True) captures complete separated stdout/stderr and forwards each once.
        script = (
            "import sys; sys.stdout.write('step-out\\n'); sys.stdout.flush(); "
            "sys.stderr.write('native err line\\n'); sys.stderr.flush(); sys.exit(1)"
        )
        output = io.StringIO()
        with redirect_stderr(output):
            res = run_capture([sys.executable, "-c", script], progress=True)
        self.assertEqual(res.returncode, 1)
        self.assertIn(b"step-out", res.stdout)
        self.assertIn(b"native err line", res.stderr)
        self.assertEqual(output.getvalue().count("step-out"), 1)
        self.assertEqual(output.getvalue().count("native err line"), 1)

        # A failing display stderr stream (BrokenPipeError/OSError) must never corrupt captured results or crash.
        class BrokenStderr:
            encoding = "utf-8"
            errors = "strict"

            def flush(self):
                raise BrokenPipeError("broken display pipe")

            def write(self, text):
                raise BrokenPipeError("broken display pipe")

        with redirect_stderr(BrokenStderr()):
            res_broken = run_capture([sys.executable, "-c", script], progress=True)
        self.assertEqual(res_broken.returncode, 1)
        self.assertIn(b"step-out", res_broken.stdout)
        self.assertIn(b"native err line", res_broken.stderr)

        # run(progress=True) also drains the child pipe cleanly even if display stderr raises BrokenPipeError.
        with redirect_stderr(BrokenStderr()):
            tail = run([sys.executable, "-c", "print('still drained')"], progress=True)
        self.assertIn(b"still drained", tail)

        # P2-1 regression: closed StringIO or None as sys.stderr must not crash run_capture(progress=True).
        closed_err = io.StringIO()
        closed_err.close()
        for bad_stream in (closed_err, None):
            with self.subTest(bad_stream=bad_stream), redirect_stderr(bad_stream):
                res_bad = run_capture([sys.executable, "-c", script], progress=True)
            self.assertEqual(res_bad.returncode, 1)
            self.assertIn(b"step-out", res_bad.stdout)
            self.assertIn(b"native err line", res_bad.stderr)

        # CLI merge must NOT replay native stderr text twice for rejected, incomplete, or dry-run rejected.
        for status, dry_run in (("rejected", False), ("incomplete", False), ("rejected", True)):
            with self.subTest(status=status, dry_run=dry_run):
                err_stream = io.StringIO()
                out_stream = io.StringIO()

                def fake_exec(args, _status=status, _dry_run=dry_run):
                    sys.stderr.write("error: app.txt: does not match index\n")
                    return {
                        "source": "svn", "target": "a", "dry_run": _dry_run, "force": False,
                        "status": _status,
                        "files": ["app.txt"], "conflicts": [], "forced": [],
                        "reason": "error: app.txt: does not match index",
                        "groups": [],
                    }

                argv = ["merge", "svn", "a", "--dry-run"] if dry_run else ["merge", "svn", "a"]
                with patch("svnwt.cli.execute", side_effect=fake_exec), \
                        redirect_stdout(out_stream), redirect_stderr(err_stream):
                    self.assertEqual(main(argv), 1)
                self.assertEqual(err_stream.getvalue().count("does not match index"), 1)
                self.assertEqual(json.loads(out_stream.getvalue())["status"], status)

    def test_run_capture_progress_handles_early_exit_stdin_close_without_losing_returncode(self):
        # Child exits immediately with stderr before reading large stdin payload (triggers BrokenPipe/EINVAL on Windows).
        script = "import sys; sys.stderr.write('early-fail\\n'); sys.stderr.flush(); sys.exit(7)"
        payload = b"x" * 65536
        err = io.StringIO()
        with redirect_stderr(err):
            res = run_capture([sys.executable, "-c", script], data=payload, progress=True)
        self.assertEqual(res.returncode, 7)
        self.assertIn(b"early-fail", res.stderr)


if __name__ == "__main__":
    unittest.main()
