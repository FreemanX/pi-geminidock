#!/usr/bin/env python3
"""Core of the pi -> Gemini.app bridge.

One core, two thin callers (the `pi-gemini` CLI and, through it, the pi
extension). This module owns brief assembly, dispatch, exit-code mapping,
model selection and the isolation hook. It is called as a plain library, so it
is testable without pi and without a live Gemini.app.

Design: docs/design-pi-subagent.md sections 3.1, 4, 5, 6, 7.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# The quality gate lives inside gemini-app-run; we load it by path so the
# parser contract has exactly one implementation (design section 4.1).
_QUALITY_GATE_CACHE: dict = {}

ISOLATION_ENTRY = ".gemini-task/"
TASK_ROOT_NAME = ".gemini-task"
BRIEF_TEMPLATE_PATH = Path(__file__).resolve().parent / "brief_template.md"
DEFAULT_GEMINI_APP_RUN = "~/.local/share/geminidock/gemini-app-run"
DEFAULT_STATE_DIR = "/tmp/gemini-app-run-state"

# Used when TaskSpec.deliverable is empty. It names no file and contains no
# test keyword, so it cannot make a file mandatory or a number mandatory in
# Verification (design section 4.1).
DEFAULT_ACCEPTANCE = (
    "- The result file has the shape above, and its last line is DONE.\n"
    "- Anything you claim is backed by a file in the project.\n"
    "- The Verification section says what you actually checked, and gives a number."
)
DEFAULT_INSTRUCTIONS = ""

# Exit 13 is overloaded. Each row is (stderr needle, retryable, message).
# retryable means "the same call, retried unchanged, can plausibly succeed
# without the user changing configuration" (design section 7).
EXIT_13_CAUSES = (
    (
        "pool_all_busy",
        False,
        "all conversation pool slots are busy (pool_all_busy); wait for running "
        "tasks to finish, or run `gemini-app-run prepare-pool --dir <project>` "
        "to add slots.",
    ),
    (
        # ax_helper.swift:1822. A fresh linked parent has no slot, and dispatch
        # refuses to build one because it steals focus.
        "No idle reusable conversation mounted on",
        False,
        "no free conversation slot exists for the linked parent, and dispatch will "
        "not build one by default because that steals focus. Run "
        "`gemini-app-run prepare-pool --dir <linked-parent> --count N` to pre-create "
        "slots, then retry. Each dispatch that runs at the same time needs its own slot.",
    ),
    (
        "is not inside any linked parent directory",
        False,
        "the project folder is not linked in Gemini.app; add it, or a parent of "
        "it, under Settings -> Tasks -> Connected Folders.",
    ),
    (
        "received before dispatch started",
        True,
        "a signal arrived before dispatch started (exit 13); retry the call.",
    ),
    (
        "was manually closed",
        False,
        "Gemini.app was closed during dispatch; reopen it and retry.",
    ),
    (
        "timed out waiting for the dispatch lock",
        True,
        "timed out waiting for the dispatch lock; another dispatch held it for "
        "too long. Retry.",
    ),
    (
        "dispatch phase timed out",
        True,
        "the dispatch phase timed out without producing a conversation. Retry.",
    ),
)

# Exit 11 is overloaded too: the app can be missing, or the Mac can be locked, in
# which case unlocking and retrying the same call succeeds (design section 7).
EXIT_11_LOCK_NEEDLES = (
    "password lock",
    "keybag_lock_state",
    "screen_locked",
    "unlock the screen",
)

# gemini-app-run exits 18 when the conversation a follow-up named cannot take the
# task. A chat that is gone is forgotten and replaced once (see run()); a chat
# that is still finishing its last turn is waited for, then reported.
CONV_MISSING_NEEDLE = "was not found or is unavailable"
CONV_BUSY_NEEDLE = "is still running"
# Raised by this module, not by gemini-app-run: every chat of the session is
# running and the slot wait expired, or a named chat stayed busy.
CONV_SLOT_BUSY_NEEDLE = "all chats of this session are busy"
CONV_NAMED_BUSY_NEEDLE = "named chat is busy:"

# Documented exit codes other than 0 and 13 (design section 7):
# code -> (status, retryable, message).
EXIT_CODES = {
    2: (
        "error",
        False,
        "gemini-app-run rejected its arguments (exit 2); this is a programmer "
        "error in the caller.",
    ),
    10: (
        "error",
        False,
        "macOS Accessibility permission is missing; grant it to the host app "
        "and to gemini-ax-helper.",
    ),
    11: (
        "error",
        False,
        "Gemini.app is missing, not running, or its main window is unavailable; "
        "install or start it and retry.",
    ),
    12: (
        "error",
        True,
        "Gemini.app could not create a task or switch to task mode (exit 12); "
        "retry once, then report.",
    ),
    16: (
        "partial",
        True,
        "the conversation stopped before writing DONE; a partial result.md was "
        "handed back.",
    ),
    17: (
        "blocked",
        True,
        "Gemini.app is waiting for your confirmation: a card is open in the app (a command "
        "run, computer use, ...). Answer it there, then call gemini again; the session "
        "chat continues.",
    ),
    18: (
        "error",
        True,
        "this session's Gemini chat cannot take the task: it is still running or no "
        "longer usable. Wait for the running task, or pass new_chat: true to start a "
        "new chat.",
    ),
    19: (
        "error",
        True,
        "this session's Gemini chat was lost; pass new_chat: true to start a new chat.",
    ),
    124: (
        "partial",
        True,
        "the overall timeout expired; a partial result.md was handed back.",
    ),
    130: (
        "error",
        True,
        "the dispatch was interrupted (SIGINT/SIGTERM).",
    ),
}


@dataclass
class IsolationResult:
    dir: Path
    repo: Path | None = None
    ignored_before: bool = False
    changed: bool = False
    method: str = "none"

    def to_dict(self) -> dict:
        return {
            "dir": str(self.dir),
            "repo": str(self.repo) if self.repo is not None else None,
            "ignored_before": self.ignored_before,
            "changed": self.changed,
            "method": self.method,
        }


@dataclass
class TaskSpec:
    task: str
    project_dir: Path
    deliverable: str = ""
    paths: list[str] = ()
    instructions: str = ""
    model: str | None = None
    session_id: str = ""
    new_chat: bool = False
    chat: str = ""
    edits: bool = False


@dataclass
class Outcome:
    status: str
    task_id: str = ""
    conv_id: str = ""
    result_path: Path | None = None
    result: str = ""
    exit_code: int = 0
    message: str = ""
    retryable: bool = False
    isolation: IsolationResult | None = None
    chat_action: str = ""

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "task_id": self.task_id,
            "conv_id": self.conv_id,
            "result_path": str(self.result_path) if self.result_path is not None else None,
            "result": self.result,
            "exit_code": self.exit_code,
            "message": self.message,
            "retryable": self.retryable,
            "isolation": self.isolation.to_dict() if self.isolation is not None else None,
            "chat_action": self.chat_action,
        }


def resolve_bin() -> Path:
    """The gemini-app-run binary: GEMINI_APP_RUN_BIN wins, else the install path."""
    raw = os.environ.get("GEMINI_APP_RUN_BIN", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(os.path.expanduser(DEFAULT_GEMINI_APP_RUN))


def state_dir() -> Path:
    """Where gemini-app-run keeps its state (conv pool, task records, pi chats)."""
    raw = os.environ.get("GEMINI_APP_RUN_STATE_DIR", "").strip() or DEFAULT_STATE_DIR
    return Path(raw).expanduser()


def task_state_dir() -> Path:
    """Where gemini-app-run keeps its per-task state JSON files."""
    return state_dir() / "tasks"


# --- session chats (design section 3.4) -------------------------------------

SESSION_STORE_NAME = "pi_sessions.json"
SESSION_LOCK_NAME = "pi_sessions.lock"
# At most this many chats of one session run at the same time.
SESSION_MAX_CONCURRENT = 4
# How many chats a session remembers; the oldest is dropped beyond this.
SESSION_CHAT_HISTORY = 8
# A chat whose turn is still finishing right after DONE becomes idle by itself.
SESSION_FINISH_WAIT_RETRIES = 18
# Waiting for one of SESSION_MAX_CONCURRENT chats to finish before giving up.
SESSION_SLOT_WAIT_RETRIES = 30
SESSION_WAIT_POLL_SEC = 10


def _session_store_path() -> Path:
    return state_dir() / SESSION_STORE_NAME


@contextlib.contextmanager
def _store_lock():
    """Serialize store changes across the pi-gemini processes of one session."""
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        handle = (state_dir() / SESSION_LOCK_NAME).open("a+")
    except OSError:
        yield
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except OSError:
        # Unlocked, a write is still atomic (tmp + replace): it can lose one
        # concurrent update, never corrupt the file.
        handle.close()
        yield
        return
    try:
        yield
    finally:
        handle.close()


@contextlib.contextmanager
def _session_edit(session_id: str):
    """Locked read-modify-write of one session's chat list."""
    with _store_lock():
        sessions = _read_sessions()
        chats = _session_entries(sessions, session_id)
        yield chats
        _set_session_entries(sessions, session_id, chats)
        _write_sessions(sessions)


