"""run() against a fake gemini-app-run on GEMINI_APP_RUN_BIN.

No live dispatch: the fake never touches Gemini.app or Accessibility.

Run: python3 -B -m unittest discover -s tests -t tests -v
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gemini_core as core  # noqa: E402

FAKE_TASK_ID = "20250101-000000"

FAKE_CLI = '''#!/usr/bin/env python3
"""Fake gemini-app-run for tests: creates a task dir and a valid result.md."""
import argparse
import json
import os
import pathlib
import sys

parser = argparse.ArgumentParser()
parser.add_argument("--dir")
parser.add_argument("--brief")
parser.add_argument("--model")
parser.add_argument("--timeout")
parser.add_argument("--conv-id")
parser.add_argument("--new-chat", action="store_true")
parser.add_argument("--quality-gate", action="store_true")
args = parser.parse_args()

record = os.environ.get("FAKE_GEMINI_RECORD", "")
if record:
    pathlib.Path(record).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")

if args.conv_id and os.environ.get("FAKE_GEMINI_CONV_MISSING") == "1":
    sys.stderr.write(
        f"Error (exit code 18): the original conversation {args.conv_id} was not found "
        "or is unavailable; cannot follow up, dispatch a new one instead.\\n"
    )
    sys.stderr.flush()
    sys.exit(18)

project = pathlib.Path(args.dir)
task_dir = project / ".gemini-task" / "''' + FAKE_TASK_ID + '''"
task_dir.mkdir(parents=True, exist_ok=True)
(task_dir / "brief.md").write_text(
    pathlib.Path(args.brief).read_text(encoding="utf-8"), encoding="utf-8"
)

message = os.environ.get("FAKE_GEMINI_STDERR", "")
if message:
    sys.stderr.write(message + "\\n")
    sys.stderr.flush()

code = int(os.environ.get("FAKE_GEMINI_EXIT", "0") or "0")
if code != 0:
    sys.exit(code)

(task_dir / "result.md").write_text(
    "Status: ok\\n"
    "## Result\\n"
    "Done.\\n"
    "## Changes\\n"
    "None.\\n"
    "## Verification\\n"
    "read 2 files; both matched\\n"
    "## Unfinished\\n"
    "None.\\n"
    "## Handover\\n"
    "None.\\n"
    "\\n"
    "DONE\\n",
    encoding="utf-8",
)
print(str(task_dir / "result.md"))
sys.exit(0)
'''

POOL_BUSY_STDERR = (
    "Dispatch failed (exit code 13): dispatch aborted: 3 consecutive scans found no "
    "usable idle reuse slot (pool_all_busy); stopped retrying."
)


class RunTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pi-gemini-run-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.record = self.root / "argv.json"

        self.fake = self.root / "fake-gemini-app-run"
        self.fake.write_text(FAKE_CLI, encoding="utf-8")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        self.env = {
            "GEMINI_APP_RUN_BIN": str(self.fake),
            "GEMINI_APP_RUN_STATE_DIR": str(self.state_dir),
            "FAKE_GEMINI_RECORD": str(self.record),
        }
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _spec(self, **kwargs):
        params = {"task": "Summarise the notes.", "project_dir": self.project}
        params.update(kwargs)
        return core.TaskSpec(**params)

    def _argv(self):
        return json.loads(self.record.read_text(encoding="utf-8"))

    def test_run_done_returns_the_outcome(self):
        outcome = core.run(self._spec(), timeout_min=15)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(outcome.task_id, FAKE_TASK_ID)
        self.assertEqual(
            outcome.result_path,
            self.project.resolve() / ".gemini-task" / FAKE_TASK_ID / "result.md",
        )
        self.assertIn("Status: ok", outcome.result)
        self.assertIsNotNone(outcome.isolation)
        self.assertTrue(outcome.isolation.dir.is_dir())

    def test_run_passes_the_model_flag_through(self):
        core.run(self._spec(model="Neon"), timeout_min=15)
        argv = self._argv()
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "Neon")

    def test_run_omits_the_model_flag_for_default(self):
        core.run(self._spec(model="default"), timeout_min=15)
        self.assertNotIn("--model", self._argv())

    def test_run_omits_the_model_flag_when_absent(self):
        core.run(self._spec(), timeout_min=15)
        self.assertNotIn("--model", self._argv())

    def test_run_passes_dir_brief_quality_gate_and_timeout(self):
        core.run(self._spec(), timeout_min=7)
        argv = self._argv()
        self.assertEqual(argv[argv.index("--dir") + 1], str(self.project.resolve()))
        self.assertIn("--quality-gate", argv)
        self.assertEqual(argv[argv.index("--timeout") + 1], "7")
        brief = Path(argv[argv.index("--brief") + 1])
        self.assertTrue(brief.name == "brief.md")

    def test_run_streams_stderr_lines_to_on_progress(self):
        os.environ["FAKE_GEMINI_STDERR"] = "queued behind 2 dispatches"
        seen = []
        core.run(self._spec(), timeout_min=15, on_progress=seen.append)
        self.assertIn("queued behind 2 dispatches", seen)

    def test_run_reports_exit_13_pool_all_busy(self):
        os.environ["FAKE_GEMINI_EXIT"] = "13"
        os.environ["FAKE_GEMINI_STDERR"] = POOL_BUSY_STDERR
        outcome = core.run(self._spec(), timeout_min=15)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.exit_code, 13)
        self.assertFalse(outcome.retryable)
        self.assertIn("pool_all_busy", outcome.message)
        self.assertEqual(outcome.task_id, FAKE_TASK_ID)

    def test_run_raises_for_a_missing_task(self):
        with self.assertRaises(ValueError):
            core.run(self._spec(task="   "), timeout_min=15)

    def test_run_raises_for_a_missing_project_dir(self):
        with self.assertRaises(ValueError):
            core.run(core.TaskSpec(task="t", project_dir=None), timeout_min=15)

    def test_run_reports_a_missing_binary(self):
        os.environ["GEMINI_APP_RUN_BIN"] = str(self.root / "does-not-exist")
        outcome = core.run(self._spec(), timeout_min=15)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.exit_code, 127)
        self.assertFalse(outcome.retryable)
        self.assertIn("GEMINI_APP_RUN_BIN", outcome.message)

    def test_run_isolates_a_git_project(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True)
        outcome = core.run(self._spec(), timeout_min=15)
        self.assertEqual(outcome.status, "done")
        self.assertTrue(outcome.isolation.changed)
        self.assertEqual(outcome.isolation.method, "info/exclude")
        exclude = self.project / ".git" / "info" / "exclude"
        self.assertIn(core.ISOLATION_ENTRY, exclude.read_text(encoding="utf-8"))

    def test_run_reads_conv_id_from_task_state(self):
        task_state = self.state_dir / "tasks"
        task_state.mkdir()
        (task_state / f"{FAKE_TASK_ID}-1234.json").write_text(
            json.dumps({"task_id": FAKE_TASK_ID, "conv_id": "conv-abc"}), encoding="utf-8"
        )
        outcome = core.run(self._spec(), timeout_min=15)
        self.assertEqual(outcome.conv_id, "conv-abc")

    def _write_conv_state(self, conv_id="conv-abc"):
        task_state = self.state_dir / "tasks"
        task_state.mkdir(exist_ok=True)
        (task_state / f"{FAKE_TASK_ID}-1234.json").write_text(
            json.dumps({"task_id": FAKE_TASK_ID, "conv_id": conv_id}), encoding="utf-8"
        )

    def test_session_first_call_opens_a_new_chat(self):
        self._write_conv_state("conv-1")
        outcome = core.run(self._spec(session_id="s1"), timeout_min=15)
        argv = self._argv()
        self.assertIn("--new-chat", argv)
        self.assertNotIn("--conv-id", argv)
        self.assertEqual(outcome.chat_action, "new")
        self.assertEqual(outcome.conv_id, "conv-1")
        self.assertEqual(core.session_chat("s1"), "conv-1")

    def test_session_second_call_continues_the_same_chat(self):
        core.remember_session_chat("s1", "conv-1")
        self._write_conv_state("conv-1")
        outcome = core.run(self._spec(session_id="s1"), timeout_min=15)
        argv = self._argv()
        self.assertEqual(argv[argv.index("--conv-id") + 1], "conv-1")
        self.assertNotIn("--new-chat", argv)
        self.assertEqual(outcome.chat_action, "reused")

    def test_new_chat_opens_a_fresh_chat_and_rebinds_the_session(self):
        core.remember_session_chat("s1", "conv-1")
        self._write_conv_state("conv-2")
        outcome = core.run(self._spec(session_id="s1", new_chat=True), timeout_min=15)
        argv = self._argv()
        self.assertIn("--new-chat", argv)
        self.assertNotIn("--conv-id", argv)
        self.assertEqual(outcome.chat_action, "new")
        self.assertEqual(core.session_chat("s1"), "conv-2")

    def test_no_session_uses_neither_chat_flag(self):
        outcome = core.run(self._spec(), timeout_min=15)
        argv = self._argv()
        self.assertNotIn("--new-chat", argv)
        self.assertNotIn("--conv-id", argv)
        self.assertEqual(outcome.chat_action, "")

    def test_missing_session_chat_is_forgotten_and_replaced_once(self):
        core.remember_session_chat("s1", "conv-gone")
        self._write_conv_state("conv-2")
        os.environ["FAKE_GEMINI_CONV_MISSING"] = "1"
        outcome = core.run(self._spec(session_id="s1"), timeout_min=15)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.chat_action, "new")
        argv = self._argv()
        self.assertIn("--new-chat", argv)
        self.assertEqual(core.session_chat("s1"), "conv-2")

    def test_exit_18_still_running_waits_then_reports(self):
        core.remember_session_chat("s1", "conv-1")
        os.environ["FAKE_GEMINI_EXIT"] = "18"
        os.environ["FAKE_GEMINI_STDERR"] = (
            "Error (exit code 18): the original conversation conv-1 is still running; "
            "cannot follow up, dispatch a new one instead."
        )
        progress = []
        with mock.patch.object(core, "CONV_BUSY_WAIT_SEC", 0), mock.patch.object(
            core, "CONV_BUSY_RETRIES", 1
        ):
            outcome = core.run(self._spec(session_id="s1"), timeout_min=15, on_progress=progress.append)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.exit_code, 18)
        self.assertTrue(outcome.retryable)
        self.assertIn("new_chat", outcome.message)
        self.assertTrue(any("still finishing" in line for line in progress), progress)
        self.assertEqual(core.session_chat("s1"), "conv-1")

    def test_result_path_is_taken_from_the_last_stdout_line(self):
        # gemini-app-run's success contract: stdout's last line is the absolute
        # result.md path (docs/reference.md). run() prefers it over the scan.
        expected = self.project / ".gemini-task" / FAKE_TASK_ID / "result.md"
        self.assertEqual(core._result_path_from_stdout(f"noise\n{expected}\n"), expected)
        self.assertIsNone(core._result_path_from_stdout("noise\nnot-a-result-path\n"))
        self.assertIsNone(core._result_path_from_stdout("relative/result.md\n"))
        self.assertIsNone(core._result_path_from_stdout(""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
