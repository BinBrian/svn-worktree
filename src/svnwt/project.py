from contextlib import contextmanager
from pathlib import Path
import json
import re
import tempfile
import os
import sys
import time
from urllib.parse import unquote

from .config import contained
from .files import init_git
from .process import Error, git, svn
from . import svn as svn_api


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


@contextmanager
def phase(message):
    started = time.monotonic()
    print(f"[svnwt] {message} ...", file=sys.stderr, flush=True)
    try:
        yield
    except BaseException:
        print(f"[svnwt] failed after {time.monotonic() - started:.1f}s: {message}", file=sys.stderr, flush=True)
        raise
    else:
        print(f"[svnwt] done in {time.monotonic() - started:.1f}s: {message}", file=sys.stderr, flush=True)


class Project:
    def __init__(self, config):
        self.config = config
        self.meta = config.root / ".svnwt"
        if self.meta.is_symlink() or getattr(self.meta, "is_junction", lambda: False)():
            raise Error("Management directory must not be a link")
        self.repo = self.meta / "repo"
        if self.repo.is_symlink() or getattr(self.repo, "is_junction", lambda: False)():
            raise Error("Internal repository must not be a link")
        self.state_file = self.meta / "state.json"
        self.journal = self.meta / "pending.json"

    @contextmanager
    def lock(self, recover=False):
        self.meta.mkdir(exist_ok=True)
        path = self.meta / "operation.lock"
        try:
            stream = path.open("x", encoding="utf-8")
        except FileExistsError as exc:
            raise Error("Project locked. If the previous process crashed, verify it has stopped before manually removing .svnwt/operation.lock") from exc
        try:
            with stream:
                stream.write(str(os.getpid()))
            if self.journal.exists() and not recover:
                raise Error("Interrupted operation found; run svnwt recover first")
            yield
        finally:
            path.unlink()

    def state(self):
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise Error("Project is not initialized; run svnwt init") from exc
        expected = [self.config.url, str(self.config.primary), str(self.config.worktrees)]
        if state.get("schema") != 2 or state.get("config") != expected:
            raise Error("State version or configuration differs from initialized project")
        return state

    def store(self, state):
        save(self.state_file, state)

    def initialize(self):
        self.meta.mkdir(exist_ok=True)
        if self.state_file.exists():
            state = self.state()
            self.doctor(full=False)
            return state["baseline"]
        if self.repo.exists():
            raise Error("Incomplete initialization: preserve .svnwt/repo for inspection")
        primary = self.config.primary
        if primary.exists():
            if unquote(svn_api.info(primary)["url"].rstrip("/")) != unquote(self.config.url):
                raise Error("Existing primary working copy URL differs from config")
        state = {"schema": 2, "config": [self.config.url, str(primary), str(self.config.worktrees)], "worktrees": {}}
        with tempfile.TemporaryDirectory(dir=self.meta, prefix="init-") as temp:
            stage = Path(temp)
            if not primary.exists():
                svn(stage, "checkout", self.config.url, "primary", progress=True)
                primary.parent.mkdir(parents=True, exist_ok=True)
                (stage / "primary").rename(primary)
        self.sync(state)
        return state["baseline"]

    def sync(self, state=None):
        state = self.state() if state is None else state
        if state.get("baseline"):
            self.check_repo(state)
        with phase("Check SVN source revisions"):
            remote = svn_api.xml(self.meta, "info", self.config.url).find("entry")
            revision = remote.attrib["revision"]
            if self.sources_unchanged(state, remote):
                print("[svnwt] Sources unchanged; keeping existing baseline.", file=sys.stderr, flush=True)
                return state["baseline"]
        if state.get("baseline"):
            identity = svn_api.info(self.repo)
            if unquote(identity["url"]) != unquote(remote.findtext("url")) or identity["repository_uuid"] != remote.findtext("repository/uuid"):
                raise Error("Internal SVN checkout belongs to a different source")
            with phase(f"Incremental SVN update to r{revision}, including externals"):
                svn(self.meta, "update", "-r", revision, str(self.repo) + "@", progress=True)
        else:
            with phase(f"Initial SVN checkout into repo at r{revision}, including externals"):
                svn(self.meta, "checkout", "-r", revision, self.config.url + "@" + revision, str(self.repo), progress=True)
                if (self.repo / ".git").exists():
                    raise Error("SVN source contains a conflicting .git directory")
                init_git(self.repo)
        with phase("Collect source manifest"):
            sources = svn_api.manifest(self.repo, managed_git=True)
        with phase("Stage and commit Git baseline"):
            git(self.repo, "add", "--all", "--force", "--", ".", ":(exclude,glob)**/.svn/**", ":(exclude,glob)**/.git/**")
            for record in git(self.repo, "diff", "--cached", "--raw", "-z", "--no-renames").split(b"\0"):
                if record.startswith(b":") and record[1:].split()[1] not in {b"000000", b"100644", b"100755"}:
                    raise Error("SVN symbolic links and nested Git repositories are unsupported")
            for path in git(self.repo, "ls-files", "-z").split(b"\0"):
                if path and any(part.casefold() in {".svn", ".git"} for part in Path(path.decode("utf-8")).parts):
                    raise Error("Version-control metadata must not be tracked by Git")
            git(self.repo, "commit", "--allow-empty", "-m", f"SVN baseline r{revision}")
        commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        save(self.meta / "baselines" / (commit + ".json"), {"git_commit": commit, "sources": sources})
        state["baseline"] = commit
        self.store(state)
        return commit

    def check_repo(self, state):
        if not (self.repo / ".svn").is_dir() or not (self.repo / ".git").is_dir():
            raise Error("Internal repo must contain both SVN and Git metadata")
        if git(self.repo, "symbolic-ref", "HEAD").decode().strip() != "refs/heads/main":
            raise Error("Internal repository must remain on main")
        if git(self.repo, "rev-parse", "HEAD").decode().strip() != state["baseline"]:
            raise Error("Internal HEAD differs from recorded baseline")
        if git(self.repo, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", ".", ":(exclude,glob)**/.svn/**"):
            raise Error("Internal repository was modified; inspect .svnwt/repo before syncing")
        svn_api.assert_clean(self.repo, managed_git=True)

    def sources_unchanged(self, state, remote):
        commit = state.get("baseline")
        if not commit:
            return False
        manifest = json.loads((self.meta / "baselines" / (commit + ".json")).read_text(encoding="utf-8"))
        for source in manifest["sources"]:
            if source["path"] == ".":
                entry = remote
            else:
                fixed = source.get("external", {}).get("revision_fixed", False)
                version = str(source["revision"])
                args = ("-r", version, source["url"] + "@" + version) if fixed else (source["url"],)
                entry = svn_api.xml(self.meta, "info", *args).find("entry")
            if (entry.attrib["revision"] != str(source["revision"])
                    or entry.findtext("repository/uuid") != source["repository_uuid"]
                    or unquote(entry.findtext("url")) != unquote(source["url"])):
                return False
        return True

    def workspace(self, name):
        if name == "server":
            return self.config.primary
        entry = self.state()["worktrees"].get(name)
        if not entry:
            raise Error(f"Unknown workspace: {name}")
        return contained(self.config.root, entry["path"])

    def create(self, name):
        state = self.state()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) or name in {"server", "svn", "main"}:
            raise Error("Use a non-reserved workspace name containing letters, digits, _ or -")
        if name in state["worktrees"]:
            raise Error("Workspace already registered")
        path = self.config.worktrees / name
        contained(self.config.root, path.relative_to(self.config.root))
        if path.exists():
            raise Error("Workspace path already exists")
        branch = "svnwt/" + name
        git(self.repo, "worktree", "add", "-b", branch, str(path), state["baseline"], progress=True)
        state["worktrees"][name] = {"path": path.relative_to(self.config.root).as_posix(), "branch": branch, "base": state["baseline"]}
        self.store(state)

    def remove(self, name):
        path = self.workspace(name)
        if name == "server":
            raise Error("Cannot remove server")
        state = self.state()
        if git(path, "status", "--porcelain", "--untracked-files=all", "--ignored"):
            raise Error("Workspace has modified, untracked or ignored files; removal refused")
        git(self.repo, "worktree", "remove", str(path), progress=True)
        del state["worktrees"][name]
        self.store(state)

    def update(self, name):
        path = self.workspace(name)
        if name == "server":
            raise Error("Use native svn update for server")
        state = self.state()
        if git(path, "status", "--porcelain", "--untracked-files=all"):
            raise Error("Commit or preserve local changes before updating a WT")
        for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
            pending = Path(git(path, "rev-parse", "--git-path", operation).decode().strip())
            if not pending.is_absolute():
                pending = path / pending
            if pending.exists():
                raise Error("Finish the existing Git operation before updating this WT")
        base = state["worktrees"][name]["base"]
        git(path, "merge-base", "--is-ancestor", base, "HEAD")
        try:
            git(path, "merge", "--no-edit", "--progress", state["baseline"], progress=True)
        except Error as exc:
            merge_head = Path(git(path, "rev-parse", "--git-path", "MERGE_HEAD").decode().strip())
            if not merge_head.is_absolute():
                merge_head = path / merge_head
            if merge_head.exists():
                git(path, "merge", "--abort", progress=True)
            raise Error(f"Baseline merge failed; base was not advanced: {exc.summary or str(exc)}") from exc
        state["worktrees"][name]["base"] = state["baseline"]
        self.store(state)

    def doctor(self, *, full=True):
        state = self.state()
        self.check_repo(state)
        if full:
            git(self.repo, "fsck", "--no-reflogs", "--progress", progress=True)
        for commit in {state["baseline"], *(entry["base"] for entry in state["worktrees"].values())}:
            git(self.repo, "cat-file", "-e", commit + "^{commit}")
            if not (self.meta / "baselines" / (commit + ".json")).is_file():
                raise Error(f"Missing baseline manifest: {commit}")
        for name, entry in state["worktrees"].items():
            path = self.workspace(name)
            common = Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
            if common.resolve() != (self.repo / ".git").resolve():
                raise Error(f"WT belongs to another repository: {name}")
        if unquote(svn_api.info(self.config.primary)["url"].rstrip("/")) != unquote(self.config.url):
            raise Error("Primary URL differs from configuration")
        if self.journal.exists():
            raise Error("Pending recovery exists")
        return {"ok": True, "worktrees": len(state["worktrees"])}
