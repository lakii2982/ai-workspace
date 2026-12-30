"""Workspace health checks and verified, portable tar backups."""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath

from .core import Error, Workspace, digest, load_json
from .files import Files
from .platform_runtime import is_path_alias, open_shared_read, replace_directory, replace_file

MAX_MEMBERS = 50_000
MAX_FILE_BYTES = 4 * 1024**3
MAX_TOTAL_BYTES = 16 * 1024**3
# Restore and doctor load the manifest and workspace config into memory in full.
MAX_MANIFEST_BYTES = MAX_CONFIG_BYTES = 200 * 1024**2
_MANIFEST = 'BACKUP_MANIFEST.json'
_DB_SIDE_CARS = {'.workspace/aiws.sqlite-wal', '.workspace/aiws.sqlite-shm',
                 '.workspace/aiws.sqlite-journal'}
_WORKSPACE_EXCLUDED = {'.workspace/backups', '.workspace/locks'}


def _stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')


def _tree(path: Path, *, exclude):
    if exclude(path):
        return
    if is_path_alias(path):
        raise Error('OUT_OF_ROOT', 'Backup refuses symbolic links and junctions')
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        yield path
        for child in sorted(path.iterdir()):
            yield from _tree(child, exclude=exclude)
    elif stat.S_ISREG(mode):
        yield path
    else:
        raise Error('INVALID_DATA', 'Backup requires ordinary files and directories')


class _HashReader:
    def __init__(self, stream):
        self.stream = stream
        self.hash = hashlib.sha256()

    def read(self, size: int) -> bytes:
        data = self.stream.read(size)
        self.hash.update(data)
        return data


def _write_archive(target: Path, sources, *, metadata_only: bool | None = None) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    files = {}
    with tempfile.TemporaryDirectory(prefix='.aiws-backup-', dir=target.parent) as stage:
        temp = Path(stage) / 'archive.tar.gz'
        with tarfile.open(temp, 'w:gz', dereference=True) as archive:
            for name, path in sources:
                if is_path_alias(path):
                    raise Error('OUT_OF_ROOT', 'Backup refuses symbolic links and junctions')
                info = archive.gettarinfo(str(path), arcname=name)
                if info.isdir():
                    archive.addfile(info)
                elif info.isfile():
                    with open_shared_read(path) as stream:
                        reader = _HashReader(stream)
                        archive.addfile(info, reader)
                    files[name] = reader.hash.hexdigest()
                else:
                    raise Error('INVALID_DATA', 'Backup requires ordinary files and directories')
            if metadata_only is not None:
                content = json.dumps({'schema_version': 2, 'metadata_only': metadata_only,
                                      'files': files}, ensure_ascii=False).encode('utf-8')
                entry = tarfile.TarInfo(_MANIFEST)
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
        replace_file(temp, target)
    return files


def _member_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or path.as_posix() != name
            or '..' in path.parts or '\\' in name or '\x00' in name
            or any(PureWindowsPath(part).drive for part in path.parts)):
        raise Error('OUT_OF_ROOT', 'Unsafe backup member path')
    return path


def _register_member(known: dict, path: PurePosixPath, directory: bool) -> None:
    for parent in reversed(path.parents[:-1]):
        name = parent.as_posix()
        key = unicodedata.normalize('NFC', name).casefold()
        previous = known.setdefault(key, (name, True, False))
        if previous[:2] != (name, True):
            raise Error('INVALID_DATA', 'Conflicting or case-duplicate backup members')
    name = path.as_posix()
    key = unicodedata.normalize('NFC', name).casefold()
    previous = known.get(key)
    if previous is not None and previous != (name, True, False):
        raise Error('INVALID_DATA', 'Duplicate or conflicting backup member')
    if previous is not None and not directory:
        raise Error('INVALID_DATA', 'Backup file conflicts with a directory')
    known[key] = (name, directory, True)


