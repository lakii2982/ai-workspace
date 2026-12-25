"""Bounded project decisions. Writers hold the workspace lock throughout."""
from __future__ import annotations

import datetime as dt
import json
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .core import Error, atomic, now
from .memories import Memories, normalized_decision as normalized
from .platform_runtime import open_shared_read, read_shared_bytes

SECTIONS = ('硬约束与口径', '当前有效决策', '踩坑与卡点')
EMPTY = '\n\n'.join('## ' + name for name in SECTIONS) + '\n'
ENTRY = re.compile(r'- \[(confirmed|tentative)\] (?:\[(JOB-[0-9]+)\] )?(.+)')
MAX_BYTES = 3072
MAX_ITEMS = 20


def entries(decisions, handoff_note):
    if decisions is not None and not isinstance(decisions, list):
        raise Error('INVALID_ARGUMENT', 'decisions must be a list')
    for value in [*(decisions or []), *([] if handoff_note is None else [handoff_note])]:
        item = value if isinstance(value, dict) else {'text': value}
        text = item.get('text')
        confidence = item.get('confidence', 'tentative')
        section = item.get('section', SECTIONS[1])
        if (not isinstance(text, str) or not text.strip() or '\x00' in text
                or section not in SECTIONS or confidence not in ('confirmed', 'tentative')):
            raise Error('INVALID_ARGUMENT', 'Expected non-empty decision text, valid section and confidence')
        yield section, confidence, ' '.join(text.split())


def _check_size(size, count):
    if size > MAX_BYTES or count > MAX_ITEMS:
        raise Error('PROJECT_CARD_LIMIT', f'PROJECT_CARD.md {count}/{MAX_ITEMS} 条，{size}/{MAX_BYTES} 字节，'
                    '请合并或归档后重试，未自动删除。')


def _read(w, project):
    relative = (Path(project['path']) / '记忆' / 'PROJECT_CARD.md').as_posix()
    path = Memories(w)._guard_path(relative)
    try:
        with open_shared_read(path) as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return path, None, EMPTY, []
    _check_size(len(raw), 0)
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise Error('PROJECT_CARD_INVALID', 'PROJECT_CARD.md must be UTF-8') from exc
    headings, rows = [], []
    for i, line in enumerate(text.splitlines()):
        if not line.strip():
            continue
        if line.startswith('## '):
            headings.append(line[3:].rstrip())
        elif headings and (match := ENTRY.fullmatch(line)) and match[3].strip():
            rows.append((i, *match.groups()))
        else:
            raise Error('PROJECT_CARD_INVALID', f'请核对 PROJECT_CARD.md 第 {i + 1} 行，原文保留。')
    if tuple(headings) != SECTIONS:
        raise Error('PROJECT_CARD_INVALID', '请核对 PROJECT_CARD.md 三节标题，原文保留。')
    _check_size(len(raw), len(rows))
    return path, raw, text, rows


def _restore(path, old, written):
    if path.is_file() and read_shared_bytes(path) == written:
        if old is None:
            path.unlink()
        else:
            atomic(path, old)


@contextmanager
def handoff_transaction(w):
    """Compensate Markdown replacement if checkpoint or SQLite commit fails."""
    with ExitStack() as undo:
        with w.db().connect(write=True) as conn:
            yield conn, undo
        undo.pop_all()


def _upsert(w, undo, project, tid, changes, completed):
    path, old, text, rows = _read(w, project)
    lines = text.splitlines()
    existing = {}
    for i, confidence, job, body in rows:
        if job == tid:
            existing[normalized(body)] = i
            if completed and confidence == 'tentative':
                lines[i] = lines[i].replace('[tentative]', '[confirmed]', 1)
    added = {}
    for section, confidence, body in changes:
        key = normalized(body)
        if completed:
            confidence = 'confirmed'
        if key in existing:
            i = existing[key]
            if confidence == 'confirmed':
                lines[i] = lines[i].replace('[tentative]', '[confirmed]', 1)
        elif key not in added or confidence == 'confirmed':
            added[key] = (section, f'- [{confidence}] [{tid}] {body}')
    if not added and lines == text.splitlines():
        return
    for section in reversed(SECTIONS):
        start = next(i for i, line in enumerate(lines) if line.strip() == '## ' + section)
        pos = start + 1
        while pos < len(lines) and not lines[pos].startswith('## '):
            pos += 1
        while pos > start + 1 and not lines[pos - 1].strip():
            pos -= 1
        lines[pos:pos] = [line for name, line in added.values() if name == section]
    data = ('\n'.join(lines) + '\n').encode()
    _check_size(len(data), len(rows) + len(added))
    undo.callback(_restore, path, old, data)
    Memories(w)._replace_with_history(path, old, data)