def _read_sessions() -> dict:
    try:
        data = json.loads(_session_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    sessions = data.get("sessions")
    if isinstance(sessions, dict):
        return sessions
    return _migrate_legacy_chats(data.get("chats"))


def _migrate_legacy_chats(legacy) -> dict:
    """Store written when a session could own only one chat."""
    if not isinstance(legacy, dict):
        return {}
    migrated = {}
    for sid, entry in legacy.items():
        cid = str(entry.get("conv_id") or "") if isinstance(entry, dict) else ""
        if not cid:
            continue
        updated = int(entry.get("updated") or 0)
        migrated[str(sid)] = {"chats": [{"conv_id": cid, "updated": updated, "busy_pid": 0}]}
    return migrated


def _write_sessions(sessions: dict) -> None:
    """Write the store atomically; a state-dir error costs only a fresh chat."""
    path = _session_store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".pi_sessions-", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"sessions": sessions}, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        return


def _session_entries(sessions: dict, session_id: str) -> list:
    entry = sessions.get(session_id)
    chats = entry.get("chats") if isinstance(entry, dict) else None
    if not isinstance(chats, list):
        return []
    return [c for c in chats if isinstance(c, dict)]


def _set_session_entries(sessions: dict, session_id: str, chats: list) -> None:
    if chats:
        sessions[session_id] = {"chats": chats[:SESSION_CHAT_HISTORY]}
    else:
        sessions.pop(session_id, None)


