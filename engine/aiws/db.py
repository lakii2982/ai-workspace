"""Single local SQLite state & search database for AIWS v2."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

from .core import Error

if TYPE_CHECKING:
    from .core import Workspace

DB_USER_VERSION = 2

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL UNIQUE,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    status_note TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    feishu_record_id TEXT,
    feishu_synced_hash TEXT,
    feishu_synced_at TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'in_progress',
    handed_off_at TEXT,
    card_json TEXT,
    directory_name TEXT NOT NULL,
    working_on TEXT NOT NULL DEFAULT '',
    resume_note TEXT NOT NULL DEFAULT '',
    primary_draft TEXT NOT NULL DEFAULT '',
    completed_json TEXT NOT NULL DEFAULT '[]',
    next_steps_json TEXT NOT NULL DEFAULT '[]',
    open_issues_json TEXT NOT NULL DEFAULT '[]',
    decisions_json TEXT NOT NULL DEFAULT '[]',
    acceptance_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    last_agent TEXT NOT NULL DEFAULT 'agent',
    registered_by_id TEXT NULL,
    registered_by_name TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    feishu_record_id TEXT,
    feishu_synced_hash TEXT,
    feishu_synced_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_project_status ON tasks(project_id, status);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_snapshots (
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    category TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (project_id, rel_path)
);

CREATE TABLE IF NOT EXISTS task_file_baselines (
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    PRIMARY KEY (task_id, rel_path)
);

CREATE TABLE IF NOT EXISTS publications (
    pub_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    source_path TEXT NOT NULL,
    target_path TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    archived_path TEXT,
    note TEXT NOT NULL DEFAULT '',
    sent_to TEXT NOT NULL DEFAULT '',
    sent_at TEXT,
    published_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_publications_project ON publications(project_id, published_at DESC);

-- A short-lived, committed intent bridges the unavoidable filesystem/SQLite
-- boundary during publication. It contains no business bytes and is removed
-- when the ledger and task checkpoint commit.
CREATE TABLE IF NOT EXISTS publication_intents (
    pub_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc_files (
    root_key TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    warning TEXT NOT NULL DEFAULT '',
    indexed_at TEXT NOT NULL,
    PRIMARY KEY (root_key, rel_path)
);

CREATE TABLE IF NOT EXISTS doc_chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_key TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    title TEXT NOT NULL,
    locator TEXT NOT NULL,
    text TEXT NOT NULL,
    sha256 TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_doc_chunks_path ON doc_chunks(root_key, rel_path);

CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
    chunk_id UNINDEXED,
    root_key UNINDEXED,
    title,
    text,
    tokenize='unicode61'
);
"""


def _loads_list(raw: str) -> list:
    if raw == '[]':
        return []
    try:
        value = json.loads(raw)
        return value if isinstance(value, list) else []
    except ValueError:
        return []


def _loads_dict(raw: str) -> dict:
    if raw == '{}':
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


