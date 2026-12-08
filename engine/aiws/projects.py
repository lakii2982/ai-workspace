"""Project metadata and lookup backed by the workspace database."""
from __future__ import annotations

import json
import unicodedata

from .core import Error, Workspace, name_key, normalize_project_name, now
from .platform_runtime import directory_label, is_path_alias

PROJECT_STATUSES = ('new', 'active', 'paused', 'completed', 'archived')


def validate_pagination(limit: int, offset: int = 0) -> None:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise Error('INVALID_ARGUMENT', 'Limit must be an integer from 1 to 100')
    if type(offset) is not int or offset < 0:
        raise Error('INVALID_ARGUMENT', 'Offset must be a non-negative integer')


def page(items: list, limit: int, offset: int, *, total: int | None = None) -> dict:
    if total is None:
        total = len(items)
        items = items[offset:offset + limit]
    next_offset = offset + limit if offset + limit < total else None
    return {'items': items, 'total': total, 'has_more': next_offset is not None,
            'next_offset': next_offset}


def require_text(value, field: str) -> str:
    if not isinstance(value, str):
        raise Error('INVALID_ARGUMENT', f'{field} must be text')
    return value


def _aliases(values) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip()
                                          for value in values):
        raise Error('INVALID_ARGUMENT', 'Aliases must be a list of non-empty strings')
    result, seen = [], set()
    for value in values:
        normalized = unicodedata.normalize('NFC', value.strip())
        key = name_key(normalized)
        if key not in seen:
            result.append(normalized)
            seen.add(key)
    return result


def _ensure_name_free(conn, name: str, *, exclude=None) -> None:
    key = name_key(name)
    for row in conn.execute('SELECT project_id, name_key, aliases_json FROM projects'):
        if row['project_id'] == exclude:
            continue
        aliases = json.loads(row['aliases_json'])
        if key == row['name_key'] or any(key == name_key(alias) for alias in aliases):
            raise Error('CONFLICT', 'Project name already exists as a name or alias')


def _ensure_aliases_free(conn, aliases: list[str], *, project_id=None, own_name: str) -> None:
    keys = {name_key(alias) for alias in aliases}
    if name_key(own_name) in keys:
        raise Error('CONFLICT', 'Project aliases must differ from the project name')
    for row in conn.execute('SELECT project_id, name_key, aliases_json FROM projects'):
        if row['project_id'] == project_id:
            continue
        other = {row['name_key'], *(name_key(alias) for alias in json.loads(row['aliases_json']))}
        if keys & other:
            raise Error('CONFLICT', 'Project alias already exists as a name or alias')


def _validate_status(status) -> None:
    if status not in PROJECT_STATUSES:
        raise Error('INVALID_ARGUMENT', 'Invalid project status')


def _project_name(name) -> str:
    normalized = normalize_project_name(name)
    if '\x00' in normalized:
        raise Error('INVALID_NAME', 'Project name contains a NUL character')
    return normalized


