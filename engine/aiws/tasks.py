"""Task checkpoints, session bindings and workspace context."""
from __future__ import annotations

import json
from pathlib import Path

from .core import Error, Workspace, now
from .files import Files
from .platform_runtime import directory_label, is_path_alias
from .handoff import apply_handoff, handoff_transaction, mark_handoff
from .project_card import card_context, dormant_filter, normalized
from .projects import Projects, page, require_text, validate_pagination

VALID_STATUSES = ('new', 'in_progress', 'review', 'blocked', 'handed_off', 'completed', 'cancelled')
_CLOSED = ('completed', 'cancelled')


def task_directory_name(task_id: str, title: str) -> str:
    label = ''.join('_' if c in '/\\\n\r' else c for c in title.strip())[:60]
    return f'{task_id}_{directory_label(label)}'


def create_task_directories(files: Files, directories: dict, created: list[Path]) -> None:
    """Build the guarded task tree and track new folders for transaction rollback."""
    for key in ('work_dir', 'deliverables_dir'):
        path = files._guard_path(Path(directories[key]))
        if path.exists() or is_path_alias(path):
            raise Error('CONFLICT', 'Task directory already exists')
        path.mkdir(parents=True)
        created.append(path)
    for key in ('drafts_dir', 'process_dir'):
        path = files._guard_path(Path(directories[key]))
        path.mkdir()
        created.append(path)


def _title(value) -> str:
    text = require_text(value, 'Title').strip()
    if not text or '\x00' in text:
        raise Error('INVALID_ARGUMENT', 'Title must be non-empty and contain no NUL characters')
    return text


def _validate_status(status) -> None:
    if status not in VALID_STATUSES:
        raise Error('INVALID_ARGUMENT', 'Invalid task status')


def _strings(value, field: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(entry, str) for entry in value):
        raise Error('INVALID_ARGUMENT', f'{field} must be a list of strings')
    return value


def _metadata(value) -> dict:
    if not isinstance(value, dict):
        raise Error('INVALID_ARGUMENT', 'Metadata must be an object')
    return value


