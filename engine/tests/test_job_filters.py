"""list_jobs 的状态契约：合法枚举、all/None 等价、未知值统一报错。"""
import pytest

from aiws.core import Error, Workspace
from aiws.jobs import Jobs
from aiws.service import Service

STATUSES = ('new', 'in_progress', 'review', 'blocked', 'completed', 'cancelled', 'active', 'all')


def scope(*pids):
    return dict(include_company=False, include_professional=False,
                project_ids=list(pids), topic_ids=[])


def workspace(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    return w, w.project_create('筛选项目')


def set_status(w, jid, status):
    job = Jobs(w).get(jid)
    job['status'] = status
    Jobs(w).persist(job)


def test_all_and_none_mean_no_status_filter(tmp_path):
    w, p = workspace(tmp_path)
    open_job = Jobs(w).create('待处理', '目标', scope(p['project_id']))['job_id']
    done = Jobs(w).create('已完成', '目标', scope(p['project_id']))['job_id']
    cancelled = Jobs(w).create('已取消', '目标', scope(p['project_id']))['job_id']
    set_status(w, done, 'completed')
    set_status(w, cancelled, 'cancelled')
    s = Service(tmp_path)
    everything = s.call('list_jobs', dict(status='all'))['items']
    omitted = s.call('list_jobs', dict(status=None))['items']
    assert {x['job_id'] for x in everything} == {open_job, done, cancelled}
    assert everything == omitted
    active = s.call('list_jobs', dict(status='active'))['items']
    assert [x['job_id'] for x in active] == [open_job]
    completed = s.call('list_jobs', dict(status='completed'))['items']
    assert [x['job_id'] for x in completed] == [done]


@pytest.mark.parametrize('bad', ['', 'bogus', 'ACTIVE', 'pending'])
def test_unknown_status_is_rejected_with_allowed_values(tmp_path, bad):
    w, p = workspace(tmp_path)
    Jobs(w).create('任务', '目标', scope(p['project_id']))
    with pytest.raises(Error) as raised:
        Service(tmp_path).call('list_jobs', dict(status=bad))
    assert raised.value.code == 'INVALID_ARGUMENT'
    for value in STATUSES:
        assert value in raised.value.message
