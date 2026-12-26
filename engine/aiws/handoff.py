"""Persist task state and the replayable decision ledger together."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar

from .core import Error
from .memories import normalized_decision as normalized
from .project_card import Projection, SECTIONS, import_rows, ledger_rows, legacy_publication_ids, task_columns


_committed = ContextVar('committed_tasks', default=None)


@contextmanager
def committed_tasks():
    """Collect commits for one service call, including any recovered publications."""
    tasks = set()
    token = _committed.set(tasks)
    try:
        yield tasks
    finally:
        _committed.reset(token)


@contextmanager
def handoff_transaction(w, *, recover=None):
    if recover:
        recover()
    projection = Projection(w)
    with w.db().connect(write=True) as conn:
        yield conn, projection
    committed = _committed.get()
    if committed is not None and projection.updated_task:
        committed.add(projection.updated_task)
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
        replaces = item.get('replaces')
        confidence = item.get('confidence', 'confirmed' if replaces is not None else 'tentative')
        section = item.get('section', SECTIONS[1])
        if (not isinstance(text, str) or not text.strip() or '\x00' in text
                or section not in SECTIONS or confidence not in ('confirmed', 'tentative')):
            raise Error('INVALID_ARGUMENT', 'Expected non-empty decision text, valid section and confidence')
        if replaces is not None:
            if (not isinstance(replaces, str) or not replaces.strip() or confidence != 'confirmed'
                    or normalized(replaces) == normalized(text)):
                raise Error('INVALID_ARGUMENT', '仅在已确认变更时传 replaces，填写与新口径不同的旧口径全文。')
        yield section, confidence, ' '.join(text.split()), replaces


def _version(stored):
    row = dict(stored)
    return {key: row.get(key) for key in ('updated_at', 'status', 'handed_off_at', 'card_json', 'decisions_json')}


def prepare_handoff(w, conn, projection, project, task, stamp, *, decisions=None, handoff_note=None,
                    status=None, confirm_handoff=False, publication=None, confirm_decisions=None,
                    values=None, stored=None):
    """Validate against one snapshot. Publication intents persist the result, never the command."""
    if type(confirm_handoff) is not bool or (handoff_note is not None and not isinstance(handoff_note, str)):
        raise Error('INVALID_ARGUMENT', 'Expected boolean confirm_handoff and text handoff_note')
    tid = task['task_id']
    if stored is None:
        stored = conn.execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone()
    before = _version(stored)
    raw = before['card_json']
    previous, pending = ledger_rows(raw)
    rows = {normalized(row[2]): row for row in previous}
    changes = list(entries(decisions, handoff_note))
    if publication and not changes and not confirm_handoff and confirm_decisions is None:
        return None
    replaced = {normalized(old) for _, _, _, old in changes if old}
    if replaced and any(normalized(text) in replaced for _, _, text, _ in changes):
        raise Error('INVALID_ARGUMENT', '请只提交新口径，把废止的旧正文写在 replaces 中。')
    if replaced:
        # Retries must not restore a superseded task list or reopen a completed task.
        def retry(change):
            _, _, text, old = change
            row = rows.get(normalized(text), [])
            return old and len(row) > 4 and any(key[1] == normalized(old) for key in row[4])

        # One old edge makes the whole request ambiguous, including any close or session binding.
        if any(retry(change) for change in changes):
            if publication and (len(changes) > 1 or confirm_handoff or confirm_decisions is not None):
                raise Error('CONFLICT', '发布含重复替换和其他变更，请仅提交本次的新变更。')
            return None

    if confirm_handoff:
        status = 'completed'
    elif status is None and (handoff_note is not None or (publication and changes)):
        status = 'handed_off'
    values = {'updated_at': stamp} if values is None else values
    if status is not None:
        values['status'] = status
    if status == 'handed_off':
        partial_only = confirm_decisions is not None and not changes and task['status'] == 'handed_off'
        values['handed_off_at'] = task['handed_off_at'] if partial_only else stamp
    elif task['status'] == 'handed_off':
        values['handed_off_at'] = task['handed_off_at'] if status is None else None
    if decisions is not None:
        texts = [item['text'] if isinstance(item, dict) else item for item in decisions]
        if publication:
            merged = {normalized(text): text for text in task['decisions']}
            for text in texts:
                merged.setdefault(normalized(text), text)
            texts = list(merged.values())
        values['decisions_json'] = json.dumps(texts, ensure_ascii=False)

    sources = []
    if changes or confirm_decisions is not None or status in ('completed', 'handed_off') or (
            status is not None and task['status'] == 'handed_off'):
        if pending:
            try:
                import_rows(w, project, tid, rows, task['updated_at'])
            except (OSError, Error) as exc:
                if confirm_decisions is not None or status == 'completed':
                    raise Error('CONFLICT', '无法完整读取旧决策卡及归档，请恢复后确认。') from exc
                projection.result['project_card_warning'] = {'code': 'PROJECT_CARD_UNAVAILABLE', 'message': str(exc)}
            else:
                pending = False
        targets = projection.replacement_targets(conn, project) if replaced or confirm_decisions is not None else {}
        if publication and replaced:
            sources = [[*key, item.section, item.confidence] for key, item in targets.items() if key[1] in replaced]
        _merge(conn, rows, projection, project, task, stamp, changes, status, confirm_decisions, targets)
        if publication and replaced:
            pub_id, note = publication
            for _, _, text, old in changes:
                if old and normalized(note) == normalized(old):
                    rows[normalized(text)][5].append(pub_id)
        if rows:
            records = list(rows.values())
            # An incomplete import cannot claim ownership of the old tagged lines.
            values['card_json'] = json.dumps({'pending_import': records} if pending else records, ensure_ascii=False)
    return {'before': before, 'values': values, 'sources': sources, 'partial': confirm_decisions is not None,
            'warning': projection.result.get('project_card_warning')}


def _check_sources(conn, projection, project, plan):
    sources = plan.get('sources')
    if sources is None:
        # Previously persisted intents contain the exact source keys only.
        def keys(raw):
            return {tuple(key) for row in ledger_rows(raw)[0] if len(row) > 4 for key in row[4]}
        sources = keys(plan['values'].get('card_json')) - keys(plan['before']['card_json'])
    if not sources:
        return
    old = {source[1] for source in sources}
    targets = projection.replacement_targets(conn, project)
    current = {key if 'sources' not in plan else (*key, item.section, item.confidence)
               for key, item in targets.items() if key[1] in old}
    if current != {tuple(source) for source in sources}:
        raise Error('CONFLICT', '旧口径的有效来源已变更，不能重放替换。')


def commit_handoff(conn, projection, project, tid, plan, *, replay=False):
    if not plan:
        return
    values = plan['values']
    if replay:
        stored = conn.execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone()
        if not set(values) <= set(_version(stored)) or _version(stored) != plan['before']:
            raise Error('CONFLICT', '任务已变更，不能重放旧交稿或确认。')
        _check_sources(conn, projection, project, plan)
    columns = task_columns(conn) if 'handed_off_at' in values or 'card_json' in values else set()
    for field in ('handed_off_at', 'card_json'):
        if field in values:
            _ensure_column(conn, columns, field)
    assignments = ', '.join(f'{field} = ?' for field in values)
    conn.execute(f'UPDATE tasks SET {assignments} WHERE task_id = ?', (*values.values(), tid))
    projection.updated_task = tid
    if plan.get('warning'):
        projection.result['project_card_warning'] = plan['warning']
    if plan['partial']:
        projection.confirmed_job = tid
    if 'card_json' in values:
        projection.expect_previous(tid, plan['before']['card_json'])
        projection.capture(conn, project, columns)


def apply_handoff(w, conn, projection, project, task, stamp, **kwargs):
    plan = prepare_handoff(w, conn, projection, project, task, stamp, **kwargs)
    commit_handoff(conn, projection, project, task['task_id'], plan)
    return plan is not None


def _replace(conn, project, row, replaces, targets, retired):
    old = normalized(replaces)
    if retired:
        raise Error('INVALID_ARGUMENT', '本任务的这条口径已废止，请在新任务中重新确认。')
    matches = [key for key in targets if key[1] == old]
    if not matches:
        raise Error('INVALID_ARGUMENT', '本项目没有这条有效口径，请从决策卡复制旧正文，不含状态和任务编号。')
    if any(targets[key].section == SECTIONS[0] for key in matches):
        row[0] = SECTIONS[0]
    if len(row) == 4:
        row.append([])
    if len(row) == 5:
        row.append(legacy_publication_ids(conn, project, {text: row[3] for _, text in row[4]}))
    row[4].extend(matches)
    pubs = conn.execute('SELECT pub_id, note FROM publications WHERE project_id=?', (project['project_id'],))
    row[5].extend(pub['pub_id'] for pub in pubs if normalized(pub['note'] or '') == old)
    for key in matches:
        del targets[key]


def _merge(conn, rows, projection, project, task, stamp, changes, status, confirm_decisions, targets):
    tid = task['task_id']
    retired = projection.retired.copy()
    for section, confidence, text, replaces in changes:
        row = rows.setdefault(normalized(text), [section, confidence, text, stamp])
        if replaces:
            _replace(conn, project, row, replaces, targets, (tid, normalized(text)) in retired)
            retired.update(tuple(key) for key in row[4])
        if confidence == 'confirmed':
            row[1] = 'confirmed'
        if section == SECTIONS[0]:
            row[0] = section
    if confirm_decisions is not None:
        if not isinstance(confirm_decisions, list) or status == 'completed':
            raise Error('INVALID_ARGUMENT', 'Confirm a list of decision texts separately from closing the task')
        for text in confirm_decisions:
            if (not isinstance(text, str) or normalized(text) not in rows
                    or (tid, normalized(text)) in retired):
                raise Error('INVALID_ARGUMENT', 'Unknown or retired decision for this task')
            rows[normalized(text)][1] = 'confirmed'
    for row in rows.values():
        if status == 'completed':
            row[1] = 'confirmed'
        elif status == 'in_progress' and task['status'] == 'handed_off':
            row[3] = stamp
