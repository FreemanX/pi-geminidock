"""Unit tests for the pure parts of gemini_core: brief, model, exit mapping.

Run: python3 -B -m unittest discover -s tests -t tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gemini_core as core  # noqa: E402

QUALITY_GATE_BIN = os.path.expanduser("~/.local/share/geminidock/gemini-app-run")

PARTIAL_RESULT = (
    "Status: partial\n"
    "## Result\n"
    "Half done.\n"
    "## Changes\nNone.\n"
    "## Verification\nread 2 files\n"
    "## Unfinished\nrest\n"
    "## Handover\nnone\n"
)

# The six stderr shapes gemini-app-run emits with exit 13, verbatim from its
# eprint sites.
EXIT_13_STDERR = {
    "folder not linked": (
        "Dispatch failed (exit code 13): Target directory /tmp/x is not inside any "
        "linked parent directory (0 linked)."
    ),
    "pool all busy": (
        "Dispatch failed (exit code 13): dispatch aborted: 3 consecutive scans found "
        "no usable idle reuse slot (pool_all_busy); stopped retrying to avoid repeatedly "
        "switching the sidebar."
    ),
    "dispatch lock timeout": (
        "Dispatch failed (exit code 13): timed out waiting for the dispatch lock "
        "(over 480.0s without a conversation)"
    ),
    "dispatch phase timeout": (
        "Dispatch failed (exit code 13): dispatch phase timed out (over 480.0s without "
        "a conversation)"
    ),
    "app closed": (
        "Dispatch failed (exit code 13): Gemini.app was manually closed; stopping "
        "dispatch retries instead of force-launching it."
    ),
    "signal before dispatch": (
        "signal 15 received before dispatch started; exit 13 so the caller can retry "
        "or fall back (task 20250101-000000)"
    ),
    # Captured from a real dispatch on 2026-12-28 (ax_helper.swift:1822); the mount
    # path is replaced with a placeholder here.
    "empty pool": (
        "Dispatch failed (exit code 13): No idle reusable conversation mounted on "
        "$HOME/Projects was found (0 busy). To avoid ConnectedFolderNSMenu "
        "popping up and stealing focus, dispatch forbids popup slot-building by "
        "default; first run `gemini-app-run prepare-pool --dir "
        "$HOME/Projects` once to pre-create conversation slots, or pass "
        "`--allow-folder-menu` explicitly."
    ),
}


class SelectModelTest(unittest.TestCase):
    def test_absent_and_default_omit_the_flag(self):
        self.assertEqual(core.select_model(None), "")
        self.assertEqual(core.select_model(""), "")
        self.assertEqual(core.select_model("   "), "")
        self.assertEqual(core.select_model("default"), "")
        self.assertEqual(core.select_model("DEFAULT"), "")

    def test_explicit_name_passes_through(self):
        self.assertEqual(core.select_model("Neon"), "Neon")
        self.assertEqual(core.select_model("  Hydrogen  "), "Hydrogen")


class BuildBriefTest(unittest.TestCase):
    def test_placeholders_are_filled(self):
        spec = core.TaskSpec(
            task="Count the markdown files.",
            project_dir=Path("/tmp/example-project"),
            deliverable="- The file `summary.md` exists.",
            paths=["docs", "README.md"],
            instructions="Answer in English.",
        )
        brief = core.build_brief(spec)
        self.assertIn("Count the markdown files.", brief)
        self.assertIn("/tmp/example-project", brief)
        self.assertIn("docs, README.md", brief)
        self.assertIn("Answer in English.", brief)
        self.assertIn("- The file `summary.md` exists.", brief)
        self.assertNotIn("<task>", brief)
        self.assertNotIn("<project_dir>", brief)
        self.assertNotIn("<paths>", brief)
        self.assertNotIn("<instructions>", brief)
        self.assertNotIn("<acceptance>", brief)

    def test_empty_deliverable_uses_the_safe_default(self):
        brief = core.build_brief(core.TaskSpec(task="t", project_dir=Path("/tmp/p")))
        self.assertIn(core.DEFAULT_ACCEPTANCE, brief)
        # The default acceptance must not name a file or trip the test keyword.
        self.assertNotIn("`", core.DEFAULT_ACCEPTANCE)
        # The gate must not ask for a number for this acceptance; proven
        # behaviorally in tests/test_brief_template.py.

    def test_empty_paths_and_instructions_get_defaults(self):
        brief = core.build_brief(core.TaskSpec(task="t", project_dir=Path("/tmp/p")))
        # Empty paths fall back to the project directory itself.
        self.assertIn("keep to /tmp/p", brief)
        # Empty instructions leave no placeholder and no gap of blank lines.
        self.assertNotIn("<instructions>", brief)
        self.assertNotIn("\n\n\n", brief)

    def test_brief_starts_with_the_task_not_a_header(self):
        # The brief should read like a note to a person, not a form: the task
        # comes first, with no boilerplate above it.
        brief = core.build_brief(
            core.TaskSpec(task="Look over the draft and tighten it.", project_dir=Path("/tmp/p"))
        )
        self.assertTrue(brief.startswith("Look over the draft and tighten it."))
        for header in ("Gemini task brief", "## Task", "## Working rules", "## Output contract"):
            self.assertNotIn(header, brief)

    def test_task_text_is_not_re_substituted(self):
        brief = core.build_brief(
            core.TaskSpec(task="literal <acceptance> marker", project_dir=Path("/tmp/p"))
        )
        self.assertIn("literal <acceptance> marker", brief)
        self.assertIn(core.DEFAULT_ACCEPTANCE, brief)


class ClassifyExitTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pi-gemini-classify-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_documented_codes(self):
        rows = {
            0: ("done", False),
            2: ("error", False),
            10: ("error", False),
            11: ("error", False),
            12: ("error", True),
            16: ("partial", True),
            17: ("blocked", True),
            124: ("partial", True),
            130: ("error", True),
        }
        for code, (status, retryable) in rows.items():
            with self.subTest(code=code):
                outcome = core.classify_exit(code, "stderr text", None)
                self.assertEqual(outcome.status, status)
                self.assertEqual(outcome.retryable, retryable)
                self.assertEqual(outcome.exit_code, code)
                self.assertTrue(outcome.message)

    def test_exit_11_splits_on_a_locked_screen(self):
        # A locked Mac is retryable once unlocked; a missing app is not (design section 7).
        locked = (
            "could not read the Gemini main window (macOS is currently under a real "
            "password lock, keybag_lock_state=1, automatic wake was skipped; "
            "unlock the screen and retry)"
        )
        outcome = core.classify_exit(11, locked, None)
        self.assertEqual(outcome.status, "error")
        self.assertTrue(outcome.retryable)
        self.assertIn("locked", outcome.message)
        self.assertIn("unlock", outcome.message)

        missing = core.classify_exit(11, "Gemini.app is not running", None)
        self.assertFalse(missing.retryable)
        self.assertIn("Gemini.app", missing.message)

    def test_partial_codes_read_the_partial_result(self):
        task_dir = self.root / "task"
        task_dir.mkdir()
        (task_dir / "result.md").write_text(PARTIAL_RESULT, encoding="utf-8")
        for code in (16, 124):
            with self.subTest(code=code):
                outcome = core.classify_exit(code, "", task_dir)
                self.assertEqual(outcome.result_path, task_dir / "result.md")
                self.assertIn("Half done.", outcome.result)

    def test_error_codes_do_not_attach_a_result(self):
        task_dir = self.root / "task"
        task_dir.mkdir()
        (task_dir / "result.md").write_text(PARTIAL_RESULT, encoding="utf-8")
        outcome = core.classify_exit(12, "", task_dir)
        self.assertIsNone(outcome.result_path)
        self.assertEqual(outcome.result, "")

    def test_done_reads_the_result(self):
        task_dir = self.root / "task"
        task_dir.mkdir()
        (task_dir / "result.md").write_text(PARTIAL_RESULT, encoding="utf-8")
        outcome = core.classify_exit(0, "", task_dir)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.result_path, task_dir / "result.md")

    def test_seven_distinct_exit_13_causes(self):
        expected = {
            "folder not linked": ("Connected Folders", False),
            "pool all busy": ("prepare-pool", False),
            "empty pool": ("no free conversation slot", False),
            "dispatch lock timeout": ("dispatch lock", True),
            "dispatch phase timeout": ("dispatch phase", True),
            "app closed": ("reopen", False),
            "signal before dispatch": ("signal", True),
        }
        messages = []
        for cause, stderr in EXIT_13_STDERR.items():
            with self.subTest(cause=cause):
                outcome = core.classify_exit(13, stderr, None)
                self.assertEqual(outcome.exit_code, 13)
                self.assertEqual(outcome.status, "error")
                self.assertNotIn("unexpected exit code", outcome.message)
                needle, retryable = expected[cause]
                self.assertIn(needle, outcome.message)
                self.assertEqual(outcome.retryable, retryable)
                messages.append(outcome.message)
        self.assertEqual(len(set(messages)), 7, "each exit-13 cause needs its own message")

    def test_pool_all_busy_names_its_fix(self):
        outcome = core.classify_exit(13, EXIT_13_STDERR["pool all busy"], None)
        self.assertIn("pool_all_busy", outcome.message)
        self.assertIn("prepare-pool", outcome.message)

    def test_unknown_exit_13_falls_back(self):
        outcome = core.classify_exit(13, "Dispatch failed (exit code 13): dispatch did not get a conv_id", None)
        self.assertEqual(outcome.status, "error")
        self.assertFalse(outcome.retryable)
        self.assertIn("conv_id", outcome.message)

    def test_undocumented_code_is_an_error(self):
        outcome = core.classify_exit(99, "boom", None)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.exit_code, 99)
        self.assertFalse(outcome.retryable)
        self.assertIn("99", outcome.message)


class SerializationTest(unittest.TestCase):
    def test_outcome_round_trips_through_json(self):
        isolation = core.IsolationResult(
            dir=Path("/tmp/p/.gemini-task"),
            repo=Path("/tmp/p"),
            ignored_before=False,
            changed=True,
            method="info/exclude",
        )
        outcome = core.Outcome(
            status="done",
            task_id="20250101-000000",
            conv_id="abc",
            result_path=Path("/tmp/p/.gemini-task/20250101-000000/result.md"),
            result="Status: ok\n",
            exit_code=0,
            message="ok",
            retryable=False,
            isolation=isolation,
        )
        payload = json.loads(json.dumps(outcome.to_dict()))
        self.assertEqual(
            set(payload),
            {
                "status",
                "task_id",
                "conv_id",
                "result_path",
                "result",
                "exit_code",
                "message",
                "retryable",
                "isolation",
                "chat_action",
            },
        )
        self.assertEqual(payload["isolation"]["method"], "info/exclude")
        self.assertEqual(payload["result_path"], str(outcome.result_path))

    def test_empty_outcome_serializes_nulls(self):
        payload = core.Outcome(status="error").to_dict()
        self.assertIsNone(payload["result_path"])
        self.assertIsNone(payload["isolation"])


class ParseResultTest(unittest.TestCase):
    def test_parse_result_uses_the_real_gate(self):
        if not Path(QUALITY_GATE_BIN).is_file():
            self.skipTest(f"gemini-app-run not found at {QUALITY_GATE_BIN}")
        with tempfile.TemporaryDirectory(prefix="pi-gemini-parse-") as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            brief = root / "brief.md"
            brief.write_text(
                core.build_brief(core.TaskSpec(task="t", project_dir=project)),
                encoding="utf-8",
            )
            result = root / "result.md"
            result.write_text(
                "Status: ok\n## Result\ndone\n## Changes\nnone\n"
                "## Verification\nread 2 files\n## Unfinished\nnone\n## Handover\nnone\n\nDONE\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GEMINI_APP_RUN_BIN": QUALITY_GATE_BIN}):
                ok, issues = core.parse_result(result, brief, project)
            self.assertTrue(ok, issues)
            self.assertEqual(issues, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
