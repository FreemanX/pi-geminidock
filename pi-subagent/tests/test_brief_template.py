"""The brief template satisfies the real gemini-app-run hand-back check.

The gate is loaded by path from this repository's gemini-app-run (the pattern of
test_gemini_app_run.py:4635), so the template cannot drift from the parser that
actually judges result.md. A checkout without that file falls back to the
installed copy.

Run: python3 -B -m unittest discover -s tests -t tests -v
"""

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gemini_core as core  # noqa: E402

# Prefer the copy in this repository so the template is judged by the parser that
# ships with it; fall back to the installed copy for a checkout that lacks it.
# Deliberately not GEMINI_APP_RUN_BIN: the fake-CLI tests use that variable.
_REPO_BIN = Path(__file__).resolve().parent.parent.parent / "gemini-app-run"
QUALITY_GATE_BIN = (
    os.environ.get("PI_GEMINI_QUALITY_GATE_BIN", "").strip()
    or (str(_REPO_BIN) if _REPO_BIN.is_file() else "")
    or os.path.expanduser("~/.local/share/geminidock/gemini-app-run")
)

RESULT_WITH_NUMBER = (
    "Status: ok\n"
    "## Result\n"
    "Done.\n"
    "## Changes\n"
    "None.\n"
    "## Verification\n"
    "read 3 files; all 3 matched\n"
    "## Unfinished\n"
    "None.\n"
    "## Handover\n"
    "None.\n"
    "\n"
    "DONE\n"
)


def _load_quality_gate_module():
    bin_path = Path(QUALITY_GATE_BIN)
    if not bin_path.is_file():
        return None
    loader = importlib.machinery.SourceFileLoader("gemini_app_run_quality_under_test", str(bin_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class BriefTemplateGateTest(unittest.TestCase):
    """Positive and negative cases for the template's synthetic result.md."""

    @classmethod
    def setUpClass(cls):
        cls.gate = _load_quality_gate_module()
        if cls.gate is None:
            raise unittest.SkipTest(f"gemini-app-run not found at {QUALITY_GATE_BIN}")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pi-gemini-template-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()

    def _write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def _brief_for(self, deliverable=""):
        spec = core.TaskSpec(
            task="Summarise the notes in the project and report the file count.",
            project_dir=self.project,
            deliverable=deliverable,
        )
        return self._write("brief.md", core.build_brief(spec))

    def _result(self, text):
        return self._write("result.md", text)

    def _check(self, result_text, brief_path):
        return self.gate.check_result_quality(self._result(result_text), brief_path, self.project)

    def test_default_acceptance_passes(self):
        ok, issues = self._check(RESULT_WITH_NUMBER, self._brief_for())
        self.assertTrue(ok, issues)
        self.assertEqual(issues, [])

    def test_named_file_acceptance_passes(self):
        (self.project / "report.md").write_text("content", encoding="utf-8")
        brief = self._brief_for("- The file `report.md` exists in the project root.\n- pytest passes.")
        ok, issues = self._check(RESULT_WITH_NUMBER, brief)
        self.assertTrue(ok, issues)

    def test_default_acceptance_does_not_demand_a_number(self):
        # The default acceptance must not match the gate's test keyword, or a
        # digit becomes mandatory in Verification (design section 4.1).
        brief = self._brief_for()
        result = RESULT_WITH_NUMBER.replace("read 3 files; all 3 matched", "ran the checks; all matched")
        ok, issues = self._check(result, brief)
        self.assertTrue(ok, issues)

    def test_dropped_section_fails(self):
        result = RESULT_WITH_NUMBER.replace("## Unfinished\nNone.\n", "")
        ok, issues = self._check(result, self._brief_for())
        self.assertFalse(ok)
        self.assertTrue(issues[0].startswith("missing required sections:"), issues)

    def test_bad_status_line_fails(self):
        result = RESULT_WITH_NUMBER.replace("Status: ok", "Status: maybe")
        ok, issues = self._check(result, self._brief_for())
        self.assertFalse(ok)
        self.assertIn("missing the required status", issues[0])

    def test_missing_acceptance_file_fails(self):
        brief = self._brief_for("- The file `missing.md` exists in the project root.")
        ok, issues = self._check(RESULT_WITH_NUMBER, brief)
        self.assertFalse(ok)
        self.assertIn("does not exist", issues[0])

    def test_test_keyword_without_number_fails(self):
        brief = self._brief_for("- pytest passes on the whole project.")
        result = RESULT_WITH_NUMBER.replace("read 3 files; all 3 matched", "ran the tests; all matched")
        ok, issues = self._check(result, brief)
        self.assertFalse(ok)
        self.assertIn("lacks concrete numeric", issues[0])

    def test_last_line_must_be_done(self):
        result = self._result(RESULT_WITH_NUMBER)
        ok, detail = self.gate.check_result_done(result)
        self.assertTrue(ok, detail)

        unfinished = self._result(RESULT_WITH_NUMBER.replace("DONE\n", "not yet\n"))
        ok, detail = self.gate.check_result_done(unfinished)
        self.assertFalse(ok)
        self.assertIn("not finished yet", detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
