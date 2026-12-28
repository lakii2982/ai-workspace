"""Published outputs, disk snapshots, and project-scoped filesystem operations."""
from __future__ import annotations

import datetime as dt
import json
import os
import stat
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath

from .core import Error, Workspace, atomic, digest, now, sha256_bytes
from .platform_runtime import (
    _invalid_windows_component,
    is_alias_stat,
    is_path_alias,
    move_file_no_replace,
    replace_file,
)
from .handoff import commit_handoff, handoff_transaction, prepare_handoff
from .project_card import Projection
from .projects import Projects, page, require_text, validate_pagination

WINDOWS = os.name == 'nt'
_CATEGORIES = {'资料': 'source', '工作': 'work', '成果': 'deliverable'}
IGNORED_DIR_NAMES = frozenset({
    'node_modules', '.git', '.venv', 'venv', '__pycache__', 'dist', 'build', '.next',
    '.nuxt', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.tox', '.turbo', '.cache', 'target',
})


def _ignored_dir(name: str) -> bool:
    return (name.casefold() if WINDOWS else name) in IGNORED_DIR_NAMES


def _hidden(name: str) -> bool:
    return name.startswith(('.', '~$'))


def walk_visible_files(root: Path, *, exclude_dirs=(), exclude_top=(), skip_errors=False):
    """Scan regular files without following symlinks or Windows name surrogates."""
    base = str(root)
    pending = [base]
    while pending:
        directory = pending.pop()
        try:
            # Recheck queued directories in case an entry was replaced after discovery.
            if directory != base and is_path_alias(Path(directory)):
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    if _hidden(entry.name):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        if skip_errors:
                            continue
                        raise
                    if is_alias_stat(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if _ignored_dir(entry.name) or entry.name in exclude_dirs:
                            continue
                        if not (directory == base and entry.name in exclude_top):
                            pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode):
                        yield entry.path, info
        except OSError:
            if not skip_errors:
                raise


def _input_path(value: str) -> PurePosixPath:
    require_text(value, 'Path')
    parts = PurePosixPath(value.replace('\\', '/'))
    if parts.is_absolute() or PureWindowsPath(value).drive or '..' in parts.parts or '\x00' in value:
        raise Error('OUT_OF_ROOT', 'Use a relative path without parent traversal')
    return parts


def _filename(value: str) -> str:
    require_text(value, 'Filename')
    if (not value or _hidden(value) or '/' in value or '\\' in value
            or _invalid_windows_component(value)):
        raise Error('INVALID_ARGUMENT', 'Use one valid, visible filename')
    return value


def _same_directory_entry(source: Path, target: Path) -> bool:
    """Return True when two paths address the same single directory entry."""
    if source == target:
        return True
    try:
        if not os.path.samefile(source.parent, target.parent):
            return False
    except OSError:
        return False
    if source.name == target.name:
        return True
    try:
        names = set(os.listdir(source.parent))
    except OSError:
        return False
    return not (source.name in names and target.name in names)


