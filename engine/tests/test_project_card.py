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
        conn.execute('ALTER TABLE tasks DROP COLUMN card_json')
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
    assert '税率 １３%' in path.read_text(encoding='utf-8')
    assert any(p.read_bytes() == b'# unknown format' for p in (path.parent / '.history').glob('*.md'))
    tasks.update(tid, decisions=['新内容'])
    assert '新内容' in path.read_text(encoding='utf-8')


def test_limit_compacts_without_rolling_back_publication(work):
    tasks, pid, tid, path = work
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'first', task_id=tid)
    pub = files.publish(pid, tid, 'a.md', decisions=[str(i) for i in range(20)])
    files.write_file(pid, 'a.md', b'next', task_id=tid, expected_hash=pub['file_hash'])
    updated = files.publish(pid, tid, 'a.md', handoff_note='第二十一条')
    assert updated['card_compacted']['archived'] == 1
    assert (tasks.w.root / pub['target_path']).read_bytes() == b'next'
    assert files.list_publications(pid)['total'] == 2
    archive = path.with_name(project_card.ARCHIVE)
    assert '[JOB-0001] 0\n' in archive.read_text(encoding='utf-8')
    result = tasks.update(tid, decisions=['界' * 1024])
    assert result['card_compacted']['archived'] == 2
    assert '界' * 1024 in archive.read_text(encoding='utf-8')
    assert len(path.read_bytes()) <= 3072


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


def test_thirty_tasks_archive_and_replay_without_loss(work):
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=[{'section': '硬约束与口径', 'confidence': 'confirmed', 'text': '含税13%'}])
    for index in range(30):
        job = tasks.create(pid, str(index))['task']['task_id']
        result = tasks.update(job, status='handed_off', decisions=[f'口径{index:02}甲', f'口径{index:02}乙'])
        if index >= 9:
            assert result['card_compacted']['archived'] == 2 * (index + 1) + 1 - 20
        assert len(path.read_bytes()) <= 3072
    archive = path.with_name(project_card.ARCHIVE)
    hot = path.read_text(encoding='utf-8')
    cold = archive.read_text(encoding='utf-8')
    assert '含税13%' in hot and hot.count('- [') == 20 and cold.count('- [') == 41
    assert '口径00甲' in cold and '口径29乙' in hot
    assert list((path.parent / '.history').glob('PROJECT_CARD_ARCHIVE-*.md'))
    assert Memories(tasks.w).list(pid)['total'] == 0
    path.unlink()
    archive.write_bytes(b'broken')
    tasks.workspace_context(project=pid)
    assert path.read_text(encoding='utf-8') == hot and archive.read_text(encoding='utf-8') == cold
    history = set((path.parent / '.history').iterdir())
    tasks.update(job, decisions=['口径29甲', '口径29乙'])
    tasks.workspace_context(project=pid)
    assert set((path.parent / '.history').iterdir()) == history
    tasks.update('JOB-0002', status='in_progress')
    assert '口径00甲' in path.read_text(encoding='utf-8')
    assert '口径00甲' not in archive.read_text(encoding='utf-8')


def test_partial_confirmation_dormancy_and_revive(work, monkeypatch):
    tasks, pid, tid, path = work
    stamp = tasks.update(tid, decisions=['甲', 'A 版'], handoff_note='乙')['task']['handed_off_at']
    svc = Service(tasks.w.root)
    result = svc.call('manage_task', dict(action='update', task_id=tid, confirm_decisions=['ａ 版']))
    assert result['task']['status'] == 'handed_off'
    assert result['confirmation'] == {'confirmed': ['A 版'], 'tentative': ['甲', '乙']}
    assert '- [confirmed] [JOB-0001] A 版' in path.read_text(encoding='utf-8')
    assert path.read_text(encoding='utf-8').count('[tentative]') == 2
    with pytest.raises(Error):
        tasks.update(tid, confirm_decisions=['甲', '无此条目'])
    assert path.read_text(encoding='utf-8').count('[tentative]') == 2
    past = dt.datetime.fromisoformat(stamp) + dt.timedelta(days=15)
    monkeypatch.setattr(project_card, 'now', lambda: past.isoformat())
    for ctx in (tasks.create(pid, '新单'), tasks.workspace_context(project=pid)):
        assert ctx['dormant_tentative_count'] == 2 and not ctx['pending_confirm']
        assert '[tentative]' not in ctx['project_card'] and 'A 版' in ctx['project_card']
    assert '乙' in tasks.create(pid, '显式找回', include_dormant=True)['project_card']
    tasks.update(tid, status='in_progress')
    assert '乙' in tasks.workspace_context(project=pid)['project_card']
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'1', task_id=tid)
    svc.call('publish_deliverable', dict(action='publish', project_id=pid, task_id=tid,
                                         source='a.md', confirm_decisions=['乙']))
    assert path.read_text(encoding='utf-8').count('[confirmed]') == 2
    assert '[tentative] [JOB-0001] 甲' in path.read_text(encoding='utf-8')


