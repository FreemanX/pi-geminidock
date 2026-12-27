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


def queue_info(run):
    return read_json(run / 'gemini-app-queue.json')


def queue_position(queued_at, pid, slots, waiting):
    """Position among live App contenders, ordered by queue entry and PID."""
    ahead = set()
    for file in waiting.glob('*/meta.json'):
        try:
            other = int(file.parent.name)
            record = read_json(file)
            if record.get('engine') == 'gemini-app' and (waiting.parent / 'codex-wait' / str(other)).is_file():
                os.kill(other, 0)
                if (record['queued_at'], other) < (queued_at, pid):
                    ahead.add(other)
        except (OSError, ValueError, KeyError):
            continue
    for slot in slots.glob('*/'):
        try:
            other = int(read_text(slot / 'pid'))
            os.kill(other, 0)
            path = read_text(slot / 'run').strip()
            if not path:
                continue
            record = queue_info(Path(path))
            if record.get('status') == 'queued' and (record['queued_at'], other) < (queued_at, pid):
                ahead.add(other)
        except (OSError, ValueError, KeyError):
            continue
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


def writes_summary(brief, result, events):
    if not STORE_WORDS.search(NEGATED.sub('', brief)):
        return ''
    evidence = []
    heading = re.compile(r'^\s*(?:#+\s*)?(?:\*\*)?(?:Completed writes|Writes completed|Written|Completed writing)(?:\*\*)?\s*[:]?\s*(.*)$')
    completed = re.compile(r'(?:successfully (?:created|published|listed|wrote|wrote back|updated|repriced|submitted|added)|(?:created|published|listed|wrote|repriced) successfully)')
    unrelated = re.compile(r'^(?:none|nothing|not|no|pending|not yet|n/a|planned)(?:$|[\s.,:]|[^\d])')
    for source in [result] + [
        str(item.get(key) or '') for event in events
        if event.get('type') == 'item.completed'
        for item in [event.get('item') or {}]
        if item.get('type') in ('agent_message', 'command_execution')
        for key in ('text', 'aggregated_output')
    ]:
        in_section = False
        for line in source.splitlines():
            line = line.strip()
            match = heading.match(line)
            if match:
                in_section = True
                line = match[1].strip()
            elif line.startswith('#') or re.match(r'^(?:acceptance|not done|status)\s*[:]', line):
                in_section = False
            entry = line.lstrip('-* ').strip()
            if (entry and entry != 'DONE' and (in_section or completed.search(entry))
                    and not unrelated.match(entry) and entry not in evidence):
                evidence.append(entry)
    body = '\n'.join(f'- {line}' for line in evidence) or 'No writes verified; check the store directly first'
    return '## Completed writes\n' + body + '\n\n'


def register_outcome(run, failure, route, directory):
    """Keep a locked pool streak across concurrent runs."""
    home = Path.home()
    state = Path(os.environ.get('GEMINI_APP_RUN_STATE_DIR', str(home / '.local/share/gemini-app-kit/state')))
    state.mkdir(parents=True, exist_ok=True)
    ledger = state / 'gemini-app-health.json'
    pause = state / PAUSE_FILE
    with (state / 'gemini-app-health.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = read_json(ledger)
        recent = records.get('recent', [])
        # Removing the pause switch means a fix; old losses do not count toward the new round after a fix.
        if records.get('paused') and not pause.exists():
            recent = []
            records['paused'] = False
        if failure not in {'repo-unmounted', 'paused', 'lost', 'continue-exhausted', 'needs-attention'} and not any(item[0] == str(run) for item in recent):
            recent = (recent + [[str(run), failure]])[-FAILURE_STREAK:]
        records['recent'] = recent
        if failure and len(recent) == FAILURE_STREAK and all(item[1] == failure for item in recent):
            if not pause.exists():
                write_json(pause, {'reason': failure, 'at': datetime.datetime.now().astimezone().isoformat()})
            records['paused'] = True
        if failure and failure != 'paused':
            print(f'Gemini App failure record · {run} · type {failure} · dir {directory}', file=sys.stderr)
        write_json(ledger, records)
