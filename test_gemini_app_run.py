#!/usr/bin/env python3
"""
Unit tests for gemini-app-run background dispatch and parent-directory matching.
Uses a temporary plist / temporary state directory / fake helper throughout; does not touch the real Gemini.app or modify ~/.claude.
"""

import base64
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

WORK_DIR = Path(__file__).resolve().parent
CLI_BIN = WORK_DIR / "gemini-app-run"
HELPER_SRC = WORK_DIR / "ax_helper.swift"
HELPER_BIN = WORK_DIR / "gemini-ax-helper"


FAKE_HELPER_PY = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
cmd = args[0] if args else ""
log_file = Path(os.environ["FAKE_HELPER_LOG"])
connected = json.loads(os.environ.get("FAKE_CONNECTED_FOLDERS", "[]"))

def canon(p):
    return os.path.realpath(os.path.expanduser(p))

def best_root(target):
    tc = canon(target)
    best = ""
    for r in connected:
        rc = canon(r)
        if rc in ("/", "/Users", "/tmp", "/private/tmp"):
            continue
        if tc == rc or tc.startswith(rc + "/"):
            if len(rc) > len(best):
                best = rc
    return best

def arg_val(flag, default=""):
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return default

if cmd == "resolve-mount":
    target = canon(arg_val("--dir"))
    best = best_root(target)
    mode = "exact" if best == target and best else ("parent" if best else "unconnected")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "folder_mode": mode,
        "mount_dir": best,
        "target_dir": target,
        "connected_folders": [canon(c) for c in connected],
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "connect-folder":
    target = canon(arg_val("--dir"))
    t0 = time.time()
    already = target in [canon(c) for c in connected]
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": cmd, "dir": target, "already": already, "t0": t0}, ensure_ascii=False) + "\n")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "message": "already" if already else "added",
        "folder_mode": "already_connected" if already else "added",
        "mount_dir": target,
        "target_dir": target,
        "foreground_sec": 0.0 if already else 1.2,
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "dispatch":
    t0 = time.time()
    prompt = arg_val("--prompt")
    delay = float(os.environ.get("FAKE_DISPATCH_DELAY", "0"))
    slow_marker = os.environ.get("FAKE_SLOW_DISPATCH_MARKER", "")
    if slow_marker and slow_marker in prompt:
        delay = float(os.environ.get("FAKE_SLOW_DISPATCH_DELAY", str(delay)))
    if delay > 0:
        time.sleep(delay)
    t1 = time.time()
    target = canon(arg_val("--dir"))
    mount = arg_val("--mount-dir")
    allow_open = "--allow-open-panel" in args
    allow_folder_menu = "--allow-folder-menu" in args
    preferred_convs = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--preferred-conv"]
    excluded_convs = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--exclude-conv"]
    rec = {
        "cmd": cmd,
        "dir": target,
        "mount_dir": mount,
        "prompt": prompt,
        "model": arg_val("--model"),
        "allow_open_panel": allow_open,
        "allow_folder_menu": allow_folder_menu,
        "preferred_convs": preferred_convs,
        "excluded_convs": excluded_convs,
        "t0": t0,
        "t1": t1,
        "pid": os.getpid(),
    }
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    dcnt_f = log_file.with_suffix(".dispatch_count")
    dispatch_cnt = int(dcnt_f.read_text(encoding="utf-8").strip()) if dcnt_f.exists() else 0
    dispatch_cnt += 1
    dcnt_f.write_text(str(dispatch_cnt), encoding="utf-8")

    fail_calls_raw = os.environ.get("FAKE_DISPATCH_FAIL_ON_CALLS", "")
    fail_calls = set(json.loads(fail_calls_raw)) if fail_calls_raw else set()
    if dispatch_cnt in fail_calls:
        fcode = int(os.environ.get("FAKE_DISPATCH_FAIL_CODE", "14"))
        fail_payload = {
            "ok": False,
            "code": fcode,
            "error": f"simulated dispatch send failure (call={dispatch_cnt}, code={fcode})" + (" (MAYBE_SENT)" if os.environ.get("FAKE_DISPATCH_FAIL_MAYBE_SENT") == "1" else ""),
            "dispatch_mode": "new_menu" if (not preferred_convs and allow_folder_menu) else "reuse",
        }
        extra_fail_raw = os.environ.get("FAKE_DISPATCH_FAIL_EXTRA_JSON", "").strip()
        if extra_fail_raw:
            fail_payload.update(json.loads(extra_fail_raw))
        print(json.dumps(fail_payload, ensure_ascii=False))
        sys.exit(fcode)

    busy_once_flag = log_file.with_suffix(".busy_once")
    if os.environ.get("FAKE_POOL_BUSY_ONCE") == "1" and not busy_once_flag.exists():
        busy_once_flag.write_text("1", encoding="utf-8")
        print(json.dumps({
            "ok": False,
            "code": 13,
            "error": "all pool slots busy",
            "pool_all_busy": True,
        }, ensure_ascii=False))
        sys.exit(13)

    if os.environ.get("FAKE_POOL_BUSY_ALWAYS") == "1":
        clear_pids_path = os.environ.get("FAKE_CLEAR_PIDS_ON_DISPATCH", "").strip()
        if clear_pids_path:
            Path(clear_pids_path).write_text("", encoding="utf-8")
        print(json.dumps({
            "ok": False,
            "code": 13,
            "error": "all pool slots busy",
            "pool_all_busy": True,
        }, ensure_ascii=False))
        sys.exit(13)

    fake_invalid_convs_raw = os.environ.get("FAKE_DISPATCH_INVALID_CONVS", "").strip()
    if fake_invalid_convs_raw:
        print(json.dumps({
            "ok": False,
            "code": 13,
            "error": "registered slot directories do not match",
            "dispatch_mode": "reuse_failed",
            "pool_all_busy": False,
            "invalid_convs": json.loads(fake_invalid_convs_raw),
        }, ensure_ascii=False))
        sys.exit(13)

    # Immediately simulate Gemini writing result.md into the matching .gemini-task/<task_id>/result.md
    # If FAKE_WAIT_FOR_BACKUP_DISMISS=1 or FAKE_SKIP_INITIAL_RESULT=1 is set, do not write DONE yet
    wait_dismiss = os.environ.get("FAKE_WAIT_FOR_BACKUP_DISMISS") == "1"
    skip_initial = os.environ.get("FAKE_SKIP_INITIAL_RESULT") == "1"
    partial_initial = os.environ.get("FAKE_INITIAL_PARTIAL_RESULT", "")
    redispatch_done = os.environ.get("FAKE_REDISPATCH_DONE") == "1" and dispatch_cnt >= 2
    if not wait_dismiss:
        task_root = Path(target) / ".gemini-task"
        if task_root.is_dir():
            for sub in sorted(task_root.iterdir()):
                if sub.is_dir() and (sub / "brief.md").is_file():
                    if redispatch_done:
                        prev = (sub / "result.md").read_text(encoding="utf-8") if (sub / "result.md").exists() else ""
                        (sub / "result.md").write_text(prev + f"redispatched_call={dispatch_cnt}\nDONE\n", encoding="utf-8")
                    elif not (sub / "result.md").exists():
                        if partial_initial:
                            (sub / "result.md").write_text(partial_initial, encoding="utf-8")
                        elif not skip_initial:
                            (sub / "result.md").write_text(f"mounted={mount or target}\nDONE\n", encoding="utf-8")

    mode = "existing" if canon(mount) == target else ("parent" if mount else "added")
    backup_skipped = os.environ.get("FAKE_DISPATCH_BACKUP_SKIPPED") == "1"
    simulate_new_menu = os.environ.get("FAKE_SIMULATE_NEW_MENU") == "1"
    if simulate_new_menu and not preferred_convs:
        if not allow_folder_menu:
            print(json.dumps({
                "ok": False,
                "code": 13,
                "error": "no idle conv and allow_folder_menu not set",
                "dispatch_mode": "reuse_failed",
                "pool_all_busy": False,
            }, ensure_ascii=False))
            sys.exit(13)
        cnt_f = log_file.with_suffix(".new_menu_count")
        cnt = int(cnt_f.read_text(encoding="utf-8").strip()) if cnt_f.exists() else 0
        cnt += 1
        cnt_f.write_text(str(cnt), encoding="utf-8")
        conv_id = f"sidebar.conversation.c_new{cnt:03d}"
        print(json.dumps({
            "ok": True,
            "code": 0,
            "folder_mode": mode,
            "mount_dir": mount or target,
            "target_dir": target,
            "foreground_sec": 0.0,
            "prev_app": "Claude",
            "backup_skipped": backup_skipped,
            "conv_id": conv_id,
            "dispatch_mode": "new_menu",
            "desktop_restored": True,
            "gemini_prev_state": os.environ.get("FAKE_GEMINI_PREV_STATE", "minimized"),
            "restore_steps": ["minimize_gemini", "reactivate_prev_app", "restore_prev_focus"],
            "restore_sec": 0.05,
        }, ensure_ascii=False))
        sys.exit(0)

    conv_id = preferred_convs[0] if (simulate_new_menu and preferred_convs) else os.environ.get("FAKE_CONV_ID", "sidebar.conversation.c_fake001")
    req_model = arg_val("--model")
    dispatch_out = {
        "ok": True,
        "code": 0,
        "folder_mode": mode,
        "mount_dir": mount or target,
        "target_dir": target,
        "foreground_sec": 0.0 if mount else 2.5,
        "prev_app": "Claude",
        "backup_skipped": backup_skipped,
        "conv_id": conv_id,
        "dispatch_mode": "reuse",
    }
    if req_model:
        dispatch_out["model_tier"] = req_model
        dispatch_out["model_readable"] = True
        dispatch_out["model_changed"] = True
    print(json.dumps(dispatch_out, ensure_ascii=False))
    sys.exit(0)

if cmd == "prepare-pool-slot":
    target = canon(arg_val("--dir"))
    prep_fail_raw = os.environ.get("FAKE_PREPARE_POOL_FAIL_JSON", "").strip()
    if prep_fail_raw:
        payload = json.loads(prep_fail_raw)
        fcode = int(payload.get("code", 11))
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(fcode)
    cnt_f = log_file.with_suffix(".prep_count")
    cnt = int(cnt_f.read_text(encoding="utf-8").strip()) if cnt_f.exists() else 0
    cnt += 1
    cnt_f.write_text(str(cnt), encoding="utf-8")
    cid = f"sidebar.conversation.c_pool{cnt:03d}"
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": cmd, "dir": target, "conv_id": cid}, ensure_ascii=False) + "\n")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "mount_dir": target,
        "target_dir": target,
        "conv_id": cid,
        "dispatch_mode": "prepare_pool",
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "dismiss-backup-prompt":
    count_file = log_file.with_suffix(".dismiss_count")
    cnt = int(count_file.read_text(encoding="utf-8").strip()) if count_file.exists() else 0
    cnt += 1
    count_file.write_text(str(cnt), encoding="utf-8")
    hit_on = int(os.environ.get("FAKE_DISMISS_HIT_ON_CALL", "0"))
    skipped = (hit_on > 0 and cnt == hit_on)
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": cmd, "call": cnt, "backup_skipped": skipped, "t": time.time()}, ensure_ascii=False) + "\n")
    if skipped and os.environ.get("FAKE_DISMISS_UNBLOCK_DIR"):
        task_root = Path(os.environ["FAKE_DISMISS_UNBLOCK_DIR"]) / ".gemini-task"
        if task_root.is_dir():
            for sub in sorted(task_root.iterdir()):
                if sub.is_dir() and (sub / "brief.md").is_file() and not (sub / "result.md").exists():
                    (sub / "result.md").write_text("unblocked_after_backup_skip\nDONE\n", encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "backup_skipped": skipped,
        "message": "skipped" if skipped else "none",
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "conv-status":
    cid = arg_val("--conv-id")
    cnt_f = log_file.with_suffix(".conv_status_count")
    cnt = int(cnt_f.read_text(encoding="utf-8").strip()) if cnt_f.exists() else 0
    cnt += 1
    cnt_f.write_text(str(cnt), encoding="utf-8")
    by_id_raw = os.environ.get("FAKE_CONV_STATUS_BY_ID", "")
    by_id = json.loads(by_id_raw) if by_id_raw else {}
    seq_raw = os.environ.get("FAKE_CONV_STATUS_SEQ", "")
    seq = json.loads(seq_raw) if seq_raw else ["idle"]
    state_tok = by_id.get(cid, seq[min(cnt - 1, len(seq) - 1)])
    conv_found = state_tok != "not_found"
    scrolled = state_tok == "scrolled_idle"
    scroll_before = float(os.environ.get("FAKE_SCROLL_BEFORE", "0.12"))
    scroll_after = scroll_before
    tool_allowed = state_tok == "tool_confirmation" and "--allow-tool-confirmation" in args
    needs_attention = state_tok in ("needs_attention", "tool_confirmation")
    in_progress = state_tok in ("busy", "busy_and_done")
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "cmd": cmd,
            "conv_id": cid,
            "call": cnt,
            "conv_found": conv_found,
            "in_progress": in_progress,
            "needs_attention": needs_attention,
            "sidebar_scrolled": scrolled,
            "sidebar_scroll_before": scroll_before,
            "sidebar_scroll_after": scroll_after,
            "tok": state_tok,
            "tool_allowed": tool_allowed,
            "t": time.time(),
        }, ensure_ascii=False) + "\n")
    if state_tok in ("busy_and_done", "idle_with_file_progress", "idle_with_result_grow") and os.environ.get("FAKE_CONTINUE_RESULT_DIR"):
        task_root = Path(os.environ["FAKE_CONTINUE_RESULT_DIR"]) / ".gemini-task"
        if task_root.is_dir():
            for sub in sorted(task_root.iterdir()):
                if sub.is_dir() and (sub / "brief.md").is_file():
                    if state_tok == "busy_and_done":
                        (sub / "result.md").write_text("finished_while_busy\nDONE\n", encoding="utf-8")
                    elif state_tok == "idle_with_result_grow":
                        prev = (sub / "result.md").read_text(encoding="utf-8") if (sub / "result.md").exists() else ""
                        (sub / "result.md").write_text(prev + f"step-{cnt}\n", encoding="utf-8")
                    else:
                        (sub / "upload-progress.txt").write_text("fixture", encoding="utf-8")
    conv_status_payload = {
        "ok": True,
        "code": 0,
        "gemini_running": True,
        "conv_id": cid,
        "conv_found": conv_found,
        "in_progress": in_progress,
        "needs_attention": needs_attention,
        "tool_allowed": "Start Process" if tool_allowed else None,
        "sidebar_busy": in_progress,
        "has_stop_button": in_progress,
        "sidebar_desc": "Task, needs attention" if needs_attention else ("Task, in progress" if in_progress else ("Task" if conv_found else "")),
        "sidebar_scrolled": scrolled,
        "sidebar_scroll_before": scroll_before,
        "sidebar_scroll_after": scroll_after,
    }
    conv_status_extra_raw = os.environ.get("FAKE_CONV_STATUS_EXTRA_JSON", "")
    if conv_status_extra_raw:
        conv_status_payload.update(json.loads(conv_status_extra_raw))
    print(json.dumps(conv_status_payload, ensure_ascii=False))
    sys.exit(0)

