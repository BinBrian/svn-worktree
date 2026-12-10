from pathlib import Path
import base64
import json
import tempfile
import uuid
import os
import stat
from urllib.parse import quote, unquote

from .config import contained
from .files import changes, clear_code, init_git, text_change, write_tree
from .process import Error, check_svn_paths, git, svn
from .project import phase, save
from . import svn as svn_api


def blobs(root, identifiers):
    identifiers = sorted(set(identifiers))
    if not identifiers:
        return {}
    payload = git(root, "cat-file", "--batch", data=("\n".join(identifiers) + "\n").encode())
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


def extract(project, name, scope="all", include_untracked=False, paths=(), base=None, revision=None, change=None):
    paths = tuple(Path(path).as_posix() for path in paths)
    for path in paths:
        contained(project.config.root, path)
    if name == "svn":
        if base or scope != "all" or include_untracked:
            raise Error("Git scope/base and untracked options do not apply to remote SVN")
        if change is not None:
            if change < 1 or revision:
                raise Error("Use either a positive -c revision or -r FROM:TO")
            start, end = change - 1, change
        else:
            try:
                start, end = (int(value) for value in revision.split(":"))
            except (AttributeError, TypeError, ValueError) as exc:
                raise Error("Remote SVN requires -c N or -r FROM:TO") from exc
            if min(start, end) < 1:
                raise Error("Remote SVN range endpoints must be positive")
        summary = svn_api.xml(project.config.root, "diff", "--summarize", "-r", f"{start}:{end}", project.config.url + "@" + str(max(start, end)))
        selected = {}
        prefix = unquote(project.config.url).rstrip("/")
        for entry in summary.iter("path"):
            url = unquote(entry.text)
            if url != prefix and not url.startswith(prefix + "/"):
                raise Error("SVN change lies outside configured source")
            relative = url[len(prefix):].lstrip("/") or "."
            if paths and not any(relative == path or relative.startswith(path + "/") or path.startswith(relative + "/") for path in paths):
                continue
            if entry.get("props") != "none" or entry.get("kind") == "dir":
                raise Error("Remote property and directory changes are unsupported in this MVP")
            contained(project.config.root, relative)
            selected[relative] = entry.get("item")
        before, after = {}, {}
        with tempfile.TemporaryDirectory(dir=project.meta, prefix="remote-") as temp:
            stage = Path(temp)
            with phase(f"Export {len(selected)} changed SVN paths"):
                for index, (relative, item) in enumerate(selected.items()):
                    url = project.config.url.rstrip("/") + "/" + quote(relative, safe="/")
                    for label, version, files, skip in (("before", start, before, "added"), ("after", end, after, "deleted")):
                        if item == skip:
                            continue
                        destination = stage / f"{label}-{index}"
                        svn(stage, "export", "-r", str(version), url + "@" + str(version), str(destination))
                        files[relative] = destination.read_bytes()
        return make_patch(project, before, after, paths)
    if revision is not None or change is not None:
        raise Error("-c and -r apply only to remote SVN")
    root = project.workspace(name)
    for path in paths:
        contained(root, path)
    if name == "server":
        if scope != "all" or base:
            raise Error("--scope and --base only apply to Git worktrees")
        before, after = svn_api.local_changes(root, include_untracked, paths)
        return make_patch(project, before, after, paths)
    else:
        entry = project.state()["worktrees"][name]
        reference = entry["base"]
        if base:
            reference = git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").decode().strip()
        elif scope in {"all", "committed"}:
            git(root, "merge-base", "--is-ancestor", entry["base"], "HEAD")
        compared = "HEAD" if scope == "uncommitted" else reference
        endpoints = (compared, "HEAD") if scope == "committed" else (compared,)
        selectors = [":(literal)" + path for path in paths]
        raw = git(root, "diff", "--raw", "-z", "--no-abbrev", "--no-ext-diff", "--no-textconv", "--no-renames", *endpoints, "--", *selectors).split(b"\0")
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
            records.append((relative, old_mode, new_mode, old_oid.decode(), new_oid.decode()))
        identifiers = [old for _, mode, _, old, _ in records if mode != b"000000"]
        if scope == "committed":
            identifiers += [new for _, _, mode, _, new in records if mode != b"000000"]
        contents = blobs(root, identifiers)
        working = read_files(root, [path for path, _, mode, _, _ in records if mode != b"000000"]) if scope != "committed" else {}
        for relative, old_mode, new_mode, old_oid, new_oid in records:
            old = contents[old_oid] if old_mode != b"000000" else None
            new = (contents[new_oid] if scope == "committed" else working.get(relative)) if new_mode != b"000000" else None
            text_change(old, new)
        data = git(root, "diff", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames", *endpoints, "--", *selectors)
        if include_untracked and scope != "committed":
            untracked = [p.decode("utf-8") for p in git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", *selectors).split(b"\0") if p]
            data += make_patch(project, {}, read_files(root, untracked))
        return data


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
        return git(stage, "diff", "--cached", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames", "HEAD", "--")


def encode(content):
    return None if content is None else base64.b64encode(content).decode("ascii")


def decode(content):
    return None if content is None else base64.b64decode(content, validate=True)


def target_dirty(root, is_server):
    if is_server:
        return svn_api.dirty_paths(root)
    status = git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignored")
    return {record[3:].decode("utf-8").rstrip("/") for record in status.split(b"\0") if record}


def apply(project, name, patch, dry_run=False):
    root = project.workspace(name)
    project.doctor(full=False)
    if not patch:
        return {"files": [], "dry_run": dry_run}
    if not patch.startswith(b"diff --git "):
        raise Error("This MVP imports Git unified patches only")
    blocked = (b"GIT binary patch", b"Binary files ", b"Property changes on:", b"old mode ", b"new mode ", b"rename from ", b"copy from ")
    if any(line.startswith(blocked) for line in patch.splitlines()) or any(
        line.startswith(b"new file mode ") and line != b"new file mode 100644"
        for line in patch.splitlines()
    ):
        raise Error("Binary, property, mode, rename and copy patches are unsupported")
    paths = []
    for record in git(project.meta, "apply", "--numstat", "-z", "-", data=patch).split(b"\0"):
        if record:
            _, _, relative = record.split(b"\t", 2)
            name_in_patch = relative.decode("utf-8")
            contained(root, name_in_patch)
            paths.append(name_in_patch)
    paths = sorted(set(paths))
    with phase(f"Read {len(paths)} affected target files"):
        before = read_files(root, paths)
    with phase("Check patch in isolated staging directory"), tempfile.TemporaryDirectory(dir=project.meta, prefix="check-") as temp:
        stage = Path(temp)
        init_git(stage)
        write_tree(stage, before)
        git(stage, "add", "--all", "--force", "--", ".")
        git(stage, "commit", "--allow-empty", "-m", "target")
        git(stage, "apply", "--check", "--whitespace=nowarn", "-", data=patch)
        git(stage, "apply", "--whitespace=nowarn", "-", data=patch)
        delta = changes(before, read_files(stage, paths))
    if name == "server":
        check_svn_paths([root, *(root / relative for relative in delta)])
    dirty = target_dirty(root, name == "server")
    for relative, (old, new) in delta.items():
        path = contained(root, relative)
        if any(relative == item or relative.startswith(item + "/") or item.startswith(relative + "/") for item in dirty):
            raise Error(f"Target has local changes at {relative}; entire operation refused")
        if old is None and path.exists():
            raise Error(f"Target path already exists: {relative}")
        if name == "server" and old is not None:
            if list(svn_api.xml(path.parent, "proplist", str(path) + "@").iter("property")):
                raise Error(f"SVN file properties are unsupported: {relative}")
    if dry_run:
        return {"files": list(delta), "dry_run": True}
    revisions = {}
    added_dirs = set()
    for relative, (old, new) in delta.items():
        path = contained(root, relative)
        if name == "server" and old is not None:
            revisions[relative] = svn_api.info(path)
        if new is not None:
            for parent in path.parents:
                if parent == root:
                    break
                if not parent.exists():
                    added_dirs.add(parent.relative_to(root).as_posix())
    journal = {
        "workspace": name, "files": {p: [encode(a), encode(b)] for p, (a, b) in delta.items()},
        "svn_revisions": revisions, "added_dirs": sorted(added_dirs, key=lambda p: -len(Path(p).parts)),
        "modes": {p: stat.S_IMODE((root / p).stat().st_mode) for p, (old, _) in delta.items() if old is not None},
    }
    save(project.journal, journal)
    try:
        for relative, (old, _) in delta.items():
            path = contained(root, relative)
            current = path.read_bytes() if path.is_file() else None
            if current != old:
                raise Error(f"Target changed after preflight: {relative}")
        with phase(f"Apply {len(delta)} changed files"):
            for relative, (old, new) in delta.items():
                path = contained(root, relative)
                if new is None:
                    if name == "server":
                        svn(root, "delete", str(path) + "@", progress=True)
                    else:
                        path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(new)
                    if name == "server" and old is None:
                        svn(root, "add", "--parents", "--no-ignore", str(path) + "@", progress=True)
        log = project.meta / "logs" / (uuid.uuid4().hex + ".json")
        save(log, {"workspace": name, "files": list(delta), "status": "applied"})
        project.journal.unlink()
    except BaseException:
        # Preserve the journal; recover rechecks all contents before restoring.
        raise
    return {"files": list(delta), "dry_run": False}


def recover(project):
    if not project.journal.exists():
        return {"recovered": False}
    journal = json.loads(project.journal.read_text(encoding="utf-8"))
    name = journal["workspace"]
    root = project.workspace(name)
    delta = {p: (decode(a), decode(b)) for p, (a, b) in journal["files"].items()}
    for relative, (old, new) in delta.items():
        path = contained(root, relative)
        current = path.read_bytes() if path.is_file() else None
        if current not in (old, new):
            raise Error(f"Recovery refused: {relative} was edited after interruption")
        if name == "server" and relative in journal["svn_revisions"]:
            if svn_api.info(path) != journal["svn_revisions"][relative]:
                raise Error(f"SVN source changed after interruption: {relative}")
        if name == "server" and old is None and path.exists():
            statuses = svn_api.xml(root, "status", str(path) + "@").findall(".//wc-status")
            if not statuses or statuses[0].get("item") not in {"added", "unversioned"}:
                raise Error(f"New path is now versioned; recovery refused: {relative}")
    if name == "server":
        for relative in sorted(delta, key=lambda p: -len(Path(p).parts)):
            svn(root, "revert", "--depth", "empty", str(contained(root, relative)) + "@", progress=True)
        for relative in journal["added_dirs"]:
            svn(root, "revert", "--depth", "empty", str(contained(root, relative)) + "@", progress=True)
    for relative, (old, _) in delta.items():
        path = contained(root, relative)
        if old is None:
            if path.is_file():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(old)
            if relative in journal.get("modes", {}):
                os.chmod(path, journal["modes"][relative])
    project.journal.unlink()
    return {"recovered": True, "files": list(delta)}
