#!/usr/bin/env python3
"""Dual-mode stdio MCP bridge for Google Colab (zero third-party deps, Python 3.9+).

Supports two official Google Colab backends in one unified MCP server:
1. Headless GPU/TPU CLI Mode (recommended, zero browser tabs after one-time login):
   Wraps Google's official `googlecolab/google-colab-cli` (`colab`), exposing:
   - `colab_headless_status`: check auth (`whoami`), active sessions (`sessions`), and compute balance (`usage`)
   - `colab_gpu_run`: ephemeral `colab run` (provision GPU/TPU -> execute -> auto-release VM)
   - `colab_session_new` / `colab_session_exec` / `colab_session_stop`: persistent warm GPU kernel lifecycle
   - `colab_file_op`: `ls` / `upload` / `download` / `rm` / `install` (remote `uv`)
2. Browser Notebook Proxy Mode (backward-compatible visual `.ipynb` editing):
   Wraps Google's official `googlecolab/colab-mcp`, forwarding native tools &
   `notifications/tools/list_changed` while statically exposing `colab_connect`,
   `colab_status`, `colab_list_tools`, `colab_call_tool` so strict MCP hosts work reliably.
"""

from __future__ import annotations

import collections
import concurrent.futures
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SERVER_INFO = {"name": "geminidock-colab-mcp", "version": "2.0.0"}
PROTOCOL_VERSION = "2024-11-05"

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

VALID_GPUS = frozenset({"T4", "L4", "G4", "A100", "H100"})
VALID_TPUS = frozenset({"V5E1", "V6E1"})
VALID_AUTH_MODES = frozenset({"oauth2", "adc"})
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

HEADLESS_TOOL_NAMES = frozenset({
    "colab_headless_status",
    "colab_gpu_run",
    "colab_session_new",
    "colab_session_exec",
    "colab_session_stop",
    "colab_file_op",
})

BROWSER_TOOL_NAMES = frozenset({
    "colab_connect",
    "colab_status",
    "colab_list_tools",
    "colab_call_tool",
})

BRIDGE_TOOL_NAMES = HEADLESS_TOOL_NAMES | BROWSER_TOOL_NAMES