class Maintenance:
    def __init__(self, w: Workspace):
        self.w = w

    def doctor(self, fast=False) -> dict:
        if type(fast) is not bool:
            raise Error('INVALID_ARGUMENT', 'Fast mode must be a boolean')
        result = {'healthy': False, 'schema_version': None, 'sqlite': 'unavailable',
                  'projects': 0, 'tasks': 0, 'missing_paths': [],
                  'mode': 'fast' if fast else 'full'}
        try:
            config = load_json(self.w.path('.workspace/config.json'))
            result['schema_version'] = config.get('schema_version')
            if result['schema_version'] != 2:
                return result
            db = self.w.db()
            with db.connect() as conn:
                errors = [row[0] for row in conn.execute('PRAGMA integrity_check')]
                result['sqlite'] = '\n'.join(errors)
                if errors != ['ok']:
                    return result
                version = conn.execute('PRAGMA user_version').fetchone()[0]
                if version != 2:
                    result['error'] = f'Unsupported SQLite user_version: {version}'
                    return result
                projects = {row['project_id']: db.row_to_project(row)
                            for row in conn.execute('SELECT * FROM projects ORDER BY project_id')}
                tasks = [db.row_to_task(row) for row in conn.execute('SELECT * FROM tasks ORDER BY task_id')]
            files = Files(self.w)
            missing = set()
            for project in projects.values():
                path = project['path']
                if not files._guard_path(Path(path)).is_dir():
                    missing.add(path)
                elif not fast:
                    files.refresh_project_snapshots(project['project_id'])
            for task in tasks:
                if task['status'] == 'cancelled':
                    continue
                project = projects[task['project_id']]
                dirs = files.task_directories(project, task)
                for key in ('work_dir', 'drafts_dir', 'process_dir', 'deliverables_dir'):
                    if not files._guard_path(Path(dirs[key])).is_dir():
                        missing.add(dirs[key])
            result.update(projects=len(projects), tasks=len(tasks), missing_paths=sorted(missing),
                          healthy=result['schema_version'] == 2 and not missing)
        except (Error, OSError, sqlite3.Error, KeyError) as exc:
            result['error'] = str(exc)
        return result

    def _backup_sources(self, metadata_only: bool):
        exclusions = _WORKSPACE_EXCLUDED | _DB_SIDE_CARS
        if metadata_only:
            exclusions.update({'.workspace/next-office', '.workspace/index', '.workspace/gate.lock'})

        def exclude(path: Path) -> bool:
            rel = path.relative_to(self.w.root)
            if rel.as_posix() in exclusions:
                return True
            if metadata_only:
                return (path.name == '.history'
                        or (rel.parts[:2] == ('.workspace', 'migrations')
                            and path.name.endswith('.tar.gz')))
            return bool({'.venv', '__pycache__', '.pytest_cache'}.intersection(rel.parts))

        if not metadata_only:
            for folder in sorted(self.w.root.iterdir()):
                yield from _tree(folder, exclude=exclude)
            return
        yield from _tree(self.w.state, exclude=exclude)
        yield from _tree(self.w.root / '模板', exclude=exclude)
        yield from _tree(self.w.root / '记忆', exclude=exclude)

        def memories(folder: Path):
            if is_path_alias(folder):
                raise Error('OUT_OF_ROOT', 'Backup refuses symbolic links and junctions')
            if folder.name == '记忆':
                yield from _tree(folder, exclude=exclude)
                return
            if folder.name in ('资料', '工作', '成果', '.history') or exclude(folder):
                return
            for child in sorted(folder.iterdir()):
                if child.is_dir() or is_path_alias(child):
                    yield from memories(child)

        projects = self.w.root / '项目'
        if projects.is_dir() or is_path_alias(projects):
            yield from memories(projects)

    def backup(self, *, metadata_only=False) -> dict:
        if type(metadata_only) is not bool:
            raise Error('INVALID_ARGUMENT', 'Metadata-only mode must be a boolean')
        Files(self.w)._guard_path(Path('.workspace/backups'))
        with self.w.lock('workspace'):
            target = self.w.path(f'.workspace/backups/backup-{_stamp()}.tar.gz')
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.aiws-db-', dir=target.parent) as temp:
                snapshot = Path(temp) / 'aiws.sqlite'
                with self.w.db().connect() as conn:
                    conn.execute('VACUUM INTO ?', (str(snapshot),))

                def sources():
                    for path in self._backup_sources(metadata_only):
                        name = path.relative_to(self.w.root).as_posix()
                        if name.casefold() == _MANIFEST.casefold():
                            raise Error('CONFLICT', 'Workspace already contains BACKUP_MANIFEST.json')
                        yield name, snapshot if path == self.w.db_path else path

                files = _write_archive(target, sources(), metadata_only=metadata_only)
            return {'path': str(target), 'sha256': digest(target), 'files': len(files),
                    'metadata_only': metadata_only}

    def _extract(self, archive, workspace: Workspace) -> dict:
        known, hashes = {}, {}
        manifest = None
        total = 0
        with tarfile.open(archive, 'r:gz') as tar:
            for count, member in enumerate(tar, start=1):
                if count > MAX_MEMBERS:
                    raise Error('INVALID_DATA', 'Backup exceeds the member limit')
                if not (member.isfile() or member.isdir()) or member.issparse():
                    raise Error('OUT_OF_ROOT', 'Backup refuses filesystem aliases and special members')
                if member.size < 0 or member.size > MAX_FILE_BYTES:
                    raise Error('INVALID_DATA', 'Backup exceeds the per-file limit')
                if member.size > MAX_CONFIG_BYTES and member.name.casefold() == '.workspace/config.json':
                    raise Error('INVALID_DATA', 'Backup exceeds the workspace config size limit')
                total += member.size
                if total > MAX_TOTAL_BYTES:
                    raise Error('INVALID_DATA', 'Backup exceeds the total size limit')
                relative = _member_path(member.name)
                _register_member(known, relative, member.isdir())
                path = workspace.path(relative.as_posix())
                if member.name == _MANIFEST:
                    if not member.isfile():
                        raise Error('INVALID_DATA', 'Backup manifest must be a file')
                    if member.size > MAX_MANIFEST_BYTES:
                        raise Error('INVALID_DATA', 'Backup exceeds the manifest size limit')
                    with tar.extractfile(member) as src:
                        manifest = json.load(src)
                elif member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(member) as src, path.open('xb') as dest:
                        reader = _HashReader(src)
                        shutil.copyfileobj(reader, dest, length=1024 * 1024)
                        hashes[member.name] = reader.hash.hexdigest()
        if (not isinstance(manifest, dict) or manifest.get('schema_version') not in (1, 2)
                or manifest.get('files') != hashes):
            raise Error('INVALID_DATA', 'Backup manifest or file hashes do not match')
        return manifest

    def _restore_metadata_dirs(self, workspace: Workspace) -> None:
        files = Files(workspace)
        db = workspace.db()
        with db.connect() as conn:
            projects = {row['project_id']: db.row_to_project(row)
                        for row in conn.execute('SELECT * FROM projects')}
            for project in projects.values():
                for folder in ('资料', '工作', '成果', '记忆'):
                    workspace.path(Path(project['path'], folder)).mkdir(parents=True, exist_ok=True)
            for row in conn.execute('SELECT * FROM tasks'):
                dirs = files.task_directories(projects[row['project_id']], db.row_to_task(row))
                for key in ('drafts_dir', 'process_dir', 'deliverables_dir'):
                    workspace.path(dirs[key]).mkdir(parents=True, exist_ok=True)

    def restore(self, archive, destination) -> dict:
        target = Path(destination).expanduser().absolute()
        if target.exists() or is_path_alias(target):
            raise Error('CONFLICT', 'Restore requires a new destination directory')
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.aiws-restore-', dir=target.parent) as temp:
            staged = Workspace(Path(temp) / 'workspace')
            staged.root.mkdir()
            try:
                manifest = self._extract(archive, staged)
                if manifest.get('metadata_only') is True:
                    self._restore_metadata_dirs(staged)
                health = Maintenance(staged).doctor(fast=False)
            except (OSError, EOFError, ValueError, tarfile.TarError, sqlite3.Error) as exc:
                raise Error('INVALID_DATA', 'Cannot read or verify the backup') from exc
            if not health['healthy']:
                raise Error('INVALID_DATA', 'Restored workspace failed doctor')
            if target.exists() or is_path_alias(target):
                raise Error('CONFLICT', 'Restore requires a new destination directory')
            replace_directory(staged.root, target)
        return {'workspace': str(Workspace(target).root), 'health': health,
                'metadata_only': manifest.get('metadata_only', False)}
