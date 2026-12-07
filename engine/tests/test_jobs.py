import hashlib
import json
import subprocess
import sys
import pytest
from aiws.core import Workspace, Error, load, put_json
from aiws.jobs import Jobs

def test_job_checkpoint_new_process(tmp_path):
    w=Workspace(tmp_path);w.init();p=w.project_create('任务')
    s={'include_company':False,'include_professional':False,'project_ids':[p['project_id']],'topic_ids':[]}
    service=Jobs(w);j=service.create('方案','交付方案',s,['有出处'])
    j=service.checkpoint(j['job_id'],1,{'status':'in_progress','next_steps':['写第二稿']})
    code='from aiws.core import Workspace;from aiws.jobs import Jobs;import json;print(json.dumps(Jobs(Workspace('+repr(str(tmp_path))+')).resume('+repr(j['job_id'])+')))'
    r=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
    assert r.returncode==0 and json.loads(r.stdout)['next_steps']==['写第二稿']
    with pytest.raises(Error) as e:service.checkpoint(j['job_id'],1,{})
    assert e.value.code=='CONFLICT'
    j=service.checkpoint(j['job_id'],2,{'status':'review'})
    j=service.checkpoint(j['job_id'],3,{'status':'completed','verification':[dict(criterion='有出处')]})
    with pytest.raises(Error):service.checkpoint(j['job_id'],4,{'status':'in_progress'})

def _job_with_scope(w):
    p=w.project_create('交付')
    scope={'include_company':False,'include_professional':False,'project_ids':[p['project_id']],'topic_ids':[]}
    return p,Jobs(w).create('方案','交付方案',scope,['有出处'])

def _step(s,w,jid,patch):
    return s.call('checkpoint_job',dict(jid=jid,revision=Jobs(w).get(jid)['revision'],patch=patch))

def test_completion_blocked_while_draft_not_promoted(tmp_path):
    from aiws.service import Service
    w=Workspace(tmp_path);w.init();p,j=_job_with_scope(w);s=Service(tmp_path)
    _step(s,w,j['job_id'],{'status':'in_progress'})
    draft=s.call('write_work_file',dict(jid=j['job_id'],project_id=p['project_id'],name='方案_v1.0.md',content='# 定稿'))
    _step(s,w,j['job_id'],{'status':'review'})
    with pytest.raises(Error) as e:_step(s,w,j['job_id'],{'status':'completed'})
    assert e.value.code=='DELIVERABLE_REQUIRED'
    s.call('publish_file',dict(jid=j['job_id'],project_id=p['project_id'],source=draft['path'],source_hash=draft['hash'],name='方案_v1.0.md',confirm=True))
    done=_step(s,w,j['job_id'],{'status':'completed','verification':[dict(criterion='有出处',path=draft['path'],hash=draft['hash'])]})
    assert done['status']=='completed' and (tmp_path/p['path']/'成果'/j['directory_name']/'方案_v1.0.md').exists()

def test_process_material_or_no_file_needs_no_deliverable(tmp_path):
    from aiws.service import Service
    w=Workspace(tmp_path);w.init();p,j=_job_with_scope(w);s=Service(tmp_path)
    _step(s,w,j['job_id'],{'status':'in_progress'})
    s.call('write_work_file',dict(jid=j['job_id'],project_id=p['project_id'],name='证据.json',content='{}',kind='process'))
    _step(s,w,j['job_id'],{'status':'review'})
    done=_step(s,w,j['job_id'],{'status':'completed','verification':[dict(criterion='有出处')]})
    assert done['status']=='completed'

def test_empty_draft_folder_needs_no_deliverable(tmp_path):
    w=Workspace(tmp_path);w.init();p,j=_job_with_scope(w);s=None
    from aiws.service import Service
    s=Service(tmp_path)
    _step(s,w,j['job_id'],{'status':'in_progress'})
    _step(s,w,j['job_id'],{'status':'review'})
    assert _step(s,w,j['job_id'],{'status':'completed','verification':[dict(criterion='有出处')]})['status']=='completed'


def _create_request(w):
    project = w.project_create('交付')
    scope = dict(include_company=False, include_professional=False,
                 project_ids=[project['project_id']], topic_ids=[])
    payload = dict(title='方案', goal='交付方案', scope=scope, acceptance=['有出处'], agent='codex')
    request_id = 'create-delivery-job'
    request_hash = hashlib.sha256(request_id.encode()).hexdigest()
    request_file = w.path(f'.workspace/create-requests/{request_hash}.json')
    return payload, request_id, request_file


