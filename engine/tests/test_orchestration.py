import json
import subprocess
import sys
from copy import deepcopy
from unittest.mock import patch

import pytest

from aiws.core import Error, load, put_json
from aiws.jobs import Jobs
from aiws.service import Service

AT = '2026-12-01T01:30:00.000Z'


def work_graph(jid, root):
    artifact = dict(ref='工作稿/结果.md', sha256='a' * 64, name='结果.md', mime='text/markdown')
    run = dict(id='external-01', source='bridge', agent='local-agent', protocol='local', status='succeeded',
               startedAt=AT, endedAt=AT)
    evidence = dict(hashes=[artifact['sha256']], evidence='审阅证据', at=AT)
    execution = dict(id='01.Run', title='执行', source='bridge', plannedAgent='local-agent', dependencies=[],
                     status='succeeded', attempt=2, dispatchKey='dispatch-02', actualAgent='local-agent',
                     actualProtocol='local', run=run, artifacts=[artifact], observed=evidence,
                     acceptance={**evidence, 'status': 'accepted'}, updatedAt=AT,
                     previousAttempts=[dict(attempt=1, run={**run, 'id': 'external-00', 'status': 'failed'},
                                            artifacts=[], reason='重派')])
    review = dict(id='Review-1', title='审核', source='supervisor', plannedAgent='supervisor',
                  dependencies=[execution['id']], status='succeeded', attempt=0, artifacts=[], updatedAt=AT)
    return dict(jid=jid, title='手工验收', workRoot=str(root), version=3, createdAt=AT, updatedAt=AT,
                nodes={execution['id']: execution, review['id']: review},
                events=[dict(at=AT, type='run_succeeded', nodeId=execution['id'], summary='已结束',
                             dedupeKey='observe-01'),
                        dict(at=AT, type='historic', nodeId='old-step', summary='保留历史节点事件')],
                delivery={**evidence, 'confirmedAt': AT}, halt=dict(reason='人工停止', at=AT, confirmedAt=AT))


@pytest.fixture
def local_job(tmp_path):
    service = Service(tmp_path)
    service.call('init', {})
    project = service.call('create_project', {'name': '编排测试'})
    scope = dict(project_ids=[project['project_id']], include_company=False, include_professional=False, topic_ids=[])
    job = service.call('create_job', {'title': '现场演示', 'goal': '验证', 'scope': scope})
    return service, project, job


@pytest.fixture
def validation_calls():
    with (
        patch.object(Jobs, '_validate_orchestration', wraps=Jobs._validate_orchestration) as graph,
        patch.object(Jobs, '_validate_work_root', autospec=True, side_effect=Jobs._validate_work_root) as root,
    ):
        yield graph, root


def test_orchestration_legacy_task_roundtrip_and_replay(local_job):
    service, project, job = local_job
    jid = job['job_id']
    path = Jobs(service.w).file(jid)
    legacy = load(path)
    # Older task records may predate task directory labels as well as orchestration.
    legacy.pop('directory_name')
    put_json(path, legacy)
    root = service.w.path(project['path'] + '/工作/' + jid)
    graph = work_graph(jid, root)
    assert service.call('get_orchestration', dict(jid=jid)) == dict(job_id=jid, revision=1, orchestration=None)
    assert load(path) == legacy

    request = dict(jid=jid, revision=1, plan=graph)
    saved = service.call('save_orchestration', request)
    assert saved == dict(job_id=jid, revision=2, orchestration=graph)
    fresh = Service(service.w.root)
    assert fresh.call('get_orchestration', dict(jid=jid)) == saved
    assert fresh.call('save_orchestration', request) == {**saved, 'replayed': True}
    assert 'orchestration' not in fresh.call('resume_job', dict(jid=jid))
    fresh.call('checkpoint_job', dict(jid=jid, revision=2, patch={'next_steps': ['继续检查']}))
    # A stale request never applied at that revision must still conflict, even
    # when its proposed plan matches the current one byte for byte.
    with pytest.raises(Error) as stale:
        fresh.call('save_orchestration', {**request, 'revision': 2})
    assert stale.value.code == 'CONFLICT'

    newer = {**graph, 'version': 4, 'title': '后续计划'}
    latest_request = dict(jid=jid, revision=3, plan=newer, lease_token='optional-local-token')
    latest = fresh.call('save_orchestration', latest_request)
    assert fresh.call('save_orchestration', latest_request) == {**latest, 'replayed': True}
    with pytest.raises(Error) as wrong_token:
        fresh.call('save_orchestration', {**latest_request, 'lease_token': 'different-token'})
    assert wrong_token.value.code == 'CONFLICT'
    assert fresh.call('save_orchestration', request) == {**latest, 'replayed': True}
    assert fresh.call('get_orchestration', dict(jid=jid)) == latest