def test_write_failure_nonblocking_then_heals(work, monkeypatch):
    tasks, pid, tid, path = work
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'1', task_id=tid)

    def fail(*args):
        raise OSError('simulated read-only memory directory')

    with monkeypatch.context() as patch:
        patch.setattr(Memories, '_replace_with_history', fail)
        saved = tasks.update(tid, decisions=['甲'])
        pub = files.publish(pid, tid, 'a.md', handoff_note='乙')
        assert saved['project_card_warning'] and pub['project_card_warning']
        assert not path.exists() and files.list_publications(pid)['total'] == 1
        assert '甲' in tasks.workspace_context(project=pid)['project_card']
    tasks.workspace_context(project=pid)
    assert path.read_text(encoding='utf-8').count('[tentative]') == 2
    path.write_text(path.read_text(encoding='utf-8').replace('甲', '错误改写'), encoding='utf-8')
    tasks.create(pid, '复核')
    assert '甲' in path.read_text(encoding='utf-8') and '错误改写' not in path.read_text(encoding='utf-8')


def test_kill_after_commit_before_projection(work):
    tasks, pid, tid, path = work
    script = """
import os, sys
from aiws.core import Workspace
from aiws.project_card import Projection
from aiws.tasks import Tasks
Projection.refresh = lambda *args: os._exit(23)
Tasks(Workspace(sys.argv[1])).update(sys.argv[2], handoff_note='recover me')
"""
    child = subprocess.run([sys.executable, '-c', script, str(tasks.w.root), tid], timeout=20)
    assert child.returncode == 23 and not path.exists()
    assert tasks.get(tid)['status'] == 'handed_off'
    for _ in range(2):
        tasks.workspace_context(project=pid)
        assert path.read_text(encoding='utf-8').count('recover me') == 1


def test_protected_overflow_preserves_every_line(work):
    tasks, pid, tid, path = work
    result = tasks.update(tid, decisions=[{'text': '硬约束', 'section': '硬约束与口径'}] +
                          [f'条款{i}' for i in range(21)], status='completed')
    assert result['card_compacted'] == {'archived': 2, 'protected_overflow': 2}
    hot = path.read_text(encoding='utf-8')
    cold = path.with_name(project_card.ARCHIVE).read_text(encoding='utf-8')
    assert '硬约束' in hot and (hot + cold).count('[confirmed]') == 22


def test_v1_card_is_imported_on_first_update(work):
    tasks, pid, tid, path = work
    with tasks.w.db().connect(write=True) as conn:
        conn.execute('ALTER TABLE tasks DROP COLUMN card_json')
        conn.execute("UPDATE tasks SET status='handed_off', decisions_json='[\"旧口径\"]'")
    path.write_text(project_card.EMPTY + '- [tentative] [JOB-0001] 旧口径\n', encoding='utf-8')
    tasks.update(tid, confirm_decisions=['旧口径'])
    path.unlink()
    assert '[confirmed] [JOB-0001] 旧口径' in tasks.workspace_context(project=pid)['project_card']


def test_project_card_archive_alias_not_followed(work, tmp_path):
    tasks, pid, tid, path = work
    victim = tmp_path / 'victim.txt'
    victim.write_bytes(b'untouched')
    try:
        path.with_name(project_card.ARCHIVE).symlink_to(victim)
    except OSError:
        pytest.skip('Creating symlinks requires OS permission')
    saved = tasks.update(tid, decisions=['仍需保留'])
    assert saved['project_card_warning']['code'] == 'PROJECT_CARD_UNAVAILABLE'
    assert '仍需保留' in tasks.workspace_context(project=pid)['project_card']
    assert victim.read_bytes() == b'untouched'


def test_replace_rule_is_scoped_replayable_and_hides_stale_context(work):
    tasks, pid, tid, path = work
    old, new = '报价含税 13%', '未税报价，税额另列'
    Memories(tasks.w).save('tax', old, project_id=pid, pinned=True)
    tasks.update(tid, decisions=[{'section': '硬约束与口径', 'text': old, 'confidence': 'confirmed'}])
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'tax', task_id=tid)
    files.publish(pid, tid, 'a.md', note=old)
    other = Projects(tasks.w).create('另一个报价')['project_id']
    other_job = tasks.create(other, '照常报价')['task']['task_id']
    tasks.update(other_job, decisions=[old])
    job = tasks.create(pid, '新口径')['task']['task_id']
    change = {'text': new, 'replaces': '报价含税 １３%'}
    for invalid in [dict(change, replaces='未知'), dict(change, confidence='tentative'), dict(change, text=old)]:
        with pytest.raises(Error, match='口径|变更'):
            tasks.update(job, decisions=[invalid])
    with pytest.raises(Error, match='只提交新口径'):
        tasks.update(job, decisions=[change, old])
    for _ in range(2):
        tasks.update(job, decisions=[change])
        for ctx in (tasks.workspace_context(project=pid), tasks.workspace_context(task_id=tid, include_dormant=True),
                    tasks.create(pid, '补单')):
            assert old not in str(ctx)
            assert ctx['project_card'].startswith(f'## 硬约束与口径\n- [confirmed] [{job}] {new}')
        archive = path.with_name(project_card.ARCHIVE)
        assert archive.read_text(encoding='utf-8').count(old) == 1
        assert f'已废止 · 由 {job} 替换' in archive.read_text(encoding='utf-8')
        archive.unlink()
        path.unlink()
    assert tasks.get(tid)['decisions'] == [old]
    assert files.list_publications(pid)['items'][0]['note'] == old
    assert '旧口径已废止' in tasks.workspace_context(project=pid)['publications'][0]['note']
    assert old in tasks.workspace_context(project=other)['project_card']
    tasks.update(tid, confirm_handoff=True)
    revived = tasks.create(pid, '税制再次调整')['task']['task_id']
    tasks.update(revived, decisions=[{'text': old, 'replaces': new}])
    tasks.update(job, decisions=[change])
    assert new not in path.read_text(encoding='utf-8') and old in path.read_text(encoding='utf-8')