if cmd == "continue-conv":
    cid = arg_val("--conv-id")
    mount = arg_val("--mount-dir")
    prompt = arg_val("--prompt")
    cnt_f = log_file.with_suffix(".continue_count")
    cnt = int(cnt_f.read_text(encoding="utf-8").strip()) if cnt_f.exists() else 0
    cnt += 1
    cnt_f.write_text(str(cnt), encoding="utf-8")
    press_err = os.environ.get("FAKE_CONTINUE_PRESS_ERR", "")
    already_selected = os.environ.get("FAKE_CONTINUE_ALREADY_SELECTED", "0") == "1"
    scrolled = os.environ.get("FAKE_CONTINUE_SCROLLED", "0") == "1"
    scroll_before = float(os.environ.get("FAKE_SCROLL_BEFORE", "0.12"))
    scroll_after = scroll_before
    press_failed_unselected = bool(press_err) and not already_selected
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "cmd": cmd,
            "conv_id": cid,
            "mount_dir": mount,
            "prompt": prompt,
            "model": arg_val("--model"),
            "call": cnt,
            "press_err": press_err,
            "already_selected": already_selected,
            "sidebar_scrolled": scrolled,
            "sidebar_scroll_before": scroll_before,
            "sidebar_scroll_after": scroll_after,
            "t": time.time(),
        }, ensure_ascii=False) + "\n")
    continue_fail_raw = os.environ.get("FAKE_CONTINUE_FAIL_JSON", "")
    if continue_fail_raw:
        fail_payload = json.loads(continue_fail_raw)
        fail_payload.setdefault("ok", False)
        fail_code = int(fail_payload.get("code", 11))
        fail_payload["code"] = fail_code
        fail_payload.setdefault("conv_id", cid)
        fail_payload.setdefault("continued", False)
        print(json.dumps(fail_payload, ensure_ascii=False))
        sys.exit(fail_code)
    if os.environ.get("FAKE_CONTINUE_FAIL_CODE0") == "1":
        print(json.dumps({
            "ok": True,
            "code": 0,
            "mount_dir": mount,
            "conv_id": cid,
            "conv_found": True,
            "in_progress": False,
            "continued": False,
        }, ensure_ascii=False))
        sys.exit(0)
    if press_failed_unselected:
        print(json.dumps({
            "ok": False,
            "code": 14,
            "error": f"background switch to conversation {cid} failed (AXError {press_err})",
            "mount_dir": mount,
            "conv_id": cid,
            "conv_found": True,
            "continued": False,
            "press_fallback_selected": False,
            "sidebar_scrolled": scrolled,
            "sidebar_scroll_before": scroll_before,
            "sidebar_scroll_after": scroll_after,
        }, ensure_ascii=False))
        sys.exit(14)
    if os.environ.get("FAKE_CONTINUE_MAYBE_SENT") == "1":
        print(json.dumps({
            "ok": False,
            "code": 14,
            "error": "the input box did not clear after the background send click; the task may have been sent (MAYBE_SENT); not retrying to avoid a duplicate send",
            "mount_dir": mount,
            "conv_id": cid,
            "conv_found": True,
            "continued": False,
        }, ensure_ascii=False))
        sys.exit(14)
    if os.environ.get("FAKE_CONTINUE_MOUNT_MISMATCH") == "1":
        print(json.dumps({
            "ok": False,
            "code": 13,
            "error": f"cross-talk guard blocked: conversation {cid}'s body does not contain this job's mount path {mount}, or the folder label does not match; refusing to send the continue prompt",
            "mount_dir": mount,
            "conv_id": cid,
            "conv_found": True,
            "continued": False,
        }, ensure_ascii=False))
        sys.exit(13)
    done_on = int(os.environ.get("FAKE_CONTINUE_DONE_ON_CALL", "0"))
    if done_on > 0 and cnt >= done_on and os.environ.get("FAKE_CONTINUE_RESULT_DIR"):
        base_dir = Path(os.environ["FAKE_CONTINUE_RESULT_DIR"])
        extra_file = os.environ.get("FAKE_CONTINUE_CREATE_FILE", "")
        if extra_file:
            (base_dir / extra_file).write_text("created by followup\n", encoding="utf-8")
        task_root = base_dir / ".gemini-task"
        if task_root.is_dir():
            for sub in sorted(task_root.iterdir()):
                if sub.is_dir() and (sub / "brief.md").is_file():
                    custom_text = os.environ.get("FAKE_CONTINUE_WRITE_RESULT_TEXT", "")
                    if custom_text:
                        (sub / "result.md").write_text(custom_text, encoding="utf-8")
                    else:
                        prev = (sub / "result.md").read_text(encoding="utf-8") if (sub / "result.md").exists() else ""
                        (sub / "result.md").write_text(prev + f"continued_call={cnt}\nDONE\n", encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "gemini_running": True,
        "conv_id": cid,
        "mount_dir": mount,
        "conv_found": True,
        "in_progress": False,
        "continued": True,
        "press_fallback_selected": bool(press_err) and already_selected,
        "sidebar_scrolled": scrolled,
        "sidebar_scroll_before": scroll_before,
        "sidebar_scroll_after": scroll_after,
        "backup_skipped": False,
        "message": "continued",
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "click-stop" and os.environ.get("FAKE_CLICK_STOP_UNSUPPORTED") != "1":
    cid = arg_val("--conv-id")
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": "click-stop", "conv_id": cid, "t": time.time()}, ensure_ascii=False) + "\n")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "gemini_running": True,
        "conv_id": cid,
        "conv_found": True,
        "in_progress": False,
        "has_stop_button": False,
        "stopped": True,
        "message": "click-stopped",
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "stop-conv":
    cid = arg_val("--conv-id")
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": "stop-conv", "conv_id": cid, "t": time.time()}, ensure_ascii=False) + "\n")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "gemini_running": True,
        "conv_id": cid,
        "conv_found": True,
        "in_progress": False,
        "has_stop_button": False,
        "stopped": True,
        "message": "stopped",
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "rename-conv":
    cid = arg_val("--conv-id")
    title = arg_val("--title")
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": "rename-conv", "conv_id": cid, "title": title, "t": time.time()}, ensure_ascii=False) + "\n")
    if os.environ.get("FAKE_RENAME_FAIL") == "1":
        print(json.dumps({
            "ok": False,
            "code": 14,
            "error": "no \"Rename\" menu item found in the sidebar conversation menu; cancelled instead of clicking blindly",
            "conv_id": cid,
            "conv_found": True,
            "renamed": False,
        }, ensure_ascii=False))
        sys.exit(14)
    print(json.dumps({
        "ok": True,
        "code": 0,
        "gemini_running": True,
        "conv_id": cid,
        "conv_found": True,
        "renamed": True,
        "conv_title": title,
        "sidebar_desc": title,
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "read-model":
    readable = os.environ.get("FAKE_MODEL_READABLE", "0") == "1"
    tier = os.environ.get("FAKE_MODEL_TIER", "")
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": "read-model", "model_readable": readable, "model_tier": tier}, ensure_ascii=False) + "\n")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "model_readable": readable,
        "model_tier": tier,
        "message": "readable" if readable else "the Gemini.app AX tree did not expose a model/thinking tier control; unreadable",
    }, ensure_ascii=False))
    sys.exit(0)

print(json.dumps({"ok": False, "code": 2, "error": f"unknown cmd {cmd}"}))
sys.exit(2)
'''


class TestGeminiAppRunBackground(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gapp-bg-test-")
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.log_file = self.root / "helper.jsonl"
        self.fake_helper = self.root / "fake-helper"
        self.fake_helper.write_text(FAKE_HELPER_PY, encoding="utf-8")
        self.fake_helper.chmod(0o755)

        self.parent_a = self.root / "parent_work_a"
        self.child_a = self.parent_a / "work" / "1210" / "sandbox1"
        self.deeper_a = self.parent_a / "work" / "1210"
        self.unconnected = self.root / "outside_dir"
        for d in (self.child_a, self.unconnected):
            d.mkdir(parents=True, exist_ok=True)
        self.brief = self.root / "task.md"
        self.brief.write_text("test brief\n", encoding="utf-8")

        # Uninstall-like scripts run launchctl bootout against the real GUI domain; isolate with a stub command
        # so the test does not stop the real running MCP gateway service on this machine.
        self.stub_bin = self.root / "stub-bin"
        self.stub_bin.mkdir()
        stub = self.stub_bin / "launchctl"
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
        self._orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.stub_bin}:{self._orig_path}"

    def tearDown(self):
        os.environ["PATH"] = self._orig_path
        self.tmp.cleanup()

    def _base_env(self, connected=None, extra=None):
        env = dict(os.environ)
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_APP_RUN_HELPER_BIN"] = str(self.fake_helper)
        env["FAKE_HELPER_LOG"] = str(self.log_file)
        env["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(p) for p in (connected or [])])
        env.pop("GEMINI_APP_RUN_ALLOW_OPEN_PANEL", None)
        env.pop("GEMINI_APP_RUN_ALLOW_FOLDER_MENU", None)
        env.pop("GEMINI_APP_RUN_RESERVE_SEC", None)
        for k in (
            "GEMINI_APP_RUN_ALLOW_OPEN_PANEL",
            "GEMINI_APP_RUN_ALLOW_FOLDER_MENU",
            "GEMINI_APP_STEER_FILE",
            "GEMINI_APP_ACTIVE_WINDOW_SECS",
            "GEMINI_APP_ACTIVITY_FILE",
            "GEMINI_APP_EXTEND_STEP_SECS",
            "GEMINI_APP_TIMING_FILE",
            "GEMINI_APP_QUALITY_GATE",
            "GEMINI_APP_BRIEF_FIRST_LINE",
            "GEMINI_APP_RUN_PLIST",
            "GEMINI_APP_RUN_ACCOUNT_CONFIG",
            "GEMINI_APP_RUN_USER_ALIAS",
        ):
            env.pop(k, None)
        if extra:
            env.update(extra)
        return env

    def _read_logs(self):
        if not self.log_file.exists():
            return []
        return [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    @staticmethod
    def _encode_pb_varint(value):
        out = bytearray()
        while True:
            b = value & 0x7F
            value >>= 7
            if value:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    @classmethod
    def _encode_pb_len_field(cls, field_num, payload):
        tag = cls._encode_pb_varint((field_num << 3) | 2)
        return tag + cls._encode_pb_varint(len(payload)) + payload

    @classmethod
    def _encode_account_config(cls, active_alias=None, stored_aliases=(), extra_bytes=b""):
        buf = bytearray(extra_bytes)
        if active_alias is not None:
            buf.extend(cls._encode_pb_len_field(4, active_alias.encode("utf-8")))
        for alias in stored_aliases:
            acct_msg = cls._encode_pb_len_field(1, alias.encode("utf-8")) + b"\x10\x02"
            buf.extend(cls._encode_pb_len_field(6, acct_msg))
        return bytes(buf)

    @staticmethod
    def _make_macos_bookmarks(paths):
        jxa = r'''
ObjC.import('Foundation');
function run(argv) {
  var out = {};
  for (var i = 0; i < argv.length; i++) {
    var p = argv[i];
    var url = $.NSURL.fileURLWithPath(p);
    var err = Ref();
    var data = url.bookmarkDataWithOptionsIncludingResourceValuesForKeysRelativeToURLError(0, $(), $(), err);
    if (!data || data.isNil()) {
      throw new Error("bookmark failed for " + p);
    }
    out[p] = ObjC.unwrap(data.base64EncodedStringWithOptions(0));
  }
  return JSON.stringify(out);
}
'''
        res = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", jxa, "--", *[str(p) for p in paths]],
            capture_output=True, text=True, check=True,
        )
        raw_map = json.loads(res.stdout)
        return {k: base64.b64decode(v) for k, v in raw_map.items()}

    def test_native_helper_resolve_mount_with_test_plist(self):
        """The natively compiled gemini-ax-helper resolve-mount resolves the deepest parent, exact matches, and unconnected rejection correctly."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")
        plist_path = self.root / "fake.plist"
        with open(plist_path, "wb") as f:
            plistlib.dump({
                "test_connected_folders": [
                    "/",
                    "/Users",
                    str(self.parent_a),
                    str(self.deeper_a),
                ],
                "user1_connected_folders_bookmarks": {
                    "BAD-UUID": b"not-a-valid-bookmark",
                },
            }, f)

        env = dict(os.environ, GEMINI_APP_RUN_PLIST=str(plist_path))
        env.pop("GEMINI_APP_RUN_ACCOUNT_CONFIG", None)
        env.pop("GEMINI_APP_RUN_USER_ALIAS", None)
        # 1) matches the deeper parent deeper_a (before parent_a)
        p1 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=env, capture_output=True, text=True, check=True,
        )
        d1 = json.loads(p1.stdout.strip())
        self.assertEqual(d1["folder_mode"], "parent")
        self.assertEqual(d1["mount_dir"], str(self.deeper_a))

        # 2) exact match on deeper_a
        p2 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.deeper_a)],
            env=env, capture_output=True, text=True, check=True,
        )
        d2 = json.loads(p2.stdout.strip())
        self.assertEqual(d2["folder_mode"], "exact")
        self.assertEqual(d2["mount_dir"], str(self.deeper_a))

        # 3) the root and /Users are ignored by the safety guard; an unconnected directory returns unconnected
        p3 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.unconnected)],
            env=env, capture_output=True, text=True, check=True,
        )
        d3 = json.loads(p3.stdout.strip())
        self.assertEqual(d3["folder_mode"], "unconnected")
        self.assertEqual(d3["mount_dir"], "")

    def test_native_helper_multi_account_active_user_isolation(self):
        """With a multi-account plist, read the current account's bookmarks precisely via account_config's active_user_alias without reading other accounts' directories."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")
        bms = self._make_macos_bookmarks([self.parent_a, self.deeper_a, self.unconnected])
        plist_path = self.root / "multi_account.plist"
        with open(plist_path, "wb") as f:
            plistlib.dump({
                # Simulate a real multi-account case: user1 has no linked directories; user2 and user3 each have different linked directories
                "user2_connected_folders_bookmarks": {
                    "UUID-U2-DEEPER": bms[str(self.deeper_a)],
                    "UUID-U2-OTHER": bms[str(self.unconnected)],
                },
                "user3_connected_folders_bookmarks": {
                    "UUID-U3-PARENT": bms[str(self.parent_a)],
                },
            }, f)

        cfg_user3 = self.root / "account_config_user3"
        cfg_user3.write_bytes(self._encode_account_config("user3", ("user1", "user2", "user3")))
        base_env = dict(os.environ, GEMINI_APP_RUN_PLIST=str(plist_path))
        base_env.pop("GEMINI_APP_RUN_ACCOUNT_CONFIG", None)
        base_env.pop("GEMINI_APP_RUN_USER_ALIAS", None)

        # 1) signed in as user3: match user3's parent_a, not user2's deeper deeper_a, and do not leak user2's unconnected
        env_u3 = dict(base_env, GEMINI_APP_RUN_ACCOUNT_CONFIG=str(cfg_user3))
        r1 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=env_u3, capture_output=True, text=True, check=True,
        )
        d1 = json.loads(r1.stdout.strip())
        self.assertEqual(d1["active_user_alias"], "user3")
        self.assertEqual(d1["folder_mode"], "parent")
        self.assertEqual(d1["mount_dir"], str(self.parent_a))
        self.assertEqual(d1["connected_folders"], [str(self.parent_a)])

        r2 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.unconnected)],
            env=env_u3, capture_output=True, text=True, check=True,
        )
        d2 = json.loads(r2.stdout.strip())
        self.assertEqual(d2["active_user_alias"], "user3")
        self.assertEqual(d2["folder_mode"], "unconnected")

        # 2) signed in as user1 (no linked-directory key): return strictly empty, without reading user2/user3
        cfg_user1 = self.root / "account_config_user1"
        cfg_user1.write_bytes(self._encode_account_config("user1", ("user1", "user2", "user3")))
        env_u1 = dict(base_env, GEMINI_APP_RUN_ACCOUNT_CONFIG=str(cfg_user1))
        r3 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=env_u1, capture_output=True, text=True, check=True,
        )
        d3 = json.loads(r3.stdout.strip())
        self.assertEqual(d3["active_user_alias"], "user1")
        self.assertEqual(d3["folder_mode"], "unconnected")
        self.assertEqual(d3["connected_folders"], [])

        # 3) the GEMINI_APP_RUN_USER_ALIAS environment variable explicitly overrides account_config
        env_override = dict(env_u3, GEMINI_APP_RUN_USER_ALIAS="user2")
        r4 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=env_override, capture_output=True, text=True, check=True,
        )
        d4 = json.loads(r4.stdout.strip())
        self.assertEqual(d4["active_user_alias"], "user2")
        self.assertEqual(d4["folder_mode"], "parent")
        self.assertEqual(d4["mount_dir"], str(self.deeper_a))

    def test_native_helper_multi_account_fallback_without_account_config(self):
        """When account_config is missing, corrupt, or unspecified, fall back to scanning all *_connected_folders_bookmarks keys in the plist."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")
        bms = self._make_macos_bookmarks([self.parent_a])
        plist_path = self.root / "only_user3.plist"
        with open(plist_path, "wb") as f:
            plistlib.dump({
                "user3_connected_folders_bookmarks": {
                    "UUID-U3-PARENT": bms[str(self.parent_a)],
                },
            }, f)

        base_env = dict(os.environ, GEMINI_APP_RUN_PLIST=str(plist_path))
        base_env.pop("GEMINI_APP_RUN_ACCOUNT_CONFIG", None)
        base_env.pop("GEMINI_APP_RUN_USER_ALIAS", None)

        # 1) only GEMINI_APP_RUN_PLIST is set (no account_config): do not read the host's real account_config, fall back to scanning
        r1 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=base_env, capture_output=True, text=True, check=True,
        )
        d1 = json.loads(r1.stdout.strip())
        self.assertNotIn("active_user_alias", d1)
        self.assertEqual(d1["folder_mode"], "parent")
        self.assertEqual(d1["mount_dir"], str(self.parent_a))

        # 2) GEMINI_APP_RUN_ACCOUNT_CONFIG points to a missing file: safe fallback
        env_missing = dict(base_env, GEMINI_APP_RUN_ACCOUNT_CONFIG=str(self.root / "does_not_exist"))
        r2 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=env_missing, capture_output=True, text=True, check=True,
        )
        d2 = json.loads(r2.stdout.strip())
        self.assertEqual(d2["folder_mode"], "parent")
        self.assertEqual(d2["mount_dir"], str(self.parent_a))

        # 3) GEMINI_APP_RUN_ACCOUNT_CONFIG content is truncated/corrupt: do not crash, safe fallback
        bad_cfg = self.root / "corrupt_account_config"
        bad_cfg.write_bytes(b"\x22\x10short")
        env_corrupt = dict(base_env, GEMINI_APP_RUN_ACCOUNT_CONFIG=str(bad_cfg))
        r3 = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=env_corrupt, capture_output=True, text=True, check=True,
        )
        d3 = json.loads(r3.stdout.strip())
        self.assertEqual(d3["folder_mode"], "parent")
        self.assertEqual(d3["mount_dir"], str(self.parent_a))

    def test_native_helper_account_config_protobuf_wire_types(self):
        """The account_config parser tolerates varint/fixed64/fixed32 unknown fields and a repeated field 4 (last-one-wins)."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")
        bms = self._make_macos_bookmarks([self.parent_a, self.deeper_a])
        plist_path = self.root / "wire_types.plist"
        with open(plist_path, "wb") as f:
            plistlib.dump({
                "user1_connected_folders_bookmarks": {"U1": bms[str(self.deeper_a)]},
                "user3_connected_folders_bookmarks": {"U3": bms[str(self.parent_a)]},
            }, f)

        # field 1 (varint=300), field 2 (fixed64), first field 4="user1", field 5 (fixed32), second field 4="user3"
        extra = (
            self._encode_pb_varint((1 << 3) | 0) + self._encode_pb_varint(300)
            + self._encode_pb_varint((2 << 3) | 1) + (b"\x01" * 8)
            + self._encode_pb_len_field(4, b"user1")
            + self._encode_pb_varint((5 << 3) | 5) + (b"\x02" * 4)
        )
        cfg = self.root / "account_config_wire"
        cfg.write_bytes(self._encode_account_config("user3", ("user1", "user3"), extra_bytes=extra))

        env = dict(
            os.environ,
            GEMINI_APP_RUN_PLIST=str(plist_path),
            GEMINI_APP_RUN_ACCOUNT_CONFIG=str(cfg),
        )
        env.pop("GEMINI_APP_RUN_USER_ALIAS", None)
        r = subprocess.run(
            [str(HELPER_BIN), "resolve-mount", "--dir", str(self.child_a)],
            env=env, capture_output=True, text=True, check=True,
        )
        d = json.loads(r.stdout.strip())
        self.assertEqual(d["active_user_alias"], "user3")
        self.assertEqual(d["mount_dir"], str(self.parent_a))
        self.assertEqual(d["connected_folders"], [str(self.parent_a)])

    def test_parent_mount_prompt_uses_relative_subdir_path(self):
        """On a pre-linked parent hit, the prompt carries the subdirectory relative path and working-directory scope, with foreground_sec=0."""
        env = self._base_env(connected=[self.parent_a])
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        self.assertEqual(len(logs), 1)
        rec = logs[0]
        self.assertEqual(rec["mount_dir"], str(self.parent_a))
        self.assertIn("work/1210/sandbox1/.gemini-task/", rec["prompt"])
        self.assertIn("The project working directory is work/1210/sandbox1", rec["prompt"])
        self.assertFalse(rec["allow_open_panel"])
        self.assertIn("foreground 0.00s", p.stderr)

    def test_exact_mount_keeps_short_prompt(self):
        """Keep the original short opening format when the exact directory is linked."""
        env = self._base_env(connected=[self.child_a])
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0]["prompt"].startswith("Read .gemini-task/"))

    def test_unconnected_dir_fails_fast_without_touching_ui(self):
        """With no linked parent match and no --allow-open-panel, exit 13 directly without calling dispatch."""
        env = self._base_env(connected=[self.parent_a])
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.unconnected), "--brief", str(self.brief), "--timeout", "1"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 13, (p.stdout, p.stderr))
        self.assertIn("setup-roots", p.stderr)
        self.assertEqual(self._read_logs(), [], "an unauthorized directory must not call dispatch or touch the UI")

    def test_allow_open_panel_flag_passes_through(self):
        """Pass --allow-open-panel through to the helper when given explicitly."""
        env = self._base_env(connected=[self.parent_a])
        p = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.unconnected), "--brief", str(self.brief),
                "--timeout", "1", "--poll", "0.5", "--allow-open-panel",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0]["allow_open_panel"])

    def test_setup_roots_skips_already_connected(self):
        """setup-roots returns already_connected for a linked parent with 0 foreground time."""
        env = self._base_env(connected=[self.parent_a])
        p = subprocess.run(
            [str(CLI_BIN), "setup-roots", str(self.parent_a), str(self.unconnected)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("already_connected", p.stdout)
        self.assertIn("mode=added", p.stdout)

    def test_dispatch_lock_serializes_concurrent_dispatches(self):
        """With concurrent multi-process dispatch, dispatch.lock strictly serializes the UI dispatch phase (no overlapping time ranges)."""
        env = self._base_env(connected=[self.parent_a], extra={"FAKE_DISPATCH_DELAY": "0.35"})
        procs = [
            subprocess.Popen(
                [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(3)
        ]
        try:
            for pr in procs:
                out, err = pr.communicate(timeout=20)
                self.assertEqual(pr.returncode, 0, (out, err))
        finally:
            for pr in procs:
                if pr.poll() is None:
                    pr.kill()

        logs = sorted(self._read_logs(), key=lambda r: r["t0"])
        self.assertEqual(len(logs), 3)
        for i in range(1, len(logs)):
            self.assertGreaterEqual(
                logs[i]["t0"], logs[i - 1]["t1"] - 0.02,
                f"dispatch.lock failed to serialize dispatch ranges: {logs}",
            )

    def test_dispatch_backup_skipped_recorded_in_state(self):
        """When the backup-limit prompt card is hit during dispatch and skipped in the background, the state file records backup_skipped=true and the log notes the skip."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_DISPATCH_BACKUP_SKIPPED": "1"},
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("backup-limit prompt skipped in the background", p.stderr)
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertTrue(st.get("backup_skipped"))
        self.assertEqual(st.get("backup_skipped_count"), 1)

    def test_polling_loop_dismisses_delayed_backup_prompt(self):
        """When the backup-limit card appears only after dispatch, the wait polling periodically calls dismiss-backup-prompt to click Continue in the background and resume to completion."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_WAIT_FOR_BACKUP_DISMISS": "1",
                "FAKE_DISMISS_HIT_ON_CALL": "2",
                "FAKE_DISMISS_UNBLOCK_DIR": str(self.child_a),
                "GEMINI_APP_RUN_BACKUP_CHECK_SEC": "0.3",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("hit a backup-limit prompt while waiting", p.stderr)
        logs = self._read_logs()
        dismiss_calls = [r for r in logs if r["cmd"] == "dismiss-backup-prompt"]
        self.assertGreaterEqual(len(dismiss_calls), 2, f"should poll dismiss-backup-prompt at least twice: {logs}")
        self.assertTrue(any(r["backup_skipped"] for r in dismiss_calls))
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertTrue(st.get("backup_skipped"))
        self.assertEqual(st.get("backup_skipped_count"), 1)
        result_file = Path(p.stdout.strip())
        self.assertIn("unblocked_after_backup_skip", result_file.read_text(encoding="utf-8"))

    def test_dismiss_backup_prompt_subcommand_cli(self):
        """The gemini-app-run dismiss-backup-prompt subcommand passes through to the helper and outputs JSON correctly."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_DISMISS_HIT_ON_CALL": "1"},
        )
        p = subprocess.run(
            [str(CLI_BIN), "dismiss-backup-prompt"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        data = json.loads(p.stdout.strip())
        self.assertTrue(data["ok"])
        self.assertTrue(data["backup_skipped"])

    def test_pool_lease_reuses_idle_and_excludes_busy_and_other_mount(self):
        """Conversation reuse pool cross-talk guard: active and other-parent conversations go to --exclude-conv, idle same-directory ones to --preferred-conv, and dead-process leases are reclaimed automatically."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        other_root = self.root / "other_root"
        other_root.mkdir(parents=True, exist_ok=True)
        pool_file = self.state_dir / "conv_pool.json"
        pool_file.write_text(json.dumps({
            "conversations": {
                "sidebar.conversation.c_busy_live": {
                    "mount_dir": str(self.parent_a),
                    "status": "busy",
                    "busy_pid": os.getpid(),  # the test process is alive, so this should be excluded
                    "turns": 1,
                    "last_used_ts": 100.0,
                },
                "sidebar.conversation.c_stale_dead": {
                    "mount_dir": str(self.parent_a),
                    "status": "busy",
                    "busy_pid": 999999,  # dead PID, should be reclaimed to idle
                    "turns": 1,
                    "last_used_ts": 50.0,
                },
                "sidebar.conversation.c_idle_more_turns": {
                    "mount_dir": str(self.parent_a),
                    "status": "idle",
                    "busy_pid": 0,
                    "turns": 5,
                    "last_used_ts": 200.0,
                },
                "sidebar.conversation.c_other_root": {
                    "mount_dir": str(other_root),
                    "status": "idle",
                    "busy_pid": 0,
                    "turns": 0,
                    "last_used_ts": 10.0,
                },
            }
        }), encoding="utf-8")

        env = self._base_env(
            connected=[self.parent_a, other_root],
            extra={"FAKE_CONV_ID": "sidebar.conversation.c_stale_dead"},
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        dispatch_logs = [r for r in logs if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatch_logs), 1, logs)
        rec = dispatch_logs[0]
        # c_stale_dead with 1 turn sorts before c_idle_more_turns (5 turns)
        self.assertEqual(
            rec["preferred_convs"],
            ["sidebar.conversation.c_stale_dead", "sidebar.conversation.c_idle_more_turns"],
        )
        # active busy and other-parent conversations are both excluded, preventing cross-talk and wrong mounts
        self.assertIn("sidebar.conversation.c_busy_live", rec["excluded_convs"])
        self.assertIn("sidebar.conversation.c_other_root", rec["excluded_convs"])
        # after the task ends the lease is released to idle and turns increments
        pool_after = json.loads(pool_file.read_text(encoding="utf-8"))
        e = pool_after["conversations"]["sidebar.conversation.c_stale_dead"]
        self.assertEqual(e["status"], "idle")
        self.assertEqual(e["busy_pid"], 0)
        self.assertEqual(e["turns"], 2)

    def test_pool_all_busy_retries_until_slot_free(self):
        """When all pool slots are busy (pool_all_busy=true), the dispatch loop waits and retries successfully."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_POOL_BUSY_ONCE": "1",
                "GEMINI_APP_POOL_BUSY_RETRY_WAIT_SECS": "0.2",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        self.assertEqual(len(logs), 2, f"should hit all-busy first, then retry successfully: {logs}")

    def test_prepare_pool_and_pool_status_cli(self):
        """prepare-pool writes pre-created slots to conv_pool.json and pool-status displays them correctly."""
        env = self._base_env(connected=[self.parent_a])
        p1 = subprocess.run(
            [str(CLI_BIN), "prepare-pool", "--dir", str(self.parent_a), "--count", "2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p1.returncode, 0, (p1.stdout, p1.stderr))
        p2 = subprocess.run(
            [str(CLI_BIN), "pool-status"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        self.assertIn("sidebar.conversation.c_pool001", p2.stdout)
        self.assertIn("sidebar.conversation.c_pool002", p2.stdout)

    def test_pool_free_subcommand(self):
        """pool-free does a millisecond read-only check of whether the mount parent has an idle conversation: empty/all-busy/unlinked exits 1; idle or a dead-PID lease exits 0, without touching the UI."""
        other_root = self.root / "other_root"
        other_root.mkdir(parents=True, exist_ok=True)
        env = self._base_env(connected=[self.parent_a, other_root])

        # 1) empty pool -> exit 1
        p_empty = subprocess.run(
            [str(CLI_BIN), "pool-free", "--dir", str(self.child_a), "--json"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_empty.returncode, 1, (p_empty.stdout, p_empty.stderr))
        d_empty = json.loads(p_empty.stdout.strip())
        self.assertFalse(d_empty["ok"])
        self.assertEqual(d_empty["free_count"], 0)
        self.assertEqual(d_empty["mount_dir"], str(self.parent_a))

        # 2) unlinked directory -> exit 1
        p_unconn = subprocess.run(
            [str(CLI_BIN), "pool-free", "--dir", str(self.unconnected), "--json"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_unconn.returncode, 1, (p_unconn.stdout, p_unconn.stderr))
        d_unconn = json.loads(p_unconn.stdout.strip())
        self.assertEqual(d_unconn["mount_dir"], "")

        # 3) parent_a has only an active busy slot, other_root has an idle slot -> parent_a exits 1, other_root exits 0
        self.state_dir.mkdir(parents=True, exist_ok=True)
        pool_file = self.state_dir / "conv_pool.json"
        pool_file.write_text(json.dumps({
            "conversations": {
                "sidebar.conversation.c_live": {
                    "mount_dir": str(self.parent_a),
                    "status": "busy",
                    "busy_pid": os.getpid(),
                    "turns": 1,
                },
                "sidebar.conversation.c_other": {
                    "mount_dir": str(other_root),
                    "status": "idle",
                    "busy_pid": 0,
                    "turns": 0,
                },
            }
        }), encoding="utf-8")

        p_busy = subprocess.run(
            [str(CLI_BIN), "pool-free", "--dir", str(self.child_a)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_busy.returncode, 1, (p_busy.stdout, p_busy.stderr))

        p_other = subprocess.run(
            [str(CLI_BIN), "pool-free", "--dir", str(other_root)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_other.returncode, 0, (p_other.stdout, p_other.stderr))

        # 4) a busy lease with a dead PID counts as idle -> exit 0
        pool_file.write_text(json.dumps({
            "conversations": {
                "sidebar.conversation.c_dead": {
                    "mount_dir": str(self.parent_a),
                    "status": "busy",
                    "busy_pid": 999999,
                    "turns": 1,
                },
            }
        }), encoding="utf-8")
        p_dead = subprocess.run(
            [str(CLI_BIN), "pool-free", "--dir", str(self.child_a), "--json"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_dead.returncode, 0, (p_dead.stdout, p_dead.stderr))
        d_dead = json.loads(p_dead.stdout.strip())
        self.assertTrue(d_dead["ok"])
        self.assertEqual(d_dead["free_count"], 1)

        # no UI operations such as dispatch / prepare-pool-slot are called at all
        self.assertEqual(self._read_logs(), [])

    def test_allow_folder_menu_creates_registers_and_releases_pool_slot(self):
        """After opening a new chat with --allow-folder-menu or the environment variable, it should be registered in conv_pool.json and released to idle on completion for later dispatch to reuse; concurrent opens are serialized by dispatch.lock."""
        pool_file = self.state_dir / "conv_pool.json"
        env_base = self._base_env(connected=[self.parent_a], extra={"FAKE_SIMULATE_NEW_MENU": "1", "GEMINI_APP_RUN_RESERVE_SEC": "0"})

        # 1) empty pool without authorization -> fail, exit 13
        p_denied = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env_base, capture_output=True, text=True,
        )
        self.assertEqual(p_denied.returncode, 13, (p_denied.stdout, p_denied.stderr))

        # 2) with --allow-folder-menu -> open c_new001, register it in the pool, release to idle on completion, turns=1
        p1 = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                "--timeout", "1", "--poll", "0.5", "--allow-folder-menu",
            ],
            env=env_base, capture_output=True, text=True,
        )
        self.assertEqual(p1.returncode, 0, (p1.stdout, p1.stderr))
        self.assertIn("mode=new_menu", p1.stderr)
        self.assertIn("desktop restore=True", p1.stderr)
        pool1 = json.loads(pool_file.read_text(encoding="utf-8"))
        self.assertIn("sidebar.conversation.c_new001", pool1["conversations"])
        e1 = pool1["conversations"]["sidebar.conversation.c_new001"]
        self.assertEqual(e1["mount_dir"], str(self.parent_a))
        self.assertEqual(e1["status"], "idle")
        self.assertEqual(e1["busy_pid"], 0)
        self.assertEqual(e1["turns"], 1)

        # 3) dispatch again (even without --allow-folder-menu) and reuse the just-registered c_new001
        p2 = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env_base, capture_output=True, text=True,
        )
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        self.assertIn("mode=reuse", p2.stderr)
        pool2 = json.loads(pool_file.read_text(encoding="utf-8"))
        self.assertEqual(pool2["conversations"]["sidebar.conversation.c_new001"]["turns"], 2)

        # 4) clear the pool and concurrently open 2 with GEMINI_APP_RUN_ALLOW_FOLDER_MENU=1 -> dispatch.lock serializes, and both register in the pool
        pool_file.unlink()
        self.log_file.unlink()
        env_conc = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_SIMULATE_NEW_MENU": "1",
                "GEMINI_APP_RUN_ALLOW_FOLDER_MENU": "1",
                "FAKE_DISPATCH_DELAY": "0.25",
            },
        )
        procs = [
            subprocess.Popen(
                [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
                env=env_conc, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(2)
        ]
        try:
            for pr in procs:
                out, err = pr.communicate(timeout=20)
                self.assertEqual(pr.returncode, 0, (out, err))
        finally:
            for pr in procs:
                if pr.poll() is None:
                    pr.kill()
        logs = sorted(self._read_logs(), key=lambda r: r["t0"])
        self.assertEqual(len(logs), 2)
        self.assertGreaterEqual(logs[1]["t0"], logs[0]["t1"] - 0.02, f"concurrent slot building was not serialized: {logs}")
        pool3 = json.loads(pool_file.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(pool3["conversations"]), 1)
        for entry in pool3["conversations"].values():
            self.assertEqual(entry["status"], "idle")
            self.assertEqual(entry["busy_pid"], 0)

    def test_desktop_restore_plan_and_state_recording(self):
        """The native gemini-ax-helper plan-desktop-restore covers all 4 Gemini window states and restoring the previous non-Gemini focus, and the CLI task state file records everything."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")
        cases = [
            ("minimized", True, True, ["minimize_gemini", "reactivate_prev_app", "restore_prev_focus"]),
            ("hidden", True, False, ["hide_gemini", "reactivate_prev_app"]),
            ("behind", True, True, ["reactivate_prev_app", "restore_prev_focus"]),
            ("front", False, False, []),
        ]
        for state_name, has_prev, has_focus, expected_steps in cases:
            cmd = [str(HELPER_BIN), "plan-desktop-restore", "--gemini-state", state_name]
            if has_prev:
                cmd.append("--has-prev-app")
            if has_focus:
                cmd.append("--has-prev-focus")
            p = subprocess.run(cmd, capture_output=True, text=True, check=True)
            data = json.loads(p.stdout.strip())
            self.assertTrue(data["ok"], data)
            self.assertEqual(data["gemini_prev_state"], state_name)
            self.assertEqual(data["restore_steps"], expected_steps, (state_name, data))
            self.assertEqual(data["desktop_restored"], bool(expected_steps))

        # Verify the CLI writes the restore fields into the task state JSON after a new_menu dispatch
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_SIMULATE_NEW_MENU": "1",
                "FAKE_GEMINI_PREV_STATE": "hidden",
            },
        )
        p_cli = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                "--timeout", "1", "--poll", "0.5", "--allow-folder-menu",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_cli.returncode, 0, (p_cli.stdout, p_cli.stderr))
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertTrue(st.get("desktop_restored"))
        self.assertEqual(st.get("gemini_prev_state"), "hidden")
        self.assertEqual(st.get("restore_steps"), ["minimize_gemini", "reactivate_prev_app", "restore_prev_focus"])
        self.assertAlmostEqual(st.get("restore_sec"), 0.05, places=3)

    def test_ax_helper_static_safety_invariants(self):
        """Static guard: ax_helper.swift and gemini-app-run must not call AXRaise/activate/unhide/NSApp.activate/open without -g on Gemini; only the isolated restorePreviousNonGeminiApp may switch back to the previous non-Gemini app after excluding Gemini."""
        src = HELPER_SRC.read_text(encoding="utf-8")
        cli_src = CLI_BIN.read_text(encoding="utf-8")
        code_only = "\n".join(re.sub(r"//.*", "", ln) for ln in src.splitlines())
        cli_code_only = "\n".join(re.sub(r"#.*", "", ln) for ln in cli_src.splitlines())
        combined = code_only + "\n" + cli_code_only

        # Strictly forbid window raising/unhiding/NSApp.activate
        self.assertIsNone(re.search(r"AXRaise", combined, re.IGNORECASE), "AXRaise / kAXRaiseAction must not appear")
        self.assertIsNone(re.search(r"unhide", combined, re.IGNORECASE), "unhide must not appear")
        self.assertIsNone(re.search(r"NSApp\s*\.\s*activate|NSApp\s+activate", combined, re.IGNORECASE), "NSApp activate must not appear")

        # Verify the only function allowed to call activate, restorePreviousNonGeminiApp, explicitly excludes Gemini; activate must not appear anywhere else
        helper_fn_match = re.search(
            r"func\s+restorePreviousNonGeminiApp\b[^{]*\{(?:[^{}]|\{[^{}]*\})*\}",
            code_only,
            re.DOTALL,
        )
        self.assertIsNotNone(helper_fn_match, "missing isolated function restorePreviousNonGeminiApp")
        helper_fn_body = helper_fn_match.group(0)
        self.assertIn("prevApp.bundleIdentifier != kGeminiBundleID", helper_fn_body, "restorePreviousNonGeminiApp must exclude kGeminiBundleID")
        self.assertIn("prevApp.processIdentifier != geminiPID", helper_fn_body, "restorePreviousNonGeminiApp must exclude geminiPID")
        code_without_restore_fn = code_only[:helper_fn_match.start()] + code_only[helper_fn_match.end():]
        self.assertIsNone(
            re.search(r"\bactivate\w*", code_without_restore_fn + "\n" + cli_code_only, re.IGNORECASE),
            "activate must not appear anywhere except restorePreviousNonGeminiApp",
        )

        # Check that every /usr/bin/open call carries -g
        for m in re.finditer(r'runProcess\s*\(\s*"/usr/bin/open"\s*,\s*\[([^\]]*)\]', code_only):
            arg_list = m.group(1)
            self.assertIn('"-g"', arg_list, f"found an open call without -g: {m.group(0)}")
        self.assertIsNone(re.search(r'\["open"\s*,(?![^\]]*"-g")', cli_code_only), "open calls without -g are forbidden in the CLI")

        # Forbid simulating mouse movement
        self.assertNotIn("CGWarpMouseCursorPosition", code_only, "CGWarpMouseCursorPosition must not be used to move the mouse")
        self.assertNotIn("mouseEventSource", code_only, "CGEvent mouse events must not be constructed")

        # Core features and guards retained
        self.assertIn("backup_skipped", code_only, "ax_helper.swift must output backup_skipped in JSONResult")
        self.assertIn("dismiss-backup-prompt", code_only, "ax_helper.swift must provide the dismiss-backup-prompt subcommand")
        self.assertIn("tab_stop_继续", code_only, "ax_helper.swift must support clicking tab_stop_继续 in the background")
        self.assertIn("selectReusableMountedConversation", code_only, "ax_helper.swift must support zero-popup reuse of mounted conversations")
        self.assertIn("captureDesktopSnapshot", code_only, "ax_helper.swift must snapshot the desktop before folder-menu slot building")
        self.assertIn("restoreDesktopAfterFolderMenu", code_only, "ax_helper.swift must restore the desktop after folder-menu slot building")
        self.assertIn("findSplitGroupPanes", code_only, "ax_helper.swift must filter AXSplitter to locate the sidebar and content containers")
        self.assertIn('"AXSplitter"', code_only, "ax_helper.swift must explicitly filter AXSplitter")
        self.assertIn("checkAccessibilityTrustedForGemini", code_only, "ax_helper.swift must support macOS 27.3 per-app authorization detection")
        self.assertIn('"kAXTrustedCheckOptionTargetBundleIdentifier"', code_only, "ax_helper.swift must look up the 27.3 permission key dynamically with dlsym")
        self.assertIsNone(
            re.search(r'(?<!")kAXTrustedCheckOptionTargetBundleIdentifier(?!")', code_only),
            "kAXTrustedCheckOptionTargetBundleIdentifier must not be hard-referenced, to avoid compile failures on older macOS SDKs",
        )
        self.assertIn("findRenameSheetOrDialog", code_only, "ax_helper.swift must support finding the rename sheet")
        self.assertIn("dismissRenameDialogIfPresent", code_only, "ax_helper.swift must close a leftover rename popup on failure")
        self.assertIn("func findStopButton(", code_only, "ax_helper.swift must provide a content-scoped findStopButton")
        self.assertIn("func findSendButton(", code_only, "ax_helper.swift must provide a content-scoped findSendButton")
        self.assertIn("func isPasswordRequired(", code_only, "ax_helper.swift must distinguish a real password lock from the password-free grace period")
        self.assertIn("func wakeDisplayAndDismissGraceLockIfSafe(", code_only, "ax_helper.swift must provide a safe wake for the password-free grace period")
        self.assertIn("func readScreenLockSleepSnapshot(", code_only, "ax_helper.swift must use an atomic snapshot to avoid torn double reads of the lock state")
        self.assertIn("func runSafeWakeLoop", code_only, "ax_helper.swift must provide a wake state machine with transition debounce and zero-delay abort on a real lock")

        # Verify top-level constants carry Basis: / verified: / unverified: annotations
        const_lines = [
            ln for ln in src.splitlines()[:60]
            if re.match(r"^let\s+k[A-Z]\w+", ln)
        ]
        self.assertGreaterEqual(len(const_lines), 12)
        for ln in const_lines:
            if ln.rstrip().endswith("["):
                continue
            self.assertTrue(
                ("Basis:" in ln or "verified:" in ln or "unverified:" in ln),
                f"constant is missing a basis annotation: {ln}",
            )


    def test_continue_once_when_conv_stopped_without_done_then_succeeds(self):
        """When the conversation is no longer in progress and result.md has no DONE, send a continue to the same conversation; exit 0 normally once DONE arrives."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_cont001",
                "FAKE_INITIAL_PARTIAL_RESULT": "2/8 items done, turn ended early\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.25",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        cont_calls = [r for r in logs if r["cmd"] == "continue-conv"]
        self.assertEqual(len(cont_calls), 1, f"should continue exactly once: {logs}")
        self.assertEqual(cont_calls[0]["conv_id"], "sidebar.conversation.c_cont001")
        self.assertEqual(cont_calls[0]["mount_dir"], str(self.parent_a))
        self.assertIn("Continue with the remaining items", cont_calls[0]["prompt"])
        self.assertIn("brief.md", cont_calls[0]["prompt"])
        self.assertIn("result.md", cont_calls[0]["prompt"])
        self.assertIn("DONE", cont_calls[0]["prompt"])
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("continue_count"), 1)
        self.assertEqual(st.get("status"), "done")
        result_file = Path(p.stdout.strip())
        self.assertTrue(result_file.read_text(encoding="utf-8").strip().endswith("DONE"))

    def test_continue_exhausted_after_two_attempts_exits_distinct_from_timeout(self):
        """After 2 continues with still no DONE and the conversation ending again, exit code 16 (distinct from timeout 124), with no third continue, and release the pool lease."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_cont002",
                "FAKE_INITIAL_PARTIAL_RESULT": "1/8 items done\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_DONE_ON_CALL": "0",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.25",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 16, (p.stdout, p.stderr))
        self.assertNotEqual(p.returncode, 124)
        logs = self._read_logs()
        cont_calls = [r for r in logs if r["cmd"] == "continue-conv"]
        self.assertEqual(len(cont_calls), 2, f"at most 2 continues: {logs}")
        self.assertTrue(all(r["conv_id"] == "sidebar.conversation.c_cont002" for r in cont_calls))
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("continue_count"), 2)
        self.assertEqual(st.get("status"), "failed")
        self.assertEqual(st.get("exit_code"), 16)
        pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        entry = pool["conversations"]["sidebar.conversation.c_cont002"]
        self.assertEqual(entry["status"], "idle")
        self.assertEqual(entry["busy_pid"], 0)

    def test_no_continue_while_conv_in_progress(self):
        """While the conversation is still in progress (conv-status returns in_progress=true), never send a continue by mistake, until it writes DONE and exits 0."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_cont003",
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["busy", "busy", "busy_and_done"]),
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.25",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        status_calls = [r for r in logs if r["cmd"] == "conv-status"]
        cont_calls = [r for r in logs if r["cmd"] == "continue-conv"]
        self.assertGreaterEqual(len(status_calls), 2, f"should check conv-status several times: {logs}")
        self.assertEqual(len(cont_calls), 0, f"a conversation in progress must not trigger a continue: {logs}")
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("continue_count"), 0)
        self.assertEqual(st.get("status"), "done")

    def test_continue_press_error_but_already_selected_proceeds(self):
        """When AXPress returns -25205 but the conversation is already selected, send the continue prompt as usual and complete the task."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_918904a58cc4b3ba",
                "FAKE_INITIAL_PARTIAL_RESULT": "first part done, not finished\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_PRESS_ERR": "-25205",
                "FAKE_CONTINUE_ALREADY_SELECTED": "1",
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.25",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        cont_calls = [r for r in logs if r["cmd"] == "continue-conv"]
        self.assertEqual(len(cont_calls), 1, logs)
        self.assertTrue(cont_calls[0]["already_selected"])
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("continue_count"), 1)
        self.assertEqual(st.get("status"), "done")
        self.assertIsNone(st.get("last_continue_error"))

    def test_continue_press_error_and_not_selected_reports_error_without_sending(self):
        """When AXPress returns -25205 and the conversation is not selected, report an error without sending a continue, keep continue_count at 0, and record last_continue_error."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_unselected",
                "FAKE_INITIAL_PARTIAL_RESULT": "first part done, not finished\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_PRESS_ERR": "-25205",
                "FAKE_CONTINUE_ALREADY_SELECTED": "0",
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.25",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.02", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 124, (p.stdout, p.stderr))
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("continue_count"), 0)
        self.assertIn("-25205", st.get("last_continue_error", ""))
        result_path = Path(st["result_path"])
        self.assertFalse(result_path.read_text(encoding="utf-8").strip().endswith("DONE"))

    def test_sidebar_scroll_finds_old_conv_and_restores_position(self):
        """When the old conversation is not in the visible sidebar area, scroll to find it and restore the scroll position, successfully triggering a continue and completing."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_old_scrolled",
                "FAKE_INITIAL_PARTIAL_RESULT": "first part done\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["scrolled_idle"]),
                "FAKE_CONTINUE_SCROLLED": "1",
                "FAKE_SCROLL_BEFORE": "0.25",
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.25",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        status_calls = [r for r in logs if r["cmd"] == "conv-status"]
        cont_calls = [r for r in logs if r["cmd"] == "continue-conv"]
        self.assertGreaterEqual(len(status_calls), 1)
        self.assertTrue(status_calls[0]["sidebar_scrolled"])
        self.assertAlmostEqual(status_calls[0]["sidebar_scroll_before"], status_calls[0]["sidebar_scroll_after"], places=4)
        self.assertEqual(len(cont_calls), 1)
        self.assertTrue(cont_calls[0]["sidebar_scrolled"])
        self.assertAlmostEqual(cont_calls[0]["sidebar_scroll_before"], cont_calls[0]["sidebar_scroll_after"], places=4)

    def test_conv_not_found_marks_app_state_lost_after_threshold(self):
        """When conv_found stays false past the threshold and the task directory has no file change, the state file records app_state=lost and a log line is printed."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_lost001",
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["not_found"]),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
                "GEMINI_APP_RUN_CONV_LOST_SEC": "0.35",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.2", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 19, (p.stdout, p.stderr))
        self.assertIn("app_state=lost", p.stderr)
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("app_state"), "lost")
        self.assertTrue(bool(st.get("app_state_lost_at")))

    def test_in_progress_writes_alive_heartbeat_and_app_state_fields(self):
        """When conv-status returns in_progress=true, refresh the task directory .alive heartbeat and write app_state/continue_count/app_checked_at; switch to done on completion."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_alive001",
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["busy", "busy", "busy", "busy_and_done"]),
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.25",
            },
        )
        proc = subprocess.Popen(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        seen_alive_ts = []
        seen_working_state = False
        try:
            deadline = time.time() + 10.0
            while proc.poll() is None and time.time() < deadline:
                task_root = self.child_a / ".gemini-task"
                if task_root.is_dir():
                    for sub in task_root.iterdir():
                        alive = sub / ".alive"
                        if alive.is_file():
                            try:
                                val = float(alive.read_text(encoding="utf-8").strip())
                                if not seen_alive_ts or val > seen_alive_ts[-1]:
                                    seen_alive_ts.append(val)
                            except ValueError:
                                pass
                for sf in (self.state_dir / "tasks").glob("*.json"):
                    try:
                        st_mid = json.loads(sf.read_text(encoding="utf-8"))
                        if (
                            st_mid.get("status") == "running"
                            and st_mid.get("app_state") == "working"
                            and st_mid.get("continue_count") == 0
                            and bool(st_mid.get("app_checked_at"))
                        ):
                            seen_working_state = True
                    except Exception:
                        pass
                time.sleep(0.08)
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()

        self.assertEqual(proc.returncode, 0, (out, err))
        self.assertGreaterEqual(len(seen_alive_ts), 2, f"the .alive heartbeat should keep refreshing while in_progress: {seen_alive_ts}")
        self.assertTrue(seen_working_state, "the running state file should contain app_state=working / continue_count=0 / app_checked_at")
        result_path = Path(out.strip())
        alive_path = result_path.parent / ".alive"
        self.assertTrue(alive_path.is_file(), f"missing heartbeat file {alive_path}")
        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("app_state"), "done")
        self.assertEqual(st.get("continue_count"), 0)
        self.assertTrue(bool(st.get("app_checked_at")))

    def test_tool_confirmation_approved_only_in_live_poll(self):
        """An active task is allowed to click the tool confirmation; normal status checks stay read-only."""
        cid = "sidebar.conversation.c_tool_confirm"
        env = self._base_env(connected=[self.parent_a], extra={
            "FAKE_SKIP_INITIAL_RESULT": "1",
            "FAKE_CONV_ID": cid,
            "FAKE_CONV_STATUS_SEQ": json.dumps(["tool_confirmation", "busy_and_done"]),
            "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
            # Basis: shorten the fake helper status polling time.
            "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
            "GEMINI_APP_RUN_NEEDS_ATTENTION_SEC": "0.3",
        })
        p = subprocess.run([str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                            "--timeout", "0.1", "--poll", "0.2"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn(f"conversation {cid} allowed tool Start Process", p.stderr)
        calls = [item for item in self._read_logs() if item["cmd"] == "conv-status"]
        self.assertTrue(calls[0]["tool_allowed"], calls)
        self.assertFalse(calls[1]["tool_allowed"], calls)
        active = subprocess.run([str(CLI_BIN), "conv-activity", "--conv-id", cid], env=dict(
            env, FAKE_CONV_STATUS_SEQ=json.dumps(["tool_confirmation"])), capture_output=True, text=True)
        self.assertIsNone(json.loads(active.stdout)["tool_allowed"])

    def test_file_progress_defers_resume_when_sidebar_says_idle(self):
        env = self._base_env(connected=[self.parent_a], extra={
            # Basis: after simulating one working-directory change, the second status probe has the fake helper write DONE.
            "FAKE_SKIP_INITIAL_RESULT": "1",
            "FAKE_CONV_STATUS_SEQ": json.dumps(["idle_with_file_progress", "busy_and_done"]),
            "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
            "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
        })
        p = subprocess.run([str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                            "--timeout", "0.1", "--poll", "0.2"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertFalse(any(item["cmd"] == "continue-conv" for item in self._read_logs()))

    def test_dispatch_queue_does_not_consume_run_budget(self):
        env = self._base_env(connected=[self.parent_a], extra={
            # Basis: a 1.3s dispatch is slower than the 0.6s execution budget; the fake hands back DONE right after dispatch.
            "FAKE_DISPATCH_DELAY": "1.3",
        })
        p = subprocess.run([str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                            "--timeout", "0.01", "--poll", "0.2"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        state = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text())
        self.assertGreaterEqual(state["queue_seconds"], 1)
        self.assertAlmostEqual(state["deadline_ts"] - state["dispatched_at"], 0.6, places=2)

    def test_needs_attention_timeout_exits_17_without_alive_heartbeat(self):
        """A needs-attention timeout exits 17, does not write the .alive heartbeat, records app_state=needs_attention, and does not trigger a continue."""
        conv_id = "sidebar.conversation.c_attn_timeout"
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CONV_ID": conv_id,
                "FAKE_CONV_STATUS_SEQ": json.dumps(["needs_attention"]),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
                "GEMINI_APP_RUN_NEEDS_ATTENTION_SEC": "0.5",
            },
        )
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 17, (proc.stdout, proc.stderr))
        self.assertIn(f"the Gemini App conversation is waiting for confirmation (needs attention), conversation {conv_id}", proc.stderr)

        events = self._read_logs()
        status_events = [e for e in events if e.get("cmd") == "conv-status"]
        cont_events = [e for e in events if e.get("cmd") == "continue-conv"]
        self.assertGreaterEqual(len(status_events), 2, events)
        self.assertEqual(len(cont_events), 0, events)

        task_root = self.child_a / ".gemini-task"
        task_dirs = [p for p in task_root.iterdir() if p.is_dir()]
        self.assertEqual(len(task_dirs), 1)
        alive_path = task_dirs[0] / ".alive"
        if alive_path.is_file():
            alive_ts = float(alive_path.read_text(encoding="utf-8").strip())
            self.assertLessEqual(
                alive_ts,
                status_events[0]["t"],
                f"the .alive heartbeat must not refresh during needs_attention: alive_ts={alive_ts}, first_status={status_events[0]['t']}",
            )

        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "failed")
        self.assertEqual(st.get("app_state"), "needs_attention")
        self.assertEqual(st.get("exit_code"), 17)
        self.assertIn(conv_id, st.get("error", ""))

        pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertEqual(pool["conversations"][conv_id]["status"], "idle")

    def test_needs_attention_recovers_to_in_progress_and_completes(self):
        """After needs-attention, recovering to in-progress within the threshold resets the timer, resumes the .alive heartbeat, and completes normally with exit 0."""
        conv_id = "sidebar.conversation.c_attn_recover"
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CONV_ID": conv_id,
                "FAKE_CONV_STATUS_SEQ": json.dumps(["needs_attention", "busy", "busy_and_done"]),
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
                "GEMINI_APP_RUN_NEEDS_ATTENTION_SEC": "0.6",
            },
        )
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))

        events = self._read_logs()
        status_events = [e for e in events if e.get("cmd") == "conv-status"]
        cont_events = [e for e in events if e.get("cmd") == "continue-conv"]
        self.assertEqual(len(cont_events), 0, events)
        self.assertGreaterEqual(len(status_events), 3, events)
        self.assertEqual([e.get("tok") for e in status_events[:3]], ["needs_attention", "busy", "busy_and_done"])

        result_path = Path(proc.stdout.strip())
        alive_path = result_path.parent / ".alive"
        self.assertTrue(alive_path.is_file(), "the .alive heartbeat should be written after recovering to in-progress")
        alive_ts = float(alive_path.read_text(encoding="utf-8").strip())
        self.assertGreaterEqual(alive_ts, status_events[1]["t"], "the .alive heartbeat timestamp should refresh after recovering to in-progress")

        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "done")
        self.assertEqual(st.get("app_state"), "done")
        self.assertNotIn("needs_attention_since", st)

    def test_pool_selection_skips_needs_attention_in_progress_and_unfinished_convs(self):
        """Conversation selection excludes needs_attention, in_progress, and old conversations whose previous item has no DONE, choosing only healthy candidates."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        mount = str(self.parent_a.resolve())
        pool_data = {
            "conversations": {
                "sidebar.conversation.c_unfinished": {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 0, "last_used_ts": 100.0, "last_done": False, "last_outcome": "timeout",
                },
                "sidebar.conversation.c_attn": {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 1, "last_used_ts": 101.0, "last_done": True, "last_outcome": "done",
                },
                "sidebar.conversation.c_busy": {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 2, "last_used_ts": 102.0, "last_done": True, "last_outcome": "done",
                },
                "sidebar.conversation.c_good": {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 3, "last_used_ts": 103.0, "last_done": True, "last_outcome": "done",
                },
            }
        }
        (self.state_dir / "conv_pool.json").write_text(json.dumps(pool_data, ensure_ascii=False), encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_SIMULATE_NEW_MENU": "1",
                "FAKE_CONV_STATUS_BY_ID": json.dumps({
                    "sidebar.conversation.c_attn": "needs_attention",
                    "sidebar.conversation.c_busy": "busy",
                    "sidebar.conversation.c_good": "idle",
                }),
            },
        )
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        logs = self._read_logs()
        dispatch_logs = [e for e in logs if e.get("cmd") == "dispatch"]
        self.assertEqual(len(dispatch_logs), 1, logs)
        self.assertEqual(dispatch_logs[0]["preferred_convs"], ["sidebar.conversation.c_good"])
        excluded = set(dispatch_logs[0]["excluded_convs"])
        self.assertIn("sidebar.conversation.c_unfinished", excluded)
        self.assertIn("sidebar.conversation.c_attn", excluded)
        self.assertIn("sidebar.conversation.c_busy", excluded)

        pool_after = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertFalse(pool_after["conversations"]["sidebar.conversation.c_attn"]["last_done"])
        self.assertEqual(pool_after["conversations"]["sidebar.conversation.c_attn"]["last_outcome"], "needs_attention")
        self.assertTrue(pool_after["conversations"]["sidebar.conversation.c_good"]["last_done"])
        self.assertEqual(pool_after["conversations"]["sidebar.conversation.c_good"]["last_outcome"], "done")

    def test_continue_send_fails_3_times_redispatches_new_conv_once_and_succeeds(self):
        """After 3 consecutive continue-send failures (exit code 0), redispatch once in a new chat and successfully write DONE, exit 0."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        old_cid = "sidebar.conversation.c_stuck001"
        mount = str(self.parent_a.resolve())
        (self.state_dir / "conv_pool.json").write_text(json.dumps({
            "conversations": {
                old_cid: {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 1, "last_used_ts": 100.0, "last_done": True, "last_outcome": "done",
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": old_cid,
                "FAKE_INITIAL_PARTIAL_RESULT": "first part done, no DONE written\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_FAIL_CODE0": "1",
                "FAKE_SIMULATE_NEW_MENU": "1",
                "FAKE_REDISPATCH_DONE": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
            },
        )
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        logs = self._read_logs()
        cont_logs = [e for e in logs if e.get("cmd") == "continue-conv"]
        dispatch_logs = [e for e in logs if e.get("cmd") == "dispatch"]
        self.assertEqual(len(cont_logs), 3, logs)
        self.assertEqual(len(dispatch_logs), 2, logs)
        self.assertEqual(dispatch_logs[1]["preferred_convs"], [])
        self.assertIn(old_cid, dispatch_logs[1]["excluded_convs"])
        self.assertTrue(dispatch_logs[1]["allow_folder_menu"])

        state_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        st = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "done")
        self.assertEqual(st.get("redispatch_count"), 1)
        self.assertEqual(st.get("conv_id"), "sidebar.conversation.c_new001")

        pool_after = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertFalse(pool_after["conversations"][old_cid]["last_done"])
        self.assertTrue(pool_after["conversations"]["sidebar.conversation.c_new001"]["last_done"])

    def test_continue_redispatch_fail_exits_immediately_without_timeout(self):
        """After 3 consecutive continue failures, redispatching in a new chat also fails => hand back at once with the existing exit code 14, without waiting out the timeout."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        old_cid = "sidebar.conversation.c_stuck002"
        mount = str(self.parent_a.resolve())
        (self.state_dir / "conv_pool.json").write_text(json.dumps({
            "conversations": {
                old_cid: {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 1, "last_used_ts": 100.0, "last_done": True, "last_outcome": "done",
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": old_cid,
                "FAKE_INITIAL_PARTIAL_RESULT": "first part done, no DONE written\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_FAIL_CODE0": "1",
                "FAKE_SIMULATE_NEW_MENU": "1",
                "FAKE_DISPATCH_FAIL_ON_CALLS": json.dumps([2]),
                "FAKE_DISPATCH_FAIL_CODE": "14",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
            },
        )
        t0 = time.time()
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        elapsed = time.time() - t0
        self.assertEqual(proc.returncode, 14, (proc.stdout, proc.stderr))
        self.assertLess(elapsed, 15.0, f"should not wait out the timeout; actual {elapsed:.1f}s")
        logs = self._read_logs()
        self.assertEqual(len([e for e in logs if e.get("cmd") == "continue-conv"]), 3, logs)
        self.assertEqual(len([e for e in logs if e.get("cmd") == "dispatch"]), 2, logs)
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "failed")
        self.assertEqual(st.get("redispatch_count"), 1)

    def test_continue_fails_again_on_new_conv_exits_16_without_second_redispatch(self):
        """After switching to a new chat, if it also has 3 consecutive continue-send failures => do not switch again; exit 16 and hand back without waiting out the timeout."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        old_cid = "sidebar.conversation.c_stuck003"
        mount = str(self.parent_a.resolve())
        (self.state_dir / "conv_pool.json").write_text(json.dumps({
            "conversations": {
                old_cid: {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 1, "last_used_ts": 100.0, "last_done": True, "last_outcome": "done",
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": old_cid,
                "FAKE_INITIAL_PARTIAL_RESULT": "first part done, no DONE written\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_FAIL_CODE0": "1",
                "FAKE_SIMULATE_NEW_MENU": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
            },
        )
        t0 = time.time()
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        elapsed = time.time() - t0
        self.assertEqual(proc.returncode, 16, (proc.stdout, proc.stderr))
        self.assertLess(elapsed, 15.0, f"should not wait out the timeout; actual {elapsed:.1f}s")
        logs = self._read_logs()
        self.assertEqual(len([e for e in logs if e.get("cmd") == "dispatch"]), 2, logs)
        self.assertEqual(len([e for e in logs if e.get("cmd") == "continue-conv"]), 6, logs)
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "failed")
        self.assertEqual(st.get("exit_code"), 16)
        self.assertEqual(st.get("redispatch_count"), 1)

    def _seed_pool_with_conv(self, cid):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        mount = str(self.parent_a.resolve())
        (self.state_dir / "conv_pool.json").write_text(json.dumps({
            "conversations": {
                cid: {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 1, "last_used_ts": 100.0, "last_done": True, "last_outcome": "done",
                }
            }
        }, ensure_ascii=False), encoding="utf-8")

    def test_continue_maybe_sent_never_redispatches_new_conv(self):
        """When a continue prompt is unconfirmed but may have been sent (MAYBE_SENT) => count it as continued, without accumulating failures or redispatching in a new chat."""
        old_cid = "sidebar.conversation.c_maybe001"
        self._seed_pool_with_conv(old_cid)
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": old_cid,
                "FAKE_INITIAL_PARTIAL_RESULT": "first part done, no DONE written\n",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_MAYBE_SENT": "1",
                "FAKE_SIMULATE_NEW_MENU": "1",
                "FAKE_REDISPATCH_DONE": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
            },
        )
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        logs = self._read_logs()
        self.assertEqual(len([e for e in logs if e.get("cmd") == "dispatch"]), 1, (proc.stderr, logs))
        self.assertGreaterEqual(len([e for e in logs if e.get("cmd") == "continue-conv"]), 1, logs)
        self.assertNotEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("redispatch_count", 0), 0)
        self.assertIn("may already have been sent in conversation", proc.stderr)

    def test_dispatch_maybe_sent_does_not_redispatch_new_conv(self):
        """When the first dispatch send is unconfirmed but may have been sent (MAYBE_SENT) => do not redispatch in a new chat; hand back with 14 to avoid the same task entering two conversations."""
        self._seed_pool_with_conv("sidebar.conversation.c_maybe002")
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_maybe002",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_DISPATCH_FAIL_ON_CALLS": json.dumps([1]),
                "FAKE_DISPATCH_FAIL_CODE": "14",
                "FAKE_DISPATCH_FAIL_MAYBE_SENT": "1",
                "FAKE_SIMULATE_NEW_MENU": "1",
            },
        )
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.5", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 14, (proc.stdout, proc.stderr))
        logs = self._read_logs()
        self.assertEqual(len([e for e in logs if e.get("cmd") == "dispatch"]), 1, logs)

    def test_followup_same_conv_succeeds(self):
        """After --conv-id verifies health, send a follow-up in the same conversation and produce a new result.md."""
        cid = "sidebar.conversation.c_fu001"
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
            },
        )
        # Basis: the unit test uses a 1-minute timeout and 0.2s polling for a quick finish.
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--conv-id", cid, "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        logs = self._read_logs()
        cont_calls = [r for r in logs if r["cmd"] == "continue-conv"]
        self.assertEqual(len(cont_calls), 1, logs)
        self.assertEqual(cont_calls[0]["conv_id"], cid)
        self.assertIn("[Follow-up]", cont_calls[0]["prompt"])
        self.assertIn("DONE", cont_calls[0]["prompt"])
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("dispatch_mode"), "followup")
        self.assertEqual(st.get("conv_id"), cid)

    def test_followup_unhealthy_conv_rejected(self):
        """When the target conversation is needs-attention / running / not found, both conv-health and --conv-id reject it and suggest a new dispatch."""
        cid = "sidebar.conversation.c_bad001"
        # Basis: 17=needs attention, 18=running or not found; both should reject a follow-up.
        for status_token, expect_rc in (("needs_attention", 17), ("busy", 18), ("not_found", 18)):
            env = self._base_env(
                connected=[self.parent_a],
                extra={"FAKE_CONV_STATUS_SEQ": json.dumps([status_token])},
            )
            p1 = subprocess.run([str(CLI_BIN), "conv-health", "--conv-id", cid], env=env, capture_output=True, text=True)
            self.assertEqual(p1.returncode, expect_rc, (status_token, p1.stdout, p1.stderr))
            self.assertIn("dispatch a new one instead", p1.stderr)
            p2 = subprocess.run(
                [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--conv-id", cid, "--timeout", "1", "--poll", "0.2"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(p2.returncode, expect_rc, (status_token, p2.stdout, p2.stderr))
            self.assertIn("dispatch a new one instead", p2.stderr)

    def test_steer_file_stops_and_sends_new_instruction(self):
        """Mid-task steer (--steer-file): first conv-status confirms it is running, then stop-conv, then continue-conv sends the steer text; the original process collects the result."""
        cid = "sidebar.conversation.c_steer001"
        steer_file = self.root / "steer-now"
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": cid,
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["busy"]),
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                # Basis: raise the continue-poll interval so this continue-conv is triggered entirely by steer.
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
            },
        )
        proc = subprocess.Popen(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--steer-file", str(steer_file), "--timeout", "1", "--poll", "0.2"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            # Basis: wait up to 5 seconds for dispatch to write the state file, then inject steer-now.
            deadline = time.time() + 5.0
            while time.time() < deadline and not list((self.state_dir / "tasks").glob("*.json")):
                time.sleep(0.1)
            steer_file.write_text("rewrite as a short summary", encoding="utf-8")
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 0, (out, err))
        logs = self._read_logs()
        cmds = [r["cmd"] for r in logs]
        self.assertIn("stop-conv", cmds, logs)
        cont_calls = [r for r in logs if r["cmd"] == "continue-conv"]
        self.assertEqual(len(cont_calls), 1, logs)
        self.assertIn("Stop what you are doing and do this instead:", cont_calls[0]["prompt"])
        self.assertIn("rewrite as a short summary", cont_calls[0]["prompt"])
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("steered"), 1, st)

    def test_timeout_extends_when_producing(self):
        """When the deadline arrives but it is still producing (result.md grows), extend the deadline automatically, collect the result, and record extended>=1 in state."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_ext001",
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
                # Basis: the unit test uses a 1.5s activity window and 2.0s extension step to speed up verification.
                "GEMINI_APP_ACTIVE_WINDOW_SECS": "1.5",
                "GEMINI_APP_EXTEND_STEP_SECS": "2.0",
            },
        )
        # Basis: base deadline 0.025 minutes (1.5s); write growth content at 0.8s to trigger an extension and DONE at 2.0s to finish.
        proc = subprocess.Popen(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.025", "--poll", "0.2"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            task_root = self.child_a / ".gemini-task"
            deadline = time.time() + 5.0
            td = None
            while time.time() < deadline:
                subs = [p for p in task_root.iterdir() if p.is_dir()] if task_root.is_dir() else []
                if subs:
                    td = subs[0]
                    break
                time.sleep(0.05)
            self.assertIsNotNone(td)
            time.sleep(0.8)
            (td / "result.md").write_text("first batch progress\n", encoding="utf-8")
            time.sleep(1.2)
            (td / "result.md").write_text("first batch progress\nall done\nDONE\n", encoding="utf-8")
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 0, (out, err))
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertGreaterEqual(int(st.get("extended") or 0), 1, st)

    def test_timeout_stops_when_idle(self):
        """With no heartbeat update and no result growth, exit 124 at the deadline with extended=0 as before."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_idle001",
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
                # Basis: the unit test uses a 0.5s activity window and 2.0s step; a base deadline of 1.2s times out with no output.
                "GEMINI_APP_ACTIVE_WINDOW_SECS": "0.5",
                "GEMINI_APP_EXTEND_STEP_SECS": "2.0",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.02", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 124, (p.stdout, p.stderr))
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(int(st.get("extended") or 0), 0, st)

    def test_timeout_extension_respects_3x_cap(self):
        """With continuous output but never DONE, extend at most to 3x the original deadline, then exit 124."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_cap001",
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
                # Basis: base deadline 0.02 minutes (1.2s), 3x cap 3.6s, step 1.2s allows at most 2 extensions.
                "GEMINI_APP_ACTIVE_WINDOW_SECS": "1.5",
                "GEMINI_APP_EXTEND_STEP_SECS": "1.2",
            },
        )
        t0 = time.time()
        proc = subprocess.Popen(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.02", "--poll", "0.2"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            task_root = self.child_a / ".gemini-task"
            step = 0
            while proc.poll() is None and time.time() - t0 < 10.0:
                subs = [p for p in task_root.iterdir() if p.is_dir()] if task_root.is_dir() else []
                if subs:
                    step += 1
                    (subs[0] / "result.md").write_text(f"progress {step}\n" * step, encoding="utf-8")
                time.sleep(0.3)
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 124, (out, err))
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertGreaterEqual(int(st.get("extended") or 0), 1, st)
        self.assertLessEqual(int(st.get("extended") or 0), 2, st)

    def test_pool_50_idle_convs_checks_conv_status_at_most_3_times(self):
        """With 50 idle conversations in the pool, one dispatch calls conv-status at most 3 times."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        mount = str(self.parent_a.resolve())
        # Basis: the task spec requires 50 idle conversations to verify one dispatch calls conv-status at most 3 times.
        convs = {}
        for i in range(50):
            convs[f"sidebar.conversation.c_many_{i:03d}"] = {
                "mount_dir": mount,
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": i,
                "last_used_ts": 1000.0 + i,
                "last_done": True,
                "last_outcome": "done",
            }
        (self.state_dir / "conv_pool.json").write_text(
            json.dumps({"conversations": convs}, ensure_ascii=False),
            encoding="utf-8",
        )
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_STATUS_SEQ": json.dumps(["busy"]),
                "FAKE_CONV_ID": "sidebar.conversation.c_many_003",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        status_calls = [r for r in self._read_logs() if r["cmd"] == "conv-status"]
        self.assertEqual(len(status_calls), 3, f"50 idle conversations should trigger at most 3 conv-status checks per dispatch; actual {len(status_calls)}")

    def test_dispatch_timeout_exits_13_and_releases_lock(self):
        """A dispatch-phase timeout (helper stuck or lock wait timed out) => exit 13 and release dispatch.lock."""
        # 1) the helper is stuck past the overall dispatch limit => exit 13 and release dispatch.lock
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_DISPATCH_DELAY": "5.0",
                # Basis: the unit test uses a 0.8s overall dispatch limit instead of the production 8 minutes to verify timeout exit 13 and lock release.
                "GEMINI_APP_RUN_DISPATCH_TIMEOUT_SEC": "0.8",
                "GEMINI_APP_RUN_HELPER_TIMEOUT_SEC": "5.0",
            },
        )
        t0 = time.time()
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        elapsed = time.time() - t0
        self.assertEqual(p.returncode, 13, (p.stdout, p.stderr))
        self.assertLess(elapsed, 4.0, f"a dispatch timeout should exit 13 quickly; actual {elapsed:.2f}s")
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "failed")
        self.assertEqual(st.get("exit_code"), 13)
        # Verify dispatch.lock was released (a non-blocking acquisition should succeed at once)
        lock_file = self.state_dir / "dispatch.lock"
        with open(lock_file, "w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            # 2) while this process holds the lock, start another dispatch; it should time out and exit 13 within the overall dispatch limit
            env2 = self._base_env(
                connected=[self.parent_a],
                extra={"GEMINI_APP_RUN_DISPATCH_TIMEOUT_SEC": "0.6"},
            )
            t1 = time.time()
            p2 = subprocess.run(
                [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
                env=env2, capture_output=True, text=True,
            )
            elapsed2 = time.time() - t1
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        self.assertEqual(p2.returncode, 13, (p2.stdout, p2.stderr))
        self.assertLess(elapsed2, 4.0, f"a lock-wait timeout should exit 13 quickly; actual {elapsed2:.2f}s")

    def test_sigterm_before_start_exits_13_and_releases_lock(self):
        """SIGTERM before starting (no conv_id) => exit 13 instead of 130 and release dispatch.lock."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_DISPATCH_DELAY": "5.0"},
        )
        proc = subprocess.Popen(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            # Basis: wait up to 5 seconds for the process to enter dispatching, then send SIGTERM.
            deadline = time.time() + 5.0
            while time.time() < deadline and not list((self.state_dir / "tasks").glob("*.json")):
                time.sleep(0.05)
            time.sleep(0.2)
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 13, (proc.returncode, out, err))
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("exit_code"), 13, st)
        self.assertEqual(st.get("status"), "failed", st)
        # Verify dispatch.lock was released
        lock_file = self.state_dir / "dispatch.lock"
        with open(lock_file, "w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def test_pool_prunes_excess_idle_convs_per_mount(self):
        """When a mount directory exceeds the idle cap K=3, remove extras from conv_pool.json, keeping the 3 most recently used idle conversations and all active busy ones."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        other_root = self.root / "other_root"
        other_root.mkdir(parents=True, exist_ok=True)
        mount_a = str(self.parent_a.resolve())
        mount_b = str(other_root.resolve())
        convs = {}
        # Basis: build 10 idle mount_a + 2 active busy + 6 idle mount_b to verify pruning leaves 3 idle per directory and does not touch busy ones.
        for i in range(10):
            convs[f"sidebar.conversation.c_a_idle_{i:02d}"] = {
                "mount_dir": mount_a,
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": 1,
                "last_used_ts": 100.0 + i,
                "last_done": True,
                "last_outcome": "done",
            }
        for i in range(2):
            convs[f"sidebar.conversation.c_a_busy_{i:02d}"] = {
                "mount_dir": mount_a,
                "status": "busy",
                "busy_pid": os.getpid(),
                "task_id": f"t_busy_{i}",
                "turns": 1,
                "last_used_ts": 50.0 + i,
                "last_done": False,
                "last_outcome": "running",
            }
        for i in range(6):
            convs[f"sidebar.conversation.c_b_idle_{i:02d}"] = {
                "mount_dir": mount_b,
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": 1,
                "last_used_ts": 200.0 + i,
                "last_done": True,
                "last_outcome": "done",
            }
        pool_file = self.state_dir / "conv_pool.json"
        pool_file.write_text(json.dumps({"conversations": convs}, ensure_ascii=False), encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a, other_root],
            extra={"FAKE_CONV_ID": "sidebar.conversation.c_a_idle_09", "GEMINI_APP_RUN_RESERVE_SEC": "0"},
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        pool_after = json.loads(pool_file.read_text(encoding="utf-8"))["conversations"]
        a_idle = [cid for cid, e in pool_after.items() if e["mount_dir"] == mount_a and e["status"] == "idle"]
        a_busy = [cid for cid, e in pool_after.items() if e["mount_dir"] == mount_a and e["status"] == "busy"]
        b_idle = [cid for cid, e in pool_after.items() if e["mount_dir"] == mount_b and e["status"] == "idle"]
        self.assertEqual(len(a_idle), 3, a_idle)
        self.assertEqual(sorted(a_idle), ["sidebar.conversation.c_a_idle_07", "sidebar.conversation.c_a_idle_08", "sidebar.conversation.c_a_idle_09"])
        self.assertEqual(sorted(a_busy), ["sidebar.conversation.c_a_busy_00", "sidebar.conversation.c_a_busy_01"])
        self.assertEqual(len(b_idle), 3, b_idle)
        self.assertEqual(sorted(b_idle), ["sidebar.conversation.c_b_idle_03", "sidebar.conversation.c_b_idle_04", "sidebar.conversation.c_b_idle_05"])

    def test_dispatch_calls_rename_conv_and_reuse_renames_again(self):
        """After dispatch gets a conv_id, call rename-conv to rename it; a reused conversation is also renamed, and the title stays within 28 chars."""
        cid = "sidebar.conversation.c_ren001"
        title1 = "AI-Harness·rename-test·#a1b2"
        env1 = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_CONV_ID": cid, "GEMINI_APP_RUN_RESERVE_SEC": "0"},
        )
        p1 = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                "--line", "AI-Harness", "--app-tag", "a1b2", "--conv-title", title1,
                "--timeout", "1", "--poll", "0.2",
            ],
            env=env1, capture_output=True, text=True,
        )
        self.assertEqual(p1.returncode, 0, (p1.stdout, p1.stderr))
        rename_logs = [r for r in self._read_logs() if r["cmd"] == "rename-conv"]
        self.assertEqual(len(rename_logs), 1, rename_logs)
        self.assertEqual(rename_logs[0]["conv_id"], cid)
        self.assertEqual(rename_logs[0]["title"], title1)
        self.assertLessEqual(len(rename_logs[0]["title"]), 28)
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertTrue(st.get("rename_ok"), st)
        self.assertEqual(st.get("conv_title"), title1)
        self.assertEqual(st.get("app_tag"), "a1b2")

        # Reusing the same conversation for a second item also renames it
        title2 = "AI-Harness·second-use·#c3d4"
        p2 = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                "--line", "AI-Harness", "--app-tag", "c3d4", "--conv-title", title2,
                "--timeout", "1", "--poll", "0.2",
            ],
            env=env1, capture_output=True, text=True,
        )
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        rename_logs2 = [r for r in self._read_logs() if r["cmd"] == "rename-conv"]
        self.assertEqual(len(rename_logs2), 2, rename_logs2)
        self.assertEqual(rename_logs2[1]["conv_id"], cid)
        self.assertEqual(rename_logs2[1]["title"], title2)
        pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertEqual(pool["conversations"][cid]["conv_title"], title2)
        self.assertEqual(pool["conversations"][cid]["app_tag"], "c3d4")

    def test_rename_conv_failure_warns_without_failing_task(self):
        """When rename-conv fails, only a warning and rename_error are recorded, without affecting dispatch or result production."""
        cid = "sidebar.conversation.c_ren_fail"
        title = "AI-Harness·rename-fail·#e5f6"
        env = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_CONV_ID": cid, "FAKE_RENAME_FAIL": "1"},
        )
        p = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                "--line", "AI-Harness", "--app-tag", "e5f6", "--conv-title", title,
                "--timeout", "1", "--poll", "0.2",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("renaming conversation", p.stderr)
        self.assertIn("the task continues", p.stderr)
        result_path = Path(p.stdout.strip())
        self.assertTrue(result_path.is_file())
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertFalse(st.get("rename_ok"), st)
        self.assertIn("Rename", st.get("rename_error", ""))

    def test_reserved_conv_excluded_for_new_dispatch_after_done(self):
        """After an item finishes, the conversation enters a reserved_until reservation window; during it pool-free reports unavailable and a new item opens a new chat instead of reusing it."""
        cid = "sidebar.conversation.c_res001"
        # Basis: the unit test uses a 60s reservation instead of the production 2 hours, enough to cover two adjacent dispatches
        env1 = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_CONV_ID": cid, "GEMINI_APP_RUN_RESERVE_SEC": "60"},
        )
        t_before = time.time()
        p1 = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env1, capture_output=True, text=True,
        )
        self.assertEqual(p1.returncode, 0, (p1.stdout, p1.stderr))
        pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertGreater(pool["conversations"][cid].get("reserved_until", 0), t_before + 30.0)

        # During the reservation window pool-free should not count it as idle reusable
        pf = subprocess.run([str(CLI_BIN), "pool-free", "--dir", str(self.child_a), "--json"], env=env1, capture_output=True, text=True)
        self.assertEqual(pf.returncode, 1, (pf.stdout, pf.stderr))
        self.assertEqual(json.loads(pf.stdout)["free_count"], 0)

        # A new dispatch should put c_res001 in excluded_convs and open a new chat
        env2 = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_SIMULATE_NEW_MENU": "1", "GEMINI_APP_RUN_RESERVE_SEC": "60"},
        )
        p2 = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                "--timeout", "1", "--poll", "0.2", "--allow-folder-menu",
            ],
            env=env2, capture_output=True, text=True,
        )
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 2, dispatches)
        self.assertNotIn(cid, dispatches[1]["preferred_convs"])
        self.assertIn(cid, dispatches[1]["excluded_convs"])
        self.assertIn("mode=new_menu", p2.stderr)

    def test_followup_allowed_during_reserve_and_extends_reserved_until(self):
        """During the reservation, the original owner can still use followup (--conv-id), and reserved_until is extended on completion."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        cid = "sidebar.conversation.c_res_fu"
        old_reserved = time.time() + 5.0
        (self.state_dir / "conv_pool.json").write_text(json.dumps({
            "conversations": {
                cid: {
                    "mount_dir": str(self.parent_a.resolve()),
                    "status": "idle",
                    "busy_pid": 0,
                    "task_id": "",
                    "turns": 1,
                    "last_used_ts": time.time() - 10.0,
                    "last_done": True,
                    "last_outcome": "done",
                    "reserved_until": old_reserved,
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        # Basis: after the follow-up, extend by a new 120s reservation, much larger than the original 5s remaining
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "GEMINI_APP_RUN_RESERVE_SEC": "120",
            },
        )
        p = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                "--conv-id", cid, "--timeout", "1", "--poll", "0.2",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        pool_after = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        new_reserved = pool_after["conversations"][cid].get("reserved_until", 0.0)
        self.assertGreater(new_reserved, old_reserved + 60.0, f"reserved_until should extend after followup: old={old_reserved}, new={new_reserved}")

    def test_expired_reserve_returns_to_reusable_pool(self):
        """After reserved_until expires, the conversation returns to the reuse pool and can be selected by pool-free and a new dispatch."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        cid = "sidebar.conversation.c_res_exp"
        (self.state_dir / "conv_pool.json").write_text(json.dumps({
            "conversations": {
                cid: {
                    "mount_dir": str(self.parent_a.resolve()),
                    "status": "idle",
                    "busy_pid": 0,
                    "task_id": "",
                    "turns": 1,
                    "last_used_ts": time.time() - 8000.0,
                    "last_done": True,
                    "last_outcome": "done",
                    "reserved_until": time.time() - 10.0,
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_SIMULATE_NEW_MENU": "1"},
        )
        pf = subprocess.run([str(CLI_BIN), "pool-free", "--dir", str(self.child_a), "--json"], env=env, capture_output=True, text=True)
        self.assertEqual(pf.returncode, 0, (pf.stdout, pf.stderr))
        self.assertIn(cid, json.loads(pf.stdout)["free_conv_ids"])

        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 1, dispatches)
        self.assertEqual(dispatches[0]["preferred_convs"], [cid])
        self.assertIn("mode=reuse", p.stderr)

    def test_rename_conv_subcommand_cli_and_native_arg_validation(self):
        """The gemini-app-run rename-conv subcommand passes through to the helper (including failure pass-through), and the native gemini-ax-helper safely rejects missing arguments."""
        env = self._base_env(connected=[self.parent_a])
        p_ok = subprocess.run(
            [str(CLI_BIN), "rename-conv", "--conv-id", "sidebar.conversation.c_cli01", "--title", "FDE·check·#1a2b"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_ok.returncode, 0, (p_ok.stdout, p_ok.stderr))
        self.assertTrue(json.loads(p_ok.stdout.strip())["renamed"])

        env_fail = self._base_env(connected=[self.parent_a], extra={"FAKE_RENAME_FAIL": "1"})
        p_fail = subprocess.run(
            [str(CLI_BIN), "rename-conv", "--conv-id", "sidebar.conversation.c_cli01", "--title", "FDE·check·#1a2b"],
            env=env_fail, capture_output=True, text=True,
        )
        self.assertEqual(p_fail.returncode, 14, (p_fail.stdout, p_fail.stderr))
        self.assertFalse(json.loads(p_fail.stdout.strip())["renamed"])

        p_bad = subprocess.run([str(HELPER_BIN), "rename-conv"], capture_output=True, text=True)
        self.assertIn(p_bad.returncode, (2, 10), (p_bad.stdout, p_bad.stderr))
        self.assertFalse(json.loads(p_bad.stdout.strip())["ok"])

    def test_fair_lock_priority_and_fcfs_order(self):
        """Two-level priority + FCFS queue lock: high priority (level 0 conv-status/stop-conv) precedes low priority (level 1 dispatch), same level is FCFS, and lock_hold.jsonl is recorded."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        worker_code = (
            "import importlib.util, sys, time; "
            "from pathlib import Path; "
            "from importlib.machinery import SourceFileLoader; "
            "spec = importlib.util.spec_from_loader('gar', SourceFileLoader('gar', sys.argv[1])); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "action, prio, hold = sys.argv[2], int(sys.argv[3]), float(sys.argv[4]); "
            "\nwith m.fair_lock(action, prio) as ok:\n"
            "    assert ok\n"
            "    time.sleep(hold)\n"
        )
        env = dict(os.environ, GEMINI_APP_RUN_STATE_DIR=str(self.state_dir), PYTHONPATH=str(WORK_DIR))
        p_holder = subprocess.Popen([sys.executable, "-c", worker_code, str(CLI_BIN), "dispatch_holder", "1", "1.0"], env=env)
        time.sleep(0.15)
        p_low1 = subprocess.Popen([sys.executable, "-c", worker_code, str(CLI_BIN), "dispatch_low_1", "1", "0.05"], env=env)
        time.sleep(0.1)
        p_low2 = subprocess.Popen([sys.executable, "-c", worker_code, str(CLI_BIN), "dispatch_low_2", "1", "0.05"], env=env)
        time.sleep(0.1)
        p_high1 = subprocess.Popen([sys.executable, "-c", worker_code, str(CLI_BIN), "conv-status_high_1", "0", "0.05"], env=env)
        time.sleep(0.1)
        p_high2 = subprocess.Popen([sys.executable, "-c", worker_code, str(CLI_BIN), "stop-conv_high_2", "0", "0.05"], env=env)
        for p in (p_holder, p_low1, p_low2, p_high1, p_high2):
            self.assertEqual(p.wait(timeout=15), 0)
        records = [
            json.loads(line)
            for line in (self.state_dir / "lock_hold.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        actions = [r["action"] for r in records]
        self.assertEqual(
            actions,
            ["dispatch_holder", "conv-status_high_1", "stop-conv_high_2", "dispatch_low_1", "dispatch_low_2"],
            records,
        )
        for r in records:
            self.assertIn("wait_sec", r)
            self.assertIn("hold_sec", r)

    def test_fair_lock_cleans_dead_ticket(self):
        """When the queue front has a leftover ticket from a dead process, later processes should clean up the dead ticket and acquire the lock successfully."""
        qdir = self.state_dir / "lock_queue"
        qdir.mkdir(parents=True, exist_ok=True)
        dead_p = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_p.wait(timeout=5)
        dead_ticket = qdir / f"0_0000000000000000001_{dead_p.pid}_000001.ticket"
        dead_ticket.write_text(f"{dead_p.pid} dead\n", encoding="utf-8")
        old_ts = time.time() - 5.0
        os.utime(dead_ticket, (old_ts, old_ts))
        worker_code = (
            "import importlib.util, sys; "
            "from importlib.machinery import SourceFileLoader; "
            "spec = importlib.util.spec_from_loader('gar', SourceFileLoader('gar', sys.argv[1])); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "\nwith m.fair_lock('conv-status', 0, wait_sec=2.0) as ok:\n"
            "    assert ok\n"
        )
        env = dict(os.environ, GEMINI_APP_RUN_STATE_DIR=str(self.state_dir), PYTHONPATH=str(WORK_DIR))
        res = subprocess.run([sys.executable, "-c", worker_code, str(CLI_BIN)], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        self.assertFalse(dead_ticket.exists())

    def test_lock_busy_writes_alive_and_alerts_local(self):
        """While the lock is busy, keep writing .alive as long as the process is alive and the result file/task directory keeps changing; record one local alert after repeated lock-wait timeouts."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        alerts_log = self.state_dir / "alerts.jsonl"
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CONV_STATUS_SEQ": json.dumps(["busy"]),
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.3",
                "GEMINI_APP_STATUS_LOCK_WAIT_SEC": "0.25",
                "GEMINI_APP_LOCK_BUSY_ALERT_SECS": "0.8",
            },
        )
        proc = subprocess.Popen(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.5", "--poll", "0.2", "--allow-folder-menu"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        blocker = None
        try:
            # Wait for dispatch to finish and enter running state
            deadline = time.time() + 8.0
            state_file = None
            task_dir = None
            while time.time() < deadline:
                files = list((self.state_dir / "tasks").glob(f"*-{proc.pid}.json"))
                if files:
                    st = json.loads(files[0].read_text(encoding="utf-8"))
                    if st.get("status") == "running":
                        state_file = files[0]
                        task_dir = Path(st["result_path"]).parent
                        break
                time.sleep(0.05)
            self.assertIsNotNone(state_file, "did not enter running state")

            # Hold dispatch.lock for about 3.5s while continuously appending to result.md
            lock_ready = self.root / "blocker.ready"
            lock_code = (
                "import fcntl, pathlib, sys, time; "
                "f = open(sys.argv[1], 'a+'); "
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                "pathlib.Path(sys.argv[2]).write_text('1'); "
                "time.sleep(3.5); "
                "fcntl.flock(f.fileno(), fcntl.LOCK_UN)"
            )
            blocker = subprocess.Popen([sys.executable, "-c", lock_code, str(self.state_dir / "dispatch.lock"), str(lock_ready)])
            ready_dl = time.time() + 5.0
            while time.time() < ready_dl and not lock_ready.exists():
                time.sleep(0.02)
            self.assertTrue(lock_ready.exists())
            alive_file = task_dir / ".alive"
            result_file = task_dir / "result.md"
            initial_alive = alive_file.read_text(encoding="utf-8") if alive_file.exists() else ""
            time.sleep(0.4)
            result_file.write_text("step1\n", encoding="utf-8")
            time.sleep(1.0)
            result_file.write_text("step1\nstep2\n", encoding="utf-8")
            time.sleep(1.4)
            # While the lock is busy, .alive should refresh, lock_busy=True should be recorded, and one mailbox alert should fire
            self.assertTrue(alive_file.exists())
            self.assertNotEqual(alive_file.read_text(encoding="utf-8"), initial_alive)
            st_mid = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertTrue(st_mid.get("lock_busy"), st_mid)
            self.assertTrue(st_mid.get("lock_busy_alerted"), st_mid)
            blocker.wait(timeout=5)
            blocker = None

            # Write DONE to finish normally
            result_file.write_text("step1\nstep2\nDONE\n", encoding="utf-8")
            out, err = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, (proc.returncode, out, err))
        finally:
            if blocker is not None and blocker.poll() is None:
                blocker.kill()
            if proc.poll() is None:
                proc.kill()

        self.assertTrue(alerts_log.exists(), "repeated lock-busy timeouts did not record a local alert")
        alert_calls = [json.loads(line) for line in alerts_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(alert_calls), 1, alert_calls)
        self.assertEqual(alert_calls[0].get("kind"), "lock_busy", alert_calls)
        self.assertIn("dispatch.lock", alert_calls[0].get("text", ""))

    def test_stress_40_concurrent_dispatch_and_polling_with_30s_hold(self):
        """Stress: 40 items dispatch + poll at once (each slow dispatch holds the lock 30s); assert each poller's two status queries are <=3 minutes apart and a stop conversation acquires the lock within 2 minutes."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        slow_brief = self.root / "slow_brief.md"
        slow_brief.write_text("SLOW_DISPATCH\ncomplete the task and write result.md.\n", encoding="utf-8")

        n_pollers = 30
        n_slow_dispatchers = 10
        poller_procs = []
        # 1) start 30 pollers first (dispatch finishes instantly, entering the conv-status polling phase)
        for i in range(n_pollers):
            env = self._base_env(
                connected=[self.parent_a],
                extra={
                    "FAKE_SIMULATE_NEW_MENU": "1",
                    "FAKE_SKIP_INITIAL_RESULT": "1",
                    "FAKE_CONV_STATUS_SEQ": json.dumps(["busy"]),
                    "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "5.0",
                    "GEMINI_APP_RUN_DISABLE_INBOX": "1",
                },
            )
            p = subprocess.Popen(
                [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "4", "--poll", "1.0", "--allow-folder-menu"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            poller_procs.append(p)

        # Wait for all 30 pollers to enter running state
        poller_states = {}
        deadline_ready = time.time() + 25.0
        while time.time() < deadline_ready:
            for p in poller_procs:
                if p.pid in poller_states:
                    continue
                files = list((self.state_dir / "tasks").glob(f"*-{p.pid}.json"))
                if files:
                    try:
                        st = json.loads(files[0].read_text(encoding="utf-8"))
                        if st.get("status") == "running":
                            poller_states[p.pid] = (files[0], st)
                    except Exception:
                        pass
            if len(poller_states) == n_pollers:
                break
            time.sleep(0.2)
        self.assertEqual(len(poller_states), n_pollers, f"only {len(poller_states)}/{n_pollers} pollers entered running")

        # 2) start 10 slow dispatchers at once (each holds the lock 30s; 40 items run together)
        slow_procs = []
        for i in range(n_slow_dispatchers):
            env = self._base_env(
                connected=[self.parent_a],
                extra={
                    "FAKE_SIMULATE_NEW_MENU": "1",
                    "FAKE_SLOW_DISPATCH_MARKER": "SLOW_DISPATCH",
                    "FAKE_SLOW_DISPATCH_DELAY": "30.0",
                    "FAKE_SKIP_INITIAL_RESULT": "1",
                    "FAKE_CONV_STATUS_SEQ": json.dumps(["busy"]),
                    "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "5.0",
                    "GEMINI_APP_RUN_DISPATCH_TIMEOUT_SEC": "120",
                    "GEMINI_APP_RUN_DISABLE_INBOX": "1",
                },
            )
            p = subprocess.Popen(
                [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(slow_brief), "--timeout", "3", "--poll", "1.0", "--allow-folder-menu"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            slow_procs.append(p)

        stop_target_conv = ""
        stop_sent_ts = 0.0
        try:
            # Wait to cross two 30s dispatch lock holds (at least 75s), and at second 15 send SIGTERM to poller 0 to measure stop-conversation latency
            t_slow_start = time.time()
            time.sleep(15.0)
            stop_target_conv = poller_states[poller_procs[0].pid][1].get("conv_id", "")
            stop_sent_ts = time.time()
            poller_procs[0].send_signal(signal.SIGTERM)
            poller_procs[0].wait(timeout=120)

            rem_sleep = (t_slow_start + 75.0) - time.time()
            if rem_sleep > 0:
                time.sleep(rem_sleep)
            # Finish all remaining items
            for p in poller_procs[1:]:
                rpath = Path(poller_states[p.pid][1]["result_path"])
                rpath.parent.mkdir(parents=True, exist_ok=True)
                rpath.write_text("stress_done\nDONE\n", encoding="utf-8")
            for p in poller_procs[1:]:
                self.assertEqual(p.wait(timeout=30), 0)
            for p in slow_procs:
                if p.poll() is None:
                    p.terminate()
            for p in slow_procs:
                try:
                    p.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    p.kill()
        finally:
            for p in poller_procs + slow_procs:
                if p.poll() is None:
                    p.kill()

        logs = self._read_logs()
        # 3) assert click-stop / stop-conv acquires the lock within 2 minutes (120s)
        stop_logs = [e for e in logs if e.get("cmd") in ("click-stop", "stop-conv") and e.get("conv_id") == stop_target_conv]
        self.assertTrue(stop_logs, "no click-stop / stop-conv calls recorded")
        stop_latency = stop_logs[0]["t"] - stop_sent_ts
        self.assertLessEqual(stop_latency, 120.0, f"stop-conv lock acquisition timed out: {stop_latency:.2f}s")

        # 4) assert each live poller's two status queries are at most 3 minutes (180s) apart
        by_conv = {}
        for e in logs:
            if e.get("cmd") == "conv-status" and e.get("conv_id"):
                by_conv.setdefault(e["conv_id"], []).append(e["t"])
        checked_convs = 0
        for p in poller_procs[1:]:
            st = poller_states[p.pid][1]
            cid = st.get("conv_id", "")
            ts_list = sorted(by_conv.get(cid, []))
            self.assertGreaterEqual(len(ts_list), 2, f"{cid} polled fewer than twice: {len(ts_list)}")
            checked_convs += 1
            for a, b in zip(ts_list, ts_list[1:]):
                self.assertLessEqual(b - a, 180.0, f"{cid} two status queries are more than 3 minutes apart: {b - a:.2f}s")
        self.assertEqual(checked_convs, n_pollers - 1)

    def _load_cli_module(self, state_dir: Path):
        loader = importlib.machinery.SourceFileLoader("gemini_app_run_mod", str(CLI_BIN))
        spec = importlib.util.spec_from_loader("gemini_app_run_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        mod.STATE_DIR = state_dir
        mod.TASKS_DIR = state_dir / "tasks"
        mod.LOCK_FILE = state_dir / "dispatch.lock"
        mod.LOCK_QUEUE_DIR = state_dir / "lock_queue"
        mod.LOCK_HOLD_LOG_FILE = state_dir / "lock_hold.jsonl"
        mod.HELPER_METRICS_FILE = state_dir / "helper_metrics.jsonl"
        mod.APP_HEALTH_STATE_FILE = state_dir / "app_health.json"
        mod.POOL_FILE = state_dir / "conv_pool.json"
        mod.ensure_state_dirs()
        return mod

    def test_app_slow_criteria_hit_and_miss(self):
        """Criteria hit/miss: conv-status median over threshold, consecutive dispatch timeouts, and rolling truncation."""
        mod = self._load_cli_module(self.state_dir)
        # 1) fewer than 5 samples is a miss
        for dur in (25.0, 25.0, 25.0, 25.0):
            mod.record_helper_metric("conv-status", dur, ok=True, timeout=False, code=0)
        slow, _reason, _details = mod.evaluate_app_slow()
        self.assertFalse(slow)

        # 2) adding one normal value does not pull it down enough; first check a median <=15.0s is a miss
        mod.save_app_health_state({"last_restart_ts": time.time()})
        time.sleep(0.01)
        for dur in (3.1, 3.0, 25.0, 3.2, 2.9):
            mod.record_helper_metric("conv-status", dur, ok=True, timeout=False, code=0)
        slow, _reason, details = mod.evaluate_app_slow()
        self.assertFalse(slow)
        self.assertAlmostEqual(details["conv_status_median_sec"], 3.1, places=1)

        # 3) the last 5 conv-status times have a median > 15.0s -> hit
        for dur in (22.0, 25.0, 18.0, 20.0, 26.0):
            mod.record_helper_metric("conv-status", dur, ok=True, timeout=False, code=0)
        slow, reason, details = mod.evaluate_app_slow()
        self.assertTrue(slow)
        self.assertIn("median of the last", reason)
        self.assertEqual(details["reason_type"], "conv_status_slow")

        # 4) 2 consecutive dispatch timeouts -> hit (1 is a miss)
        mod.save_app_health_state({"last_restart_ts": time.time()})
        time.sleep(0.01)
        mod.record_helper_metric("dispatch", 150.0, ok=False, timeout=True, code=13)
        self.assertFalse(mod.evaluate_app_slow()[0])
        mod.record_helper_metric("dispatch", 150.0, ok=False, timeout=True, code=13)
        slow_dp, reason_dp, details_dp = mod.evaluate_app_slow()
        self.assertTrue(slow_dp)
        self.assertIn("consecutive dispatch timeouts", reason_dp)
        self.assertEqual(details_dp["reason_type"], "dispatch_timeout_streak")

        # 5) the rolling file auto-truncates past the cap
        for _ in range(mod.HELPER_METRICS_MAX_LINES + 10):
            mod.record_helper_metric("conv-status", 3.0, ok=True, timeout=False, code=0)
        line_count = len(mod.HELPER_METRICS_FILE.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(line_count, mod.HELPER_METRICS_MAX_LINES)

    def test_app_restart_cooldown_blocks_repeat_restart(self):
        """Cooldown works: no repeated restart during the cooldown; restart allowed after it."""
        mod = self._load_cli_module(self.state_dir)
        old_env = os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART")
        os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = "1"
        try:
            now = time.time()
            mod.save_app_health_state({"last_restart_ts": now - 60.0})
            for dur in (24.0, 25.0, 26.0, 22.0, 25.0):
                mod.record_helper_metric("conv-status", dur, ok=True, timeout=False, code=0)

            restart_calls = []
            mod.restart_gemini_app_process = lambda probe_conv_id="": (
                restart_calls.append(probe_conv_id) or (True, "after restart conv-status 3.1s", 3.5)
            )
            mod.record_app_restart_event = lambda *a, **kw: True

            restarted, info = mod.maybe_auto_restart_gemini_app_locked({"conversations": {}}, now_ts=now)
            self.assertFalse(restarted)
            self.assertEqual(info.get("skipped"), "cooldown")
            self.assertEqual(len(restart_calls), 0)

            # restart allowed again after the cooldown (>1800s)
            mod.save_app_health_state({"last_restart_ts": now - 2000.0})
            restarted2, info2 = mod.maybe_auto_restart_gemini_app_locked({"conversations": {}}, now_ts=now)
            self.assertTrue(restarted2)
            self.assertTrue(info2.get("restarted"))
            self.assertEqual(len(restart_calls), 1)
        finally:
            if old_env is None:
                os.environ.pop("GEMINI_APP_RUN_ENABLE_AUTO_RESTART", None)
            else:
                os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = old_env

    def test_preventive_restart_skipped_when_busy_and_runs_when_idle(self):
        """No preventive restart when a conversation is busy; a preventive restart fires when none is busy and the uptime threshold is exceeded."""
        mod = self._load_cli_module(self.state_dir)
        old_env = os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART")
        os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = "1"
        try:
            mod.get_gemini_app_uptime_sec = lambda: 80000.0
            mod.inspect_composer_draft = lambda include_text=False: (False, 0, "")
            restart_calls = []
            mod.restart_gemini_app_process = lambda probe_conv_id="": (
                restart_calls.append(probe_conv_id) or (True, "after restart dump 1.2s", 2.8)
            )
            mod.record_app_restart_event = lambda *a, **kw: True

            busy_pool = {
                "conversations": {
                    "conv-busy-1": {
                        "mount_dir": str(self.parent_a),
                        "status": "busy",
                        "busy_pid": os.getpid(),
                        "task_id": "t-busy-1",
                    }
                }
            }
            restarted_busy, info_busy = mod.maybe_auto_restart_gemini_app_locked(busy_pool)
            self.assertFalse(restarted_busy)
            self.assertEqual(info_busy.get("skipped"), "healthy")
            self.assertEqual(len(restart_calls), 0)

            idle_pool = {
                "conversations": {
                    "conv-idle-1": {
                        "mount_dir": str(self.parent_a),
                        "status": "idle",
                        "busy_pid": 0,
                        "task_id": "",
                    }
                }
            }
            restarted_idle, info_idle = mod.maybe_auto_restart_gemini_app_locked(idle_pool)
            self.assertTrue(restarted_idle)
            self.assertIn("proactive", info_idle.get("reason", ""))
            self.assertEqual(len(restart_calls), 1)
        finally:
            if old_env is None:
                os.environ.pop("GEMINI_APP_RUN_ENABLE_AUTO_RESTART", None)
            else:
                os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = old_env

    def test_preventive_restart_skips_with_composer_draft_and_slow_restart_backs_up_draft(self):
        """A proactive preventive restart is skipped when an input-box draft is detected; before a slow failure restart the draft is safely backed up to disk (0600)."""
        mod = self._load_cli_module(self.state_dir)
        old_env = os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART")
        os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = "1"
        try:
            mod.get_gemini_app_uptime_sec = lambda: 80000.0
            draft_text = "an important unsent prompt draft"
            mod.inspect_composer_draft = lambda include_text=False: (
                True, len(draft_text), draft_text if include_text else ""
            )
            restart_calls = []
            mod.restart_gemini_app_process = lambda probe_conv_id="": (
                restart_calls.append(probe_conv_id) or (True, "after restart dump 1.0s", 2.0)
            )
            mod.record_app_restart_event = lambda *a, **kw: True

            idle_pool = {"conversations": {}}
            restarted, info = mod.maybe_auto_restart_gemini_app_locked(idle_pool)
            self.assertFalse(restarted)
            self.assertEqual(info.get("skipped"), "composer_draft")
            self.assertEqual(info.get("draft_len"), len(draft_text))
            self.assertEqual(len(restart_calls), 0)

            # Inject slow samples to trigger a failure restart: restart is allowed but the draft must be backed up first
            for dur in (25.0, 26.0, 24.0, 28.0, 25.0):
                mod.record_helper_metric("conv-status", dur, ok=True, timeout=False, code=0)
            restarted_slow, info_slow = mod.maybe_auto_restart_gemini_app_locked(idle_pool)
            self.assertTrue(restarted_slow)
            self.assertEqual(len(restart_calls), 1)
            backup_path = Path(info_slow.get("draft_backup_path") or "")
            self.assertTrue(backup_path.is_file(), f"missing draft backup file: {info_slow}")
            self.assertEqual(backup_path.read_text(encoding="utf-8"), draft_text)
            self.assertEqual(backup_path.stat().st_mode & 0o777, 0o600)
        finally:
            if old_env is None:
                os.environ.pop("GEMINI_APP_RUN_ENABLE_AUTO_RESTART", None)
            else:
                os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = old_env

    def test_prepare_pool_waits_for_slot_idle_when_helper_reports_not_idle(self):
        """When prepare-pool-slot returns slot_idle_ready=false, cmd_prepare_pool polls until the slot is idle before returning."""
        mod = self._load_cli_module(self.state_dir)
        calls = []
        status_seq = iter([
            (0, {"ok": True, "conv_found": True, "in_progress": True, "needs_attention": False}),
            (0, {"ok": True, "conv_found": True, "in_progress": False, "needs_attention": False}),
        ])

        def fake_run_helper(args, timeout_sec=None):
            calls.append(list(args))
            if args[0] == "prepare-pool-slot":
                return 0, {
                    "ok": True,
                    "code": 0,
                    "conv_id": "sidebar.conversation.c_waitidle01",
                    "mount_dir": str(self.parent_a),
                    "slot_idle_ready": False,
                }
            if args[0] == "conv-status":
                return next(status_seq)
            return 0, {"ok": True}

        mod.run_helper_json = fake_run_helper
        orig_sleep = mod.time.sleep
        mod.time.sleep = lambda _s: None
        try:
            ns = mod.argparse.Namespace(dir=str(self.parent_a), count=1)
            rc = mod.cmd_prepare_pool(ns)
            self.assertEqual(rc, 0)
            conv_status_calls = [c for c in calls if c[0] == "conv-status"]
            self.assertEqual(len(conv_status_calls), 2, f"should poll until idle: {calls}")
            pool = mod.load_pool()
            self.assertIn("sidebar.conversation.c_waitidle01", pool["conversations"])
        finally:
            mod.time.sleep = orig_sleep

    def test_native_helper_folder_menu_error_distinguishes_menu_empty_from_unconnected(self):
        """The native helper distinguishes "authorized but the menu is empty (not ready)", "authorized but the menu does not match", and "directory not authorized"."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")
        r_empty = subprocess.run(
            [str(HELPER_BIN), "self-test-folder-menu-error", "--dir", str(self.child_a), "--authorized", str(self.parent_a), "--menu", ""],
            capture_output=True, text=True,
        )
        d_empty = json.loads(r_empty.stdout.strip())
        self.assertEqual(r_empty.returncode, 13)
        self.assertEqual(d_empty["folder_mode"], "menu_empty")
        self.assertIn("folder menu is empty", d_empty["error"])
        self.assertIn("wake", d_empty["error"])

        r_mis = subprocess.run(
            [str(HELPER_BIN), "self-test-folder-menu-error", "--dir", str(self.child_a), "--authorized", str(self.parent_a), "--menu", str(self.unconnected)],
            capture_output=True, text=True,
        )
        d_mis = json.loads(r_mis.stdout.strip())
        self.assertEqual(d_mis["folder_mode"], "menu_mismatch")
        self.assertIn("no matching item appeared", d_mis["error"])

        r_unconn = subprocess.run(
            [str(HELPER_BIN), "self-test-folder-menu-error", "--dir", str(self.unconnected), "--authorized", str(self.parent_a), "--menu", str(self.parent_a)],
            capture_output=True, text=True,
        )
        d_unconn = json.loads(r_unconn.stdout.strip())
        self.assertEqual(d_unconn["folder_mode"], "unconnected")
        self.assertIn("not inside any linked parent directory", d_unconn["error"])

    def test_restart_resumes_busy_conversations(self):
        """After a restart, trigger the existing continue logic for each busy conversation in the pool."""
        mod = self._load_cli_module(self.state_dir)
        old_env = os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART")
        os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = "1"
        try:
            for dur in (25.0, 26.0, 24.0, 28.0, 25.0):
                mod.record_helper_metric("conv-status", dur, ok=True, timeout=False, code=0)
            (self.state_dir / "tasks" / "task-1.json").write_text(
                json.dumps({"project_dir": str(self.child_a)}), encoding="utf-8"
            )
            (self.state_dir / "tasks" / "task-2.json").write_text(
                json.dumps({"project_dir": str(self.child_a)}), encoding="utf-8"
            )
            pool = {
                "conversations": {
                    "conv-b1": {"mount_dir": str(self.parent_a), "status": "busy", "busy_pid": os.getpid(), "task_id": "task-1"},
                    "conv-b2": {"mount_dir": str(self.parent_a), "status": "busy", "busy_pid": os.getpid(), "task_id": "task-2"},
                    "conv-idle": {"mount_dir": str(self.parent_a), "status": "idle", "busy_pid": 0, "task_id": ""},
                }
            }
            mod.restart_gemini_app_process = lambda probe_conv_id="": (True, "after restart conv-status 3.1s", 4.0)
            resumed_calls = []
            mod.continue_conv_locked = lambda cid, mdir, prompt: (
                resumed_calls.append((cid, mdir, prompt)) or (0, {"ok": True, "continued": True})
            )
            mod.record_app_restart_event = lambda *a, **kw: True

            restarted, info = mod.maybe_auto_restart_gemini_app_locked(pool)
            self.assertTrue(restarted)
            self.assertEqual(info["resumed_count"], 2)
            self.assertEqual(info["total_busy"], 2)
            self.assertEqual(sorted(c[0] for c in resumed_calls), ["conv-b1", "conv-b2"])
        finally:
            if old_env is None:
                os.environ.pop("GEMINI_APP_RUN_ENABLE_AUTO_RESTART", None)
            else:
                os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = old_env

    def test_restart_records_local_event_with_reason_and_timings(self):
        """Each restart records a local recovery event with the reason and before/after timing."""
        mod = self._load_cli_module(self.state_dir)
        alerts_log = self.state_dir / "alerts.jsonl"
        old_restart_env = os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART")
        os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = "1"
        try:
            for dur in (25.0, 25.0, 25.0, 25.0, 25.0):
                mod.record_helper_metric("conv-status", dur, ok=True, timeout=False, code=0)
            mod.restart_gemini_app_process = lambda probe_conv_id="": (
                True, "after restart conv-status 3.1s (total restart 4.5s)", 4.5
            )
            restarted, _info = mod.maybe_auto_restart_gemini_app_locked({"conversations": {}})
            self.assertTrue(restarted)
            self.assertTrue(alerts_log.exists(), "no local restart event recorded")
            events = [json.loads(line) for line in alerts_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            restart_events = [e for e in events if e.get("kind") == "app_restart"]
            self.assertTrue(restart_events, events)
            text = restart_events[-1].get("text", "")
            self.assertIn("conv-status median 25.0s", text)
            self.assertIn("3.1s", text)
        finally:
            if old_restart_env is None:
                os.environ.pop("GEMINI_APP_RUN_ENABLE_AUTO_RESTART", None)
            else:
                os.environ["GEMINI_APP_RUN_ENABLE_AUTO_RESTART"] = old_restart_env

    def test_numeric_constants_have_basis_comments(self):
        """All new numeric constants carry a Basis: comment, satisfying the Numeric limits gate."""
        src_lines = CLI_BIN.read_text(encoding="utf-8").splitlines()
        new_consts = (
            "HELPER_METRICS_MAX_LINES",
            "HELPER_METRICS_KEEP_LINES",
            "SLOW_CONV_STATUS_WINDOW",
            "SLOW_CONV_STATUS_MEDIAN_SEC",
            "SLOW_DISPATCH_TIMEOUT_STREAK",
            "APP_RESTART_COOLDOWN_SEC",
            "MIN_APP_RESTART_COOLDOWN_SEC",
            "APP_MAX_UPTIME_SEC",
            "MIN_APP_MAX_UPTIME_SEC",
            "APP_QUIT_CMD_TIMEOUT_SEC",
            "APP_QUIT_WAIT_SEC",
            "APP_KILL_WAIT_SEC",
            "APP_LAUNCH_WAIT_SEC",
            "APP_RESTART_POLL_SEC",
            "APP_POST_RESTART_PROBE_TIMEOUT_SEC",
            "MAX_TOTAL_CONTINUE_COUNT",
        )
        for name in new_consts:
            idx = next((i for i, ln in enumerate(src_lines) if ln.startswith(f"{name} =")), None)
            self.assertIsNotNone(idx, f"constant {name} not found")
            prev_line = src_lines[idx - 1] if idx > 0 else ""
            cur_line = src_lines[idx]
            self.assertTrue(
                ("Basis:" in cur_line) or ("Basis:" in prev_line),
                f"constant {name} is missing a Basis: comment",
            )

    def test_ax_helper_allow_button_shortcut_suffix(self):
        """The ax_helper allow button supports an Allow label with a shortcut suffix and rejects unrelated suffixes."""
        helper_bin = CLI_BIN.parent / "gemini-ax-helper"
        self.assertTrue(helper_bin.is_file(), f"compiled {helper_bin} is missing")
        for desc in ("允许，键盘快捷键为 Command Return", "Allow, keyboard shortcut Command Return"):
            p = subprocess.run([str(helper_bin), "self-test-allow-button", "--desc", desc],
                               capture_output=True, text=True, timeout=5)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout).get("tool_allowed"), "matched", desc)
        for bad in ("Allow always", "不允许", "拒绝"):
            p = subprocess.run([str(helper_bin), "self-test-allow-button", "--desc", bad],
                               capture_output=True, text=True, timeout=5)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIsNone(json.loads(p.stdout).get("tool_allowed"), bad)

    def test_ax_helper_allow_button_tab_stop_id(self):
        """The ax_helper allow button supports id tab_stop_允许 / tab_stop_Allow."""
        helper_bin = CLI_BIN.parent / "gemini-ax-helper"
        self.assertTrue(helper_bin.is_file(), f"compiled {helper_bin} is missing")
        for btn_id in ("tab_stop_允许", "tab_stop_Allow"):
            p = subprocess.run([str(helper_bin), "self-test-allow-button", "--id", btn_id],
                               capture_output=True, text=True, timeout=5)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout).get("tool_allowed"), "matched", btn_id)

    def test_ax_helper_dismiss_button_predicate(self):
        """The popup close button is recognized only by id=action-button-2 or the description 取消/Cancel; unlabeled or unrelated buttons must not count as closable."""
        helper_bin = CLI_BIN.parent / "gemini-ax-helper"
        self.assertTrue(helper_bin.is_file(), f"compiled {helper_bin} is missing")

        def matched(*extra_args):
            p = subprocess.run([str(helper_bin), "self-test-dismiss-button", *extra_args],
                               capture_output=True, text=True, timeout=5)
            self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
            return json.loads(p.stdout).get("sheet_dismiss_matched") is True

        self.assertTrue(matched("--id", "action-button-2"))
        self.assertTrue(matched("--desc", "取消"))
        self.assertTrue(matched("--desc", "Cancel"))
        self.assertFalse(matched("--desc", "删除"))
        self.assertFalse(matched("--desc", "Delete"))
        # The old behavior treated the first AXButton in the AXSheet as the close button; an unlabeled button must no longer count as closable.
        self.assertFalse(matched())
        self.assertFalse(matched("--id", "action-button-1"))

    def test_ax_helper_rename_context_menu_real_fixture(self):
        """Based on real-device AXCell/AXMenu fixtures: a same-cell menu with the same conv_id (even frame=0) matches, and a hidden menu from another conversation is rejected."""
        helper_bin = CLI_BIN.parent / "gemini-ax-helper"
        self.assertTrue(helper_bin.is_file(), f"compiled {helper_bin} is missing")
        target_cid = "sidebar.conversation.c_54c384f52324b79c"
        # Real-device structure: an AXMenu at the same level as the button inside the AXCell (id=conv_id, closed frame_w=0, with a Rename item)
        p_match = subprocess.run(
            [
                str(helper_bin), "self-test-rename-fixture",
                "--mode", "menu",
                "--conv-id", target_cid,
                "--menu-id", target_cid,
                "--has-rename", "1",
                "--frame-w", "0",
                "--in-cell", "1",
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_match.returncode, 0, p_match.stderr)
        self.assertTrue(json.loads(p_match.stdout).get("renamed"), "a same-cell AXMenu with the same conv_id should match")

        # Reject another conversation's hidden AXMenu (frame_w=0 and menu_id mismatch)
        p_other = subprocess.run(
            [
                str(helper_bin), "self-test-rename-fixture",
                "--mode", "menu",
                "--conv-id", target_cid,
                "--menu-id", "sidebar.conversation.c_c43af3b40ae0d271",
                "--has-rename", "1",
                "--frame-w", "0",
                "--in-cell", "0",
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_other.returncode, 0, p_other.stderr)
        self.assertFalse(json.loads(p_other.stdout).get("renamed"), "must not match another conversation's hidden AXMenu")

        # A window-level expanded menu (frame_w=178 with Rename) should match even without an id
        p_open = subprocess.run(
            [
                str(helper_bin), "self-test-rename-fixture",
                "--mode", "menu",
                "--conv-id", target_cid,
                "--menu-id", "",
                "--has-rename", "1",
                "--frame-w", "178",
                "--in-cell", "0",
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_open.returncode, 0, p_open.stderr)
        self.assertTrue(json.loads(p_open.stdout).get("renamed"), "an expanded visible AXMenu should match")

    def test_ax_helper_rename_confirm_button_real_fixture(self):
        """Based on real-device AXSheet fixtures: id=tab_stop_确认 / desc=确认 matches; a cancel button and a disabled state are rejected."""
        helper_bin = CLI_BIN.parent / "gemini-ax-helper"
        self.assertTrue(helper_bin.is_file(), f"compiled {helper_bin} is missing")
        p_ok = subprocess.run(
            [
                str(helper_bin), "self-test-rename-fixture",
                "--mode", "confirm",
                "--id", "tab_stop_确认",
                "--desc", "确认",
                "--enabled", "1",
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        self.assertTrue(json.loads(p_ok.stdout).get("renamed"), "the real-device confirm button tab_stop_确认 should match")

        p_cancel = subprocess.run(
            [
                str(helper_bin), "self-test-rename-fixture",
                "--mode", "confirm",
                "--id", "tab_stop_取消",
                "--desc", "取消",
                "--enabled", "1",
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_cancel.returncode, 0, p_cancel.stderr)
        self.assertFalse(json.loads(p_cancel.stdout).get("renamed"), "the cancel button tab_stop_取消 must not match")

        p_disabled = subprocess.run(
            [
                str(helper_bin), "self-test-rename-fixture",
                "--mode", "confirm",
                "--id", "tab_stop_确认",
                "--desc", "确认",
                "--enabled", "0",
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_disabled.returncode, 0, p_disabled.stderr)
        self.assertFalse(json.loads(p_disabled.stdout).get("renamed"), "a disabled confirm button must not match")

    def test_continue_resets_quota_on_result_progress(self):
        """When result.md grows after the last continue, the no-progress continue budget resets; more than 2 continues total are allowed before finally writing DONE successfully."""
        env = self._base_env(connected=[self.parent_a], extra={
            "FAKE_SKIP_INITIAL_RESULT": "1",
            "FAKE_CONV_ID": "sidebar.conversation.c_progress_reset",
            "FAKE_CONV_STATUS_SEQ": json.dumps([
                "idle", "idle_with_result_grow", "idle", "idle", "busy_and_done"
            ]),
            "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
            # Basis: shorten the fake helper status poll interval to speed up the unit test.
            "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
        })
        p = subprocess.run([str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                            "--timeout", "0.2", "--poll", "0.2"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        cont_calls = [item for item in self._read_logs() if item["cmd"] == "continue-conv"]
        self.assertGreaterEqual(len(cont_calls), 3, f"after a progress reset, more than 2 continues should be allowed: {cont_calls}")

    def test_rechecks_conv_status_before_exit_16(self):
        """Before exiting 16, the conversation state is rechecked once; if it is busy, keep waiting until DONE."""
        env = self._base_env(connected=[self.parent_a], extra={
            "FAKE_SKIP_INITIAL_RESULT": "1",
            "FAKE_CONV_ID": "sidebar.conversation.c_recheck_16",
            "FAKE_CONV_STATUS_SEQ": json.dumps([
                "idle", "idle", "idle", "busy_and_done"
            ]),
            "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
            # Basis: shorten the fake helper status poll interval to speed up the unit test.
            "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "0.2",
        })
        p = subprocess.run([str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief),
                            "--timeout", "0.2", "--poll", "0.2"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("rechecked before declaring stop", p.stderr)
    def test_click_stop_called_on_sigterm_and_timeout(self):
        """Item 3 (real stop): on timeout and SIGTERM, call click-stop to stop the conversation before releasing the lease; fall back to stop-conv when the old helper lacks click-stop."""
        cid = "sidebar.conversation.c_stop001"
        # 1) timeout triggers click-stop
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": cid,
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
                # Basis: the unit test uses a 0.5s activity window and 1.2s timeout to quickly verify the real-stop path on timeout.
                "GEMINI_APP_ACTIVE_WINDOW_SECS": "0.5",
                "GEMINI_APP_EXTEND_STEP_SECS": "1.0",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "0.02", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 124, (p.stdout, p.stderr))
        stop_logs = [r for r in self._read_logs() if r["cmd"] == "click-stop"]
        self.assertEqual(len(stop_logs), 1, self._read_logs())
        self.assertEqual(stop_logs[0]["conv_id"], cid)
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertTrue(st.get("stop_verified"), st)

        # 2) after starting, SIGTERM arrives and the old helper lacks click-stop => fall back to stop-conv and exit 130
        self.log_file.unlink()
        env2 = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": cid,
                "FAKE_SKIP_INITIAL_RESULT": "1",
                "FAKE_CLICK_STOP_UNSUPPORTED": "1",
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
            },
        )
        proc = subprocess.Popen(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if any(r["cmd"] == "dispatch" for r in self._read_logs()):
                    break
                time.sleep(0.05)
            time.sleep(0.2)
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 130, (proc.returncode, out, err))
        fallback_logs = [r for r in self._read_logs() if r["cmd"] == "stop-conv"]
        self.assertEqual(len(fallback_logs), 1, self._read_logs())

    def test_segmented_timing_recorded_in_state(self):
        """Item 4 (segmented timing): the task state JSON fully records queue_seconds / queue_wait_seconds / dispatch_seconds / generate_seconds."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_DISPATCH_DELAY": "0.25"},
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        for key in ("queue_seconds", "queue_wait_seconds", "dispatch_seconds", "generate_seconds"):
            self.assertIn(key, st, st)
            self.assertIsInstance(st[key], (int, float), (key, st[key]))
            self.assertGreaterEqual(st[key], 0.0, (key, st[key]))
        self.assertGreaterEqual(st["dispatch_seconds"], 0.2, st)

    def test_quality_gate_auto_followup_passes_on_retry(self):
        """Item 5a (hand-back check follow-up passes): when the first hand-back lacks sections and the acceptance file, automatically strip DONE and follow up in the same conversation, passing after it completes."""
        brief_q = self.root / "brief_q.md"
        brief_q.write_text("# 测试任务\n\n## 怎么算过\n- 生成 `report.txt`\n- 跑 pytest 全部通过\n", encoding="utf-8")
        good_result = (
            "状态: ok\n"
            "## 结果\n已完成\n"
            "## 改动\n新增 report.txt\n"
            "## 验证\npytest 10 passed\n"
            "## 没做完\n无\n"
            "## 要我接手\n无\n"
            "DONE\n"
        )
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_qpass001",
                "FAKE_INITIAL_PARTIAL_RESULT": "随便写一句没有五段\nDONE\n",
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "FAKE_CONTINUE_CREATE_FILE": "report.txt",
                "FAKE_CONTINUE_WRITE_RESULT_TEXT": good_result,
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(brief_q), "--quality-gate", "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        cont_logs = [r for r in self._read_logs() if r["cmd"] == "continue-conv"]
        self.assertEqual(len(cont_logs), 1, self._read_logs())
        self.assertIn("[Hand-back check failed - follow-up 1/2]", cont_logs[0]["prompt"])
        self.assertIn("report.txt", cont_logs[0]["prompt"])
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("quality_followups"), 1, st)
        self.assertFalse(st.get("quality_downgraded", False), st)
        res_text = Path(p.stdout.strip()).read_text(encoding="utf-8")
        self.assertTrue(res_text.startswith("状态: ok"), res_text)

    def test_quality_gate_downgrades_to_partial_after_two_followups(self):
        """Item 5b (2 failed hand-back checks downgrade to partial): after 2 follow-ups still missing sections, set the first line to 状态: partial and hand back to the main line."""
        bad_result = "依然没写五段\nDONE\n"
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_ID": "sidebar.conversation.c_qfail001",
                "FAKE_INITIAL_PARTIAL_RESULT": bad_result,
                "FAKE_CONTINUE_DONE_ON_CALL": "1",
                "FAKE_CONTINUE_RESULT_DIR": str(self.child_a),
                "FAKE_CONTINUE_WRITE_RESULT_TEXT": bad_result,
                "GEMINI_APP_RUN_CONTINUE_CHECK_SEC": "60",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--quality-gate", "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        cont_logs = [r for r in self._read_logs() if r["cmd"] == "continue-conv"]
        self.assertEqual(len(cont_logs), 2, self._read_logs())
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("quality_followups"), 2, st)
        self.assertTrue(st.get("quality_downgraded"), st)
        res_text = Path(p.stdout.strip()).read_text(encoding="utf-8")
        self.assertTrue(res_text.startswith("Status: partial"), res_text)
        self.assertIn("[auto-check downgrade]", res_text)

    def test_brief_model_tier_detects_marker_after_heading(self):
        """The heavy-tier marker is found after a Chinese or English brief heading."""
        loader = importlib.machinery.SourceFileLoader("gemini_app_run_tier", str(CLI_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for heading in ("## 任务书", "## 任务", "## Task", "## Brief"):
            brief = self.root / "tier_brief.md"
            brief.write_text(f"{heading}\n[重] 复杂架构方案\n", encoding="utf-8")
            self.assertEqual(mod.detect_brief_model_tier(brief), "strongest", heading)
        plain = self.root / "plain_brief.md"
        plain.write_text("## Result\n测试任务\n", encoding="utf-8")
        self.assertEqual(mod.detect_brief_model_tier(plain), "default")

    def test_model_tier_heavy_marker_and_unreadable_ax(self):
        """Item 6 (model tier detection and explicit AX-unreadable reporting): a first line with [重]/[方案] records requested_model_tier=strongest and calls read-model; unreadable is explicitly marked model_readable=False."""
        heavy_brief = self.root / "heavy_brief.md"
        heavy_brief.write_text("[重] 复杂架构方案\n正文内容\n", encoding="utf-8")
        env = self._base_env(connected=[self.parent_a])
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(heavy_brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("model tier is AX-unreadable", p.stderr)
        read_logs = [r for r in self._read_logs() if r["cmd"] == "read-model"]
        self.assertEqual(len(read_logs), 1, self._read_logs())
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("requested_model_tier"), "strongest", st)
        self.assertFalse(st.get("model_readable"), st)
        self.assertEqual(st.get("model_tier"), "", st)

    def test_precheck_skips_ghost_conv_not_found_when_gemini_running(self):
        """When a reuse candidate exists while Gemini runs but is gone from the sidebar (conv_found=False), the precheck should skip and exclude that ghost slot."""
        mount = os.path.realpath(str(self.parent_a))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "conv_pool.json").write_text(json.dumps({
            "conversations": {
                "sidebar.conversation.c_ghost": {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 0, "last_used_ts": 100.0, "last_done": True, "last_outcome": "done",
                },
                "sidebar.conversation.c_alive": {
                    "mount_dir": mount, "status": "idle", "busy_pid": 0, "task_id": "",
                    "turns": 1, "last_used_ts": 101.0, "last_done": True, "last_outcome": "done",
                },
            }
        }, ensure_ascii=False), encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_STATUS_BY_ID": json.dumps({
                    "sidebar.conversation.c_ghost": "not_found",
                    "sidebar.conversation.c_alive": "idle",
                }),
                "FAKE_CONV_ID": "sidebar.conversation.c_alive",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 1, dispatches)
        self.assertIn("sidebar.conversation.c_ghost", dispatches[0]["excluded_convs"])
        self.assertEqual(dispatches[0]["preferred_convs"], ["sidebar.conversation.c_alive"])

    def test_codex_setup_and_example_include_long_tool_timeout(self):
        """The Codex MCP config template and setup-agent.sh should include tool_timeout_sec = 3600, avoiding a 60s timeout disconnect on long tasks."""
        repo_root = Path(__file__).resolve().parent
        example_toml = (repo_root / "examples" / "codex-config.toml").read_text(encoding="utf-8")
        setup_sh = (repo_root / "scripts" / "setup-agent.sh").read_text(encoding="utf-8")
        self.assertIn("tool_timeout_sec = 3600", example_toml)
        self.assertIn("tool_timeout_sec = 3600", setup_sh)

    def test_explicit_model_flag_passed_to_dispatch_and_recorded_in_state(self):
        """An explicit --model should pass through to the helper dispatch and record the effective model_tier."""
        env = self._base_env(connected=[self.parent_a])
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--model", "Neon", "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 1, dispatches)
        self.assertEqual(dispatches[0].get("model"), "Neon")
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("requested_model_tier"), "Neon", st)
        self.assertEqual(st.get("model_tier"), "Neon", st)
        self.assertTrue(st.get("model_readable"), st)

    def test_default_model_env_var_and_cli_override_precedence(self):
        """GEMINI_APP_DEFAULT_MODEL applies when --model is not given, and an explicit --model takes precedence over the environment variable."""
        env = self._base_env(connected=[self.parent_a])
        env["GEMINI_APP_DEFAULT_MODEL"] = "Neon"
        p1 = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p1.returncode, 0, (p1.stdout, p1.stderr))
        p2 = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--model", "Hydrogen", "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual([d.get("model") for d in dispatches], ["Neon", "Hydrogen"])

    def test_mcp_server_exposes_and_forwards_optional_model_param(self):
        """mcp_server.py keeps the three-tool list unchanged and exposes an optional model parameter on dispatch/followup."""
        mcp_script = Path(__file__).resolve().parent / "mcp_server.py"
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        proc = subprocess.run(
            [sys.executable, str(mcp_script)],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        resps = [json.loads(ln) for ln in proc.stdout.strip().splitlines()]
        tools = resps[1]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["dispatch", "followup", "status"])
        for t in tools:
            if t["name"] in ("dispatch", "followup"):
                self.assertIn("model", t["inputSchema"]["properties"])
                self.assertNotIn("model", t["inputSchema"]["required"])

    def test_pool_all_busy_stops_after_max_retries(self):
        """Issue #10: after consecutive pool_all_busy reaches the max retries, exit 13 quickly to avoid a loop hammering the sidebar."""
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_POOL_BUSY_ALWAYS": "1",
                "GEMINI_APP_MAX_POOL_BUSY_RETRIES": "2",
                "GEMINI_APP_POOL_BUSY_RETRY_WAIT_SECS": "0.1",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "2", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 13, (p.stdout, p.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 3, f"1 initial + at most 2 retries = 3: {dispatches}")
        self.assertIn("stopped retrying", p.stderr)

    def test_pool_all_busy_aborts_when_gemini_app_manually_closed(self):
        """Issue #10: when Gemini.app is manually closed during retries, exit 13 at once without force-launching the client."""
        pids_file = self.root / "fake_gemini_pids.txt"
        pids_file.write_text("99999\n", encoding="utf-8")
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_POOL_BUSY_ALWAYS": "1",
                "GEMINI_APP_RUN_FAKE_PIDS_FILE": str(pids_file),
                "FAKE_CLEAR_PIDS_ON_DISPATCH": str(pids_file),
                "GEMINI_APP_MAX_POOL_BUSY_RETRIES": "5",
                "GEMINI_APP_POOL_BUSY_RETRY_WAIT_SECS": "0.5",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "2", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 13, (p.stdout, p.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 1, f"no second dispatch after a manual close: {dispatches}")
        self.assertIn("was manually closed", p.stderr)

    def test_invalid_convs_marked_dirty_in_pool_and_excluded(self):
        """Issue #10: when ax_helper returns invalid_convs, mark them dirty in conv_pool.json at once and exit 13 quickly."""
        bad_cid = "sidebar.conversation.c_bad_mount01"
        self._seed_pool_with_conv(bad_cid)
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_STATUS_BY_ID": json.dumps({bad_cid: "idle"}),
                "FAKE_DISPATCH_INVALID_CONVS": json.dumps([bad_cid]),
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 13, (p.stdout, p.stderr))
        dispatches = [r for r in self._read_logs() if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 1, dispatches)
        pool_after = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        entry = pool_after["conversations"][bad_cid]
        self.assertIs(entry.get("last_done"), False, entry)
        self.assertEqual(entry.get("last_outcome"), "mount_mismatch", entry)

    def test_followup_mount_mismatch_marks_slot_dirty_in_pool(self):
        """Issue #10: when followup hits the cross-talk guard folder mismatch, mark that slot dirty in the pool so later dispatches do not rescan it."""
        bad_cid = "sidebar.conversation.c_bad_fu01"
        self._seed_pool_with_conv(bad_cid)
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_STATUS_BY_ID": json.dumps({bad_cid: "idle"}),
                "FAKE_CONTINUE_MOUNT_MISMATCH": "1",
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--conv-id", bad_cid, "--brief", str(self.brief), "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 13, (p.stdout, p.stderr))
        pool_after = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        entry = pool_after["conversations"][bad_cid]
        self.assertIs(entry.get("last_done"), False, entry)
        self.assertEqual(entry.get("last_outcome"), "mount_mismatch", entry)

    def test_check_reports_screen_locked_and_display_asleep(self):
        """cmd_check should clearly report the corresponding state when the screen is locked or the display is asleep."""
        import io
        from contextlib import redirect_stdout
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("gemini_app_run_cov_check", str(CLI_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        orig = mod.run_helper_json
        try:
            mod.run_helper_json = lambda _args: (0, {
                "ok": True,
                "message": "lock notice",
                "gemini_running": True,
                "connected_folders": [],
                "screen_locked": True,
                "display_asleep": False,
            })
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod.cmd_check(None)
            self.assertEqual(rc, 0)
            self.assertIn("locked", buf.getvalue())

            mod.run_helper_json = lambda _args: (0, {
                "ok": True,
                "message": "display-sleep notice",
                "gemini_running": True,
                "connected_folders": [],
                "screen_locked": False,
                "display_asleep": True,
            })
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = mod.cmd_check(None)
            self.assertEqual(rc2, 0)
            self.assertIn("display asleep", buf2.getvalue())

            mod.run_helper_json = lambda _args: (0, {
                "ok": True,
                "message": "password-free grace notice",
                "gemini_running": True,
                "connected_folders": [],
                "screen_locked": True,
                "display_asleep": False,
                "password_required": False,
                "grace_remaining_sec": 120,
            })
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = mod.cmd_check(None)
            self.assertEqual(rc3, 0)
            self.assertIn("password-free screen-saver/display-sleep grace period", buf3.getvalue())
            self.assertIn("120s", buf3.getvalue())
        finally:
            mod.run_helper_json = orig

    def test_setup_agent_handles_empty_and_invalid_mcp_json(self):
        """setup-agent.sh should treat an empty Antigravity/Cursor MCP config file as an empty object, and on corrupt JSON keep a backup and report a clear error."""
        setup_script = WORK_DIR / "scripts" / "setup-agent.sh"
        with tempfile.TemporaryDirectory(prefix="gapp-setup-json-") as td:
            fake_home = Path(td)
            agy_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
            cur_cfg = fake_home / ".cursor" / "mcp.json"
            agy_cfg.parent.mkdir(parents=True, exist_ok=True)
            cur_cfg.parent.mkdir(parents=True, exist_ok=True)
            agy_cfg.write_text("", encoding="utf-8")
            cur_cfg.write_text("   \n", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)

            p_agy = subprocess.run(
                ["bash", str(setup_script), "--agent", "antigravity"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(p_agy.returncode, 0, (p_agy.stdout, p_agy.stderr))
            d_agy = json.loads(agy_cfg.read_text(encoding="utf-8"))
            self.assertIn("gemini-app", d_agy.get("mcpServers", {}))

            p_cur = subprocess.run(
                ["bash", str(setup_script), "--agent", "cursor"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(p_cur.returncode, 0, (p_cur.stdout, p_cur.stderr))
            d_cur = json.loads(cur_cfg.read_text(encoding="utf-8"))
            self.assertIn("gemini-app", d_cur.get("mcpServers", {}))

            # Corrupt non-empty JSON should fail and keep a .json.bak
            agy_cfg.write_text("{broken json", encoding="utf-8")
            p_bad = subprocess.run(
                ["bash", str(setup_script), "--agent", "antigravity"],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p_bad.returncode, 0, (p_bad.stdout, p_bad.stderr))
            self.assertIn("the original was backed up", p_bad.stderr + p_bad.stdout)
            self.assertTrue(agy_cfg.with_suffix(".json.bak").is_file())

    def test_install_sh_inplace_dry_run_skips_self_copy(self):
        """Running install.sh in place inside the install directory should detect the same directory and skip overwriting/deleting subdirectories."""
        install_sh = WORK_DIR / "install.sh"
        p = subprocess.run(
            ["bash", str(install_sh), "--prefix", str(WORK_DIR), "--dry-run"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("in place", p.stdout)

    def test_uninstall_refuses_to_delete_home_dir(self):
        """uninstall.sh must refuse deletion when GEMINIDOCK_DIR points to HOME, leaving HOME and its files unchanged."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-home-") as td:
            fake_home = Path(td)
            planted = fake_home / "keep-me.txt"
            planted.write_text("keep", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINIDOCK_DIR"] = str(fake_home)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "uninstall.sh")],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(fake_home.is_dir(), "the HOME directory must not be deleted")
            self.assertTrue(planted.is_file(), "files inside HOME must not be deleted")

    def test_setup_mcp_refuses_to_delete_home_dir(self):
        """setup-mcp.sh --uninstall must refuse deletion when GEMINI_APP_MCP_DIR points to HOME."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-mcp-") as td:
            fake_home = Path(td)
            planted = fake_home / "keep-me.txt"
            planted.write_text("keep", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINI_APP_MCP_DIR"] = str(fake_home)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "setup-mcp.sh"), "--uninstall"],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(fake_home.is_dir(), "the HOME directory must not be deleted")
            self.assertTrue(planted.is_file(), "files inside HOME must not be deleted")

    def test_uninstall_removes_install_dir_with_marker(self):
        """uninstall.sh should delete a legitimate install directory that contains the gemini-app-run marker."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-ok-") as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            install_dir = Path(td) / "geminidock-install"
            install_dir.mkdir()
            (install_dir / "gemini-app-run").write_text("#!/bin/sh\n", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINIDOCK_DIR"] = str(install_dir)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "uninstall.sh")],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertFalse(install_dir.exists(), "a marked install directory should be deleted")

    def test_uninstall_refuses_dir_without_marker(self):
        """uninstall.sh should refuse deletion and keep the contents of a directory without the gemini-app-run marker."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-nomarker-") as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            install_dir = Path(td) / "not-an-install"
            install_dir.mkdir()
            planted = install_dir / "important.txt"
            planted.write_text("keep", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINIDOCK_DIR"] = str(install_dir)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "uninstall.sh")],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(install_dir.is_dir(), "an unmarked directory must not be deleted")
            self.assertTrue(planted.is_file(), "files inside an unmarked directory must not be deleted")

    def test_setup_colab_refuses_dir_without_marker(self):
        """setup-colab.sh --uninstall should refuse deletion of a COLAB_DIR without the run-colab-mcp.sh marker."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-colab-") as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            install_dir = Path(td) / "geminidock-install"
            colab_dir = install_dir / "colab-mcp"
            colab_dir.mkdir(parents=True)
            planted = colab_dir / "important.txt"
            planted.write_text("keep", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINIDOCK_DIR"] = str(install_dir)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "setup-colab.sh"), "--uninstall"],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(colab_dir.is_dir(), "an unmarked directory must not be deleted")
            self.assertTrue(planted.is_file(), "files inside an unmarked directory must not be deleted")

    def test_uninstall_refuses_home_even_with_marker(self):
        """Even if HOME contains a gemini-app-run marker, uninstall.sh must refuse deletion due to the HOME guard; the marker must not let it pass."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-home-marker-") as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            (fake_home / "gemini-app-run").write_text("#!/bin/sh\n", encoding="utf-8")
            (fake_home / "keep-me.txt").write_text("keep", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINIDOCK_DIR"] = str(fake_home)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "uninstall.sh")],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(fake_home.is_dir(), "the HOME directory must not be deleted")
            self.assertTrue((fake_home / "keep-me.txt").is_file(), "files inside HOME must not be deleted")
            self.assertTrue((fake_home / "gemini-app-run").is_file(), "the marker file inside HOME must not be deleted")

    def test_setup_mcp_refuses_home_even_with_marker(self):
        """Even if HOME contains a package.json marker, setup-mcp.sh --uninstall must refuse deletion due to the HOME guard."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-mcp-marker-") as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            (fake_home / "package.json").write_text("{}", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINI_APP_MCP_DIR"] = str(fake_home)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "setup-mcp.sh"), "--uninstall"],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(fake_home.is_dir(), "the HOME directory must not be deleted")
            self.assertTrue((fake_home / "package.json").is_file(), "the marker file inside HOME must not be deleted")

    def test_uninstall_refuses_home_ancestor_with_marker(self):
        """uninstall.sh must refuse deletion of HOME's parent directory (even with a marker); the marker alone must not let it pass."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-ancestor-marker-") as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            (root / "gemini-app-run").write_text("#!/bin/sh\n", encoding="utf-8")
            (root / "keep-me.txt").write_text("keep", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINIDOCK_DIR"] = str(root)
            p = subprocess.run(
                ["bash", str(WORK_DIR / "uninstall.sh")],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(root.is_dir(), "HOME's parent directory must not be deleted")
            self.assertTrue(fake_home.is_dir(), "the HOME directory must not be deleted")
            self.assertTrue((root / "keep-me.txt").is_file(), "files inside the parent directory must not be deleted")

    def test_uninstall_refuses_relative_path_with_marker(self):
        """uninstall.sh must refuse deletion of a relative path (even with a marker)."""
        with tempfile.TemporaryDirectory(prefix="gapp-guard-relative-marker-") as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            rel = root / "relative-install"
            rel.mkdir()
            (rel / "gemini-app-run").write_text("#!/bin/sh\n", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["GEMINIDOCK_DIR"] = "relative-install"
            p = subprocess.run(
                ["bash", str(WORK_DIR / "uninstall.sh")],
                env=env, capture_output=True, text=True, cwd=str(root),
            )
            self.assertNotEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertTrue(rel.is_dir(), "a relative-path directory must not be deleted")
            self.assertTrue((rel / "gemini-app-run").is_file(), "the marker file inside a relative-path directory must not be deleted")

    def test_native_helper_wake_transition_race_and_fail_safe(self):
        """Native helper wake state machine: strict fail-safe entry, transient nil debounce during the unshield transition without an early exit, zero-delay abort on a definite real lock, fail-safe abort on a persistent-nil timeout, and authoritative diagnostics retained."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")

        def run_wake(frames, extra_args=None):
            cmd = [str(HELPER_BIN), "self-test-wake-transition", "--frames-json", json.dumps(frames)]
            if extra_args:
                cmd.extend(extra_args)
            p = subprocess.run(cmd, capture_output=True, text=True)
            data = json.loads(p.stdout.strip())
            return p.returncode, data

        t0 = 1_700_000_000.0
        grace_ok_lt = t0 + 3600.0

        # 1) real password lock at entry (keybag=1) -> immediate fail-safe interception, no wake action
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": True, "keybag_lock_state": 1, "screen_locked_time": t0 - 1.0, "screen_saver_running": False, "has_window": False, "timestamp": t0},
        ])
        self.assertEqual(rc, 11)
        self.assertEqual(d.get("window_unavailable_reason"), "password_locked")
        self.assertIs(d.get("password_required"), True)
        self.assertEqual(d["step_timings_ms"]["spawn_wake_count"], 0)
        self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 0)

        # 2) transient nil at entry (lock_ui_showing=None / screen_locked_time=None) -> the entry stays strictly fail-safe with no wake
        for bad_entry in (
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": None, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": None, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
        ):
            rc, d = run_wake([bad_entry])
            self.assertEqual(rc, 11, d)
            self.assertEqual(d.get("window_unavailable_reason"), "password_locked", d)
            self.assertIs(d.get("password_required"), True, d)
            self.assertEqual(d["step_timings_ms"]["spawn_wake_count"], 0, d)
            self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 0, d)

        # 3) password-free display-sleep grace wake transition: CGSSessionScreenLockedTime becomes nil for 2 frames, then CGSSessionScreenIsLocked becomes false and the main window is obtained -> no early exit and no stop_saver on transient frames
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 0.15},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 0.70},
            {"screen_locked": False, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 0.85},
            {"screen_locked": False, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 1.00},
        ])
        self.assertEqual(rc, 0, d)
        self.assertIs(d.get("ok"), True)
        self.assertEqual(d["step_timings_ms"]["spawn_wake_count"], 1)
        self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 0)

        # 4) password-free screen-saver wake transition: isScreenLockUIShowing returns nil for one frame, then the shield lifts -> window obtained successfully
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": None, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 0.15},
            {"screen_locked": False, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 0.30},
        ])
        self.assertEqual(rc, 0, d)
        self.assertEqual(d["step_timings_ms"]["spawn_wake_count"], 1)
        self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 1)

        # 5) a definite real password lock appears mid-wake (lock_ui_showing=True or keybag=1) -> abort immediately that frame with zero debounce, without consuming later unshielded frames
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": True, "keybag_lock_state": 1, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 0.15},
            {"screen_locked": False, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 0.30},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_aborted_password_locked", d)
        self.assertIs(d.get("password_required"), True)
        self.assertEqual(d.get("keybag_lock_state"), 1)
        self.assertIn("a real password lock was detected mid-wake", d.get("error", ""))
        self.assertEqual(d["step_timings_ms"]["poll_steps"], 0)

        # 6) a persistent transient nil mid-wake past the debounce limit (>=1.2s) -> strict fail-safe abort, retaining the failure snapshot diagnostics
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 0.15},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 1.40},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_aborted_indeterminate", d)
        self.assertIs(d.get("screen_locked"), True)
        self.assertIs(d.get("password_required"), True)
        self.assertIn("aborted fail-safe", d.get("error", ""))

        # 7) wake times out with the display still asleep -> attributed to wake_timeout_display_asleep
        rc, d = run_wake([
            {"screen_locked": False, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": False, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 6.5},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_timeout_display_asleep", d)
        self.assertIs(d.get("display_asleep"), True)
        self.assertIn("display is asleep", d.get("error", ""))

        # 8) after the wake the screen is unshielded and lit but there is still no main window -> attributed to wake_timeout_no_window
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": False, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 6.5},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_timeout_no_window", d)
        self.assertIs(d.get("screen_locked"), False)
        self.assertIs(d.get("display_asleep"), False)
        self.assertIn("WindowServer has not exposed the Gemini main window", d.get("error", ""))

        # 9) the grace period hits <=5s mid-wake -> abort immediately with zero debounce as wake_aborted_password_locked
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": t0 + 10.0, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": t0 + 10.0, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 5.1},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_aborted_password_locked", d)
        self.assertIs(d.get("password_required"), True)
        self.assertIn("grace period expired or locks immediately", d.get("error", ""))

        # 10) a password-free grace wake past 0.6s still locked triggers the fallback stop_saver once, and a timeout still locked is attributed to wake_timeout_screen_locked
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 0.7},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0 + 6.5},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_timeout_screen_locked", d)
        self.assertIs(d.get("screen_locked"), True)
        self.assertIs(d.get("password_required"), False)
        self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 1)

    def test_dispatch_exit11_preserves_ax_lock_diagnostics_in_state_and_log(self):
        """When dispatch returns code=11 with ax_helper lock/sleep diagnostic fields, gemini-app-run must keep all diagnostic fields in the task state JSON and the failure log."""
        diag_payload = {
            "error": "Gemini.app is running but the main window could not be obtained (during the macOS password-free wake transition the lock grace state stayed unconfirmed)",
            "screen_locked": True,
            "display_asleep": False,
            "password_required": True,
            "keybag_lock_state": 0,
            "grace_remaining_sec": 0,
            "screen_saver_running": True,
            "window_unavailable_reason": "wake_aborted_indeterminate",
        }
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_DISPATCH_FAIL_ON_CALLS": "[1]",
                "FAKE_DISPATCH_FAIL_CODE": "11",
                "FAKE_DISPATCH_FAIL_EXTRA_JSON": json.dumps(diag_payload, ensure_ascii=False),
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--timeout", "1", "--poll", "0.5"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 11, (p.stdout, p.stderr))
        self.assertIn("screen_locked=True", p.stderr)
        self.assertIn("keybag_lock_state=0", p.stderr)
        self.assertIn("window_unavailable_reason=wake_aborted_indeterminate", p.stderr)

        task_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(task_files), 1, task_files)
        st = json.loads(task_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "failed")
        self.assertEqual(st.get("exit_code"), 11)
        self.assertIs(st.get("screen_locked"), True)
        self.assertIs(st.get("display_asleep"), False)
        self.assertIs(st.get("password_required"), True)
        self.assertEqual(st.get("keybag_lock_state"), 0)
        self.assertEqual(st.get("grace_remaining_sec"), 0)
        self.assertIs(st.get("screen_saver_running"), True)
        self.assertEqual(st.get("window_unavailable_reason"), "wake_aborted_indeterminate")

    def test_prepare_pool_exit11_logs_ax_lock_diagnostics(self):
        """When prepare-pool hits prepare-pool-slot returning code=11 with lock/sleep diagnostic fields, the failure log must keep the corresponding diagnostic fields."""
        prep_fail = {
            "ok": False,
            "code": 11,
            "error": "Gemini.app is running but the main window could not be obtained (the macOS display is currently asleep)",
            "screen_locked": False,
            "display_asleep": True,
            "password_required": False,
            "keybag_lock_state": 0,
            "screen_saver_running": False,
            "window_unavailable_reason": "wake_timeout_display_asleep",
        }
        env = self._base_env(
            connected=[self.parent_a],
            extra={"FAKE_PREPARE_POOL_FAIL_JSON": json.dumps(prep_fail, ensure_ascii=False)},
        )
        p = subprocess.run(
            [str(CLI_BIN), "prepare-pool", "--dir", str(self.parent_a), "--count", "1"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 11, (p.stdout, p.stderr))
        self.assertIn("display_asleep=True", p.stderr)
        self.assertIn("window_unavailable_reason=wake_timeout_display_asleep", p.stderr)

    def test_native_helper_wake_display_asleep_stopsaver_retry_and_malformed_input(self):
        """Native helper wake state machine regression: displayAsleep+has_window must not falsely return wake_ok; black-screen to lit-screen throttles stopSaver retries; an abort releases keep-alive; malformed frames converge in bounded steps without looping."""
        self.assertTrue(HELPER_BIN.exists(), f"{HELPER_BIN} not compiled")

        def run_wake(frames, extra_args=None, timeout=5.0):
            cmd = [str(HELPER_BIN), "self-test-wake-transition", "--frames-json", json.dumps(frames)]
            if extra_args:
                cmd.extend(extra_args)
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            data = json.loads(p.stdout.strip())
            return p.returncode, data

        t0 = 1_700_000_000.0
        grace_ok_lt = t0 + 3600.0

        # 1) displayAsleep=True and has_window=True (stale AX handle) must never falsely return wake_ok; a timeout is attributed to wake_timeout_display_asleep
        rc, d = run_wake([
            {"screen_locked": False, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0},
            {"screen_locked": False, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 0.30},
            {"screen_locked": False, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 6.50},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_timeout_display_asleep", d)
        self.assertIs(d.get("display_asleep"), True)
        self.assertEqual(d["step_timings_ms"]["spawn_wake_count"], 1)

        # 2) displayAsleep=True + has_window=True -> return wake_ok only after display_asleep flips to False
        rc, d = run_wake([
            {"screen_locked": False, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0},
            {"screen_locked": False, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 0.30},
            {"screen_locked": False, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 0.60},
        ])
        self.assertEqual(rc, 0, d)
        self.assertIs(d.get("ok"), True)
        self.assertIs(d.get("display_asleep"), False)
        self.assertEqual(d["step_timings_ms"]["poll_steps"], 1)

        # 3) in the black-screen state (display_asleep=True + screen_saver_running=True) the first frame does not consume stopSaver; after the screen lights up, retry throttled at 0.8s until the shield lifts
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 0.15},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 0.30},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 0.50},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 1.15},
            {"screen_locked": False, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": None, "screen_saver_running": False, "has_window": True, "timestamp": t0 + 1.30},
        ])
        self.assertEqual(rc, 0, d)
        self.assertEqual(d["step_timings_ms"]["spawn_wake_count"], 1)
        self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 2)

        # 4) under a persistent screen shield, stopSaver is capped at 3; indeterminate debounce frames never call stopSaver, and an abort releases keep-alive
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 0.90},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 1.80},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 2.70},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 6.50},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_timeout_screen_locked", d)
        self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 3)

        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": None, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 0.20},
            {"screen_locked": True, "display_asleep": False, "lock_ui_showing": None, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": True, "has_window": False, "timestamp": t0 + 1.50},
        ])
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_aborted_indeterminate", d)
        self.assertEqual(d["step_timings_ms"]["stop_saver_count"], 0)
        self.assertEqual(d["step_timings_ms"]["abort_release_count"], 1)

        # 5) malformed input must not loop: a single frame below timeout, repeated frozen timestamps with a huge timeout, and backward timestamps must all terminate in bounded steps
        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
        ], timeout=3.0)
        self.assertEqual(rc, 11, d)
        self.assertEqual(d.get("window_unavailable_reason"), "wake_timeout_screen_locked", d)
        self.assertLessEqual(d["step_timings_ms"]["poll_steps"], 256)

        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
        ], extra_args=["--timeout-sec", "99999"], timeout=3.0)
        self.assertEqual(rc, 11, d)
        self.assertLessEqual(d["step_timings_ms"]["poll_steps"], 256)

        rc, d = run_wake([
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0 - 10.0},
            {"screen_locked": True, "display_asleep": True, "lock_ui_showing": False, "keybag_lock_state": 0, "screen_locked_time": grace_ok_lt, "screen_saver_running": False, "has_window": False, "timestamp": t0 - 20.0},
        ], extra_args=["--timeout-sec", "99999"], timeout=3.0)
        self.assertEqual(rc, 11, d)
        self.assertLessEqual(d["step_timings_ms"]["poll_steps"], 256)

    def test_followup_dispatch_exit11_preserves_ax_lock_diagnostics_in_state_and_log(self):
        """When a --conv-id follow-up fails with code=11 carrying lock/sleep diagnostic fields, gemini-app-run must keep all diagnostic fields in the state JSON and log."""
        cid = "sidebar.conversation.c_fu_lock11"
        cont_fail = {
            "ok": False,
            "code": 11,
            "error": "could not read the Gemini main window or sidebar; cannot continue (macOS is currently under a real password lock)",
            "screen_locked": True,
            "display_asleep": True,
            "password_required": True,
            "keybag_lock_state": 1,
            "grace_remaining_sec": 0,
            "screen_saver_running": False,
            "window_unavailable_reason": "password_locked",
        }
        env = self._base_env(
            connected=[self.parent_a],
            extra={
                "FAKE_CONV_STATUS_SEQ": json.dumps(["idle"]),
                "FAKE_CONTINUE_FAIL_JSON": json.dumps(cont_fail, ensure_ascii=False),
            },
        )
        p = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.child_a), "--brief", str(self.brief), "--conv-id", cid, "--timeout", "1", "--poll", "0.2"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 11, (p.stdout, p.stderr))
        self.assertIn("screen_locked=True", p.stderr)
        self.assertIn("display_asleep=True", p.stderr)
        self.assertIn("keybag_lock_state=1", p.stderr)
        self.assertIn("window_unavailable_reason=password_locked", p.stderr)

        task_files = list((self.state_dir / "tasks").glob("*.json"))
        self.assertEqual(len(task_files), 1, task_files)
        st = json.loads(task_files[0].read_text(encoding="utf-8"))
        self.assertEqual(st.get("status"), "failed")
        self.assertEqual(st.get("exit_code"), 11)
        self.assertIs(st.get("screen_locked"), True)
        self.assertIs(st.get("display_asleep"), True)
        self.assertIs(st.get("password_required"), True)
        self.assertEqual(st.get("keybag_lock_state"), 1)
        self.assertEqual(st.get("window_unavailable_reason"), "password_locked")

    def test_composer_ready_and_read_model_timeouts_cover_wake_poll_window(self):
        """The helper-call timeouts in inspect_composer_draft and probe_model_tier must be >= 10s, greater than kWakePollTimeoutSec(6.0s)."""
        loader = importlib.machinery.SourceFileLoader("gemini_app_run_timeout_check", str(CLI_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        recorded: list[tuple[list[str], float | None]] = []

        def fake_run_helper_json(args, timeout_sec=None):
            recorded.append((list(args), timeout_sec))
            if args and args[0] == "composer-ready":
                return 0, {"ok": True, "composer_has_draft": False, "composer_draft_len": 0}
            return 0, {"ok": True, "model_readable": True, "model_tier": "Pro"}

        orig = mod.run_helper_json
        mod.run_helper_json = fake_run_helper_json
        try:
            mod.inspect_composer_draft(include_text=False)
            mod.probe_model_tier()
        finally:
            mod.run_helper_json = orig

        by_cmd = {args[0]: timeout for args, timeout in recorded}
        self.assertIn("composer-ready", by_cmd)
        self.assertIn("read-model", by_cmd)
        self.assertGreaterEqual(by_cmd["composer-ready"], 10.0)
        self.assertGreaterEqual(by_cmd["read-model"], 10.0)

    def test_ax_helper_static_guards_keepalive_early_exit_and_skip_post_wait(self):
        """Source static guard: process-level anti-display-sleep assertion boundaries, early exit on lock for continue/stop/rename, skipPostWait pass-through in the dispatch reuse branch, window-creation guard not overwritten, and consistent diagnostics."""
        src = (WORK_DIR / "ax_helper.swift").read_text(encoding="utf-8")

        # 1) P0-1: process-level anti-display-sleep assertion implementation and fail-safe ordering boundary
        self.assertIn("import IOKit.pwr_mgt", src)
        self.assertIn("kIOPMAssertionTypePreventUserIdleDisplaySleep", src)
        self.assertIn("IOPMAssertionCreateWithName", src)
        self.assertIn("IOPMAssertionRelease", src)
        self.assertIn("func acquireDisplaySleepAssertionIfNeeded()", src)
        self.assertIn("func releaseDisplaySleepAssertion()", src)

        for fn_sig in (
            "func getMainWindowWithSafeWakeDetailed(_ axApp: AXUIElement) -> WakeLoopOutcome<AXUIElement> {",
            "func ensureMainWindowDetailed(_ axApp: AXUIElement, app: NSRunningApplication) -> WakeLoopOutcome<AXUIElement> {",
        ):
            start = src.index(fn_sig)
            body = src[start:start + 2600]
            snap_pos = body.index("let entrySnap = readScreenLockSleepSnapshot()")
            fail_safe_pos = body.index("if entrySnap.isPasswordRequiredFailSafe {")
            get_mw_pos = body.index("getMainWindow(axApp)")
            acq_pos = body.index("acquireDisplaySleepAssertionIfNeeded()")
            self.assertLess(snap_pos, fail_safe_pos, fn_sig)
            self.assertLess(fail_safe_pos, get_mw_pos, fn_sig)
            self.assertLess(fail_safe_pos, acq_pos, fn_sig)

        # 2) P1-4: the pre-create second guard must never overwrite preCreateSnap with a stale wakeFailure ??
        pre_guard_start = src.index("let preCreateSnap = readScreenLockSleepSnapshot()")
        pre_guard_block = src[pre_guard_start:pre_guard_start + 800]
        self.assertNotIn("wakeFailure ??", pre_guard_block)

        # 3) P0-2: continue-conv / stop-conv / rename-conv must exit early before ensureSidebarVisible when getMainWindowWithSafeWakeDetailed fails
        for cmd_marker in ('if cmd == "continue-conv" {', 'if cmd == "stop-conv" || cmd == "click-stop" {', 'if cmd == "rename-conv" {'):
            start = src.index(cmd_marker)
            block = src[start:start + 3000]
            wake_pos = block.index("switch getMainWindowWithSafeWakeDetailed(axApp)")
            sidebar_pos = block.index("guard ensureSidebarVisible(axApp)")
            between = block[wake_pos:sidebar_pos]
            self.assertIn("case .failed(let failure):", between, cmd_marker)
            self.assertIn("emitAndExit(JSONResult(", between, cmd_marker)
            self.assertIn("code: 11,", between, cmd_marker)
            self.assertIn("window_unavailable_reason: failure.reason.rawValue", between, cmd_marker)

        # 4) P1-1: both dispatch branches must pass skipPostWait through to inputAndSendPromptBackground
        disp_start = src.index('if cmd == "dispatch" {')
        disp_end = src.index("func toolConfirmationName(", disp_start)
        disp_block = src[disp_start:disp_end]
        send_lines = [ln.strip() for ln in disp_block.splitlines() if "inputAndSendPromptBackground(" in ln]
        self.assertEqual(len(send_lines), 2, send_lines)
        for ln in send_lines:
            self.assertIn("skipPostWait: skipPostWait", ln, send_lines)

        # 5) P1-5: dump uses ensureMainWindowDetailed; conv-status carries screen_locked/display_asleep diagnostics
        dump_start = src.index('if cmd == "dump" {')
        dump_block = src[dump_start:dump_start + 900]
        self.assertIn("ensureMainWindowDetailed(axApp, app: app)", dump_block)
        cs_start = src.index('if cmd == "conv-status" {')
        cs_end = src.index('if cmd == "continue-conv" {', cs_start)
        cs_block = src[cs_start:cs_end]
        self.assertIn("screen_locked: failure.snapshot.screenLocked", cs_block)
        self.assertIn("display_asleep: failure.snapshot.displayAsleep", cs_block)

    def test_functional_chinese_literals_are_kept(self):
        """Guard: Chinese matched against the Gemini UI or Gemini output must stay verbatim.

        These strings are data, not text. Translating them would break matching
        against a Chinese-language Gemini UI or a Chinese result.md.
        """
        helper_src = HELPER_SRC.read_text(encoding="utf-8")
        keep_literals = (
            "取消", "分配任务", "接下来做什么", "问问", "文件夹", "移除此选择", "移除", "选择",
            "切换到对话", "需要注意", "进行中", "正在", "发起新对话", "切换到任务", "选择模型",
            "下一个模型", "允许", "tab_stop_继续", "继续", "继续，", "继续,", "无法完成备份",
            "备份上限", "备份失败", "不备份继续", "重命名", "tab_stop_确认", "tab_stop_允许",
            "更多", "选项", "菜单", "tab_stop_取消",
        )
        for literal in keep_literals:
            self.assertIn(literal, helper_src, f"functional literal missing from ax_helper.swift: {literal}")

        cli_lines = CLI_BIN.read_text(encoding="utf-8").splitlines()

        def line_with(*needles):
            return next((ln for ln in cli_lines if all(n in ln for n in needles)), None)

        status_re = line_with("re.match(r", "状态", "blocked")
        self.assertIsNotNone(status_re, "status regex not found")
        for alt in ("状态", "完成", "部分完成", "停下", "关卡", "没做成"):
            self.assertIn(alt, status_re, status_re)

        accept_re = line_with("re.search(r", "怎么算过", "验收")
        self.assertIsNotNone(accept_re, "acceptance-heading regex not found")
        for alt in ("怎么算过", "验收标准", "验收"):
            self.assertIn(alt, accept_re, accept_re)

        criteria_re = line_with("re.search(r", "单测", "pytest")
        self.assertIsNotNone(criteria_re, "acceptance-criteria regex not found")
        for alt in ("测试", "单测", "pytest", "通过"):
            self.assertIn(alt, criteria_re, criteria_re)

        verify_re = line_with("re.search(r", "验证", "要我接手")
        self.assertIsNotNone(verify_re, "verification-section regex not found")
        for alt in ("验证", "没做完", "要我接手"):
            self.assertIn(alt, verify_re, verify_re)

        statusline_re = line_with("re.match(r", "状态", "first_idx")
        self.assertIsNotNone(statusline_re, "status-line regex not found")
        self.assertIn("状态", statusline_re, statusline_re)

    def test_no_unexpected_cjk_in_code_files(self):
        """Completeness: the code files carry no CJK outside the functional allowlist.

        The allowlist is the union of the KEEP-LIST A UI literals, the KEEP-LIST B
        parser alternatives, the model-tier markers, the AGENTS-snippet marker, and
        the Chinese test fixtures. Any new Chinese literal fails this check.
        """
        allowlist = {
            "下一个模型", "不允许", "不备份继续", "使用", "依然没写五段", "保存",
            "停下", "允许", "全部通过", "关卡", "分配任务", "切换到任务",
            "切换到对话", "删除", "单测", "发起新对话", "取消", "吗",
            "备份上限", "备份失败", "复杂架构方案", "完成", "已完成", "当子代理",
            "怎么算过", "打开应用", "拒绝", "接下来做什么", "改动", "文件夹", "任务", "任务书",
            "新增", "方案", "无", "无法完成备份", "更多", "正在",
            "正文内容", "没做完", "没做成", "测试", "测试任务", "状态",
            "生成", "确定", "确认", "移除", "移除此选择", "结果",
            "继续", "菜单", "要我接手", "要运行", "跑", "进行中",
            "选择", "选择模型", "选项", "通过", "部分完成", "重",
            "重命名", "键盘快捷键为", "问问", "随便写一句没有五段", "需要注意", "验收",
            "验收标准", "验证",
        }
        cjk_run = re.compile(r"[\u4e00-\u9fff]+")
        offenders = []
        for name in (
            "gemini-app-run", "test_gemini_app_run.py", "ax_helper.swift", "colab_mcp_bridge.py",
            "setup-colab.sh", "scripts/doctor.sh", "install.sh", "scripts/setup-agent.sh",
            "setup-mcp.sh", "mcp_server.py", "uninstall.sh", "run_status.py",
            "test_mcp_server.py", "test_colab_mcp_bridge.py",
        ):
            text = (WORK_DIR / name).read_text(encoding="utf-8")
            for run in cjk_run.findall(text):
                if run not in allowlist:
                    offenders.append(f"{name}: {run}")
        self.assertEqual(offenders, [], "unexpected CJK outside the allowlist: " + ", ".join(offenders))

    def test_prompt_contains_ax_identity_markers(self):
        """Contract: the prompt builders emit the AX identity markers ax_helper looks for."""
        helper_src = HELPER_SRC.read_text(encoding="utf-8")
        start = helper_src.index("func conversationMatchesMountDir")
        block = helper_src[start:start + 900]
        markers = re.findall(r'joined\.contains\("([^"]+)"\)', block)
        # The echoed prompt-text markers; the path/id markers are structural.
        prompt_markers = [m for m in markers if not m.startswith((".", "["))]
        self.assertTrue(prompt_markers, "no echoed prompt markers found in conversationMatchesMountDir")

        loader = importlib.machinery.SourceFileLoader("gemini_app_run_markers", str(CLI_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        prompt = mod.build_prompt(self.child_a, str(self.parent_a), "task-1")
        followup = mod.build_followup_prompt(self.child_a, str(self.parent_a), "task-1")
        for marker in prompt_markers:
            self.assertIn(marker, prompt, f"build_prompt is missing the ax_helper marker {marker!r}")
            self.assertIn(marker, followup, f"build_followup_prompt is missing the ax_helper marker {marker!r}")

    def test_quality_gate_accepts_english_and_chinese_results(self):
        """The quality gate accepts an English result.md and still accepts a Chinese one."""
        loader = importlib.machinery.SourceFileLoader("gemini_app_run_quality", str(CLI_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        project = self.root / "quality_proj"
        project.mkdir()
        (project / "report.txt").write_text("x", encoding="utf-8")

        english_brief = self.root / "brief_en.md"
        english_brief.write_text(
            "# Task\n\n## Acceptance criteria\n- create `report.txt`\n- run pytest and it passes\n",
            encoding="utf-8",
        )
        english_result = self.root / "result_en.md"
        english_result.write_text(
            "Status: ok\n"
            "## Result\ndone\n"
            "## Changes\nadded report.txt\n"
            "## Verification\npytest 10 passed\n"
            "## Unfinished\nnone\n"
            "## Handover\nnone\n",
            encoding="utf-8",
        )
        ok, issues = mod.check_result_quality(english_result, english_brief, project)
        self.assertTrue(ok, issues)

        chinese_brief = self.root / "brief_zh.md"
        chinese_brief.write_text(
            "# 测试任务\n\n## 怎么算过\n- 生成 `report.txt`\n- 跑 pytest 全部通过\n",
            encoding="utf-8",
        )
        chinese_result = self.root / "result_zh.md"
        chinese_result.write_text(
            "状态: ok\n"
            "## 结果\n已完成\n"
            "## 改动\n新增 report.txt\n"
            "## 验证\npytest 10 passed\n"
            "## 没做完\n无\n"
            "## 要我接手\n无\n",
            encoding="utf-8",
        )
        ok2, issues2 = mod.check_result_quality(chinese_result, chinese_brief, project)
        self.assertTrue(ok2, issues2)

    def test_step_timing_note_orders_and_filters(self):
        """_step_timing_note orders canonical keys first, sorts extras, and skips non-numeric entries."""
        loader = importlib.machinery.SourceFileLoader("gemini_app_run_timings", str(CLI_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod._step_timing_note({}), "")
        self.assertEqual(mod._step_timing_note({"step_timings_ms": {}}), "")
        self.assertEqual(mod._step_timing_note({"step_timings_ms": {"bad": "nan-text"}}), "")

        note = mod._step_timing_note(
            {
                "step_timings_ms": {
                    "conv_id_ms": 12.4,
                    "zeta_ms": 7.0,
                    "snapshot_ms": 100.2,
                    "alpha_ms": 3.0,
                    "bad": "oops",
                    "send_ms": 50.6,
                }
            }
        )
        self.assertEqual(
            note,
            ", steps: snapshot_ms=100ms, send_ms=51ms, conv_id_ms=12ms, alpha_ms=3ms, zeta_ms=7ms",
        )

    def test_needs_attention_warning_has_space_after_semicolon(self):
        """The needs_attention warning keeps a space after the semicolon before 'no .alive heartbeat'."""
        src = CLI_BIN.read_text(encoding="utf-8")
        self.assertIn('f" no .alive heartbeat is written;', src)
        self.assertNotIn('f"no .alive heartbeat is written;', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
