"""Decoupled, optional Feishu Bitable sync for the local v2 workspace.

Local SQLite (``aiws.sqlite``) is always the sole authority.  Feishu Bitable is
an optional sync target that a human can read and edit directly: the only fields
written to it are human-readable, and the sync never rejects a record with a
``REMOTE_DRIFT`` error or loops through hidden retry layers.

The transport is a thin wrapper over ``lark-cli`` run as the current user
(``--as user``); no secret is stored in the workspace.  Tests inject a fake
``runner`` callable so no real ``lark-cli`` binary is needed.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path

from .core import Error, _JID, _PID, load_json, name_key, normalize_project_name, now, put_json
from .files import Files
from .platform_runtime import directory_label, is_path_alias, read_utf8
from .handoff import apply_handoff, handoff_transaction, mark_handoff
from .tasks import _title, create_task_directories, task_directory_name

# Human-readable Feishu columns only. No 执行数据 / 数据指纹, no hidden state.
PROJECT_COLUMNS = ['项目ID', '项目名称', '别名', '目标与边界', '状态', '状态说明', '项目目录', '负责人']
TASK_COLUMNS = ['任务ID', '所属项目ID', '标题', '目标', '状态', '进度摘要', '下一动作', '等待原因', '更新时间', '执行者']
COLUMN_TYPES = {'状态': 'select', '所属项目ID': 'link', '更新时间': 'datetime'}

PROJECT_STATUS = {'new': '待启动', 'active': '进行中', 'paused': '暂停',
                  'completed': '已完成', 'archived': '已归档'}
TASK_STATUS = {'new': '待处理', 'in_progress': '进行中', 'blocked': '等待',
               'review': '待验收', 'handed_off': '已交稿', 'completed': '已完成', 'cancelled': '已取消'}
PROJECT_STATUS_REVERSE = {label: code for code, label in PROJECT_STATUS.items()}
TASK_STATUS_REVERSE = {label: code for code, label in TASK_STATUS.items()}

HANDOFF_WARNING = '未确认飞书状态有“已交稿”选项，保留本地交稿，跳过该行推送。'
CONFIG_PATH = '.workspace/feishu.json'
SCHEMA_VERSION = 2


def _lark_command():
    """Follow PATH without letting cmd.exe reinterpret the JSON arguments."""
    if os.name != 'nt':
        return ['lark-cli']
    found = shutil.which('lark-cli') or shutil.which('lark-cli.cmd')
    if found and found.lower().endswith('.exe'):
        return [found]
    if found and found.lower().endswith('.cmd'):
        shim = Path(found)
        prefix = shim.parent
        packages = prefix.parent if prefix.name == '.bin' else prefix / 'node_modules'
        binary = packages / '@larksuite' / 'cli' / 'bin' / 'lark-cli.exe'
        if binary.is_file():
            return [str(binary)]
        # npm cmd-shim quotes the actual entry point relative to the shim.
        # Follow that entry if the package layout differs from the native build.
        with contextlib.suppress(OSError):
            script = shim.read_text(encoding='utf-8-sig', errors='replace')
            match = re.search(r'"(?:%dp0%|%~dp0)[\\/]*([^"]+\.(?:[cm]?js|exe))"\s+%\*', script, re.I)
            if match:
                entry = prefix / match[1].replace('\\', '/')
                if entry.is_file():
                    if entry.suffix.lower() == '.exe':
                        return [str(entry)]
                    node = shutil.which('node.exe')
                    if node:
                        return [node, str(entry)]
    return [shutil.which('lark-cli.exe') or 'lark-cli.exe']


def lark_executable():
    return _lark_command()[0]


def _default_runner(argv, cwd, timeout):
    return subprocess.run(argv, cwd=cwd, capture_output=True, encoding='utf-8', errors='replace', timeout=timeout)


class _TimedOut(Exception):
    """Internal signal: the unified deadline elapsed before a transport call."""


class _RemoteError(Exception):
    """Internal signal: a single transport call failed without timing out."""

    def __init__(self, message):
        self.message = message
        super().__init__(message)


class _SchemaError(_RemoteError):
    """A table cannot be synced safely. Don't retry for every row."""


def _text(value):
    """Normalize any Feishu cell value to a plain string."""
    if value is None:
        return ''
    if isinstance(value, dict):
        return _text(value.get('text') or value.get('label'))
    if isinstance(value, list):
        separator = '' if all(isinstance(item, dict) for item in value) else '\n'
        return separator.join(_text(item) for item in value)
    return str(value)


def _first_label(value):
    """Read the label from a Feishu single-select cell (``[label]`` or ``label``)."""
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                text = item.get('text') or item.get('label')
                if text:
                    return str(text)
            elif item:
                return str(item)
        return ''
    if isinstance(value, dict):
        return str(value.get('text') or value.get('label') or '')
    return str(value) if value is not None else ''


