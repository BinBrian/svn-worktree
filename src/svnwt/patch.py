from pathlib import Path
import tempfile
from urllib.parse import unquote

from .config import contained
from .files import (
    changes,
    clear_code,
    find_path_conflict,
    init_git,
    is_case_insensitive,
    text_change,
    write_tree,
)
from .process import Error, check_svn_paths, git, svn, write_progress
from .project import atomic_write_bytes, phase
from . import svn as svn_api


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


def read_files(root, paths):
    files = {}
    for relative in paths:
        path = contained(root, relative)
        for parent in path.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                raise Error(f"Parent path is not a directory: {relative}")
        if path.is_file():
            files[relative] = path.read_bytes()
        elif path.exists():
            raise Error(f"Expected a file path: {relative}")
    return files


def filter_paths(files, paths):
    if not paths:
        return files
    return {key: value for key, value in files.items() if any(key == path or key.startswith(path + "/") for path in paths)}


def extract(project, name, paths=(), base=None):
    paths = tuple(Path(path).as_posix() for path in paths)
    root = project.workspace(name)
    for path in paths:
        contained(root, path)
    if name == "svn":
        if base:
            raise Error("--base only applies to Git worktrees")
        before, after = svn_api.local_changes(root, paths)
        return make_patch(project, before, after, paths)
    project.assert_no_git_operation(root)
    if base:
        reference = git(
            root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}", no_optional_locks=True
        ).decode().strip()
    else:
        reference = project.effective_base(name)
    selectors = [":(literal)" + path for path in paths]
    raw = git(
        root, "diff-index", "--raw", "-z", "--no-abbrev", "--no-ext-diff", "--no-textconv", "--no-renames",
        reference, "--", *selectors, no_optional_locks=True,
    ).split(b"\0")
    records = []
    for index in range(0, len(raw) - 1, 2):
        fields = raw[index][1:].split()
        if len(fields) != 5 or fields[4] == b"U":
            raise Error("Unmerged Git paths are unsupported")
        old_mode, new_mode, old_oid, new_oid, _ = fields
        allowed_modes = {b"000000", b"100644", b"100755"}
        if old_mode not in allowed_modes or new_mode not in allowed_modes or (
            old_mode != b"000000" and new_mode != b"000000" and old_mode != new_mode
        ) or (old_mode == b"000000" and new_mode not in {b"000000", b"100644"}):
            raise Error("Git mode changes are unsupported")
        relative = raw[index + 1].decode("utf-8")
        contained(root, relative)
        records.append((relative, old_mode, new_mode, old_oid.decode()))
    contents = blobs(root, [old for _, mode, _, old in records if mode != b"000000"])
    working = read_files(root, [path for path, _, mode, _ in records if mode != b"000000"])
    for relative, old_mode, new_mode, old_oid in records:
        old = contents[old_oid] if old_mode != b"000000" else None
        new = working.get(relative) if new_mode != b"000000" else None
        if old != new:
            text_change(old, new)
    return git(
        root, "diff-index", "-p", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames",
        "--src-prefix=a/", "--dst-prefix=b/", reference, "--", *selectors, no_optional_locks=True,
    )


def make_patch(project, before, after, paths=()):
    for path in paths:
        contained(project.config.root, path)
    before, after = filter_paths(before, paths), filter_paths(after, paths)
    if not changes(before, after):
        return b""
    with tempfile.TemporaryDirectory(dir=project.meta, prefix="diff-") as temp:
        stage = Path(temp)
        init_git(stage)
        write_tree(stage, before)
        git(stage, "add", "--all", "--force", "--", ".")
        git(stage, "commit", "--allow-empty", "-m", "before")
        clear_code(stage)
        write_tree(stage, after)
        git(stage, "add", "--all", "--force", "--", ".")
        return git(
            stage, "diff", "--cached", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames",
            "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--",
        )


def target_dirty(root, is_svn):
    if is_svn:
        return svn_api.dirty_paths(root, no_ignore=True)
    status = git(
        root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignored",
        no_optional_locks=True,
    )
    return {record[3:].decode("utf-8").rstrip("/") for record in status.split(b"\0") if record}


def _check_svn_url(project, root):
    if unquote(svn_api.info(root)["url"].rstrip("/")) != unquote(project.config.url):
        raise Error("SVN working copy URL differs from configuration")


def _check_target(project, name, root):
    if name == "svn":
        _check_svn_url(project, root)
        return
    common = Path(
        git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", no_optional_locks=True).decode().strip()
    )
    if common.resolve() != (project.repo / ".git").resolve():
        raise Error(f"Worktree belongs to another repository: {name}")
    project.assert_no_git_operation(root)


def _svn_wc_root(root, path):
    for candidate in path.parents:
        if (candidate / ".svn").is_dir():
            return candidate
        if candidate == root:
            break
    return root


def _chunk_entries(entries, max_items=100, max_chars=16000):
    return svn_api.chunk_entries(entries, max_items=max_items, max_chars=max_chars)


