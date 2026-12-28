#!/usr/bin/env python3
"""Stdio MCP server for gemini-app-run with concurrent non-blocking dispatch, model selection, and timeout safety."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
_DEFAULT_BIN = SCRIPT_DIR / "gemini-app-run"
CLI_BIN = Path(
    os.environ.get("GEMINI_APP_RUN_BIN")
    or (str(_DEFAULT_BIN) if _DEFAULT_BIN.exists() else (shutil.which("gemini-app-run") or str(_DEFAULT_BIN)))
)
STATE_DIR = Path(os.environ.get("GEMINI_APP_RUN_STATE_DIR", "/tmp/gemini-app-run-state"))

_STANDARD_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
]

DEFAULT_WAIT_SECONDS = 145.0
BACKGROUND_PROBE_SECONDS = 2.5
MAX_SYNC_WAIT_SECONDS = 165.0
BRIEF_TTL_SECONDS = 86400.0

_SEQ_LOCK = threading.Lock()
_SEQ_COUNTER = 0
_STDOUT_LOCK = threading.Lock()


def _next_stamp() -> str:
    global _SEQ_COUNTER
    with _SEQ_LOCK:
        _SEQ_COUNTER += 1
        seq = _SEQ_COUNTER
    return f"{int(time.time())}-{os.getpid()}-{seq}-{uuid.uuid4().hex[:8]}"


def _reap_detached_proc(proc: subprocess.Popen, out_path: Path | None = None) -> None:
    """Wait on detached background child in a daemon thread so no zombie (<defunct>) accumulates."""
    try:
        proc.wait()
    except Exception:
        return
    finally:
        if out_path is not None:
            with contextlib.suppress(OSError):
                out_path.unlink(missing_ok=True)


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cur = [p for p in env.get("PATH", "").split(":") if p]
    for p in _STANDARD_PATHS:
        if p not in cur:
            cur.append(p)
    env["PATH"] = ":".join(cur)
    return env


SERVER_INFO = {"name": "gemini-app", "version": "1.2.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "dispatch",
        "description": (
            "Dispatch a new task to the local Gemini App task mode. By default it waits up to 145 seconds; if it does not finish in time, the background process is kept and it returns gracefully with"
            " a running status and task_id/conv_id (without triggering the client's 3-minute error); pass background=true to return to the background immediately after a 2.5-second health check."
            " While waiting, status queries on the same connection are not blocked."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "Absolute path to the target project folder"},
                "brief_text": {"type": "string", "description": "Brief text content"},
                "timeout": {"type": "number", "description": "Total timeout of the background task itself in minutes; default 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "Optional: explicitly set the background total timeout in minutes (takes precedence over timeout; works around clients that read timeout as milliseconds)",
                },
                "model": {
                    "type": "string",
                    "description": "Optional: model name for Gemini.app to use (e.g. Neon / Hydrogen); if omitted, GEMINI_APP_DEFAULT_MODEL or the current UI model is used",
                },
                "background": {
                    "type": "boolean",
                    "description": "Whether to dispatch asynchronously in the background (short check only, non-blocking); default false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "Maximum seconds MCP waits in synchronous mode (default 145, max 165; on timeout the task is not killed, it switches to returning running)",
                    "default": 145,
                },
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": (
            "Continue with a follow-up in an existing Gemini App conversation (conv_id). By default it waits up to 145 seconds; on timeout it does not kill the process and switches to returning running;"
            " pass background=true for asynchronous background execution."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "Conversation ID to follow up on"},
                "dir": {"type": "string", "description": "Absolute path to the target project folder"},
                "text": {"type": "string", "description": "Follow-up text"},
                "timeout": {"type": "number", "description": "Total timeout of the background task itself in minutes; default 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "Optional: explicitly set the background total timeout in minutes (takes precedence over timeout)",
                },
                "model": {
                    "type": "string",
                    "description": "Optional: model name for Gemini.app to use (e.g. Neon / Hydrogen); if omitted, GEMINI_APP_DEFAULT_MODEL or the current UI model is used",
                },
                "background": {
                    "type": "boolean",
                    "description": "Whether to dispatch asynchronously in the background (short check only, non-blocking); default false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "Maximum seconds MCP waits in synchronous mode (default 145, max 165; on timeout the task is not killed, it switches to returning running)",
                    "default": 145,
                },
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "Show the status of a gemini-app-run task; when task_id is given, return that task's structured status and the generated result.md content directly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "Whether to include all historical tasks (applies when task_id is not given)", "default": False},
                "task_id": {"type": "string", "description": "Optional: task ID (e.g. 20261214-120416) or PID to query a single task's details and result.md"},
            },
        },
    },
]


def _cleanup_old_files(folder: Path, max_age_sec: float = BRIEF_TTL_SECONDS) -> None:
    if not folder.is_dir():
        return
    cutoff = time.time() - max_age_sec
    for item in folder.iterdir():
        with contextlib.suppress(OSError):
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()


def _read_json_safe(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _task_records(pattern: str = "*.json") -> list:
    """Task state records matching the pattern, newest first."""
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir():
        return []
    paths = sorted(tasks_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return [_read_json_safe(path) for path in paths]


def _find_task_by_pid(pid: int) -> dict:
    for data in _task_records():
        if data.get("pid") == pid:
            return data
    return {}


def _find_conv_id_for_result(result_path: str) -> str:
    if not result_path:
        return ""
    for data in _task_records():
        if data.get("result_path") == result_path and data.get("conv_id"):
            return str(data["conv_id"])
    return ""


def _read_text_safe(path_str: str) -> str:
    if not path_str:
        return ""
    p = Path(path_str)
    if p.is_file():
        return p.read_text(encoding="utf-8", errors="replace")
    return ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _resolve_timeout_minutes(args: dict) -> float:
    raw = args.get("timeout_min")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = args.get("timeout")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 15.0
    val = float(raw)
    if val <= 0:
        raise ValueError("timeout/timeout_min must be greater than 0")
    return val


def _resolve_wait_seconds(args: dict) -> float:
    raw = args.get("wait_seconds")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_WAIT_SECONDS
    return float(raw)


def _require_str_arg(args: dict, key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"missing required string parameter: {key}")
    return val


def _build_running_payload(pid: int, task_meta: dict, conv_id: str, log_path: Path, reason: str) -> dict:
    found_cid = conv_id or str(task_meta.get("conv_id") or "")
    result_path = str(task_meta.get("result_path") or "")
    return {
        "status": "running",
        "pid": pid,
        "task_id": str(task_meta.get("task_id") or ""),
        "conv_id": found_cid,
        "result_path": result_path,
        "log_path": str(log_path),
        "message": reason,
    }


def _prepare_dispatch(brief_text: str):
    """Write the brief and return the brief, stdout and log paths of this run."""
    briefs_dir = STATE_DIR / "mcp-briefs"
    logs_dir = STATE_DIR / "mcp-logs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_files(briefs_dir)
    _cleanup_old_files(logs_dir)
    stamp = _next_stamp()
    brief_path = briefs_dir / f"brief-{stamp}.md"
    brief_path.write_text(brief_text, encoding="utf-8")
    return brief_path, logs_dir / f"out-{stamp}.log", logs_dir / f"run-{stamp}.log"


def _dispatch_cmd(project_dir: str, brief_path: Path, timeout: float, conv_id: str, model: str) -> list:
    cmd = [str(CLI_BIN), "--dir", project_dir, "--brief", str(brief_path), "--timeout", str(timeout)]
    if conv_id:
        cmd.extend(["--conv-id", conv_id])
    if (model or "").strip():
        cmd.extend(["--model", model.strip()])
    return cmd


def _start_process(cmd: list, out_path: Path, log_path: Path) -> subprocess.Popen:
    out_file = out_path.open("w", encoding="utf-8")
    log_file = log_path.open("w", encoding="utf-8")
    try:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=out_file,
            stderr=log_file,
            text=True,
            env=_subprocess_env(),
            start_new_session=True,
        )
    finally:
        out_file.close()
        log_file.close()


def _wait_exit(proc: subprocess.Popen, seconds: float) -> int | None:
    """Poll until the process exits or the deadline passes; None means still running."""
    deadline = time.monotonic() + seconds
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(0.25, remaining))


def _probe_running(proc: subprocess.Popen, task_meta: dict) -> tuple:
    """(rc, task_meta) for a process that has not exited yet."""
    if task_meta:
        return proc.poll(), task_meta
    # Probe the persisted task_id/conv_id once; if it exits during the probe, report the exit.
    probe_end = time.monotonic() + 0.5
    while time.monotonic() < probe_end:
        rc = proc.poll()
        if rc is not None:
            return rc, task_meta
        task_meta = _find_task_by_pid(proc.pid)
        if task_meta:
            return None, task_meta
        time.sleep(0.05)
    return None, task_meta


def _running_result(
    proc: subprocess.Popen,
    task_meta: dict,
    conv_id: str,
    out_path: Path,
    log_path: Path,
    background: bool,
    effective_wait: float,
) -> dict:
    threading.Thread(target=_reap_detached_proc, args=(proc, out_path), daemon=True).start()
    reason = (
        "The task has moved to background execution; do not re-dispatch. Later call status(task_id=...) or read result_path to accept the result."
        if background
        else f"Waited {effective_wait:.0f}s and the task is still running in the background (the 3-minute MCP timeout was avoided); do not re-dispatch. Later call status(task_id=...) to check progress."
    )
    payload = _build_running_payload(proc.pid, task_meta, conv_id, log_path, reason)
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}


def _result_path(stdout_text: str, task_meta: dict) -> str:
    """Prefer the last stdout line, then task_meta.result_path, so stderr hints never interfere."""
    if stdout_text:
        cand = stdout_text.splitlines()[-1].strip()
        if cand and (Path(cand).is_file() or not task_meta.get("result_path")):
            return cand
    return str(task_meta.get("result_path") or "")


def _done_result(rc: int, task_meta: dict, conv_id: str, stdout_text: str, stderr_text: str) -> dict:
    if rc != 0:
        err = stderr_text or stdout_text or f"exit {rc}"
        return {"isError": True, "content": [{"type": "text", "text": f"Execution failed (exit {rc}): {err}"}]}
    result_path = _result_path(stdout_text, task_meta)
    found_cid = conv_id or str(task_meta.get("conv_id") or "") or _find_conv_id_for_result(result_path)
    payload = {
        "status": "done",
        "task_id": str(task_meta.get("task_id") or ""),
        "result_path": result_path,
        "conv_id": found_cid,
        "result": _read_text_safe(result_path),
    }
    if task_meta.get("model_tier"):
        payload["model_tier"] = str(task_meta["model_tier"])
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}


def _run_dispatch(
    project_dir: str,
    brief_text: str,
    timeout: float,
    conv_id: str = "",
    background: bool = False,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    model: str = "",
) -> dict:
    brief_path, out_path, log_path = _prepare_dispatch(brief_text)
    cmd = _dispatch_cmd(project_dir, brief_path, timeout, conv_id, model)
    proc = _start_process(cmd, out_path, log_path)

    effective_wait = BACKGROUND_PROBE_SECONDS if background else min(max(0.1, float(wait_seconds)), MAX_SYNC_WAIT_SECONDS)
    rc = _wait_exit(proc, effective_wait)
    task_meta = _find_task_by_pid(proc.pid)
    if rc is None:
        rc, task_meta = _probe_running(proc, task_meta)
    if rc is None:
        return _running_result(proc, task_meta, conv_id, out_path, log_path, background, effective_wait)

    # Process has exited: clean up the temporary brief and stdout scratch and read the result
    stdout_text = _read_text_safe(str(out_path)).strip()
    stderr_text = _read_text_safe(str(log_path)).strip()
    for path in (brief_path, out_path):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    return _done_result(rc, task_meta, conv_id, stdout_text, stderr_text)


def _find_task_by_id(tid: str) -> dict:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir() or not tid:
        return {}
    exact = tasks_dir / f"{tid}.json"
    if exact.is_file():
        return _read_json_safe(exact)
    return _find_task_by_match(tid)


def _find_task_by_match(tid: str) -> dict:
    for data in _task_records(f"{tid}*.json"):
        if str(data.get("task_id") or "") == tid:
            return data
    for data in _task_records():
        if tid in (str(data.get("task_id") or ""), str(data.get("pid") or "")):
            return data
    return {}


ACTIVE_STATUSES = ("queued", "dispatching", "running")


def _error_result(message: str) -> dict:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def _json_result(payload: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}


def _as_int(value) -> int:
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError):
        return 0


def _status_of(meta: dict) -> str:
    return str(meta.get("status") or meta.get("app_state") or "unknown")


def _settled_meta(meta: dict, tid: str) -> tuple:
    """(meta, status, error): re-read once when the pid is gone, then mark it exited."""
    status_val = _status_of(meta)
    error_val = str(meta.get("error") or "")
    pid = _as_int(meta.get("pid"))
    if status_val not in ACTIVE_STATUSES or pid <= 0 or _pid_alive(pid):
        return meta, status_val, error_val
    # The process may have just written its terminal state and exited: re-read once
    # to avoid reporting a just-completed task as exited.
    refreshed = _find_task_by_id(tid)
    if refreshed:
        meta = refreshed
        status_val = _status_of(meta)
        error_val = str(meta.get("error") or "")
    if status_val in ACTIVE_STATUSES:
        return meta, "exited", error_val or "the polling process exited unexpectedly"
    return meta, status_val, error_val


def _task_status_payload(meta: dict, tid: str) -> dict:
    meta, status_val, error_val = _settled_meta(meta, tid)
    result_path = str(meta.get("result_path") or "")
    payload = {
        "task_id": str(meta.get("task_id") or tid),
        "status": status_val,
        "conv_id": meta.get("conv_id") or "",
        "dir": meta.get("dir") or "",
        "pid": meta.get("pid"),
        "elapsed_sec": meta.get("elapsed_sec"),
        "error": error_val,
        "exit_code": meta.get("exit_code"),
        "result_path": result_path,
        "result": _read_text_safe(result_path),
    }
    if meta.get("model_tier"):
        payload["model_tier"] = str(meta["model_tier"])
    return payload


def _run_status(show_all: bool = False, task_id: str = "") -> dict:
    tid = (task_id or "").strip()
    if tid:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
            return _error_result(f"Invalid task ID: {tid}")
        meta = _find_task_by_id(tid)
        if not meta:
            return _error_result(f"No task record found: {tid}")
        return _json_result(_task_status_payload(meta, tid))

    cmd = [str(CLI_BIN), "status"]
    if show_all:
        cmd.append("--all")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_subprocess_env())
    text = (proc.stdout or proc.stderr or "").strip()
    return {
        "isError": proc.returncode != 0,
        "content": [{"type": "text", "text": text or f"exit {proc.returncode}"}],
    }


def _rpc_error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_result(name: str, args: dict):
    """Run one tool call; None when the tool name is unknown."""
    if name == "dispatch":
        return _run_dispatch(
            _require_str_arg(args, "dir"),
            _require_str_arg(args, "brief_text"),
            _resolve_timeout_minutes(args),
            background=bool(args.get("background", False)),
            wait_seconds=_resolve_wait_seconds(args),
            model=str(args.get("model") or ""),
        )
    if name == "followup":
        return _run_dispatch(
            _require_str_arg(args, "dir"),
            _require_str_arg(args, "text"),
            _resolve_timeout_minutes(args),
            conv_id=_require_str_arg(args, "conv_id"),
            background=bool(args.get("background", False)),
            wait_seconds=_resolve_wait_seconds(args),
            model=str(args.get("model") or ""),
        )
    if name == "status":
        return _run_status(bool(args.get("all", False)), task_id=str(args.get("task_id") or ""))
    return None


def _rpc_result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _handle_tools_call(req_id, params: dict) -> dict:
    raw_args = params.get("arguments")
    if raw_args is None:
        args = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        return _rpc_error(req_id, -32602, "Invalid params: arguments must be an object")
    try:
        res = _tool_result(params.get("name"), args)
    except (TypeError, ValueError) as exc:
        return _rpc_error(req_id, -32602, f"Invalid params: {exc}")
    if res is None:
        return _rpc_error(req_id, -32601, f"Unknown tool: {params.get('name')}")
    return _rpc_result(req_id, res)


def handle_request(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None
    if method == "initialize":
        return _rpc_result(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": TOOLS})
    if method == "tools/call":
        return _handle_tools_call(req_id, params)
    return _rpc_error(req_id, -32601, f"Method not found: {method}")


def _emit_json(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _dispatch_worker(req: dict) -> None:
    try:
        resp = handle_request(req)
    except Exception as exc:
        req_id = req.get("id")
        if req_id is None:
            return
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {exc}"}}
    if resp is not None:
        _emit_json(resp)


def main() -> int:
    # Handle tools/call with lightweight concurrency so status/ping on the same stdio connection respond immediately while a long dispatch/followup is waiting
    with concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-worker") as pool:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if not isinstance(req, dict):
                _emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected a JSON object"}})
                continue
            method = req.get("method")
            if method == "tools/call":
                pool.submit(_dispatch_worker, req)
            else:
                _dispatch_worker(req)
    return 0


if __name__ == "__main__":
    sys.exit(main())
