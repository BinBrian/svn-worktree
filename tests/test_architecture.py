"""Keep low-level imports independent of project operations."""
import subprocess
import sys
import unittest


class ImportBoundaryTests(unittest.TestCase):
    def test_imports_do_not_pull_in_unrelated_operations(self):
        lifecycle = {"baseline", "worktree", "state", "locks", "maintenance", "exchange"}
        for module, forbidden in (
            ("delta", lifecycle),
            ("git_apply", lifecycle | {"svn_merge", "svn_plan"}),
            ("svn_plan", lifecycle | {"svn_merge", "git_apply"}),
            ("locks", {"state", "worktree", "baseline"}),
            ("baseline", {"maintenance", "worktree", "exchange"}),
        ):
            with self.subTest(module=module):
                # A fresh interpreter includes transitive dependencies without test-runner imports.
                command = f"import sys, svnwt.{module}; print(*sys.modules)"
                loaded = subprocess.check_output([sys.executable, "-c", command], text=True).split()
                self.assertFalse({f"svnwt.{name}" for name in forbidden}.intersection(loaded))