def test_replace_handwritten_rule_during_publish(work):
    tasks, pid, tid, path = work
    path.write_text('## 硬约束与口径\n- [confirmed] 不含安装费\n', encoding='utf-8')
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'new', task_id=tid)
    files.publish(pid, tid, 'a.md', note='不含安装费', decisions=[{'text': '安装费单列', 'replaces': '不含安装费'}])
    for _ in range(2):
        ctx = tasks.workspace_context(project=pid, include_dormant=True)
        assert '安装费单列' in ctx['project_card'] and '不含安装费' not in str(ctx)
        assert path.with_name(project_card.ARCHIVE).read_text(encoding='utf-8').count('不含安装费') == 1


def test_external_edit_between_read_and_write_is_merged(work, monkeypatch):
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=['原条目'])
    original = Memories._replace_with_history
    edited = '## 硬约束与口径\n- [confirmed] 禁止外发\n- [confirmed] 禁止外发\n- [tentative] [JOB-0001] 修改措辞\n'

    def racing_save(memory, target, old, data, *args):
        if target == path and '禁止外发'.encode() not in old:
            path.write_bytes(edited.encode())
        return original(memory, target, old, data, *args)

    monkeypatch.setattr(Memories, '_replace_with_history', racing_save)
    result = tasks.update(tid, handoff_note='补充条目')
    assert '同时编辑' in result['card_notice'] and '.history/' in result['card_notice']
    hot = path.read_text(encoding='utf-8')
    assert all(hot.count(s) == 1 for s in ('禁止外发', '原条目', '补充条目'))
    assert any(p.read_bytes() == edited.encode() for p in (path.parent / '.history').glob('*.md'))
    assert 'card_notice' not in tasks.workspace_context(project=pid)


def test_persistent_external_changes_defer_projection(work, monkeypatch):
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=['已存'])
    original = Memories._replace_with_history

    def racing_save(memory, target, old, data, *args):
        path.write_bytes(old + '- [confirmed] 手写\n'.encode())
        return original(memory, target, old, data, *args)

    with monkeypatch.context() as patch:
        patch.setattr(Memories, '_replace_with_history', racing_save)
        result = tasks.update(tid, handoff_note='新稿')
        assert result['task']['status'] == 'handed_off' and '已保留手动编辑' in result['project_card_warning']['message']
        assert path.read_bytes().count('手写'.encode()) == 3
    card = tasks.workspace_context(project=pid)['project_card']
    assert card.count('手写') == 1 and '新稿' in card


def test_overview_only_trims_whole_duplicate_decision_lists(work):
    from aiws.mcp_server import _compact_result

    tasks, pid, tid, _ = work
    tasks.update(tid, decisions=[{'text': '底价', 'section': '硬约束与口径', 'confidence': 'confirmed'},
                                 '报价待复核'], status='handed_off')
    ctx = tasks.workspace_context(project=pid)
    _compact_result('workspace_context', ctx)
    assert 'decisions' not in ctx['tasks'][0] and '当前有效决策\n[tentative]' in ctx['project_card']
    opened = tasks.workspace_context(task_id=tid)
    _compact_result('workspace_context', opened)
    assert opened['task']['decisions'] == ['底价', '报价待复核']
    tasks.update(tid, decisions=['报价待复核', '字' * 1024])
    ctx = tasks.workspace_context(project=pid)
    _compact_result('workspace_context', ctx)
    assert ctx['tasks'][0]['decisions'] == ['报价待复核', '字' * 1024]


def test_read_old_task_is_side_effect_free(work):
    tasks, pid, tid, path = work
    legacy = path.parent.parent / 'PROJECT.md'
    legacy.write_bytes(b'# legacy')
    with tasks.w.db().connect(write=True) as conn:
        conn.execute('ALTER TABLE tasks DROP COLUMN handed_off_at')
        conn.execute('ALTER TABLE tasks DROP COLUMN card_json')
        conn.execute("UPDATE tasks SET primary_draft='C:/external/old.docx'")
    with tasks.w.db().connect() as conn:
        before = list(conn.iterdump())
    assert tasks.workspace_context(task_id=tid)['task']['primary_draft'] == 'C:/external/old.docx'
    assert not tasks.workspace_context(project=pid)['pending_confirm']
    with tasks.w.db().connect() as conn:
        assert list(conn.iterdump()) == before
    assert not path.exists() and legacy.read_bytes() == b'# legacy'


