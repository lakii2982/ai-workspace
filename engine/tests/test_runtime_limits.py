import json
import os
import subprocess
import sys
import time

import pytest

from aiws import mcp_server
from aiws.core import Error, Workspace
from aiws.feishu import lark_executable
from aiws.git_store import GitStore
from aiws.jobs import Jobs
from aiws.platform_runtime import file_lock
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


@pytest.mark.skipif(os.name != 'nt', reason='Windows process supervision')
def test_terminating_a_supervisor_releases_its_descendants(tmp_path):
    import win32api
    import win32con
    import win32event

    signal = tmp_path / 'child.pid'
    program = (
        'import pathlib, subprocess, sys; '
        'from aiws.platform_runtime import bind_child_process_lifetime; '
        'bind_child_process_lifetime(); '
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]); '
        'signal = pathlib.Path(sys.argv[1]); temp = signal.with_suffix(".tmp"); '
        'temp.write_text(str(child.pid), encoding="ascii"); temp.replace(signal); '
        'child.wait()'
    )
    process = subprocess.Popen([sys.executable, '-c', program, str(signal)])
    try:
        deadline = time.monotonic() + 10
        while not signal.is_file() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert signal.is_file(), 'supervisor must start its child'
        child = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int(signal.read_text(encoding='ascii')))
        try:
            process.kill()
            process.wait(timeout=5)
            assert win32event.WaitForSingleObject(child, 5000) == win32event.WAIT_OBJECT_0
        finally:
            child.Close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.skipif(os.name != 'nt', reason='Windows path aliases')
def test_windows_managed_paths_and_artifact_identity(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    project = w.project_create('客户: 报价')
    assert project['name'] == '客户: 报价'
    project_id = project['project_id']
    scope = dict(project_ids=[project_id], include_company=False,
                 include_professional=False, topic_ids=[])
    job = Jobs(w).create('报价: 两份?', '生成报价草稿', scope)
    assert job['title'] == '报价: 两份?'
    service = Service(w.root)
    args = dict(jid=job['job_id'], project_id=project_id, content='第一版')
    first = service.call('write_work_file', {**args, 'name': 'Draft.md'})
    updated = service.call('write_work_file', {**args, 'name': 'draft.md',
                                               'expected_hash': first['hash'], 'content': '第二版'})
    assert first['path'] == updated['path']
    assert Jobs(w).get(job['job_id'])['artifacts'] == [
        {key: updated[key] for key in ('path', 'hash', 'purpose', 'status')}
    ]
    for invalid in ('C:local', r'\rooted', '资料/draft.md:alias', '资料/CON.txt', '资料/draft.md.'):
        with pytest.raises(Error) as exc:
            w.path(invalid)
        assert exc.value.code == 'OUT_OF_ROOT'


@pytest.mark.skipif(os.name != 'nt', reason='Windows file sharing semantics')
def test_job_read_can_open_a_file_held_for_a_rename(tmp_path):
    import win32con
    import win32file

    workspace = Workspace(tmp_path)
    workspace.init()
    project = workspace.project_create('采购')
    scope = dict(project_ids=[project['project_id']], include_company=False,
                 include_professional=False, topic_ids=[])
    jobs = Jobs(workspace)
    job = jobs.create('确认报价', '读取中文任务', scope)
    path = jobs.file(job['job_id'])
    # MoveFileEx can have a DELETE handle open after changing the name.
    # Win32 will deny a new reader which does not share that access.
    sharing = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE
    handle = win32file.CreateFile(str(path), win32con.DELETE, sharing, None, win32con.OPEN_EXISTING, 0, None)
    try:
        assert jobs.get(job['job_id'])['title'] == '确认报价'
    finally:
        handle.Close()


@pytest.mark.skipif(os.name != 'nt', reason='Windows npm command shims')
def test_feishu_resolves_the_native_binary_behind_an_npm_shim(tmp_path, monkeypatch):
    import shutil

    binary = tmp_path / 'node_modules/@larksuite/cli/bin/lark-cli.exe'
    binary.parent.mkdir(parents=True)
    binary.touch()
    shim = tmp_path / 'lark-cli.cmd'
    shim.touch()
    monkeypatch.setattr(shutil, 'which', lambda name: str(shim) if name == shim.name else None)
    assert lark_executable() == str(binary)


def test_gate_shares_read_locks_and_blocks_an_exclusive_lock(tmp_path):
    program = '''
import pathlib
import sys
from aiws.platform_runtime import file_lock

lock, attempting, entered, mode = sys.argv[1:]
pathlib.Path(attempting).touch()
with file_lock(lock, exclusive=mode == 'exclusive'):
    pathlib.Path(entered).touch()
'''
    gate = tmp_path / 'gate.lock'
    attempting = tmp_path / 'attempting'
    entered = tmp_path / 'entered'
    command = [sys.executable, '-c', program, str(gate), str(attempting), str(entered)]
    writer = None
    try:
        with file_lock(gate, exclusive=False):
            subprocess.run([*command, 'shared'], check=True, timeout=10)
            assert entered.is_file()
            entered.unlink()
            attempting.unlink()
            writer = subprocess.Popen([*command, 'exclusive'])
            deadline = time.monotonic() + 10
            while not attempting.is_file() and writer.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert attempting.is_file()
            with pytest.raises(subprocess.TimeoutExpired):
                writer.wait(timeout=0.2)
            assert not entered.exists()
        assert writer.wait(timeout=10) == 0
        assert entered.is_file()
    finally:
        if writer is not None and writer.poll() is None:
            writer.kill()
            writer.wait(timeout=5)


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
