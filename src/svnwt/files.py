from pathlib import Path
import os
import shutil

from .config import contained
from .process import Error, git


def scan(root, allow_git=True):
    result = {}
    def failed(exc):
        raise Error(f"Cannot read snapshot: {exc}") from exc
    if not root.is_dir():
        raise Error(f"Missing snapshot directory: {root}")
    for parent, dirs, files in os.walk(root, followlinks=False, onerror=failed):
        if ".git" in dirs or ".git" in files:
            if not allow_git or Path(parent) != root:
                raise Error("Nested or SVN-versioned Git metadata is unsupported")
        dirs[:] = [name for name in dirs if name not in {".svn", ".git"}]
        for name in [*dirs, *files]:
            path = Path(parent) / name
            rel = path.relative_to(root).as_posix()
            if name in {".svn", ".git"}:
                continue
            contained(root, rel)
            if path.is_file():
                result[rel] = path.read_bytes()
    return result


def write_tree(root, files):
    for relative, content in files.items():
        path = contained(root, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def init_git(root):
    git(root, "init", "--initial-branch=main")
    configure_git(root)


def configure_git(root):
    # Keep source .gitattributes from changing snapshot bytes or running filters.
    (root / ".git" / "info" / "attributes").write_text(
        "* -text -filter -ident -working-tree-encoding\n", encoding="utf-8"
    )
    exclude = root / ".git" / "info" / "exclude"
    content = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if ".svn/" not in content.splitlines():
        exclude.write_text(content.rstrip("\n") + "\n.svn/\n", encoding="utf-8")


def text_change(before, after):
    for content in (before, after):
        if content is not None:
            if b"\0" in content:
                raise Error("Binary changes are not supported in this MVP")
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Error("Only UTF-8 text changes are supported in this MVP") from exc


def changes(before, after):
    result = {}
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old != new:
            text_change(old, new)
            result[path] = (old, new)
    return result


def clear_code(root):
    for path in root.iterdir():
        if path.name == ".git":
            continue
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