def test_invalid_publication_never_replaces_or_archives(work, monkeypatch):
    from aiws import files as module

    tasks, pid, tid, _ = work
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'old', task_id=tid)
    first = files.publish(pid, tid, 'a.md')
    files.write_file(pid, 'a.md', b'new', task_id=tid)
    monkeypatch.setattr(module, 'atomic', lambda *a, **kw: pytest.fail('wrote before validation'))
    for args in ({'confirm_decisions': ['unknown']}, {'decisions': [{'text': 'new', 'replaces': 'unknown'}]},
                 {'decisions': ['']}, {'confirm_handoff': 0}):
        with pytest.raises(Error):
            files.publish(pid, tid, 'a.md', **args)
    assert (tasks.w.root / first['target_path']).read_bytes() == b'old'
    assert files.list_publications(pid)['total'] == 1


def _crash_publish(tasks, pid, tid, **kwargs):
    import json

    Files(tasks.w).write_file(pid, 'crash.md', b'new', task_id=tid)
    script = """
import json, os, sys
from aiws.core import Workspace
from aiws.files import Files
Files._finish_publication = lambda *args: os._exit(23)
Files(Workspace(sys.argv[1])).publish(sys.argv[2], sys.argv[3], 'crash.md', **json.loads(sys.argv[4]))
"""
    child = subprocess.run([sys.executable, '-c', script, str(tasks.w.root), pid, tid, json.dumps(kwargs)], timeout=20)
    assert child.returncode == 23


@pytest.mark.parametrize('action', ['open', 'overview', 'update', 'create', 'get', 'list'])
def test_first_task_operation_recovers_before_read(work, action):
    tasks, pid, tid, path = work
    _crash_publish(tasks, pid, tid, decisions=['交稿'])
    if action == 'get':
        assert tasks.get(tid)['status'] == 'handed_off'
    elif action == 'list':
        assert tasks.list(project_id=pid)['items'][0]['status'] == 'handed_off'
    elif action == 'update':
        result = tasks.update(tid, confirm_handoff=True)
        assert result['task']['status'] == 'completed'
        assert '[confirmed]' in path.read_text(encoding='utf-8')
    elif action == 'create':
        assert '交稿' in tasks.create(pid, '续接')['project_card']
    else:
        args = {'task_id': tid} if action == 'open' else {'project': pid}
        context = tasks.workspace_context(**args)
        task = context['task'] if action == 'open' else context['tasks'][0]
        assert task['status'] == 'handed_off' and task['decisions'] == ['交稿']
        assert context['publications'][0]['live_matches']
    assert Files(tasks.w).list_publications(pid)['total'] == 1


@pytest.mark.parametrize('closing', [False, True])
def test_recovery_never_replays_over_changed_task(work, closing):
    tasks, pid, tid, path = work
    tasks.update(tid, handoff_note='甲')
    _crash_publish(tasks, pid, tid, **({'confirm_handoff': True} if closing else {'handoff_note': '旧交稿'}))
    # Simulate a second client that predates intent recovery. Even an identical
    # updated_at must not allow a different set of rows to be confirmed.
    with tasks.w.db().connect(write=True) as conn:
        if closing:
            conn.execute("""UPDATE tasks SET card_json=json_insert(card_json, '$[#]',
                         json_array('当前有效决策','tentative','乙',updated_at))""")
        else:
            conn.execute("UPDATE tasks SET status='completed', updated_at='2099-01-01'")
        before = dict(conn.execute('SELECT * FROM tasks').fetchone())
    result = Files(tasks.w).list_publications(pid)
    assert result['pending_recovery'][0]['state'] == 'recovery_failed'
    with tasks.w.db().connect() as conn:
        assert dict(conn.execute('SELECT * FROM tasks').fetchone()) == before
    if closing:
        assert '[tentative] [JOB-0001] 乙' in tasks.workspace_context(project=pid)['project_card']
    assert '旧交稿' not in path.read_text(encoding='utf-8')


def test_interrupt_after_publication_commit_keeps_both_versions(work, monkeypatch):
    tasks, pid, tid, _ = work
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'old', task_id=tid)
    first = files.publish(pid, tid, 'a.md')
    files.write_file(pid, 'a.md', b'new', task_id=tid)

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(project_card.Projection, 'refresh', interrupt)
        with pytest.raises(KeyboardInterrupt):
            files.publish(pid, tid, 'a.md', handoff_note='新稿')
    new, old = files.list_publications(pid)['items']
    assert old['pub_id'] == first['pub_id'] and new['live_matches']
    assert (tasks.w.root / old['archived_path']).read_bytes() == b'old'
    assert (tasks.w.root / new['target_path']).read_bytes() == b'new'
    assert '新稿' in tasks.workspace_context(task_id=tid)['project_card']