BRIDGE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "colab_headless_status",
        "description": (
            "Headless GPU mode self-check: show the official google-colab-cli install state, the signed-in account (colab whoami), "
            "active cloud sessions (colab sessions), and the compute-unit balance (colab usage), without opening a browser."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "auth": {
                    "type": "string",
                    "enum": ["oauth2", "adc"],
                    "description": "Optional: auth method (defaults to GEMINIDOCK_COLAB_AUTH or oauth2)",
                },
            },
        },
    },
    {
        "name": "colab_gpu_run",
        "description": (
            "Headless one-shot cloud compute (wraps the official colab run): automatically requests the given CPU/GPU/TPU runtime, "
            "runs the passed Python code or local script, returns stdout/stderr, then releases the VM (prevents compute-unit leaks). "
            "Suited to independent tasks such as training evaluation, batch OCR/ASR, and data analysis."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Python code body to run (choose one of code or script_path)",
                },
                "script_path": {
                    "type": "string",
                    "description": "Absolute path to a local Python script (choose one of code or script_path)",
                },
                "gpu": {
                    "type": "string",
                    "enum": ["T4", "L4", "G4", "A100", "H100"],
                    "description": "Optional: GPU model (if neither gpu nor tpu is given, CPU is used; available models depend on the Colab account tier)",
                },
                "tpu": {
                    "type": "string",
                    "enum": ["V5E1", "V6E1"],
                    "description": "Optional: TPU model (mutually exclusive with gpu)",
                },
                "high_mem": {
                    "type": "boolean",
                    "description": "Whether to request a high-memory machine (Colab Pro/Pro+ only); default false",
                    "default": False,
                },
                "keep": {
                    "type": "boolean",
                    "description": "Whether to keep the VM alive after execution (default false releases it; if true, also pass session)",
                    "default": False,
                },
                "session": {
                    "type": "string",
                    "description": "Optional: session name (use with keep=true for later reuse via colab_session_exec)",
                },
                "script_args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional: list of command-line arguments passed to the script",
                },
                "env": {
                    "type": "object",
                    "description": "Optional: environment-variable key/value pairs injected into the remote kernel (KEY: VALUE)",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Total timeout in seconds (default 600, range 15-3600)",
                    "default": 600,
                },
                "auth": {
                    "type": "string",
                    "enum": ["oauth2", "adc"],
                    "description": "Optional: auth method (oauth2 or adc)",
                },
            },
        },
    },
    {
        "name": "colab_session_new",
        "description": (
            "Headless create of a named persistent Colab runtime (wraps colab new -s <session>), "
            "preserving Python imports, variables, and GPU memory state across multiple colab_session_exec calls. Always call colab_session_stop to release it when done."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": "Session name (required, e.g. gpu1, for later reuse and teardown)",
                },
                "gpu": {
                    "type": "string",
                    "enum": ["T4", "L4", "G4", "A100", "H100"],
                    "description": "Optional: GPU model (if neither gpu nor tpu is given, a CPU session is created)",
                },
                "tpu": {
                    "type": "string",
                    "enum": ["V5E1", "V6E1"],
                    "description": "Optional: TPU model (mutually exclusive with gpu)",
                },
                "high_mem": {
                    "type": "boolean",
                    "description": "Whether to request a high-memory machine (requires Colab Pro/Pro+); default false",
                    "default": False,
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Session-creation timeout in seconds (default 180, range 15-600)",
                    "default": 180,
                },
                "auth": {
                    "type": "string",
                    "enum": ["oauth2", "adc"],
                    "description": "Optional: auth method (oauth2 or adc)",
                },
            },
            "required": ["session"],
        },
    },
    {
        "name": "colab_session_exec",
        "description": (
            "Run Python code or a local .py/.ipynb file in an existing headless persistent Colab session (wraps colab exec), "
            "reusing the same kernel state (no need to re-import models/weights)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": "Target session name (created by colab_session_new)",
                },
                "code": {
                    "type": "string",
                    "description": "Python / IPython code run through stdin (choose one of code or file_path)",
                },
                "file_path": {
                    "type": "string",
                    "description": "Local .py or .ipynb file path (read and sent to the remote for execution; choose one of code or file_path)",
                },
                "output_image": {
                    "type": "string",
                    "description": "Optional: local path to save an image/chart generated on the remote",
                },
                "env": {
                    "type": "object",
                    "description": "Optional: environment-variable key/value pairs injected into the remote kernel",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Execution timeout in seconds (default 600, range 15-3600)",
                    "default": 600,
                },
                "auth": {
                    "type": "string",
                    "enum": ["oauth2", "adc"],
                    "description": "Optional: auth method (oauth2 or adc)",
                },
            },
            "required": ["session"],
        },
    },
    {
        "name": "colab_session_stop",
        "description": "Stop and release the given headless Colab session (or pass all=true to stop all active sessions), to avoid holding compute units.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": "Session name to stop (required when all=false)",
                },
                "all": {
                    "type": "boolean",
                    "description": "Whether to stop all active sessions (colab stop --all); default false",
                    "default": False,
                },
                "auth": {
                    "type": "string",
                    "enum": ["oauth2", "adc"],
                    "description": "Optional: auth method (oauth2 or adc)",
                },
            },
        },
    },
    {
        "name": "colab_file_op",
        "description": (
            "Remote file and dependency operations for a headless Colab session: supports ls (list files), upload (upload a local file), "
            "download (download a remote artifact), rm (delete a remote file), and install (remote uv/pip package install)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": "Target session name",
                },
                "action": {
                    "type": "string",
                    "enum": ["ls", "upload", "download", "rm", "install"],
                    "description": "Operation type: ls | upload | download | rm | install",
                },
                "local_path": {
                    "type": "string",
                    "description": "Local file path (required for upload / download)",
                },
                "remote_path": {
                    "type": "string",
                    "description": "Remote path (ls defaults to /content; required for upload / download / rm)",
                },
                "packages": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of Python packages to install (required for action=install, e.g. ['torch', 'transformers'])",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Timeout in seconds (default 300, range 15-1800)",
                    "default": 300,
                },
                "auth": {
                    "type": "string",
                    "enum": ["oauth2", "adc"],
                    "description": "Optional: auth method (oauth2 or adc)",
                },
            },
            "required": ["session", "action"],
        },
    },
    {
        "name": "colab_connect",
        "description": (
            "[Browser mode] Open and connect a Google Colab session in the browser (wraps the official colab-mcp "
            "open_colab_browser_connection); after the user confirms authorization in the browser, automatically fetch and return all unlocked "
            "Colab Notebook tools and their parameter schemas. For everyday script runs, prefer the headless tools colab_gpu_run / colab_session_*."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_sec": {
                    "type": "integer",
                    "description": "Timeout in seconds to wait for the browser connection confirmation (default 75, range 15-180)",
                    "default": 75,
                },
            },
        },
    },
    {
        "name": "colab_status",
        "description": "[Browser mode] Show the official colab-mcp subprocess state, whether a browser Colab session is connected, and the list of currently unlocked tool names.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "colab_list_tools",
        "description": (
            "[Browser mode] Query all upstream tools currently available from the official colab-mcp and their full parameter schemas "
            "(use when the host client does not support notifications/tools/list_changed to auto-refresh the tool list)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "colab_call_tool",
        "description": (
            "[Browser mode] Call any unlocked upstream Notebook tool from the official colab-mcp (e.g. add_code_cell, run_code_cell, "
            "get_cells, update_cell, delete_cell). If not yet connected, call colab_connect first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Upstream Colab tool name (from colab_connect or colab_list_tools)",
                },
                "arguments": {
                    "type": "object",
                    "description": "Argument object passed to that upstream tool (default empty object {})",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Timeout in seconds for a single tool call (default 300, range 5-1800)",
                    "default": 300,
                },
            },
            "required": ["name"],
        },
    },
]


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cur = [p for p in env.get("PATH", "").split(":") if p]
    for p in _STANDARD_PATHS:
        if p not in cur:
            cur.append(p)
    env["PATH"] = ":".join(cur)
    env.setdefault("NO_COLOR", "1")
    env.setdefault("TERM", "dumb")
    return env


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _resolve_tool_cmd(env_names: tuple[str, ...], candidates: list[Path], which_name: str) -> list[str]:
    """Resolve an executable command from env vars, known paths, then PATH."""
    env_bin = ""
    for name in env_names:
        env_bin = (os.environ.get(name) or "").strip()
        if env_bin:
            break
    if env_bin:
        p = Path(env_bin).expanduser()
        return [sys.executable, str(p)] if p.suffix == ".py" else [str(p)]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand)]
    which_bin = shutil.which(which_name, path=_subprocess_env().get("PATH"))
    return [which_bin] if which_bin else [str(candidates[0])]


def resolve_colab_cmd(kind: str) -> list[str]:
    """Resolve the browser colab-mcp or the headless colab CLI executable command."""
    if kind == "mcp":
        return _resolve_tool_cmd(
            ("GEMINIDOCK_COLAB_MCP_BIN", "COLAB_MCP_BIN"),
            [
                SCRIPT_DIR / "colab-mcp" / ".venv" / "bin" / "colab-mcp",
                Path.home() / ".local" / "share" / "geminidock" / "colab-mcp" / ".venv" / "bin" / "colab-mcp",
            ],
            "colab-mcp",
        )
    return _resolve_tool_cmd(
        ("GEMINIDOCK_COLAB_CLI_BIN", "COLAB_CLI_BIN"),
        [
            SCRIPT_DIR / "colab-mcp" / ".cli-venv" / "bin" / "colab",
            Path.home() / ".local" / "share" / "geminidock" / "colab-mcp" / ".cli-venv" / "bin" / "colab",
        ],
        "colab",
    )


