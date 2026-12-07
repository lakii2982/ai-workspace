import json
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

from aiws import platform_runtime
from aiws.core import Error, Workspace, digest, now
from aiws.jobs import Jobs
from aiws.projects import Projects
from aiws.service import Service


@pytest.fixture
def project_job(tmp_path):
    service = Service(tmp_path)
    service.call('init', {})
    project = service.call('create_project', {'name': '报价'})
    scope = dict(project_ids=[project['project_id']], include_company=False, include_professional=False)
    job = service.call('create_job', dict(title='工作稿', goal='准备报价', scope=scope))
    return service, project, job


def checkout(service, project, job):
    edit = service.call('checkout_draft', dict(jid=job['job_id'], project_id=project['project_id'],
                                               name='quote.txt', create=True))
    service.w.path(edit['path']).write_bytes(b'quote draft')
    return edit


def test_commit_draft_limits_metadata_reads_and_validations(project_job, monkeypatch):
    service, project, job = project_job
    jid = job['job_id']
    for name in ('pricing-notes.txt', 'customer-notes.txt'):
        service.call('write_work_file', dict(jid=jid, project_id=project['project_id'], name=name, content=name))
    before = Jobs(Workspace(service.w.root)).get(jid)
    assert len(before['artifacts']) == 2
    edit = checkout(service, project, job)
    reads = Counter()
    validations = Counter()
    read_file = platform_runtime._read_file_bytes
    validate = Jobs.validate

    def track_read(path):
        reads[Path(path).name] += 1
        return read_file(path)

    def track_validation(jobs, record):
        if record['job_id'] == jid:
            validations[record['revision']] += 1
        return validate(jobs, record)

    with monkeypatch.context() as request:
        request.setattr(platform_runtime, '_read_file_bytes', track_read)
        request.setattr(Jobs, 'validate', track_validation)
        saved = service.call('commit_draft', dict(jid=jid, copy_id=edit['copy_id']))

    assert 1 <= reads['job.json'] <= 2, reads
    assert reads['.project.json'] == 1, reads
    assert 1 <= validations[before['revision']] <= 2, validations
    assert validations[saved['job_revision']] == 1, validations  # Validate the outgoing write as well.
    assert saved['job_revision'] == before['revision'] + 1
    assert saved['path'] == edit['source']
    target = service.w.path(saved['path'])
    assert target.read_bytes() == b'quote draft'
    assert saved['hash'] == digest(target)
    stored = Jobs(Workspace(service.w.root)).get(jid)
    assert stored['revision'] == saved['job_revision']
    committed = {key: value for key, value in saved.items() if key != 'job_revision'}
    assert stored['artifacts'] == before['artifacts'] + [committed]


def test_project_rename_refreshes_lookup_and_listing(project_job):
    service, project, _ = project_job
    workspace = service.w
    pid = project['project_id']
    original = Projects(workspace).get(pid)
    assert workspace.projects()[0]['name'] == original['name']

    renamed = Projects(workspace).update(pid, original['state_hash'], {'name': '新方案', 'aliases': ['新名称']})

    assert workspace.project_for(pid)['name'] == '新方案'
    assert workspace.project_query('新名称')['items'][0]['project_id'] == pid
    assert workspace.project_query(original['name'])['items'] == []
    assert Projects(workspace).get(pid) == renamed


def test_checkpoint_and_persist_refresh_other_jobs_helpers(project_job):
    service, _, job = project_job
    workspace = service.w
    jid = job['job_id']
    reader = Jobs(workspace)
    writer = Jobs(workspace)
    initial = reader.get(jid)

    saved = writer.checkpoint(jid, initial['revision'], {'next_steps': ['核对报价']})

    assert saved['revision'] == initial['revision'] + 1
    assert reader.get(jid) == saved
    with workspace.lock('job:' + jid):
        updated = dict(writer.get(jid), next_steps=['提交报价'], revision=saved['revision'] + 1, updated_at=now())
        writer.persist(updated)
    assert reader.get(jid) == updated