def test_promoted_manual_line_survives_main_card_failure(work, monkeypatch):
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=[str(i) for i in range(20)])
    archive = path.with_name(project_card.ARCHIVE)
    archive.write_text('## 硬约束与口径\n- [confirmed] 唯一手写\n', encoding='utf-8')
    original = Memories._replace_with_history

    def fail_card(memory, target, *args):
        if target == path:
            assert '唯一手写' in archive.read_text(encoding='utf-8')
            raise OSError('card busy')
        return original(memory, target, *args)

    with monkeypatch.context() as patch:
        patch.setattr(Memories, '_replace_with_history', fail_card)
        assert tasks.workspace_context(project=pid)['project_card_warning']
    for _ in range(2):
        assert tasks.workspace_context(project=pid)['project_card'].count('唯一手写') == 1
        assert '唯一手写' not in archive.read_text(encoding='utf-8')
        assert archive.read_text(encoding='utf-8').count('[tentative]') == 1


@pytest.mark.parametrize('broken', [None, project_card.CARD, project_card.ARCHIVE])
def test_legacy_import_requires_both_files(work, monkeypatch, broken):
    tasks, pid, tid, path = work
    archive = path.with_name(project_card.ARCHIVE)
    path.write_text(f'## 当前有效决策\n- [tentative] [{tid}] 主卡\n', encoding='utf-8')
    archive.write_text(f'## 硬约束与口径\n- [confirmed] [{tid}] 冷档\n', encoding='utf-8')
    with tasks.w.db().connect(write=True) as conn:
        conn.execute("UPDATE tasks SET status='handed_off', decisions_json='[\"主卡\"]'")
    read = Workspace.read_managed_bytes

    def unavailable(w, target):
        if target.name == broken:
            raise PermissionError('unreadable')
        return read(w, target)

    with monkeypatch.context() as patch:
        patch.setattr(Workspace, 'read_managed_bytes', unavailable)
        saved = tasks.update(tid, decisions=['新增'])
        if broken:
            assert saved['project_card_warning']
            with pytest.raises(Error, match='完整读取'):
                tasks.update(tid, confirm_handoff=True)
            assert '主卡' in path.read_text(encoding='utf-8') and '冷档' in archive.read_text(encoding='utf-8')
    assert all(text in tasks.workspace_context(project=pid)['project_card'] for text in ('主卡', '冷档', '新增'))
    path.unlink()
    archive.unlink(missing_ok=True)
    tasks.update(tid, confirm_decisions=['主卡'])
    card = tasks.workspace_context(project=pid)['project_card']
    assert f'## 硬约束与口径\n- [confirmed] [{tid}] 冷档' in card
    assert f'[confirmed] [{tid}] 主卡' in card and f'[tentative] [{tid}] 新增' in card


def test_completed_partial_and_retired_confirmation(work):
    tasks, pid, tid, path = work
    tasks.update(tid, status='completed')
    tasks.update(tid, decisions=['X', 'Y'])
    result = tasks.update(tid, confirm_decisions=['X'])
    assert result['confirmation'] == {'confirmed': ['X'], 'tentative': ['Y']}
    assert 'card_notice' not in result
    assert result['task']['status'] == 'completed'
    newer = tasks.create(pid, '改口径')['task']['task_id']
    tasks.update(newer, decisions=[{'text': 'Z', 'replaces': 'X'}])
    before = path.read_bytes()
    with pytest.raises(Error, match='retired'):
        tasks.update(tid, confirm_decisions=['Y', 'X'])
    assert path.read_bytes() == before
    tasks.update(tid, confirm_handoff=True)
    assert f'[confirmed] [{tid}] Y' in path.read_text(encoding='utf-8')


def test_replaying_old_replacement_cannot_reset_task(work):
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=['A'])
    change = {'text': 'B', 'replaces': 'A'}
    tasks.update(tid, decisions=[change])
    current = tasks.update(tid, decisions=[{'text': 'C', 'replaces': 'B'}], status='completed')['task']
    assert tasks.update(tid, decisions=[change])['task'] == current
    files = Files(tasks.w)
    files.write_file(pid, 'a.md', b'new', task_id=tid)
    files.publish(pid, tid, 'a.md', decisions=[change])
    assert tasks.get(tid) == current and current['decisions'] == ['C']
    assert f'[{tid}] B' not in path.read_text(encoding='utf-8')


@pytest.mark.parametrize('name', [project_card.CARD, project_card.ARCHIVE])
def test_card_fifo_does_not_hold_workspace_lock(work, name):
    import os

    if os.name == 'nt':
        pytest.skip('Requires POSIX FIFO')
    tasks, pid, tid, path = work
    os.mkfifo(path.with_name(name))
    script = """
import sys
from aiws.core import Workspace
from aiws.tasks import Tasks
tasks = Tasks(Workspace(sys.argv[1]))
result = tasks.update(sys.argv[2], decisions=['safe'])
assert result['project_card_warning']['code'] == 'PROJECT_CARD_UNAVAILABLE'
assert 'safe' in tasks.workspace_context(task_id=sys.argv[2])['project_card']
"""
    subprocess.run([sys.executable, '-c', script, str(tasks.w.root), tid], timeout=10, check=True)


