from collections import deque
from pathlib import Path
import shlex
import xml.etree.ElementTree as ET

from .config import contained, is_relative_to
from .process import Error, svn


def xml(root, *args):
    return ET.fromstring(svn(root, *args, "--xml"))


def _entry(document, context):
    entry = document.find("entry")
    if entry is None:
        raise Error(f"Unexpected SVN XML output for {context}")
    return entry


def info(path):
    entry = _entry(xml(path.parent, "info", str(path) + "@"), f"info {path}")
    return {
        "url": entry.findtext("url"),
        "repository_uuid": entry.findtext("repository/uuid"),
        "revision": int(entry.attrib["revision"]),
    }


def _is_url(value):
    return "://" in value or value.startswith(("^/", "../", "//", "/"))


def _has_fixed_peg(url_token):
    if "@" not in url_token:
        return False
    _, peg = url_token.rsplit("@", 1)
    if not peg or "/" in peg:
        return False
    return peg.isdigit() or (peg.startswith("{") and peg.endswith("}"))


def _parse_externals(wc, root):
    definitions = {}
    props = xml(wc, "propget", "svn:externals", "--recursive", str(wc) + "@")
    for target in props.findall("target"):
        parent = Path(target.attrib["path"])
        if not parent.is_absolute():
            parent = wc / parent
        for prop in target.findall("property"):
            for line in (prop.text or "").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                tokens = shlex.split(stripped, comments=False)
                if not tokens:
                    continue
                fixed, args, index = False, [], 0
                while index < len(tokens):
                    token = tokens[index]
                    if token in {"-r", "--revision"}:
                        if index + 1 >= len(tokens):
                            raise Error(f"Unsupported external definition: {line}")
                        if tokens[index + 1].upper() != "HEAD":
                            fixed = True
                        index += 2
                    elif token.startswith("-r") or token.startswith("--revision="):
                        value = token[2:] if token.startswith("-r") else token.split("=", 1)[1]
                        if value.upper() != "HEAD":
                            fixed = True
                        index += 1
                    else:
                        args.append(token)
                        index += 1
                if len(args) != 2:
                    raise Error(f"Unsupported external definition: {line}")
                url_token, local = (args[0], args[1]) if _is_url(args[0]) else (args[1], args[0])
                if _has_fixed_peg(url_token):
                    fixed = True
                try:
                    relative = (parent / local).relative_to(root)
                except ValueError as exc:
                    raise Error(f"External escapes project root: {line}") from exc
                path = contained(root, relative)
                definitions[path.resolve()] = (path, {"definition": line, "revision_fixed": fixed})
    return definitions


def _discover(root, no_ignore=False, *, strict_externals=True):
    if not (root / ".svn").is_dir():
        raise Error(f"Not an SVN working copy root: {root}")
    pending = deque([root])
    seen = set()
    copies = []
    definitions = {}
    missing_externals = []
    while pending:
        wc = pending.popleft()
        key = wc.resolve()
        if key in seen:
            continue
        seen.add(key)
        options = ["--no-ignore"] if no_ignore else []
        status = xml(wc, "status", "--ignore-externals", *options, str(wc) + "@")
        copies.append((wc, status))
        wc_defs = _parse_externals(wc, root)
        ancestors = set()
        for ext_key, (ext_path, meta) in sorted(wc_defs.items(), key=lambda pair: pair[1][0].relative_to(root).as_posix()):
            definitions[ext_key] = meta
            if ext_path.is_file():
                raise Error("File externals are unsupported; directory externals are supported")
            for ancestor in (ext_path, *ext_path.parents):
                if ancestor.resolve() == key:
                    break
                ancestors.add(ancestor.resolve())
            if not (ext_path / ".svn").is_dir():
                if strict_externals:
                    raise Error(f"External checkout is missing: {ext_path}")
                missing_externals.append(ext_path)
                continue
            pending.append(ext_path)
        for entry in status.iter("entry"):
            state = entry.find("wc-status")
            if state is None:
                continue
            if state.get("file-external") == "true":
                raise Error("File externals are unsupported; directory externals are supported")
            if state.get("item") != "external":
                continue
            path = Path(entry.attrib["path"])
            if not path.is_absolute():
                path = wc / path
            contained(root, path.relative_to(root))
            if path.resolve() not in ancestors:
                raise Error(f"Unresolved external source: {path}")
    return copies, definitions, missing_externals


def _is_dirty(status):
    return (
        status.get("item") not in {"normal", "external", "none"}
        or status.get("props") not in {None, "none", "normal"}
        or status.get("switched") == "true"
        or status.get("tree-conflicted") == "true"
        or status.get("wc-locked") == "true"
    )


def _iter_statuses(copies):
    for wc, document in copies:
        for entry in document.iter("entry"):
            status = entry.find("wc-status")
            if status is None:
                continue
            if status.attrib.get("file-external") == "true":
                raise Error("File externals are unsupported; directory externals are supported")
            path = Path(entry.attrib["path"])
            if not path.is_absolute():
                path = wc / path
            yield path, status.attrib


