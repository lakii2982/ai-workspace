from pathlib import PureWindowsPath
import subprocess
import sys
import pytest
from aiws import core, retrieval
from aiws.core import Workspace, Error, load
from aiws.git_store import GitStore
from aiws.platform_runtime import resolve_path
from aiws.service import Service

def test_init_identity_and_external_cli(tmp_path):
    w=Workspace(tmp_path/'space'); w.init()
    config=w.state/'config.json'; original=config.read_bytes(); w.init()
    assert config.read_bytes()==original
    p=w.project_create('建设'); (w.root/p['path']).rename(w.root/'项目/改名')
    assert w.projects()[0]['project_id']==p['project_id']
    r=subprocess.run([sys.executable,'-m','aiws','--workspace',str(w.root),'project','list'],cwd=tmp_path,capture_output=True,text=True)
    assert r.returncode==0 and p['project_id'] in r.stdout

def test_paths(tmp_path):
    w=Workspace(tmp_path);w.init()
    (tmp_path/'escape').symlink_to(tmp_path.parent, target_is_directory=True)
    for p in ['../x',str(tmp_path.parent/'x'),'escape/x']:
        with pytest.raises(Error) as error:
            w.path(p)
        assert error.value.code == 'OUT_OF_ROOT'


@pytest.fixture
def windows_paths(monkeypatch):
    resolved_paths = {}

    class SimulatedWindowsPath(PureWindowsPath):
        def expanduser(self):
            return self

        def resolve(self):
            return resolved_paths.get(self, self)

    monkeypatch.setattr(core, 'Path', SimulatedWindowsPath)
    monkeypatch.setattr(core, 'is_path_alias', lambda path: False)
    return SimulatedWindowsPath, resolved_paths


@pytest.mark.parametrize('root, extended_root', [
    (r'C:\workspace', r'\\?\C:\workspace'),
    (r'\\server\share\workspace', r'\\?\UNC\server\share\workspace'),
])
def test_windows_resolve_normalizes_workspace_paths(windows_paths, root, extended_root):
    path, resolved_paths = windows_paths
    relative = '项目/PRJ-0001_并发/工作/JOB-0001/a0.txt'
    workspace = Workspace(root)
    lock_key = workspace.path_lock_key(relative)

    resolved_paths[path(root)] = path(extended_root)
    resolved_paths[path(root) / relative] = path(extended_root) / relative
    assert workspace.path(relative) == path(root) / relative
    assert workspace.path_lock_key(relative) == lock_key
    assert Workspace(root).root == path(root)


@pytest.mark.parametrize('outside', [r'\\?\D:\outside\a0.txt', r'\\?\C:\workspace-other\a0.txt'])
def test_windows_resolve_rejects_paths_outside_workspace(windows_paths, outside):
    path, resolved_paths = windows_paths
    workspace = Workspace(r'C:\workspace')
    resolved_paths[workspace.root / 'a0.txt'] = path(outside)

    with pytest.raises(Error, match='Path escapes workspace') as error:
        workspace.path('a0.txt')
    assert error.value.code == 'OUT_OF_ROOT'


@pytest.mark.parametrize('resolved', [
    '\\\\?\\C:\\' + 'a' * 240 + '\\' + 'b' * 8,
    r'\\?\C:\workspace\literal.',
    r'\\?\C:\workspace\NUL.txt',
    r'\\?\C:\workspace\..\outside',
    r'\\?\UNC\.\share\file.txt',
    r'\\?\Volume{abc}\workspace\file.txt',
], ids=['long-directory', 'trailing-dot', 'reserved-name', 'parent', 'device-like-unc', 'volume'])
def test_windows_resolve_preserves_paths_that_need_extended_spelling(windows_paths, resolved):
    path, resolved_paths = windows_paths
    ordinary = path(r'C:\workspace\file.txt')
    resolved_paths[ordinary] = path(resolved)

    assert resolve_path(ordinary) == path(resolved)


def test_windows_resolve_preserves_explicit_extended_workspace(windows_paths):
    path, _ = windows_paths
    workspace = Workspace(r'\\?\C:\workspace')
    relative = 'a' * 240 + '/' + 'b' * 20

    assert workspace.root == path(r'\\?\C:\workspace')
    assert workspace.path(relative) == workspace.root / relative
    assert workspace.path(relative).relative_to(workspace.root) == path(relative)


