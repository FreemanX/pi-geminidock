#!/usr/bin/env python3
"""Core of the pi -> Gemini.app bridge.

One core, two thin callers (the `pi-gemini` CLI and, through it, the pi
extension). This module owns brief assembly, dispatch, exit-code mapping,
model selection and the isolation hook. It is called as a plain library, so it
is testable without pi and without a live Gemini.app.

Design: docs/design-pi-subagent.md sections 3.1, 4, 5, 6, 7.
"""

from __future__ import annotations

import dataclasses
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
CONV_BUSY_WAIT_SEC = 10
CONV_BUSY_RETRIES = 12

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
        "a confirmation card is waiting in Gemini.app; answer it, then continue "
        "with --conv-id.",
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


# --- session chat (design section 3.3) --------------------------------------

SESSION_STORE_NAME = "pi_sessions.json"


def _session_store_path() -> Path:
    return state_dir() / SESSION_STORE_NAME


def _load_session_chats() -> dict:
    try:
        data = json.loads(_session_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    chats = data.get("chats") if isinstance(data, dict) else None
    return chats if isinstance(chats, dict) else {}


def _save_session_chats(chats: dict) -> None:
    """Write the store atomically; a state-dir error costs only a fresh chat."""
    path = _session_store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".pi_sessions-", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"chats": chats}, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def session_chat(session_id: str) -> str:
    """The Gemini conversation bound to this pi session, or "" when there is none."""
    entry = _load_session_chats().get(str(session_id or ""))
    if isinstance(entry, dict):
        return str(entry.get("conv_id") or "")
    return ""


def remember_session_chat(session_id: str, conv_id: str) -> None:
    sid = str(session_id or "")
    cid = str(conv_id or "")
    if not sid or not cid:
        return
    chats = _load_session_chats()
    chats[sid] = {"conv_id": cid, "updated": int(time.time())}
    _save_session_chats(chats)


def forget_session_chat(session_id: str) -> None:
    sid = str(session_id or "")
    chats = _load_session_chats()
    if sid in chats:
        del chats[sid]
        _save_session_chats(chats)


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

_PLACEHOLDER = re.compile(r"<(task|project_dir|paths|instructions|acceptance)>")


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
    """Best-effort read of gemini-app-run's task state, for conv_id."""
    if not task_id:
        return {}
    tasks = task_state_dir()
    if not tasks.is_dir():
        return {}
    best_path = None
    best_mtime = None
    for path in tasks.glob(f"{task_id}-*.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if best_mtime is None or mtime > best_mtime:
            best_mtime = mtime
            best_path = path
    if best_path is None:
        return {}
    try:
        return json.loads(best_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _stream_new_lines(handle, seen: int, on_progress) -> int:
    handle.seek(seen)
    chunk = handle.read()
    if not chunk:
        return seen
    text = chunk.decode("utf-8", "replace")
    if "\n" not in text:
        return seen
    complete, _sep, _partial = text.rpartition("\n")
    for line in complete.splitlines():
        line = line.strip()
        if line:
            on_progress(line)
    return seen + len(complete.encode("utf-8")) + 1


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


def run(spec: TaskSpec, *, timeout_min: int, on_progress=None) -> Outcome:
    """Dispatch one brief to Gemini.app and return its Outcome.

    Raises ValueError only for programmer error (a missing required field).
    Every Gemini-side failure comes back as an Outcome whose status and message
    come from classify_exit.
    """
    if spec is None:
        raise ValueError("spec is required")
    if not str(spec.task or "").strip():
        raise ValueError("TaskSpec.task is required")
    if spec.project_dir is None:
        raise ValueError("TaskSpec.project_dir is required")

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
        base_cmd = [
            str(bin_path),
            "--dir", str(project),
            "--brief", str(brief_path),
            "--quality-gate",
            "--timeout", str(timeout_min),
        ]
        model = select_model(spec.model)
        if model:
            base_cmd += ["--model", model]

        def command(conv: str, open_new: bool) -> list:
            cmd = list(base_cmd)
            if conv:
                cmd += ["--conv-id", conv]
            elif open_new:
                cmd += ["--new-chat"]
            return cmd

        # A pi session keeps one Gemini chat: the first call opens it, later calls
        # continue it, so context carries over without reusing chats across
        # sessions. `new_chat` opens a fresh chat for an unrelated task.
        session_id = str(spec.session_id or "").strip()
        conv_id = "" if spec.new_chat else (session_chat(session_id) if session_id else "")
        open_new = spec.new_chat or bool(session_id and not conv_id)
        chat_action = "reused" if conv_id else ("new" if open_new else "")

        code, stdout, stderr = _dispatch(command(conv_id, open_new), on_progress)
        # A recorded chat can be gone (app restarted, chat deleted). gemini-app-run
        # exits 18 for that; forget the binding and open a new chat once.
        if conv_id and code == 18 and CONV_MISSING_NEEDLE in (stderr or ""):
            forget_session_chat(session_id)
            conv_id = ""
            chat_action = "new"
            code, stdout, stderr = _dispatch(command("", True), on_progress)
        # Right after a task writes DONE the chat can still be finishing its turn;
        # wait for it instead of failing the follow-up.
        busy_waits = 0
        while (
            conv_id
            and code == 18
            and CONV_BUSY_NEEDLE in (stderr or "")
            and busy_waits < CONV_BUSY_RETRIES
        ):
            busy_waits += 1
            if on_progress is not None:
                on_progress(
                    f"this session's chat is still finishing its last turn; "
                    f"waiting ({busy_waits}/{CONV_BUSY_RETRIES})"
                )
            if CONV_BUSY_WAIT_SEC > 0:
                time.sleep(CONV_BUSY_WAIT_SEC)
            code, stdout, stderr = _dispatch(command(conv_id, False), on_progress)

    task_dir = _find_task_dir(project, brief_text, stdout)
    outcome = classify_exit(code, stderr, task_dir)
    outcome.isolation = isolation
    outcome = _attach_result(outcome, task_dir, stdout, code)
    outcome.chat_action = chat_action
    if session_id and outcome.conv_id:
        remember_session_chat(session_id, outcome.conv_id)
    return outcome