@pytest.mark.parametrize('swap', ['file', 'parent', 'compare'])
def test_card_swap_after_path_check_cannot_read_external_bytes(work, tmp_path, monkeypatch, swap):
    import os

    if os.name == 'nt':
        pytest.skip('Requires POSIX dir_fd')
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=['safe'])
    external = tmp_path / 'outside'
    external.mkdir()
    victim = external / path.name
    victim.write_bytes(b'- [confirmed] secret\n')
    original = os.open
    calls = []

    def race(name, flags, *args, **kwargs):
        if name == path.name and 'dir_fd' in kwargs:
            calls.append(name)
            if len(calls) == (2 if swap == 'compare' else 1):
                if swap == 'parent':
                    path.parent.rename(path.parent.with_name('saved'))
                    path.parent.symlink_to(external, target_is_directory=True)
                else:
                    path.unlink()
                    path.symlink_to(victim)
        return original(name, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'open', race)
        if swap == 'compare':
            result = tasks.update(tid, decisions=['another'])
        else:
            result = tasks.create(pid, '续接')
        assert calls and 'secret' not in str(result)
        if swap != 'parent':
            assert 'project_card_warning' in result
    assert victim.read_bytes() == b'- [confirmed] secret\n'
    assert list(external.iterdir()) == [victim]


def test_retired_publications_are_frozen_by_project_and_id(work):
    tasks, pid, tid, path = work
    path.write_text('## 当前有效决策\n- [confirmed] 旧规则\n', encoding='utf-8')
    files = Files(tasks.w)

    def publish(project, job):
        files.write_file(project, 'a.md', b'old', task_id=job)
        return files.publish(project, job, 'a.md', note='旧规则')['pub_id']

    old = publish(pid, tid)
    other = Projects(tasks.w).create('新项目')['project_id']
    publish(other, tasks.create(other, '另单')['task']['task_id'])
    job = tasks.create(pid, '改规则')['task']['task_id']
    tasks.update(job, decisions=[{'text': '新规则', 'replaces': '旧规则'}])
    assert '旧规则' not in str(tasks.workspace_context(task_id=tid))
    assert tasks.workspace_context(project=other)['publications'][0]['note'] == '旧规则'
    revived = tasks.create(pid, '恢复')['task']['task_id']
    tasks.update(revived, decisions=[{'text': '旧规则', 'replaces': '新规则'}])
    new = publish(pid, tid)
    notes = {p['pub_id']: p['note'] for p in tasks.workspace_context(project=pid)['publications']}
    assert notes[new] == '旧规则' and '废止' in notes[old]
    assert all(p['note'] == '旧规则' for p in files.list_publications(pid)['items'])


@pytest.mark.parametrize('field', ['section', 'confidence'])
def test_same_key_manual_edit_is_reported(work, field):
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=['原规则'])
    section = '硬约束与口径' if field == 'section' else '当前有效决策'
    state = 'confirmed' if field == 'confidence' else 'tentative'
    edited = f'## {section}\n- [{state}] [{tid}] 原规则\n'
    path.write_bytes(edited.encode())
    result = tasks.workspace_context(project=pid)
    assert '.history/' in result['card_notice']
    assert f'## 当前有效决策\n- [tentative] [{tid}] 原规则' in result['project_card']
    assert any(p.read_bytes() == edited.encode() for p in (path.parent / '.history').glob('*.md'))
    assert 'card_notice' not in tasks.workspace_context(project=pid)


def test_partial_confirmation_does_not_wake_legacy_handoff(work):
    tasks, pid, tid, path = work
    stamp = '2020-01-01T00:00:00+00:00'
    with tasks.w.db().connect(write=True) as conn:
        conn.execute('ALTER TABLE tasks DROP COLUMN handed_off_at')
        conn.execute("UPDATE tasks SET status='handed_off', updated_at=?", (stamp,))
    path.write_text(f'## 当前有效决策\n- [tentative] [{tid}] 甲\n- [tentative] [{tid}] 乙\n', encoding='utf-8')
    result = tasks.update(tid, confirm_decisions=['甲'])
    assert result['task']['handed_off_at'] == stamp
    ctx = tasks.workspace_context(project=pid)
    assert ctx['dormant_handed_off_count'] == 1 and ctx['pending_confirm'] == []
    assert '甲' in ctx['project_card'] and '乙' not in ctx['project_card']