def session_chats(session_id: str) -> list:
    """The conv ids this session owns, most recently used first."""
    entries = _session_entries(_read_sessions(), str(session_id or ""))
    return [str(c.get("conv_id")) for c in entries if c.get("conv_id")]


def session_chat(session_id: str) -> str:
    """The most recently used conv of this session, or "" when there is none."""
    chats = session_chats(session_id)
    return chats[0] if chats else ""


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _chat_entry(conv_id: str, busy_pid: int = 0) -> dict:
    return {"conv_id": conv_id, "updated": int(time.time()), "busy_pid": int(busy_pid)}


def remember_session_chat(session_id: str, conv_id: str) -> None:
    """Put this chat at the front of the session's list (most recent first)."""
    sid, cid = str(session_id or ""), str(conv_id or "")
    if not sid or not cid:
        return
    with _session_edit(sid) as chats:
        chats[:] = [c for c in chats if str(c.get("conv_id") or "") != cid]
        chats.insert(0, _chat_entry(cid))


def forget_session_chat(session_id: str, conv_id: str = "") -> None:
    """Drop one chat of the session, or every chat when conv_id is empty."""
    sid, cid = str(session_id or ""), str(conv_id or "")
    with _session_edit(sid) as chats:
        chats[:] = [c for c in chats if cid and str(c.get("conv_id") or "") != cid]


def _mark_chat_busy(session_id: str, conv_id: str, pid: int) -> bool:
    """Claim a chat for this process; False when another live process holds it."""
    with _session_edit(session_id) as chats:
        for entry in chats:
            if str(entry.get("conv_id") or "") != conv_id:
                continue
            holder = int(entry.get("busy_pid") or 0)
            if _pid_alive(holder) and holder != int(pid):
                return False
            entry["busy_pid"] = int(pid)
            entry["updated"] = int(time.time())
            return True
    return False


def _try_claim_named_chat(session_id: str, conv_id: str, pid: int) -> str:
    """Atomically claim a named chat while enforcing SESSION_MAX_CONCURRENT.

    Returns "claimed", "chat_busy", or "cap_reached".
    """
    with _session_edit(session_id) as chats:
        running = [c for c in chats if _pid_alive(c.get("busy_pid"))]
        for entry in chats:
            if str(entry.get("conv_id") or "") != conv_id:
                continue
            holder = int(entry.get("busy_pid") or 0)
            if _pid_alive(holder) and holder != int(pid):
                return "chat_busy"
            if holder != int(pid) and len(running) >= SESSION_MAX_CONCURRENT:
                return "cap_reached"
            entry["busy_pid"] = int(pid)
            entry["updated"] = int(time.time())
            return "claimed"
        if len(running) >= SESSION_MAX_CONCURRENT:
            return "cap_reached"
        chats.insert(0, _chat_entry(conv_id, pid))
        return "claimed"


def _clear_chat_busy(session_id: str, conv_id: str, pid: int) -> None:
    """Release the chat and move it to the front: it was used just now."""
    with _session_edit(session_id) as chats:
        used = None
        rest = []
        for entry in chats:
            if str(entry.get("conv_id") or "") != conv_id:
                rest.append(entry)
                continue
            if int(entry.get("busy_pid") or 0) == int(pid):
                entry["busy_pid"] = 0
            entry["updated"] = int(time.time())
            used = entry
        chats[:] = ([used] if used is not None else []) + rest


_CONV_ID_PROGRESS_RE = re.compile(r"\bconversation=([^\s,)]+)")


def _try_reserve_chat_slot(session_id: str, pid: int) -> bool:
    """Reserve a concurrency slot for a chat being opened, if one is free.

    The count and the reservation are one locked step, so parallel processes
    cannot both see a free slot and exceed SESSION_MAX_CONCURRENT.
    """
    with _session_edit(session_id) as chats:
        running = [c for c in chats if _pid_alive(c.get("busy_pid"))]
        if len(running) >= SESSION_MAX_CONCURRENT:
            return False
        chats.insert(0, _chat_entry("", pid))
    return True


def _bind_reserved_chat_slot(session_id: str, pid: int, conv_id: str) -> None:
    """Bind a newly dispatched conv_id onto this process's reserved slot."""
    cid = str(conv_id or "").strip()
    if not cid:
        return
    with _session_edit(session_id) as chats:
        for entry in chats:
            if int(entry.get("busy_pid") or 0) == int(pid) and not entry.get("conv_id"):
                entry["conv_id"] = cid
                entry["updated"] = int(time.time())
                return


