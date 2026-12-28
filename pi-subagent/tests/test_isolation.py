"""ensure_isolation: idempotency, the trailing-slash trap, non-repo safety.

Run: python3 -B -m unittest discover -s tests -t tests -v
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gemini_core as core  # noqa: E402

GIT = shutil.which("git")


def _git(project_dir, args):
    return subprocess.run(
        ["git", "-C", str(project_dir)] + args,
        capture_output=True,
        text=True,
        timeout=15,
    )


def _exclude_lines(repo):
    path = repo / ".git" / "info" / "exclude"
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line == core.ISOLATION_ENTRY]


@unittest.skipIf(GIT is None, "git is not installed")
class IsolationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pi-gemini-isolation-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _repo(self, name="repo"):
        repo = self.root / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        return repo

    def test_skips_a_non_repo_without_failing(self):
        plain = self.root / "plain"
        plain.mkdir()
        result = core.ensure_isolation(plain)
        self.assertIsNone(result.repo)
        self.assertFalse(result.changed)
        self.assertFalse(result.ignored_before)
        self.assertEqual(result.method, "none")
        self.assertTrue((plain / ".gemini-task").is_dir())

    def test_adds_the_entry_and_is_idempotent(self):
        repo = self._repo()
        first = core.ensure_isolation(repo)
        self.assertEqual(first.repo, repo.resolve())
        self.assertFalse(first.ignored_before)
        self.assertTrue(first.changed)
        self.assertEqual(first.method, "info/exclude")
        self.assertEqual(_exclude_lines(repo), [core.ISOLATION_ENTRY])

        second = core.ensure_isolation(repo)
        self.assertTrue(second.ignored_before)
        self.assertFalse(second.changed)
        self.assertEqual(second.method, "none")
        self.assertEqual(_exclude_lines(repo), [core.ISOLATION_ENTRY])

    def test_trailing_slash_trap_and_second_call_noop(self):
        repo = self._repo()
        core.ensure_isolation(repo)
        self.assertEqual(_exclude_lines(repo), [core.ISOLATION_ENTRY])

        # The trap: with the directory absent, the directory-only rule makes
        # check-ignore disagree with itself (design section 5.1).
        (repo / ".gemini-task").rmdir()
        without_slash = _git(repo, ["check-ignore", "-q", ".gemini-task"])
        with_slash = _git(repo, ["check-ignore", "-q", core.ISOLATION_ENTRY])
        self.assertNotEqual(without_slash.returncode, 0, "expected 'not ignored' without the trailing slash")
        self.assertEqual(with_slash.returncode, 0, "expected 'ignored' with the trailing slash")
        # The hook's own test must agree with git's trailing-slash answer, so a
        # hook that dropped the slash would append a duplicate here.
        self.assertTrue(core._is_ignored(repo))

        # The hook must still no-op: it always checks with the trailing slash,
        # so it never appends a duplicate.
        again = core.ensure_isolation(repo)
        self.assertTrue(again.ignored_before)
        self.assertFalse(again.changed)
        self.assertEqual(_exclude_lines(repo), [core.ISOLATION_ENTRY])

    def test_noops_when_already_ignored(self):
        repo = self._repo()
        exclude = repo / ".git" / "info" / "exclude"
        exclude.write_text(core.ISOLATION_ENTRY + "\n", encoding="utf-8")
        (repo / ".gemini-task").mkdir()

        result = core.ensure_isolation(repo)
        self.assertTrue(result.ignored_before)
        self.assertFalse(result.changed)
        self.assertEqual(result.method, "none")
        self.assertEqual(_exclude_lines(repo), [core.ISOLATION_ENTRY])

    def test_tracked_appends_to_gitignore(self):
        repo = self._repo()
        result = core.ensure_isolation(repo, tracked=True)
        self.assertTrue(result.changed)
        self.assertEqual(result.method, "gitignore")
        gitignore = repo / ".gitignore"
        self.assertEqual(gitignore.read_text(encoding="utf-8").splitlines(), [core.ISOLATION_ENTRY])

        again = core.ensure_isolation(repo, tracked=True)
        self.assertTrue(again.ignored_before)
        self.assertFalse(again.changed)

    def test_a_subdirectory_uses_the_shared_repo_exclude(self):
        repo = self._repo()
        sub = repo / "sub"
        sub.mkdir()
        result = core.ensure_isolation(sub)
        self.assertEqual(result.method, "info/exclude")
        self.assertTrue(result.changed)
        self.assertTrue((sub / ".gemini-task").is_dir())
        self.assertEqual(_exclude_lines(repo), [core.ISOLATION_ENTRY])

        again = core.ensure_isolation(sub)
        self.assertTrue(again.ignored_before)
        self.assertFalse(again.changed)
        self.assertEqual(_exclude_lines(repo), [core.ISOLATION_ENTRY])

    def test_entry_without_trailing_newline_is_not_glued(self):
        repo = self._repo()
        exclude = repo / ".git" / "info" / "exclude"
        exclude.write_text("# no trailing newline here", encoding="utf-8")
        core.ensure_isolation(repo)
        lines = exclude.read_text(encoding="utf-8").splitlines()
        self.assertIn("# no trailing newline here", lines)
        self.assertIn(core.ISOLATION_ENTRY, lines)


if __name__ == "__main__":
    unittest.main(verbosity=2)
