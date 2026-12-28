"""Shared Gemini App queue, progress, and stop receipts."""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


STOP_MESSAGE = 'Gemini App failed; work is paused. Re-dispatch after it is fixed'
UNMOUNTED_MESSAGE = 'Gemini App is not connected to this directory; link the parent directory in settings first'
PAUSE_FILE = 'gemini-app-paused'
# Basis: the task spec says do not repeat an alert for the same problem within half an hour.
FAILURE_STREAK = 3  # Basis: three recent same-type failures in the pool stop dispatch.
STORE_WORDS = re.compile(r'write.?store|store write|write back to store|change price|(?<![/{,])tts_cli|store interface', re.I)
# Basis: reuse the 20-character match boundary for negated phrases from the pre-dispatch check.
NEGATED = re.compile(r'(?:⛔|forbid|do not|dont|must not|cannot|never)[^.;,!\n]{0,20}')


def read_text(path):
    try:
        return path.read_text(errors='replace')
    except OSError:
        return ''


def read_json(path):
    try:
        value = json.loads(read_text(path))
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def write_json(path, value):
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False) + '\n')
    tmp.replace(path)


def _waiting_contender(file, waiting):
    """(queued_at, pid) for a live contender in the waiting dir, else None."""
    try:
        other = int(file.parent.name)
        record = read_json(file)
        os.kill(other, 0)
    except (OSError, ValueError, KeyError):
        return None
    if record.get('engine') != 'gemini-app':
        return None
    if not (waiting.parent / 'codex-wait' / str(other)).is_file():
        return None
    queued_at = record.get('queued_at')
    return None if queued_at is None else (queued_at, other)


def _slot_contender(slot):
    """(queued_at, pid) for a live queued contender holding a slot, else None."""
    try:
        other = int(read_text(slot / 'pid'))
        os.kill(other, 0)
        path = read_text(slot / 'run').strip()
    except (OSError, ValueError, KeyError):
        return None
    if not path:
        return None
    record = read_json(Path(path) / 'gemini-app-queue.json')
    if record.get('status') != 'queued':
        return None
    queued_at = record.get('queued_at')
    return None if queued_at is None else (queued_at, other)


def queue_position(queued_at, pid, slots, waiting):
    """Position among live App contenders, ordered by queue entry and PID."""
    mine = (queued_at, pid)
    contenders = [_waiting_contender(f, waiting) for f in waiting.glob('*/meta.json')]
    contenders += [_slot_contender(s) for s in slots.glob('*/')]
    ahead = {c[1] for c in contenders if c is not None and c < mine}
    return 1 + len(ahead)


def snapshot(root, *, workspace=False):
    """Take a metadata snapshot, including removals and same-size edits."""
    if root is None:
        return {}
    result = {}
    for directory, dirs, files in os.walk(root):
        if workspace:
            dirs[:] = [name for name in dirs if name not in
                       {'.git', '.gemini-task', 'node_modules', '.venv', '__pycache__'}]
        for name in dirs + files:
            if name in {'.git', '.alive'}:
                continue
            path = Path(directory) / name
            try:
                st = path.lstat()
            except OSError:
                continue
            result[str(path.relative_to(root))] = (st.st_mtime_ns, st.st_size, st.st_ino)
    return result


def task_dir(run):
    value = read_text(run / 'gemini-task-dir').strip()
    return Path(value) if value else None


def saved_result(run):
    """Prefer the App's current file over the copy made during wrapper shutdown."""
    folder = task_dir(run)
    return (read_text(folder / 'result.md') if folder else '') or read_text(run / 'result.md')


def has_done(result):
    lines = result.rstrip().splitlines()
    return bool(lines and lines[-1].strip('`*_ \t\r') == 'DONE')


HEADING = re.compile(r'^\s*(?:#+\s*)?(?:\*\*)?(?:Completed writes|Writes completed|Written|Completed writing)(?:\*\*)?\s*[:]?\s*(.*)$')
COMPLETED = re.compile(r'(?:successfully (?:created|published|listed|wrote|wrote back|updated|repriced|submitted|added)|(?:created|published|listed|wrote|repriced) successfully)')
UNRELATED = re.compile(r'^(?:none|nothing|not|no|pending|not yet|n/a|planned)(?:$|[\s.,:]|[^\d])')


def _summary_sources(result, events):
    """The result text and every completed agent message or command output."""
    sources = [result]
    for event in events:
        if event.get('type') != 'item.completed':
            continue
        item = event.get('item') or {}
        if item.get('type') not in ('agent_message', 'command_execution'):
            continue
        for key in ('text', 'aggregated_output'):
            sources.append(str(item.get(key) or ''))
    return sources


def _is_claim(entry, in_section):
    if not entry or entry == 'DONE':
        return False
    if not (in_section or COMPLETED.search(entry)):
        return False
    return not UNRELATED.match(entry)


def _summary_evidence(source):
    """Lines that claim a completed write, in order."""
    evidence = []
    in_section = False
    for raw in source.splitlines():
        line = raw.strip()
        match = HEADING.match(line)
        if match:
            in_section = True
            line = match[1].strip()
        elif line.startswith('#') or re.match(r'^(?:acceptance|not done|status)\s*[:]', line):
            in_section = False
        entry = line.lstrip('-* ').strip()
        if _is_claim(entry, in_section) and entry not in evidence:
            evidence.append(entry)
    return evidence


def writes_summary(brief, result, events):
    if not STORE_WORDS.search(NEGATED.sub('', brief)):
        return ''
    evidence = []
    for source in _summary_sources(result, events):
        for entry in _summary_evidence(source):
            if entry not in evidence:
                evidence.append(entry)
    body = '\n'.join(f'- {line}' for line in evidence) or 'No writes verified; check the store directly first'
    return '## Completed writes\n' + body + '\n\n'


IGNORED_FAILURES = {'repo-unmounted', 'paused', 'lost', 'continue-exhausted', 'needs-attention'}


def _health_state():
    home = Path.home()
    state = Path(os.environ.get('GEMINI_APP_RUN_STATE_DIR', str(home / '.local/share/gemini-app-kit/state')))
    state.mkdir(parents=True, exist_ok=True)
    return state, state / 'gemini-app-health.json', state / PAUSE_FILE


def _streak(records, pause, run, failure):
    """Apply the fix and dedupe rules to the recent failures."""
    recent = records.get('recent', [])
    # Removing the pause switch means a fix; old losses do not count toward the new round after a fix.
    if records.get('paused') and not pause.exists():
        recent = []
        records['paused'] = False
    if failure not in IGNORED_FAILURES and not any(item[0] == str(run) for item in recent):
        recent = (recent + [[str(run), failure]])[-FAILURE_STREAK:]
    return recent


def _pause_on_streak(records, recent, pause, failure):
    if not failure or len(recent) != FAILURE_STREAK or not all(item[1] == failure for item in recent):
        return
    if not pause.exists():
        write_json(pause, {'reason': failure, 'at': datetime.datetime.now().astimezone().isoformat()})
    records['paused'] = True


def register_outcome(run, failure, route, directory):
    """Keep a locked pool streak across concurrent runs."""
    state, ledger, pause = _health_state()
    with (state / 'gemini-app-health.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = read_json(ledger)
        recent = _streak(records, pause, run, failure)
        records['recent'] = recent
        _pause_on_streak(records, recent, pause, failure)
        if failure and failure != 'paused':
            print(f'Gemini App failure record · {run} · type {failure} · dir {directory}', file=sys.stderr)
        write_json(ledger, records)