def _finish_chat_slot(session_id: str, pid: int, conv_id: str, bound_conv_id: str = "") -> None:
    """Turn this process's reserved slot into the chat it opened, or drop it."""
    with _session_edit(session_id) as chats:
        rest = [
            c
            for c in chats
            if not (
                int(c.get("busy_pid") or 0) == int(pid)
                and (
                    not c.get("conv_id")
                    or (bound_conv_id and str(c.get("conv_id") or "") == bound_conv_id)
                )
            )
        ]
        if conv_id:
            rest = [c for c in rest if str(c.get("conv_id") or "") != conv_id]
            rest.insert(0, _chat_entry(conv_id))
        chats[:] = rest


# --- isolation (design section 5) -------------------------------------------


def _git(project_dir: Path, args: list) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-C", str(project_dir)] + args,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _repo_root(project_dir: Path) -> Path | None:
    res = _git(project_dir, ["rev-parse", "--show-toplevel"])
    if res is None or res.returncode != 0:
        return None
    out = res.stdout.strip()
    return Path(out) if out else None


def _common_git_dir(project_dir: Path) -> Path | None:
    res = _git(project_dir, ["rev-parse", "--git-common-dir"])
    if res is None or res.returncode != 0:
        return None
    out = res.stdout.strip()
    if not out:
        return None
    path = Path(out)
    # git prints a path relative to -C <project_dir>; in a worktree this is the
    # shared repository git dir, so one exclude file serves every worktree.
    return path if path.is_absolute() else (Path(project_dir) / path)


def _is_ignored(project_dir: Path) -> bool:
    # Always with the trailing slash: against an absent path, the directory-only
    # rule ".gemini-task/" makes `git check-ignore -q .gemini-task` exit 1 while
    # `git check-ignore -q .gemini-task/` exits 0 (design section 5.1).
    res = _git(project_dir, ["check-ignore", "-q", ISOLATION_ENTRY])
    return res is not None and res.returncode == 0


def _needs_leading_newline(path: Path) -> bool:
    """True when appending to this file would glue two lines together."""
    try:
        if not path.is_file() or not path.stat().st_size:
            return False
        with path.open("rb") as handle:
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except OSError:
        # An unreadable exclude file just means we append without the guard.
        return False


def _append_line(path: Path, line: str) -> None:
    """Append one line with a single atomic O_APPEND write."""
    payload = (line + "\n").encode("utf-8")
    if _needs_leading_newline(path):
        payload = b"\n" + payload
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)


def ensure_isolation(project_dir: Path, *, tracked: bool = False) -> IsolationResult:
    """Make <project>/.gemini-task/ un-committable, without touching tracked files.

    Idempotent. `tracked=True` appends to the repo's .gitignore instead of the
    per-clone .git/info/exclude. Never fails the dispatch: outside a git repo it
    creates the directory and returns method "none".

    The frozen interface in design section 3.1 takes only `project_dir`; the
    keyword-only `tracked` is required by the `pi-gemini isolate --tracked`
    surface (section 3.2, section 5.1) and leaves the one-argument call intact.
    """
    project = Path(project_dir)
    task_root = project / TASK_ROOT_NAME
    # Step 1: the rule is directory-only, so the path must exist before the
    # ignore test means anything.
    task_root.mkdir(parents=True, exist_ok=True)

    repo = _repo_root(project)  # Step 2
    if repo is None:
        return IsolationResult(dir=task_root, repo=None, ignored_before=False, changed=False, method="none")

    if _is_ignored(project):  # Steps 3-4
        return IsolationResult(dir=task_root, repo=repo, ignored_before=True, changed=False, method="none")

    if tracked:
        target = repo / ".gitignore"
        method = "gitignore"
    else:
        common = _common_git_dir(project) or (repo / ".git")
        target = common / "info" / "exclude"
        method = "info/exclude"
    target.parent.mkdir(parents=True, exist_ok=True)
    _append_line(target, ISOLATION_ENTRY)  # Step 5
    return IsolationResult(dir=task_root, repo=repo, ignored_before=False, changed=True, method=method)


# --- brief and model (design sections 4 and 6) ------------------------------

_PLACEHOLDER = re.compile(r"<(task|project_dir|paths|instructions|acceptance|file_rule)>")

# The ground rule about project files: read-only by default, editable with `edits`.
FILE_RULE_READ_ONLY = (
    "Put anything you produce in this task's folder. Leave the project's own files "
    "exactly as they are."
)
FILE_RULE_EDITS = (
    "You may change files in the project: make only the changes the task needs, keep "
    "them minimal, and do not commit or push."
)


def build_brief(spec: TaskSpec) -> str:
    """Fill brief_template.md from a TaskSpec. Single pass, so text that a value
    inserts is never substituted again."""
    template = BRIEF_TEMPLATE_PATH.read_text(encoding="utf-8")
    project = str(spec.project_dir)
    paths = ", ".join(str(p) for p in spec.paths) or project
    values = {
        "task": str(spec.task),
        "project_dir": project,
        "paths": paths,
        "instructions": str(spec.instructions).strip() or DEFAULT_INSTRUCTIONS,
        "acceptance": str(spec.deliverable).strip() or DEFAULT_ACCEPTANCE,
        "file_rule": FILE_RULE_EDITS if spec.edits else FILE_RULE_READ_ONLY,
    }
    brief = _PLACEHOLDER.sub(lambda match: values[match.group(1)], template)
    # An empty placeholder - instructions by default - would otherwise leave a gap
    # of blank lines where a person would leave one.
    return re.sub(r"\n{3,}", "\n\n", brief).strip() + "\n"