def _looks_like_auth_needed(text: str) -> bool:
    low = (text or "").lower()
    markers = (
        "enter authorization code",
        "accounts.google.com/o/oauth2",
        "applicationdefaultauthcode",
        "eoferror",
        "eof when reading a line",
        "401 unauthorized",
        "403 forbidden",
        "invalid_grant",
        "could not automatically determine credentials",
        "no credentials",
        "not authenticated",
        "reauthentication is needed",
    )
    return any(m in low for m in markers)


def _auth_recovery_hint(auth_mode: str) -> str:
    if auth_mode == "adc":
        return (
            "No valid Google ADC credentials detected. Run this once in a terminal:\n"
            "gcloud auth application-default login "
            "--scopes=openid,https://www.googleapis.com/auth/cloud-platform,"
            "https://www.googleapis.com/auth/userinfo.email,"
            "https://www.googleapis.com/auth/colaboratory"
        )
    return (
        "One-time Colab headless CLI login is not complete. Run `colab whoami` once in a terminal, "
        "open the Google authorization link printed there to sign in, and paste the authorization code back into the terminal; "
        "after the token is written to the system keychain, headless background runs work permanently."
    )


def _terminate_process(proc: subprocess.Popen) -> None:
    """Terminate a child process, then kill it if it does not stop."""
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()
            proc.wait(timeout=2.0)


def _error_result(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def _json_tool_result(payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "isError": is_error,
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
    }


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _cli_failure(exit_code: int, stderr: str) -> dict[str, Any]:
    return {"ok": False, "exit_code": exit_code, "stdout": "", "stderr": stderr, "auth_required": False}


def _cli_result(proc: subprocess.CompletedProcess) -> dict[str, Any]:
    stdout = _strip_ansi(proc.stdout).strip()
    stderr = _strip_ansi(proc.stderr).strip()
    auth_needed = proc.returncode != 0 and _looks_like_auth_needed(f"{stdout}\n{stderr}")
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "auth_required": auth_needed,
    }


def _cli_timeout(exc: subprocess.TimeoutExpired, timeout_sec: float) -> dict[str, Any]:
    stdout = _strip_ansi((exc.stdout or "") if isinstance(exc.stdout, str) else "").strip()
    stderr = _strip_ansi((exc.stderr or "") if isinstance(exc.stderr, str) else "").strip()
    detail = f"execution timed out (>{timeout_sec:.0f}s)" + (f": {stderr}" if stderr else "")
    return {"ok": False, "exit_code": 124, "stdout": stdout, "stderr": detail, "auth_required": False}


def _source_error(code: Any, file_path: str, tool: str, path_key: str) -> str:
    """The error when neither or both of code and a file path are given."""
    if (code is None or str(code) == "") and not file_path:
        return f"{tool} requires either code or {path_key}."
    if code and file_path:
        return f"Provide only one of code or {path_key}."
    return ""


def _env_flags(env_map: Any) -> list[str]:
    """--env KEY=VALUE flags from an optional mapping."""
    if not isinstance(env_map, dict):
        return []
    flags: list[str] = []
    for key, value in env_map.items():
        name = str(key).strip()
        if name:
            flags.extend(["--env", f"{name}={value}"])
    return flags


def _gpu_run_subargs(args: dict[str, Any], timeout_sec: float, gpu: str, tpu: str) -> list[str]:
    timeout_int = int(timeout_sec)
    subargs = ["run", "--timeout", str(timeout_int)]
    session = str(args.get("session") or "").strip()
    if session:
        subargs.extend(["-s", session])
    if gpu:
        subargs.extend(["--gpu", gpu])
    if tpu:
        subargs.extend(["--tpu", tpu])
    if args.get("high_mem"):
        subargs.append("--high-mem")
    if args.get("keep"):
        subargs.append("--keep")
    subargs.extend(_env_flags(args.get("env")))
    return subargs


