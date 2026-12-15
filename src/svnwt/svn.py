from collections import deque
import os
from pathlib import Path
from urllib.parse import unquote
import shlex
import xml.etree.ElementTree as ET

from .config import contained, is_relative_to
from .files import PathSelection, is_case_insensitive
from .process import Error, svn


def chunk_entries(entries, max_items=100, max_chars=16000):
    batch, chars = [], 0
    for relative, path in entries:
        arg = str(path) + "@"
        if batch and (len(batch) >= max_items or chars + len(arg) > max_chars):
            yield batch
            batch, chars = [], 0
        batch.append((relative, arg))
        chars += len(arg) + 1
    if batch:
        yield batch


def build_path_index(entries):
    by_key = {}
    for relative, path in entries:
        by_key[os.path.normcase(os.path.abspath(str(path)))] = relative
        try:
            by_key[os.path.normcase(str(path.resolve()))] = relative
        except OSError:
            pass
    return by_key


def resolve_xml_target(wc, raw_path, by_key):
    target = Path(raw_path)
    if not target.is_absolute():
        target = wc / target
    candidates = [os.path.normcase(os.path.abspath(str(target)))]
    try:
        candidates.append(os.path.normcase(str(target.resolve())))
    except OSError:
        pass
    for key in candidates:
        if key in by_key:
            return by_key[key]
    return raw_path


def xml(root, *args):
    return ET.fromstring(svn(root, *args, "--xml"))


def _entry(document, context):
    entry = document.find("entry")
    if entry is None:
        raise Error(f"Unexpected SVN XML output for {context}")
    return entry


def _source_info(entry):
    return {
        "url": entry.findtext("url"),
        "repository_uuid": entry.findtext("repository/uuid"),
        "revision": int(entry.attrib["revision"]),
    }


def info(path):
    return _source_info(_entry(xml(path.parent, "info", str(path) + "@"), f"info {path}"))


def wc_root_info(path):
    if not (path / ".svn").is_dir():
        raise Error(f"Not an SVN working copy root: {path}")
    entry = _entry(xml(path.parent, "info", str(path) + "@"), f"info {path}")
    wcroot = entry.findtext("wc-info/wcroot-abspath")
    try:
        is_root = bool(wcroot) and os.path.samefile(wcroot, path)
    except OSError:
        is_root = False
    if not is_root:
        raise Error(f"Not an SVN working copy root: {path}")
    return _source_info(entry)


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


def _iter_wc_statuses(copies):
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
            yield wc, path, status.attrib


def _iter_statuses(copies):
    for _, path, status in _iter_wc_statuses(copies):
        yield path, status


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


def local_changes(root, paths=(), *, owners=None):
    before, after = {}, {}
    selection = PathSelection(paths, ignore_case=is_case_insensitive(root, is_svn=True))
    copies, _, missing_externals = _discover(root, no_ignore=False, strict_externals=False)
    for ext_path in missing_externals:
        ext_rel = ext_path.relative_to(root).as_posix()
        if selection.overlaps(ext_rel):
            raise Error(f"External checkout is missing: {ext_path}")
    entries = list(_iter_wc_statuses(copies))
    nonempty = set()
    for _, path, status in entries:
        rel = path.relative_to(root).as_posix()
        item = status["item"]
        if status.get("wc-locked") == "true":
            if rel == "." or selection.overlaps(rel):
                raise Error(f"SVN working copy is locked at {path}; run 'svn cleanup' before continuing")
        if (
            status.get("moved-to")
            or status.get("moved-from")
            or status.get("tree-conflicted") == "true"
            or status.get("switched") == "true"
            or (
                item not in {"unversioned", "ignored"}
                and (status.get("props") not in {None, "none", "normal"} or status.get("copied") == "true")
            )
        ):
            if selection.overlaps(rel):
                raise Error("SVN property, copy, move, switch and conflict changes are unsupported")
        if item == "added" and path.is_file():
            nonempty.update(parent for parent in path.parents if is_relative_to(parent, root))
    matched = []
    deleted_by_wc = {}
    base_check_by_wc = {}
    for wc, path, status in entries:
        rel = path.relative_to(root).as_posix()
        if not selection.matches(rel):
            continue
        item = status["item"]
        if item in {"unversioned", "ignored", "normal", "external", "none"}:
            continue
        if item not in {"modified", "added", "deleted"}:
            raise Error(f"Unsupported SVN state {item}: {path}")
        contained(root, rel)
        if path.is_dir() and item == "added" and path in nonempty:
            continue
        if path.is_dir():
            raise Error("Directory additions/deletions must be transferred as explicit file changes; empty directories are unsupported")
        matched.append((wc, rel, path, item))
        if owners is not None:
            owners[rel] = wc.relative_to(root).as_posix()
        if item == "deleted":
            deleted_by_wc.setdefault(wc, []).append((rel, path))
        if item in {"modified", "deleted"}:
            base_check_by_wc.setdefault(wc, []).append((rel, path))
    for wc, batch_entries in deleted_by_wc.items():
        for chunk in chunk_entries(batch_entries):
            doc = xml(wc, "info", *(arg for _, arg in chunk))
            info_entries = doc.findall("entry")
            if len(info_entries) != len(chunk):
                raise Error(f"Unexpected SVN XML output for info in {wc}")
            for entry in info_entries:
                if entry.get("kind") == "dir":
                    raise Error("Directory additions/deletions must be transferred as explicit file changes; empty directories are unsupported")
    for wc, batch_entries in base_check_by_wc.items():
        by_key = build_path_index(batch_entries)
        for chunk in chunk_entries(batch_entries):
            doc = xml(wc, "proplist", "-r", "BASE", *(arg for _, arg in chunk))
            for target in doc.findall("target"):
                if next(target.iter("property"), None) is not None:
                    rel = resolve_xml_target(wc, target.attrib.get("path", ""), by_key)
                    raise Error(f"SVN files with properties require a later compatibility layer: {rel}")
    for wc, rel, path, item in matched:
        if item in {"modified", "deleted"}:
            before[rel] = svn(wc, "cat", "-r", "BASE", str(path) + "@")
        if item != "deleted":
            after[rel] = path.read_bytes()
    return before, after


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