def select_model(model: str | None) -> str:
    """The value to pass as --model; "" means omit the flag.

    Only `default` or absent omits it, so GEMINI_APP_DEFAULT_MODEL or the
    current UI model applies (design section 6.2). A brief tier marker never
    selects a model; gemini-app-run only warns about it.
    """
    name = (model or "").strip()
    if not name or name.lower() == "default":
        return ""
    return name


# --- result parsing and exit mapping (design sections 4.1 and 7) ------------


def _load_quality_gate(bin_path: Path):
    key = str(bin_path)
    if key not in _QUALITY_GATE_CACHE:
        loader = importlib.machinery.SourceFileLoader("gemini_app_run_quality_gate", key)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        _QUALITY_GATE_CACHE[key] = module.check_result_quality
    return _QUALITY_GATE_CACHE[key]


def parse_result(result_path: Path, brief_path: Path, project_dir: Path) -> tuple:
    """Run the real hand-back check from gemini-app-run. Returns (ok, issues)."""
    gate = _load_quality_gate(resolve_bin())
    return gate(Path(result_path), Path(brief_path), Path(project_dir))


def _read_result(task_dir: Path | None) -> tuple:
    if task_dir is None:
        return None, ""
    path = Path(task_dir) / "result.md"
    if not path.is_file():
        return None, ""
    try:
        return path, path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return path, ""


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else "no stderr"


def _classify_exit_13(stderr: str, task_dir: Path | None) -> Outcome:
    text = stderr or ""
    for needle, retryable, message in EXIT_13_CAUSES:
        if needle in text:
            return Outcome(
                status="error",
                exit_code=13,
                message=message,
                retryable=retryable,
            )
    return Outcome(
        status="error",
        exit_code=13,
        message=f"dispatch failed (exit 13): {_last_line(text)}",
        retryable=False,
    )


def _classify_exit_11(stderr: str) -> Outcome:
    """Split exit 11: a locked Mac is retryable, a missing app is not."""
    text = stderr or ""
    if any(needle in text for needle in EXIT_11_LOCK_NEEDLES):
        return Outcome(
            status="error",
            exit_code=11,
            message=(
                "the Mac is locked, so macOS does not expose the Gemini window; "
                "unlock the screen and retry the same call."
            ),
            retryable=True,
        )
    return Outcome(
        status="error",
        exit_code=11,
        message=(
            "Gemini.app is missing, not running, or its main window is unavailable; "
            "install or start it and retry."
        ),
        retryable=False,
    )


def _classify_exit_18(stderr: str, task_dir: Path | None) -> Outcome:
    """Exit 18: a chat is busy or gone, or every slot of the session is busy."""
    text = stderr or ""
    if CONV_SLOT_BUSY_NEEDLE in text:
        return Outcome(
            status="error",
            exit_code=18,
            message=(
                f"all {SESSION_MAX_CONCURRENT} Gemini chats of this session are busy; "
                "wait for one to finish, then retry."
            ),
            retryable=True,
        )
    if CONV_NAMED_BUSY_NEEDLE in text:
        tail = text.split(CONV_NAMED_BUSY_NEEDLE, 1)[1].strip()
        cid = tail.splitlines()[0].strip() if tail else ""
        msg = (
            f"chat {cid} stayed busy; wait for it or pass new_chat: true."
            if cid
            else "the named chat stayed busy; wait for it or pass new_chat: true."
        )
        return Outcome(status="error", exit_code=18, message=msg, retryable=True)
    status, retryable, message = EXIT_CODES[18]
    return Outcome(status=status, exit_code=18, message=message, retryable=retryable)


def classify_exit(code: int, stderr: str, task_dir: Path | None) -> Outcome:
    """Map a gemini-app-run exit code to an Outcome. Never raises."""
    if code == 0:
        result_path, result = _read_result(task_dir)
        return Outcome(
            status="done",
            exit_code=0,
            message="the task finished; result.md is ready.",
            retryable=False,
            result_path=result_path,
            result=result,
        )
    if code == 13:
        return _classify_exit_13(stderr, task_dir)
    if code == 11:
        return _classify_exit_11(stderr)
    if code == 18:
        return _classify_exit_18(stderr, task_dir)
    row = EXIT_CODES.get(code)
    if row is None:
        return Outcome(
            status="error",
            exit_code=code,
            message=f"unexpected exit code {code}: {_last_line(stderr)}",
            retryable=False,
        )
    status, retryable, message = row
    result_path, result = _read_result(task_dir) if status == "partial" else (None, "")
    return Outcome(
        status=status,
        exit_code=code,
        message=message,
        retryable=retryable,
        result_path=result_path,
        result=result,
    )


# --- dispatch (design sections 3.1, 5.1, 6.2) -------------------------------


def _result_path_from_stdout(stdout: str) -> Path | None:
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        path = Path(line)
        if path.is_absolute() and path.name == "result.md":
            return path
        return None
    return None


