import os
import subprocess
import sys
import locale
import codecs


class Error(Exception):
    def __init__(self, message, *, summary=None):
        super().__init__(message)
        self.summary = summary


def _system_encoding():
    if hasattr(locale, "getencoding"):
        return locale.getencoding()
    if os.name == "nt":
        try:
            import ctypes
            codepage = ctypes.windll.kernel32.GetACP()
            if codepage:
                return f"cp{codepage}"
        except Exception:
            pass
    elif hasattr(locale, "nl_langinfo") and hasattr(locale, "CODESET"):
        try:
            encoding = locale.nl_langinfo(locale.CODESET)
            if encoding:
                return encoding
        except (OSError, ValueError):
            pass
    return locale.getpreferredencoding(False)


def write_progress(text):
    stream = sys.stderr
    stream.flush()
    if hasattr(stream, "buffer"):
        encoding = stream.encoding or _system_encoding()
        errors = "replace" if stream.errors in {None, "strict"} else stream.errors
        stream.buffer.write(text.encode(encoding, errors=errors))
        stream.buffer.flush()
    else:
        stream.write(text)
        stream.flush()


def _decode_output(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(_system_encoding(), "replace")


def run(args, cwd=None, data=None, ok=(0,), progress=False, label=None, extra_env=None):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("GIT_"):
            del env[key]
    env.pop("SVN_ASP_DOT_NET_HACK", None)
    env.update(GIT_TERMINAL_PROMPT="0")
    if extra_env:
        env.update(extra_env)
    command = [str(arg) for arg in args]
    name = label or " ".join(command[:2])
    try:
        if progress:
            if data is not None:
                raise Error("Streaming commands cannot accept input data")
            with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env) as child:
                tail = bytearray()
                decoder = codecs.getincrementaldecoder(_system_encoding())("replace")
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
                        f"{name} failed: {_decode_output(bytes(tail)).strip()}",
                        summary=f"{name} failed with exit code {child.returncode}; see command output above",
                    )
                return bytes(tail)
        result = subprocess.run(
            command, cwd=cwd, input=data,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
    except OSError as exc:
        raise Error(str(exc)) from exc
    if result.returncode not in ok:
        detail = _decode_output(result.stderr or result.stdout).strip()
        raise Error(f"{name} failed: {detail}" if detail else f"{name} failed with exit code {result.returncode}")
    return result.stdout


def git(cwd, *args, data=None, ok=(0,), progress=False, no_optional_locks=False):
    label = f"git {args[0]}" if args else "git"
    prefix = ["git", "--no-optional-locks"] if no_optional_locks else ["git"]
    extra_env = {"GIT_OPTIONAL_LOCKS": "0"} if no_optional_locks else None
    return run([
        *prefix, "-c", "core.autocrlf=false", "-c", "core.quotePath=false",
        "-c", "core.hooksPath=", "-c", "core.longpaths=true",
        "-c", "commit.gpgSign=false", "-c", "color.ui=false",
        "-c", "color.diff=false", "-c", "color.status=false",
        "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
        "-c", "merge.ff=true",
        "-c", "user.name=svnwt", "-c", "user.email=svnwt@localhost",
        *args,
    ], cwd, data, ok, progress=progress, label=label, extra_env=extra_env)


def svn(cwd, *args, progress=False):
    check_svn_paths([str(cwd), *(str(arg) for arg in args)])
    config = os.environ.get("SVNWT_SVN_CONFIG_DIR")
    prefix = ["svn", "--non-interactive"]
    if config:
        prefix += ["--config-dir", config]
    label = f"svn {args[0]}" if args else "svn"
    return run([*prefix, *args], cwd, progress=progress, label=label)


def check_svn_paths(paths):
    if os.name == "nt" and any(not str(path).isascii() for path in paths):
        raise Error("Windows MVP requires ASCII SVN paths/arguments; non-ASCII names remain supported inside Git worktrees")