def test_publish_pushes_committed_task_and_reports_sync_warning(work, monkeypatch):
    from aiws.feishu_sync import FeishuSync

    tasks, pid, tid, _ = work
    service = Service(tasks.w.root)
    Files(tasks.w).write_file(pid, 'a.md', b'new', task_id=tid)
    pushed = []

    def push(sync, entity, identity):
        pushed.append((entity, identity, tasks.get(identity)['status']))
        return 'offline'

    monkeypatch.setattr(FeishuSync, 'auto_push_enabled', lambda self: True)
    monkeypatch.setattr(FeishuSync, 'best_effort_push_entity', push)
    params = dict(action='publish', project_id=pid, task_id=tid, source='a.md')
    service.call('publish_deliverable', params)
    for args in ({'decisions': ['甲']}, {'confirm_handoff': True}):
        result = service.call('publish_deliverable', dict(params, **args))
        assert result['feishu_warning'] == 'offline'
    assert pushed == [('task', tid, 'handed_off'), ('task', tid, 'completed')]


@pytest.mark.parametrize('close', [False, True])
def test_mixed_replacement_retry_skips_whole_update_and_checkpoint(work, close, monkeypatch):
    tasks, pid, tid, path = work
    tasks.update(tid, decisions=['A'])
    args = dict(decisions=[{'text': 'B', 'replaces': 'A'}, 'X'], confirm_handoff=close, session_id='chat')
    first = tasks.update(tid, **args)['task']
    assert first['decisions'] == ['B', 'X']
    assert tasks.update(tid, **args)['task'] == first
    current = tasks.update(tid, status='in_progress', decisions=['Y'])['task']
    other = tasks.create(pid, '新任务', session_id='chat')['task']['task_id']
    files = Files(tasks.w)
    files.write_file(pid, 'new.md', b'unsaved', task_id=tid)
    before = path.read_bytes()
    with tasks.w.db().connect() as conn:
        db_before = list(conn.iterdump())
    monkeypatch.setattr('aiws.service._maybe_push_feishu', lambda *a: pytest.fail('no task commit'))
    result = Service(tasks.w.root).call('manage_task', dict(action='update', task_id=tid, **args))
    assert result['handoff_skipped'] and result['task'] == current
    assert tasks.session_task_id('chat') == other
    with tasks.w.db().connect() as conn:
        assert list(conn.iterdump()) == db_before
    assert path.read_bytes() == before and f'[tentative] [{tid}] Y' in before.decode()
    assert any(change['path'].endswith('/new.md') for change in files.diff_task_baseline(tid, pid))


@pytest.mark.parametrize('legacy', [False, True])
def test_delayed_recovery_rechecks_cross_task_replacement_sources(work, legacy, monkeypatch):
    import json

    tasks, pid, tid, path = work
    tasks.update(tid, decisions=['A'])
    delayed = tasks.create(pid, '旧替换')['task']['task_id']
    newer = tasks.create(pid, '新替换')['task']['task_id']
    _crash_publish(tasks, pid, delayed, decisions=[{'text': 'B', 'replaces': 'A'}])
    if legacy:
        with tasks.w.db().connect(write=True) as conn:
            payload = json.loads(conn.execute('SELECT payload_json FROM publication_intents').fetchone()[0])
            payload['handoff_plan'].pop('sources')
            conn.execute('UPDATE publication_intents SET payload_json=?', (json.dumps(payload),))

    def unavailable(*args):
        raise OSError('interrupted recovery')

    with monkeypatch.context() as patch:
        patch.setattr(Files, '_finish_publication', unavailable)
        tasks.update(newer, decisions=[{'text': 'C', 'replaces': 'A'}])
    for _ in range(2):
        result = Files(tasks.w).list_publications(pid)
        assert result['total'] == 0 and '有效来源' in result['pending_recovery'][0]['error']
        assert tasks.get(delayed)['status'] == 'in_progress'
        card = tasks.workspace_context(project=pid)['project_card']
        assert f'[{newer}] C' in card and f'[{delayed}] B' not in card
        assert card == path.read_text(encoding='utf-8')


def test_manual_demotion_conflict_preserves_external_edits_without_stale_copy(work, monkeypatch):
    tasks, pid, tid, path = work
    archive = path.with_name(project_card.ARCHIVE)
    path.write_text('## 当前有效决策\n- [tentative] 原文\n', encoding='utf-8')
    archive.write_text('## 当前有效决策\n- [tentative] 既有归档\n', encoding='utf-8')
    write = Memories._replace_with_history
    raced = []

    def edit(memory, target, old, data, *args):
        if target == path and not raced:
            assert '原文' in archive.read_text(encoding='utf-8')
            path.write_bytes(old.replace('原文'.encode(), '修订版'.encode()))
            archive.write_bytes(archive.read_bytes() + '- [tentative] 同时追加\n'.encode())
            raced.append(True)
        return write(memory, target, old, data, *args)

    with monkeypatch.context() as patch:
        patch.setattr(project_card, 'MAX_ITEMS', 1)
        patch.setattr(Memories, '_replace_with_history', edit)
        result = tasks.update(tid, decisions=['置顶'], status='completed')
        assert raced and '同时编辑' in result['card_notice']
        assert '原文' not in archive.read_text(encoding='utf-8')
    for _ in range(2):
        card = tasks.workspace_context(project=pid)['project_card']
        assert '原文' not in card
        assert all(card.count(text) == 1 for text in ('修订版', '同时追加', '既有归档', '置顶'))


