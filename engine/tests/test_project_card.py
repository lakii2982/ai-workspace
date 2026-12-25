"""Project card projection, feedback window, and publication atomicity."""
import datetime as dt
import subprocess
import sys

import pytest

from aiws import project_card
from aiws.core import Error, Workspace
from aiws.files import Files
from aiws.memories import Memories
from aiws.projects import Projects
from aiws.service import Service
from aiws.tasks import Tasks


@pytest.fixture
def work(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    project = Projects(w).create('青瞳')
    pid = project['project_id']
    tasks = Tasks(w)
    created = tasks.create(pid, '报价')
    path = w.root / project['path'] / '记忆' / 'PROJECT_CARD.md'
    assert not path.exists() and created['project_card'] == project_card.EMPTY
    return tasks, pid, created['task']['task_id'], path


def test_publish_inherit_then_confirm(work):
    tasks, pid, tid, path = work
    service = Service(tasks.w.root)
    files = Files(tasks.w)
    files.write_file(pid, '报价.md', b'first', task_id=tid)
    params = dict(action='publish', project_id=pid, task_id=tid, source='报价.md')
    service.call('publish_deliverable', params)
    assert tasks.get(tid)['status'] == 'in_progress' and not path.exists()
    tasks.update(tid, decisions=['原检查点'])
    service.call('publish_deliverable', dict(params, decisions=[
        {'text': '含税 13%', 'section': '硬约束与口径', 'confidence': 'confirmed'},
        '暂按 A 版', {'text': '库存待核', 'section': '踩坑与卡点'}]))
    original = path.read_text(encoding='utf-8')
    assert original.startswith('## 硬约束与口径\n- [confirmed] [JOB-0001] 含税 13%')
    assert '## 踩坑与卡点\n- [tentative] [JOB-0001] 库存待核' in original
    task = tasks.get(tid)
    assert task['handed_off_at'] and task['decisions'] == ['原检查点', '含税 13%', '暂按 A 版', '库存待核']
    second = tasks.create(pid, '复核')
    assert original == second['project_card'] == tasks.workspace_context(task_id=tid)['project_card']
    assert second['pending_confirm'] == [{'task_id': tid, 'title': '报价'}]
    tasks.update(tid, decisions=[' 暂按  ａ \n版 ', '含税 13%'])
    assert path.read_text(encoding='utf-8') == original and len(list((path.parent / '.history').glob('*.md'))) == 1
    other = second['task']['task_id']
    tasks.update(other, handoff_note='暂按 A 版')
    result = service.call('manage_task', dict(action='update', task_id=tid, confirm_handoff=True))
    assert result['task']['status'] == 'completed'
    context = tasks.workspace_context(project=pid)
    assert context['project_card'].count('[confirmed] [JOB-0001]') == 4
    assert context['project_card'].count('[tentative]') == 1
    assert [row['task_id'] for row in context['pending_confirm']] == [other]
    assert original in [p.read_text(encoding='utf-8') for p in (path.parent / '.history').glob('*.md')]
    service.call('publish_deliverable', dict(params, task_id=tid, confirm_handoff=True, handoff_note='已核'))
    assert '[confirmed] [JOB-0001] 已核' in path.read_text(encoding='utf-8')
    tasks.update(other, status='completed')
    assert '[tentative]' not in path.read_text(encoding='utf-8')


def test_time_boundary_paging_revival_and_old_database(work, monkeypatch):
    tasks, pid, tid, path = work
    with tasks.w.db().connect(write=True) as conn:
        conn.execute('ALTER TABLE tasks DROP COLUMN handed_off_at')
    assert tasks.list()['total'] == 1
    assert tasks.workspace_context(project=pid)['pending_confirm'] == []
    task = tasks.update(tid, handoff_note='现场尺寸待核')['task']
    stamp = dt.datetime.fromisoformat(task['handed_off_at'])
    end = stamp + dt.timedelta(days=14)
    monkeypatch.setattr(project_card, 'now', lambda: end.isoformat())
    assert tasks.list()['total'] == 1
    assert tasks.workspace_context(project=pid)['pending_confirm'][0]['task_id'] == tid
    monkeypatch.setattr(project_card, 'now', lambda: (end + dt.timedelta(microseconds=1)).isoformat())
    second = tasks.create(pid, '复核')
    assert not second['pending_confirm']
    active = tasks.list(project_id=pid, limit=1)
    assert active['total'] == 1 and not active['has_more'] and active['dormant_handed_off_count'] == 1
    assert tasks.list(query='复核')['dormant_handed_off_count'] == 0
    assert tasks.list(status='handed_off')['items'] == [task]
    assert tasks.list(status='all')['total'] == 2
    assert tasks.workspace_context(task_id=tid)['task'] == task
    assert tasks.workspace_context(project=pid)['dormant_handed_off_count'] == 1
    assert tasks.workspace_context(query='报价')['dormant_handed_off_count'] == 1
    assert tasks.workspace_context(project=pid, query='报价')['status'] == 'project_overview'
    assert 'handed_off_at' not in tasks.update(tid, status='in_progress')['task']
    assert tasks.list()['total'] == 2 and '[tentative]' in path.read_text(encoding='utf-8')


def test_manual_and_memory_scope(work):
    tasks, pid, tid, path = work
    path.write_text(project_card.EMPTY + '- [tentative] 手写\n', encoding='utf-8')
    memories = Memories(tasks.w)
    for n in range(6):
        memories.save(f'fact{n}', f'税率 {n}', project_id=pid)
    memories.save('tax', '税率 13%', project_id=pid, pinned=True)
    tasks.update(tid, decisions=['税率 １３%'], status='completed')
    ctx = tasks.workspace_context(project=pid)
    assert '[tentative] 手写' in ctx['project_card']
    assert len(ctx['memory_index']) == 2 and ctx['memory_omitted_count'] == 5
    assert all(note['summary'] != '税率 13%' for note in ctx['memory_index'])
    assert memories.list(pid)['total'] == 7
    assert len(tasks.workspace_context(project=pid, legacy_output=True)['memory_index']) == 7
    other = Projects(tasks.w).create('乙')['project_id']
    assert '税率' not in tasks.create(other, '独立报价')['project_card']
    with pytest.raises(Error):
        memories.save('project_card', '覆盖', project_id=pid)
    path.write_bytes(b'# unknown format')
    assert tasks.workspace_context(project=pid)['project_card_warning']['code'] == 'PROJECT_CARD_INVALID'
    with pytest.raises(Error, match='PROJECT_CARD'):
        tasks.update(tid, decisions=['新内容'])
    assert path.read_bytes() == b'# unknown format'


def test_limit_rolls_back_task_and_publication(work):
    tasks, pid, tid, path = work
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'first', task_id=tid)
    pub = files.publish(pid, tid, 'a.md', decisions=[str(i) for i in range(20)])
    original, task = path.read_bytes(), tasks.get(tid)
    files.write_file(pid, 'a.md', b'next', task_id=tid, expected_hash=pub['file_hash'])
    with pytest.raises(Error) as exc:
        files.publish(pid, tid, 'a.md', handoff_note='第二十一条')
    assert exc.value.code == 'PROJECT_CARD_LIMIT'
    assert (tasks.w.root / pub['target_path']).read_bytes() == b'first'
    assert files.list_publications(pid)['total'] == 1
    assert path.read_bytes() == original and tasks.get(tid) == task
    path.unlink()
    with pytest.raises(Error) as exc:
        tasks.update(tid, decisions=['界' * 1024])
    assert exc.value.code == 'PROJECT_CARD_LIMIT'
    assert not path.exists() and tasks.get(tid) == task


