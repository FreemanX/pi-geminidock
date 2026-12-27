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


def resolve_colab_mcp_cmd() -> list[str]:
    """Resolve the official browser-mode colab-mcp executable command."""
    env_bin = (
        os.environ.get("GEMINIDOCK_COLAB_MCP_BIN")
        or os.environ.get("COLAB_MCP_BIN")
        or ""
    ).strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.suffix == ".py":
            return [sys.executable, str(p)]
        return [str(p)]

    candidates = [
        SCRIPT_DIR / "colab-mcp" / ".venv" / "bin" / "colab-mcp",
        Path.home() / ".local" / "share" / "geminidock" / "colab-mcp" / ".venv" / "bin" / "colab-mcp",
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand)]

    which_bin = shutil.which("colab-mcp", path=_subprocess_env().get("PATH"))
    if which_bin:
        return [which_bin]

    return [str(candidates[0])]


def resolve_colab_cli_cmd() -> list[str]:
    """Resolve the official headless google-colab-cli (`colab`) executable command."""
    env_bin = (
        os.environ.get("GEMINIDOCK_COLAB_CLI_BIN")
        or os.environ.get("COLAB_CLI_BIN")
        or ""
    ).strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.suffix == ".py":
            return [sys.executable, str(p)]
        return [str(p)]

    candidates = [
        SCRIPT_DIR / "colab-mcp" / ".cli-venv" / "bin" / "colab",
        Path.home() / ".local" / "share" / "geminidock" / "colab-mcp" / ".cli-venv" / "bin" / "colab",
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand)]

    which_bin = shutil.which("colab", path=_subprocess_env().get("PATH"))
    if which_bin:
        return [which_bin]

    return [str(candidates[0])]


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
        self.upstream_cmd = upstream_cmd or resolve_colab_mcp_cmd()
        self.cli_cmd = cli_cmd or resolve_colab_cli_cmd()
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
            pass

    def _stdout_reader_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    self._stderr_tail.append(f"[non-json stdout] {line[:200]}")
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and ("result" in msg or "error" in msg):
                    rpc_id = msg.get("id")
                    with self._pending_lock:
                        slot = self._pending.pop(rpc_id, None) if isinstance(rpc_id, int) else None
                    if slot is not None:
                        slot.response = msg
                        slot.event.set()
                    continue

                method = msg.get("method")
                if "id" in msg and method:
                    try:
                        self._send_upstream_raw({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                    except Exception:
                        pass
                    continue

                if method:
                    if method == "notifications/tools/list_changed":
                        self._list_changed_event.set()
                        self._emit_client({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                    elif method in ("notifications/progress", "notifications/message"):
                        self._emit_client(msg)
        finally:
            with self._lifecycle_lock:
                if self._proc is proc:
                    self._started = False
            rc = proc.poll()
            self._fail_all_pending(f"upstream colab-mcp process exited (exit={rc})")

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

    def ensure_started(self, timeout_sec: float | None = None) -> tuple[bool, str]:
        if timeout_sec is None:
            try:
                timeout_sec = float(os.environ.get("GEMINIDOCK_COLAB_STARTUP_TIMEOUT_SEC", "20"))
            except ValueError:
                timeout_sec = 20.0

        with self._lifecycle_lock:
            if self._started and self._is_proc_alive():
                return True, ""

            self._cleanup_proc_locked()
            exe = self.upstream_cmd[0]
            if "/" in exe and not Path(exe).exists():
                self._last_start_error = (
                    f"Official colab-mcp executable not found: {exe}. "
                    "Run bash setup-colab.sh to install it first."
                )
                return False, self._last_start_error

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
                return False, self._last_start_error

            self._proc = proc
            self._stderr_tail.clear()
            threading.Thread(target=self._stdout_reader_loop, args=(proc,), daemon=True).start()
            threading.Thread(target=self._stderr_reader_loop, args=(proc,), daemon=True).start()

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
            try:
                self._refresh_upstream_tools(timeout_sec=5.0)
            except Exception:
                pass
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
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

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
            return {
                "ok": False,
                "exit_code": 127,
                "stdout": "",
                "stderr": f"Official google-colab-cli executable not found: {self.cli_cmd[-1]}. Run bash setup-colab.sh to install it.",
                "auth_required": False,
            }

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
            stdout = _strip_ansi(proc.stdout).strip()
            stderr = _strip_ansi(proc.stderr).strip()
            combined = f"{stdout}\n{stderr}"
            auth_needed = proc.returncode != 0 and _looks_like_auth_needed(combined)
            return {
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "stdout": stdout,
                "stderr": stderr,
                "auth_required": auth_needed,
            }
        except subprocess.TimeoutExpired as exc:
            stdout = _strip_ansi((exc.stdout or "") if isinstance(exc.stdout, str) else "").strip()
            stderr = _strip_ansi((exc.stderr or "") if isinstance(exc.stderr, str) else "").strip()
            return {
                "ok": False,
                "exit_code": 124,
                "stdout": stdout,
                "stderr": f"execution timed out (>{timeout_sec:.0f}s)" + (f": {stderr}" if stderr else ""),
                "auth_required": False,
            }
        except OSError as exc:
            return {
                "ok": False,
                "exit_code": 126,
                "stdout": "",
                "stderr": f"Failed to call colab CLI: {exc}",
                "auth_required": False,
            }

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
        installed = self._cli_exists()
        if not installed:
            payload = {
                "cli_installed": False,
                "cli_cmd": self.cli_cmd,
                "auth_mode": auth_mode,
                "authenticated": False,
                "error": "The official google-colab-cli is not installed; run bash setup-colab.sh to install it.",
            }
            return {"isError": True, "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

        ver_res = self._run_colab_cli(["version"], auth_mode=auth_mode, timeout_sec=15.0)
        who_res = self._run_colab_cli(["whoami"], auth_mode=auth_mode, timeout_sec=20.0)
        authenticated = bool(who_res["ok"] and not who_res["auth_required"])
        sessions_text = ""
        usage_text = ""
        if authenticated:
            sess_res = self._run_colab_cli(["sessions"], auth_mode=auth_mode, timeout_sec=20.0)
            sessions_text = sess_res["stdout"] or sess_res["stderr"]
            usage_res = self._run_colab_cli(["usage"], auth_mode=auth_mode, timeout_sec=20.0)
            usage_text = usage_res["stdout"] or usage_res["stderr"]

        payload = {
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
        return {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        }

    def _handle_colab_gpu_run(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        code = args.get("code")
        script_path_raw = str(args.get("script_path") or "").strip()
        if (code is None or str(code) == "") and not script_path_raw:
            return {"isError": True, "content": [{"type": "text", "text": "colab_gpu_run requires either code or script_path."}]}
        if code and script_path_raw:
            return {"isError": True, "content": [{"type": "text", "text": "Provide only one of code or script_path."}]}

        gpu, tpu, accel_err = self._validate_accelerator(args)
        if accel_err:
            return {"isError": True, "content": [{"type": "text", "text": accel_err}]}

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=600.0, min_sec=15.0, max_sec=3600.0)
        keep = bool(args.get("keep", False))
        high_mem = bool(args.get("high_mem", False))
        session = str(args.get("session") or "").strip()

        subargs = ["run", "--timeout", str(int(timeout_sec))]
        if session:
            subargs.extend(["-s", session])
        if gpu:
            subargs.extend(["--gpu", gpu])
        if tpu:
            subargs.extend(["--tpu", tpu])
        if high_mem:
            subargs.append("--high-mem")
        if keep:
            subargs.append("--keep")

        env_map = args.get("env")
        if isinstance(env_map, dict):
            for k, v in env_map.items():
                ks = str(k).strip()
                if ks:
                    subargs.extend(["--env", f"{ks}={v}"])

        temp_script: Path | None = None
        try:
            if script_path_raw:
                script_p = Path(script_path_raw).expanduser()
                if not script_p.is_file():
                    return {"isError": True, "content": [{"type": "text", "text": f"Local script not found: {script_p}"}]}
                target_script = str(script_p)
            else:
                fd, tmp_name = tempfile.mkstemp(prefix="geminidock-colab-", suffix=".py")
                os.chmod(tmp_name, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(str(code))
                temp_script = Path(tmp_name)
                target_script = tmp_name

            subargs.append(target_script)
            script_args = args.get("script_args")
            if isinstance(script_args, list):
                subargs.extend(str(x) for x in script_args)

            res = self._run_colab_cli(subargs, auth_mode=auth_mode, timeout_sec=timeout_sec + 60.0)
            extra = {
                "accelerator": gpu or tpu or "CPU",
                "vm_released": (not keep) and res["ok"],
            }
            if session:
                extra["session"] = session
            return self._format_cli_tool_result(res, auth_mode=auth_mode, extra=extra)
        finally:
            if temp_script is not None:
                try:
                    temp_script.unlink(missing_ok=True)
                except OSError:
                    pass

    def _handle_colab_session_new(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        session = str(args.get("session") or "").strip()
        if not session:
            return {"isError": True, "content": [{"type": "text", "text": "Missing required parameter session (use a short name such as gpu1)."}]}
        gpu, tpu, accel_err = self._validate_accelerator(args)
        if accel_err:
            return {"isError": True, "content": [{"type": "text", "text": accel_err}]}

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=180.0, min_sec=15.0, max_sec=600.0)
        subargs = ["new", "-s", session]
        if gpu:
            subargs.extend(["--gpu", gpu])
        if tpu:
            subargs.extend(["--tpu", tpu])
        if bool(args.get("high_mem", False)):
            subargs.append("--high-mem")

        res = self._run_colab_cli(subargs, auth_mode=auth_mode, timeout_sec=timeout_sec)
        extra: dict[str, Any] = {"session": session, "accelerator": gpu or tpu or "CPU"}
        if not res["ok"] and ("400" in res["stderr"] or "400" in res["stdout"]) and (gpu or tpu):
            extra["hint"] = f"The account may not have {gpu or tpu} quota enabled; use gpu='T4' or omit gpu to use CPU."
        return self._format_cli_tool_result(res, auth_mode=auth_mode, extra=extra)

    def _handle_colab_session_exec(self, args: dict[str, Any]) -> dict[str, Any]:
        auth_mode = self._resolve_auth_mode(args)
        session = str(args.get("session") or "").strip()
        if not session:
            return {"isError": True, "content": [{"type": "text", "text": "Missing required parameter session."}]}
        code = args.get("code")
        file_path_raw = str(args.get("file_path") or "").strip()
        if (code is None or str(code) == "") and not file_path_raw:
            return {"isError": True, "content": [{"type": "text", "text": "colab_session_exec requires either code or file_path."}]}
        if code and file_path_raw:
            return {"isError": True, "content": [{"type": "text", "text": "Provide only one of code or file_path."}]}

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=600.0, min_sec=15.0, max_sec=3600.0)
        subargs = ["exec", "-s", session, "--timeout", str(int(timeout_sec))]
        stdin_text: str | None = None
        if file_path_raw:
            fp = Path(file_path_raw).expanduser()
            if not fp.is_file():
                return {"isError": True, "content": [{"type": "text", "text": f"Local file not found: {fp}"}]}
            subargs.extend(["-f", str(fp)])
        else:
            stdin_text = str(code)

        output_image = str(args.get("output_image") or "").strip()
        if output_image:
            subargs.extend(["--output-image", str(Path(output_image).expanduser())])

        env_map = args.get("env")
        if isinstance(env_map, dict):
            for k, v in env_map.items():
                ks = str(k).strip()
                if ks:
                    subargs.extend(["--env", f"{ks}={v}"])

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
            return {"isError": True, "content": [{"type": "text", "text": "Missing required parameter session."}]}
        if action not in ("ls", "upload", "download", "rm", "install"):
            return {"isError": True, "content": [{"type": "text", "text": f"Unsupported action: {action} (supported: ls/upload/download/rm/install)."}]}

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=300.0, min_sec=15.0, max_sec=1800.0)
        local_path = str(args.get("local_path") or "").strip()
        remote_path = str(args.get("remote_path") or "").strip()

        if action == "ls":
            subargs = ["ls", "-s", session]
            if remote_path:
                subargs.append(remote_path)
        elif action == "upload":
            if not local_path or not remote_path:
                return {"isError": True, "content": [{"type": "text", "text": "upload requires local_path and remote_path."}]}
            lp = Path(local_path).expanduser()
            if not lp.is_file():
                return {"isError": True, "content": [{"type": "text", "text": f"Local file to upload not found: {lp}"}]}
            subargs = ["upload", "-s", session, str(lp), remote_path]
        elif action == "download":
            if not remote_path or not local_path:
                return {"isError": True, "content": [{"type": "text", "text": "download requires remote_path and local_path."}]}
            subargs = ["download", "-s", session, remote_path, str(Path(local_path).expanduser())]
        elif action == "rm":
            if not remote_path:
                return {"isError": True, "content": [{"type": "text", "text": "rm requires remote_path."}]}
            subargs = ["rm", "-s", session, remote_path]
        else:  # install
            pkgs = args.get("packages")
            if not isinstance(pkgs, list) or not [str(p).strip() for p in pkgs if str(p).strip()]:
                return {"isError": True, "content": [{"type": "text", "text": "install requires a non-empty packages list."}]}
            subargs = ["install", "-s", session] + [str(p).strip() for p in pkgs if str(p).strip()]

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
            "connected": len(unlocked) > 0,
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
            "connected": len(unlocked) > 0,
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
            return {"isError": True, "content": [{"type": "text", "text": err}]}

        timeout_sec = self._clamp_timeout(args.get("timeout_sec"), default_sec=75.0, min_sec=15.0, max_sec=180.0)

        self._list_changed_event.clear()
        try:
            resp = self._rpc_upstream(
                "tools/call",
                {"name": "open_colab_browser_connection", "arguments": {}},
                timeout_sec=timeout_sec,
            )
        except Exception as exc:
            return {"isError": True, "content": [{"type": "text", "text": f"Failed to connect to Colab: {exc}"}]}

        if "error" in resp:
            return {"isError": True, "content": [{"type": "text", "text": f"open_colab_browser_connection returned an error: {resp['error']}"}]}

        call_result = resp.get("result") or {}
        self._list_changed_event.wait(timeout=1.0)
        upstream_tools: list[dict[str, Any]] = []
        try:
            upstream_tools = self._refresh_upstream_tools(timeout_sec=8.0)
        except Exception:
            upstream_tools = list(self._cached_upstream_tools)

        unlocked = self._unlocked_tools_from(upstream_tools)
        raw_text = ""
        for item in call_result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                raw_text += str(item.get("text") or "")
        structured = call_result.get("structuredContent") or {}
        reported_ok = (structured.get("result") is True) or (raw_text.strip().lower() == "true")
        connected = len(unlocked) > 0 or reported_ok

        payload = {
            "connected": connected,
            "message": (
                f"Connected the Google Colab session in the browser; unlocked {len(unlocked)} Notebook tools. "
                "Call them directly with colab_call_tool(name=..., arguments=...)."
                if connected
                else "Could not complete the Colab browser connection before the timeout. In the Colab tab that just opened, sign in to your Google account and click allow, then call colab_connect again."
            ),
            "unlocked_tool_count": len(unlocked),
            "tools": [self._summarize_tool(t) for t in unlocked],
        }
        return {
            "isError": not connected,
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        }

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

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method == "notifications/initialized" or req_id is None:
            return None

        if method == "initialize":
            self.ensure_started()
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self._merged_tools_list()},
            }

        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}

            if name == "colab_headless_status":
                res = self._handle_colab_headless_status(args)
            elif name == "colab_gpu_run":
                res = self._handle_colab_gpu_run(args)
            elif name == "colab_session_new":
                res = self._handle_colab_session_new(args)
            elif name == "colab_session_exec":
                res = self._handle_colab_session_exec(args)
            elif name == "colab_session_stop":
                res = self._handle_colab_session_stop(args)
            elif name == "colab_file_op":
                res = self._handle_colab_file_op(args)
            elif name == "colab_connect":
                res = self._handle_colab_connect(args)
            elif name == "colab_status":
                res = self._handle_colab_status()
            elif name == "colab_list_tools":
                res = self._handle_colab_list_tools()
            elif name == "colab_call_tool":
                res = self._handle_colab_call_tool(args)
            elif name:
                t_sec = 75.0 if name == "open_colab_browser_connection" else 300.0
                res = self._forward_upstream_tool(name, args, timeout_sec=t_sec)
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Missing tool name"}}
            return {"jsonrpc": "2.0", "id": req_id, "result": res}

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