def discover_wcs(root, *, no_ignore=True):
    return _discover(root, no_ignore=no_ignore, strict_externals=False)


def status_map_from_doc(wc, document):
    wc_abs = Path(os.path.abspath(str(wc)))
    wc_resolved = wc.resolve()
    bases = [wc_abs]
    if wc_resolved != wc_abs:
        bases.append(wc_resolved)
    result = {}
    for entry in document.iter("entry"):
        status = entry.find("wc-status")
        if status is None:
            continue
        if status.attrib.get("file-external") == "true":
            raise Error("File externals are unsupported; directory externals are supported")
        raw_path = Path(entry.attrib["path"])
        norm_path = Path(os.path.normpath(str(raw_path if raw_path.is_absolute() else (wc_abs / raw_path))))
        rel = None
        for base in bases:
            try:
                rel = norm_path.relative_to(base).as_posix()
                break
            except ValueError:
                pass
        if rel is None:
            rel = Path(os.path.relpath(str(norm_path), str(wc_abs))).as_posix()
        result[rel] = dict(status.attrib)
    return result


def wc_status_map(wc, *, no_ignore=True):
    options = ["--no-ignore"] if no_ignore else []
    doc = xml(wc, "status", "--ignore-externals", *options, str(wc) + "@")
    return status_map_from_doc(wc, doc)


def longest_owner(rel_path: str, owners) -> str:
    best = "."
    for owner in owners:
        if owner == ".":
            continue
        if rel_path == owner or rel_path.startswith(owner + "/"):
            if best == "." or len(owner) > len(best):
                best = owner
    return best


def source_warnings(project, target, extracted):
    try:
        base = project.effective_base(target)
        expected = {entry["path"]: entry for entry in project._validate_manifest(base)["sources"]}
    except (Error, OSError, ValueError):
        yield "Cannot verify SVN source identity against the target baseline"
        return
    owners = {"."}
    for delta in extracted.deltas:
        owner = extracted.owners[delta.path]
        owners.add(owner)
        if longest_owner(delta.path, expected) != owner:
            yield f"SVN source topology differs from the target baseline at '{delta.path}'"
    for owner in sorted(owners):
        if owner not in expected:
            continue
        try:
            actual = wc_root_info(project.config.svn_path / owner)
        except (Error, OSError, ValueError):
            yield f"Cannot verify SVN source identity at '{owner}'"
            continue
        reference = expected[owner]
        if not actual.get("url") or not actual.get("repository_uuid"):
            yield f"Cannot verify SVN source identity at '{owner}'"
            continue
        if unquote(actual["url"].rstrip("/")) != unquote(reference["url"].rstrip("/")):
            yield f"SVN source URL differs from the target baseline at '{owner}'"
        if actual["repository_uuid"] != reference["repository_uuid"]:
            yield f"SVN source repository UUID differs from the target baseline at '{owner}'"
