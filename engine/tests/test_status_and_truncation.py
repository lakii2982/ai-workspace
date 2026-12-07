import pytest

from aiws.core import Error, Workspace
from aiws.jobs import Jobs
from aiws.service import Service, _brief_omissions


ACCEPTANCE = '交付已核对'
TRANSITIONS = {
    'new': {'new', 'in_progress', 'review', 'blocked', 'cancelled'},
    'in_progress': {'in_progress', 'review', 'completed', 'blocked', 'cancelled'},
    'review': {'review', 'in_progress', 'completed', 'blocked', 'cancelled'},
    'blocked': {'blocked', 'in_progress', 'review', 'cancelled'},
    'completed': {'completed'},
    'cancelled': {'cancelled'},
}


@pytest.fixture
def task(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.init()
    jobs = Jobs(workspace)
    scope = dict(include_company=False, include_professional=False, project_ids=[], topic_ids=[])
    job = jobs.create('交付核对', '核对并交付方案', scope, [ACCEPTANCE])
    return jobs, Service(tmp_path), job


def checkpoint(service, job, patch, *, reopen=False, **options):
    return service.call('checkpoint_job', dict(jid=job['job_id'], revision=job['revision'],
                                               patch=patch, reopen=reopen, **options))


def move_to(service, job, status):
    if status == 'new':
        return job
    if status in ('review', 'completed'):
        job = checkpoint(service, job, {'status': 'in_progress'})
    if status == 'completed':
        job = checkpoint(service, job, {'status': 'review'})
        return checkpoint(service, job, {'status': status, 'verification': [{'criterion': ACCEPTANCE}]})
    return checkpoint(service, job, {'status': status})


@pytest.mark.parametrize('source', TRANSITIONS)
@pytest.mark.parametrize('target', TRANSITIONS)
def test_checkpoint_transition_matrix(task, source, target):
    jobs, service, job = task
    source_job = move_to(service, job, source)
    patch = {'status': target, 'verification': [{'criterion': ACCEPTANCE}]}

    if target in TRANSITIONS[source]:
        result = checkpoint(service, source_job, patch)
        assert result['status'] == target
        assert result['status_source'] == 'explicit'
        assert result['revision'] == source_job['revision'] + 1
        assert jobs.get(job['job_id'])['status'] == target
        return

    with pytest.raises(Error) as rejection:
        checkpoint(service, source_job, patch)
    assert rejection.value.code == 'INVALID_STATE'
    assert jobs.get(job['job_id'])['revision'] == source_job['revision']

    if (source, target) == ('completed', 'in_progress'):
        reopened = checkpoint(service, source_job, patch, reopen=True)
        assert reopened['status'] == 'in_progress'
        assert reopened['status_source'] == 'explicit'
        assert reopened['revision'] == source_job['revision'] + 1
    else:
        with pytest.raises(Error) as rejection:
            checkpoint(service, source_job, patch, reopen=True)
        assert rejection.value.code == 'INVALID_STATE'
        assert jobs.get(job['job_id'])['revision'] == source_job['revision']


@pytest.mark.parametrize(('source', 'before', 'patch', 'expected'), [
    pytest.param('new', {}, {}, 'in_progress', id='start'),
    pytest.param('new', {}, {'completed': ['校对完成'], 'open_issues': ['等待资料']},
                 'blocked', id='issues-take-precedence'),
    pytest.param('new', {}, {'blocked': True}, 'blocked', id='blocked-override'),
    pytest.param('blocked', {}, {}, 'blocked', id='already-blocked'),
    pytest.param('blocked', {}, {'blocked': False}, 'in_progress', id='clear-blocked-override'),
    pytest.param('blocked', {'open_issues': ['等待资料']}, {'blocked': False}, 'blocked',
                 id='issues-win-over-override'),
    pytest.param('new', {'next_steps': ['确认规格']}, {'next_steps': [], 'completed': ['规格已确认']},
                 'review', id='clear-next-steps'),
    pytest.param('in_progress', {'open_issues': ['等待资料']}, {'open_issues': [], 'completed': ['资料已核对']},
                 'review', id='clear-issues'),
    pytest.param('new', {'completed': ['资料已核对']}, {'next_steps': ['提交草案']},
                 'in_progress', id='unfinished-next-step'),
    pytest.param('new', {'completed': ['资料已核对']}, {'completed': [], 'completed_mode': 'append'},
                 'review', id='auto-uses-appended-list'),
    pytest.param('review', {'completed': ['已经交付'], 'verification': [{'criterion': ACCEPTANCE}]}, {},
                 'review', id='never-auto-completes'),
    pytest.param('completed', {}, {}, None, id='completed-requires-reopen'),
    pytest.param('cancelled', {}, {}, None, id='cancelled-is-terminal'),
])
def test_checkpoint_auto_status_uses_patched_values(task, source, before, patch, expected):
    jobs, service, job = task
    job = move_to(service, job, source)
    if before:
        job = checkpoint(service, job, before)
        assert job['status'] == source
        assert job['status_source'] == 'unchanged'

    if expected is None:
        with pytest.raises(Error) as rejection:
            checkpoint(service, job, {**patch, 'status': 'auto'})
        assert rejection.value.code == 'INVALID_STATE'
        saved = jobs.get(job['job_id'])
        assert (saved['status'], saved['revision']) == (source, job['revision'])
        if source == 'completed':
            reopened = checkpoint(service, job, {**patch, 'status': 'auto'}, reopen=True)
            assert (reopened['status'], reopened['status_source']) == ('in_progress', 'auto')
        return

    result = checkpoint(service, job, {**patch, 'status': 'auto'})
    assert (result['status'], result['status_source']) == (expected, 'auto')
    saved = jobs.get(job['job_id'])
    assert saved['status'] == expected
    assert 'status_source' not in saved
    assert 'blocked' not in saved
    if expected == 'review' and not saved.get('verification'):
        with pytest.raises(Error) as rejection:
            checkpoint(service, result, {'status': 'completed'})
        assert rejection.value.code == 'ACCEPTANCE_REQUIRED'
        assert jobs.get(job['job_id']) == saved


@pytest.mark.parametrize(('status', 'patch', 'has_hint'), [
    pytest.param('new', None, False, id='new-without-checkpoint'),
    pytest.param('new', {}, True, id='new-with-checkpoint'),
    pytest.param('new', {'completed': ['已提交方案']}, True, id='new-with-completed'),
    pytest.param('in_progress', {'completed': ['已提交方案']}, True, id='in-progress-with-completed'),
    pytest.param('in_progress', {'completed': ['已提交方案'], 'next_steps': ['待核对']}, False,
                 id='in-progress-with-next-steps'),
    pytest.param('in_progress', {}, False, id='in-progress-without-completed'),
    pytest.param('blocked', {'completed': ['已提交方案']}, False, id='blocked'),
    pytest.param('review', {'completed': ['已提交方案']}, False, id='already-in-review'),
    pytest.param('completed', {'completed': ['已提交方案']}, False, id='completed'),
    pytest.param('cancelled', {'completed': ['已提交方案']}, False, id='cancelled'),
])
def test_brief_status_hint_flags_stale_status(task, status, patch, has_hint):
    jobs, service, job = task
    job = move_to(service, job, status)
    if patch is not None:
        job = checkpoint(service, job, patch)
    brief = service.call('resume_job', {'jid': job['job_id']})
    assert brief['status'] == status
    assert ('status_hint' in brief) is has_hint
    if has_hint:
        assert "status='auto'" in brief['status_hint']
    assert 'status_hint' not in jobs.get(job['job_id'])


def test_brief_completed_omissions_count_latest_items_and_truncated_text(task, monkeypatch):
    jobs, service, job = task
    completed = ['第一项', '第二项', '第三项', '核' * 325, '第五项']
    goal = '目标' * 425
    decisions = ['交接' * 260]
    next_steps = [f'待办 {index}' for index in range(9)]
    result = checkpoint(service, job, {'completed': completed[:4], 'goal': goal,
                                       'decisions': decisions, 'next_steps': next_steps})
    result = checkpoint(service, result, {'completed': [completed[4]], 'completed_mode': 'append'})
    jid = result['job_id']

    brief = jobs.brief(jid)
    assert brief['completed'] == [completed[2], completed[3][:300], completed[4]]
    assert brief['omitted']['completed'] == {'shown': 3, 'total': 5, 'reason': 'latest 3 of 5'}
    goal_omission = {'shown': 800, 'total': 850, 'reason': 'text truncated'}
    item_omission = {'shown': 300, 'total': 325, 'reason': 'text truncated'}
    assert brief['omitted']['goal'] == goal_omission
    assert brief['omitted']['decisions'] == {'shown': 1, 'total': 1, 'reason': 'item text truncated'}
    assert brief['omitted']['next_steps'] == {'shown': 8, 'total': 9, 'reason': 'list truncated'}

    resumed = service.call('resume_job', {'jid': jid})
    assert resumed['completed'] == brief['completed']
    assert resumed['omitted'] == brief['omitted']
    for field, omission in brief['omitted'].items():
        assert resumed['truncation'][field] == omission
    assert resumed['truncation']['completed/1'] == item_omission
    assert resumed['truncation']['decisions/0'] == {'shown': 500, 'total': 520, 'reason': 'text truncated'}
    assert service.call('resume_job', {'jid': jid, 'detail': 'full'})['completed'] == completed

    legacy = {**brief, 'omitted': {'goal': 'text truncated', 'completed': 'additional content available'}}
    legacy_resume = _brief_omissions(legacy, jobs.get(jid))
    assert legacy_resume['truncation']['goal'] == goal_omission
    assert legacy_resume['truncation']['completed'] == {'shown': 3, 'total': 5, 'reason': 'list truncated'}
    assert legacy_resume['truncation']['completed/1'] == item_omission

    monkeypatch.setattr('aiws.service.BRIEF_BYTES', 3 * 1024)
    compact = service.call('resume_job', {'jid': jid})
    assert 'completed' not in compact
    assert compact['omitted']['completed'] == {'shown': 0, 'total': 5, 'reason': 'section omitted'}
    assert compact['omitted']['goal'] == {'shown': len(compact['goal']), 'total': 850,
                                          'reason': 'text truncated'}


def test_checkpoint_completed_append_keeps_order_and_deduplicates_exact_strings(task):
    jobs, service, job = task
    first = checkpoint(service, job, {'completed': ['核对', '交付', '核对']}, completed_mode='append')
    assert first['completed_mode'] == 'append'
    assert first['completed'] == ['核对', '交付']
    assert first['list_changes'] == {'completed': {'before': 0, 'after': 2, 'added': 2, 'removed': 0}}

    second = checkpoint(service, first, {'completed': ['交付', '归档', '核对 ', '归档', '核对'],
                                         'completed_mode': 'append'})
    expected = ['核对', '交付', '归档', '核对 ']
    assert second['completed'] == expected[-3:]
    assert second['list_changes'] == {'completed': {'before': 2, 'after': 4, 'added': 2, 'removed': 0}}
    saved = jobs.get(job['job_id'])
    assert saved['completed'] == expected
    assert 'completed_mode' not in saved
    assert 'list_changes' not in saved


def test_checkpoint_completed_replace_reports_counts_in_service_response(task):
    jobs, service, job = task
    before = checkpoint(service, job, {'completed': ['第一版', '已核对', '移交', '已核对'],
                                      'next_steps': ['提交', '确认'], 'decisions': ['交付 PDF']})
    result = checkpoint(service, before, {
        'completed': ['移交', '新版本', '已核对'],
        'next_steps': ['归档'],
        'open_issues': [],
    })

    assert result['completed'] == ['移交', '新版本', '已核对']
    assert result['completed_mode'] == 'replace'
    assert result['next_steps'] == ['归档']
    assert result['decisions'] == ['交付 PDF']
    assert result['list_changes'] == {
        'completed': {'before': 4, 'after': 3, 'added': 1, 'removed': 2},
        'next_steps': {'before': 2, 'after': 1, 'added': None, 'removed': None},
        'open_issues': {'before': 0, 'after': 0, 'added': None, 'removed': None},
    }
    assert jobs.get(job['job_id'])['completed'] == result['completed']