def statuses(root, no_ignore=False, *, strict_externals=False):
    copies, _, _ = _discover(root, no_ignore, strict_externals=strict_externals)
    return list(_iter_statuses(copies))


def _assert_clean_copies(root, copies, managed_git=False):
    for path, status in _iter_statuses(copies):
        if (managed_git and path == root / ".git"
                and status.get("item") in {"unversioned", "ignored"}
                and status.get("props") in {None, "none", "normal"}
                and status.get("tree-conflicted") != "true"
                and status.get("switched") != "true"
                and status.get("wc-locked") != "true"):
            continue
        if _is_dirty(status):
            raise Error(f"SVN working copy was modified or is incomplete: {path}")


def assert_clean(root, managed_git=False):
    copies, _, _ = _discover(root, no_ignore=True, strict_externals=True)
    _assert_clean_copies(root, copies, managed_git)


def manifest(root, managed_git=False):
    copies, definitions, _ = _discover(root, no_ignore=True, strict_externals=True)
    result = []
    for wc, _ in copies:
        special = xml(wc, "propget", "svn:special", "--recursive", str(wc) + "@")
        if special.find("target") is not None:
            raise Error("SVN symbolic links (svn:special) are unsupported")
        source = {"path": wc.relative_to(root).as_posix(), **info(wc)}
        if wc != root:
            if wc.resolve() not in definitions:
                raise Error(f"Unresolved external source: {wc}")
            source["external"] = definitions[wc.resolve()]
        result.append(source)
    actual = {wc.resolve() for wc, _ in copies if wc != root}
    if set(definitions) != actual:
        raise Error("An external was not checked out, or is a file external (unsupported)")
    _assert_clean_copies(root, copies, managed_git)
    return result


def local_changes(root, paths=()):
    before, after = {}, {}
    copies, _, missing_externals = _discover(root, no_ignore=False, strict_externals=False)
    for ext_path in missing_externals:
        ext_rel = ext_path.relative_to(root).as_posix()
        if not paths or any(ext_rel == name or ext_rel.startswith(name + "/") or name.startswith(ext_rel + "/") for name in paths):
            raise Error(f"External checkout is missing: {ext_path}")
    entries = list(_iter_statuses(copies))
    nonempty = set()
    for path, status in entries:
        if status.get("item") == "added" and path.is_file():
            nonempty.update(parent for parent in path.parents if is_relative_to(parent, root))
    for path, status in entries:
        rel = path.relative_to(root).as_posix()
        if paths and not any(rel == name or rel.startswith(name + "/") for name in paths):
            continue
        item = status["item"]
        if item in {"unversioned", "ignored"}:
            continue
        if (status.get("props") not in {None, "none", "normal"}
                or status.get("copied") == "true"
                or status.get("tree-conflicted") == "true"
                or status.get("switched") == "true"):
            raise Error("SVN property, copy, move, switch and conflict changes are unsupported")
        if item in {"normal", "external", "none"}:
            continue
        if item not in {"modified", "added", "deleted"}:
            raise Error(f"Unsupported SVN state {item}: {path}")
        contained(root, rel)
        if path.is_dir() and item == "added" and path in nonempty:
            continue
        if path.is_dir() or (item == "deleted" and _entry(xml(path.parent, "info", str(path) + "@"), f"info {path}").get("kind") == "dir"):
            raise Error("Directory additions/deletions must be transferred as explicit file changes; empty directories are unsupported")
        if item in {"modified", "deleted"}:
            props = xml(path.parent, "proplist", "-r", "BASE", str(path) + "@")
            if list(props.iter("property")):
                raise Error(f"SVN files with properties require a later compatibility layer: {rel}")
            before[rel] = svn(path.parent, "cat", "-r", "BASE", str(path) + "@")
        if item != "deleted":
            after[rel] = path.read_bytes()
    return before, after


def dirty_summary(root):
    all_dirty, versioned_dirty = set(), set()
    copies, _, missing_externals = _discover(root, no_ignore=True, strict_externals=False)
    for ext_path in missing_externals:
        rel = ext_path.relative_to(root).as_posix()
        all_dirty.add(rel)
        versioned_dirty.add(rel)
    for path, status in _iter_statuses(copies):
        if not _is_dirty(status):
            continue
        rel = path.relative_to(root).as_posix()
        all_dirty.add(rel)
        if not (
            status.get("item") in {"unversioned", "ignored"}
            and status.get("props") in {None, "none", "normal"}
            and status.get("tree-conflicted") != "true"
            and status.get("switched") != "true"
            and status.get("wc-locked") != "true"
        ):
            versioned_dirty.add(rel)
    return all_dirty, versioned_dirty


def dirty_paths(root, no_ignore=False):
    copies, _, missing_externals = _discover(root, no_ignore=no_ignore, strict_externals=False)
    result = {
        path.relative_to(root).as_posix()
        for path, status in _iter_statuses(copies)
        if _is_dirty(status)
    }
    for ext_path in missing_externals:
        result.add(ext_path.relative_to(root).as_posix())
    return result