def _json(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise Error('INVALID_ARGUMENT', 'Task data must be JSON serializable') from exc


def _hide_retired(context, retired, publications):
    """Filter contextual copies only. The original task and publication remain auditable."""
    tasks = [context['task']] if 'task' in context else context['tasks']
    for task in tasks:
        task['decisions'] = [text for text in task['decisions']
                             if (task['task_id'], normalized(text)) not in retired]
    for pub in context['publications']:
        if pub['pub_id'] in publications:
            pub['note'] = '旧口径已废止，原备注可查发布记录。'


class Tasks:
    VALID_STATUSES = VALID_STATUSES

    def __init__(self, w: Workspace, *, actor: dict[str, str] | None = None):
        self.w = w
        self.actor = actor

    def create(self, project_id, title, goal='', status='in_progress', acceptance=None,
               next_steps=None, metadata=None, agent='agent', session_id=None, include_dormant=False) -> dict:
        from .migration import ensure_registration_columns

        actor = self.actor or {}
        title = _title(title)
        _validate_status(status)
        require_text(goal, 'Goal')
        require_text(agent, 'Agent')
        acceptance = _json([] if acceptance is None else _strings(acceptance, 'Acceptance'))
        steps = _json([] if next_steps is None else _strings(next_steps, 'Next steps'))
        metadata = _json({} if metadata is None else _metadata(metadata))
        db = self.w.db()
        files = Files(self.w)
        created = []
        with self.w.lock('workspace'):
            files.recover_locked()
            project = Projects(self.w).get(project_id)
            try:
                with db.connect(write=True) as conn:
                    ensure_registration_columns(conn)
                    tid = db.next_id(conn, 'JOB', 'next_task_num')
                    dir_name = task_directory_name(tid, title)
                    directories = files.task_directories(
                        project, {'directory_name': dir_name},
                    )
                    create_task_directories(files, directories, created)
                    stamp = now()
                    conn.execute(
                        'INSERT INTO tasks(task_id, project_id, title, goal, status, directory_name, '
                        'acceptance_json, next_steps_json, metadata_json, last_agent, created_at, '
                        'updated_at, registered_by_id, registered_by_name) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (tid, project_id, title, goal, status, dir_name, acceptance, steps,
                         metadata, agent, stamp, stamp, actor.get('id'), actor.get('name')),
                    )
                    if status == 'handed_off':
                        mark_handoff(conn, tid, stamp)
                    card, _, _, _ = card_context(self.w, conn, project, include_dormant=include_dormant)
                    if session_id is not None:
                        self._bind(conn, session_id, tid)
                    task = self._get(conn, tid)
                    snapshot = files._checkpoint(conn, project, task)
                    result = files.list_task_files(project, task, snapshot=snapshot)
            except BaseException:
                for folder in reversed(created):
                    if folder.is_dir() and not any(folder.iterdir()):
                        folder.rmdir()
                raise
        return {'task': task, 'project': project, 'directories': directories, 'files': result, **card}

    @staticmethod
    def _row(conn, task_id: str):
        row = conn.execute('SELECT * FROM tasks WHERE task_id = ?', (task_id,)).fetchone()
        if row is None:
            raise Error('NOT_FOUND', f'Unknown task: {task_id}')
        return row

    def _get(self, conn, task_id: str) -> dict:
        return self.w.db().row_to_task(self._row(conn, task_id))

    def _recover_before_read(self, conn):
        if conn.execute('SELECT 1 FROM publication_intents LIMIT 1').fetchone():
            Files(self.w)._recover_publications()

    def get(self, task_id: str, project_id: str | None = None) -> dict:
        with self.w.db().connect() as conn:
            self._recover_before_read(conn)
            task = self._get(conn, task_id)
            if project_id is not None and task['project_id'] != project_id:
                raise Error('INVALID_SCOPE', 'Task does not belong to the selected project')
            return task

    def list(self, project_id=None, query='', status='active', limit=20, offset=0) -> dict:
        validate_pagination(limit, offset)
        query = require_text(query, 'Query')
        args = []
        filters = []
        if project_id is not None:
            filters.append('project_id = ?')
            args.append(project_id)
        if status == 'active':
            filters.append('status NOT IN (?, ?)')
            args.extend(_CLOSED)
        elif status not in ('all', None, ''):
            _validate_status(status)
            filters.append('status = ?')
            args.append(status)
        if query:
            filters.append("instr(AIWS_CASEFOLD(task_id || ' ' || title || ' ' || goal), AIWS_CASEFOLD(?)) > 0")
            args.append(query)
        where = (' WHERE ' + ' AND '.join(filters)) if filters else ''
        db = self.w.db()
        with db.connect() as conn:
            self._recover_before_read(conn)
            conn.execute('BEGIN')
            extra = {}
            if status == 'active':
                dormant, cutoff = dormant_filter(conn)
                args.append(cutoff)
                extra['dormant_handed_off_count'] = conn.execute(
                    'SELECT COUNT(*) FROM tasks' + where + ' AND ' + dormant, args).fetchone()[0]
                where += ' AND NOT ' + dormant
            total = conn.execute('SELECT COUNT(*) FROM tasks' + where, args).fetchone()[0]
            rows = [] if offset >= total else conn.execute(
                'SELECT * FROM tasks' + where + ' ORDER BY updated_at DESC, task_id LIMIT ? OFFSET ?',
                (*args, limit, offset),
            ).fetchall()
            items = [db.row_to_task(row) for row in rows]
        return {**page(items, limit, offset, total=total), **extra}

    def update(self, task_id, *, project_id=None, title=None, goal=None, status=None, working_on=None,
               resume_note=None, primary_draft=None, completed=None, append_completed=None,
               next_steps=None, open_issues=None, decisions=None, acceptance=None,
               metadata=None, agent=None, session_id=None, handoff_note=None, confirm_handoff=False,
               confirm_decisions=None) -> dict:
        files = Files(self.w)
        with self.w.lock('workspace'), handoff_transaction(self.w, recover=files.recover_locked) as (conn, projection):
            stored = self._row(conn, task_id)
            task = self.w.db().row_to_task(stored)
            if project_id is not None and task['project_id'] != project_id:
                raise Error('INVALID_SCOPE', 'Task does not belong to the selected project')
            project = Projects(self.w)._get(conn, task['project_id'])
            values = {'updated_at': now()}
            if title is not None:
                values['title'] = _title(title)
            if status is not None:
                _validate_status(status)
                if confirm_handoff and status != 'completed':
                    raise Error('INVALID_ARGUMENT', 'confirm_handoff requires completed or omitted status')
            texts = {'goal': goal, 'working_on': working_on, 'resume_note': resume_note,
                     'primary_draft': primary_draft, 'last_agent': agent}
            for field, value in texts.items():
                if value is not None:
                    values[field] = require_text(value, field)
            lists = {'completed': completed, 'next_steps': next_steps, 'open_issues': open_issues,
                     'acceptance': acceptance}
            for field, value in lists.items():
                if value is not None:
                    values[field + '_json'] = _json(_strings(value, field))
            if append_completed is not None:
                done = task['completed'] if completed is None else completed
                added = _strings(append_completed, 'append_completed')
                values['completed_json'] = _json(list(dict.fromkeys([*done, *added])))
            if metadata is not None:
                values['metadata_json'] = _json({**task['metadata'], **_metadata(metadata)})
            changed = apply_handoff(
                self.w, conn, projection, project, task, values['updated_at'], status=status,
                decisions=decisions, handoff_note=handoff_note, confirm_handoff=confirm_handoff,
                confirm_decisions=confirm_decisions, values=values, stored=stored)
            snapshot = None
            if changed:
                if session_id is not None:
                    self._bind(conn, session_id, task_id)
                task = self._get(conn, task_id)
                snapshot = files._checkpoint(conn, project, task)
            else:
                projection.result['handoff_skipped'] = '重复替换请求已整次跳过，请单独提交新变更。'
            projection.result.update(task=task, directories=files.task_directories(project, task),
                                     files=files.list_task_files(project, task, snapshot=snapshot))
            return projection.result

    def _bind(self, conn, session_id: str, task_id: str) -> None:
        if not require_text(session_id, 'Session ID').strip():
            raise Error('INVALID_ARGUMENT', 'Session ID must be non-empty')
        conn.execute(
            'INSERT INTO sessions(session_id, task_id, updated_at) VALUES (?, ?, ?) '
            'ON CONFLICT(session_id) DO UPDATE SET task_id = excluded.task_id, '
            'updated_at = excluded.updated_at', (session_id, task_id, now()),
        )

    def bind_session(self, session_id: str, task_id: str) -> None:
        with self.w.lock('workspace'), self.w.db().connect(write=True) as conn:
            self._get(conn, task_id)
            self._bind(conn, session_id, task_id)

    def session_task_id(self, session_id: str) -> str | None:
        require_text(session_id, 'Session ID')
        with self.w.db().connect() as conn:
            row = conn.execute('SELECT task_id FROM sessions WHERE session_id = ?',
                               (session_id,)).fetchone()
        return row['task_id'] if row else None

    def _opened(self, task: dict, project: dict, session_id: str | None) -> dict:
        files = Files(self.w)
        pid, tid = project['project_id'], task['task_id']
        changed, snapshot = files.diff_with_snapshot(tid, pid)
        directories = files.task_directories(project, task)
        task_files = files.list_task_files(project, task, snapshot=snapshot)
        pubs = files.list_publications(pid, task_id=tid, limit=10)['items']
        if session_id is not None and self.session_task_id(session_id) != tid:
            self.bind_session(session_id, tid)
        return {'status': 'opened', 'workspace': str(self.w.root), 'project': project, 'task': task,
                'changed_since_checkpoint': changed, 'directories': directories, 'files': task_files,
                'publications': pubs}

    def workspace_context(self, project=None, task_id=None, session_id=None, query='', limit=20,
                          *, legacy_output=False, include_dormant=False) -> dict:
        from .memories import Memories

        result = self._resolve_context(project, task_id, session_id, query, limit)
        result['current_actor'] = self.actor
        pid = result.get('project', {}).get('project_id')
        memory = Memories(self.w)
        card_texts = set()
        if pid:
            with self.w.lock('workspace'), self.w.db().connect() as conn:
                card, card_texts, retired, publications = card_context(
                    self.w, conn, result['project'], include_dormant=include_dormant)
                result.update(card)
                if retired:
                    card_texts.update(text for _, text in retired)
                    _hide_retired(result, retired, publications)
                if 'dormant_handed_off_count' not in result:
                    dormant, cutoff = dormant_filter(conn)
                    result['dormant_handed_off_count'] = conn.execute(
                        'SELECT COUNT(*) FROM tasks WHERE project_id=? AND ' + dormant, (pid, cutoff)).fetchone()[0]
        if legacy_output:
            if pid:
                result['memory_index'] = memory.list_index(pid)
        else:
            result.update(memory.context(pid, card_texts=card_texts))
        if pid:
            result['templates'] = memory.match_templates(query.strip() or result.get('task', {}).get('title', ''))
        return result

    def _resolve_context(self, project, task_id, session_id, query, limit) -> dict:
        validate_pagination(limit)
        query = require_text(query, 'Query').strip()
        projects = Projects(self.w)
        workspace = {'workspace': str(self.w.root)}
        if task_id is not None:
            task = self.get(task_id)
            selected = projects.get(task['project_id'])
            if project is not None and not any(match['project_id'] == task['project_id']
                                               for match in projects.resolve(project)):
                raise Error('INVALID_SCOPE', 'Task does not belong to the selected project')
            return self._opened(task, selected, session_id)
        if project is not None:
            matches = projects.resolve(project)
            if len(matches) > 1:
                return {**workspace, 'status': 'candidates', 'reason': 'ambiguous_projects',
                        'projects': matches}
            if not matches:
                return {**workspace, 'status': 'candidates', 'reason': 'unknown_project',
                        'projects': projects.list(limit=limit)['items']}
            selected = matches[0]
            pid = selected['project_id']
            bound = self.session_task_id(session_id) if session_id is not None else None
            if bound is not None:
                task = self.get(bound)
                if task['project_id'] == pid:
                    return self._opened(task, selected, session_id)
            if query:
                matching = self.list(project_id=pid, query=query, limit=2)
                if matching['total'] == 1:
                    return self._opened(matching['items'][0], selected, session_id)
            active = self.list(project_id=pid, limit=limit)
            return {**workspace, 'status': 'project_overview', 'project': selected,
                    'tasks': active['items'], 'dormant_handed_off_count': active['dormant_handed_off_count'],
                    'publications': Files(self.w).list_publications(pid, limit=10)['items']}
        if session_id is not None and (bound := self.session_task_id(session_id)) is not None:
            task = self.get(bound)
            return self._opened(task, projects.get(task['project_id']), session_id)
        active = self.list(query=query, limit=limit) if query else {}
        return {**workspace, 'status': 'candidates', 'reason': 'select_project_or_task',
                'projects': projects.list(limit=limit)['items'], 'tasks': active.get('items', []),
                'dormant_handed_off_count': active.get('dormant_handed_off_count', 0)}
