"""Core workspace primitives, path safety, atomic writes, and v2 lifecycle."""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import stat
import unicodedata
import uuid
from pathlib import Path

from .platform_runtime import (
    comparison_path,
    file_lock,
    invalid_windows_component,
    is_path_alias,
    open_shared_read,
    read_shared_bytes,
    read_utf8,
    replace_file,
    resolve_path,
    windows_reserved_name,
)

SCHEMA_VERSION = 2
_PID = re.compile(r'PRJ-[0-9]+\Z')
_JID = re.compile(r'JOB-[0-9]+\Z')
WORKSPACE_DIRS = (
    '项目',
    '公共资料',
    '模板',
    '记忆',
    '.workspace',
    '.workspace/locks',
    '.workspace/backups',
    '.workspace/migrations',
)


class Error(Exception):
    """Structured domain error raised across AIWS core, CLI, and MCP."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def now() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return dt.datetime.now(dt.timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def digest(path: str | Path) -> str:
    """Return the lowercase hex SHA-256 digest of a file using shared reads."""
    with open_shared_read(path) as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def normalize_project_name(name: str) -> str:
    """Validate and NFC-normalize a single-component project name.

    Names are human-facing metadata; the generated directory label sanitizes
    characters Windows cannot store (``:``, ``?`` ...) via ``directory_label``.
    Only path traversal, NUL, and Windows reserved device names are rejected
    on every platform so the same names work on macOS and Windows.
    """
    if not isinstance(name, str):
        raise Error('INVALID_NAME', 'Project name must be one directory component')
    normalized = unicodedata.normalize('NFC', name.strip())
    if (
        not normalized
        or '/' in normalized
        or '\\' in normalized
        or '\x00' in normalized
        or normalized in ('.', '..')
        or windows_reserved_name(normalized)
    ):
        raise Error('INVALID_NAME', 'Project name must be one valid directory component')
    return normalized


def name_key(name: str) -> str:
    """Canonical case-folded NFC lookup key for project names and aliases."""
    return unicodedata.normalize('NFC', name.strip()).casefold()


_UNCHECKED = object()


def atomic(path: str | Path, data: bytes | Path, *, sync: bool = False,
           expected_hash: str | None = None, expected_target: bytes | None | object = _UNCHECKED) -> None:
    """Atomically write bytes or stream a file, checking its version before replacement."""
    import tempfile

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.aiws-', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            if isinstance(data, Path):
                sha = hashlib.sha256()
                with open_shared_read(data) as source:
                    while chunk := source.read(1024 * 1024):
                        stream.write(chunk)
                        sha.update(chunk)
                if expected_hash is not None and sha.hexdigest() != expected_hash:
                    raise Error('CONFLICT', 'Source changed while copying')
            else:
                stream.write(data)
            if sync:
                stream.flush()
                os.fsync(stream.fileno())
        if expected_target is not _UNCHECKED:
            try:
                current = read_shared_bytes(target)
            except FileNotFoundError:
                current = None
            if current != expected_target:
                raise Error('CONFLICT', '目标文件已被修改，已保留手动编辑。')
        replace_file(tmp_name, target)
        if sync and os.name != 'nt':
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def put_json(path: str | Path, value: dict | list, *, sync: bool = True) -> None:
    """Atomically serialize JSON to UTF-8."""
    payload = (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    atomic(path, payload, sync=sync)


def load_json(path: str | Path, *, require_schema: int | None = None) -> dict:
    """Load a JSON object file using shared reads and uniform error codes."""
    target = Path(path)
    try:
        value = json.loads(read_utf8(target).removeprefix('\ufeff'))
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise Error('NOT_FOUND', f'Missing data file: {target.name}') from exc
    except (OSError, ValueError) as exc:
        raise Error('INVALID_DATA', f'Cannot read {target.name}: {type(exc).__name__}') from exc
    if not isinstance(value, dict):
        raise Error('INVALID_DATA', f'Expected JSON object in {target.name}')
    if require_schema is not None and value.get('schema_version') != require_schema:
        raise Error('SCHEMA_UNSUPPORTED', f'Expected schema_version {require_schema} in {target.name}')
    return value


class Workspace:
    """Local v2 workspace root, path guard, process locks, and lifecycle."""

    def __init__(self, root: str | Path):
        self.root = resolve_path(Path(root).expanduser())
        self.state = self.root / '.workspace'
        self.db_path = self.state / 'aiws.sqlite'

    def path(self, relative: str | Path, *, allow_external_read: bool = False) -> Path:
        """Resolve a workspace-relative path safely inside root (unless external read allowed)."""
        rel = Path(relative)
        if rel.anchor or '..' in rel.parts:
            raise Error('OUT_OF_ROOT', 'Use a relative path without parent traversal')
        for part in rel.parts:
            if invalid_windows_component(part):
                raise Error('OUT_OF_ROOT', 'Invalid component in managed path')
        resolved = resolve_path(self.root / rel)
        if resolved.is_relative_to(self.root):
            return resolved
        # Keep the root spelling so downstream relative_to and managed-path checks agree.
        try:
            return self.root / comparison_path(resolved).relative_to(comparison_path(self.root))
        except ValueError:
            if allow_external_read:
                return resolved
            raise Error('OUT_OF_ROOT', 'Path escapes workspace') from None

    def managed_path(self, relative: str | Path) -> Path:
        """Reject aliases, including ones inside the workspace, for mutable managed trees."""
        rel = Path(relative)
        if rel.anchor or '..' in rel.parts:
            raise Error('OUT_OF_ROOT', 'Use a relative path without parent traversal')
        # root is already resolved. With aliases and parent traversal forbidden,
        # each POSIX component needs just one lstat, not another realpath walk.
        target = os.fspath(self.root)
        if is_path_alias(target):
            raise Error('OUT_OF_ROOT', 'Workspace root changed')
        for part in rel.parts:
            if invalid_windows_component(part):
                raise Error('OUT_OF_ROOT', 'Invalid component in managed path')
            target = os.path.join(target, part)
            if is_path_alias(target):
                raise Error('OUT_OF_ROOT', 'Managed paths cannot contain symbolic links or junctions')
        target = Path(target)
        if os.name == 'nt' and self.path(rel) != target:
            raise Error('OUT_OF_ROOT', 'Path resolves outside its assigned location')
        return target

    @contextlib.contextmanager
    def _managed_parent(self, path: Path, *, create=False):
        """Pin every directory component before opening a card or its history."""
        path = self.managed_path(path.relative_to(self.root))
        if os.name == 'nt':
            yield None
            return
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
        parent = os.open(path.anchor, flags)
        try:
            for part in path.parent.parts[1:]:
                try:
                    child = os.open(part, flags, dir_fd=parent)
                except FileNotFoundError:
                    if not create:
                        raise
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(part, dir_fd=parent)
                    child = os.open(part, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            yield parent
        finally:
            os.close(parent)

    @staticmethod
    def _regular_bytes(path, parent):
        if parent is None:
            if not stat.S_ISREG(path.lstat().st_mode) or is_path_alias(path):
                raise Error('OUT_OF_ROOT', 'Expected a regular managed file')
            return read_shared_bytes(path)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Error('OUT_OF_ROOT', 'Expected a regular managed file')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                return stream.read()
        finally:
            os.close(fd)

    def read_managed_bytes(self, path):
        with self._managed_parent(path) as parent:
            return self._regular_bytes(path, parent)

    def write_managed_bytes(self, path, data, *, expected_target):
        """Compare and replace relative to the same pinned directory, including temp cleanup."""
        with self._managed_parent(path, create=True) as parent:
            if parent is None:
                atomic(path, data, expected_target=expected_target)
                return
            temp = '.aiws-' + uuid.uuid4().hex
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                try:
                    current = self._regular_bytes(path, parent)
                except FileNotFoundError:
                    current = None
                if current != expected_target:
                    raise Error('CONFLICT', '目标文件已被修改，已保留手动编辑。')
                os.replace(temp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=parent)

    @contextlib.contextmanager
    def lock(self, key: str):
        """Acquire a cross-process named lock under .workspace/locks."""
        folder = self.path('.workspace/locks')
        if not folder.is_dir():
            folder.mkdir(parents=True, exist_ok=True)
        digest_name = sha256_bytes(key.encode('utf-8'))
        with file_lock(folder / digest_name):
            yield

    def db(self):
        """Return a Database accessor bound to this workspace."""
        from .db import Database

        return Database(self)

    def init(self) -> dict:
        """Initialize a v2 workspace or run forced v1->v2 migration if needed."""
        for relative in WORKSPACE_DIRS:
            self.path(relative).mkdir(parents=True, exist_ok=True)
        with self.lock('workspace'):
            config_path = self.path('.workspace/config.json')
            if config_path.exists():
                config = load_json(config_path)
                version = config.get('schema_version')
                if version == 1:
                    from .migration import Migration

                    report = Migration(self).migrate_v1_to_v2()
                    return {
                        'workspace': str(self.root),
                        'schema_version': SCHEMA_VERSION,
                        'migrated': True,
                        'migration': report,
                    }
                if version != SCHEMA_VERSION:
                    raise Error('SCHEMA_UNSUPPORTED', f'Unsupported workspace schema_version: {version}')
                self.db().initialize()
                return {
                    'workspace': str(self.root),
                    'schema_version': SCHEMA_VERSION,
                    'migrated': False,
                }
            self.db().initialize()
            put_json(
                config_path,
                {'schema_version': SCHEMA_VERSION, 'name': 'AI WorkSpace', 'created_at': now()},
                sync=True,
            )
            return {
                'workspace': str(self.root),
                'schema_version': SCHEMA_VERSION,
                'migrated': False,
            }

    def ensure_ready(self) -> dict:
        """Verify workspace is v2 ready; force one-time v1->v2 migration when v1 detected."""
        config_path = self.path('.workspace/config.json')
        if not config_path.exists():
            raise Error('NOT_FOUND', 'Workspace not initialized; run init first')
        config = load_json(config_path)
        version = config.get('schema_version')
        if version == 1:
            with self.lock('workspace'):
                config = load_json(config_path)
                version = config.get('schema_version')
                if version == 1:
                    from .migration import Migration

                    Migration(self).migrate_v1_to_v2()
                    config = load_json(config_path)
                    version = config.get('schema_version')
        if version != SCHEMA_VERSION:
            raise Error('SCHEMA_UNSUPPORTED', f'Unsupported workspace schema_version: {version}')
        if not self.db_path.is_file():
            raise Error('INVALID_DATA', 'Workspace database aiws.sqlite is missing; run doctor or restore')
        return config
