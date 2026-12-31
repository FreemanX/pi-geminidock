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

if args.conv_id and os.environ.get("FAKE_GEMINI_CONV_MISSING") == args.conv_id:
    sys.stderr.write(
        f"Error (exit code 18): the original conversation {args.conv_id} was not found "
        "or is unavailable; cannot follow up, dispatch a new one instead.\\n"
    )
    sys.stderr.flush()
    sys.exit(18)

if args.conv_id and os.environ.get("FAKE_GEMINI_CONV_BUSY") == args.conv_id:
    sys.stderr.write(
        f"Error (exit code 18): the original conversation {args.conv_id} is still running; "
        "cannot follow up, dispatch a new one instead.\\n"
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

    def test_dispatch_env_does_not_restart_the_app_on_uptime(self):
        self.assertEqual(
            core._dispatch_env()["GEMINI_APP_MAX_UPTIME_SECS"], core.NO_PROACTIVE_RESTART_UPTIME_SECS
        )
        os.environ["GEMINI_APP_MAX_UPTIME_SECS"] = "3600"
        self.assertEqual(core._dispatch_env()["GEMINI_APP_MAX_UPTIME_SECS"], "3600")

    def test_run_reports_exit_17_as_blocked_on_a_confirmation_card(self):
        os.environ["FAKE_GEMINI_EXIT"] = "17"
        os.environ["FAKE_GEMINI_STDERR"] = "Error (exit code 17): the Gemini App conversation is waiting for confirmation"
        outcome = core.run(self._spec(), timeout_min=15)
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.exit_code, 17)
        self.assertTrue(outcome.retryable)
        self.assertIn("confirmation", outcome.message)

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

    def _seed_chats(self, *entries):
        """Write the session store directly: each entry is (conv_id, busy_pid)."""
        store = {
            "sessions": {
                "s1": {
                    "chats": [
                        {"conv_id": conv_id, "updated": 0, "busy_pid": pid}
                        for conv_id, pid in entries
                    ]
                }
            }
        }
        (self.state_dir / "pi_sessions.json").write_text(json.dumps(store), encoding="utf-8")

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

    def test_new_chat_opens_a_fresh_chat_and_keeps_the_old_one(self):
        core.remember_session_chat("s1", "conv-1")
        self._write_conv_state("conv-2")
        outcome = core.run(self._spec(session_id="s1", new_chat=True), timeout_min=15)
        argv = self._argv()
        self.assertIn("--new-chat", argv)
        self.assertNotIn("--conv-id", argv)
        self.assertEqual(outcome.chat_action, "new")
        self.assertEqual(core.session_chats("s1"), ["conv-2", "conv-1"])

    def test_a_busy_chat_is_skipped_for_an_idle_one(self):
        self._seed_chats(("conv-1", os.getpid()), ("conv-2", 0))
        self._write_conv_state("conv-2")
        outcome = core.run(self._spec(session_id="s1"), timeout_min=15)
        argv = self._argv()
        self.assertEqual(argv[argv.index("--conv-id") + 1], "conv-2")
        self.assertEqual(outcome.chat_action, "reused")

    def test_parallel_call_opens_a_new_chat_when_all_chats_are_busy(self):
        self._seed_chats(("conv-1", os.getpid()))
        self._write_conv_state("conv-2")
        outcome = core.run(self._spec(session_id="s1"), timeout_min=15)
        argv = self._argv()
        self.assertIn("--new-chat", argv)
        self.assertNotIn("--conv-id", argv)
        self.assertEqual(outcome.chat_action, "new")
        self.assertEqual(core.session_chats("s1"), ["conv-2", "conv-1"])

    def test_concurrency_cap_reports_when_every_chat_is_busy(self):
        pid = os.getpid()
        self._seed_chats(("c1", pid), ("c2", pid), ("c3", pid), ("c4", pid))
        with mock.patch.object(core, "SESSION_SLOT_WAIT_RETRIES", 0):
            outcome = core.run(self._spec(session_id="s1"), timeout_min=15)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.exit_code, 18)
        self.assertTrue(outcome.retryable)
        self.assertIn("all 4 Gemini chats", outcome.message)
        self.assertFalse(self.record.exists(), "no dispatch may run when the cap is reached")

    def test_concurrency_cap_counts_pending_new_chat_slots(self):
        pid = os.getpid()
        self._seed_chats(("c1", pid), ("c2", pid), ("c3", pid), ("", pid))
        with mock.patch.object(core, "SESSION_SLOT_WAIT_RETRIES", 0):
            outcome = core.run(self._spec(session_id="s1", new_chat=True), timeout_min=15)
        self.assertEqual(outcome.exit_code, 18)
        self.assertIn("all 4 Gemini chats", outcome.message)
        self.assertFalse(self.record.exists())

    def test_session_history_is_capped(self):
        for index in range(core.SESSION_CHAT_HISTORY + 2):
            core.remember_session_chat("s1", f"conv-{index}")
        chats = core.session_chats("s1")
        self.assertEqual(len(chats), core.SESSION_CHAT_HISTORY)
        self.assertEqual(chats[0], f"conv-{core.SESSION_CHAT_HISTORY + 1}")

    def test_a_named_chat_is_continued_instead_of_the_most_recent_one(self):
        self._seed_chats(("conv-recent", 0), ("conv-named", 0))
        self._write_conv_state("conv-named")
        outcome = core.run(self._spec(session_id="s1", chat="conv-named"), timeout_min=15)
        argv = self._argv()
        self.assertEqual(argv[argv.index("--conv-id") + 1], "conv-named")
        self.assertEqual(outcome.chat_action, "reused")

    def test_edits_changes_the_brief_file_rule(self):
        brief = core.build_brief(self._spec(edits=True))
        self.assertIn(core.FILE_RULE_EDITS, brief)
        self.assertNotIn(core.FILE_RULE_READ_ONLY, brief)
        read_only = core.build_brief(self._spec())
        self.assertIn(core.FILE_RULE_READ_ONLY, read_only)

    def test_no_session_uses_neither_chat_flag(self):
        outcome = core.run(self._spec(), timeout_min=15)
        argv = self._argv()
        self.assertNotIn("--new-chat", argv)
        self.assertNotIn("--conv-id", argv)
        self.assertEqual(outcome.chat_action, "")

    def test_missing_session_chat_is_forgotten_and_replaced_once(self):
        core.remember_session_chat("s1", "conv-gone")
        self._write_conv_state("conv-2")
        os.environ["FAKE_GEMINI_CONV_MISSING"] = "conv-gone"
        outcome = core.run(self._spec(session_id="s1"), timeout_min=15)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.chat_action, "new")
        argv = self._argv()
        self.assertIn("--new-chat", argv)
        self.assertEqual(core.session_chats("s1"), ["conv-2"])

    def test_exit_18_still_running_waits_then_spills(self):
        core.remember_session_chat("s1", "conv-1")
        self._write_conv_state("conv-2")
        os.environ["FAKE_GEMINI_CONV_BUSY"] = "conv-1"
        progress = []
        with mock.patch.object(core, "SESSION_WAIT_POLL_SEC", 0), mock.patch.object(
            core, "SESSION_FINISH_WAIT_RETRIES", 1
        ):
            outcome = core.run(self._spec(session_id="s1"), timeout_min=15, on_progress=progress.append)
        # The busy chat was waited for once, then skipped for a new chat.
        self.assertTrue(any("still finishing" in line for line in progress), progress)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.chat_action, "new")
        self.assertEqual(core.session_chats("s1"), ["conv-2", "conv-1"])

    def test_task_state_lookup_ignores_a_sibling_task_with_a_prefix_id(self):
        tasks = self.state_dir / "tasks"
        tasks.mkdir(exist_ok=True)
        (tasks / f"{FAKE_TASK_ID}-01-111.json").write_text(
            json.dumps({"task_id": f"{FAKE_TASK_ID}-01", "conv_id": "conv-sibling"}),
            encoding="utf-8",
        )
        (tasks / f"{FAKE_TASK_ID}-222.json").write_text(
            json.dumps({"task_id": FAKE_TASK_ID, "conv_id": "conv-own"}), encoding="utf-8"
        )
        self.assertEqual(core._read_task_state(FAKE_TASK_ID).get("conv_id"), "conv-own")
        self.assertEqual(core._read_task_state(f"{FAKE_TASK_ID}-01").get("conv_id"), "conv-sibling")

    def test_concurrency_cap_is_atomic_under_parallel_reservations(self):
        # The count and the reservation are one locked step, so parallel
        # processes cannot both see a free slot and exceed the cap.
        import threading

        results = []
        barrier = threading.Barrier(8)

        def reserve():
            barrier.wait()
            results.append(core._try_reserve_chat_slot("s1", os.getpid()))

        threads = [threading.Thread(target=reserve) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(1 for ok in results if ok), core.SESSION_MAX_CONCURRENT)
        entries = core._read_sessions()["s1"]["chats"]
        self.assertEqual(len(entries), core.SESSION_MAX_CONCURRENT)

    def test_a_chat_held_by_another_process_cannot_be_claimed(self):
        # pid 1 is always alive; the claim must be refused while it holds the chat.
        self._seed_chats(("conv-1", 1))
        self.assertFalse(core._mark_chat_busy("s1", "conv-1", os.getpid()))
        self.assertFalse(core._mark_chat_busy("s1", "conv-unknown", os.getpid()))

    def test_a_free_chat_can_be_claimed_and_released(self):
        self._seed_chats(("conv-1", 0))
        self.assertTrue(core._mark_chat_busy("s1", "conv-1", os.getpid()))
        self.assertTrue(core._pid_alive(core._read_sessions()["s1"]["chats"][0]["busy_pid"]))
        core._clear_chat_busy("s1", "conv-1", os.getpid())
        self.assertFalse(core._pid_alive(core._read_sessions()["s1"]["chats"][0]["busy_pid"]))

    def test_result_path_is_taken_from_the_last_stdout_line(self):
        # gemini-app-run's success contract: stdout's last line is the absolute
        # result.md path (docs/reference.md). run() prefers it over the scan.
        expected = self.project / ".gemini-task" / FAKE_TASK_ID / "result.md"
        self.assertEqual(core._result_path_from_stdout(f"noise\n{expected}\n"), expected)
        self.assertIsNone(core._result_path_from_stdout("noise\nnot-a-result-path\n"))
        self.assertIsNone(core._result_path_from_stdout("relative/result.md\n"))
        self.assertIsNone(core._result_path_from_stdout(""))

    def test_named_chat_respects_concurrency_cap(self):
        self._seed_chats(("c1", 1), ("c2", 1), ("c3", 1), ("c4", 1))
        with mock.patch.object(core, "SESSION_SLOT_WAIT_RETRIES", 0):
            outcome = core.run(self._spec(session_id="s1", chat="conv-extra"), timeout_min=15)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.exit_code, 18)
        self.assertTrue(outcome.retryable)
        self.assertIn("all 4 Gemini chats", outcome.message)
        self.assertFalse(self.record.exists())

    def test_named_chat_held_by_another_process_reports_named_busy(self):
        self._seed_chats(("conv-named", 1))
        with mock.patch.object(core, "SESSION_SLOT_WAIT_RETRIES", 0):
            outcome = core.run(self._spec(session_id="s1", chat="conv-named"), timeout_min=15)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.exit_code, 18)
        self.assertTrue(outcome.retryable)
        self.assertIn("conv-named", outcome.message)
        self.assertNotIn("all 4 Gemini chats", outcome.message)
        self.assertFalse(self.record.exists())

    def test_named_chat_gone_is_forgotten_and_replaced_with_new_chat(self):
        self._seed_chats(("conv-gone", 0))
        self._write_conv_state("conv-fresh")
        calls = []

        def fake_dispatch(cmd, on_progress):
            calls.append(cmd)
            if len(calls) == 1:
                return 18, "", f"conv-gone {core.CONV_MISSING_NEEDLE}"
            return 0, "", ""

        with mock.patch.object(core, "_dispatch", side_effect=fake_dispatch):
            outcome = core.run(self._spec(session_id="s1", chat="conv-gone"), timeout_min=15)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.chat_action, "new")
        self.assertIn("--conv-id", calls[0])
        self.assertIn("--new-chat", calls[1])
        self.assertNotIn("conv-gone", core.session_chats("s1"))

    def test_named_chat_uses_separate_finish_wait_budget(self):
        self._seed_chats(("conv-named", 0))
        self._write_conv_state("conv-named")
        attempts = [0]

        def fake_dispatch(cmd, on_progress):
            attempts[0] += 1
            if attempts[0] <= 2:
                return 18, "", f"conv-named {core.CONV_BUSY_NEEDLE}"
            return 0, "", ""

        with (
            mock.patch.object(core, "_dispatch", side_effect=fake_dispatch),
            mock.patch.object(core, "SESSION_FINISH_WAIT_RETRIES", 2),
            mock.patch.object(core, "SESSION_SLOT_WAIT_RETRIES", 0),
            mock.patch.object(core, "SESSION_WAIT_POLL_SEC", 0),
        ):
            outcome = core.run(self._spec(session_id="s1", chat="conv-named"), timeout_min=15)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.chat_action, "reused")
        self.assertEqual(attempts[0], 3)

    def test_validate_spec_rejects_invalid_chat_combinations(self):
        with self.assertRaises(ValueError):
            core._validate_spec(self._spec(session_id="s1", chat="conv-1", new_chat=True))
        with self.assertRaises(ValueError):
            core._validate_spec(self._spec(session_id="", chat="conv-1"))
        # Whitespace-only chat is ignored.
        core._validate_spec(self._spec(session_id="", chat="   "))
        core._validate_spec(self._spec(session_id="s1", chat="   ", new_chat=True))

    def test_dispatch_env_treats_blank_uptime_as_unset(self):
        with mock.patch.dict(os.environ, {"GEMINI_APP_MAX_UPTIME_SECS": ""}, clear=False):
            self.assertEqual(
                core._dispatch_env()["GEMINI_APP_MAX_UPTIME_SECS"],
                core.NO_PROACTIVE_RESTART_UPTIME_SECS,
            )
        with mock.patch.dict(os.environ, {"GEMINI_APP_MAX_UPTIME_SECS": "   "}, clear=False):
            self.assertEqual(
                core._dispatch_env()["GEMINI_APP_MAX_UPTIME_SECS"],
                core.NO_PROACTIVE_RESTART_UPTIME_SECS,
            )
        with mock.patch.dict(os.environ, {"GEMINI_APP_MAX_UPTIME_SECS": "1234"}, clear=False):
            self.assertEqual(core._dispatch_env()["GEMINI_APP_MAX_UPTIME_SECS"], "1234")

    def test_in_flight_new_chat_binds_conv_id_and_blocks_named_claim(self):
        self._write_conv_state("conv-live")
        observed = {}

        def fake_dispatch(cmd, on_progress):
            self.assertIn("--new-chat", cmd)
            on_progress("[gemini-app-run] task 20250101-000000 dispatched to Gemini (conversation=conv-live)")
            observed["claim"] = core._try_claim_named_chat("s1", "conv-live", os.getpid() + 1)
            observed["entries"] = list(core._read_sessions()["s1"]["chats"])
            return 0, "", ""

        seen = []
        with mock.patch.object(core, "_dispatch", side_effect=fake_dispatch):
            outcome = core.run(self._spec(session_id="s1"), timeout_min=15, on_progress=seen.append)

        self.assertEqual(observed["claim"], "chat_busy")
        self.assertEqual(len(observed["entries"]), 1)
        self.assertEqual(observed["entries"][0]["conv_id"], "conv-live")
        self.assertEqual(observed["entries"][0]["busy_pid"], os.getpid())
        self.assertTrue(any("conversation=conv-live" in line for line in seen), seen)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.chat_action, "new")
        self.assertEqual(core.session_chats("s1"), ["conv-live"])
        final_entries = core._read_sessions()["s1"]["chats"]
        self.assertEqual(final_entries[0]["busy_pid"], 0)

    def test_stream_new_lines_preserves_byte_offset_on_invalid_utf8(self):
        import tempfile

        lines = []
        with tempfile.TemporaryFile() as fh:
            fh.write(b"bad\xffline\npartial")
            fh.flush()
            seen = core._stream_new_lines(fh, 0, lines.append)
            self.assertEqual(seen, len(b"bad\xffline\n"))
            self.assertEqual(len(lines), 1)
            fh.seek(0, os.SEEK_END)
            fh.write(b" rest\n")
            fh.flush()
            seen = core._stream_new_lines(fh, seen, lines.append)
            self.assertEqual(lines[1], "partial rest")


if __name__ == "__main__":
    unittest.main(verbosity=2)