class Files:
    def __init__(self, w: Workspace):
        self.w = w

    @staticmethod
    def _relative_directories(project: dict, task: dict) -> dict:
        p, d = project['path'], task['directory_name']
        rel = {'project_dir': p, 'sources_dir': f'{p}/资料', 'work_dir': f'{p}/工作/{d}',
               'drafts_dir': f'{p}/工作/{d}/工作稿', 'process_dir': f'{p}/工作/{d}/过程材料',
               'deliverables_dir': f'{p}/成果/{d}', 'memory_dir': f'{p}/记忆'}
        return rel

    def task_directories(self, project: dict, task: dict) -> dict:
        rel = self._relative_directories(project, task)
        return {**rel, 'abs': {key: str(self.w.root / value) for key, value in rel.items()}}

    def _guard_path(self, relative: Path) -> Path:
        return self.w.managed_path(relative)

    def _record(self, path: Path, info: os.stat_result) -> dict:
        return {'path': path.relative_to(self.w.root).as_posix(), 'abs_path': str(path),
                'name': path.name, 'size': info.st_size, 'mtime_ns': info.st_mtime_ns}

    def _walk_files(self, relative: str, *, exclude_versions: bool = False):
        root = self._guard_path(Path(relative))
        if not root.is_dir():
            return
        for path, info in walk_visible_files(root, exclude_dirs=('历史版本',) if exclude_versions else ()):
            yield Path(path), info

    def list_task_files(self, project: dict, task: dict, *, snapshot=None) -> dict:
        dirs = self._relative_directories(project, task)
        if snapshot is not None:
            # Reuse the rows from this same refresh, including unchanged files.
            result = {}
            for key in ('drafts', 'process', 'deliverables'):
                directory = dirs[key + '_dir']
                self._guard_path(Path(directory))
                prefix = directory + '/'
                result[key] = sorted((
                    {'path': rel, 'abs_path': str(self.w.root / rel), 'name': rel.rsplit('/', 1)[-1],
                     'size': row['size'], 'mtime_ns': row['mtime_ns']}
                    for rel, row in snapshot.items()
                    if rel.startswith(prefix) and '/历史版本/' not in rel[len(directory):]
                ), key=lambda item: item['path'])
            return result
        return {key: sorted(
                    (self._record(path, info) for path, info in self._walk_files(
                        dirs[key + '_dir'], exclude_versions=True,
                    )), key=lambda item: item['path'],
                ) for key in ('drafts', 'process', 'deliverables')}

    def _refresh(self, conn, project: dict, task=None, *, snapshot=None) -> dict:
        pid = project['project_id']
        folders = {f"{project['path']}/{name}": category for name, category in _CATEGORIES.items()}
        if task is not None:
            dirs = self._relative_directories(project, task)
            folders = {dirs['sources_dir']: 'source', dirs['work_dir']: 'work',
                       dirs['deliverables_dir']: 'deliverable'}
        prefixes = tuple(folder + '/' for folder in folders)
        old = {row['rel_path']: row for row in conn.execute(
            'SELECT rel_path, mtime_ns, size, sha256 FROM file_snapshots WHERE project_id = ?',
            (pid,),
        ) if task is None or row['rel_path'].startswith(prefixes)}
        changed, count, stamp = 0, 0, now()
        for folder, category in folders.items():
            for path, info in self._walk_files(folder):
                relative = path.relative_to(self.w.root).as_posix()
                before = old.get(relative)
                if before and (before['mtime_ns'], before['size']) == (info.st_mtime_ns, info.st_size):
                    if snapshot is not None:
                        snapshot[relative] = before
                    old.pop(relative)
                    count += 1
                    continue
                try:
                    sha = digest(path)
                except FileNotFoundError:
                    continue
                old.pop(relative, None)
                count += 1
                changed += 1
                if snapshot is not None:
                    snapshot[relative] = {'sha256': sha, 'mtime_ns': info.st_mtime_ns, 'size': info.st_size}
                conn.execute(
                    'INSERT INTO file_snapshots(project_id, rel_path, mtime_ns, size, sha256, '
                    'category, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, rel_path) DO UPDATE SET mtime_ns = excluded.mtime_ns, '
                    'size = excluded.size, sha256 = excluded.sha256, category = excluded.category, '
                    'seen_at = excluded.seen_at',
                    (pid, relative, info.st_mtime_ns, info.st_size, sha, category, stamp),
                )
        conn.executemany('DELETE FROM file_snapshots WHERE project_id = ? AND rel_path = ?',
                         ((pid, relative) for relative in old))
        return {'project_id': pid, 'files': count, 'updated': changed + len(old)}

    def refresh_project_snapshots(self, project_id: str) -> dict:
        with self.w.db().connect(write=True) as conn:
            return self._refresh(conn, Projects(self.w)._get(conn, project_id))

    def _task(self, conn, project_id: str, task_id: str) -> dict:
        from .tasks import Tasks

        task = Tasks(self.w)._get(conn, task_id)
        if task['project_id'] != project_id:
            raise Error('INVALID_SCOPE', 'Task does not belong to this project')
        return task

    def _current(self, conn, project: dict, task: dict) -> dict:
        dirs = self._relative_directories(project, task)
        prefixes = tuple(dirs[key] + '/' for key in ('sources_dir', 'work_dir', 'deliverables_dir'))
        return {row['rel_path']: row for row in conn.execute(
            'SELECT rel_path, sha256, mtime_ns, size FROM file_snapshots WHERE project_id = ?',
            (project['project_id'],),
        ) if row['rel_path'].startswith(prefixes)}

    def _checkpoint(self, conn, project: dict, task: dict) -> dict:
        current = {}
        refresh = self._refresh(conn, project, task, snapshot=current)
        return self._save_baseline(conn, project, task, current=current, check_existing=not refresh['updated'])

    def _save_baseline(self, conn, project: dict, task: dict, *, current=None, check_existing=False) -> dict:
        if current is None:
            current = self._current(conn, project, task)
        tid = task['task_id']
        # A prior context lookup can refresh file_snapshots without advancing this task.
        # Compare the actual baseline before eliding a no-op delete and reinsert.
        if check_existing:
            previous = {row['rel_path']: (row['sha256'], row['mtime_ns']) for row in conn.execute(
                'SELECT rel_path, sha256, mtime_ns FROM task_file_baselines WHERE task_id=?', (tid,))}
            if previous == {name: (row['sha256'], row['mtime_ns']) for name, row in current.items()}:
                return current
        conn.execute('DELETE FROM task_file_baselines WHERE task_id = ?', (tid,))
        conn.executemany(
            'INSERT INTO task_file_baselines(task_id, rel_path, sha256, mtime_ns) VALUES (?, ?, ?, ?)',
            ((tid, relative, row['sha256'], row['mtime_ns']) for relative, row in current.items()),
        )
        return current

    def save_task_baseline(self, task_id: str, project_id: str) -> None:
        with self.w.db().connect(write=True) as conn:
            project = Projects(self.w)._get(conn, project_id)
            task = self._task(conn, project_id, task_id)
            self._checkpoint(conn, project, task)

    def diff_task_baseline(self, task_id: str, project_id: str) -> list[dict]:
        return self.diff_with_snapshot(task_id, project_id)[0]

    def diff_with_snapshot(self, task_id: str, project_id: str) -> tuple[list[dict], dict]:
        with self.w.db().connect(write=True) as conn:
            project = Projects(self.w)._get(conn, project_id)
            task = self._task(conn, project_id, task_id)
            self._refresh(conn, project)
            current = self._current(conn, project, task)
            baseline = {}
            project_prefix = project['path'] + '/'
            for row in conn.execute(
                'SELECT rel_path, sha256 FROM task_file_baselines WHERE task_id = ?', (task_id,),
            ):
                path = row['rel_path']
                if path not in current and path.startswith(project_prefix):
                    # Match _refresh's scan roots. A migrated project prefix or
                    # the filename itself may legitimately be named "build".
                    category, _, relative = path[len(project_prefix):].partition('/')
                    if category in _CATEGORIES and any(_ignored_dir(part) for part in relative.split('/')[:-1]):
                        continue
                baseline[path] = row['sha256']
        changes = []
        for path in sorted(current.keys() | baseline.keys()):
            if path not in current:
                change = 'deleted'
            elif path not in baseline:
                change = 'added'
            elif current[path]['sha256'] != baseline[path]:
                change = 'modified'
            else:
                continue
            changes.append({'path': path, 'change': change})
        return changes, current

    def _history_target(self, project_path: str, target: Path, file_hash: str) -> Path:
        rel = target.relative_to(self.w.root / project_path)
        timestamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        stem = f'{rel.stem}_{timestamp}_{file_hash[:10]}'
        history = Path(project_path) / '.history' / rel.parent / f'{stem}{rel.suffix}'
        return self._guard_path(history)

    def archive_existing(self, project_path: str, target_path: Path) -> str | None:
        target_path = self._guard_path(target_path.relative_to(self.w.root))
        if not target_path.is_file():
            return None
        file_hash = digest(target_path)
        archived = self._history_target(project_path, target_path, file_hash)
        atomic(archived, target_path, expected_hash=file_hash)
        return archived.relative_to(self.w.root).as_posix()

    def _path(self, project: dict, value: str, task: dict | None, *, bare_draft=True) -> Path:
        raw = _input_path(value)
        if raw.parts[:1] == ('项目',):
            relative = Path(raw.as_posix())
        elif bare_draft and task is not None and len(raw.parts) == 1 and raw.parts[0] not in (
            '资料', '工作', '成果', '记忆', '.history', '.workspace',
        ):
            drafts = self._relative_directories(project, task)['drafts_dir']
            relative = Path(drafts, raw.as_posix())
        else:
            relative = Path(project['path'], raw.as_posix())
        if not relative.is_relative_to(project['path']):
            raise Error('OUT_OF_ROOT', 'Path is outside the selected project')
        return self._guard_path(relative)

    def _writable(self, project: dict, path: Path, task: dict | None, *, write=False) -> None:
        area = path.relative_to(self.w.root / project['path']).parts
        if len(area) >= 2 and area[0] == '资料':
            return
        if len(area) >= 3 and area[0] == '工作':
            if task is not None and area[1] == task['directory_name']:
                return
            if task is None and not write:
                return
            if task is None:
                with self.w.db().connect() as conn:
                    known = conn.execute('SELECT 1 FROM tasks WHERE project_id = ? AND directory_name = ?',
                                         (project['project_id'], area[1])).fetchone()
                if known:
                    return
        raise Error('INVALID_SCOPE', 'Use project sources or task work; publish outputs and manage memory separately')

    def _project_task(self, project_id: str, task_id: str | None) -> tuple[dict, dict | None]:
        with self.w.db().connect() as conn:
            project = Projects(self.w)._get(conn, project_id)
            task = self._task(conn, project_id, task_id) if task_id is not None else None
        return project, task

    @staticmethod
    def _target_hash(path: Path) -> str | None:
        try:
            return digest(path) if path.is_file() else None
        except FileNotFoundError:
            return None

    def _finish_publication(self, conn, payload: dict) -> dict:
        """Commit a publication only while the live target still has its intended bytes."""
        target = self._guard_path(Path(payload['target_path']))
        if self._target_hash(target) != payload['file_hash']:
            raise Error('CONFLICT', 'Published file changed before its ledger commit')
        previous_ids = list(payload.get('previous_pub_ids') or ())
        if payload.get('previous_pub_id') and payload['previous_pub_id'] not in previous_ids:
            previous_ids.append(payload['previous_pub_id'])
        for previous_id in previous_ids:
            conn.execute('UPDATE publications SET archived_path = ? WHERE pub_id = ? AND archived_path IS NULL',
                         (payload.get('archived_path'), previous_id))
        stamp = payload['published_at']
        conn.execute(
            'INSERT INTO publications(pub_id, task_id, project_id, source_path, target_path, '
            'file_hash, archived_path, note, sent_to, sent_at, published_at) '
            'VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)',
            (payload['pub_id'], payload['task_id'], payload['project_id'], payload['source_path'],
             payload['target_path'], payload['file_hash'], payload['note'], payload['sent_to'],
             stamp if payload['sent_to'] else None, stamp),
        )
        conn.execute('DELETE FROM publication_intents WHERE pub_id = ?', (payload['pub_id'],))
        project = Projects(self.w)._get(conn, payload['project_id'])
        task = self._task(conn, payload['project_id'], payload['task_id'])
        self._checkpoint(conn, project, task)
        return self.w.db().row_to_publication(conn.execute(
            'SELECT * FROM publications WHERE pub_id = ?', (payload['pub_id'],),
        ).fetchone())

    def _commit_publication(self, payload):
        with handoff_transaction(self.w) as (conn, projection):
            result = self._finish_publication(conn, payload)
            projection.result = result
            if 'handoff' in payload:
                raise Error('CONFLICT', '旧交稿缺少任务版本，无法安全地自动确认。')
            if plan := payload.get('handoff_plan'):
                project = Projects(self.w)._get(conn, payload['project_id'])
                commit_handoff(conn, projection, project, payload['task_id'], plan, replay=True)
            return result

    def _recover_publications_locked(self, reader) -> list[dict]:
        pending = []
        db = self.w.db()
        rows = reader.execute('SELECT * FROM publication_intents ORDER BY created_at').fetchall()
        for row in rows:
            payload = None
            try:
                payload = json.loads(row['payload_json'])
                if any(payload[key] != row[key] for key in ('pub_id', 'project_id', 'task_id')):
                    raise Error('INVALID_DATA', 'Publication intent identity mismatch')
                if not isinstance(payload['file_hash'], str) or not payload['file_hash']:
                    raise Error('INVALID_DATA', 'Missing publication hash')
                target = self._guard_path(Path(payload['target_path']))
                actual = self._target_hash(target)
                if actual == payload['file_hash']:
                    self._commit_publication(payload)
                elif actual == payload['old_hash']:
                    # The process stopped before replacing the live target.
                    with db.connect(write=True) as conn:
                        conn.execute('DELETE FROM publication_intents WHERE pub_id = ?', (row['pub_id'],))
                else:
                    pending.append({'pub_id': row['pub_id'], 'target_path': payload['target_path'],
                                    'expected_hash': payload['file_hash'], 'state': 'target_changed_or_missing',
                                    'error': 'Live target differs from both recorded versions'})
            except Exception as exc:
                # Preserve the intent for diagnosis. The per-row transaction has
                # rolled back any partial ledger or checkpoint changes.
                pending.append({'pub_id': row['pub_id'], 'state': 'recovery_failed',
                                'target_path': payload.get('target_path') if isinstance(payload, dict) else None,
                                'error': f'{type(exc).__name__}: {exc}'})
        return pending

    def recover_locked(self) -> list[dict]:
        with self.w.db().connect() as reader:
            return self._recover_publications_locked(reader)

    def _recover_publications(self) -> list[dict]:
        """Finalize crash-interrupted publications without rewriting business bytes."""
        with self.w.lock('workspace'):
            return self.recover_locked()

    def publish(self, project_id: str, task_id: str, source: str, name: str | None = None,
                note: str = '', sent_to: str = '', *, handoff_note=None, decisions=None,
                confirm_handoff=False, confirm_decisions=None) -> dict:
        require_text(note, 'Note')
        require_text(sent_to, 'Recipient')
        db = self.w.db()
        archive, replacing = None, False
        target = file_hash = None
        old_hash = None
        created_archive, pub_id = None, 'PUB-' + uuid.uuid4().hex[:12]
        # Keep a single autocommit reader open through both independent WAL commits.
        with self.w.lock('workspace'), db.connect() as reader:
            pending = self._recover_publications_locked(reader)
            try:
                # Commit a compact intent before replacing the live file. If the
                # process dies, list/publish can finish the ledger from this row.
                project = Projects(self.w)._get(reader, project_id)
                task = self._task(reader, project_id, task_id)
                dirs = self._relative_directories(project, task)
                source_path = self._path(project, source, task)
                if not any(source_path.is_relative_to(self.w.root / dirs[key])
                           for key in ('drafts_dir', 'process_dir')):
                    raise Error('INVALID_SCOPE', 'Publication source must be in the task drafts or process folder')
                if not source_path.is_file():
                    raise Error('NOT_FOUND', 'Publication source file does not exist')
                target_name = _filename(source_path.name if name is None or name == '' else name)
                target = self._guard_path(Path(dirs['deliverables_dir'], target_name))
                target_relative = target.relative_to(self.w.root).as_posix()
                if any(item.get('target_path') == target_relative for item in pending):
                    raise Error('CONFLICT', 'Resolve the interrupted publication for this target first')
                stamp = now()
                plan = None
                if (handoff_note is not None or decisions is not None or confirm_handoff is not False
                        or confirm_decisions is not None):
                    plan = prepare_handoff(self.w, reader, Projection(self.w), project, task, stamp,
                                           handoff_note=handoff_note, decisions=decisions, publication=(pub_id, note),
                                           confirm_handoff=confirm_handoff, confirm_decisions=confirm_decisions)
                file_hash = digest(source_path)
                archived_path, previous_pub_ids = None, []
                if target.exists():
                    if not target.is_file():
                        raise Error('CONFLICT', 'Publication target is not a regular file')
                    old_hash = digest(target)
                    if old_hash != file_hash:
                        relative = Path(dirs['deliverables_dir'], '历史版本',
                                        f'{target.stem}_{old_hash[:12]}{target.suffix}')
                        archive = self._guard_path(relative)
                        if archive.exists():
                            if not archive.is_file() or digest(archive) != old_hash:
                                raise Error('CONFLICT', 'Publication archive already contains different bytes')
                        else:
                            atomic(archive, target, sync=True, expected_hash=old_hash)
                            created_archive = archive
                        archived_path = relative.as_posix()
                        for row in reader.execute(
                            'SELECT pub_id, target_path FROM publications '
                            'WHERE project_id = ? AND file_hash = ? AND archived_path IS NULL '
                            'ORDER BY published_at DESC, rowid DESC',
                            (project_id, old_hash),
                        ):
                            candidate = self.w.root / row['target_path']
                            if row['target_path'] == target_relative:
                                previous_pub_ids.append(row['pub_id'])
                                continue
                            try:
                                if os.path.samefile(candidate, target) and _same_directory_entry(candidate, target):
                                    previous_pub_ids.append(row['pub_id'])
                            except OSError:
                                pass
                payload = {'pub_id': pub_id, 'task_id': task_id, 'project_id': project_id,
                           'source_path': source_path.relative_to(self.w.root).as_posix(),
                           'target_path': target_relative,
                           'file_hash': file_hash, 'old_hash': old_hash, 'archived_path': archived_path,
                           'previous_pub_ids': previous_pub_ids, 'note': note, 'sent_to': sent_to,
                           'published_at': stamp}
                if plan:
                    payload['handoff_plan'] = plan
                with db.connect(write=True) as conn:
                    conn.execute(
                        'INSERT INTO publication_intents(pub_id, project_id, task_id, payload_json, created_at) '
                        'VALUES (?, ?, ?, ?, ?)',
                        (pub_id, project_id, task_id, json.dumps(payload, ensure_ascii=False), stamp),
                    )
                if old_hash != file_hash:
                    if self._target_hash(target) != old_hash:
                        raise Error('CONFLICT', 'Publication target changed before replacement')
                    replacing = True
                    atomic(target, source_path, sync=True, expected_hash=file_hash)
                result = self._commit_publication(payload)
            except BaseException:
                # A signal can land after COMMIT, including during Markdown projection.
                # Only compensate if this publication never reached the ledger.
                if reader.execute('SELECT 1 FROM publications WHERE pub_id=?', (pub_id,)).fetchone():
                    raise
                # Ordinary exceptions are compensated immediately. A hard process
                # exit skips this block and is handled by _recover_publications().
                # atomic() can fail after replacement during directory fsync.
                current = self._target_hash(target) if replacing else old_hash
                if replacing and current == file_hash:
                    try:
                        if old_hash is None:
                            target.unlink(missing_ok=True)
                        else:
                            atomic(target, archive, sync=True, expected_hash=old_hash)
                    except (OSError, Error):
                        pass
                    current = self._target_hash(target)
                if current == old_hash:
                    with db.connect(write=True) as conn:
                        conn.execute('DELETE FROM publication_intents WHERE pub_id = ?', (pub_id,))
                    if created_archive is not None:
                        created_archive.unlink(missing_ok=True)
                raise
        return result

    def record_sent(self, project_id: str, *, pub_id: str | None = None, name: str | None = None,
                    sent_to: str = '', task_id: str | None = None) -> dict:
        if pub_id is None and name is None:
            raise Error('INVALID_ARGUMENT', 'Provide a publication ID or name')
        require_text(sent_to, 'Recipient')
        self._recover_publications()
        db = self.w.db()
        with self.w.lock('workspace'), db.connect(write=True) as conn:
            filters, args = ['project_id = ?'], [project_id]
            if pub_id is not None:
                filters.append('pub_id = ?')
                args.append(pub_id)
            else:
                suffix = '/' + _filename(name)
                filters.append('substr(target_path, -?) = ?')
                args.extend((len(suffix), suffix))
            if task_id is not None:
                filters.append('task_id = ?')
                args.append(task_id)
            where = ' AND '.join(filters)
            row = conn.execute(f'SELECT pub_id FROM publications WHERE {where} '
                               'ORDER BY published_at DESC, rowid DESC LIMIT 1', args).fetchone()
            if not row:
                raise Error('NOT_FOUND', 'Publication does not exist')
            pub_id = row['pub_id']
            conn.execute('UPDATE publications SET sent_to = ?, sent_at = ? WHERE pub_id = ?',
                         (sent_to, now(), pub_id))
            return db.row_to_publication(conn.execute(
                'SELECT * FROM publications WHERE pub_id = ?', (pub_id,),
            ).fetchone())

    def list_publications(self, project_id: str, task_id: str | None = None,
                          limit: int = 20, offset: int = 0) -> dict:
        validate_pagination(limit, offset)
        where, args = 'project_id = ?', (project_id,)
        if task_id is not None:
            where += ' AND task_id = ?'
            args += (task_id,)
        pending = self._recover_publications()
        db = self.w.db()
        with db.connect() as conn:
            conn.execute('BEGIN')
            total = conn.execute(f'SELECT COUNT(*) FROM publications WHERE {where}', args).fetchone()[0]
            items = []
            if offset < total:
                items = [db.row_to_publication(row) for row in conn.execute(
                    f'SELECT * FROM publications WHERE {where} '
                    'ORDER BY published_at DESC, rowid DESC LIMIT ? OFFSET ?', (*args, limit, offset),
                )]
            paths = {item['target_path'] for item in items}
            snapshots = {}
            if paths:
                placeholders = ','.join('?' for _ in paths)
                snapshots = {row['rel_path']: row for row in conn.execute(
                    f'SELECT rel_path, mtime_ns, size, sha256 FROM file_snapshots '
                    f'WHERE project_id=? AND rel_path IN ({placeholders})', (project_id, *paths),
                )}
        live = {}
        for item in items:
            relative = item['target_path']
            if relative not in live:
                cached = snapshots.get(relative)
                try:
                    path = self._guard_path(Path(relative))
                    info = path.stat()
                    if (cached and stat.S_ISREG(info.st_mode)
                            and (cached['mtime_ns'], cached['size']) == (info.st_mtime_ns, info.st_size)):
                        live[relative] = cached['sha256']
                    else:
                        live[relative] = self._target_hash(path)
                except (FileNotFoundError, NotADirectoryError, Error):
                    # A displaced or aliased target is no longer a managed live file.
                    live[relative] = None
            live_hash = live[relative]
            item['live_exists'] = live_hash is not None
            item['live_matches'] = live_hash == item['file_hash']
        result = page(items, limit, offset, total=total)
        if pending:
            result['pending_recovery'] = pending
        return result

    def write_file(self, project_id: str, path: str, content_bytes: bytes, *,
                   task_id: str | None = None, expected_hash: str | None = None) -> dict:
        if not isinstance(content_bytes, bytes):
            raise Error('INVALID_ARGUMENT', 'File content must be bytes')
        if expected_hash is not None:
            require_text(expected_hash, 'Expected hash')
        with self.w.lock('workspace'):
            project, task = self._project_task(project_id, task_id)
            target = self._path(project, path, task)
            self._writable(project, target, task, write=True)
            if target.exists() and not target.is_file():
                raise Error('CONFLICT', 'Write target is not a regular file')
            if expected_hash is not None:
                actual = digest(target) if target.is_file() else None
                if actual != expected_hash:
                    raise Error('CONFLICT', 'File changed or no longer exists')
            archived = self.archive_existing(project['path'], target)
            atomic(target, content_bytes)
        return {'path': target.relative_to(self.w.root).as_posix(), 'abs_path': str(target),
                'sha256': sha256_bytes(content_bytes), 'size': len(content_bytes),
                'archived_path': archived}

    def list_dir(self, project_id: str, path: str = '', task_id: str | None = None,
                 limit: int = 100, offset: int = 0) -> dict:
        validate_pagination(limit, offset)
        project, task = self._project_task(project_id, task_id)
        folder = self._path(project, path, task, bare_draft=False)
        if not folder.is_dir():
            raise Error('NOT_FOUND', 'Directory does not exist')
        items, total = [], 0
        # Stream directory entries instead of materializing an unbounded sorted
        # list. Filesystem enumeration order is stable for an unchanged folder.
        with os.scandir(folder) as entries:
            for entry in entries:
                child = Path(entry.path)
                if is_path_alias(child):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    continue
                if total >= offset and len(items) < limit:
                    items.append({**self._record(child, info),
                                  'type': 'directory' if stat.S_ISDIR(info.st_mode) else 'file'})
                total += 1
        result = page(items, limit, offset, total=total)
        return {'path': folder.relative_to(self.w.root).as_posix(), 'abs_path': str(folder),
                **result}

    def move_file(self, project_id: str, path: str, destination: str,
                  task_id: str | None = None) -> dict:
        with self.w.lock('workspace'):
            project, task = self._project_task(project_id, task_id)
            source, target = (self._path(project, value, task) for value in (path, destination))
            for entry in (source, target):
                self._writable(project, entry, task)
            if not source.is_file():
                raise Error('NOT_FOUND', 'Source file does not exist')
            recovered = False
            if target.exists():
                if (
                    source.is_file()
                    and os.path.samefile(source, target)
                    and not _same_directory_entry(source, target)
                    and source.stat().st_nlink >= 2
                ):
                    # Recover an interrupted portable link+unlink move across
                    # two distinct directory entries. Never unlink when both
                    # paths address the same entry (exact or case-only alias).
                    source.unlink()
                    recovered = True
                else:
                    raise Error('CONFLICT', 'Destination already exists')
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    move_file_no_replace(source, target)
                except FileExistsError:
                    raise Error('CONFLICT', 'Destination appeared during move') from None
        result = {'from': source.relative_to(self.w.root).as_posix(),
                  'to': target.relative_to(self.w.root).as_posix()}
        if recovered:
            result['recovered'] = True
        return result

    def delete_file(self, project_id: str, path: str, task_id: str | None = None) -> dict:
        with self.w.lock('workspace'):
            project, task = self._project_task(project_id, task_id)
            target = self._path(project, path, task)
            self._writable(project, target, task)
            if not target.is_file():
                raise Error('NOT_FOUND', 'File does not exist')
            archived = self._history_target(project['path'], target, digest(target))
            archived.parent.mkdir(parents=True, exist_ok=True)
            replace_file(target, archived)
        return {'deleted_path': target.relative_to(self.w.root).as_posix(),
                'archived_path': archived.relative_to(self.w.root).as_posix()}
