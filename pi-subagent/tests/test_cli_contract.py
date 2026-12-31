"""The pi-gemini CLI contract, tested against a fake gemini-app-run.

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

CLI = Path(__file__).resolve().parent.parent / "pi-gemini"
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

OUTCOME_KEYS = {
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
}


class CliContractTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pi-gemini-cli-")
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

        self.env = dict(os.environ)
        self.env.update(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "GEMINI_APP_RUN_BIN": str(self.fake),
                "GEMINI_APP_RUN_STATE_DIR": str(self.state_dir),
                "FAKE_GEMINI_RECORD": str(self.record),
            }
        )

    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(CLI)] + list(args),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=120,
        )

    def _json(self, completed):
        return json.loads(completed.stdout.strip().splitlines()[-1])

    def test_run_json_emits_the_outcome_contract(self):
        completed = self._run_cli("run", "--json", "--dir", str(self.project), "--task", "Summarise the notes.")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = self._json(completed)
        self.assertEqual(set(payload), OUTCOME_KEYS)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["task_id"], FAKE_TASK_ID)
        self.assertFalse(payload["retryable"])
        self.assertTrue(payload["result_path"].endswith("result.md"))
        self.assertIn("Status: ok", payload["result"])
        self.assertIsInstance(payload["isolation"], dict)
        self.assertTrue(payload["isolation"]["dir"].endswith(".gemini-task"))

    def test_run_exit_code_mirrors_gemini_app_run(self):
        self.env["FAKE_GEMINI_EXIT"] = "13"
        self.env["FAKE_GEMINI_STDERR"] = POOL_BUSY_STDERR
        completed = self._run_cli("run", "--json", "--dir", str(self.project), "--task", "t")
        self.assertEqual(completed.returncode, 13, completed.stderr)
        payload = self._json(completed)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["exit_code"], 13)
        self.assertFalse(payload["retryable"])
        self.assertIn("pool_all_busy", payload["message"])

    def test_run_omits_model_for_default(self):
        self._run_cli("run", "--json", "--dir", str(self.project), "--task", "t", "--model", "default")
        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertNotIn("--model", argv)

    def test_run_passes_an_explicit_model(self):
        self._run_cli("run", "--json", "--dir", str(self.project), "--task", "t", "--model", "Neon")
        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--model") + 1], "Neon")

    def test_run_passes_session_id_and_new_chat(self):
        tasks = self.state_dir / "tasks"
        tasks.mkdir()
        (tasks / f"{FAKE_TASK_ID}-1.json").write_text(
            json.dumps({"task_id": FAKE_TASK_ID, "conv_id": "conv-9"}), encoding="utf-8"
        )
        completed = self._run_cli(
            "run", "--json", "--dir", str(self.project), "--task", "t",
            "--session-id", "session-1", "--new-chat",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertIn("--new-chat", argv)
        payload = self._json(completed)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["chat_action"], "new")
        self.assertEqual(payload["conv_id"], "conv-9")
        # The session is bound to the conv the task state reported.
        store = json.loads((self.state_dir / "pi_sessions.json").read_text(encoding="utf-8"))
        chats = store["sessions"]["session-1"]["chats"]
        self.assertEqual(chats[0]["conv_id"], "conv-9")

    def test_run_passes_chat_and_edits(self):
        completed = self._run_cli(
            "run", "--json", "--dir", str(self.project), "--task", "t",
            "--session-id", "s1", "--chat", "conv-7", "--edits",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--conv-id") + 1], "conv-7")
        brief = (self.project / ".gemini-task" / FAKE_TASK_ID / "brief.md").read_text(encoding="utf-8")
        self.assertIn("You may change files in the project", brief)

    def test_run_forwards_paths_and_deliverable_into_the_brief(self):
        self._run_cli(
            "run",
            "--json",
            "--dir",
            str(self.project),
            "--task",
            "t",
            "--deliverable",
            "- The file `report.md` exists.",
            "--path",
            "docs",
        )
        # The core's brief temp file is gone once run() returns; the fake copies
        # it into the task directory, which is what the caller can inspect.
        brief = (self.project / ".gemini-task" / FAKE_TASK_ID / "brief.md").read_text(encoding="utf-8")
        self.assertIn("- The file `report.md` exists.", brief)
        self.assertIn("docs", brief)

    def test_isolate_json_on_a_repo(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True)
        completed = self._run_cli("isolate", "--json", "--dir", str(self.project))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = self._json(completed)
        self.assertEqual(payload["method"], "info/exclude")
        self.assertTrue(payload["changed"])
        self.assertEqual(payload["repo"], str(self.project.resolve()))

    def test_isolate_json_outside_a_repo(self):
        completed = self._run_cli("isolate", "--json", "--dir", str(self.project))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = self._json(completed)
        self.assertEqual(payload["method"], "none")
        self.assertIsNone(payload["repo"])
        self.assertFalse(payload["changed"])

    def test_status_json_reads_task_state(self):
        tasks = self.state_dir / "tasks"
        tasks.mkdir()
        (tasks / f"{FAKE_TASK_ID}-1.json").write_text(
            json.dumps({"task_id": FAKE_TASK_ID, "status": "done", "dir": str(self.project)}),
            encoding="utf-8",
        )
        completed = self._run_cli("status", "--json", "--all")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        records = self._json(completed)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], FAKE_TASK_ID)

    def test_status_task_id_filters(self):
        tasks = self.state_dir / "tasks"
        tasks.mkdir()
        for task_id in (FAKE_TASK_ID, "20250102-000000"):
            (tasks / f"{task_id}-1.json").write_text(
                json.dumps({"task_id": task_id, "status": "done"}), encoding="utf-8"
            )
        completed = self._run_cli("status", "--json", "--task-id", "20250102-000000")
        records = self._json(completed)
        self.assertEqual([record["task_id"] for record in records], ["20250102-000000"])

    def test_run_requires_dir_and_task(self):
        completed = self._run_cli("run", "--json", "--task", "t")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("--dir", completed.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
