"""Exercise the real workspace locks and SQLite WAL across independent interpreters."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

from aiws.core import Workspace, digest
from aiws.files import Files
from aiws.projects import Projects
from aiws.retrieval import Retrieval
from aiws.tasks import Tasks


WRITERS = ('alpha', 'bravo')
COUNT = 10
TIMEOUT = 60
CRASH = 23


def _wait_for(signal):
    deadline = time.monotonic() + TIMEOUT
    while not signal.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(f'Missing barrier signal: {signal}')
        time.sleep(0.01)  # Polling only. The file, not elapsed time, releases the writer.


def _worker(root, project, task, action, writer):
    w = Workspace(root)
    files = Files(w)
    if action in ('tasks', 'publish'):
        (w.root / writer).touch()
        _wait_for(w.root / 'start')
    if action == 'tasks':
        tasks = Tasks(w, actor={'id': f'bot:{writer}', 'name': writer.upper()})
        for i in range(COUNT):
            title = f'{writer}-{i}'
            created = tasks.create(project, title)['task']
            tasks.update(created['task_id'], goal=f'done-{title}')
            tasks.update(task, append_completed=[title])
    elif action == 'publish':
        files.publish(project, task, f'{writer}.md', name='result.md')
        report = Retrieval(w).update_index(project)
        assert not report['warnings'], report
    elif action == 'crash':
        finish = files._finish_publication

        def interrupt(conn, payload):
            finish(conn, payload)
            assert conn.in_transaction
            os._exit(CRASH)  # Ledger INSERT and intent DELETE have not committed.

        files._finish_publication = interrupt
        files.publish(project, task, 'draft.md', handoff_note='完成')
    elif action == 'recover':
        for _ in range(2):
            result = files.list_publications(project)
            assert result['total'] == 1 and 'pending_recovery' not in result, result
    else:
        raise AssertionError(action)


def _setup(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    project = Projects(w).create('shared')['project_id']
    task = Tasks(w, actor={'id': 'bot:creator', 'name': '原名'}).create(project, 'common')['task']['task_id']
    return w, project, task


def _command(w, project, task, action, writer=''):
    return [sys.executable, '-X', 'utf8', __file__, str(w.root), project, task, action, writer]


def _race(w, project, task, action):
    children = []
    try:
        for writer in WRITERS:
            children.append(subprocess.Popen(_command(w, project, task, action, writer)))
        for writer in WRITERS:
            _wait_for(w.root / writer)
        (w.root / 'start').touch()
        for child in children:
            assert child.wait(timeout=TIMEOUT) == 0
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=TIMEOUT)


def _check_db(conn):
    assert [row[0] for row in conn.execute('PRAGMA integrity_check')] == ['ok']
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_two_process_task_creates_and_shared_updates(tmp_path):
    w, project, task = _setup(tmp_path)
    with w.db().connect(write=True) as conn:
        conn.execute('ALTER TABLE tasks DROP COLUMN registered_by_id')
        conn.execute('ALTER TABLE tasks DROP COLUMN registered_by_name')
    _race(w, project, task, 'tasks')
    expected = {f'{writer}-{i}' for writer in WRITERS for i in range(COUNT)}
    with w.db().connect() as conn:
        _check_db(conn)
        rows = conn.execute('SELECT task_id, title, goal, registered_by_id, registered_by_name FROM tasks').fetchall()
    for row in rows:
        if row['task_id'] == task:
            assert row['registered_by_id'] is row['registered_by_name'] is None
        else:
            writer = row['title'].split('-')[0]
            assert (row['registered_by_id'], row['registered_by_name']) == (f'bot:{writer}', writer.upper())
    assert len(rows) == len(expected) + 1
    assert {r['task_id'] for r in rows} == {f'JOB-{i:04d}' for i in range(1, len(rows) + 1)}
    assert {r['title']: r['goal'] for r in rows if r['task_id'] != task} == {
        title: f'done-{title}' for title in expected
    }
    assert sorted(Tasks(w).get(task)['completed']) == sorted(expected)


def test_two_process_publish_same_target_and_index(tmp_path):
    w, project, task = _setup(tmp_path)
    contents = {'alpha': 'alphamarker', 'bravo': 'bravomarker second'}
    for writer, text in contents.items():
        Files(w).write_file(project, f'{writer}.md', text.encode(), task_id=task)
    _race(w, project, task, 'publish')
    # Inspect the committed index before search() can refresh it or listing can recover it.
    with w.db().connect() as conn:
        _check_db(conn)
        assert not conn.execute('SELECT * FROM publication_intents').fetchall()
        rows = conn.execute('SELECT * FROM publications ORDER BY archived_path IS NULL').fetchall()
        archived, live = rows
        target = live['target_path']
        assert Path(target).name == 'result.md'
        assert archived['target_path'] == target and live['archived_path'] is None
        assert [tuple(r) for r in conn.execute('SELECT rel_path, sha256 FROM doc_files')] == [
            (target, live['file_hash'])
        ]
        assert conn.execute('SELECT count(*) FROM doc_fts').fetchone()[0] == 1
    paths = {w.path(target), w.path(archived['archived_path'])}
    assert {p for p in w.path(target).parent.rglob('*') if p.is_file()} == paths
    assert {p.read_text(encoding='utf-8') for p in paths} == set(contents.values())
    for row in rows:
        path = w.path(row['archived_path'] or target)
        assert digest(path) == row['file_hash'] == digest(w.path(row['source_path']))
        result = Retrieval(w).search(path.read_text(encoding='utf-8').split()[0], project)
        assert not result['warnings']
        expected = [] if row['archived_path'] else [(target, live['file_hash'])]
        assert [(hit['rel_path'], hit['sha256']) for hit in result['matches']] == expected


def test_exit_inside_ledger_transaction_recovers_once_in_another_process(tmp_path):
    w, project, task = _setup(tmp_path)
    source = Files(w).write_file(project, 'draft.md', b'recover me', task_id=task)
    crash = subprocess.run(_command(w, project, task, 'crash'), timeout=TIMEOUT)
    assert crash.returncode == CRASH
    with w.db().connect() as conn:
        assert not conn.execute('SELECT * FROM publications').fetchall()
        intent, = conn.execute('SELECT pub_id FROM publication_intents').fetchall()
    subprocess.run(_command(w, project, task, 'recover'), check=True, timeout=TIMEOUT)
    with w.db().connect() as conn:
        _check_db(conn)
        assert not conn.execute('SELECT * FROM publication_intents').fetchall()
        row, = conn.execute('SELECT * FROM publications').fetchall()
    recovered = Tasks(w).get(task)
    assert recovered['status'] == 'handed_off'
    assert (recovered['registered_by_id'], recovered['registered_by_name']) == ('bot:creator', '原名')
    assert row['pub_id'] == intent['pub_id']
    assert digest(w.path(row['target_path'])) == row['file_hash'] == source['sha256']


if __name__ == '__main__':
    _worker(*sys.argv[1:])