class Database:
    """SQLite database accessor with explicit handle cleanup for Windows safety."""

    def __init__(self, workspace: Workspace):
        self.w = workspace
        self.path: Path = workspace.db_path

    @contextlib.contextmanager
    def connect(self, *, write: bool = False):
        """Open a SQLite connection, manage transactions, and always close the handle."""
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.exists():
            raise Error('NOT_FOUND', 'Workspace database aiws.sqlite does not exist')
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('PRAGMA busy_timeout = 30000')
            conn.create_function(
                'AIWS_CASEFOLD', 1,
                lambda value: unicodedata.normalize('NFC', str(value)).casefold(),
                deterministic=True,
            )
            if write:
                mode = conn.execute('PRAGMA journal_mode').fetchone()
                if not mode or str(mode[0]).lower() != 'wal':
                    conn.execute('PRAGMA journal_mode = WAL')
                conn.execute('BEGIN IMMEDIATE')
            yield conn
            if write and conn.in_transaction:
                conn.execute('COMMIT')
        except BaseException:
            if write and conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create all v2 tables, indexes, and initial counters idempotently."""
        with self.connect(write=True) as conn:
            for statement in _SCHEMA_SQL.strip().split(';\n\n'):
                stmt = statement.strip()
                if stmt:
                    conn.execute(stmt)
            conn.execute(f'PRAGMA user_version = {DB_USER_VERSION}')
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('next_project_num', '1')")
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('next_task_num', '1')")

    def next_id(self, conn: sqlite3.Connection, prefix: str, meta_key: str) -> str:
        """Allocate and persist the next sequential identifier inside an active transaction."""
        row = conn.execute('SELECT value FROM meta WHERE key = ?', (meta_key,)).fetchone()
        num = int(row['value']) if row is not None else 1
        conn.execute('INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)', (meta_key, str(num + 1)))
        return f'{prefix}-{num:04d}'

    def row_to_project(self, row: sqlite3.Row | dict) -> dict:
        """Convert a projects row into a public dictionary."""
        data = dict(row)
        rel_path = data['path']
        return {
            'project_id': data['project_id'],
            'name': data['name'],
            'name_key': data['name_key'],
            'path': rel_path,
            'abs_path': str(self.w.root / rel_path),
            'aliases': _loads_list(data.get('aliases_json', '[]')),
            'goal': data.get('goal', ''),
            'status': data.get('status', 'active'),
            'status_note': data.get('status_note', ''),
            'owner': data.get('owner', ''),
            'created_at': data['created_at'],
            'updated_at': data['updated_at'],
            'feishu_record_id': data.get('feishu_record_id'),
            'feishu_synced_hash': data.get('feishu_synced_hash'),
            'feishu_synced_at': data.get('feishu_synced_at'),
        }

    def row_to_task(self, row: sqlite3.Row | dict) -> dict:
        """Convert a tasks row into a public dictionary."""
        data = dict(row)
        return {
            'task_id': data['task_id'],
            'project_id': data['project_id'],
            'title': data['title'],
            'goal': data.get('goal', ''),
            'status': data['status'],
            **({'handed_off_at': data.get('handed_off_at') or data['updated_at']}
               if data['status'] == 'handed_off' else {}),
            'directory_name': data['directory_name'],
            'working_on': data.get('working_on', ''),
            'resume_note': data.get('resume_note', ''),
            'primary_draft': data.get('primary_draft', ''),
            'completed': _loads_list(data.get('completed_json', '[]')),
            'next_steps': _loads_list(data.get('next_steps_json', '[]')),
            'open_issues': _loads_list(data.get('open_issues_json', '[]')),
            'decisions': _loads_list(data.get('decisions_json', '[]')),
            'acceptance': _loads_list(data.get('acceptance_json', '[]')),
            'metadata': _loads_dict(data.get('metadata_json', '{}')),
            'last_agent': data.get('last_agent', 'agent'),
            'registered_by_id': data.get('registered_by_id'),
            'registered_by_name': data.get('registered_by_name'),
            'created_at': data['created_at'],
            'updated_at': data['updated_at'],
            'feishu_record_id': data.get('feishu_record_id'),
            'feishu_synced_hash': data.get('feishu_synced_hash'),
            'feishu_synced_at': data.get('feishu_synced_at'),
        }

    def row_to_publication(self, row: sqlite3.Row | dict) -> dict:
        """Convert a publications row into a public dictionary."""
        data = dict(row)
        target_path = data['target_path']
        return {
            'pub_id': data['pub_id'],
            'task_id': data['task_id'],
            'project_id': data['project_id'],
            'source_path': data['source_path'],
            'target_path': target_path,
            'abs_target_path': str(self.w.root / target_path),
            'file_hash': data['file_hash'],
            'archived_path': data.get('archived_path'),
            'note': data.get('note', ''),
            'sent_to': data.get('sent_to', ''),
            'sent_at': data.get('sent_at'),
            'published_at': data['published_at'],
        }
