import json
import os
import subprocess
import sys

import pytest

from aiws import mcp_server
from aiws.core import Workspace
from aiws.git_store import GitStore
from aiws.jobs import Jobs
from aiws.service import Service


def test_timeout_is_reported_as_timeout(monkeypatch):
    monkeypatch.setenv('AIWS_WORKSPACE', '/tmp/aiws-timeout-probe')
    # A stale public launcher must remain on the original, killable subprocess
    # path rather than constructing a worker for a workspace it cannot own.
    monkeypatch.setenv('AIWS_LAUNCHER', '/missing/aiws')

    def expired(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd='aiws', timeout=1)

    monkeypatch.setattr(subprocess, 'run', expired)
    result = mcp_server.invoke('list_projects', {})
    assert result['ok'] is False
    assert result['error']['code'] == 'TIMEOUT'
    assert 'exceeded' in result['error']['message']


def test_local_hot_paths_do_not_invoke_the_launcher(tmp_path, monkeypatch):
    w = Workspace(tmp_path); w.init()
    project = w.project_create('热路径')
    scope = dict(project_ids=[project['project_id']], include_company=False,
                 include_professional=False, topic_ids=[])
    job = Jobs(w).create('编排', '验证热路径', scope, ['验收'])
    monkeypatch.setenv('AIWS_WORKSPACE', str(tmp_path))
    monkeypatch.delenv('AIWS_LAUNCHER', raising=False)

    def launcher_must_not_run(*args, **kwargs):
        raise AssertionError('hot local call unexpectedly invoked the launcher')

    monkeypatch.setattr(subprocess, 'run', launcher_must_not_run)
    assert mcp_server.invoke('list_projects', {})['ok']
    before = mcp_server.invoke('get_orchestration', {'jid': job['job_id']})
    assert before == {'ok': True, 'result': {
        'job_id': job['job_id'], 'revision': 1, 'orchestration': None,
    }}
    plan = dict(jid=job['job_id'], title=job['title'],
                workRoot=str(w.path(project['path'] + '/工作/' + job['directory_name'])),
                version=1, createdAt='2026-12-01T00:00:00Z',
                updatedAt='2026-12-01T00:00:00Z', nodes={}, events=[])
    saved = mcp_server.invoke('save_orchestration', {
        'jid': job['job_id'], 'revision': 1, 'plan': plan,
    })
    assert saved == {'ok': True, 'result': {
        'job_id': job['job_id'], 'revision': 2, 'orchestration': plan,
    }}
    mcp_server.warm_worker.close()


def test_warm_worker_restarts_after_a_crash(tmp_path, monkeypatch):
    w = Workspace(tmp_path); w.init(); w.project_create('重启')
    monkeypatch.setenv('AIWS_WORKSPACE', str(tmp_path))
    monkeypatch.delenv('AIWS_LAUNCHER', raising=False)
    first = mcp_server.invoke('list_projects', {})
    assert first['ok']
    old = mcp_server.warm_worker.process
    old.terminate(); old.wait(timeout=5)
    second = mcp_server.invoke('list_projects', {})
    assert second['ok']
    assert mcp_server.warm_worker.process.pid != old.pid
    mcp_server.warm_worker.close()