class Projects:
    def __init__(self, w: Workspace):
        self.w = w

    def create(self, name, aliases=None, goal='', owner='', status='active') -> dict:
        name = _project_name(name)
        key = name_key(name)
        aliases = [] if aliases is None else _aliases(aliases)
        _validate_status(status)
        require_text(goal, 'Goal')
        require_text(owner, 'Owner')
        db = self.w.db()
        target = None
        subdirs = []
        with self.w.lock('workspace'):
            try:
                with db.connect(write=True) as conn:
                    _ensure_name_free(conn, name)
                    _ensure_aliases_free(conn, aliases, own_name=name)
                    pid = db.next_id(conn, 'PRJ', 'next_project_num')
                    relative = f'项目/{pid}_{directory_label(name)}'
                    if is_path_alias(self.w.root / '项目'):
                        raise Error('OUT_OF_ROOT', 'Project directory cannot be a symbolic link or junction')
                    candidate = self.w.path(relative)
                    if candidate.exists() or is_path_alias(self.w.root / relative):
                        raise Error('CONFLICT', 'Project directory already exists')
                    candidate.mkdir(parents=True)
                    target = candidate
                    for label in ('资料', '工作', '成果', '记忆'):
                        folder = target / label
                        folder.mkdir()
                        subdirs.append(folder)
                    stamp = now()
                    conn.execute(
                        'INSERT INTO projects(project_id, name, name_key, path, aliases_json, goal, '
                        'owner, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (pid, name, key, relative, json.dumps(aliases, ensure_ascii=False),
                         goal, owner, status, stamp, stamp),
                    )
                    project = self._get(conn, pid)
            except BaseException:
                for folder in reversed(subdirs):
                    if folder.is_dir() and not any(folder.iterdir()):
                        folder.rmdir()
                if target is not None and target.is_dir() and not any(target.iterdir()):
                    target.rmdir()
                raise
        return project

    def _get(self, conn, project_id) -> dict:
        row = conn.execute('SELECT * FROM projects WHERE project_id = ?', (project_id,)).fetchone()
        if row is None:
            raise Error('NOT_FOUND', f'Unknown project: {project_id}')
        return self.w.db().row_to_project(row)

    def get(self, project_id) -> dict:
        with self.w.db().connect() as conn:
            return self._get(conn, project_id)

    def resolve(self, identifier: str) -> list[dict]:
        key = name_key(require_text(identifier, 'Project identifier'))
        db = self.w.db()
        with db.connect() as conn:
            projects = [db.row_to_project(row)
                        for row in conn.execute('SELECT * FROM projects ORDER BY project_id')]
        return [project for project in projects
                if key in (project['project_id'].casefold(), project['name_key'])
                or any(name_key(alias) == key for alias in project['aliases'])]

    def list(self, query='', status=None, limit=20, offset=0) -> dict:
        validate_pagination(limit, offset)
        query = require_text(query, 'Query')
        filters, args = [], []
        if status is not None:
            _validate_status(status)
            filters.append('status = ?')
            args.append(status)
        if query:
            filters.append("instr(AIWS_CASEFOLD(project_id || ' ' || name || ' ' || aliases_json || ' ' || goal), AIWS_CASEFOLD(?)) > 0")
            args.append(query)
        where = (' WHERE ' + ' AND '.join(filters)) if filters else ''
        db = self.w.db()
        with db.connect() as conn:
            conn.execute('BEGIN')
            total = conn.execute('SELECT COUNT(*) FROM projects' + where, args).fetchone()[0]
            rows = [] if offset >= total else conn.execute(
                'SELECT * FROM projects' + where + ' ORDER BY project_id LIMIT ? OFFSET ?',
                (*args, limit, offset),
            ).fetchall()
            items = [db.row_to_project(row) for row in rows]
        return page(items, limit, offset, total=total)

    def update(self, project_id, *, name=None, aliases=None, goal=None, status=None,
               status_note=None, owner=None) -> dict:
        with self.w.lock('workspace'), self.w.db().connect(write=True) as conn:
            current = self._get(conn, project_id)
            values = {'updated_at': now()}
            if name is not None:
                name = _project_name(name)
                key = name_key(name)
                _ensure_name_free(conn, name, exclude=project_id)
                values.update(name=name, name_key=key)
            if aliases is not None:
                aliases = _aliases(aliases)
                _ensure_aliases_free(conn, aliases, project_id=project_id,
                                     own_name=name if name is not None else current['name'])
                values['aliases_json'] = json.dumps(aliases, ensure_ascii=False)
            if status is not None:
                _validate_status(status)
                values['status'] = status
            for field, value in (('goal', goal), ('status_note', status_note), ('owner', owner)):
                if value is not None:
                    values[field] = require_text(value, field)
            assignments = ', '.join(f'{field} = ?' for field in values)
            conn.execute(f'UPDATE projects SET {assignments} WHERE project_id = ?',
                         (*values.values(), project_id))
            return self._get(conn, project_id)
