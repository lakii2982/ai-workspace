import json
import subprocess
import sys

import pytest
from reportlab.pdfgen.canvas import Canvas

from aiws.core import Error, Workspace
from aiws.git_store import GitStore
from aiws.jobs import Jobs
from aiws.retrieval import Retrieval
from aiws.service import Service

def test_scanned_page_and_index_failure(tmp_path):
    w=Workspace(tmp_path);w.init();p=w.project_create('失败样本')
    c=Canvas(str(w.root/p['path']/'资料/scan.pdf'));c.rect(20,20,100,100,fill=1);c.showPage();c.save()
    result=Retrieval(w).update()
    assert result['failures'][0]['code']=='PARSE_LIMITED'
    db=w.path('.workspace/index/sources.sqlite');db.write_bytes(b'broken database')
    run=subprocess.run([sys.executable,'-m','aiws','--workspace',str(tmp_path),'doctor'],capture_output=True,text=True)
    assert run.returncode==1 and json.loads(run.stdout)['error']['code']=='INTERNAL_ERROR'


@pytest.fixture
def checkpoint_project(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.init()
    project = workspace.project_create('检查点')
    project_id = project['project_id']
    scope = dict(project_ids=[project_id], include_company=False,
                 include_professional=False, topic_ids=[])
    job = Jobs(workspace).create('完善方案', '记录工作进展', scope)
    store = GitStore(workspace, project_id)
    store.initialize()
    return Service(tmp_path), store, job


def checkpoint_refs(store):
    output = subprocess.check_output([
        'git', '-C', str(store.root), 'for-each-ref', '--format=%(refname) %(objectname)',
        'refs/aiws/checkpoints',
    ], text=True)
    return dict(line.split() for line in output.splitlines())


def test_invalid_work_checkpoint_can_retry_same_revision_after_file_edit(checkpoint_project):
    service, store, job = checkpoint_project
    jid, revision = job['job_id'], job['revision']
    ref = f'refs/aiws/checkpoints/{jid}-{revision + 1}'
    path = '资料/draft.md'
    draft = store.root / path
    draft.write_bytes(b'first attempt')

    with pytest.raises(Error, match='Invalid transition') as error:
        service.call('save_work_checkpoint', dict(jid=jid, revision=revision, patch={'status': 'review'}))

    assert error.value.code == 'INVALID_STATE'
    failed_ref = subprocess.run(['git', '-C', str(store.root), 'rev-parse', '--verify', ref],
                                capture_output=True)
    assert failed_ref.returncode != 0
    assert Jobs(service.w).get(jid)['revision'] == revision

    draft.write_bytes(b'updated draft')
    saved = service.call('save_work_checkpoint', dict(jid=jid, revision=revision, patch={'status': 'in_progress'}))

    assert saved['revision'] == Jobs(service.w).get(jid)['revision'] == revision + 1
    assert saved['context']['checkpoint_ref'] == ref
    commit = saved['context']['checkpoint_commit']
    assert checkpoint_refs(store)[ref] == commit
    assert store.read_version(commit, path) == b'updated draft'


def test_work_checkpoint_preserves_preexisting_and_committed_refs(checkpoint_project, monkeypatch):
    service, store, job = checkpoint_project
    jid, revision = job['job_id'], job['revision']
    path = '资料/draft.md'
    draft = store.root / path
    draft.write_bytes(b'first version')
    first = service.call('save_work_checkpoint', dict(jid=jid, revision=revision, patch={'status': 'in_progress'}))

    draft.write_bytes(b'second version')
    existing = store.snapshot(checkpoint_id=f'{jid}-{revision + 2}')
    with pytest.raises(Error, match='Invalid transition') as error:
        service.call('save_work_checkpoint', dict(jid=jid, revision=first['revision'], patch={'status': 'completed'}))

    assert error.value.code == 'INVALID_STATE'
    assert checkpoint_refs(store)[existing['ref']] == existing['commit']
    assert Jobs(service.w).get(jid)['revision'] == first['revision']

    second = service.call('save_work_checkpoint', dict(jid=jid, revision=first['revision']))
    assert (first['revision'], second['revision']) == (revision + 1, revision + 2)
    first_ref = f'refs/aiws/checkpoints/{jid}-{first["revision"]}'
    first_commit = first['context']['checkpoint_commit']
    assert first['context']['checkpoint_ref'] == first_ref
    assert second['context']['checkpoint_ref'] == existing['ref']
    assert second['context']['checkpoint_commit'] == existing['commit']
    assert first_commit != existing['commit']
    assert checkpoint_refs(store) == {first_ref: first_commit, existing['ref']: existing['commit']}
    assert store.read_version(first_commit, path) == b'first version'
    assert store.read_version(existing['commit'], path) == b'second version'

    # The handoff is derived after the task record has committed.
    def fail_handoff(self, record):
        raise OSError('handoff write interrupted')

    monkeypatch.setattr(Jobs, 'handoff', fail_handoff)
    draft.write_bytes(b'third version')
    with pytest.raises(OSError, match='handoff write interrupted'):
        service.call('save_work_checkpoint', dict(jid=jid, revision=second['revision']))

    committed = Jobs(service.w).get(jid)
    assert committed['revision'] == revision + 3
    third_ref = f'refs/aiws/checkpoints/{jid}-{committed["revision"]}'
    third_commit = committed['context']['checkpoint_commit']
    assert committed['context']['checkpoint_ref'] == third_ref
    assert checkpoint_refs(store)[third_ref] == third_commit
    assert store.read_version(third_commit, path) == b'third version'