def test_release_mismatch_uses_the_existing_launcher(tmp_path, monkeypatch):
    w = Workspace(tmp_path); w.init()
    launcher = tmp_path / '另一套核心' / ('engine/upgrade.py' if os.name == 'nt' else 'aiws')
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    monkeypatch.setenv('AIWS_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('AIWS_LAUNCHER', str(launcher))

    class Completed:
        stdout = json.dumps({'ok': True, 'result': {'via': 'launcher'}})

    calls = []
    def launched(argv, **kwargs):
        calls.append(argv)
        return Completed()

    monkeypatch.setattr(subprocess, 'run', launched)
    assert mcp_server.invoke('list_projects', {}) == {
        'ok': True, 'result': {'via': 'launcher'},
    }
    expected = [str(launcher)]
    if os.name == 'nt':
        expected[:0] = [str(launcher.parent / '.venv/Scripts/python.exe'), '-X', 'utf8']
    assert calls == [[*expected, '--workspace', str(tmp_path), 'call', 'list_projects', '--params', '-']]


def test_warm_worker_timeout_stops_a_process_with_a_partial_reply(tmp_path, monkeypatch):
    worker = mcp_server.WarmWorker()
    signal = tmp_path / 'started'
    real_popen = subprocess.Popen
    processes = []

    def stalls(argv, **kwargs):
        program = (
            'import pathlib, sys, time; sys.stdin.readline(); '
            'sys.stdout.write("{"); sys.stdout.flush(); '
            'pathlib.Path(sys.argv[1]).touch(); time.sleep(30)'
        )
        processes.append(real_popen([sys.executable, '-c', program, str(signal)], **kwargs))
        return processes[-1]

    monkeypatch.setattr(subprocess, 'Popen', stalls)
    try:
        result = worker.call(str(tmp_path), 'list_projects', {}, 2)
        assert signal.exists()
        assert result['error']['code'] == 'TIMEOUT'
        assert processes[0].poll() is not None
        assert worker.process is None
    finally:
        worker.close()


def test_cold_and_warm_calls_send_utf8_even_with_legacy_codepage(tmp_path, monkeypatch):
    workspace = tmp_path / '中文工作区'
    Workspace(workspace).init()
    monkeypatch.setenv('AIWS_WORKSPACE', str(workspace))
    monkeypatch.setenv('PYTHONIOENCODING', 'cp1252')
    monkeypatch.setenv('PYTHONUTF8', '0')
    monkeypatch.delenv('AIWS_LAUNCHER', raising=False)
    try:
        created = mcp_server.invoke('create_project', {'name': '资料校验'})
        assert created['ok'], created
        listed = mcp_server.invoke('list_projects', {'query': '资料'})
        assert listed['ok'], listed
        assert listed['result']['items'][0]['name'] == '资料校验'
        assert mcp_server.warm_worker.process is not None
    finally:
        mcp_server.warm_worker.close()


def test_two_warm_processes_preserve_orchestration_cas(tmp_path):
    w = Workspace(tmp_path); w.init()
    project = w.project_create('并发')
    scope = dict(project_ids=[project['project_id']], include_company=False,
                 include_professional=False, topic_ids=[])
    job = Jobs(w).create('并发保存', 'CAS', scope, ['验收'])
    root = str(w.path(project['path'] + '/工作/' + job['directory_name']))
    script = (
        'import json, os; from aiws.mcp_server import invoke; '
        'print(json.dumps(invoke("save_orchestration", json.loads(os.environ["REQUEST"]))))'
    )
    processes = []
    for title in ('甲', '乙'):
        plan = dict(jid=job['job_id'], title=title, workRoot=root, version=1,
                    createdAt='2026-12-01T00:00:00Z', updatedAt='2026-12-01T00:00:00Z',
                    nodes={}, events=[])
        environment = {**os.environ, 'AIWS_WORKSPACE': str(tmp_path),
                       'REQUEST': json.dumps({'jid': job['job_id'], 'revision': 1, 'plan': plan}),
                       'AIWS_LAUNCHER': ''}
        processes.append(subprocess.Popen([sys.executable, '-c', script], env=environment,
                                          stdout=subprocess.PIPE, text=True))
    replies = [json.loads(process.communicate(timeout=20)[0]) for process in processes]
    assert sum(reply['ok'] for reply in replies) == 1
    assert [reply['error']['code'] for reply in replies if not reply['ok']] == ['CONFLICT']


def test_missing_workspace_is_an_entry_error(monkeypatch):
    monkeypatch.delenv('AIWS_WORKSPACE', raising=False)
    result = mcp_server.invoke('list_projects', {})
    assert result['error']['code'] == 'ENTRY_UNAVAILABLE'


def test_operation_timeouts_differ_by_cost():
    assert mcp_server.timeout_for('list_projects') == mcp_server.READ_TIMEOUT
    assert mcp_server.timeout_for('write_work_file') == mcp_server.WRITE_TIMEOUT
    assert mcp_server.timeout_for('backup') == 600
    assert mcp_server.timeout_for('upgrade_core') == 900


def test_mark_read_lists_the_tree_once(tmp_path, monkeypatch):
    w = Workspace(tmp_path); w.init()
    p = w.project_create('阅读')
    GitStore(w, p['project_id']).initialize()
    (tmp_path / p['path'] / '资料' / 'a.md').write_text('a')
    (tmp_path / p['path'] / '资料' / 'b.md').write_text('b')
    scope = dict(include_company=False, include_professional=False,
                 project_ids=[p['project_id']], topic_ids=[])
    j = Jobs(w).create('任务', '目标', scope, ['验收'])
    observation = GitStore(w, p['project_id']).observe()
    calls = []
    original = GitStore.file_oids

    def counted(self, commit):
        calls.append(commit)
        return original(self, commit)

    monkeypatch.setattr(GitStore, 'file_oids', counted)
    Service(tmp_path).call('mark_context_read', dict(
        jid=j['job_id'], observation_commit=observation['commit'],
        paths=['资料/a.md', '资料/b.md']))
    assert calls == [observation['commit']]
    reviewed = Jobs(w).get(j['job_id'])['context']['reviewed_files']
    assert sorted(item['path'] for item in reviewed) == ['资料/a.md', '资料/b.md']


def test_mark_read_rejects_paths_outside_the_observation(tmp_path):
    w = Workspace(tmp_path); w.init()
    p = w.project_create('阅读')
    GitStore(w, p['project_id']).initialize()
    scope = dict(include_company=False, include_professional=False,
                 project_ids=[p['project_id']], topic_ids=[])
    j = Jobs(w).create('任务', '目标', scope, ['验收'])
    observation = GitStore(w, p['project_id']).observe()
    with pytest.raises(Exception) as error:
        Service(tmp_path).call('mark_context_read', dict(
            jid=j['job_id'], observation_commit=observation['commit'], paths=['资料/不存在.md']))
    assert getattr(error.value, 'code', None) == 'NOT_FOUND'