def test_orchestration_reuses_validation_receipt(local_job, validation_calls):
    service, project, job = local_job
    validate_graph, validate_root = validation_calls
    jid = job['job_id']
    jobs = Jobs(service.w)
    path = jobs.file(jid)
    graph = work_graph(jid, service.w.path(project['path'] + '/工作/' + job['directory_name']))
    claim = service.call('claim_job', dict(jid=jid, owner='NEXT', revision=1))
    saved = service.call('save_orchestration', dict(jid=jid, revision=claim['revision'], plan=graph,
                                                   lease_token=claim['lease']['token']))
    before = path.read_bytes()
    assert (validate_graph.call_count, validate_root.call_count) == (1, 1)
    assert service.call('get_orchestration', dict(jid=jid)) == saved
    assert jobs.get_orchestration(jid) == saved
    assert (validate_graph.call_count, validate_root.call_count) == (1, 1)
    assert path.read_bytes() == before

    legacy = load(path)
    legacy.pop('orchestration_receipt')
    put_json(path, legacy)
    before = path.read_bytes()
    assert jobs.get_orchestration(jid) == saved
    assert (validate_graph.call_count, validate_root.call_count) == (2, 2)
    assert jobs.get_orchestration(jid) == saved
    assert (validate_graph.call_count, validate_root.call_count) == (2, 2)
    for expected_calls in (3, 4):
        assert service.call('get_orchestration', dict(jid=jid)) == saved
        assert (validate_graph.call_count, validate_root.call_count) == (expected_calls, expected_calls)
    assert path.read_bytes() == before


def test_orchestration_validation_receipt_invalidates_on_revision_change(local_job, validation_calls):
    service, project, job = local_job
    validate_graph, validate_root = validation_calls
    jid = job['job_id']
    jobs = Jobs(service.w)
    path = jobs.file(jid)
    graph = work_graph(jid, service.w.path(project['path'] + '/工作/' + job['directory_name']))
    saved = service.call('save_orchestration', dict(jid=jid, revision=1, plan=graph))
    assert jobs.get_orchestration(jid) == saved
    assert (validate_graph.call_count, validate_root.call_count) == (1, 1)

    current = saved
    # The first checkpoint invalidates the saved receipt. The second also
    # invalidates the in-memory result of the first recomputation.
    for expected_calls, next_step in enumerate(('继续检查', '完成复核'), start=2):
        checkpoint = service.call('checkpoint_job', dict(jid=jid, revision=current['revision'],
                                                         patch={'next_steps': [next_step]}))
        assert checkpoint['revision'] == current['revision'] + 1
        before = path.read_bytes()
        current = {**current, 'revision': checkpoint['revision']}
        assert jobs.get_orchestration(jid) == current
        assert (validate_graph.call_count, validate_root.call_count) == (expected_calls, expected_calls)
        assert jobs.get_orchestration(jid) == current
        assert (validate_graph.call_count, validate_root.call_count) == (expected_calls, expected_calls)
        assert path.read_bytes() == before


def test_orchestration_validation_receipt_rejects_tampered_graph(local_job, validation_calls):
    service, project, job = local_job
    validate_graph, validate_root = validation_calls
    jid = job['job_id']
    jobs = Jobs(service.w)
    path = jobs.file(jid)
    graph = work_graph(jid, service.w.path(project['path'] + '/工作/' + job['directory_name']))
    saved = service.call('save_orchestration', dict(jid=jid, revision=1, plan=graph))
    assert jobs.get_orchestration(jid) == saved
    assert (validate_graph.call_count, validate_root.call_count) == (1, 1)

    edited = load(path)
    edited['orchestration']['title'] = '现场调整'
    put_json(path, edited)
    before = path.read_bytes()
    current = {**saved, 'orchestration': edited['orchestration']}
    assert jobs.get_orchestration(jid) == current
    assert (validate_graph.call_count, validate_root.call_count) == (2, 2)
    assert jobs.get_orchestration(jid) == current
    assert (validate_graph.call_count, validate_root.call_count) == (2, 2)
    assert path.read_bytes() == before

    edited['orchestration']['nodes']['01.Run']['dependencies'] = ['Review-1']
    put_json(path, edited)
    before = path.read_bytes()
    with pytest.raises(Error, match='cycle') as failure:
        jobs.get_orchestration(jid)
    assert failure.value.code == 'INVALID_DATA'
    assert validate_graph.call_count == 3
    assert path.read_bytes() == before

    edited.pop('orchestration')
    for revision in (saved['revision'], saved['revision'] + 1):
        put_json(path, {**edited, 'revision': revision})
        with pytest.raises(Error) as missing:
            jobs.get_orchestration(jid)
        assert missing.value.code == 'INVALID_DATA'


