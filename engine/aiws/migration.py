"""Additive v2 schema changes and one-time v1 migration from local metadata and Feishu."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import unicodedata
import uuid
from pathlib import Path, PurePosixPath

from .core import Error, Workspace, _JID, _PID, atomic, digest, load_json, name_key, now, put_json
from .files import Files, _filename, _input_path
from .maintenance import _stamp, _tree, _write_archive
from .platform_runtime import directory_label, is_path_alias, read_shared_bytes, read_utf8, replace_directory, replace_file, workspace_release_key
from .projects import PROJECT_STATUSES
from .handoff import mark_handoff
from .tasks import VALID_STATUSES

_MANIFEST_HASH = re.compile(r'[a-fA-F0-9]+\Z')
_EVENT = re.compile(
    r'<!-- event:([\w-]+) hash:([a-f0-9]+) -->\n'
    r'<!-- aiws-memory:(.*?) -->\n(.*?)<!-- /aiws-event -->', re.S,
)
_KINDS = {'project': 'fact', 'reference': 'fact', 'feedback': 'preference', 'user': 'preference'}
_STATE_EXCLUDED = {'index', 'backups', 'locks', 'migrations', 'gate.lock'}
_TASK_LISTS = ('completed', 'next_steps', 'open_issues', 'decisions', 'acceptance')
_UNDO_DIR = Path('.workspace/migrations/v1-to-v2-undo')


def ensure_registration_columns(conn) -> None:
    """Extend an existing v2 database inside the locked task creation transaction."""
    columns = {row['name'] for row in conn.execute('PRAGMA table_info(tasks)')}
    for name in ('registered_by_id', 'registered_by_name'):
        if name not in columns:
            conn.execute(f'ALTER TABLE tasks ADD COLUMN {name} TEXT NULL')


def _raise_scan_error(error: OSError) -> None:
    raise error


def _text(data: dict, key: str, default: str = '') -> str:
    value = data.get(key)
    return value if isinstance(value, str) else default


def _strings(value) -> list[str]:
    return [entry for entry in value if isinstance(entry, str)] if isinstance(value, list) else []


def _identity(value, pattern: re.Pattern) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Error('INVALID_DATA', f'Invalid legacy {pattern.pattern[:3]} identity')
    return value


def _lark_executable() -> str:
    if os.name != 'nt':
        return 'lark-cli'
    executable = shutil.which('lark-cli.exe')
    if executable and Path(executable).suffix.lower() == '.exe':
        return executable
    shim = shutil.which('lark-cli.cmd')
    if shim:
        prefix = Path(shim).parent
        packages = prefix.parent if prefix.name == '.bin' else prefix / 'node_modules'
        binary = packages / '@larksuite' / 'cli' / 'bin' / 'lark-cli.exe'
        if binary.is_file():
            return str(binary)
    return 'lark-cli.exe'


def _section(text: str) -> tuple[dict, str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != '---':
        return {}, text
    end = next((idx for idx, line in enumerate(lines[1:], 1) if line.strip() == '---'), None)
    if end is None:
        return {}, text
    fields = {}
    for line in lines[1:end]:
        key, colon, value = line.strip().partition(':')
        if colon and value.strip():
            fields[key] = value.strip()
    return fields, ''.join(lines[end + 1:])


def _note(kind: str, summary: str, updated: str, source: str, body: str) -> bytes:
    fields = {'kind': kind, 'summary': summary, 'updated': updated, 'source': source}
    head = '\n'.join(f"{key}: {' '.join(value.splitlines())}" for key, value in fields.items())
    return ('---\n' + head + '\n---\n\n' + body.lstrip('\n')).encode('utf-8')


class _MigrationUndo:
    """Keep the original contents until the workspace and launcher both commit."""

    def __init__(self, w: Workspace):
        self.w = w
        self.files = Files(w)
        self.folder = self.files._guard_path(_UNDO_DIR)
        self.paths = set()

    def __enter__(self):
        self.folder.mkdir()
        return self

    def __exit__(self, kind, error, traceback):
        if kind is not None:
            self.restore()

    def remember(self, path: Path, *, directory: bool = False) -> None:
        relative = path.relative_to(self.w.root).as_posix()
        if relative in self.paths:
            return
        index = f'{len(self.paths):09d}'
        if directory:
            entry = {'kind': 'directory'}
        elif path.is_file():
            backup = index + '.original'
            atomic(self.folder / backup, read_shared_bytes(path), sync=True)
            entry = {'kind': 'file', 'backup': backup, 'mode': path.stat().st_mode & 0o777}
        elif path.exists():
            raise Error('CONFLICT', f'Expected a file at {relative}')
        else:
            entry = {'kind': 'missing'}
        put_json(self.folder / (index + '.json'), {'path': relative, **entry})
        self.paths.add(relative)

    def restore(self) -> None:
        for item in sorted(self.folder.glob('*.json'), reverse=True):
            entry = load_json(self.files._guard_path(item.relative_to(self.w.root)))
            path = self.files._guard_path(Path(_input_path(entry['path']).as_posix()))
            if entry['kind'] == 'file':
                backup = self.files._guard_path(_UNDO_DIR / entry['backup'])
                atomic(path, read_shared_bytes(backup), sync=True)
                path.chmod(entry['mode'])
            elif entry['kind'] == 'directory':
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            else:
                path.unlink(missing_ok=True)
        self.discard()
        for folder in self.folder.parent.glob('.v2-*'):
            folder = self.files._guard_path(folder.relative_to(self.w.root))
            if folder.is_dir():
                shutil.rmtree(folder)

    def discard(self) -> None:
        if self.folder.is_dir():
            # The restore is complete before its inputs become disposable.
            discarded = self.folder.with_name(self.folder.name + '-discarded-' + uuid.uuid4().hex)
            replace_directory(self.folder, discarded)
            shutil.rmtree(discarded)


def finish_upgrade_migration(workspace: Path, *, rollback: bool, finalize: Callable[[], None] | None = None) -> None:
    w = Workspace(workspace)
    with w.lock('migration'):
        undo = _MigrationUndo(w)
        if rollback:
            undo.restore()
        else:
            undo.discard()
        if finalize is not None:
            finalize()


def _activation_record(workspace: Path, release: Path) -> dict:
    releases = release.parent
    if releases.name != '.aiws-releases' or not re.fullmatch(r'[0-9a-f]{40}', release.name):
        return {}
    journal = releases / 'workspaces' / workspace_release_key(workspace) / 'upgrade.json'
    if journal.is_file():
        record = load_json(journal)
        if record.get('phase') == 'activating' and record.get('target') == release.name:
            return record
    return {}


def legacy_activation_record(workspace: Path, release: Path) -> dict:
    record = _activation_record(workspace, release)
    return record if record.get('schema_version') == 1 else {}


class Migration:
    def __init__(self, w: Workspace):
        self.w = w
        self.files = Files(w)

    def migrate_v1_to_v2(self, feishu_runner=None, deadline_seconds=120) -> dict:
        # The lifecycle already holds the workspace lock. Serialize direct
        # migration calls as well without reacquiring that lock.
        with self.w.lock('migration'):
            return self._migrate(feishu_runner, deadline_seconds)

    def _migrate(self, feishu_runner, deadline_seconds) -> dict:
        config_path = self.w.path('.workspace/config.json')
        config = load_json(config_path)
        if config.get('schema_version') == 2:
            previous = self.w.path('.workspace/migrations/v1-to-v2-report.json')
            return load_json(previous) if previous.is_file() else {'schema_version': 2, 'migrated': False}
        if config.get('schema_version') != 1:
            raise Error('SCHEMA_UNSUPPORTED', 'Migration requires a v1 workspace')
        release = Path(__file__).resolve().parents[2]
        keep_undo = os.environ.get('AIWS_HOLD_V1_MIGRATION') == str(self.w.root)
        if keep_undo and release.parent.name == '.aiws-releases' and not _activation_record(self.w.root, release):
            raise Error('UPGRADE_INTERRUPTED', 'The launcher has ended this workspace activation')
        if not keep_undo and legacy_activation_record(self.w.root, release):
            raise Error('UPGRADE_BOOTSTRAP_REQUIRED',
                        'The v1 bootstrap cannot verify v2 data. Run the v2 installer against this workspace.')
        undo = _MigrationUndo(self.w)
        undo.restore()
        self._check_pending()
        stamp = now()
        folder = self.files._guard_path(Path('.workspace/migrations'))
        backup = folder / f'v1-backup-{_stamp()}.tar.gz'
        self._backup(backup)
        report = {'schema_version': 2, 'migrated_from': 1, 'migrated_at': stamp,
                  'backup': backup.relative_to(self.w.root).as_posix(),
                  'warnings': [], 'quarantined': []}
        feishu_path = self.files._guard_path(Path('.workspace/feishu.json'))
        feishu = load_json(feishu_path) if feishu_path.is_file() else None
        legacy_mode = feishu.get('mode', feishu.get('legacy_mode')) if feishu else None
        active = legacy_mode == 'active'
        with tempfile.TemporaryDirectory(prefix='.v2-', dir=folder) as staged:
            staging = Path(staged)
            remote_projects, remote_jobs = {}, {}
            if active:
                started = time.monotonic()

                def remaining_seconds() -> float:
                    # Subtract elapsed time so rounding an absolute deadline cannot inflate the budget.
                    remaining = deadline_seconds - (time.monotonic() - started)
                    if remaining <= 0:
                        raise Error('REMOTE_TIMEOUT', 'Feishu migration deadline exceeded')
                    return remaining

                remote_projects = self._remote('projects', feishu, feishu_runner, remaining_seconds, staging)
                remote_jobs = self._remote('jobs', feishu, feishu_runner, remaining_seconds, staging)
            db = self.w.db()
            # Build with the normal connection manager while keeping the live DB
            # untouched until both the schema and the imported rows are complete.
            db.path = staging / 'aiws.sqlite'
            db.initialize()
            with undo:
                projects = self._projects(remote_projects, report, undo, active=active)
                jobs = self._jobs(remote_jobs, report, undo)
                migrated_tasks = {}
                with db.connect(write=True) as conn:
                    for job in jobs.values():
                        job['project_id'] = self._assign_project(job, projects, report)
                    self._check_project_roots(projects)
                    for project in projects.values():
                        self._insert_project(conn, project, stamp, undo)
                    for tid, job in jobs.items():
                        project = projects[job['project_id']]
                        migrated_tasks[tid] = self._insert_task(conn, job, project, stamp, undo)
                    report['sessions'] = self._sessions(conn, migrated_tasks, stamp, report, undo)
                    report['publications'] = self._sent(conn, projects, migrated_tasks, stamp, report, undo)
                    report['memories'] = self._memories(projects, stamp, undo, report)
                    report['templates'] = self._scenarios(stamp, undo, report)
                    for entity, prefix in ((projects, 'project'), (migrated_tasks, 'task')):
                        next_number = max((int(key.split('-')[1]) for key in entity), default=0) + 1
                        conn.execute('UPDATE meta SET value = ? WHERE key = ?',
                                     (str(next_number), f'next_{prefix}_num'))
                    conn.execute('PRAGMA user_version = 2')
                    report['file_snapshots'] = sum(self.files._refresh(conn, project)['files']
                                                   for project in projects.values())
                    for task in migrated_tasks.values():
                        self.files._save_baseline(conn, projects[task['project_id']], task)
                report.update(projects=len(projects), tasks=len(migrated_tasks))
                self._install_database(db.path, undo)
                if feishu is not None:
                    v2_feishu = {key: feishu.get(key, '') for key in ('base_token', 'projects_table', 'jobs_table')}
                    self._put_json(feishu_path, {**v2_feishu, 'schema_version': 2, 'auto_push': False,
                                                'legacy_mode': legacy_mode}, undo)
                self._put_json(folder / 'v1-to-v2-report.json', report, undo)
                self._put_json(config_path, {**config, 'schema_version': 2, 'migrated_from': 1,
                                              'migrated_at': stamp}, undo)
            if not keep_undo:
                undo.discard()
        return report

    def _check_pending(self) -> None:
        folder = self.files._guard_path(Path('.workspace/remote-pending'))
        pending = sorted(path.name for path in folder.glob('*.json'))
        if pending:
            raise Error('REMOTE_UNCERTAIN',
                        'Run aiws call reconcile_remote in v1 and resolve these Feishu writes before migrating: '
                        + ', '.join(pending))

    def _backup(self, target: Path) -> None:
        def skip_state(path: Path) -> bool:
            parts = path.relative_to(self.w.state).parts
            return bool(parts and parts[0] in _STATE_EXCLUDED)

        def sources():
            for file in _tree(self.w.state, exclude=skip_state):
                yield file.relative_to(self.w.root).as_posix(), file
            memory_dirs = set()
            for marker in self._project_markers():
                yield marker.relative_to(self.w.root).as_posix(), marker
                memory_dirs.add(marker.parent / '记忆')
            root = self.files._guard_path(Path('项目'))
            if root.is_dir():
                for parent, dirs, _ in os.walk(root, onerror=_raise_scan_error):
                    folder = Path(parent)
                    if '记忆' in dirs:
                        memory_dirs.add(folder / '记忆')
                    dirs[:] = sorted(name for name in dirs
                                     if name not in ('资料', '工作', '成果', '记忆', '.git', '.history')
                                     and not is_path_alias(folder / name))
            for folder in sorted(memory_dirs):
                for file in _tree(folder, exclude=lambda path: False):
                    yield file.relative_to(self.w.root).as_posix(), file

        expected = _write_archive(target, sources())
        verified = {}
        with tarfile.open(target, 'r:gz') as archive:
            for member in archive:
                if member.isfile():
                    with archive.extractfile(member) as stream:
                        verified[member.name] = hashlib.file_digest(stream, 'sha256').hexdigest()
        if verified != expected:
            raise Error('INVALID_DATA', 'Cannot verify the v1 metadata backup')

    def _project_markers(self):
        root = self.files._guard_path(Path('项目'))
        if not root.is_dir():
            return
        for parent, dirs, names in os.walk(root, onerror=_raise_scan_error):
            folder = Path(parent)
            dirs[:] = sorted(name for name in dirs if not is_path_alias(folder / name))
            if '.project.json' in names:
                yield self.files._guard_path((folder / '.project.json').relative_to(self.w.root))

    def _remote(self, entity: str, config: dict, runner, remaining_seconds: Callable[[], float], staging: Path) -> dict:
        result, offset = {}, 0
        table = config.get(entity + '_table')
        base = config.get('base_token')
        if not isinstance(table, str) or not table or not isinstance(base, str) or not base:
            raise Error('INVALID_DATA', 'Active Feishu migration requires both table IDs and a base token')
        identity_field = '项目ID' if entity == 'projects' else '任务ID'
        id_key = 'project_id' if entity == 'projects' else 'job_id'
        pattern = _PID if entity == 'projects' else _JID
        while True:
            remaining = remaining_seconds()
            output = staging / f'{entity}-{offset}.ndjson'
            argv = [_lark_executable(), 'base', '+record-list', '--base-token', base, '--table-id', table,
                    '--as', 'user', '--limit', '100', '--offset', str(offset), '--format', 'ndjson',
                    '--output', output.relative_to(self.w.root).as_posix(),
                    '--field-id', identity_field, '--field-id', '执行数据', '--field-id', '数据指纹']
            try:
                value = (runner(argv, remaining) if runner else
                         subprocess.run(argv, cwd=self.w.root, capture_output=True, encoding='utf-8',
                                        errors='replace', timeout=remaining, check=True))
                if isinstance(value, subprocess.CompletedProcess):
                    value.check_returncode()
                    value = value.stdout
                if isinstance(value, (str, bytes)):
                    value = json.loads(value)
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                raise Error('REMOTE_TIMEOUT', 'Feishu migration deadline exceeded') from exc
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                raise Error('REMOTE_ERROR', 'Cannot read the active Feishu table') from exc
            remaining_seconds()
            rows, has_more, next_offset = self._remote_page(value, output)
            for row in rows:
                values = row.get('fields', row) if isinstance(row, dict) else {}
                try:
                    payload = values['执行数据']
                    if isinstance(payload, list):
                        payload = ''.join(item['text'] for item in payload)
                    data = json.loads(payload) if isinstance(payload, str) else payload
                    identifier = _identity(data[id_key], pattern)
                    if values.get(identity_field) not in (None, '', identifier):
                        raise ValueError('Mismatched remote identifier')
                    fingerprint = values.get('数据指纹')
                    if fingerprint:
                        packed = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                        if fingerprint != hashlib.sha256(packed.encode()).hexdigest():
                            raise ValueError('Remote canonical fingerprint does not match')
                except (AttributeError, KeyError, TypeError, ValueError, Error) as exc:
                    raise Error('REMOTE_ERROR', f'Invalid canonical Feishu {entity} row') from exc
                if identifier in result:
                    raise Error('REMOTE_ERROR', f'Duplicate canonical Feishu identity: {identifier}')
                record_id = row.get('record_id', row.get('recordId'))
                if isinstance(record_id, str):
                    data['feishu_record_id'] = record_id
                if entity == 'jobs' and data.get('manifest_hash'):
                    sha = data['manifest_hash']
                    if not isinstance(sha, str) or not _MANIFEST_HASH.fullmatch(sha):
                        raise Error('REMOTE_ERROR', 'Invalid Feishu manifest hash')
                    manifest_path = self.files._guard_path(Path(f'.workspace/manifests/{sha}.json'))
                    if manifest_path.is_file():
                        manifest = load_json(manifest_path)
                        data = {**manifest, **data}
                result[identifier] = data
            remaining_seconds()
            if not has_more:
                return result
            next_offset = offset + len(rows) if next_offset is None else next_offset
            if type(next_offset) is not int or next_offset <= offset:
                raise Error('REMOTE_ERROR', 'Feishu pagination failed to advance')
            offset = next_offset

    @staticmethod
    def _remote_page(value, output: Path) -> tuple:
        if isinstance(value, list):
            return value, False, None
        if not isinstance(value, dict) or value.get('ok') is False:
            raise Error('REMOTE_ERROR', 'Feishu record listing failed')
        body = value.get('data', value)
        if not isinstance(body, dict):
            raise Error('REMOTE_ERROR', 'Invalid Feishu page')
        if output.is_file():
            try:
                rows = [json.loads(line) for line in read_utf8(output).splitlines() if line.strip()]
            except ValueError as exc:
                raise Error('REMOTE_ERROR', 'Cannot read Feishu record output') from exc
            for manifest in (output.with_suffix('.manifest.json'),
                             output.with_suffix('.ndjson.manifest.json')):
                if manifest.is_file():
                    body = {**body, **load_json(manifest)}
                    break
            if body.get('records_count', len(rows)) != len(rows):
                raise Error('REMOTE_ERROR', 'Feishu record output is incomplete')
        else:
            rows = body.get('items', body.get('records', body.get('rows')))
        if not isinstance(rows, list):
            raise Error('REMOTE_ERROR', 'Feishu record page is incomplete')
        has_more = body.get('has_more', value.get('has_more', False))
        truncated = body.get('truncated', value.get('truncated', False))
        if truncated and not has_more:
            raise Error('REMOTE_ERROR', 'Feishu record page was truncated')
        return rows, has_more, body.get('next_offset', value.get('next_offset'))

    def _projects(self, remote: dict, report: dict, undo: _MigrationUndo, *, active: bool) -> dict:
        local = {}
        for marker in self._project_markers():
            relative = marker.parent.relative_to(self.w.root).as_posix()
            try:
                project = load_json(marker)
                pid = _identity(project.get('project_id'), _PID)
            except Error as exc:
                if not active:
                    raise
                quarantine = 'project-' + hashlib.sha256(relative.encode()).hexdigest()[:16] + '.json'
                self._quarantine(marker, quarantine, str(exc), report, undo)
                continue
            if pid in local:
                raise Error('INVALID_DATA', f'Duplicate legacy project ID: {pid}')
            if pid in remote:
                if _text(remote[pid], 'path', relative) != relative:
                    report['warnings'].append(f'Project {pid}: retained files at the old local path {relative}')
                # Feishu owns canonical metadata, not the physical location of
                # existing local files. Keep the verified marker directory so
                # migrated tasks continue to reference their actual drafts.
                local[pid] = {**remote[pid], 'path': relative}
            else:
                local[pid] = {**project, 'path': relative}
        projects = {**remote, **local}
        # Reserve each original name so the collision suffix cannot take the
        # unchanged name of a later project.
        keys = {name_key(_text(project, 'name', pid)) for pid, project in projects.items()}
        used_keys = set()
        for pid, project in sorted(projects.items()):
            name = _text(project, 'name', pid).strip() or pid
            normalized = unicodedata.normalize('NFC', name)
            key = name_key(normalized)
            if key in used_keys:
                adjusted = f'{normalized} ({pid})'
                while name_key(adjusted) in keys:
                    adjusted += f' ({pid})'
                report['warnings'].append(f'Project {pid}: renamed {normalized!r} to {adjusted!r}')
                normalized, key = adjusted, name_key(adjusted)
                keys.add(key)
            relative = (PurePosixPath(project['path']) if pid in local else
                        _input_path(_text(project, 'path', f'项目/{pid}_{directory_label(name)}')))
            if relative.parts[:1] != ('项目',) or len(relative.parts) < 2:
                raise Error('OUT_OF_ROOT', f'Invalid project path for {pid}')
            self.files._guard_path(Path(relative.as_posix()))
            used_keys.add(key)
            project.update(name=normalized, name_key=key, path=relative.as_posix(), project_id=pid)
        return projects

    @staticmethod
    def _check_project_roots(projects: dict) -> None:
        roots = {}
        for pid, project in projects.items():
            relative = tuple(name_key(part) for part in PurePosixPath(project['path']).parts)
            if relative in roots:
                raise Error('INVALID_DATA', f'Duplicate legacy project paths: {roots[relative]}, {pid}')
            roots[relative] = pid
        for path, pid in roots.items():
            for length in range(2, len(path)):
                if path[:length] in roots:
                    raise Error('INVALID_DATA', f'Overlapping legacy project paths: {roots[path[:length]]}, {pid}')

    def _quarantine(self, source: Path, filename: str, reason: str, report: dict,
                    undo: _MigrationUndo, **identity) -> None:
        relative = Path('.workspace/migrations/quarantined', filename)
        target = self.files._guard_path(relative)
        self._mkdir(target.parent, undo)
        undo.remember(target)
        atomic(target, read_shared_bytes(source), sync=True)
        report['quarantined'].append({'path': relative.as_posix(), 'reason': reason,
                                      'source': source.relative_to(self.w.root).as_posix(), **identity})

    def _jobs(self, remote: dict, report: dict, undo: _MigrationUndo) -> dict:
        jobs = dict(remote)
        folder = self.files._guard_path(Path('.workspace/jobs'))
        for entry in sorted(folder.glob('JOB-*/job.json')):
            path = self.files._guard_path(entry.relative_to(self.w.root))
            tid = path.parent.name
            try:
                job = load_json(path)
                if job.get('job_id') != tid or not _JID.fullmatch(tid):
                    raise Error('INVALID_DATA', 'job_id differs from the directory')
            except Error as exc:
                self._quarantine(path, f'{tid}_job.json', str(exc), report, undo, task_id=tid)
                continue
            jobs.setdefault(tid, job)
        return jobs

    def _assign_project(self, job: dict, projects: dict, report: dict) -> str:
        scope = job.get('scope')
        pids = _strings(scope.get('project_ids')) if isinstance(scope, dict) else []
        selected = next((pid for pid in pids if pid in projects), None)
        if selected:
            if len(pids) > 1:
                report['warnings'].append(f"Task {job['job_id']}: primary project {selected}; preserved original scope")
            return selected
        if pids:
            report['warnings'].append(f"Task {job['job_id']}: project not found; assigned to PRJ-0000")
        fallback = 'PRJ-0000'
        if fallback not in projects:
            name = '未分配任务'
            used = {project['name_key'] for project in projects.values()}
            while name_key(name) in used:
                name += f' ({fallback})'
            relative = f'项目/{fallback}_{directory_label(name)}'
            used_roots = {name_key(PurePosixPath(project['path']).parts[1]) for project in projects.values()}
            while name_key(PurePosixPath(relative).parts[1]) in used_roots:
                relative += '_'
            projects[fallback] = {'project_id': fallback, 'name': name,
                                  'name_key': name_key(name), 'path': relative}
        return fallback

    def _insert_project(self, conn, project: dict, stamp: str, undo: _MigrationUndo) -> None:
        for label in ('资料', '工作', '成果', '记忆'):
            self._mkdir(self.files._guard_path(Path(project['path'], label)), undo)
        status = project.get('status')
        conn.execute(
            'INSERT INTO projects(project_id, name, name_key, path, aliases_json, goal, status, '
            'status_note, owner, created_at, updated_at, feishu_record_id) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (project['project_id'], project['name'], project['name_key'], project['path'],
             json.dumps(_strings(project.get('aliases')), ensure_ascii=False),
             _text(project, 'goal'), status if status in PROJECT_STATUSES else 'active',
             _text(project, 'status_note'), _text(project, 'owner'), _text(project, 'created_at', stamp),
             _text(project, 'updated_at', stamp), project.get('feishu_record_id')),
        )

    def _insert_task(self, conn, job: dict, project: dict, stamp: str, undo: _MigrationUndo) -> dict:
        tid = job['job_id']
        directory = _text(job, 'directory_name', tid)
        if (not directory or directory in ('.', '..') or '/' in directory or '\\' in directory
                or _input_path(directory).parts != (directory,)):
            raise Error('INVALID_DATA', f'Invalid legacy directory name for {tid}')
        task = {'task_id': tid, 'project_id': project['project_id'], 'directory_name': directory}
        dirs = self.files.task_directories(project, task)
        for key in ('drafts_dir', 'process_dir', 'deliverables_dir'):
            self._mkdir(self.files._guard_path(Path(dirs[key])), undo)
        metadata = job.get('metadata')
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        if 'orchestration' in job:
            metadata['orchestration'] = job['orchestration']
        if 'scope' in job:
            metadata['legacy_scope'] = job['scope']
        context = job.get('context')
        context = context if isinstance(context, dict) else {}
        status = job.get('status')
        updated = _text(job, 'updated_at', stamp)
        conn.execute(
            'INSERT INTO tasks(task_id, project_id, title, goal, status, directory_name, working_on, '
            'resume_note, primary_draft, completed_json, next_steps_json, open_issues_json, decisions_json, '
            'acceptance_json, metadata_json, last_agent, created_at, updated_at, feishu_record_id) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (tid, project['project_id'], _text(job, 'title', tid), _text(job, 'goal'),
             status if status in VALID_STATUSES else 'in_progress', directory,
             *(_text(job, key, _text(context, key)) for key in ('working_on', 'resume_note', 'primary_draft')),
             *(json.dumps(_strings(job.get(key)), ensure_ascii=False) for key in _TASK_LISTS),
             json.dumps(metadata, ensure_ascii=False), _text(job, 'last_agent', 'agent'),
             _text(job, 'created_at', updated), updated, job.get('feishu_record_id')),
        )
        if status == 'handed_off':
            mark_handoff(conn, tid, _text(job, 'handed_off_at') or updated)
        return task

    @contextmanager
    def _history_record(self, entry: Path, kind: str, report: dict, undo: _MigrationUndo):
        """Quarantine only bad record data. Database and disk failures still abort migration."""
        source = self.files._guard_path(entry.relative_to(self.w.root))
        try:
            yield source
        except (Error, ValueError, RecursionError) as exc:
            reason = f'{kind} {entry.name}: {exc}'
            key = hashlib.sha256(entry.relative_to(self.w.root).as_posix().encode()).hexdigest()[:20]
            self._quarantine(source, f'{kind.lower()}-{key}.json', reason, report, undo)
            report['warnings'].append(reason)

    def _sessions(self, conn, tasks: dict, stamp: str, report: dict, undo: _MigrationUndo) -> int:
        count = 0
        for entry in sorted(self.w.path('.workspace/sessions').glob('*.json')):
            with self._history_record(entry, 'Session', report, undo) as source:
                session = load_json(source)
                tid, sid = session.get('jid'), session.get('session_id')
                if not isinstance(sid, str) or not sid.strip() or '\x00' in sid or not isinstance(tid, str) or tid not in tasks:
                    raise Error('INVALID_DATA', 'missing session ID or task')
                conn.execute(
                    'INSERT OR REPLACE INTO sessions(session_id, task_id, updated_at) VALUES (?, ?, ?)',
                    (sid, tid, _text(session, 'updated_at', stamp)),
                )
                count += 1
        return count

    def _sent(self, conn, projects: dict, tasks: dict, stamp: str, report: dict, undo: _MigrationUndo) -> int:
        count = 0
        for entry in sorted(self.w.path('.workspace/sent').glob('*/*/*.json')):
            with self._history_record(entry, 'Sent', report, undo) as source:
                record = load_json(source)
                pid, tid = entry.parent.parent.name, entry.parent.name
                if (tid not in tasks or pid not in projects or tasks[tid]['project_id'] != pid
                        or record.get('jid', tid) != tid or record.get('project_id', pid) != pid):
                    raise Error('INVALID_DATA', 'missing or mismatched project or task')
                name = _filename(_text(record, 'name'))
                default_target = self.files.task_directories(projects[pid], tasks[tid])['deliverables_dir'] + '/' + name
                target = record.get('target_path', default_target)
                target_path = self.files._guard_path(Path(_input_path(target).as_posix()))
                if not target_path.is_relative_to(self.w.root / projects[pid]['path'] / '成果'):
                    raise Error('INVALID_DATA', f'Sent record {entry.name}: target outside project deliverables')
                target = target_path.relative_to(self.w.root).as_posix()
                sent_at = _text(record, 'sent_at', _text(record, 'recorded_at', stamp))
                file_hash = _text(record, 'file_hash', _text(record, 'source_hash'))
                archived = record.get('archived_path')
                if archived is not None:
                    self.files._guard_path(Path(_input_path(archived).as_posix()))
                if not archived and re.fullmatch(r'[a-fA-F0-9]{64}', file_hash):
                    named = target_path.parent / '历史版本' / f'{target_path.stem}_{file_hash[:12]}{target_path.suffix}'
                    for path in (named, self.w.state / 'history' / 'files' / file_hash):
                        rel = path.relative_to(self.w.root)
                        if self.files._guard_path(rel).is_file() and digest(path) == file_hash:
                            archived = rel.as_posix()
                            break
                pub_id = _text(record, 'sent_id') or 'PUB-' + uuid.uuid4().hex[:12]
                if conn.execute('SELECT 1 FROM publications WHERE pub_id=?', (pub_id,)).fetchone():
                    replacement = 'PUB-' + uuid.uuid4().hex[:12]
                    report['warnings'].append(f'Sent {entry.name}: duplicate sent_id {pub_id}; assigned {replacement}')
                    pub_id = replacement
                conn.execute(
                    'INSERT INTO publications(pub_id, task_id, project_id, source_path, target_path, file_hash, '
                    'archived_path, note, sent_to, sent_at, published_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pub_id, tid, pid, _text(record, 'source_path', target), target, file_hash, archived,
                     _text(record, 'note'), _text(record, 'sent_to', _text(record, 'channel')),
                     sent_at, _text(record, 'published_at', sent_at)),
                )
                count += 1
        return count

    def _memories(self, projects: dict, stamp: str, undo: _MigrationUndo, report: dict) -> int:
        count = 0
        for project in projects.values():
            folder = self.files._guard_path(Path(project['path'], '记忆'))
            for entry in sorted((folder / '条目').glob('*.md')):
                source = self.files._guard_path(entry.relative_to(self.w.root))
                fields, body = _section(read_utf8(source))
                kind = _KINDS.get(fields.get('type'), 'fact')
                data = _note(kind, fields.get('description', source.stem), fields.get('updated', stamp),
                             fields.get('source', ''), body)
                self._new_note(folder / source.name, data, undo, report)
                count += 1
            timeline = self.files._guard_path((folder / 'TIMELINE.md').relative_to(self.w.root))
            if timeline.is_file():
                blocks = self._timeline(read_utf8(timeline), report)
                archived = self._new_note(folder / 'TIMELINE-archive.md', read_shared_bytes(timeline), undo, report)
                if blocks:
                    data = _note('decision', 'Migrated project decisions', stamp,
                                 archived.relative_to(self.w.root).as_posix(), '\n\n'.join(blocks) + '\n')
                    self._new_note(folder / 'migrated-decisions.md', data, undo, report)
                    count += 1
                undo.remember(timeline)
                timeline.unlink()
        return count

    @staticmethod
    def _timeline(text: str, report: dict) -> list[str]:
        records = []
        for match in _EVENT.finditer(text):
            try:
                data = json.loads(match[3])
            except ValueError:
                report['warnings'].append(f'Timeline event {match[1]}: invalid memory metadata')
                continue
            if not isinstance(data, dict):
                continue
            memory = data.get('memory', data)
            if isinstance(memory, dict):
                records.append((match[1], memory.get('state'), _strings(memory.get('supersedes')), match[4]))
        superseded = {ref for _, state, refs, _ in records
                      if state in ('established', 'resolved', 'withdrawn') for ref in refs}
        return [body.strip() for key, state, _, body in records
                if state in ('established', 'tentative') and key not in superseded]

    def _scenarios(self, stamp: str, undo: _MigrationUndo, report: dict) -> int:
        templates = self.files._guard_path(Path('模板'))
        self._mkdir(templates, undo)
        count = 0
        for entry in sorted(self.w.path('.workspace/scenarios').glob('*.json')):
            with self._history_record(entry, 'Scenario', report, undo) as source:
                scenario = load_json(source)
                versions = scenario.get('versions', scenario.get('revisions'))
                if not isinstance(versions, list) or not versions or not isinstance(versions[-1], dict):
                    raise Error('INVALID_DATA', 'no revision')
                last = versions[-1]
                if not isinstance(last.get('instructions', last.get('content')), str):
                    raise Error('INVALID_DATA', 'invalid revision content')
                data = _note('template', _text(last, 'title', entry.stem), _text(last, 'created_at', stamp),
                             _text(last, 'source_job', entry.relative_to(self.w.root).as_posix()),
                             _text(last, 'instructions', _text(last, 'content')))
                self._new_note(templates / entry.with_suffix('.md').name, data, undo, report)
                count += 1
        return count

    def _new_note(self, path: Path, data: bytes, undo: _MigrationUndo, report: dict) -> Path:
        path = self.files._guard_path(path.relative_to(self.w.root))
        original = path
        index = 0
        while path.exists():
            if path.is_file() and read_shared_bytes(path) == data:
                return path
            index += 1
            path = self.files._guard_path(
                original.with_name(f'{original.stem}-v1-{index}{original.suffix}').relative_to(self.w.root),
            )
        if path != original:
            report['warnings'].append(f'Migration output already existed: {original.name}; wrote {path.name}')
        self._mkdir(path.parent, undo)
        undo.remember(path)
        atomic(path, data, sync=True)
        return path

    @staticmethod
    def _mkdir(path: Path, undo: _MigrationUndo) -> None:
        if path.is_dir():
            return
        if path.exists():
            raise Error('CONFLICT', f'Expected a directory at {path.name}')
        Migration._mkdir(path.parent, undo)
        undo.remember(path, directory=True)
        path.mkdir()

    @staticmethod
    def _put_json(path: Path, data: dict, undo: _MigrationUndo) -> None:
        undo.remember(path)
        put_json(path, data, sync=True)

    def _install_database(self, db_path: Path, undo: _MigrationUndo) -> None:
        for filename in ('aiws.sqlite', 'aiws.sqlite-wal', 'aiws.sqlite-shm', 'aiws.sqlite-journal'):
            target = self.files._guard_path(Path('.workspace', filename))
            undo.remember(target)
            if target != self.w.db_path:
                target.unlink(missing_ok=True)
        replace_file(db_path, self.w.db_path)
