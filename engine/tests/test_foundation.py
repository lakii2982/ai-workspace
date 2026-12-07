import subprocess
import sys
import pytest
from aiws.core import Workspace, Error, load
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