def test_create_persist_failure_leaves_no_request_and_can_retry(tmp_path, monkeypatch):
    w = Workspace(tmp_path)
    w.init()
    jobs = Jobs(w)
    payload, request_id, request_file = _create_request(w)
    attempted_ids = []

    def fail_persist(job):
        attempted_ids.append(job['job_id'])
        raise OSError('simulated job persistence failure')

    with monkeypatch.context() as patch:
        patch.setattr(jobs, 'persist', fail_persist)
        with pytest.raises(OSError, match='simulated job persistence failure'):
            jobs.create(**payload, request_id=request_id)

    assert attempted_ids == ['JOB-0001']
    assert not request_file.exists()
    assert not jobs.file(attempted_ids[0]).exists()

    retry = Jobs(Workspace(tmp_path)).create(**payload, request_id=request_id)
    assert retry['job_id'] == attempted_ids[0]
    assert retry['replayed'] is False
    assert load(request_file)['jid'] == retry['job_id']
    assert Jobs(Workspace(tmp_path)).create(**payload, request_id=request_id) == {**retry, 'replayed': True}


@pytest.mark.parametrize('same_payload', [False, True], ids=['different-payload', 'different-request-id'])
def test_create_repairs_stale_request_pointing_at_unrelated_job(tmp_path, same_payload):
    w = Workspace(tmp_path)
    w.init()
    jobs = Jobs(w)
    payload, request_id, request_file = _create_request(w)
    if same_payload:
        unrelated = jobs.create(**payload, request_id='other-delivery-job')
    else:
        unrelated = jobs.create('例行盘点', '检查库存', payload['scope'])
    assert unrelated['job_id'] == 'JOB-0001'
    put_json(request_file, dict(schema_version=1, payload=payload, jid=unrelated['job_id']))

    retry = jobs.create(**payload, request_id=request_id)
    assert retry['job_id'] == 'JOB-0002'
    assert retry['replayed'] is False
    assert retry['title'] == payload['title'] and retry['goal'] == payload['goal']
    assert jobs.get(unrelated['job_id']) == {key: value for key, value in unrelated.items() if key != 'replayed'}
    assert load(request_file)['jid'] == retry['job_id']
    assert Jobs(Workspace(tmp_path)).create(**payload, request_id=request_id) == {**retry, 'replayed': True}


@pytest.mark.parametrize(('stale_jid', 'orphan_directory'), [
    ('JOB-0001', False),
    ('JOB-0001', True),
    ('JOB-0005', False),
])
def test_create_repairs_request_pointing_at_missing_job(tmp_path, stale_jid, orphan_directory):
    w = Workspace(tmp_path)
    w.init()
    jobs = Jobs(w)
    payload, request_id, request_file = _create_request(w)
    put_json(request_file, dict(schema_version=1, payload=payload, jid=stale_jid))
    if orphan_directory:
        (jobs.file(stale_jid).parent / 'checkpoints').mkdir(parents=True)

    retry = jobs.create(**payload, request_id=request_id)
    assert retry['job_id'] == 'JOB-0001'
    assert retry == {**jobs.get(retry['job_id']), 'replayed': False}
    assert load(request_file)['jid'] == retry['job_id']
    assert Jobs(Workspace(tmp_path)).create(**payload, request_id=request_id) == {**retry, 'replayed': True}


@pytest.mark.parametrize('legacy_request', [False, True], ids=['new-request', 'legacy-request'])
def test_create_replays_the_same_job_after_checkpoint_edits(tmp_path, legacy_request):
    w = Workspace(tmp_path)
    w.init()
    jobs = Jobs(w)
    payload, request_id, request_file = _create_request(w)
    if legacy_request:
        original = jobs.create(**payload)
        original.pop('create_request_key')
        jobs.persist(original)
        put_json(request_file, dict(schema_version=1, payload=payload, jid=original['job_id']))
    else:
        original = jobs.create(**payload, request_id=request_id)

    current = jobs.checkpoint(original['job_id'], original['revision'], dict(
        title='实施方案', goal='交付实施方案', acceptance=['有现场数据'], last_agent='kimi',
    ))

    replay = Jobs(Workspace(tmp_path)).create(**payload, request_id=request_id)
    assert replay == {**current, 'replayed': True}
    assert replay['job_id'] == original['job_id']
    assert replay['revision'] == 2
