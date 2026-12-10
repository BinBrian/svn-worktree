from pathlib import Path
import shlex
import xml.etree.ElementTree as ET

from .config import contained
from .process import Error, svn
from .files import scan


def xml(root, *args):
    return ET.fromstring(svn(root, *args, "--xml"))


def info(path):
    entry = xml(path.parent, "info", str(path) + "@").find("entry")
    return {
        "url": entry.findtext("url"),
        "repository_uuid": entry.findtext("repository/uuid"),
        "revision": int(entry.attrib["revision"]),
    }


def working_copies(root, no_ignore=False):
    if not (root / ".svn").is_dir():
        raise Error(f"Not an SVN working copy root: {root}")
    pending = [root]
    seen = set()
    while pending:
        wc = pending.pop()
        if wc in seen:
            continue
        seen.add(wc)
        options = ["--no-ignore"] if no_ignore else []
        status = xml(wc, "status", "--ignore-externals", *options, str(wc) + "@")
        yield wc, status
        for entry in status.iter("entry"):
            state = entry.find("wc-status")
            if state.get("file-external") == "true":
                raise Error("File externals are unsupported; directory externals are supported")
            if state.get("item") != "external":
                continue
            path = Path(entry.attrib["path"])
            if not path.is_absolute():
                path = wc / path
            contained(root, path.relative_to(root))
            if not (path / ".svn").is_dir():
                raise Error(f"External checkout is missing: {path}")
            pending.append(path)


def roots(root):
    return [wc for wc, _ in working_copies(root)]


def statuses(root, no_ignore=False):
    result = []
    for wc, document in working_copies(root, no_ignore):
        for entry in document.iter("entry"):
            status = entry.find("wc-status")
            if status.attrib.get("file-external") == "true":
                raise Error("File externals are not supported in this MVP; directory externals are supported")
            path = Path(entry.attrib["path"])
            if not path.is_absolute():
                path = wc / path
            result.append((path, status.attrib))
    return result


def assert_clean(root, managed_git=False):
    for path, status in statuses(root, no_ignore=True):
        if managed_git and path == root / ".git" and status.get("item") in {"unversioned", "ignored"}:
            continue
        if (status.get("item") not in {"normal", "external", "none"}
                or status.get("props") == "modified" or status.get("switched") == "true"):
            raise Error(f"SVN working copy was modified or is incomplete: {path}")


def manifest(root, managed_git=False):
    working_copies = roots(root)
    definitions = {}
    for wc in working_copies:
        props = xml(wc, "propget", "svn:externals", "--recursive", str(wc) + "@")
        for target in props.findall("target"):
            parent = Path(target.attrib["path"])
            if not parent.is_absolute():
                parent = wc / parent
            for prop in target.findall("property"):
                for line in (prop.text or "").splitlines():
                    tokens = shlex.split(line, comments=True)
                    if not tokens:
                        continue
                    fixed, args, index = False, [], 0
                    while index < len(tokens):
                        token = tokens[index]
                        if token in {"-r", "--revision"}:
                            fixed = True
                            index += 2
                        elif token.startswith("-r") or token.startswith("--revision="):
                            fixed = True
                            index += 1
                        else:
                            args.append(token)
                            index += 1
                    if len(args) != 2:
                        raise Error(f"Unsupported external definition: {line}")
                    def is_url(value):
                        return "://" in value or value.startswith(("^/", "../", "//", "/"))
                    local = args[1] if is_url(args[0]) else args[0]
                    path = contained(root, (parent / local).relative_to(root)).resolve()
                    definitions[path] = {"definition": line, "revision_fixed": fixed}
    result = []
    for wc in working_copies:
        source = {"path": wc.relative_to(root).as_posix(), **info(wc)}
        if wc != root:
            if wc.resolve() not in definitions:
                raise Error(f"Unresolved external source: {wc}")
            source["external"] = definitions[wc.resolve()]
        result.append(source)
    actual = {wc.resolve() for wc in working_copies if wc != root}
    if set(definitions) != actual:
        raise Error("An external was not checked out, or is a file external (unsupported)")
    assert_clean(root, managed_git)
    return result


def local_changes(root, include_untracked=False, paths=()):
    before, after = {}, {}
    entries = statuses(root)
    nonempty = set()
    for path, status in entries:
        if status.get("item") == "added" and path.is_file():
            nonempty.update(parent for parent in path.parents if parent.is_relative_to(root))
    for path, status in entries:
        rel = path.relative_to(root).as_posix()
        selected = not paths or any(rel == name or rel.startswith(name + "/") for name in paths)
        item = status["item"]
        if item == "unversioned":
            if not include_untracked:
                continue
            candidates = [path] if selected else [contained(root, name) for name in paths if name.startswith(rel + "/")]
            for candidate in candidates:
                candidate_rel = candidate.relative_to(root).as_posix()
                contained(root, candidate_rel)
                if candidate.is_file():
                    after[candidate_rel] = candidate.read_bytes()
                elif candidate.is_dir():
                    files = scan(candidate, allow_git=False)
                    if not files:
                        raise Error(f"Empty directory is unsupported: {candidate_rel}")
                    after.update({candidate_rel + "/" + name: value for name, value in files.items()})
            continue
        if not selected:
            continue
        if status.get("props") == "modified" or status.get("copied") == "true":
            raise Error("SVN property, copy and move changes are unsupported")
        if item in {"normal", "external", "none", "ignored"}:
            continue
        if item not in {"modified", "added", "deleted", "unversioned"}:
            raise Error(f"Unsupported SVN state {item}: {path}")
        contained(root, rel)
        if path.is_dir() and item == "added" and path in nonempty:
            continue
        if path.is_dir() or (item == "deleted" and xml(path.parent, "info", str(path) + "@").find("entry").get("kind") == "dir"):
            raise Error("Directory additions/deletions must be transferred as explicit file changes; empty directories are unsupported")
        if item in {"modified", "deleted"}:
            props = xml(path.parent, "proplist", str(path) + "@")
            if list(props.iter("property")):
                raise Error(f"SVN files with properties require a later compatibility layer: {rel}")
            before[rel] = svn(path.parent, "cat", "-r", "BASE", str(path) + "@")
        if item != "deleted":
            after[rel] = path.read_bytes()
    return before, after


def dirty_paths(root):
    return {
        path.relative_to(root).as_posix()
        for path, status in statuses(root)
        if status.get("item") not in {"normal", "external", "none"}
        or status.get("props") == "modified"
    }