def _link_ids(value):
    """Read record ids from a Feishu link cell (list of dicts, list of strings, or a string)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    items = value if isinstance(value, list) else [value]
    ids = []
    for item in items:
        if isinstance(item, dict):
            rid = item.get('id')
            if rid:
                ids.append(str(rid))
        elif item is not None:
            ids.append(str(item))
    return ids


def _from_epoch(num):
    if num > 1e12:  # milliseconds
        num = num / 1000.0
    return dt.datetime.fromtimestamp(num, dt.timezone.utc).isoformat(timespec='milliseconds')


def _normalize_time(value):
    """Canonicalize a timestamp to ISO-8601 UTC with millisecond precision."""
    if value in (None, ''):
        return ''
    if isinstance(value, bool):
        return ''
    if isinstance(value, (int, float)):
        try:
            return _from_epoch(value)
        except (OverflowError, OSError, ValueError):
            return ''
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return ''
        if raw.replace('.', '', 1).isdigit():
            try:
                return _from_epoch(float(raw))
            except (OverflowError, OSError, ValueError):
                pass
        try:
            parsed = dt.datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            return ''
        return _normalize_time(parsed)
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        try:
            return value.astimezone(dt.timezone.utc).isoformat(timespec='milliseconds')
        except (ValueError, OverflowError):
            return ''
    return ''


def _id_number(identity):
    match = re.search(r'(\d+)\s*$', identity or '')
    return int(match.group(1)) if match else None


class FeishuSync:
    """Optional Feishu Bitable sync adapter with local SQLite as authority."""

    def __init__(self, w, *, runner=None):
        self.w = w
        self.runner = runner or _default_runner
        self.config = {}
        self._columns = {}
        self._handoff_supported = False

    # -- configuration ----------------------------------------------------
    def is_configured(self) -> bool:
        path = self.w.path(CONFIG_PATH)
        if not path.exists():
            return False
        try:
            config = load_json(path)
        except Error:
            return False
        return bool(config.get('base_token') and config.get('projects_table') and config.get('jobs_table'))

    def auto_push_enabled(self) -> bool:
        if not (self.w.root / CONFIG_PATH).is_file() or not self.is_configured():
            return False
        try:
            config = load_json(self.w.path(CONFIG_PATH))
        except Error:
            return False
        return bool(config.get('auto_push'))

    def configure(self, base_token, projects_table, jobs_table, *, auto_push=False) -> dict:
        for label, value in (('base_token', base_token),
                             ('projects_table', projects_table),
                             ('jobs_table', jobs_table)):
            if not isinstance(value, str) or not value.strip():
                raise Error('INVALID_ARGUMENT', f'{label} must be non-empty text')
        config = {
            'schema_version': SCHEMA_VERSION,
            'base_token': base_token.strip(),
            'projects_table': projects_table.strip(),
            'jobs_table': jobs_table.strip(),
            'auto_push': bool(auto_push),
        }
        put_json(self.w.path(CONFIG_PATH), config)
        return config

    def _config_dict(self) -> dict:
        path = self.w.path(CONFIG_PATH)
        if not path.exists():
            return {}
        try:
            return load_json(path)
        except Error:
            return {}

    def _require_config(self) -> dict:
        self._columns.clear()
        if not self.is_configured():
            raise Error('NOT_FOUND', 'Feishu is not configured')
        return load_json(self.w.path(CONFIG_PATH))

    def status(self) -> dict:
        config = self._config_dict()
        projects = self._fetch_projects() if self.w.db_path.is_file() else []
        tasks = self._fetch_tasks() if self.w.db_path.is_file() else []
        project_by_id = {p['project_id']: p for p in projects}
        projects_pending = 0
        for project in projects:
            # Offline status accepts either projection used by the last sync.
            if not self._matches_project_baseline(project, self._project_fields(project, include_owner=False)):
                projects_pending += 1
        tasks_pending = 0
        for task in tasks:
            project = project_by_id.get(task['project_id'])
            proj_feishu_id = project['feishu_record_id'] if project else None
            if self._fields_hash(self._task_fields(task, proj_feishu_id)) != task['feishu_synced_hash']:
                tasks_pending += 1
        return {
            'configured': self.is_configured(),
            'auto_push': self.auto_push_enabled(),
            'lark_cli_available': shutil.which(lark_executable()) is not None,
            'base_token': config.get('base_token', ''),
            'projects_table': config.get('projects_table', ''),
            'jobs_table': config.get('jobs_table', ''),
            'projects_total': len(projects),
            'projects_pending_push': projects_pending,
            'tasks_total': len(tasks),
            'tasks_pending_push': tasks_pending,
        }

    # -- deterministic fields --------------------------------------------
    def _project_fields(self, project, *, include_owner=True):
        status = project.get('status', 'active')
        return {
            '项目ID': project['project_id'],
            '项目名称': project['name'],
            '别名': '\n'.join(project.get('aliases', [])),
            '目标与边界': project.get('goal', ''),
            '状态': [PROJECT_STATUS.get(status, status)],
            '状态说明': project.get('status_note', ''),
            '项目目录': project.get('path', ''),
            **({'负责人': project.get('owner', '')} if include_owner else {}),
        }

    def _matches_project_baseline(self, project, fields):
        baseline = project['feishu_synced_hash']
        if self._fields_hash(fields) == baseline:
            return True
        # A former text column may have been removed or converted to a user
        # field. Keep the old baseline valid until the next successful sync.
        return '负责人' not in fields and self._fields_hash({**fields, '负责人': project['owner']}) == baseline

    def _task_fields(self, task, proj_feishu_id=None):
        status = task.get('status', 'in_progress')
        return {
            '任务ID': task['task_id'],
            '所属项目ID': [{'id': proj_feishu_id}] if proj_feishu_id else [],
            '标题': task['title'],
            '目标': task.get('goal', ''),
            '状态': [TASK_STATUS.get(status, status)],
            '进度摘要': '\n'.join(task.get('completed', [])),
            '下一动作': '\n'.join(task.get('next_steps', [])),
            '等待原因': '\n'.join(task.get('open_issues', [])),
            '更新时间': _normalize_time(task.get('updated_at', '')),
            '执行者': task.get('last_agent', ''),
        }

    @staticmethod
    def _fields_hash(fields):
        payload = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        return hashlib.sha256(payload).hexdigest()

    def _remote_project_fields(self, row):
        label = _first_label(row.get('状态'))
        include_owner = '负责人' in self._columns.get('projects', PROJECT_COLUMNS)
        return {
            '项目ID': _text(row.get('项目ID')),
            '项目名称': _text(row.get('项目名称')),
            '别名': _text(row.get('别名')),
            '目标与边界': _text(row.get('目标与边界')),
            '状态': [label],
            '状态说明': _text(row.get('状态说明')),
            '项目目录': _text(row.get('项目目录')),
            **({'负责人': _text(row.get('负责人'))} if include_owner else {}),
        }

    def _remote_task_fields(self, row):
        label = _first_label(row.get('状态'))
        return {
            '任务ID': _text(row.get('任务ID')),
            '所属项目ID': [{'id': rid} for rid in _link_ids(row.get('所属项目ID'))],
            '标题': _text(row.get('标题')),
            '目标': _text(row.get('目标')),
            '状态': [label],
            '进度摘要': _text(row.get('进度摘要')),
            '下一动作': _text(row.get('下一动作')),
            '等待原因': _text(row.get('等待原因')),
            '更新时间': _normalize_time(row.get('更新时间')),
            '执行者': _text(row.get('执行者')),
        }

    # -- local SQLite access ---------------------------------------------
    def _fetch_projects(self):
        with self.w.db().connect() as conn:
            rows = conn.execute('SELECT * FROM projects ORDER BY project_id').fetchall()
            return [self.w.db().row_to_project(row) for row in rows]

    def _fetch_tasks(self):
        with self.w.db().connect() as conn:
            rows = conn.execute('SELECT * FROM tasks ORDER BY task_id').fetchall()
            return [self.w.db().row_to_task(row) for row in rows]

    def _get_project(self, project_id):
        with self.w.db().connect() as conn:
            row = conn.execute('SELECT * FROM projects WHERE project_id=?', (project_id,)).fetchone()
            return self.w.db().row_to_project(row) if row else None

    def _get_task(self, task_id):
        with self.w.db().connect() as conn:
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            return self.w.db().row_to_task(row) if row else None

    def _set_sync(self, entity, identity, record_id, synced_hash, synced_at):
        table = 'projects' if entity == 'projects' else 'tasks'
        column = 'project_id' if entity == 'projects' else 'task_id'
        with self.w.db().connect(write=True) as conn:
            conn.execute(
                f'UPDATE {table} SET feishu_record_id=?, feishu_synced_hash=?, feishu_synced_at=? WHERE {column}=?',
                (record_id, synced_hash, synced_at, identity),
            )

    def _advance_counter(self, conn, meta_key, identity):
        num = _id_number(identity)
        if num is None:
            return
        row = conn.execute('SELECT value FROM meta WHERE key=?', (meta_key,)).fetchone()
        current = int(row['value']) if row else 1
        if num >= current:
            conn.execute('INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)', (meta_key, str(num + 1)))

    # -- transport --------------------------------------------------------
    def _table_for(self, entity):
        return self.config['projects_table'] if entity == 'projects' else self.config['jobs_table']

    @staticmethod
    def _remaining(deadline):
        return deadline - time.monotonic()

    @staticmethod
    def _check_deadline(deadline):
        if time.monotonic() >= deadline:
            raise _TimedOut()

    def _argv(self, action, table, args):
        return [*_lark_command(), 'base', action, '--base-token', self.config['base_token'],
                '--table-id', table, '--as', 'user'] + args

    def _command(self, action, table, args, deadline):
        remaining = self._remaining(deadline)
        if remaining <= 0:
            raise _TimedOut()
        # The transport timeout must never exceed the remaining budget, so a
        # slow call cannot overrun the unified deadline.
        timeout = min(30.0, remaining)
        argv = self._argv(action, table, args)
        try:
            result = self.runner(argv, cwd=self.w.root, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise _TimedOut() from None
        except OSError as exc:
            raise _RemoteError(f'lark-cli could not run: {exc}') from exc
        if getattr(result, 'returncode', 0) != 0:
            message = (getattr(result, 'stderr', '') or getattr(result, 'stdout', '') or 'lark-cli failed').strip()
            raise _RemoteError(message or 'lark-cli failed')
        raw = (getattr(result, 'stdout', '') or getattr(result, 'stderr', '') or '').strip()
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError:
            raise _RemoteError(f'Invalid lark-cli response: {raw[:200]}') from None
        if value.get('ok') is False:
            message = (value.get('error') or {}).get('message', 'Remote operation failed')
            raise _RemoteError(str(message))
        return value

    @contextlib.contextmanager
    def _rows_file(self):
        folder = self.w.path('.workspace/feishu-cache')
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as directory:
            yield Path(directory) / 'rows.ndjson'

    @staticmethod
    def _read_ndjson_rows(dest):
        """Parse and validate a ``--format ndjson`` output file.

        A missing file means the transport returned success without producing the
        expected payload, which must never be treated as an empty (successful)
        listing; a malformed or truncated line must never be silently dropped.
        """
        if not dest.is_file():
            raise _RemoteError('lark-cli returned success but wrote no NDJSON output')
        rows = []
        for lineno, line in enumerate(read_utf8(dest).splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                raise _RemoteError(f'Invalid or truncated NDJSON at line {lineno}: {line[:120]}') from None
            if not isinstance(record, dict):
                raise _RemoteError(f'Invalid NDJSON record at line {lineno}: expected an object')
            rows.append(record)
        return rows

    def _record_page(self, result, dest, offset, row_count):
        """Merge the listing manifest, verify completeness, and derive the cursor.

        ``lark-cli`` may report pagination only in a sibling manifest file next to
        the NDJSON output, so ``has_more`` / ``next_offset`` / ``records_count``
        are read from both the stdout body and that manifest (as migration does).
        An incomplete or truncated page must never be silently accepted.
        """
        body = result.get('data', result) if isinstance(result, dict) else {}
        if not isinstance(body, dict):
            body = {}
        for manifest in (dest.with_suffix('.manifest.json'),
                         dest.with_suffix('.ndjson.manifest.json')):
            if manifest.is_file():
                try:
                    manifest_data = load_json(manifest)
                except Error:
                    raise _RemoteError('Invalid lark-cli manifest') from None
                if isinstance(manifest_data, dict):
                    body = {**body, **manifest_data}
                break
        records_count = body.get('records_count')
        if records_count is not None and records_count != row_count:
            raise _RemoteError('Feishu record output is incomplete')
        has_more = bool(body.get('has_more', result.get('has_more', False)))
        truncated = bool(body.get('truncated', result.get('truncated', False)))
        if truncated and not has_more:
            raise _RemoteError('Feishu record page was truncated')
        if not has_more:
            return None
        next_offset = body.get('next_offset', result.get('next_offset'))
        if type(next_offset) is int and next_offset > offset:
            return next_offset
        if row_count > 0:
            return offset + row_count
        raise _RemoteError('Feishu pagination failed to advance')

    def _columns_for(self, entity, deadline):
        """Validate once per table and phase. The CLI silently drops unknown read columns."""
        if entity in self._columns:
            return self._columns[entity]
        table = self._table_for(entity)
        context = f'{entity} ({table})'
        try:
            result = self._command('+field-list', table, [], deadline)
        except _RemoteError as exc:
            raise _SchemaError(f'{context} +field-list: {exc.message}') from exc
        data = result.get('data')
        fields = data.get('fields') if isinstance(data, dict) else None
        if not isinstance(fields, list) or not fields or data.get('total', len(fields)) != len(fields):
            raise _SchemaError(f'{context}: invalid or incomplete +field-list response')
        by_name = {f['name']: f for f in fields if isinstance(f, dict) and isinstance(f.get('name'), str)}
        if len(by_name) != len(fields):
            raise _SchemaError(f'{context}: invalid or ambiguous field names')
        columns = []
        problems = []
        for name in PROJECT_COLUMNS if entity == 'projects' else TASK_COLUMNS:
            field = by_name.get(name, {})
            kind = field.get('type')
            # Local owner is free text. Never infer a user ID, clear a people
            # field, or match a renamed column by prefix.
            if name == '负责人' and kind != 'text':
                continue
            expected = COLUMN_TYPES.get(name, 'text')
            if kind != expected:
                problems.append(f'{name} expected {expected}, got {kind or "missing"}')
            columns.append(name)
        if entity == 'tasks':
            status = by_name.get('状态', {})
            prop = status.get('property')
            options = status.get('options', prop.get('options') if isinstance(prop, dict) else None)
            self._handoff_supported = isinstance(options, list) and any(
                (opt.get('name') if isinstance(opt, dict) else opt) == TASK_STATUS['handed_off']
                for opt in options)
            target = by_name.get('所属项目ID', {}).get('link_table')
            projects = self._table_for('projects')
            if target and projects.startswith('tbl') and target != projects:
                problems.append(f'所属项目ID links to {target}, expected {projects}')
        if problems:
            raise _SchemaError(f'{context}: ' + ', '.join(problems))
        self._columns[entity] = columns
        return columns

    def _record_list(self, entity, offset, limit, deadline):
        table = self._table_for(entity)
        fields = self._columns_for(entity, deadline)
        with self._rows_file() as dest:
            args = ['--limit', str(limit), '--offset', str(offset), '--format', 'ndjson',
                    '--output', dest.relative_to(self.w.root).as_posix()]
            for field in fields:
                args += ['--field-id', field]
            result = self._command('+record-list', table, args, deadline)
            rows = self._read_ndjson_rows(dest)
            next_offset = self._record_page(result, dest, offset, len(rows))
        return rows, next_offset

    def _find_remote_record_id(self, entity, key, value, deadline):
        table = self._table_for(entity)
        with self._rows_file() as dest:
            args = ['--limit', '2', '--offset', '0', '--format', 'ndjson',
                    '--output', dest.relative_to(self.w.root).as_posix(),
                    '--field-id', key,
                    '--filter-json', json.dumps({'logic': 'and', 'conditions': [[key, '==', value]]},
                                                ensure_ascii=False)]
            self._command('+record-list', table, args, deadline)
            rows = self._read_ndjson_rows(dest)
        if not rows:
            return None
        return rows[0].get('record_id')

    @staticmethod
    def _result_record_id(result):
        data = result.get('data') or {}
        record = data.get('record') or {}
        ids = record.get('record_id_list') or data.get('record_id_list') or []
        if ids:
            return str(ids[0])
        rid = data.get('record_id') or result.get('record_id')
        return str(rid) if rid else None

    # -- push -------------------------------------------------------------
    def _push_one(self, entity, item, deadline, proj_feishu_id=None, skip=None):
        if entity == 'projects':
            identity = item['project_id']
            key = '项目ID'
        else:
            identity = item['task_id']
            key = '任务ID'
        if skip and (entity, identity) in skip:
            return 'skipped'
        self._check_deadline(deadline)
        columns = self._columns_for(entity, deadline)
        if entity == 'projects':
            fields = self._project_fields(item, include_owner='负责人' in columns)
            unchanged = self._matches_project_baseline(item, fields)
        else:
            if not proj_feishu_id:
                raise _RemoteError(f"Parent project {item['project_id']} has no Feishu record ID")
            fields = self._task_fields(item, proj_feishu_id)
            unchanged = self._fields_hash(fields) == item['feishu_synced_hash']
        record_id = item['feishu_record_id']
        if unchanged and record_id:
            return 'skipped'
        if entity == 'tasks' and item['status'] == 'handed_off' and not self._handoff_supported:
            # A fallback label could demote the local task on a later pull.
            return 'handoff_unavailable'
        if not record_id:
            record_id = self._find_remote_record_id(entity, key, identity, deadline)
        args = ['--json', json.dumps(fields, ensure_ascii=False)]
        if record_id:
            args += ['--record-id', str(record_id)]
        result = self._command('+record-upsert', self._table_for(entity), args, deadline)
        new_record_id = record_id or self._result_record_id(result)
        if not new_record_id:
            raise _RemoteError(f'{entity} {identity}: +record-upsert returned no record ID')
        self._check_deadline(deadline)
        self._set_sync(entity, identity, new_record_id, self._fields_hash(fields), now())
        return 'pushed'

    def push(self, *, timeout=60.0, skip=None, skip_projects=False, skip_tasks=False):
        self.config = self._require_config()
        deadline = time.monotonic() + timeout
        projects = self._fetch_projects()
        tasks = self._fetch_tasks()
        report = {'pushed_projects': 0, 'pushed_tasks': 0, 'skipped': 0,
                  'errors': [], 'timed_out': False}

        if not skip_projects:
            for project in projects:
                try:
                    outcome = self._push_one('projects', project, deadline, skip=skip)
                    if outcome == 'pushed':
                        report['pushed_projects'] += 1
                    else:
                        report['skipped'] += 1
                except _TimedOut:
                    report['timed_out'] = True
                    break
                except (_RemoteError, Error) as exc:
                    report['errors'].append(f"project {project['project_id']}: {getattr(exc, 'message', str(exc))}")
                    if isinstance(exc, _SchemaError):
                        break

        projects = self._fetch_projects()
        project_by_id = {p['project_id']: p for p in projects}
        if not skip_tasks:
            for task in tasks:
                if report['timed_out']:
                    break
                try:
                    project = project_by_id.get(task['project_id'])
                    proj_feishu_id = project['feishu_record_id'] if project else None
                    outcome = self._push_one('tasks', task, deadline, proj_feishu_id=proj_feishu_id, skip=skip)
                    if outcome == 'pushed':
                        report['pushed_tasks'] += 1
                    elif outcome == 'handoff_unavailable':
                        report['skipped'] += 1
                        report.setdefault('warnings', []).append(f"{task['task_id']} {HANDOFF_WARNING}")
                    else:
                        report['skipped'] += 1
                except _TimedOut:
                    report['timed_out'] = True
                    break
                except (_RemoteError, Error) as exc:
                    report['errors'].append(f"task {task['task_id']}: {getattr(exc, 'message', str(exc))}")
                    if isinstance(exc, _SchemaError):
                        break
        return report

    # -- pull -------------------------------------------------------------
    def _apply_remote_project(self, row, conflicts, deadline):
        self._check_deadline(deadline)
        remote_fields = self._remote_project_fields(row)
        remote_hash = self._fields_hash(remote_fields)
        pid = remote_fields['项目ID']
        record_id = row.get('record_id')
        if not _PID.fullmatch(pid):
            raise Error('INVALID_DATA', 'Invalid remote project ID')
        if remote_fields['状态'][0] not in PROJECT_STATUS_REVERSE:
            raise Error('INVALID_DATA', f'Project {pid}: unknown status {remote_fields["状态"][0]!r}')
        local = self._get_project(pid)
        if local is None:
            return 'created' if self._create_project_from_remote(remote_fields, record_id, remote_hash, deadline) else 'skip'
        local_fields = self._project_fields(local, include_owner='负责人' in remote_fields)
        local_hash = self._fields_hash(local_fields)
        if remote_hash == local_hash:
            if not local['feishu_record_id'] or local['feishu_synced_hash'] != remote_hash:
                self._set_sync('projects', pid, record_id or local['feishu_record_id'], remote_hash, now())
            return 'in_sync'
        if self._matches_project_baseline(local, local_fields):
            status = self._update_project_from_remote(pid, remote_fields, record_id, remote_hash, conflicts, deadline)
            return 'conflict' if status == 'conflict' else 'updated'
        if self._matches_project_baseline(local, remote_fields):
            return 'local_only'
        conflicts.append({'entity': 'project', 'id': pid, 'local': local_fields, 'remote': remote_fields})
        return 'conflict'

    def _apply_remote_task(self, row, record_map, conflicts, deadline):
        self._check_deadline(deadline)
        remote_fields = self._remote_task_fields(row)
        tid = remote_fields['任务ID']
        record_id = row.get('record_id')
        if not _JID.fullmatch(tid):
            raise Error('INVALID_DATA', 'Invalid remote task ID')
        if remote_fields['状态'][0] not in TASK_STATUS_REVERSE:
            raise Error('INVALID_DATA', f'Task {tid}: unknown status {remote_fields["状态"][0]!r}')
        remote_fields['标题'] = _title(remote_fields['标题'].strip() or tid)
        remote_fields['执行者'] = remote_fields['执行者'] or 'agent'
        project_id = self._resolve_task_project(_link_ids(row.get('所属项目ID')), record_map)
        local = self._get_task(tid)
        if not remote_fields['更新时间']:
            remote_fields['更新时间'] = _normalize_time(local['updated_at'] if local else '') or _normalize_time(now())
        remote_hash = self._fields_hash(remote_fields)
        if local is None:
            if project_id is None:
                return 'skip'
            return 'created' if self._create_task_from_remote(remote_fields, project_id, record_id, remote_hash, deadline) else 'skip'
        if project_id is not None and project_id != local['project_id']:
            raise Error('CONFLICT', f'task {tid}: remote project reassignment rejected '
                                    f'(local {local["project_id"]} != remote {project_id})')
        project = self._get_project(local['project_id'])
        proj_feishu_id = project['feishu_record_id'] if project else None
        local_fields = self._task_fields(local, proj_feishu_id)
        local_hash = self._fields_hash(local_fields)
        if remote_hash == local_hash:
            if not local['feishu_record_id'] or local['feishu_synced_hash'] != remote_hash:
                self._set_sync('tasks', tid, record_id or local['feishu_record_id'], remote_hash, now())
            return 'in_sync'
        if local_hash == local['feishu_synced_hash']:
            status = self._update_task_from_remote(tid, remote_fields, local['project_id'],
                                                   record_id, remote_hash, conflicts, deadline)
            return 'conflict' if status == 'conflict' else 'updated'
        if remote_hash == local['feishu_synced_hash']:
            return 'local_only'
        conflicts.append({'entity': 'task', 'id': tid, 'local': local_fields, 'remote': remote_fields})
        return 'conflict'

    def _resolve_task_project(self, link_ids, record_map):
        for rid in link_ids:
            if rid in record_map:
                return record_map[rid]
            if self._get_project(rid) is not None:
                return rid
        return None

    def _project_name_and_key(self, pid, raw_name):
        name = (raw_name or '').strip()
        if not name:
            name = pid
        normalized = normalize_project_name(name)
        return normalized, name_key(normalized)

    @staticmethod
    def _project_aliases(raw_aliases):
        aliases = []
        for alias in (raw_aliases or '').split('\n'):
            alias = unicodedata.normalize('NFC', alias.strip())
            if not alias:
                continue
            aliases.append(alias)
        return list(dict.fromkeys(aliases))

    @staticmethod
    def _check_project_values_available(conn, pid, name, key, aliases):
        """Enforce local name/alias uniqueness for a remote create or update.

        Mirrors ``Projects.create``/``update``: a name may not collide with
        another project's name or alias, and each alias must differ from the
        project's own name and from every other project's name or alias.
        """
        for row in conn.execute('SELECT project_id, name_key, aliases_json FROM projects'):
            if row['project_id'] == pid:
                continue
            other_aliases = json.loads(row['aliases_json'])
            if key == row['name_key'] or any(key == name_key(alias) for alias in other_aliases):
                raise Error('CONFLICT', 'Project name already exists as a name or alias')
        alias_keys = {name_key(alias) for alias in aliases}
        if key in alias_keys:
            raise Error('CONFLICT', 'Project aliases must differ from the project name')
        for row in conn.execute('SELECT project_id, name_key, aliases_json FROM projects'):
            if row['project_id'] == pid:
                continue
            other = {row['name_key'], *(name_key(alias) for alias in json.loads(row['aliases_json']))}
            if alias_keys & other:
                raise Error('CONFLICT', 'Project alias already exists as a name or alias')

    def _project_remote_values(self, pid, fields):
        name, key = self._project_name_and_key(pid, fields['项目名称'])
        aliases = self._project_aliases(fields['别名'])
        goal = fields['目标与边界']
        status = PROJECT_STATUS_REVERSE[fields['状态'][0]]
        status_note = fields['状态说明']
        owner = fields.get('负责人', '')
        return name, key, aliases, goal, status, status_note, owner

    def _create_project_from_remote(self, fields, record_id, remote_hash, deadline):
        self._check_deadline(deadline)
        pid = fields['项目ID']
        name, key, aliases, goal, status, status_note, owner = self._project_remote_values(pid, fields)
        rel_path = f'项目/{pid}_{directory_label(name)}'
        base = Files(self.w)._guard_path(Path(rel_path))
        if is_path_alias(base) or is_path_alias(self.w.root / '项目'):
            raise Error('OUT_OF_ROOT', 'Project directory cannot be a symbolic link or junction')
        if base.exists():
            raise Error('CONFLICT', f'Project directory already exists: {rel_path}')
        ts = now()
        created = []
        try:
            with self.w.db().connect(write=True) as conn:
                self._check_deadline(deadline)
                if conn.execute('SELECT 1 FROM projects WHERE project_id = ?', (pid,)).fetchone():
                    return None
                self._check_project_values_available(conn, pid, name, key, aliases)
                base.mkdir(parents=True)
                created.append(base)
                for sub in ('资料', '工作', '成果', '记忆'):
                    folder = base / sub
                    folder.mkdir()
                    created.append(folder)
                cursor = conn.execute(
                    'INSERT OR IGNORE INTO projects(project_id, name, name_key, path, aliases_json, goal, status, '
                    'status_note, owner, created_at, updated_at, feishu_record_id, feishu_synced_hash, feishu_synced_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, name, key, rel_path, json.dumps(aliases, ensure_ascii=False), goal, status,
                     status_note, owner, ts, ts, record_id, remote_hash, ts),
                )
                if cursor.rowcount == 0:
                    raise Error('CONFLICT', f'Project {pid} already exists')
                self._advance_counter(conn, 'next_project_num', pid)
        except BaseException:
            for folder in reversed(created):
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            raise
        return pid

    def _update_project_from_remote(self, pid, fields, record_id, remote_hash, conflicts, deadline):
        self._check_deadline(deadline)
        name, key, aliases, goal, status, status_note, owner = self._project_remote_values(pid, fields)
        ts = now()
        with self.w.db().connect(write=True) as conn:
            self._check_deadline(deadline)
            row = conn.execute('SELECT * FROM projects WHERE project_id = ?', (pid,)).fetchone()
            if row is None:
                return 'conflict'
            local = self.w.db().row_to_project(row)
            local_fields = self._project_fields(local, include_owner='负责人' in fields)
            if not self._matches_project_baseline(local, local_fields):
                conflicts.append({'entity': 'project', 'id': pid,
                                  'local': local_fields, 'remote': fields})
                return 'conflict'
            if '负责人' not in fields:
                owner = local['owner']
            self._check_project_values_available(conn, pid, name, key, aliases)
            conn.execute(
                'UPDATE projects SET name=?, name_key=?, aliases_json=?, goal=?, status=?, status_note=?, '
                'owner=?, updated_at=?, feishu_record_id=?, feishu_synced_hash=?, feishu_synced_at=? '
                'WHERE project_id=?',
                (name, key, json.dumps(aliases, ensure_ascii=False), goal, status, status_note, owner,
                 ts, record_id, remote_hash, ts, pid),
            )
        return 'updated'

    def _create_task_from_remote(self, fields, project_id, record_id, remote_hash, deadline):
        self._check_deadline(deadline)
        tid = fields['任务ID']
        title = fields['标题']
        goal = fields['目标']
        status = TASK_STATUS_REVERSE[fields['状态'][0]]
        completed = [item for item in (fields['进度摘要'] or '').split('\n') if item.strip()]
        next_steps = [item for item in (fields['下一动作'] or '').split('\n') if item.strip()]
        open_issues = [item for item in (fields['等待原因'] or '').split('\n') if item.strip()]
        last_agent = fields['执行者']
        updated_at = fields['更新时间'] or now()
        project = self._get_project(project_id)
        if project is None:
            return None
        directory_name = task_directory_name(tid, title)
        files = Files(self.w)
        directories = files.task_directories(project, {'directory_name': directory_name})
        created = []
        ts = now()
        try:
            with self.w.db().connect(write=True) as conn:
                self._check_deadline(deadline)
                create_task_directories(files, directories, created)
                conn.execute(
                    'INSERT INTO tasks(task_id, project_id, title, goal, status, directory_name, working_on, '
                    'resume_note, primary_draft, completed_json, next_steps_json, open_issues_json, decisions_json, '
                    'acceptance_json, metadata_json, last_agent, created_at, updated_at, feishu_record_id, '
                    'feishu_synced_hash, feishu_synced_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (tid, project_id, title, goal, status, directory_name, '', '', '',
                     json.dumps(completed, ensure_ascii=False), json.dumps(next_steps, ensure_ascii=False),
                     json.dumps(open_issues, ensure_ascii=False), '[]', '[]', '{}', last_agent, ts, updated_at,
                     record_id, remote_hash, ts),
                )
                if status == 'handed_off':
                    mark_handoff(conn, tid, updated_at)
                self._advance_counter(conn, 'next_task_num', tid)
        except BaseException:
            for folder in reversed(created):
                with contextlib.suppress(OSError):
                    folder.rmdir()
            raise
        return tid

    def _update_task_from_remote(self, tid, fields, project_id, record_id, remote_hash, conflicts, deadline):
        self._check_deadline(deadline)
        title = fields['标题']
        goal = fields['目标']
        status = TASK_STATUS_REVERSE[fields['状态'][0]]
        completed = [item for item in (fields['进度摘要'] or '').split('\n') if item.strip()]
        next_steps = [item for item in (fields['下一动作'] or '').split('\n') if item.strip()]
        open_issues = [item for item in (fields['等待原因'] or '').split('\n') if item.strip()]
        last_agent = fields['执行者']
        updated_at = fields['更新时间'] or now()
        ts = now()
        with handoff_transaction(self.w) as (conn, projection):
            self._check_deadline(deadline)
            row = conn.execute('SELECT * FROM tasks WHERE task_id = ?', (tid,)).fetchone()
            if row is None:
                return 'conflict'
            local = self.w.db().row_to_task(row)
            proj_row = conn.execute('SELECT project_id, feishu_record_id, path FROM projects WHERE project_id = ?',
                                    (local['project_id'],)).fetchone()
            proj_feishu_id = proj_row['feishu_record_id'] if proj_row else None
            if local['project_id'] != project_id:
                conflicts.append({'entity': 'task', 'id': tid,
                                  'local': self._task_fields(local, proj_feishu_id), 'remote': fields})
                return 'conflict'
            if self._fields_hash(self._task_fields(local, proj_feishu_id)) != local['feishu_synced_hash']:
                conflicts.append({'entity': 'task', 'id': tid,
                                  'local': self._task_fields(local, proj_feishu_id), 'remote': fields})
                return 'conflict'
            if local['status'] == status == 'handed_off' and not dict(row).get('handed_off_at'):
                mark_handoff(conn, tid, local['handed_off_at'])
            conn.execute(
                'UPDATE tasks SET project_id=?, title=?, goal=?, status=?, completed_json=?, next_steps_json=?, '
                'open_issues_json=?, last_agent=?, updated_at=?, feishu_record_id=?, feishu_synced_hash=?, '
                'feishu_synced_at=? WHERE task_id=?',
                (project_id, title, goal, status, json.dumps(completed, ensure_ascii=False),
                 json.dumps(next_steps, ensure_ascii=False), json.dumps(open_issues, ensure_ascii=False),
                 last_agent, updated_at, record_id, remote_hash, ts, tid),
            )
            if local['status'] != status:
                apply_handoff(self.w, conn, projection, proj_row, local, updated_at, status=status)
        return 'updated'

    def _project_id_by_record(self):
        mapping = {}
        for project in self._fetch_projects():
            if project['feishu_record_id']:
                mapping[project['feishu_record_id']] = project['project_id']
        return mapping

    def pull(self, *, timeout=60.0):
        self.config = self._require_config()
        deadline = time.monotonic() + timeout
        report = {'created_projects': 0, 'updated_projects': 0, 'created_tasks': 0, 'updated_tasks': 0,
                  'conflicts': [], 'rejected': [], 'errors': [], 'timed_out': False,
                  'completed': {'projects': True, 'tasks': True}}

        offset = 0
        while True:
            if self._remaining(deadline) <= 0:
                report['timed_out'] = True
                report['completed']['projects'] = False
                break
            try:
                rows, next_offset = self._record_list('projects', offset, 100, deadline)
            except _TimedOut:
                report['timed_out'] = True
                report['completed']['projects'] = False
                break
            except _RemoteError as exc:
                report['errors'].append(exc.message)
                report['completed']['projects'] = False
                break
            for row in rows:
                if self._remaining(deadline) <= 0:
                    report['timed_out'] = True
                    report['completed']['projects'] = False
                    break
                try:
                    with self.w.lock('workspace'):
                        kind = self._apply_remote_project(row, report['conflicts'], deadline)
                    if kind == 'created':
                        report['created_projects'] += 1
                    elif kind == 'updated':
                        report['updated_projects'] += 1
                except _TimedOut:
                    report['timed_out'] = True
                    report['completed']['projects'] = False
                    break
                except (Error, OSError, ValueError) as exc:
                    report['errors'].append(str(exc))
                    report['completed']['projects'] = False
                    report['rejected'].append({'entity': 'project', 'id': _text(row.get('项目ID'))})
            if report['timed_out'] or next_offset is None:
                break
            offset = next_offset

        record_map = self._project_id_by_record()

        offset = 0
        while True:
            if self._remaining(deadline) <= 0:
                report['timed_out'] = True
                report['completed']['tasks'] = False
                break
            try:
                rows, next_offset = self._record_list('tasks', offset, 100, deadline)
            except _TimedOut:
                report['timed_out'] = True
                report['completed']['tasks'] = False
                break
            except _RemoteError as exc:
                report['errors'].append(exc.message)
                report['completed']['tasks'] = False
                break
            for row in rows:
                if self._remaining(deadline) <= 0:
                    report['timed_out'] = True
                    report['completed']['tasks'] = False
                    break
                try:
                    with self.w.lock('workspace'):
                        kind = self._apply_remote_task(row, record_map, report['conflicts'], deadline)
                    if kind == 'created':
                        report['created_tasks'] += 1
                    elif kind == 'updated':
                        report['updated_tasks'] += 1
                except _TimedOut:
                    report['timed_out'] = True
                    report['completed']['tasks'] = False
                    break
                except (Error, OSError, ValueError) as exc:
                    report['errors'].append(str(exc))
                    report['completed']['tasks'] = False
                    report['rejected'].append({'entity': 'task', 'id': _text(row.get('任务ID'))})
            if report['timed_out'] or next_offset is None:
                break
            offset = next_offset

        return report

    # -- combined sync ----------------------------------------------------
    @staticmethod
    def _push_entity_key(entity):
        return 'projects' if entity == 'project' else 'tasks' if entity == 'task' else None

    def sync(self, direction='both', *, timeout=60.0):
        if direction not in ('push', 'pull', 'both'):
            raise Error('INVALID_ARGUMENT', "direction must be 'push', 'pull' or 'both'")
        if direction == 'push':
            return self.push(timeout=timeout)
        if direction == 'pull':
            return self.pull(timeout=timeout)
        deadline = time.monotonic() + timeout
        pull_report = self.pull(timeout=self._remaining(deadline))
        remaining = self._remaining(deadline)
        skip = set()
        for entry in [*pull_report.get('conflicts', []), *pull_report.get('rejected', [])]:
            key = self._push_entity_key(entry.get('entity'))
            if key and entry.get('id'):
                skip.add((key, entry['id']))
        completed = pull_report.get('completed', {})
        if remaining > 0:
            push_report = self.push(
                timeout=remaining,
                skip=skip,
                skip_projects=not completed.get('projects', True),
                skip_tasks=not completed.get('tasks', True),
            )
        else:
            push_report = {'pushed_projects': 0, 'pushed_tasks': 0, 'skipped': 0,
                           'errors': ['timed out before push'], 'timed_out': True}
        return {
            'direction': 'both',
            'pull': pull_report,
            'push': push_report,
            'timed_out': bool(pull_report.get('timed_out')) or bool(push_report.get('timed_out')),
        }

    # -- best-effort single record push -----------------------------------
    def best_effort_push_entity(self, entity, identity, *, timeout=10.0):
        try:
            self.config = self._require_config()
        except Error as exc:
            return exc.message
        deadline = time.monotonic() + timeout
        try:
            if entity == 'project':
                project = self._get_project(identity)
                if project is None:
                    return f'Project {identity} not found'
                self._push_one('projects', project, deadline)
                return None
            if entity == 'task':
                task = self._get_task(identity)
                if task is None:
                    return f'Task {identity} not found'
                project = self._get_project(task['project_id'])
                if project is not None and not project['feishu_record_id']:
                    self._push_one('projects', project, deadline)
                    project = self._get_project(task['project_id'])
                proj_feishu_id = project['feishu_record_id'] if project else None
                outcome = self._push_one('tasks', task, deadline, proj_feishu_id=proj_feishu_id)
                return HANDOFF_WARNING if outcome == 'handoff_unavailable' else None
            return f'Unknown entity: {entity}'
        except _TimedOut:
            return 'Feishu push timed out'
        except _RemoteError as exc:
            return f'Feishu push failed: {exc.message}'
        except Error as exc:
            return f'Feishu push failed: {exc.message}'
        except (OSError, ValueError) as exc:
            return f'Feishu push failed: {exc}'
        except Exception as exc:  # defensive: never break local work
            return f'Feishu push failed: {exc}'