def _brief_matches(candidate: Path, brief_text: str) -> bool:
    """True when this task directory holds exactly our brief."""
    try:
        return (candidate / "brief.md").read_text(encoding="utf-8", errors="replace") == brief_text
    except OSError:
        return False


def _find_task_dir(project_dir: Path, brief_text: str, stdout: str) -> Path | None:
    task_root = Path(project_dir) / TASK_ROOT_NAME
    from_stdout = _result_path_from_stdout(stdout)
    if from_stdout is not None and from_stdout.parent.parent == task_root:
        return from_stdout.parent
    if not task_root.is_dir():
        return None
    candidates = sorted(
        (p for p in task_root.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for candidate in candidates:
        if _brief_matches(candidate, brief_text):
            return candidate
    return candidates[0] if candidates else None


def _read_task_state(task_id: str) -> dict:
    """Best-effort read of gemini-app-run's task state, for conv_id.

    Concurrent dispatches get suffixed ids (20250101-000000-01), so the glob
    alone would match sibling tasks; the record's own task_id decides.
    """
    if not task_id:
        return {}
    records = []
    for path in task_state_dir().glob(f"{task_id}-*.json"):
        record = _read_json_object(path)
        if str(record.get("task_id") or "") != task_id:
            continue
        with contextlib.suppress(OSError):
            records.append((path.stat().st_mtime, record))
    if not records:
        return {}
    return max(records, key=lambda item: item[0])[1]


def _read_json_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _stream_new_lines(handle, seen: int, on_progress) -> int:
    handle.seek(seen)
    chunk = handle.read()
    if not chunk or b"\n" not in chunk:
        return seen
    complete_bytes, _sep, _partial = chunk.rpartition(b"\n")
    for line in complete_bytes.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line:
            on_progress(line)
    return seen + len(complete_bytes) + 1


# gemini-app-run restarts Gemini.app when its uptime passes this limit and no
# conversation is busy. The pi tool must not quit the user's app because it has
# been open a long time; slow-app recovery stays on. An explicit environment
# value wins.
NO_PROACTIVE_RESTART_UPTIME_SECS = str(10 * 365 * 24 * 3600)


def _dispatch_env() -> dict:
    """The environment for gemini-app-run: no proactive uptime restart."""
    env = dict(os.environ)
    if not (env.get("GEMINI_APP_MAX_UPTIME_SECS") or "").strip():
        env["GEMINI_APP_MAX_UPTIME_SECS"] = NO_PROACTIVE_RESTART_UPTIME_SECS
    return env


def _dispatch(cmd: list, on_progress) -> tuple:
    """Run gemini-app-run, streaming its stderr lines to on_progress.

    stdout/stderr go to temp files, so a chatty child can never block on a full
    pipe, and the caller gets the full stderr for classify_exit. start_new_session
    puts the child in its own process group so a caller can kill the group.
    """
    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out_file,
                stderr=err_file,
                start_new_session=True,
                env=_dispatch_env(),
            )
        except OSError as exc:
            return 127, "", str(exc)
        seen = 0
        while proc.poll() is None:
            if on_progress is not None:
                seen = _stream_new_lines(err_file, seen, on_progress)
            time.sleep(0.2)
        if on_progress is not None:
            _stream_new_lines(err_file, seen, on_progress)
        out_file.seek(0)
        stdout = out_file.read().decode("utf-8", "replace")
        err_file.seek(0)
        stderr = err_file.read().decode("utf-8", "replace")
    return proc.returncode, stdout, stderr


def _attach_result(outcome: Outcome, task_dir: Path | None, stdout: str, code: int) -> Outcome:
    """Fill task_id, conv_id and the result text from what the dispatch left behind."""
    if task_dir is not None:
        outcome.task_id = task_dir.name
        outcome.conv_id = str(_read_task_state(task_dir.name).get("conv_id") or "")
    if code != 0:
        return outcome
    # gemini-app-run prints the authoritative result path as its last stdout
    # line; prefer it over the directory scan when it is readable.
    printed_path = _result_path_from_stdout(stdout)
    if printed_path is None:
        return outcome
    try:
        printed_text = printed_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        # Unreadable printed path: keep whatever the scan found.
        return outcome
    outcome.result_path = printed_path
    outcome.result = printed_text
    return outcome


def _progress(on_progress, text: str) -> None:
    if on_progress is not None:
        on_progress(text)


def _wait(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def _chat_gone(code: int, stderr: str) -> bool:
    return code == 18 and CONV_MISSING_NEEDLE in (stderr or "")


def _chat_busy(code: int, stderr: str) -> bool:
    return code == 18 and CONV_BUSY_NEEDLE in (stderr or "")


def _chat_command(base_cmd: list, conv: str, open_new: bool) -> list:
    cmd = list(base_cmd)
    if conv:
        cmd += ["--conv-id", conv]
    elif open_new:
        cmd += ["--new-chat"]
    return cmd


def _pick_free_chat(chats: list, skip: set) -> str:
    """The most recently used chat that is free, or "" when there is none."""
    for entry in chats:
        cid = str(entry.get("conv_id") or "")
        if cid and cid not in skip and not _pid_alive(entry.get("busy_pid")):
            return cid
    return ""


def _dispatch_to_chat(session_id: str, conv_id: str, command, on_progress):
    """Claim a chat, dispatch into it, release it. None when another call holds it."""
    pid = os.getpid()
    if not _mark_chat_busy(session_id, conv_id, pid):
        return None
    try:
        return _dispatch(command(conv_id, False), on_progress)
    finally:
        _clear_chat_busy(session_id, conv_id, pid)


def _dispatch_new_chat(session_id: str, command, on_progress, conv_of):
    """Open a chat in a reserved slot. None when every slot is busy."""
    pid = os.getpid()
    if not _try_reserve_chat_slot(session_id, pid):
        return None
    opened = ""
    bound = ""

    def track_progress(line: str) -> None:
        nonlocal bound
        if not bound:
            match = _CONV_ID_PROGRESS_RE.search(line)
            if match:
                bound = match.group(1)
                _bind_reserved_chat_slot(session_id, pid, bound)
        if on_progress is not None:
            on_progress(line)

    try:
        code, stdout, stderr = _dispatch(command("", True), track_progress)
        opened = conv_of(stdout) or bound
    finally:
        _finish_chat_slot(session_id, pid, opened, bound)
    return code, stdout, stderr


def _step_existing_chat(session_id, target, chats, skip, finish_waits, command, on_progress):
    """Dispatch into one existing chat.

    Returns (outcome, finish_waits): outcome is the call's result tuple, or None
    when the caller should pick a chat again (skip and finish_waits updated).
    """
    result = _dispatch_to_chat(session_id, target, command, on_progress)
    if result is None:
        skip.add(target)
        return None, finish_waits
    code, stdout, stderr = result
    if _chat_gone(code, stderr):
        forget_session_chat(session_id, target)
        return None, finish_waits
    if not _chat_busy(code, stderr):
        return (code, stdout, stderr, "reused"), finish_waits
    # Finishing its last turn: a lone call waits for its own chat so context is
    # kept; a parallel call moves on to another chat.
    siblings = any(
        _pid_alive(c.get("busy_pid")) or str(c.get("conv_id") or "") in skip for c in chats
    )
    if not siblings and finish_waits < SESSION_FINISH_WAIT_RETRIES:
        _progress(
            on_progress,
            "this session's chat is still finishing its last turn; waiting "
            f"({finish_waits + 1}/{SESSION_FINISH_WAIT_RETRIES})",
        )
        _wait(SESSION_WAIT_POLL_SEC)
        return None, finish_waits + 1
    skip.add(target)
    return None, finish_waits


def _named_chat_dispatch(session_id: str, target: str, command, on_progress, conv_of) -> tuple:
    """Dispatch into the chat the caller named, respecting the concurrency cap."""
    pid = os.getpid()
    slot_waits = 0
    finish_waits = 0
    while True:
        state = _try_claim_named_chat(session_id, target, pid)
        if state == "claimed":
            gone = False
            try:
                code, stdout, stderr = _dispatch(command(target, False), on_progress)
                gone = _chat_gone(code, stderr)
            finally:
                if gone:
                    forget_session_chat(session_id, target)
                else:
                    _clear_chat_busy(session_id, target, pid)
            if gone:
                while True:
                    opened = _dispatch_new_chat(session_id, command, on_progress, conv_of)
                    if opened is not None:
                        return opened[0], opened[1], opened[2], "new"
                    if slot_waits >= SESSION_SLOT_WAIT_RETRIES:
                        return 18, "", CONV_SLOT_BUSY_NEEDLE, ""
                    slot_waits += 1
                    _progress(
                        on_progress,
                        f"all {SESSION_MAX_CONCURRENT} chats of this session are busy; waiting "
                        f"({slot_waits}/{SESSION_SLOT_WAIT_RETRIES})",
                    )
                    _wait(SESSION_WAIT_POLL_SEC)
            if _chat_busy(code, stderr):
                if finish_waits < SESSION_FINISH_WAIT_RETRIES:
                    finish_waits += 1
                    _progress(
                        on_progress,
                        f"chat {target} is still running; waiting ({finish_waits}/{SESSION_FINISH_WAIT_RETRIES})",
                    )
                    _wait(SESSION_WAIT_POLL_SEC)
                    continue
                return 18, "", f"{CONV_NAMED_BUSY_NEEDLE} {target}", ""
            return code, stdout, stderr, "reused"
        if slot_waits >= SESSION_SLOT_WAIT_RETRIES:
            if state == "cap_reached":
                return 18, "", CONV_SLOT_BUSY_NEEDLE, ""
            return 18, "", f"{CONV_NAMED_BUSY_NEEDLE} {target}", ""
        slot_waits += 1
        if state == "cap_reached":
            _progress(
                on_progress,
                f"all {SESSION_MAX_CONCURRENT} chats of this session are busy; waiting "
                f"({slot_waits}/{SESSION_SLOT_WAIT_RETRIES})",
            )
        else:
            _progress(
                on_progress,
                f"chat {target} is busy; waiting ({slot_waits}/{SESSION_SLOT_WAIT_RETRIES})",
            )
        _wait(SESSION_WAIT_POLL_SEC)


def _session_dispatch(session_id: str, spec: TaskSpec, command, on_progress, conv_of) -> tuple:
    """Pick a chat for this call and dispatch it.

    A session owns up to SESSION_CHAT_HISTORY chats and runs at most
    SESSION_MAX_CONCURRENT of them at once. A call without new_chat continues
    the most recently used chat that is free; when none is free it opens a new
    chat, or waits for a slot when the cap is reached. `chat` names one chat of
    the session to continue instead. Returns (code, stdout, stderr, chat_action).
    """
    named_chat = str(spec.chat or "").strip()
    if named_chat:
        return _named_chat_dispatch(session_id, named_chat, command, on_progress, conv_of)
    skip: set = set()  # chats this call already found busy
    finish_waits = 0
    slot_waits = 0
    while True:
        chats = _session_entries(_read_sessions(), session_id)
        target = "" if spec.new_chat else _pick_free_chat(chats, skip)
        if target:
            outcome, finish_waits = _step_existing_chat(
                session_id, target, chats, skip, finish_waits, command, on_progress
            )
            if outcome is not None:
                return outcome
        else:
            opened = _dispatch_new_chat(session_id, command, on_progress, conv_of)
            if opened is not None:
                return opened[0], opened[1], opened[2], "new"
            # Every chat of this session is running: wait for one to finish.
            if slot_waits >= SESSION_SLOT_WAIT_RETRIES:
                return 18, "", CONV_SLOT_BUSY_NEEDLE, ""
            slot_waits += 1
            _progress(
                on_progress,
                f"all {SESSION_MAX_CONCURRENT} chats of this session are busy; waiting "
                f"({slot_waits}/{SESSION_SLOT_WAIT_RETRIES})",
            )
            _wait(SESSION_WAIT_POLL_SEC)
            skip.clear()


def _validate_spec(spec) -> None:
    if spec is None:
        raise ValueError("spec is required")
    if not str(spec.task or "").strip():
        raise ValueError("TaskSpec.task is required")
    if spec.project_dir is None:
        raise ValueError("TaskSpec.project_dir is required")
    named_chat = str(spec.chat or "").strip()
    if named_chat and spec.new_chat:
        raise ValueError("TaskSpec.chat and TaskSpec.new_chat cannot both be set")
    if named_chat and not str(spec.session_id or "").strip():
        raise ValueError("TaskSpec.chat requires TaskSpec.session_id")


def _base_command(bin_path: Path, project: Path, brief_path: Path, spec: TaskSpec, timeout_min: int) -> list:
    cmd = [
        str(bin_path),
        "--dir", str(project),
        "--brief", str(brief_path),
        "--quality-gate",
        "--timeout", str(timeout_min),
    ]
    model = select_model(spec.model)
    if model:
        cmd += ["--model", model]
    return cmd


def _dispatch_spec(spec: TaskSpec, project: Path, brief_text: str, base_cmd: list, on_progress) -> tuple:
    """Dispatch to the session's chats, or to the pool when there is no session."""
    session_id = str(spec.session_id or "").strip()
    if not session_id:
        open_new = bool(spec.new_chat)
        code, stdout, stderr = _dispatch(_chat_command(base_cmd, "", open_new), on_progress)
        return code, stdout, stderr, ("new" if open_new else "")

    def conv_of(stdout_text: str) -> str:
        task_dir = _find_task_dir(project, brief_text, stdout_text)
        if task_dir is None:
            return ""
        return str(_read_task_state(task_dir.name).get("conv_id") or "")

    return _session_dispatch(
        session_id,
        spec,
        lambda conv, open_new: _chat_command(base_cmd, conv, open_new),
        on_progress,
        conv_of,
    )


def run(spec: TaskSpec, *, timeout_min: int, on_progress=None) -> Outcome:
    """Dispatch one brief to Gemini.app and return its Outcome.

    Raises ValueError only for programmer error (a missing required field).
    Every Gemini-side failure comes back as an Outcome whose status and message
    come from classify_exit.
    """
    _validate_spec(spec)
    project = Path(spec.project_dir).expanduser().resolve()
    # Name the same folder in the brief and on the command line.
    spec = dataclasses.replace(spec, project_dir=project)
    isolation = ensure_isolation(project)
    brief_text = build_brief(spec)

    bin_path = resolve_bin()
    if not bin_path.exists():
        return Outcome(
            status="error",
            exit_code=127,
            message=f"gemini-app-run not found at {bin_path}; install it or set GEMINI_APP_RUN_BIN.",
            retryable=False,
            isolation=isolation,
        )

    with tempfile.TemporaryDirectory(prefix="pi-gemini-brief-") as brief_dir:
        brief_path = Path(brief_dir) / "brief.md"
        brief_path.write_text(brief_text, encoding="utf-8")
        base_cmd = _base_command(bin_path, project, brief_path, spec, timeout_min)
        code, stdout, stderr, chat_action = _dispatch_spec(
            spec, project, brief_text, base_cmd, on_progress
        )

    task_dir = _find_task_dir(project, brief_text, stdout)
    outcome = classify_exit(code, stderr, task_dir)
    outcome.isolation = isolation
    outcome = _attach_result(outcome, task_dir, stdout, code)
    outcome.chat_action = chat_action
    return outcome