def apply(project, name, patch, dry_run=False):
    root = project.workspace(name)
    _check_target(project, name, root)
    if not patch:
        return {"files": [], "dry_run": dry_run}
    if not patch.startswith(b"diff --git "):
        raise Error("This MVP accepts Git unified patches only")
    blocked = (b"GIT binary patch", b"Binary files ", b"Property changes on:", b"old mode ", b"new mode ", b"rename from ", b"copy from ")
    lines = patch.splitlines()
    if any(line.startswith(blocked) for line in lines) or any(
        line.startswith(b"new file mode ") and line != b"new file mode 100644"
        for line in lines
    ) or any(
        line.startswith(b"deleted file mode ") and line not in {b"deleted file mode 100644", b"deleted file mode 100755"}
        for line in lines
    ):
        raise Error("Binary, property, mode, rename and copy patches are unsupported")
    ignore_case = is_case_insensitive(root, is_svn=(name == "svn"))
    norm = str.casefold if ignore_case else (lambda value: value)
    with tempfile.TemporaryDirectory(dir=project.meta, prefix="check-") as temp:
        stage = Path(temp)
        init_git(stage)
        paths = []
        for record in git(stage, "apply", "--numstat", "-z", "-", data=patch).split(b"\0"):
            if record:
                _, _, relative = record.split(b"\t", 2)
                name_in_patch = relative.decode("utf-8")
                contained(root, name_in_patch)
                paths.append(name_in_patch)
        paths = sorted(set(paths))
        norm_to_path = {}
        for relative in paths:
            key = norm(relative)
            if key in norm_to_path:
                raise Error(
                    f"Case-colliding paths in one patch are unsupported on this target: {norm_to_path[key]}, {relative}"
                )
            norm_to_path[key] = relative
        for relative in paths:
            parent = norm(relative)
            while "/" in parent:
                parent = parent.rsplit("/", 1)[0]
                if parent in norm_to_path:
                    raise Error(f"File/directory type replacement in one patch is unsupported: {norm_to_path[parent]}")
        with phase(f"Read {len(paths)} affected target files"):
            before = read_files(root, paths)
        with phase("Check patch in isolated staging directory"):
            write_tree(stage, before)
            git(stage, "add", "--all", "--force", "--", ".")
            git(stage, "commit", "--allow-empty", "-m", "target")
            git(stage, "apply", "--check", "--whitespace=nowarn", "-", data=patch)
            git(stage, "apply", "--whitespace=nowarn", "-", data=patch)
            delta = changes(before, read_files(stage, paths))
    if name == "svn":
        check_svn_paths([root, *(root / relative for relative in delta)])
        dirty, versioned_dirty = svn_api.dirty_summary(root)
        if versioned_dirty:
            sample = ", ".join(sorted(versioned_dirty)[:5])
            raise Error(
                f"SVN working copy already has uncommitted changes ({sample}); commit or revert it before merging"
            )
    else:
        dirty = target_dirty(root, False)
    conflict = find_path_conflict(delta, dirty, ignore_case=ignore_case)
    if conflict is not None:
        raise Error(f"Target has local changes at {conflict}; entire operation refused")
    proplist_by_wc = {}
    for relative, (old, _) in delta.items():
        path = contained(root, relative)
        if old is None and path.exists():
            raise Error(f"Target path already exists: {relative}")
        if name == "svn" and old is not None:
            proplist_by_wc.setdefault(_svn_wc_root(root, path), []).append((relative, path))
    for wc, entries in proplist_by_wc.items():
        by_key = svn_api.build_path_index(entries)
        for chunk in _chunk_entries(entries):
            doc = svn_api.xml(wc, "proplist", *(arg for _, arg in chunk))
            for target in doc.findall("target"):
                if next(target.iter("property"), None) is not None:
                    rel = svn_api.resolve_xml_target(wc, target.attrib.get("path", ""), by_key)
                    raise Error(f"SVN file properties are unsupported: {rel}")
    if dry_run:
        return {"files": list(delta), "dry_run": True}
    for relative, (old, _) in delta.items():
        path = contained(root, relative)
        current = path.read_bytes() if path.is_file() else None
        if current != old:
            raise Error(f"Target changed after preflight: {relative}")
    written = []
    try:
        with phase(f"Apply {len(delta)} changed files"):
            deletes_by_wc = {}
            adds_by_wc = {}
            for relative, (old, new) in delta.items():
                path = contained(root, relative)
                if new is None:
                    if name == "svn":
                        deletes_by_wc.setdefault(_svn_wc_root(root, path), []).append((relative, path))
                    else:
                        written.append(relative)
                        path.unlink()
                else:
                    written.append(relative)
                    atomic_write_bytes(path, new)
                    if name == "svn" and old is None:
                        adds_by_wc.setdefault(_svn_wc_root(root, path), []).append((relative, path))
            for wc, entries in deletes_by_wc.items():
                for chunk in _chunk_entries(entries):
                    written.extend(rel for rel, _ in chunk)
                    svn(wc, "delete", *(arg for _, arg in chunk), progress=True)
            for wc, entries in adds_by_wc.items():
                for chunk in _chunk_entries(entries):
                    svn(wc, "add", "--parents", "--no-ignore", *(arg for _, arg in chunk), progress=True)
    except BaseException:
        if written:
            hint = "svn status / svn revert (verify failed batch with svn status)" if name == "svn" else "git status / git restore"
            write_progress(
                f"[svnwt] apply interrupted after touching {len(written)} path(s): {', '.join(written)}; inspect and clean with {hint}\n"
            )
        raise
    return {"files": list(delta), "dry_run": False}