def _script_target(code: Any, script_path_raw: str) -> tuple[str | None, Path | None]:
    """(script path, temp file to remove): write code to a temp script or use the given file."""
    if script_path_raw:
        script_p = Path(script_path_raw).expanduser()
        return (str(script_p), None) if script_p.is_file() else (None, None)
    fd, tmp_name = tempfile.mkstemp(prefix="geminidock-colab-", suffix=".py")
    os.chmod(tmp_name, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(str(code))
    return tmp_name, Path(tmp_name)


def _script_args(args: dict[str, Any]) -> list[str]:
    script_args = args.get("script_args")
    if not isinstance(script_args, list):
        return []
    return [str(x) for x in script_args]


def _quota_hint_needed(res: dict[str, Any], accelerator: str) -> bool:
    """A 400 from the CLI on a GPU/TPU request usually means missing quota."""
    if res["ok"] or not accelerator:
        return False
    return "400" in res["stderr"] or "400" in res["stdout"]


FILE_ACTIONS = ("ls", "upload", "download", "rm", "install")


def _install_packages(args: dict[str, Any]) -> list[str]:
    pkgs = args.get("packages")
    if not isinstance(pkgs, list):
        return []
    return [str(p).strip() for p in pkgs if str(p).strip()]


def _session_new_subargs(args: dict[str, Any], session: str, gpu: str, tpu: str) -> list[str]:
    subargs = ["new", "-s", session]
    if gpu:
        subargs.extend(["--gpu", gpu])
    if tpu:
        subargs.extend(["--tpu", tpu])
    if args.get("high_mem"):
        subargs.append("--high-mem")
    return subargs


def _file_op_subargs(action: str, session: str, args: dict[str, Any]) -> tuple[list[str], str]:
    """(subargs, error) for one colab_file_op action."""
    handler = {
        "ls": _ls_subargs,
        "upload": _upload_subargs,
        "download": _download_subargs,
        "rm": _rm_subargs,
        "install": _install_subargs,
    }[action]
    return handler(session, args)


def _ls_subargs(session: str, args: dict[str, Any]) -> tuple[list[str], str]:
    remote_path = str(args.get("remote_path") or "").strip()
    return ["ls", "-s", session] + ([remote_path] if remote_path else []), ""


def _upload_subargs(session: str, args: dict[str, Any]) -> tuple[list[str], str]:
    local_path = str(args.get("local_path") or "").strip()
    remote_path = str(args.get("remote_path") or "").strip()
    if not local_path or not remote_path:
        return [], "upload requires local_path and remote_path."
    lp = Path(local_path).expanduser()
    if not lp.is_file():
        return [], f"Local file to upload not found: {lp}"
    return ["upload", "-s", session, str(lp), remote_path], ""


def _download_subargs(session: str, args: dict[str, Any]) -> tuple[list[str], str]:
    local_path = str(args.get("local_path") or "").strip()
    remote_path = str(args.get("remote_path") or "").strip()
    if not remote_path or not local_path:
        return [], "download requires remote_path and local_path."
    return ["download", "-s", session, remote_path, str(Path(local_path).expanduser())], ""


def _rm_subargs(session: str, args: dict[str, Any]) -> tuple[list[str], str]:
    remote_path = str(args.get("remote_path") or "").strip()
    if not remote_path:
        return [], "rm requires remote_path."
    return ["rm", "-s", session, remote_path], ""


def _install_subargs(session: str, args: dict[str, Any]) -> tuple[list[str], str]:
    pkgs = _install_packages(args)
    if not pkgs:
        return [], "install requires a non-empty packages list."
    return ["install", "-s", session] + pkgs, ""


def _call_result_true(call_result: dict[str, Any]) -> bool:
    """True when the upstream connect result reports success."""
    raw_text = "".join(
        str(item.get("text") or "")
        for item in (call_result.get("content") or [])
        if isinstance(item, dict) and item.get("type") == "text"
    )
    structured = call_result.get("structuredContent") or {}
    return bool(structured.get("result")) or (raw_text.strip().lower() == "true")


def _connect_payload(connected: bool, unlocked: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "connected": connected,
        "message": (
            f"Connected the Google Colab session in the browser; unlocked {len(unlocked)} Notebook tools. "
            "Call them directly with colab_call_tool(name=..., arguments=...)."
            if connected
            else "Could not complete the Colab browser connection before the timeout. In the Colab tab that just opened, sign in to your Google account and click allow, then call colab_connect again."
        ),
        "unlocked_tool_count": len(unlocked),
        "tools": [ColabMCPBridge._summarize_tool(t) for t in unlocked],
    }


class _PendingRPC:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict[str, Any] | None = None
        self.error: str | None = None


class ColabMCPBridge:
    """Thread-safe dual-mode MCP server: headless google-colab-cli + browser colab-mcp."""

    def __init__(
        self,
        upstream_cmd: list[str] | None = None,
        cli_cmd: list[str] | None = None,
        client_out=None,
    ) -> None:
        self.upstream_cmd = upstream_cmd or resolve_colab_cmd("mcp")
        self.cli_cmd = cli_cmd or resolve_colab_cmd("cli")
        self._client_out = client_out or sys.stdout
        self._client_write_lock = threading.Lock()
        self._upstream_write_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._pending_lock = threading.Lock()

        self._proc: subprocess.Popen[str] | None = None
        self._started = False
        self._last_start_error = ""
        self._next_rpc_id = 100000
        self._pending: dict[int, _PendingRPC] = {}
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
        self._cached_upstream_tools: list[dict[str, Any]] = []
        self._list_changed_event = threading.Event()

    def _emit_client(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._client_write_lock:
            self._client_out.write(line)
            self._client_out.flush()

    def _is_proc_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _fail_all_pending(self, reason: str) -> None:
        with self._pending_lock:
            items = list(self._pending.values())
            self._pending.clear()
        for slot in items:
            slot.error = reason
            slot.event.set()

    def _stderr_reader_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stderr is not None
        try:
            for raw in proc.stderr:
                text = raw.rstrip("\r\n")
                if text:
                    self._stderr_tail.append(text)
        except Exception:
            return

    def _stdout_reader_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                self._handle_upstream_line(raw)
        finally:
            with self._lifecycle_lock:
                if self._proc is proc:
                    self._started = False
            rc = proc.poll()
            self._fail_all_pending(f"upstream colab-mcp process exited (exit={rc})")

    def _handle_upstream_line(self, raw: str) -> None:
        line = raw.strip()
        if not line:
            return
        msg = self._parse_upstream_line(line)
        if msg is None:
            return
        if "id" in msg and ("result" in msg or "error" in msg):
            self._resolve_pending(msg)
        elif "id" in msg and msg.get("method"):
            self._ack_upstream(msg["id"])
        elif msg.get("method"):
            self._forward_notification(msg)

    def _parse_upstream_line(self, line: str) -> dict[str, Any] | None:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            self._stderr_tail.append(f"[non-json stdout] {line[:200]}")
            return None
        return msg if isinstance(msg, dict) else None

    def _resolve_pending(self, msg: dict[str, Any]) -> None:
        rpc_id = msg.get("id")
        if not isinstance(rpc_id, int):
            return
        with self._pending_lock:
            slot = self._pending.pop(rpc_id, None)
        if slot is None:
            return
        slot.response = msg
        slot.event.set()

    def _ack_upstream(self, rpc_id: Any) -> None:
        try:
            self._send_upstream_raw({"jsonrpc": "2.0", "id": rpc_id, "result": {}})
        except Exception:
            return

    def _forward_notification(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method == "notifications/tools/list_changed":
            self._list_changed_event.set()
            self._emit_client({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        elif method in ("notifications/progress", "notifications/message"):
            self._emit_client(msg)

    def _send_upstream_raw(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("upstream colab-mcp is not running")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._upstream_write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def _rpc_upstream(self, method: str, params: dict[str, Any] | None = None, timeout_sec: float = 30.0) -> dict[str, Any]:
        with self._pending_lock:
            self._next_rpc_id += 1
            rpc_id = self._next_rpc_id
            slot = _PendingRPC()
            self._pending[rpc_id] = slot

        req: dict[str, Any] = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
        if params is not None:
            req["params"] = params

        try:
            self._send_upstream_raw(req)
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(rpc_id, None)
            raise RuntimeError(f"Failed to send upstream request ({method}): {exc}") from exc

        if not slot.event.wait(timeout=timeout_sec):
            with self._pending_lock:
                self._pending.pop(rpc_id, None)
            raise TimeoutError(f"Timed out waiting for the upstream colab-mcp response (method {method}, >{timeout_sec:.0f}s)")

        if slot.error is not None:
            raise RuntimeError(slot.error)
        assert slot.response is not None
        return slot.response

    @staticmethod
    def _startup_timeout(timeout_sec: float | None) -> float:
        if timeout_sec is not None:
            return timeout_sec
        try:
            return float(os.environ.get("GEMINIDOCK_COLAB_STARTUP_TIMEOUT_SEC", "20"))
        except ValueError:
            return 20.0

    def _spawn_upstream(self) -> subprocess.Popen[str] | None:
        """Start the upstream process; sets _last_start_error and returns None on failure."""
        exe = self.upstream_cmd[0]
        if "/" in exe and not Path(exe).exists():
            self._last_start_error = (
                f"Official colab-mcp executable not found: {exe}. "
                "Run bash setup-colab.sh to install it first."
            )
            return None
        try:
            proc = subprocess.Popen(
                self.upstream_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=_subprocess_env(),
            )
        except OSError as exc:
            self._last_start_error = (
                f"Failed to start the official colab-mcp ({' '.join(self.upstream_cmd)}): {exc}. "
                "Run bash setup-colab.sh to reinstall."
            )
            return None
        self._proc = proc
        self._stderr_tail.clear()
        threading.Thread(target=self._stdout_reader_loop, args=(proc,), daemon=True).start()
        threading.Thread(target=self._stderr_reader_loop, args=(proc,), daemon=True).start()
        return proc

    def ensure_started(self, timeout_sec: float | None = None) -> tuple[bool, str]:
        timeout_sec = self._startup_timeout(timeout_sec)
        with self._lifecycle_lock:
            if self._started and self._is_proc_alive():
                return True, ""
            self._cleanup_proc_locked()
            if self._spawn_upstream() is None:
                return False, self._last_start_error

        try:
            init_resp = self._rpc_upstream(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": SERVER_INFO,
                },
                timeout_sec=timeout_sec,
            )
            if "error" in init_resp:
                raise RuntimeError(f"upstream initialize failed: {init_resp['error']}")
            self._send_upstream_raw({"jsonrpc": "2.0", "method": "notifications/initialized"})
            with self._lifecycle_lock:
                self._started = True
                self._last_start_error = ""
            with contextlib.suppress(Exception):
                self._refresh_upstream_tools(timeout_sec=5.0)
            return True, ""
        except Exception as exc:
            tail = " | ".join(list(self._stderr_tail)[-5:])
            err = f"failed to initialize the official colab-mcp: {exc}" + (f" (stderr: {tail})" if tail else "")
            with self._lifecycle_lock:
                self._last_start_error = err
                self._cleanup_proc_locked()
            return False, err

    def _cleanup_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._started = False
        if proc is None:
            return
        if proc.poll() is None:
            _terminate_process(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()

    def close(self) -> None:
        with self._lifecycle_lock:
            self._cleanup_proc_locked()

    # ------------------------------------------------------------------
    # Headless google-colab-cli helpers & tool handlers
    # ------------------------------------------------------------------

    def _cli_exists(self) -> bool:
        if len(self.cli_cmd) >= 2 and self.cli_cmd[0] == sys.executable:
            return Path(self.cli_cmd[1]).is_file()
        exe = self.cli_cmd[0]
        if "/" in exe:
            return Path(exe).is_file() and os.access(exe, os.X_OK)
        return shutil.which(exe, path=_subprocess_env().get("PATH")) is not None

    @staticmethod
    def _resolve_auth_mode(args: dict[str, Any]) -> str:
        raw = str(args.get("auth") or os.environ.get("GEMINIDOCK_COLAB_AUTH") or "oauth2").strip().lower()
        return raw if raw in VALID_AUTH_MODES else "oauth2"

    @staticmethod
    def _validate_accelerator(args: dict[str, Any]) -> tuple[str, str, str | None]:
        gpu = str(args.get("gpu") or "").strip().upper()
        tpu = str(args.get("tpu") or "").strip().upper()
        if gpu and tpu:
            return "", "", "The gpu and tpu parameters are mutually exclusive; specify only one."
        if gpu and gpu not in VALID_GPUS:
            return "", "", f"Unsupported gpu model: {gpu} (allowed values: {', '.join(sorted(VALID_GPUS))})."
        if tpu and tpu not in VALID_TPUS:
            return "", "", f"Unsupported tpu model: {tpu} (allowed values: {', '.join(sorted(VALID_TPUS))})."
        return gpu, tpu, None

    @staticmethod
    def _clamp_timeout(raw: Any, default_sec: float, min_sec: float = 15.0, max_sec: float = 3600.0) -> float:
        try:
            return max(min_sec, min(max_sec, float(default_sec if raw is None else raw)))
        except (TypeError, ValueError):
            return default_sec

    def _run_colab_cli(
        self,
        subargs: list[str],
        *,
        auth_mode: str = "oauth2",
        stdin_text: str | None = None,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        if not self._cli_exists():
            return _cli_failure(
                127,
                f"Official google-colab-cli executable not found: {self.cli_cmd[-1]}. Run bash setup-colab.sh to install it.",
            )
        full_cmd = list(self.cli_cmd) + ["--auth", auth_mode] + list(subargs)
        try:
            proc = subprocess.run(
                full_cmd,
                input=stdin_text,
                stdin=None if stdin_text is not None else subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=_subprocess_env(),
            )
        except subprocess.TimeoutExpired as exc:
            return _cli_timeout(exc, timeout_sec)
        except OSError as exc:
            return _cli_failure(126, f"Failed to call colab CLI: {exc}")
        return _cli_result(proc)

    def _format_cli_tool_result(
        self,
        res: dict[str, Any],
        *,
        auth_mode: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": res["ok"],
            "exit_code": res["exit_code"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }
        if extra:
            payload.update(extra)
        if res.get("auth_required"):
            payload["auth_required"] = True
            payload["hint"] = _auth_recovery_hint(auth_mode)
        return {
            "isError": not res["ok"],
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        }

    def _handle_colab_headless_status(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        if not self._cli_exists():
            return _json_tool_result(
                {
                    "cli_installed": False,
                    "cli_cmd": self.cli_cmd,
                    "auth_mode": auth_mode,
                    "authenticated": False,
                    "error": "The official google-colab-cli is not installed; run bash setup-colab.sh to install it.",
                },
                is_error=True,
            )

        ver_res = self._run_colab_cli(["version"], auth_mode=auth_mode, timeout_sec=15.0)
        who_res = self._run_colab_cli(["whoami"], auth_mode=auth_mode, timeout_sec=20.0)
        authenticated = bool(who_res["ok"] and not who_res["auth_required"])
        sessions_text, usage_text = self._headless_usage(auth_mode) if authenticated else ("", "")

        payload: dict[str, Any] = {
            "cli_installed": True,
            "cli_cmd": self.cli_cmd,
            "cli_version": ver_res["stdout"] if ver_res["ok"] else "",
            "auth_mode": auth_mode,
            "authenticated": authenticated,
            "whoami": who_res["stdout"] if authenticated else "",
            "sessions": sessions_text,
            "usage": usage_text,
            "hint": "" if authenticated else _auth_recovery_hint(auth_mode),
        }
        if not authenticated and who_res["stderr"]:
            payload["auth_detail"] = who_res["stderr"][:400]
        return _json_tool_result(payload)

    def _headless_usage(self, auth_mode: str) -> tuple[str, str]:
        sess_res = self._run_colab_cli(["sessions"], auth_mode=auth_mode, timeout_sec=20.0)
        usage_res = self._run_colab_cli(["usage"], auth_mode=auth_mode, timeout_sec=20.0)
        return sess_res["stdout"] or sess_res["stderr"], usage_res["stdout"] or usage_res["stderr"]

    def _handle_colab_gpu_run(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        code = args.get("code")
        script_path_raw = str(args.get("script_path") or "").strip()
        err = _source_error(code, script_path_raw, "colab_gpu_run", "script_path")
        if err:
            return _error_result(err)
        gpu, tpu, accel_err = self._validate_accelerator(args)
        if accel_err:
            return _error_result(accel_err)

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=600.0, min_sec=15.0, max_sec=3600.0)
        subargs = _gpu_run_subargs(args, timeout_sec, gpu, tpu)
        return self._run_gpu_script(args, subargs, auth_mode, timeout_sec, gpu, tpu)

    def _run_gpu_script(
        self,
        args: dict[str, Any],
        subargs: list[str],
        auth_mode: str,
        timeout_sec: float,
        gpu: str,
        tpu: str,
    ) -> dict[str, Any]:
        script_path_raw = str(args.get("script_path") or "").strip()
        temp_script: Path | None = None
        try:
            target_script, temp_script = _script_target(args.get("code"), script_path_raw)
            if target_script is None:
                return _error_result(f"Local script not found: {Path(script_path_raw).expanduser()}")
            subargs.append(target_script)
            subargs.extend(_script_args(args))

            res = self._run_colab_cli(subargs, auth_mode=auth_mode, timeout_sec=timeout_sec + 60.0)
            extra: dict[str, Any] = {
                "accelerator": gpu or tpu or "CPU",
                "vm_released": (not args.get("keep")) and res["ok"],
            }
            session = str(args.get("session") or "").strip()
            if session:
                extra["session"] = session
            return self._format_cli_tool_result(res, auth_mode=auth_mode, extra=extra)
        finally:
            if temp_script is not None:
                with contextlib.suppress(OSError):
                    temp_script.unlink(missing_ok=True)

    def _handle_colab_session_new(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        session = str(args.get("session") or "").strip()
        if not session:
            return _error_result("Missing required parameter session (use a short name such as gpu1).")
        gpu, tpu, accel_err = self._validate_accelerator(args)
        if accel_err:
            return _error_result(accel_err)

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=180.0, min_sec=15.0, max_sec=600.0)
        subargs = _session_new_subargs(args, session, gpu, tpu)
        res = self._run_colab_cli(subargs, auth_mode=auth_mode, timeout_sec=timeout_sec)
        extra: dict[str, Any] = {"session": session, "accelerator": gpu or tpu or "CPU"}
        if _quota_hint_needed(res, gpu or tpu):
            extra["hint"] = f"The account may not have {gpu or tpu} quota enabled; use gpu='T4' or omit gpu to use CPU."
        return self._format_cli_tool_result(res, auth_mode=auth_mode, extra=extra)

    def _handle_colab_session_exec(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        session = str(args.get("session") or "").strip()
        if not session:
            return _error_result("Missing required parameter session.")
        code = args.get("code")
        file_path_raw = str(args.get("file_path") or "").strip()
        err = _source_error(code, file_path_raw, "colab_session_exec", "file_path")
        if err:
            return _error_result(err)

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=600.0, min_sec=15.0, max_sec=3600.0)
        timeout_int = int(timeout_sec)
        subargs = ["exec", "-s", session, "--timeout", str(timeout_int)]
        stdin_text: str | None = None
        if file_path_raw:
            fp = Path(file_path_raw).expanduser()
            if not fp.is_file():
                return _error_result(f"Local file not found: {fp}")
            subargs.extend(["-f", str(fp)])
        else:
            stdin_text = str(code)

        output_image = str(args.get("output_image") or "").strip()
        if output_image:
            subargs.extend(["--output-image", str(Path(output_image).expanduser())])
        subargs.extend(_env_flags(args.get("env")))

        res = self._run_colab_cli(subargs, auth_mode=auth_mode, stdin_text=stdin_text, timeout_sec=timeout_sec + 30.0)
        return self._format_cli_tool_result(res, auth_mode=auth_mode, extra={"session": session})

    def _handle_colab_session_stop(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        stop_all = bool(args.get("all", False))
        session = str(args.get("session") or "").strip()
        if not stop_all and not session:
            return {"isError": True, "content": [{"type": "text", "text": "Provide a session name, or pass all=true to stop all active sessions."}]}
        subargs = ["stop", "--all"] if stop_all else ["stop", "-s", session]
        res = self._run_colab_cli(subargs, auth_mode=auth_mode, timeout_sec=60.0)
        return self._format_cli_tool_result(res, auth_mode=auth_mode, extra={"session": session, "all": stop_all})

    def _handle_colab_file_op(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        session = str(args.get("session") or "").strip()
        action = str(args.get("action") or "").strip().lower()
        if not session:
            return _error_result("Missing required parameter session.")
        if action not in FILE_ACTIONS:
            return _error_result(f"Unsupported action: {action} (supported: ls/upload/download/rm/install).")

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=300.0, min_sec=15.0, max_sec=1800.0)
        subargs, err = _file_op_subargs(action, session, args)
        if err:
            return _error_result(err)

        res = self._run_colab_cli(subargs, auth_mode=auth_mode, timeout_sec=timeout_sec)
        return self._format_cli_tool_result(res, auth_mode=auth_mode, extra={"session": session, "action": action})

    # ------------------------------------------------------------------
    # Browser colab-mcp helpers & tool handlers (backward-compatible)
    # ------------------------------------------------------------------

    def _refresh_upstream_tools(self, timeout_sec: float = 8.0) -> list[dict[str, Any]]:
        resp = self._rpc_upstream("tools/list", {}, timeout_sec=timeout_sec)
        if "error" in resp:
            raise RuntimeError(f"upstream tools/list failed: {resp['error']}")
        tools = (resp.get("result") or {}).get("tools") or []
        if isinstance(tools, list):
            self._cached_upstream_tools = [t for t in tools if isinstance(t, dict) and t.get("name")]
        return list(self._cached_upstream_tools)

    @staticmethod
    def _unlocked_tools_from(upstream_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [t for t in upstream_tools if t.get("name") != "open_colab_browser_connection"]

    @staticmethod
    def _summarize_tool(tool: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
            "inputSchema": tool.get("inputSchema") or {"type": "object", "properties": {}},
        }

    def _merged_tools_list(self) -> list[dict[str, Any]]:
        ok, _ = self.ensure_started()
        upstream_tools: list[dict[str, Any]] = []
        if ok:
            try:
                upstream_tools = self._refresh_upstream_tools(timeout_sec=5.0)
            except Exception:
                upstream_tools = list(self._cached_upstream_tools)
        merged = list(BRIDGE_TOOLS)
        seen = set(BRIDGE_TOOL_NAMES)
        for tool in upstream_tools:
            name = str(tool.get("name") or "")
            if name and name not in seen:
                merged.append(tool)
                seen.add(name)
        return merged

    def _handle_colab_status(self) -> dict[str, Any]:
        ok, err = self.ensure_started()
        upstream_tools: list[dict[str, Any]] = []
        if ok:
            try:
                upstream_tools = self._refresh_upstream_tools(timeout_sec=5.0)
            except Exception as exc:
                err = str(exc)
        unlocked = self._unlocked_tools_from(upstream_tools)
        payload = {
            "upstream_running": ok and self._is_proc_alive(),
            "upstream_cmd": self.upstream_cmd,
            "headless_cli_installed": self._cli_exists(),
            "headless_cli_cmd": self.cli_cmd,
            "connected": bool(unlocked),
            "unlocked_tool_count": len(unlocked),
            "unlocked_tools": [t["name"] for t in unlocked],
            "all_upstream_tools": [t["name"] for t in upstream_tools],
            "error": err or self._last_start_error,
        }
        return {
            "isError": not ok,
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        }

    def _handle_colab_list_tools(self) -> dict[str, Any]:
        ok, err = self.ensure_started()
        if not ok:
            return {"isError": True, "content": [{"type": "text", "text": err}]}
        try:
            upstream_tools = self._refresh_upstream_tools(timeout_sec=10.0)
        except Exception as exc:
            return {"isError": True, "content": [{"type": "text", "text": f"Failed to get the Colab tool list: {exc}"}]}
        unlocked = self._unlocked_tools_from(upstream_tools)
        payload = {
            "connected": bool(unlocked),
            "unlocked_tool_count": len(unlocked),
            "tools": [self._summarize_tool(t) for t in upstream_tools],
            "hint": (
                "Colab browser session connected; call any of the above tools with colab_call_tool(name=..., arguments=...)."
                if unlocked
                else "No Colab browser session is connected yet; for headless GPU scripts prefer colab_gpu_run, and to edit a web Notebook call colab_connect."
            ),
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

    def _handle_colab_connect(self, args: dict[str, Any]) -> dict[str, Any]:
        ok, err = self.ensure_started()
        if not ok:
            return _error_result(err)

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=75.0, min_sec=15.0, max_sec=180.0)
        self._list_changed_event.clear()
        try:
            resp = self._rpc_upstream(
                "tools/call",
                {"name": "open_colab_browser_connection", "arguments": {}},
                timeout_sec=timeout_sec,
            )
        except Exception as exc:
            return _error_result(f"Failed to connect to Colab: {exc}")
        if "error" in resp:
            return _error_result(f"open_colab_browser_connection returned an error: {resp['error']}")

        call_result = resp.get("result") or {}
        self._list_changed_event.wait(timeout=1.0)
        upstream_tools: list[dict[str, Any]] = []
        try:
            upstream_tools = self._refresh_upstream_tools(timeout_sec=8.0)
        except Exception:
            upstream_tools = list(self._cached_upstream_tools)
        unlocked = self._unlocked_tools_from(upstream_tools)
        connected = bool(unlocked) or _call_result_true(call_result)
        return _json_tool_result(_connect_payload(connected, unlocked), is_error=not connected)

    def _handle_colab_call_tool(self, args: dict[str, Any]) -> dict[str, Any]:
        tool_name = str(args.get("name") or "").strip()
        if not tool_name:
            return {"isError": True, "content": [{"type": "text", "text": "Missing required parameter name (upstream Colab tool name)."}]}
        if tool_name in BRIDGE_TOOL_NAMES:
            return {"isError": True, "content": [{"type": "text", "text": f"Cannot recursively call the bridge tool {tool_name} via colab_call_tool."}]}

        tool_args = args.get("arguments")
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_args, dict):
            return {"isError": True, "content": [{"type": "text", "text": "The arguments parameter must be a JSON object."}]}

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=300.0, min_sec=5.0, max_sec=1800.0)
        return self._forward_upstream_tool(tool_name, tool_args, timeout_sec=timeout_sec)

    def _forward_upstream_tool(self, tool_name: str, tool_args: dict[str, Any], timeout_sec: float = 300.0) -> dict[str, Any]:
        ok, err = self.ensure_started()
        if not ok:
            return {"isError": True, "content": [{"type": "text", "text": err}]}
        try:
            resp = self._rpc_upstream(
                "tools/call",
                {"name": tool_name, "arguments": tool_args},
                timeout_sec=timeout_sec,
            )
        except Exception as exc:
            return {"isError": True, "content": [{"type": "text", "text": f"Failed to call upstream tool {tool_name}: {exc}"}]}

        if "error" in resp:
            err_msg = resp["error"].get("message") if isinstance(resp["error"], dict) else str(resp["error"])
            return {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"Failed to call upstream tool {tool_name}: {err_msg}\n"
                            "Hint: if the browser is not connected or the tab has closed, call colab_connect first, then use colab_list_tools to confirm available tool names."
                        ),
                    }
                ],
            }
        result = resp.get("result")
        if isinstance(result, dict):
            return result
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

    def _tool_handler(self, name: str, args: dict[str, Any]):
        """A zero-argument callable for a bridge tool name, or None for an upstream tool."""
        handlers = {
            "colab_headless_status": lambda: self._handle_colab_headless_status(args),
            "colab_gpu_run": lambda: self._handle_colab_gpu_run(args),
            "colab_session_new": lambda: self._handle_colab_session_new(args),
            "colab_session_exec": lambda: self._handle_colab_session_exec(args),
            "colab_session_stop": lambda: self._handle_colab_session_stop(args),
            "colab_file_op": lambda: self._handle_colab_file_op(args),
            "colab_connect": lambda: self._handle_colab_connect(args),
            "colab_status": self._handle_colab_status,
            "colab_list_tools": self._handle_colab_list_tools,
            "colab_call_tool": lambda: self._handle_colab_call_tool(args),
        }
        return handlers.get(name)

    def _handle_tools_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        if not name:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Missing tool name"}}
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        handler = self._tool_handler(name, args)
        if handler is None:
            t_sec = 75.0 if name == "open_colab_browser_connection" else 300.0
            return _rpc_result(req_id, self._forward_upstream_tool(name, args, timeout_sec=t_sec))
        return _rpc_result(req_id, handler())

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method == "notifications/initialized" or req_id is None:
            return None
        if method == "initialize":
            self.ensure_started()
            return _rpc_result(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": SERVER_INFO,
                },
            )
        if method == "ping":
            return _rpc_result(req_id, {})
        if method == "tools/list":
            return _rpc_result(req_id, {"tools": self._merged_tools_list()})
        if method == "tools/call":
            return self._handle_tools_call(req_id, params)
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    bridge = ColabMCPBridge()

    def _on_signal(_signum, _frame):
        bridge.close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def _dispatch_worker(req: dict[str, Any]) -> None:
        try:
            resp = bridge.handle_request(req)
        except Exception as exc:
            req_id = req.get("id")
            if req_id is None:
                return
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {exc}"}}
        if resp is not None:
            bridge._emit_client(resp)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="colab-mcp-worker") as pool:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as exc:
                    bridge._emit_client({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                    continue
                if not isinstance(req, dict):
                    bridge._emit_client({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected a JSON object"}})
                    continue
                if req.get("method") == "tools/call":
                    pool.submit(_dispatch_worker, req)
                else:
                    _dispatch_worker(req)
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