def test_windows_resolve_normalizes_absolute_project_file(windows_paths, monkeypatch):
    path, resolved_paths = windows_paths
    monkeypatch.setattr(retrieval, 'Path', path)
    workspace = Workspace(r'C:\workspace')
    project = {'project_id': 'PRJ-0001', 'path': '项目/PRJ-0001_并发'}
    projects = {project['project_id']: project}
    monkeypatch.setattr(workspace, 'project_for', projects.__getitem__)
    source = workspace.root / project['path'] / '资料/a0.txt'
    resolved_paths[source] = path(r'\\?\C:\workspace') / project['path'] / '资料/a0.txt'
    reader = retrieval.Retrieval(workspace)

    def read_version(store, version, relative):
        assert version == 'version'
        assert relative == '资料/a0.txt'
        return b'project file'

    monkeypatch.setattr(GitStore, 'read_version', read_version)
    monkeypatch.setattr(reader, '_extract_bytes', lambda content, suffix: [('source', content.decode())])
    result = reader.read_project_file(project['project_id'], str(source), commit='version')
    assert result['text'] == 'project file'


def test_create_job_defaults_topic_ids(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    service = Service(tmp_path)
    scope = dict(include_company=True, include_professional=False, project_ids=[])
    params = dict(title='资料整理', goal='整理公司知识', request_id='default-topics')

    job = service.call('create_job', dict(**params, scope=scope.copy()))
    assert job['scope'] == {**scope, 'topic_ids': []}

    retry = service.call('create_job', dict(**params, scope={**scope, 'topic_ids': []}))
    assert retry == {**job, 'replayed': True}


@pytest.mark.parametrize('topic_ids, message', [
    (None, 'Incorrect scope field types'),
    ([1], 'Incorrect scope field types'),
    (['TOPIC-1'], 'V1 topic registration not enabled'),
])
def test_scope_rejects_invalid_topic_ids(tmp_path, topic_ids, message):
    scope = dict(include_company=True, include_professional=False, project_ids=[], topic_ids=topic_ids)

    with pytest.raises(Error, match=message) as error:
        Workspace(tmp_path).scope(scope)
    assert error.value.code == 'INVALID_SCOPE'


@pytest.mark.parametrize('missing', ['include_company', 'include_professional', 'project_ids'])
def test_scope_requires_explicit_company_professional_and_projects(tmp_path, missing):
    scope = dict(include_company=True, include_professional=False, project_ids=[])
    del scope[missing]

    with pytest.raises(Error, match='Explicit complete scope required') as error:
        Workspace(tmp_path).scope(scope)
    assert error.value.code == 'INVALID_SCOPE'


@pytest.mark.parametrize('relative', ['', '.'])
def test_root_is_not_a_managed_knowledge_path(tmp_path, relative):
    w = Workspace(tmp_path)
    scope = dict(include_company=True, include_professional=False, project_ids=[], topic_ids=[])

    with pytest.raises(Error, match='not a managed knowledge path') as classified:
        w.classify(relative)
    assert classified.value.code == 'INVALID_SCOPE'

    with pytest.raises(Error, match='not a managed knowledge path') as allowed:
        w.allowed(relative, scope)
    assert allowed.value.code == 'INVALID_SCOPE'


@pytest.mark.parametrize('relative', ['', '.'])
def test_save_artifact_rejects_workspace_root(tmp_path, relative):
    w = Workspace(tmp_path)
    w.init()
    project = w.project_create('资料')
    service = Service(tmp_path)
    scope = dict(include_company=False, include_professional=False,
                 project_ids=[project['project_id']], topic_ids=[])
    job = service.call('create_job', dict(title='项目资料', goal='整理资料', scope=scope))

    with pytest.raises(Error, match='not a managed knowledge path') as error:
        service.call('save_artifact', dict(jid=job['job_id'], relative=relative, content='材料'))
    assert error.value.code == 'INVALID_SCOPE'


def test_read_handoff_distinguishes_missing_and_corrupt_json(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    service = Service(tmp_path)
    params = dict(jid='JOB-0001', handoff_id='a' * 32)

    with pytest.raises(Error) as missing:
        service.call('read_handoff', params)
    assert missing.value.code == 'NOT_FOUND'

    handoff = w.path(f'.workspace/handoffs/{params["jid"]}/{params["handoff_id"]}.json')
    handoff.parent.mkdir(parents=True)
    handoff.write_text('{invalid json', encoding='utf-8')
    with pytest.raises(Error) as corrupt:
        service.call('read_handoff', params)
    assert corrupt.value.code == 'INVALID_DATA'


def test_load_distinguishes_non_directory_parent_and_unreadable_data(tmp_path):
    file = tmp_path / 'file.json'
    file.write_text('{"schema_version": 2}', encoding='utf-8')

    with pytest.raises(Error) as missing:
        load(file / 'child.json')
    assert missing.value.code == 'NOT_FOUND'

    with pytest.raises(Error) as unreadable:
        load(tmp_path)
    assert unreadable.value.code == 'INVALID_DATA'

    with pytest.raises(Error) as schema:
        load(file)
    assert schema.value.code == 'SCHEMA_UNSUPPORTED'
