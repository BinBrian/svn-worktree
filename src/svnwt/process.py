from contextlib import contextmanager
import time
from dataclasses import dataclass
import os
import shutil
import subprocess
import sys
import locale
import codecs


@dataclass
class CommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes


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
    if not text:
        return
    stream = sys.stderr
    if stream is None:
        return
    try:
        stream.flush()
        if hasattr(stream, "buffer"):
            encoding = stream.encoding or _system_encoding()
            errors = "replace" if stream.errors in {None, "strict"} else stream.errors
            stream.buffer.write(text.encode(encoding, errors=errors))
            stream.buffer.flush()
        else:
            stream.write(text)
            stream.flush()
    except (OSError, ValueError):
        pass


def decode_output(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(_system_encoding(), "replace")


def _sanitized_env(extra_env=None):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("GIT_"):
            del env[key]
    env.pop("SVN_ASP_DOT_NET_HACK", None)
    env.update(GIT_TERMINAL_PROMPT="0")
    if extra_env:
        env.update(extra_env)
    return env


def run_capture(args, cwd=None, data=None, extra_env=None, progress=False):
    env = _sanitized_env(extra_env)
    command = [str(arg) for arg in args]
    try:
        result = subprocess.run(
            command, cwd=cwd, input=data,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
    except OSError as exc:
        raise Error(str(exc)) from exc
    if progress:
        if result.stdout:
            write_progress(decode_output(result.stdout))
        if result.stderr:
            write_progress(decode_output(result.stderr))
    return CommandResult(result.returncode, result.stdout, result.stderr)


def run(args, cwd=None, data=None, ok=(0,), progress=False, label=None, extra_env=None):
    env = _sanitized_env(extra_env)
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
                        f"{name} failed: {decode_output(bytes(tail)).strip()}",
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
        detail = decode_output(result.stderr or result.stdout).strip()
        raise Error(f"{name} failed: {detail}" if detail else f"{name} failed with exit code {result.returncode}")
    return result.stdout


def _git_command(args, *, no_optional_locks=False, developer=False):
    prefix = ["git", "--no-optional-locks"] if no_optional_locks else ["git"]
    if not developer:
        prefix.extend(["-c", "core.hooksPath=", "-c", "commit.gpgSign=false"])
        if args and args[0] in {"commit", "commit-tree"}:
            # Role-specific Git configuration takes precedence over user.name and user.email.
            for role in ("author", "committer"):
                prefix.extend(["-c", f"{role}.name=svnwt", "-c", f"{role}.email=svnwt@localhost"])
    return [
        *prefix, "-c", "core.autocrlf=false", "-c", "core.quotePath=false",
        "-c", "core.longpaths=true", "-c", "color.ui=false",
        "-c", "color.diff=false", "-c", "color.status=false",
        "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
        "-c", "core.commentChar=#", "-c", "merge.ff=true",
        *args,
    ]


def git(cwd, *args, data=None, ok=(0,), progress=False, no_optional_locks=False, extra_env=None, developer=False):
    label = f"git {args[0]}" if args else "git"
    env = dict(extra_env or {})
    if no_optional_locks:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    return run(
        _git_command(args, no_optional_locks=no_optional_locks, developer=developer),
        cwd, data, ok, progress=progress, label=label, extra_env=env or None,
    )


def git_capture(cwd, *args, data=None, no_optional_locks=False, extra_env=None, progress=False):
    env = dict(extra_env or {})
    if no_optional_locks:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    return run_capture(
        _git_command(args, no_optional_locks=no_optional_locks),
        cwd=cwd, data=data, extra_env=env or None, progress=progress,
    )


def _svn_command(cwd, args):
    check_svn_paths([str(cwd), *(str(arg) for arg in args)])
    config = os.environ.get("SVNWT_SVN_CONFIG_DIR")
    prefix = ["svn", "--non-interactive"]
    if config:
        prefix += ["--config-dir", config]
    return [*prefix, *args]


def svn(cwd, *args, progress=False, extra_env=None):
    label = f"svn {args[0]}" if args else "svn"
    return run(_svn_command(cwd, args), cwd, progress=progress, label=label, extra_env=extra_env)


def svn_capture(cwd, *args, extra_env=None, progress=False):
    return run_capture(_svn_command(cwd, args), cwd=cwd, extra_env=extra_env, progress=progress)


def require_svnadmin():
    binary = shutil.which("svnadmin")
    if not binary:
        raise Error("svnadmin is required to merge into SVN working copies; install Subversion admin tools")
    return binary


def svnadmin(cwd, *args, extra_env=None):
    require_svnadmin()
    check_svn_paths([str(cwd), *(str(arg) for arg in args)])
    label = f"svnadmin {args[0]}" if args else "svnadmin"
    return run(["svnadmin", *args], cwd, label=label, extra_env=extra_env)


def check_svn_paths(paths):
    if os.name == "nt" and any(not str(path).isascii() for path in paths):
        raise Error("Windows MVP requires ASCII SVN paths/arguments; non-ASCII names remain supported inside Git worktrees")


def chunk_args(args, max_items=100, max_chars=12000):
    batch, chars = [], 0
    for arg in args:
        if batch and (len(batch) >= max_items or chars + len(arg) > max_chars):
            yield batch
            batch, chars = [], 0
        batch.append(arg)
        chars += len(arg) + 1
    if batch:
        yield batch


def blobs(root, identifiers):
    identifiers = sorted(set(identifiers))
    if not identifiers:
        return {}
    payload = git(
        root, "cat-file", "--batch", data=("\n".join(identifiers) + "\n").encode(), no_optional_locks=True
    )
    result, offset = {}, 0
    for identifier in identifiers:
        end = payload.index(b"\n", offset)
        header = payload[offset:end].split()
        if len(header) != 3 or header[1] != b"blob":
            raise Error("Expected a Git blob in batch output")
        size = int(header[2])
        result[identifier] = payload[end + 1:end + 1 + size]
        offset = end + size + 2
    return result


@contextmanager
def phase(message):
    started = time.monotonic()
    write_progress(f"[svnwt] {message} ...\n")
    try:
        yield
    except BaseException:
        write_progress(f"[svnwt] failed after {time.monotonic() - started:.1f}s: {message}\n")
        raise
    else:
        write_progress(f"[svnwt] done in {time.monotonic() - started:.1f}s: {message}\n")
