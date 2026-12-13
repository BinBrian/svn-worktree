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
from svnwt.process import Error, git, run
from svnwt.project import _hide_dir_on_windows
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
        for command in ("init", "sync", "status", "doctor", "create", "update", "remove", "diff", "merge"):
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


if __name__ == "__main__":
    unittest.main()
