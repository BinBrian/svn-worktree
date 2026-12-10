import os
import subprocess
import sys
import locale
import codecs


class Error(Exception):
    def __init__(self, message, *, summary=None):
        super().__init__(message)
        self.summary = summary


def write_progress(text):
    stream = sys.stderr
    stream.flush()
    if hasattr(stream, "buffer"):
        stream.buffer.write(text.encode(stream.encoding or locale.getencoding(), errors=stream.errors or "replace"))
        stream.buffer.flush()
    else:
        stream.write(text)
        stream.flush()


def run(args, cwd=None, data=None, ok=(0,), progress=False):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("GIT_"):
            del env[key]
    env.pop("SVN_ASP_DOT_NET_HACK", None)
    env.update(GIT_TERMINAL_PROMPT="0")
    command = [str(arg) for arg in args]
    try:
        if progress:
            if data is not None:
                raise Error("Streaming commands cannot accept input data")
            with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env) as child:
                tail = bytearray()
                decoder = codecs.getincrementaldecoder(locale.getencoding())("replace")
                try:
                    while chunk := child.stdout.read1(8192):
                        tail.extend(chunk)
                        del tail[:-65536]
                        write_progress(decoder.decode(chunk))
                    write_progress(decoder.decode(b"", final=True))
                    child.wait()
                except BaseException:
                    child.terminate()
                    child.wait()
                    raise
                if child.returncode not in ok:
                    raise Error(
                        f"{args[0]} failed: {tail.decode(locale.getencoding(), 'replace').strip()}",
                        summary=f"{args[0]} failed with exit code {child.returncode}; see command output above",
                    )
                return bytes(tail)
        result = subprocess.run(
            command, cwd=cwd, input=data,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
    except OSError as exc:
        raise Error(str(exc)) from exc
    if result.returncode not in ok:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise Error(f"{args[0]} {args[1]} failed: {detail}")
    return result.stdout


def git(cwd, *args, data=None, ok=(0,), progress=False):
    return run([
        "git", "-c", "core.autocrlf=false", "-c", "core.quotePath=false",
        "-c", "core.hooksPath=", "-c", "commit.gpgSign=false",
        "-c", "user.name=svnwt", "-c", "user.email=svnwt@localhost",
        *args,
    ], cwd, data, ok, progress=progress)


def svn(cwd, *args, progress=False):
    check_svn_paths([str(cwd), *(str(arg) for arg in args)])
    config = os.environ.get("SVNWT_SVN_CONFIG_DIR")
    prefix = ["svn", "--non-interactive"]
    if config:
        prefix += ["--config-dir", config]
    return run([*prefix, *args], cwd, progress=progress)


def check_svn_paths(paths):
    if os.name == "nt" and any(not str(path).isascii() for path in paths):
        raise Error("Windows MVP requires ASCII SVN paths/arguments; non-ASCII names remain supported inside Git worktrees")
