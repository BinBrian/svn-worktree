from contextlib import redirect_stderr, redirect_stdout
import io
import os
import sys
import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch

from svnwt import __version__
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
        self.assertIn("Initialize baseline repo", help_text)
        self.assertIn("Transfer text-only changes", help_text)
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


if __name__ == "__main__":
    unittest.main()