def test_second_workspace_changes_are_visible_to_existing_readers(project_job):
    service, project, job = project_job
    pid, jid = project['project_id'], job['job_id']
    workspace = service.w
    old_project = Projects(workspace).get(pid)
    old_job = Jobs(workspace).get(jid)
    other = Workspace(workspace.root)

    renamed = Projects(other).update(pid, old_project['state_hash'], {'name': '另一工作区改名'})
    saved = Jobs(other).checkpoint(jid, old_job['revision'], {'next_steps': ['另一工作区更新']})

    assert workspace.projects()[0]['name'] == renamed['name']
    assert Projects(workspace).get(pid) == renamed
    assert Jobs(workspace).get(jid) == saved

    # Emulate a direct, in-place edit of the canonical job file.
    Jobs(other).file(jid).write_text(json.dumps(dict(saved, status='invalid')), encoding='utf-8')
    with pytest.raises(Error) as invalid:
        Jobs(workspace).get(jid)
    assert invalid.value.code == 'INVALID_DATA'


def test_external_project_identity_change_invalidates_job_scope(project_job):
    service, project, job = project_job
    workspace = service.w
    jid = job['job_id']
    reader = Jobs(workspace)
    assert reader.get(jid)['scope']['project_ids'] == [project['project_id']]

    marker = workspace.path(Path(project['path']) / '.project.json')
    metadata = json.loads(marker.read_bytes())
    marker.write_text(json.dumps(dict(metadata, project_id='PRJ-9999')), encoding='utf-8')

    with pytest.raises(Error) as invalid:
        reader.get(jid)
    assert invalid.value.code == 'INVALID_SCOPE'


@pytest.mark.parametrize('link_parent', [False, True], ids=['artifact', 'parent'])
def test_cached_job_rejects_new_symlink_in_artifact_path(project_job, link_parent):
    service, project, job = project_job
    workspace = service.w
    jid = job['job_id']
    artifact = service.call('write_work_file', dict(jid=jid, project_id=project['project_id'],
                                                    name='quote.txt', content='报价'))
    reader = Jobs(workspace)
    assert reader.get(jid)['artifacts'][0]['path'] == artifact['path']

    path = workspace.path(artifact['path'])
    target = path.parent if link_parent else path
    moved = target.with_name('moved-' + target.name)
    target.rename(moved)
    target.symlink_to(moved, target_is_directory=link_parent)

    with pytest.raises(Error) as invalid:
        reader.get(jid)
    assert invalid.value.code == 'OUT_OF_ROOT'


def test_cached_job_and_project_are_isolated_from_caller_mutation(project_job):
    service, project, job = project_job
    workspace = service.w
    pid, jid = project['project_id'], job['job_id']

    Jobs(workspace).get(jid)['scope']['project_ids'].clear()
    workspace.project_for(pid)['aliases'].append('未保存别名')
    workspace.projects()[0]['aliases'].append('未保存列表别名')

    assert Jobs(workspace).get(jid)['scope']['project_ids'] == [pid]
    assert workspace.project_for(pid)['aliases'] == []
    assert workspace.projects()[0]['aliases'] == []


def test_commit_draft_merges_with_job_written_before_lock_acquisition(project_job, monkeypatch):
    service, project, job = project_job
    edit = checkout(service, project, job)
    jid = job['job_id']
    other = Workspace(service.w.root)
    lock = Workspace.lock
    checkpoint = None

    @contextmanager
    def lock_after_checkpoint(workspace, key):
        nonlocal checkpoint
        if workspace is not other and key == 'job:' + jid and checkpoint is None:
            checkpoint = Jobs(other).checkpoint(jid, job['revision'], {'next_steps': ['另一写入者的进度']})
        with lock(workspace, key):
            yield

    monkeypatch.setattr(Workspace, 'lock', lock_after_checkpoint)
    saved = service.call('commit_draft', dict(jid=jid, copy_id=edit['copy_id']))

    assert checkpoint is not None
    assert saved['job_revision'] == checkpoint['revision'] + 1
    latest = Jobs(other).get(jid)
    assert latest['revision'] == saved['job_revision']
    assert latest['next_steps'] == checkpoint['next_steps']
    assert [artifact['path'] for artifact in latest['artifacts']] == [saved['path']]
