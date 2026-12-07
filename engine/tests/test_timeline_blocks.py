import pytest

from aiws.core import Error, Workspace, digest
from aiws.jobs import Jobs
from aiws.service import Service
from aiws.timeline import Timeline


def setup(tmp_path):
    w = Workspace(tmp_path); w.init(); p = w.project_create('时间线')
    t = Timeline(w); path = w.root / p['path'] / '记忆/TIMELINE.md'

    def add(eid, summary='事件', memory=None, **extra):
        return t.append(project_id=p['project_id'], event_id=eid, event_date='2026-11-25',
                        record_date='2026-11-25', kind='fact', summary=summary, status='有效',
                        impact='范围', owner='我', next_action='继续', sources=['来源'],
                        expected_hash=digest(path) if path.exists() else None,
                        memory=memory, **extra)
    return t, p['project_id'], path, add


def memory(category='decision', state='established', **extra):
    return dict(category=category, state=state, reason='理由', **extra)


def test_event_without_memory_is_plain_not_legacy(tmp_path):
    t, pid, path, add = setup(tmp_path)
    add('evt-1')
    result = t.list_memory(pid)
    assert result['legacy'] == []
    assert result['items'] == []
    assert [event['event_id'] for event in result['events']] == ['evt-1']
    assert result['events_total'] == 1


def test_summary_containing_event_terminator_stays_established(tmp_path):
    t, pid, path, add = setup(tmp_path)
    add('evt-1', summary='含 <!-- /aiws-event --> 终止符', memory=memory())
    result = t.list_memory(pid)
    assert [row['event_id'] for row in result['items']] == ['evt-1']
    assert result['pending_review'] == []
    assert result['legacy'] == []


def test_escaped_body_keeps_the_original_summary_in_json(tmp_path):
    t, pid, path, add = setup(tmp_path)
    add('evt-1', summary='含 <!-- 注释', memory=memory())
    item = t.read_memory(pid, 'evt-1')
    assert item['summary'] == '含 <!-- 注释'
    assert '<!--' not in item['current_body']
    assert '<\\!--' in item['current_body']


def test_v0_block_is_reported_as_unstructured(tmp_path):
    t, pid, path, add = setup(tmp_path)
    path.write_text('# 项目时间线\n\n<!-- event:evt-old hash:' + 'a' * 64
                    + ' -->\n## 2026-01-01 | 旧事件\n\n- 类型：fact\n')
    result = t.list_memory(pid)
    assert result['items'] == []
    assert result['legacy'] and '旧事件' in result['legacy'][0]['text']
    assert t.unstructured_count(pid) == 1


def test_replay_after_format_change_raises_conflict(tmp_path):
    t, pid, path, add = setup(tmp_path)
    path.write_text('# 项目时间线\n\n<!-- event:evt-old hash:' + 'a' * 64
                    + ' -->\n旧正文\n')
    with pytest.raises(Error) as error:
        add('evt-old', summary='新内容')
    assert error.value.code == 'CONFLICT'


def test_replay_of_the_same_event_is_idempotent(tmp_path):
    t, pid, path, add = setup(tmp_path)
    first = add('evt-1')
    again = add('evt-1')
    assert again['replayed'] is True
    assert path.read_text().count('<!-- event:evt-1 ') == 1
    assert first['hash'] == again['hash']


def test_history_keeps_suspended_predecessor_once_in_pending_review(tmp_path):
    t, pid, path, add = setup(tmp_path)
    add('predecessor', memory=memory())
    add('unrelated', memory=memory())
    add('replacement-a', summary='第一处替代', memory=memory(supersedes=['predecessor']))
    add('replacement-b', summary='第二处替代', memory=memory(supersedes=['predecessor']))
    text = path.read_text(encoding='utf-8')
    path.write_text(
        text.replace('| 第一处替代\n', '| 手改第一处\n')
            .replace('| 第二处替代\n', '| 手改第二处\n'),
        encoding='utf-8',
    )

    for view in ('current', 'history'):
        result = t.list_memory(pid, view=view)
        assert [row['event_id'] for row in result['items']] == ['unrelated']
        pending = result['pending_review']
        assert [row['event_id'] for row in pending] == [
            'replacement-a', 'replacement-b', 'predecessor',
        ]
        assert pending[-1]['derived_state'] == 'needs_review'
        assert pending[-1]['replaced_by'] == ['replacement-a', 'replacement-b']

    predecessor = t.read_memory(pid, 'predecessor')
    assert {row['event_id'] for row in predecessor['history']} == {
        'replacement-a', 'replacement-b',
    }


def test_timeline_append_and_work_file_use_same_canonical_lock(tmp_path, monkeypatch):
    t, pid, _, _ = setup(tmp_path)
    scope = dict(project_ids=[pid], include_company=False,
                 include_professional=False, topic_ids=[])
    job = Jobs(t.w).create('记录进度', '准备项目材料', scope)
    locked_keys = []
    original_lock = Workspace.lock

    def track_lock(workspace, key):
        locked_keys.append(key)
        return original_lock(workspace, key)

    monkeypatch.setattr(Workspace, 'lock', track_lock)
    written = Service(tmp_path).call('write_work_file', dict(
        jid=job['job_id'], project_id=pid, name='TIMELINE.md', content='# Project timeline\n',
    ))
    canonical_key = t.w.path_lock_key(written['path'])
    assert canonical_key in locked_keys
    locked_keys.clear()

    # Point the timeline at the draft through a second spelling of the same path.
    relative = './' + written['path']
    monkeypatch.setattr(t, '_path', lambda project_id: (relative, t.w.path(relative)))
    t.append(
        project_id=pid, event_id='evt-1', event_date='2026-11-25', record_date='2026-11-25',
        kind='fact', summary='记录进度', status='有效', impact='范围', owner='我',
        next_action='继续', sources=['来源'], expected_hash=written['hash'],
    )

    assert locked_keys == [canonical_key]


def test_doctor_counts_unstructured_blocks(tmp_path):
    t, pid, path, add = setup(tmp_path)
    path.write_text('# 项目时间线\n\n<!-- event:evt-old hash:' + 'a' * 64
                    + ' -->\n旧正文\n')
    health = Service(tmp_path).call('doctor', {})
    assert health['timeline_unstructured'] == {pid: 1}