@pytest.mark.parametrize('confirmed_archive', [True, False])
def test_duplicate_legacy_import_combines_strongest_evidence(work, confirmed_archive):
    tasks, pid, tid, path = work
    archive = path.with_name(project_card.ARCHIVE)
    hot, cold = ('tentative', 'confirmed') if confirmed_archive else ('confirmed', 'tentative')
    path.write_text(f'## 当前有效决策\n- [{hot}] [{tid}] A\n', encoding='utf-8')
    archive.write_text(f'## 硬约束与口径\n- [{cold}] [{tid}] A\n', encoding='utf-8')
    for phase in ('legacy', 'managed'):
        if phase == 'managed':
            tasks.update(tid, decisions=['新增'])
            path.unlink()
            archive.unlink(missing_ok=True)
        card = tasks.workspace_context(project=pid)['project_card']
        assert card.count(f'[{tid}] A') == 1
        assert f'## 硬约束与口径\n- [confirmed] [{tid}] A' in card


def test_extending_five_field_replacement_keeps_old_publication_ids(work):
    import json

    tasks, pid, tid, _ = work
    files = Files(tasks.w)
    files.write_file(pid, 'draft.md', b'v1', task_id=tid)
    first = files.publish(pid, tid, 'draft.md', note='A')['pub_id']
    tasks.update(tid, decisions=['A', 'C'])
    tasks.update(tid, decisions=[{'text': 'B', 'replaces': 'A'}])
    with tasks.w.db().connect(write=True) as conn:
        ledger = json.loads(conn.execute('SELECT card_json FROM tasks').fetchone()[0])
        conn.execute('UPDATE tasks SET card_json=?', (json.dumps([row[:5] for row in ledger]),))
    later = files.publish(pid, tid, 'draft.md', note='A')['pub_id']
    another = files.publish(pid, tid, 'draft.md', note='C')['pub_id']
    tasks.update(tid, decisions=[{'text': 'B', 'replaces': 'C'}])
    notes = {pub['pub_id']: pub['note'] for pub in tasks.workspace_context(project=pid)['publications']}
    assert '废止' in notes[first] and '废止' in notes[another] and notes[later] == 'A'


@pytest.mark.parametrize('via', ['list', 'open', 'get', 'publish'])
def test_service_pushes_recovered_commits_once_and_skips_retries(work, monkeypatch, via):
    tasks, pid, tid, _ = work
    tasks.update(tid, decisions=['A'])
    change = {'text': 'B', 'replaces': 'A'}
    _crash_publish(tasks, pid, tid, decisions=[change])
    pushed = []

    def push(w, entity, identity):
        pushed.append((entity, identity, Tasks(w).get(identity)['status']))
        return 'offline'

    monkeypatch.setattr('aiws.service._maybe_push_feishu', push)
    service = Service(tasks.w.root)
    retry = dict(action='publish', task_id=tid, project_id=pid, source='crash.md', decisions=[change])
    calls = {'list': ('publish_deliverable', dict(action='list', project_id=pid)),
             'open': ('workspace_context', dict(task_id=tid)),
             'get': ('manage_task', dict(action='get', task_id=tid)),
             'publish': ('publish_deliverable', retry)}
    assert service.call(*calls[via])['feishu_warning'] == 'offline'
    assert 'feishu_warning' not in service.call('publish_deliverable', retry)
    assert pushed == [('task', tid, 'handed_off')]


def test_mixed_publish_retry_is_rejected_before_replacing_file(work):
    tasks, pid, tid, _ = work
    files = Files(tasks.w)
    tasks.update(tid, decisions=['A'])
    files.write_file(pid, 'a.md', b'old', task_id=tid)
    args = dict(decisions=[{'text': 'B', 'replaces': 'A'}, 'X'], confirm_handoff=True)
    pub = files.publish(pid, tid, 'a.md', **args)
    files.write_file(pid, 'a.md', b'changed', task_id=tid)
    current = tasks.update(tid, status='in_progress', decisions=['Y'])['task']
    with pytest.raises(Error, match='重复替换'):
        files.publish(pid, tid, 'a.md', **args)
    assert tasks.get(tid) == current and (tasks.w.root / pub['target_path']).read_bytes() == b'old'
    assert files.list_publications(pid)['total'] == 1


def test_auto_push_keeps_recovery_when_following_operation_fails(work, monkeypatch):
    tasks, pid, tid, _ = work
    _crash_publish(tasks, pid, tid, handoff_note='交稿')
    pushed = []
    monkeypatch.setattr('aiws.service._maybe_push_feishu', lambda w, entity, identity: pushed.append(identity))
    service = Service(tasks.w.root)
    with pytest.raises(Error):
        service.call('manage_task', dict(action='update', task_id=tid, confirm_decisions=['不存在']))
    assert pushed == [tid] and tasks.get(tid)['status'] == 'handed_off'
    service.call('publish_deliverable', dict(action='publish', project_id=pid, task_id=tid,
                                             source='crash.md', decisions=[]))
    assert pushed == [tid]
