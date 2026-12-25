"""Persist task state and the replayable decision ledger together."""
from __future__ import annotations

import json
from contextlib import contextmanager

from .core import Error
from .memories import normalized_decision as normalized
from .project_card import Projection, SECTIONS, legacy_entries, task_columns


@contextmanager
def handoff_transaction(w):
    projection = Projection(w)
    with w.db().connect(write=True) as conn:
        yield conn, projection
    projection.refresh()


def _ensure_column(conn, columns, name):
    if name not in columns:
        conn.execute(f'ALTER TABLE tasks ADD COLUMN {name} TEXT')
        columns.add(name)


def mark_handoff(conn, tid, stamp):
    _ensure_column(conn, task_columns(conn), 'handed_off_at')
    conn.execute('UPDATE tasks SET handed_off_at=? WHERE task_id=?', (stamp, tid))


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


def apply_handoff(w, conn, projection, project, task, stamp, *, decisions=None, handoff_note=None,
                  status=None, confirm_handoff=False, publishing=False, confirm_decisions=None,
                  values=None, stored=None):
    """Combine the checkpoint, status and replay data in one task UPDATE."""
    if type(confirm_handoff) is not bool or (handoff_note is not None and not isinstance(handoff_note, str)):
        raise Error('INVALID_ARGUMENT', 'Expected boolean confirm_handoff and text handoff_note')
    changes = list(entries(decisions, handoff_note))
    if confirm_handoff:
        status = 'completed'
    elif status is None and (handoff_note is not None or (publishing and changes)):
        status = 'handed_off'
    tid = task['task_id']
    values = {'updated_at': stamp} if values is None else values
    if status is not None:
        values['status'] = status
    if decisions is not None:
        texts = [item['text'] if isinstance(item, dict) else item for item in decisions]
        if publishing:
            merged = {normalized(text): text for text in task['decisions']}
            for text in texts:
                merged.setdefault(normalized(text), text)
            texts = list(merged.values())
        values['decisions_json'] = json.dumps(texts, ensure_ascii=False)

    if changes or confirm_decisions is not None or status in ('completed', 'handed_off') or (
            status is not None and task['status'] == 'handed_off'):
        if stored is None:
            stored = conn.execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone()
        columns = set(stored.keys())
        raw = stored['card_json'] if 'card_json' in columns else None
        if status == 'handed_off' or (status is not None and task['status'] == 'handed_off'):
            _ensure_column(conn, columns, 'handed_off_at')
            values['handed_off_at'] = stamp if status == 'handed_off' else None
        _ensure_column(conn, columns, 'card_json')
        ledger = _merge(w, raw, projection, project, task, stamp, changes, status, confirm_decisions)
        if ledger:
            values['card_json'] = ledger

    assignments = ', '.join(f'{field} = ?' for field in values)
    conn.execute(f'UPDATE tasks SET {assignments} WHERE task_id = ?', (*values.values(), tid))
    if 'card_json' in values:
        projection.capture(conn, project, columns)


def _merge(w, raw, projection, project, task, stamp, changes, status, confirm_decisions):
    tid = task['task_id']
    rows = {normalized(row[2]): row for row in json.loads(raw or '[]')}
    if raw is None and (task['decisions'] or task['status'] == 'handed_off'):
        try:
            for item in legacy_entries(w, project, tid):
                rows[normalized(item.text)] = [item.section, item.confidence, item.text, task['updated_at']]
        except (OSError, Error) as exc:
            projection.result['project_card_warning'] = {'code': 'PROJECT_CARD_UNAVAILABLE', 'message': str(exc)}
    for section, confidence, text in changes:
        row = rows.setdefault(normalized(text), [section, confidence, text, stamp])
        if confidence == 'confirmed':
            row[1] = 'confirmed'
        if section == SECTIONS[0]:
            row[0] = section
    if confirm_decisions is not None:
        if not isinstance(confirm_decisions, list) or status == 'completed':
            raise Error('INVALID_ARGUMENT', 'Confirm a list of decision texts separately from closing the task')
        for text in confirm_decisions:
            if not isinstance(text, str) or normalized(text) not in rows:
                raise Error('INVALID_ARGUMENT', 'Unknown decision for this task')
            rows[normalized(text)][1] = 'confirmed'
    if not rows:
        return
    for row in rows.values():
        if (status or task['status']) == 'completed':
            row[1] = 'confirmed'
        elif status == 'in_progress' and task['status'] == 'handed_off':
            row[3] = stamp
    return json.dumps(list(rows.values()), ensure_ascii=False)
