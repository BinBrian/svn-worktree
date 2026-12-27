import os
from pathlib import Path
import tempfile
import unittest

from svnwt.worktree import create
from svnwt.maintenance import initialize
from svnwt.state import read_state
from svnwt.config import Config, Project
from svnwt.process import run, svn
from svnwt import svn as svn_api


def snapshot(root):
    result = {}
    for parent, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if name not in {".svn", ".git"}]
        for name in files:
            if name in {".svn", ".git"}:
                continue
            path = Path(parent) / name
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


class SvnwtTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="svnwt-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Isolate developer commits from personal hooks, signing and identity settings.
        from unittest.mock import patch
        home = patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root),
                                      "XDG_CONFIG_HOME": str(self.root / "config")})
        home.start()
        self.addCleanup(home.stop)
        (self.root / ".gitconfig").write_text(
            "[user]\n    name = Test Operator\n    email = operator@example.test\n", encoding="utf-8",
        )
        os.environ["SVNWT_SVN_CONFIG_DIR"] = "NUL" if os.name == "nt" else str(self.root / "svn-config")
        repository = self.root / "repository"
        external = self.root / "external"
        run(["svnadmin", "create", repository])
        run(["svnadmin", "create", external])
        self.url = repository.as_uri() + "/trunk"
        self.external_url = external.as_uri() + "/trunk"
        svn(self.root, "mkdir", self.url, "-m", "create trunk")
        svn(self.root, "mkdir", self.external_url, "-m", "create external trunk")
        svn(self.root, "checkout", self.external_url, "external-seed")
        external_seed = self.root / "external-seed"
        (external_seed / "lib.txt").write_bytes(b"lib v1\n")
        svn(external_seed, "add", "lib.txt")
        svn(external_seed, "commit", "-m", "external content")
        svn(self.root, "checkout", self.url, "seed")
        self.seed = self.root / "seed"
        (self.seed / "app.txt").write_bytes(b"first\nsecond\nthird\n")
        (self.seed / "remove.txt").write_bytes(b"remove me\n")
        (self.seed / "binary.dat").write_bytes(b"\0\1\2")
        svn(self.seed, "add", "app.txt", "remove.txt", "binary.dat")
        definitions = f"{self.external_url} libs\n-r 2 {self.external_url} fixed\n"
        svn(self.seed, "propset", "svn:externals", definitions, ".")
        svn(self.seed, "commit", "-m", "main content and external definitions")
        # SVN may spell URI characters differently from Path.as_uri() (e.g. ! vs %21).
        seed_info = svn_api.info(self.seed)
        self.url = seed_info["url"]
        self.repo_uuid = seed_info["repository_uuid"]
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.svn_path = self.project_root / "checkout"
        self.project = Project(
            Config.build(self.project_root, self.url, self.repo_uuid, "checkout")
        )

    def checkout_svn(self):
        if not self.svn_path.exists():
            svn(self.root, "checkout", self.url, str(self.svn_path))
        return self.svn_path

    def initialize(self):
        self.checkout_svn()
        initialize(self.project)
        create(self.project, "a")
        return read_state(self.project).workspace("a")