def test_checkpoint_failure_restores_card(work, monkeypatch):
    tasks, pid, tid, path = work
    before = tasks.update(tid, handoff_note='待核')['task']
    saved = path.read_bytes()

    def fail(*args):
        raise OSError('broken snapshot')

    monkeypatch.setattr(Files, '_checkpoint', fail)
    with pytest.raises(OSError):
        tasks.update(tid, confirm_handoff=True)
    assert path.read_bytes() == saved and tasks.get(tid) == before


def test_interrupted_publish_recovers_card_once(work):
    tasks, pid, tid, path = work
    files = Files(tasks.w)
    files.write_file(pid, 'draft.md', b'v1', task_id=tid)
    script = """
import os, sys
from aiws.core import Workspace
from aiws.files import Files
Files._finish_publication = lambda *args: os._exit(23)
Files(Workspace(sys.argv[1])).publish(sys.argv[2], sys.argv[3], 'draft.md', decisions=['choice'])
"""
    child = subprocess.run([sys.executable, '-c', script, str(tasks.w.root), pid, tid], timeout=20)
    assert child.returncode == 23 and not path.exists()
    for _ in range(2):
        assert files.list_publications(pid)['total'] == 1
        assert tasks.get(tid)['status'] == 'handed_off'
        assert path.read_text(encoding='utf-8').count('[tentative] [JOB-0001] choice') == 1


def test_pending_only_recent_tentative_tasks(work):
    tasks, pid, tid, path = work
    for i in range(4):
        task = tasks.create(pid, str(i), status='handed_off')['task']
        tasks.update(task['task_id'], decisions=['待核'])
    tasks.update(tid, status='handed_off', decisions=[{'text': '已核', 'confidence': 'confirmed'}])
    assert [r['title'] for r in tasks.workspace_context(project=pid)['pending_confirm']] == ['3', '2', '1']
    for args in ({'confirm_handoff': 'false'}, {'decisions': [{'text': 'a', 'confidence': 'unknown'}]},
                 {'status': 'cancelled', 'confirm_handoff': True}, {'handoff_note': 1}):
        with pytest.raises(Error) as exc:
            tasks.update(tid, **args)
        assert exc.value.code == 'INVALID_ARGUMENT'
