"""Regression tests for v2 ownership, file races, and publication crash recovery."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from aiws import files as files_module
from aiws import platform_runtime
from aiws.core import Error, Workspace, normalize_project_name
from aiws.files import Files
from aiws.projects import Projects
from aiws.service import Service
from aiws.tasks import Tasks


def _work(tmp_path):
    workspace = Workspace(tmp_path / 'workspace')
    workspace.init()
    project = Projects(workspace).create('项目')
    task = Tasks(workspace).create(project['project_id'], '任务')['task']
    return workspace, project, task


def test_platform_helpers_match_windows_contracts(tmp_path, monkeypatch):
    # Human-facing project names use directory_label for the generated folder,
    # so Windows-incompatible punctuation stays usable on every platform while
    # reserved device names are rejected consistently.
    assert normalize_project_name('客户: 报价? 终稿') == '客户: 报价? 终稿'
    for bad in ('CON', 'nul.txt', 'a/b', 'a\\b', '.', '..', 'a\x00b'):
        with pytest.raises(Error) as caught:
            normalize_project_name(bad)
        assert caught.value.code == 'INVALID_NAME'

    path = tmp_path / 'shared.bin'
    path.write_bytes(b'payload')
    with platform_runtime.open_shared_read(path) as stream:
        assert stream.read() == b'payload'

    source, target = tmp_path / 'source-dir', tmp_path / 'target-dir'
    source.mkdir()
    (source / 'inside.txt').write_bytes(b'inside')
    calls = []

    def move(source_path, target_path, flags):
        calls.append((source_path, target_path, flags))
        os.rename(source_path, target_path)
        return 1

    monkeypatch.setattr(platform_runtime.os, 'name', 'nt')
    monkeypatch.setattr(platform_runtime, 'move_file', move, raising=False)
    platform_runtime.replace_directory(source, target)
    assert calls == [(str(source), str(target), 0)]
    assert (target / 'inside.txt').read_bytes() == b'inside'


def test_service_rejects_task_from_another_project(tmp_path):
    workspace, first, task = _work(tmp_path)
    second = Projects(workspace).create('另一个项目')
    service = Service(workspace.root)
    for action in ('get', 'update'):
        with pytest.raises(Error) as caught:
            service.call('manage_task', {'action': action, 'project_id': second['project_id'],
                                         'task_id': task['task_id'], 'goal': '越界修改'})
        assert caught.value.code == 'INVALID_SCOPE'
    assert Tasks(workspace).get(task['task_id'])['goal'] == ''
    assert service.call('manage_task', {'action': 'update', 'project_id': first['project_id'],
                                        'task_id': task['task_id'], 'goal': '合法修改'})['task']['goal'] == '合法修改'


def test_move_never_overwrites_a_destination_created_by_a_racing_writer(tmp_path, monkeypatch):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    source = files.write_file(project['project_id'], 'draft.md', b'ours', task_id=task['task_id'])
    destination = workspace.path(project['path'] + '/资料/raced.md')
    real_move = files_module.move_file_no_replace

    def racing_move(src, dst):
        Path(dst).write_bytes(b'other writer')
        return real_move(src, dst)

    monkeypatch.setattr(files_module, 'move_file_no_replace', racing_move)
    with pytest.raises(Error) as caught:
        files.move_file(project['project_id'], source['path'], '资料/raced.md', task_id=task['task_id'])
    assert caught.value.code == 'CONFLICT'
    assert workspace.path(source['path']).read_bytes() == b'ours'
    assert destination.read_bytes() == b'other writer'


def test_directory_listing_is_natively_paginated(tmp_path):
    workspace, project, _ = _work(tmp_path)
    files = Files(workspace)
    for index in range(5):
        files.write_file(project['project_id'], f'资料/{index}.txt', str(index).encode())
    first = files.list_dir(project['project_id'], '资料', limit=2)
    second = files.list_dir(project['project_id'], '资料', limit=2, offset=first['next_offset'])
    third = files.list_dir(project['project_id'], '资料', limit=2, offset=second['next_offset'])
    assert first['total'] == second['total'] == third['total'] == 5
    assert [len(page['items']) for page in (first, second, third)] == [2, 2, 1]
    assert third['has_more'] is False and third['next_offset'] is None


def test_publication_process_exit_recovers_live_version_and_historical_ledger(tmp_path):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    files.write_file(pid, 'draft.md', b'v1', task_id=tid)
    first = files.publish(pid, tid, 'draft.md')
    files.write_file(pid, 'draft.md', b'v2', task_id=tid, expected_hash=first['file_hash'])

    child = r'''
import os
import sys
from aiws.core import Workspace
from aiws.files import Files

def interrupted(*args):
    os._exit(23)

Files._finish_publication = interrupted
Files(Workspace(sys.argv[1])).publish(sys.argv[2], sys.argv[3], 'draft.md')
'''
    completed = subprocess.run(
        [sys.executable, '-c', child, str(workspace.root), pid, tid],
        capture_output=True, text=True, timeout=20,
    )
    assert completed.returncode == 23, completed.stderr
    target = workspace.path(project['path'] + '/成果/' + task['directory_name'] + '/draft.md')
    assert target.read_bytes() == b'v2'
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM publication_intents').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM publications').fetchone()[0] == 1

    recovered = files.list_publications(pid)
    assert recovered['total'] == 2 and 'pending_recovery' not in recovered
    assert target.read_bytes() == b'v2'
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM publication_intents').fetchone()[0] == 0
        rows = [workspace.db().row_to_publication(row) for row in conn.execute('SELECT * FROM publications')]
    old = next(row for row in rows if row['pub_id'] == first['pub_id'])
    new = next(row for row in rows if row['pub_id'] != first['pub_id'])
    assert old['archived_path'] and workspace.path(old['archived_path']).read_bytes() == b'v1'
    assert new['archived_path'] is None
    assert next(item for item in recovered['items'] if item['pub_id'] == new['pub_id'])['live_matches'] is True


def test_consecutive_publish_recovers_prior_crashed_publication_before_archiving(tmp_path):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    files.write_file(pid, 'draft.md', b'v1', task_id=tid)
    first = files.publish(pid, tid, 'draft.md')
    files.write_file(pid, 'draft.md', b'v2', task_id=tid)

    child = r'''
import os
import sys
from aiws.core import Workspace
from aiws.files import Files

def interrupted(*args):
    os._exit(23)

Files._finish_publication = interrupted
Files(Workspace(sys.argv[1])).publish(sys.argv[2], sys.argv[3], 'draft.md')
'''
    completed = subprocess.run(
        [sys.executable, '-c', child, str(workspace.root), pid, tid],
        capture_output=True, text=True, timeout=20,
    )
    assert completed.returncode == 23, completed.stderr

    # Without calling list_publications first, immediately publish v3.
    files.write_file(pid, 'draft.md', b'v3', task_id=tid)
    third = files.publish(pid, tid, 'draft.md')
    target = workspace.path(project['path'] + '/成果/' + task['directory_name'] + '/draft.md')
    assert target.read_bytes() == b'v3'

    listed = files.list_publications(pid)
    assert listed['total'] == 3 and 'pending_recovery' not in listed
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM publication_intents').fetchone()[0] == 0
        rows = [workspace.db().row_to_publication(row) for row in conn.execute('SELECT * FROM publications')]
    v1 = next(row for row in rows if row['pub_id'] == first['pub_id'])
    v3 = next(row for row in rows if row['pub_id'] == third['pub_id'])
    v2 = next(row for row in rows if row['pub_id'] not in (first['pub_id'], third['pub_id']))
    assert v1['archived_path'] and workspace.path(v1['archived_path']).read_bytes() == b'v1'
    assert v2['archived_path'] and workspace.path(v2['archived_path']).read_bytes() == b'v2'
    assert v3['archived_path'] is None


def test_publish_post_replace_fsync_failure_rolls_back_cleanly(tmp_path, monkeypatch):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    files.write_file(pid, 'draft.md', b'v1', task_id=tid)
    files.publish(pid, tid, 'draft.md')
    files.write_file(pid, 'draft.md', b'v2', task_id=tid)

    real_atomic = files_module.atomic
    target = workspace.path(project['path'] + '/成果/' + task['directory_name'] + '/draft.md')
    calls = {'target': 0}

    def fail_once_after_replace(path, data, **kwargs):
        real_atomic(path, data, **kwargs)
        if Path(path) == target and calls['target'] == 0:
            calls['target'] += 1
            raise OSError('simulated dir fsync failure')

    monkeypatch.setattr(files_module, 'atomic', fail_once_after_replace)
    with pytest.raises(OSError, match='simulated dir fsync failure'):
        files.publish(pid, tid, 'draft.md')

    assert target.read_bytes() == b'v1'
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM publication_intents').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM publications').fetchone()[0] == 1
    history_dir = target.parent / '历史版本'
    assert not history_dir.exists() or not any(history_dir.iterdir())


def test_publish_post_replace_fsync_failure_preserves_intent_when_rollback_fails(tmp_path, monkeypatch):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    files.write_file(pid, 'draft.md', b'v1', task_id=tid)
    first = files.publish(pid, tid, 'draft.md')
    files.write_file(pid, 'draft.md', b'v2', task_id=tid)

    real_atomic = files_module.atomic
    target = workspace.path(project['path'] + '/成果/' + task['directory_name'] + '/draft.md')
    calls = {'target': 0}

    def fail_target_replace_and_rollback(path, data, **kwargs):
        if Path(path) == target:
            calls['target'] += 1
            if calls['target'] == 1:
                real_atomic(path, data, **kwargs)
                raise OSError('simulated post-replace fsync failure')
            raise OSError('simulated rollback write failure')
        return real_atomic(path, data, **kwargs)

    monkeypatch.setattr(files_module, 'atomic', fail_target_replace_and_rollback)
    with pytest.raises(OSError, match='simulated post-replace fsync failure'):
        files.publish(pid, tid, 'draft.md')

    monkeypatch.setattr(files_module, 'atomic', real_atomic)
    assert target.read_bytes() == b'v2'
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM publication_intents').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM publications').fetchone()[0] == 1

    recovered = files.list_publications(pid)
    assert recovered['total'] == 2 and 'pending_recovery' not in recovered
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM publication_intents').fetchone()[0] == 0
        rows = [workspace.db().row_to_publication(row) for row in conn.execute('SELECT * FROM publications')]
    old = next(row for row in rows if row['pub_id'] == first['pub_id'])
    new = next(row for row in rows if row['pub_id'] != first['pub_id'])
    assert old['archived_path'] and workspace.path(old['archived_path']).read_bytes() == b'v1'
    assert new['archived_path'] is None


def test_move_recovers_interrupted_same_inode_hardlink_but_rejects_distinct_identical_bytes(tmp_path):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    source = files.write_file(pid, 'draft.md', b'same content', task_id=tid)
    source_path = workspace.path(source['path'])

    # Distinct file with identical bytes must still conflict.
    distinct_target = workspace.path(project['path'] + '/资料/distinct.md')
    distinct_target.write_bytes(b'same content')
    with pytest.raises(Error) as caught:
        files.move_file(pid, source['path'], '资料/distinct.md', task_id=tid)
    assert caught.value.code == 'CONFLICT'
    assert source_path.is_file()

    # Interrupted link+unlink (same inode) recovers cleanly.
    linked_target = workspace.path(project['path'] + '/资料/linked.md')
    os.link(source_path, linked_target)
    moved = files.move_file(pid, source['path'], '资料/linked.md', task_id=tid)
    assert moved['recovered'] is True
    assert not source_path.exists()
    assert linked_target.read_bytes() == b'same content'


def test_unicode_nfc_and_casefold_queries_in_projects_and_tasks(tmp_path):
    workspace = Workspace(tmp_path / 'workspace')
    workspace.init()
    projects = Projects(workspace)
    tasks = Tasks(workspace)
    # Create with NFC + German ß and accented uppercase characters.
    project = projects.create('Straße Café', goal='Übung')
    tasks.create(project['project_id'], 'Übung Café', goal='Straße')

    # Query using casefolded ASCII-different forms and NFD decomposed accents.
    assert projects.list(query='STRASSE')['total'] == 1
    assert projects.list(query='cafe\u0301')['total'] == 1
    assert projects.list(query='übung')['total'] == 1
    assert tasks.list(project_id=project['project_id'], query='STRASSE')['total'] == 1
    assert tasks.list(project_id=project['project_id'], query='übung')['total'] == 1
    assert tasks.list(project_id=project['project_id'], query='cafe\u0301')['total'] == 1


def test_move_onto_self_never_deletes_file(tmp_path):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    source = files.write_file(pid, 'Draft.md', b'keep me', task_id=tid)
    source_path = workspace.path(source['path'])

    # Exact same path must refuse without deleting.
    with pytest.raises(Error) as caught:
        files.move_file(pid, source['path'], source['path'], task_id=tid)
    assert caught.value.code == 'CONFLICT'
    assert source_path.read_bytes() == b'keep me'

    # Case-only destination on a case-insensitive filesystem must never delete the entry.
    lower_path = source_path.with_name('draft.md')
    if lower_path.exists() and os.path.samefile(source_path, lower_path):
        with pytest.raises(Error) as caught:
            files.move_file(pid, source['path'], 'draft.md', task_id=tid)
        assert caught.value.code == 'CONFLICT'
        assert source_path.read_bytes() == b'keep me'


def test_publish_attaches_archive_to_all_prior_identical_and_case_aliased_records(tmp_path):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    files.write_file(pid, 'Draft.md', b'v1', task_id=tid)
    first = files.publish(pid, tid, 'Draft.md', name='Report.md', note='first')
    second = files.publish(pid, tid, 'Draft.md', name='Report.md', note='second')

    files.write_file(pid, 'Draft.md', b'v2', task_id=tid)
    # Publish using lower-case name on case-insensitive volumes, or same name otherwise.
    target_upper = workspace.path(project['path'] + '/成果/' + task['directory_name'] + '/Report.md')
    target_lower = target_upper.with_name('report.md')
    case_insensitive = target_lower.exists() and os.path.samefile(target_upper, target_lower)
    next_name = 'report.md' if case_insensitive else 'Report.md'
    third = files.publish(pid, tid, 'Draft.md', name=next_name, note='third')

    with workspace.db().connect() as conn:
        rows = {row['pub_id']: workspace.db().row_to_publication(row)
                for row in conn.execute('SELECT * FROM publications')}
    assert rows[first['pub_id']]['archived_path']
    assert rows[second['pub_id']]['archived_path'] == rows[first['pub_id']]['archived_path']
    assert workspace.path(rows[first['pub_id']]['archived_path']).read_bytes() == b'v1'
    assert rows[third['pub_id']]['archived_path'] is None


def test_broken_publication_intents_do_not_poison_recovery_or_new_writes(tmp_path):
    import json

    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    files.write_file(pid, 'draft.md', b'first', task_id=tid)
    first = files.publish(pid, tid, 'draft.md')
    # The invalid intent changes an archive pointer before its INSERT fails.
    invalid = {**first, 'pub_id': 'broken', 'previous_pub_ids': [first['pub_id']],
               'archived_path': 'wrong', 'note': None}
    valid = {**first, 'pub_id': 'recoverable'}
    with workspace.db().connect(write=True) as conn:
        for index, (key, raw) in enumerate([('corrupt', '{bad'), ('broken', json.dumps(invalid)),
                                            ('recoverable', json.dumps(valid))]):
            conn.execute('INSERT INTO publication_intents VALUES (?, ?, ?, ?, ?)', (key, pid, tid, raw, str(index)))
    result = files.list_publications(pid)
    assert {item['pub_id'] for item in result['items']} == {first['pub_id'], 'recoverable'}
    assert all(item['archived_path'] is None for item in result['items'])
    assert {item['pub_id'] for item in result['pending_recovery']} == {'broken', 'corrupt'}
    assert all(item['error'] for item in result['pending_recovery'])
    new = files.publish(pid, tid, 'draft.md', name='new.md')
    assert files.record_sent(pid, pub_id=new['pub_id'], sent_to='recipient')['sent_to'] == 'recipient'
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT count(*) FROM publication_intents').fetchone()[0] == 2


def test_streamed_publish_history_and_snapshot_cache(tmp_path, monkeypatch):
    import hashlib
    import tracemalloc

    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    draft = workspace.path(files.task_directories(project, task)['drafts_dir']) / 'large.bin'
    block = b'a' * (1024 * 1024)
    expected = hashlib.sha256()
    with draft.open('wb') as stream:
        for _ in range(12):
            stream.write(block)
            expected.update(block)
    real_read = platform_runtime._read_file_bytes

    def bounded(path):
        assert Path(path).suffix != '.bin', 'whole-file read'
        return real_read(path)

    monkeypatch.setattr(platform_runtime, '_read_file_bytes', bounded)
    tracemalloc.start()
    try:
        first = files.publish(pid, tid, draft.name)
        assert first['file_hash'] == expected.hexdigest()
        history = files.archive_existing(project['path'], draft)
        assert files_module.digest(workspace.path(history)) == expected.hexdigest()
        with draft.open('ab') as stream:
            stream.write(b'b')
        second = files.publish(pid, tid, draft.name)
        deleted = files.delete_file(pid, draft.name, tid)
        assert files_module.digest(workspace.path(deleted['archived_path'])) == second['file_hash']
        assert tracemalloc.get_traced_memory()[1] < 8 * 1024 * 1024
    finally:
        tracemalloc.stop()
    real_digest = files_module.digest
    reads = []

    def tracked(path):
        reads.append(path)
        return real_digest(path)

    monkeypatch.setattr(files_module, 'digest', tracked)
    result = files.list_publications(pid)
    assert [item['live_matches'] for item in result['items']] == [True, False]
    assert not reads
    assert real_digest(workspace.path(result['items'][1]['archived_path'])) == first['file_hash']
    live = workspace.path(second['target_path'])
    live.write_bytes(b'externally changed')
    assert not any(item['live_matches'] for item in files.list_publications(pid)['items'])
    assert reads == [live]


def test_publish_rejects_source_changed_during_streaming_copy(tmp_path, monkeypatch):
    workspace, project, task = _work(tmp_path)
    files = Files(workspace)
    pid, tid = project['project_id'], task['task_id']
    files.write_file(pid, 'draft.md', b'first', task_id=tid)
    first = files.publish(pid, tid, 'draft.md')
    target = workspace.path(first['target_path'])
    source = workspace.path(first['source_path'])
    source.write_bytes(b'second')
    original = files_module.atomic

    def race(path, data, **kwargs):
        if path == target:
            source.write_bytes(b'changed')
        return original(path, data, **kwargs)

    monkeypatch.setattr(files_module, 'atomic', race)
    with pytest.raises(Error, match='Source changed'):
        files.publish(pid, tid, 'draft.md')
    assert target.read_bytes() == b'first'
    assert not list(target.parent.glob('.aiws-*'))
    assert not list((target.parent / '历史版本').iterdir())
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM publication_intents').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM publications').fetchone()[0] == 1


@pytest.mark.parametrize('root, extended', [
    (r'C:\OneDrive\工作区', r'\\?\C:\OneDrive\工作区'),
    (r'\\server\share\工作区', r'\\?\UNC\server\share\工作区'),
])
def test_windows_long_paths_keep_workspace_spelling(monkeypatch, root, extended):
    import ntpath
    from pathlib import PureWindowsPath
    from types import SimpleNamespace
    from aiws import core, retrieval

    resolved = {}

    class WindowsPath(PureWindowsPath):
        def resolve(self):
            return resolved.get(self, self)

        def expanduser(self):
            return self

        def is_file(self):
            return True

    monkeypatch.setattr(core, 'Path', WindowsPath)
    monkeypatch.setattr(core, 'os', SimpleNamespace(name='nt', path=ntpath, fspath=os.fspath))
    monkeypatch.setattr(core, 'is_path_alias', lambda path: False)
    monkeypatch.setattr(retrieval, 'Path', WindowsPath)
    relative = '项目/' + '客户报价资料/' * 45 + '清单.md'
    for base, other in [(root, extended), (extended, root)]:
        workspace = Workspace(base)
        target = workspace.root / relative
        resolved[target] = WindowsPath(other) / relative
        assert workspace.managed_path(relative) == target
        assert retrieval.Retrieval(workspace)._resolve(str(resolved[target]), None) == (relative, target)
        resolved[target] = WindowsPath(other + '-outside') / relative
        with pytest.raises(Error) as caught:
            workspace.path(relative)
        assert caught.value.code == 'OUT_OF_ROOT'
        resolved.clear()


def test_windows_directory_move_retries_only_transient_errors(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    move = Mock(side_effect=[0, 0, 1])
    delays = []
    win = SimpleNamespace(get_last_error=lambda: 32, WinError=PermissionError)
    monkeypatch.setattr(platform_runtime, 'os', SimpleNamespace(name='nt', fspath=os.fspath))
    monkeypatch.setattr(platform_runtime, 'move_file', move, raising=False)
    monkeypatch.setattr(platform_runtime, 'ctypes', win, raising=False)
    monkeypatch.setattr(platform_runtime.time, 'sleep', delays.append)
    platform_runtime.replace_directory('src', 'dst')
    assert move.call_count == 3 and len(delays) == 2
    move.reset_mock()
    move.side_effect = None
    move.return_value = 0
    delays.clear()
    with pytest.raises(PermissionError):
        platform_runtime.replace_directory('src', 'dst')
    assert move.call_count == 5 and sum(delays) <= 1
    win.get_last_error = lambda: 183
    with pytest.raises(FileExistsError):
        platform_runtime.replace_directory('src', 'dst')
    assert move.call_count == 6