def _has_timestamp(conn):
    return any(col['name'] == 'handed_off_at' for col in conn.execute('PRAGMA table_info(tasks)'))


def mark_handoff(conn, tid, stamp):
    # Older v2 stores need no re-init or schema writes on read.
    if not _has_timestamp(conn):
        conn.execute('ALTER TABLE tasks ADD COLUMN handed_off_at TEXT')
    conn.execute('UPDATE tasks SET handed_off_at=? WHERE task_id=?', (stamp, tid))


def apply_handoff(w, conn, undo, project, task, stamp, *, decisions=None, handoff_note=None,
                  status=None, confirm_handoff=False, publishing=False):
    if type(confirm_handoff) is not bool or (handoff_note is not None and not isinstance(handoff_note, str)):
        raise Error('INVALID_ARGUMENT', 'Expected boolean confirm_handoff and text handoff_note')
    changes = list(entries(decisions, handoff_note))
    if confirm_handoff:
        status = 'completed'
    elif status is None and (handoff_note is not None or (publishing and changes)):
        status = 'handed_off'
    tid = task['task_id']
    if status is not None:
        conn.execute('UPDATE tasks SET status=?, updated_at=? WHERE task_id=?', (status, stamp, tid))
        if status == 'handed_off':
            mark_handoff(conn, tid, stamp)
        elif task['status'] == 'handed_off':
            mark_handoff(conn, tid, None)
    if decisions is not None:
        texts = [item['text'] if isinstance(item, dict) else item for item in decisions]
        if publishing:
            # Publishing another deliverable must not replace a prior checkpoint.
            merged = {normalized(text): text for text in task['decisions']}
            for text in texts:
                merged.setdefault(normalized(text), text)
            texts = list(merged.values())
        conn.execute('UPDATE tasks SET decisions_json=?, updated_at=? WHERE task_id=?',
                     (json.dumps(texts, ensure_ascii=False), stamp, tid))
    if changes or status == 'completed':
        _upsert(w, undo, project, tid, changes, (status or task['status']) == 'completed')


def handoff_time(conn):
    # AIWS writes ISO UTC timestamps. Older records fall back to updated_at.
    return 'COALESCE(handed_off_at, updated_at)' if _has_timestamp(conn) else 'updated_at'


def dormant_filter(conn):
    stamp = handoff_time(conn)
    cutoff = dt.datetime.fromisoformat(now()) - dt.timedelta(days=14)
    return f"(status = 'handed_off' AND {stamp} < ?)", cutoff.isoformat()


def card_context(w, conn, project):
    result = {'project_card': '', 'pending_confirm': []}
    try:
        _, _, result['project_card'], rows = _read(w, project)
    except (Error, OSError) as exc:
        warning = exc if isinstance(exc, Error) else Error('INVALID_DATA', str(exc))
        result['project_card_warning'] = {'code': warning.code, 'message': warning.message}
        return result, set()
    jobs = sorted({job for _, confidence, job, _ in rows if job and confidence == 'tentative'})
    if jobs:
        dormant, cutoff = dormant_filter(conn)
        markers = ','.join('?' for _ in jobs)
        result['pending_confirm'] = [dict(row) for row in conn.execute(
            f"SELECT task_id, title FROM tasks WHERE project_id=? AND status='handed_off' "
            f"AND NOT {dormant} AND task_id IN ({markers}) ORDER BY {handoff_time(conn)} DESC, task_id DESC LIMIT 3",
            (project['project_id'], cutoff, *jobs))]
    return result, {normalized(body) for _, _, _, body in rows}