@pytest.mark.parametrize('invalid', ['jid', 'other-job', 'relative', 'symlink', 'identity', 'unknown-dependency',
                                     'duplicate-dependency', 'cycle', 'source', 'intake', 'agents', 'not-json'])
def test_orchestration_validation_is_non_mutating(local_job, invalid):
    service, project, job = local_job
    jid = job['job_id']
    root = service.w.path(project['path'] + '/工作/' + job['directory_name'])
    graph = work_graph(jid, root)
    if invalid == 'symlink':
        alternate = root.with_name('其他工作区')
        alternate.mkdir()
        root.symlink_to(alternate, target_is_directory=True)
    elif invalid == 'jid':
        graph['jid'] = 'JOB-9999'
    elif invalid == 'other-job':
        graph['workRoot'] = str(root.with_name('JOB-9999'))
    elif invalid == 'relative':
        graph['workRoot'] = str(root.relative_to(service.w.root))
    elif invalid == 'identity':
        graph['nodes']['01.Run']['id'] = 'different'
    elif invalid == 'unknown-dependency':
        graph['nodes']['Review-1']['dependencies'] = ['does-not-exist']
    elif invalid == 'duplicate-dependency':
        graph['nodes']['Review-1']['dependencies'] = ['01.Run', '01.Run']
    elif invalid == 'cycle':
        graph['nodes']['01.Run']['dependencies'] = ['Review-1']
    elif invalid == 'source':
        graph['nodes']['01.Run']['source'] = ['bridge']
    elif invalid == 'not-json':
        graph['nodes']['01.Run']['unexpected'] = float('nan')
    else:
        graph[invalid] = {}
    with pytest.raises(Error) as failure:
        service.call('save_orchestration', dict(jid=jid, revision=1, plan=graph))
    assert failure.value.code in {'INVALID_ARGUMENT', 'INVALID_SCOPE', 'OUT_OF_ROOT'}
    assert service.call('get_orchestration', dict(jid=jid)) == dict(job_id=jid, revision=1, orchestration=None)


def test_orchestration_concurrent_cas_uses_one_winning_job_revision(local_job):
    service, project, job = local_job
    jid = job['job_id']
    root = service.w.path(project['path'] + '/工作/' + job['directory_name'])
    graph = work_graph(jid, root)
    command = [sys.executable, '-m', 'aiws', '--workspace', str(service.w.root),
               'call', 'save_orchestration', '--params', '-']
    writers = [subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
               for _ in range(2)]
    # Submit both requests before waiting for either process to return.
    for index, writer in enumerate(writers):
        plan = deepcopy(graph)
        plan['title'] += str(index)
        writer.stdin.write(json.dumps(dict(jid=jid, revision=1, plan=plan)))
        writer.stdin.close()
        writer.stdin = None
    replies = [json.loads(writer.communicate(timeout=20)[0]) for writer in writers]
    winners = [reply['result'] for reply in replies if reply['ok']]
    assert len(winners) == 1 and winners[0]['revision'] == 2
    assert [reply['error']['code'] for reply in replies if not reply['ok']] == ['CONFLICT']
    assert service.call('get_orchestration', dict(jid=jid)) == winners[0]


def test_orchestration_existing_lease_required(local_job):
    service, project, job = local_job
    jid = job['job_id']
    graph = work_graph(jid, service.w.path(project['path'] + '/工作/' + job['directory_name']))
    claim = service.call('claim_job', dict(jid=jid, owner='NEXT', revision=1))
    request = dict(jid=jid, revision=claim['revision'], plan=graph)
    with pytest.raises(Error) as failure:
        service.call('save_orchestration', request)
    assert failure.value.code == 'LEASE_REQUIRED'
    saved = service.call('save_orchestration', {**request, 'lease_token': claim['lease']['token']})
    assert saved == dict(job_id=jid, revision=3, orchestration=graph)
