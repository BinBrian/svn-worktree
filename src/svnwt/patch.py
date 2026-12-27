"""Export and verify a unified patch for the diff command."""
from pathlib import Path
import shutil
import tempfile
from typing import List, Optional, Set

from .config import Project, contained
from .delta import FileDelta, git_delta, svn_delta
from .files import init_git
from .process import Error, git
from .state import ProjectState, read_state
from .worktree import effective_base, git_source


def _write_tree(stage: Path, files) -> None:
    for relative, content in files.items():
        path = contained(stage, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _svn_patch(meta_dir: Path, deltas: List[FileDelta]) -> bytes:
    before = {d.path: d.before for d in deltas if d.before is not None}
    after = {d.path: d.after for d in deltas if d.after is not None}
    with tempfile.TemporaryDirectory(dir=meta_dir, prefix="diff-") as temp:
        stage = Path(temp)
        init_git(stage)
        _write_tree(stage, before)
        git(stage, "add", "--all", "--force", "--", ".")
        git(stage, "commit", "--allow-empty", "-m", "before")
        for path in stage.iterdir():
            if path.name == ".git":
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        _write_tree(stage, after)
        git(stage, "add", "--all", "--force", "--", ".")
        patch_bytes = git(
            stage, "diff", "--cached", "--text", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames",
            "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--",
        )
    return patch_bytes


def extract(project: Project, name: str, paths=(), base=None, *, state: Optional[ProjectState] = None) -> bytes:
    if name == "svn":
        if base:
            raise Error("--base only applies to Git worktrees")
        deltas, _ = svn_delta(project.config.svn_path, paths)
        if not deltas:
            return b""
        patch = _svn_patch(project.meta, deltas)
    else:
        state = read_state(project) if state is None else state
        root = git_source(project, name, state)
        if base:
            reference = git(
                root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}", no_optional_locks=True
            ).decode().strip()
        else:
            try:
                reference = effective_base(project, name, state)
            except Error as exc:
                if not root.is_dir():
                    raise Error(f"Workspace is no longer available: {name}") from exc
                raise Error(f"{exc}; use 'svnwt diff {name} --base <commit>' to choose a comparison point") from exc
        deltas, selectors = git_delta(root, reference, paths)
        if not deltas:
            return b""
        patch = git(
            root, "diff-index", "-p", "--text", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames",
            "--src-prefix=a/", "--dst-prefix=b/", reference, "--", *selectors, no_optional_locks=True,
        )
    _verify_generated_patch(patch, deltas)
    return patch


def _unquote_git_c_path(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    escapes = {
        ord("a"): 7, ord("b"): 8, ord("f"): 12, ord("n"): 10,
        ord("r"): 13, ord("t"): 9, ord("v"): 11, ord("\\"): 92, ord('"'): 34,
    }
    while i < n:
        if raw[i] == 92 and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if i + 3 < n and all(48 <= raw[i + k] <= 55 for k in (1, 2, 3)):
                out.append(int(raw[i + 1:i + 4], 8))
                i += 4
                continue
        out.append(raw[i])
        i += 1
    return out.decode("utf-8", "replace")


def _parse_diff_git_path(line: bytes) -> Optional[str]:
    rest = line[len(b"diff --git "):]
    if (len(rest) - 1) % 2 != 0:
        return None
    half = (len(rest) - 1) // 2
    if rest[half:half + 1] != b" ":
        return None
    left, right = rest[:half], rest[half + 1:]
    if left.startswith(b"a/") and right.startswith(b"b/") and left[2:] == right[2:]:
        return left[2:].decode("utf-8", "replace")
    if left.startswith(b'"a/') and left.endswith(b'"') and right.startswith(b'"b/') and right.endswith(b'"'):
        if left[3:-1] == right[3:-1]:
            return _unquote_git_c_path(left[3:-1])
    return None


def _split_patch_lines(patch: bytes) -> List[bytes]:
    raw_lines = patch.split(b"\n")
    if raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()
    return [line[:-1] if line.endswith(b"\r") else line for line in raw_lines]


def _verify_generated_patch(patch: bytes, deltas: List[FileDelta]) -> None:
    if not deltas:
        return
    if not patch:
        missing = ", ".join(sorted(d.path for d in deltas))
        raise Error(f"Generated patch is empty; missing expected delta(s): {missing}")
    lines = _validate_raw_patch(patch)
    expected = {d.path: d for d in deltas}
    seen_paths: Set[str] = set()
    has_hunk: Set[str] = set()
    has_new_file: Set[str] = set()
    has_deleted_file: Set[str] = set()
    current_path: Optional[str] = None
    for line in lines:
        if line.startswith(b"diff --git "):
            current_path = _parse_diff_git_path(line)
            if current_path is None:
                raise Error(f"Generated patch contains an unparseable diff header: {line.decode('utf-8', 'replace')}")
            seen_paths.add(current_path)
        elif current_path is not None:
            if line.startswith(b"@@ "):
                has_hunk.add(current_path)
            elif line.startswith(b"new file mode "):
                has_new_file.add(current_path)
            elif line.startswith(b"deleted file mode "):
                has_deleted_file.add(current_path)
    missing = sorted(set(expected) - seen_paths)
    if missing:
        raise Error(f"Generated patch is missing expected delta(s): {', '.join(missing)}")
    extra = sorted(seen_paths - set(expected))
    if extra:
        raise Error(f"Generated patch contains unexpected delta(s): {', '.join(extra)}")
    for path, delta in expected.items():
        needs_hunk = (
            (delta.before is not None and delta.after is not None)
            or (delta.before is None and bool(delta.after))
            or (delta.after is None and bool(delta.before))
        )
        if needs_hunk and path not in has_hunk:
            raise Error(f"Generated patch is missing text diff hunks for: {path}")
        if delta.before is None and not delta.after and path not in has_new_file:
            raise Error(f"Generated patch is missing new-file header for: {path}")
        if delta.after is None and not delta.before and path not in has_deleted_file:
            raise Error(f"Generated patch is missing deleted-file header for: {path}")


def _validate_raw_patch(patch: bytes) -> List[bytes]:
    if not patch.startswith(b"diff --git "):
        raise Error("Generated patch is not a Git unified diff")
    blocked = (
        b"GIT binary patch", b"Binary files ", b"Property changes on:",
        b"old mode ", b"new mode ", b"rename from ", b"copy from ",
    )
    lines = _split_patch_lines(patch)
    for line in lines:
        if (
            line.startswith(blocked)
            or (line.startswith(b"new file mode ") and line != b"new file mode 100644")
            or (
                line.startswith(b"deleted file mode ")
                and line not in {b"deleted file mode 100644", b"deleted file mode 100755"}
            )
        ):
            raise Error("Generated patch contains unsupported binary, property, mode, rename or copy headers")
    return lines
