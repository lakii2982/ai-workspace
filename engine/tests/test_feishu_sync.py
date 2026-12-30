"""Tests for the decoupled, optional Feishu Bitable sync adapter.

These tests never invoke a real ``lark-cli`` binary: a ``FakeLark`` backend
implements the subset of the ``+field-list``, ``+record-list`` and ``+record-upsert`` surface
that :mod:`aiws.feishu_sync` relies on, and local projects/tasks are seeded
directly into SQLite.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiws.core import Error, Workspace, name_key
from aiws.feishu_sync import (
    FeishuSync,
    _link_ids,
    _normalize_time,
    lark_executable,
)
from aiws.service import Service


def insert_project(w, pid='PRJ-0001', name='建设', status='active', goal='', status_note='',
                   owner='', aliases=None, path=None, feishu_record_id=None, feishu_synced_hash=None):
    path = path or f'项目/{pid}_{name}'
    with w.db().connect(write=True) as conn:
        conn.execute(
            'INSERT INTO projects(project_id, name, name_key, path, aliases_json, goal, status, status_note, '
            'owner, created_at, updated_at, feishu_record_id, feishu_synced_hash, feishu_synced_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (pid, name, name_key(name), path, json.dumps(aliases or []), goal, status, status_note, owner,
             '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', feishu_record_id, feishu_synced_hash, None),
        )


def insert_task(w, tid='JOB-0001', project_id='PRJ-0001', title='任务', status='in_progress', goal='',
                directory_name=None, updated_at='2026-01-01T00:00:00+00:00', last_agent='agent',
                feishu_record_id=None, feishu_synced_hash=None):
    directory_name = directory_name or f'{tid}_{title}'
    with w.db().connect(write=True) as conn:
        conn.execute(
            'INSERT INTO tasks(task_id, project_id, title, goal, status, directory_name, working_on, resume_note, '
            'primary_draft, completed_json, next_steps_json, open_issues_json, decisions_json, acceptance_json, '
            'metadata_json, last_agent, created_at, updated_at, feishu_record_id, feishu_synced_hash, feishu_synced_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (tid, project_id, title, goal, status, directory_name, '', '', '', '[]', '[]', '[]', '[]', '[]', '{}',
             last_agent, '2026-01-01T00:00:00+00:00', updated_at, feishu_record_id, feishu_synced_hash, None),
        )


class FakeLark:
    """In-memory Bitable: a record is ``{'record_id': ..., <field>: <value>}``."""

    def __init__(self, projects=None, tasks=None):
        self.tables = {'projects': dict(projects or {}), 'jobs': dict(tasks or {})}
        self.schema = {
            'projects': {'项目ID': 'text', '项目名称': 'text', '别名': 'text', '目标与边界': 'text',
                         '状态': 'select', '状态说明': 'text', '项目目录': 'text', '负责人': 'text'},
            'jobs': {'任务ID': 'text', '所属项目ID': 'link', '标题': 'text', '目标': 'text',
                     '状态': 'select', '进度摘要': 'text', '下一动作': 'text', '等待原因': 'text',
                     '更新时间': 'datetime', '执行者': 'text'},
        }
        self.calls = []
        self.task_options = [{'name': '已交稿'}]
        self.next_record = 100
        self.timeout_error = None

    def seed(self, table, record_id, fields):
        self.tables[table][record_id] = {'record_id': record_id, **fields}

    def runner(self, argv, cwd, timeout):
        self.calls.append(argv)
        if self.timeout_error is not None:
            raise self.timeout_error
        action = argv[2]
        table = argv[argv.index('--table-id') + 1]
        rest = argv[argv.index('--as') + 2:]
        if action == '+field-list':
            fields = [{'name': k, 'type': v} for k, v in self.schema[table].items()]
            if table == 'jobs' and self.task_options is not None and '状态' in self.schema[table]:
                next(f for f in fields if f['name'] == '状态')['options'] = self.task_options
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {'ok': True, 'data': {'fields': fields, 'total': len(fields)}}), stderr='')
        if action == '+record-upsert':
            fields = json.loads(rest[rest.index('--json') + 1])
            if fields.keys() - self.schema[table].keys():
                return SimpleNamespace(returncode=1, stdout='', stderr='800030201 not_found')
            record_id = rest[rest.index('--record-id') + 1] if '--record-id' in rest else None
            if record_id is None:
                record_id = f'rec{self.next_record}'
                self.next_record += 1
            self.tables[table].setdefault(record_id, {'record_id': record_id}).update(fields)
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {'ok': True, 'data': {'record': {'record_id_list': [record_id]}}}), stderr='')
        if action == '+record-list':
            limit = int(rest[rest.index('--limit') + 1])
            offset = int(rest[rest.index('--offset') + 1])
            output = rest[rest.index('--output') + 1]
            rows = list(self.tables[table].values())
            if '--filter-json' in rest:
                for key, _op, value in json.loads(rest[rest.index('--filter-json') + 1])['conditions']:
                    rows = [r for r in rows if r.get(key) == value]
            page = rows[offset:offset + limit]
            projected = {'record_id', *(rest[i+1] for i, arg in enumerate(rest) if arg == '--field-id')}
            page = [{k: v for k, v in row.items() if k in projected} for row in page]
            dest = Path(cwd) / output
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in page) + ('\n' if page else ''),
                            encoding='utf-8')
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {'ok': True, 'has_more': len(rows) > offset + limit}), stderr='')
        raise AssertionError(f'Unexpected action {action}')


def make_sync(w, fake):
    sync = FeishuSync(w, runner=fake.runner)
    sync.configure('tok', 'projects', 'jobs')
    return sync


# -- configuration -----------------------------------------------------------

def test_record_list_passes_workspace_relative_posix_output(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.pull()
    outputs = [argv[argv.index('--output') + 1] for argv in fake.calls if '--output' in argv]
    assert outputs
    assert all(output.startswith('.workspace/feishu-cache/') for output in outputs)
    assert all('\\' not in output for output in outputs)


def test_configure_writes_schema_v2(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    sync = FeishuSync(w)
    assert not sync.is_configured()
    assert not sync.auto_push_enabled()
    config = sync.configure('tok', 'tbl-proj', 'tbl-job', auto_push=True)
    assert config['schema_version'] == 2
    assert config['base_token'] == 'tok'
    assert config['auto_push'] is True
    assert sync.is_configured()
    assert sync.auto_push_enabled()
    assert json.loads(w.path('.workspace/feishu.json').read_text())['auto_push'] is True


def test_configure_rejects_empty(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    sync = FeishuSync(w)
    for kwargs in [dict(base_token='', projects_table='a', jobs_table='b'),
                   dict(base_token='a', projects_table=' ', jobs_table='b'),
                   dict(base_token='a', projects_table='b', jobs_table='')]:
        with pytest.raises(Error) as exc:
            sync.configure(**kwargs)
        assert exc.value.code == 'INVALID_ARGUMENT'


def test_push_requires_config(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    with pytest.raises(Error) as exc:
        FeishuSync(w).push()
    assert exc.value.code == 'NOT_FOUND'


def test_status_counts_and_pending(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w)
    sync = FeishuSync(w)
    status = sync.status()
    assert status['configured'] is False
    assert status['projects_total'] == 1
    assert status['tasks_total'] == 1
    assert status['projects_pending_push'] == 1
    assert status['tasks_pending_push'] == 1
    sync.configure('tok', 'tbl-p', 'tbl-j')
    status = sync.status()
    assert status['configured'] is True
    assert status['base_token'] == 'tok'
    assert status['projects_table'] == 'tbl-p'
    assert status['jobs_table'] == 'tbl-j'


# -- push --------------------------------------------------------------------

def test_auto_push_with_people_column_retries_parent_then_links_task(tmp_path, monkeypatch):
    fake = FakeLark()
    del fake.schema['projects']['负责人']
    fake.schema['projects']['负责人 (人员 )'] = 'user'
    monkeypatch.setattr('aiws.feishu_sync._default_runner', fake.runner)
    svc = Service(tmp_path)
    svc.call('init')
    svc.call('sync_feishu', {'action': 'configure', 'base_token': 'tok', 'projects_table': 'projects',
                             'jobs_table': 'jobs', 'auto_push': True})
    project = svc.call('manage_project', {'action': 'create', 'name': '建设', 'owner': '本地负责人'})
    assert 'feishu_warning' not in project
    assert '负责人' not in fake.tables['projects']['rec100']
    assert '负责人 (人员 )' not in fake.tables['projects']['rec100']
    # Simulate a parent created locally while the old adapter was failing.
    with svc.w.db().connect(write=True) as conn:
        conn.execute('UPDATE projects SET feishu_record_id=NULL, feishu_synced_hash=NULL')
    task = svc.call('manage_task', {'action': 'create', 'project_id': project['project_id'], 'title': '实施'})
    assert 'feishu_warning' not in task
    assert fake.tables['jobs']['rec101']['所属项目ID'] == [{'id': 'rec100'}]
    writes = [call[call.index('--table-id') + 1] for call in fake.calls if '+record-upsert' in call]
    assert writes == ['projects', 'projects', 'jobs']


@pytest.mark.parametrize('people_column', ['负责人 (人员 )', '负责人', None])
def test_owner_conversion_preserves_both_sides_and_incremental_sync(tmp_path, people_column):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, owner='本地')
    fake = FakeLark()
    sync = make_sync(w, fake)
    assert sync.push()['pushed_projects'] == 1
    row = fake.tables['projects']['rec100']
    assert row.pop('负责人') == '本地'
    del fake.schema['projects']['负责人']
    if people_column:
        fake.schema['projects'][people_column] = 'user'
        row[people_column] = [{'id': 'ou_person'}]
    row['目标与边界'] = '远程修改'
    report = sync.sync('both')
    assert report['pull']['updated_projects'] == 1
    assert report['pull']['conflicts'] == []
    assert report['push']['pushed_projects'] == 0
    assert sync._get_project('PRJ-0001')['owner'] == '本地'
    assert sync._get_project('PRJ-0001')['goal'] == '远程修改'
    assert all('负责人' not in call for call in fake.calls if '+record-list' in call)
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET owner='新负责人'")
    assert FeishuSync(w).status()['projects_pending_push'] == 0
    assert sync.push()['skipped'] == 1
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET goal='本地修改'")
    assert sync.push()['pushed_projects'] == 1
    assert row['目标与边界'] == '本地修改'
    if people_column:
        assert row[people_column] == [{'id': 'ou_person'}]
    assert sync.pull()['conflicts'] == []
    assert sync._get_project('PRJ-0001')['owner'] == '新负责人'


def test_owner_conversion_preserves_local_only_edit_against_old_hash(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, owner='甲')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    del fake.schema['projects']['负责人']
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET goal='新目标'")
    report = sync.sync('both')
    assert report['pull']['conflicts'] == []
    assert report['push']['pushed_projects'] == 1
    assert fake.tables['projects']['rec100']['目标与边界'] == '新目标'
    assert sync.status()['projects_pending_push'] == 0


def test_text_owner_remains_bidirectional(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, owner='甲')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    assert fake.tables['projects']['rec100']['负责人'] == '甲'
    fake.tables['projects']['rec100']['负责人'] = '乙'
    assert sync.pull()['updated_projects'] == 1
    assert sync._get_project('PRJ-0001')['owner'] == '乙'
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET owner='丙'")
    assert sync.status()['projects_pending_push'] == 1
    assert sync.push()['pushed_projects'] == 1
    assert fake.tables['projects']['rec100']['负责人'] == '丙'


def test_missing_required_field_blocks_parent_and_unlinked_tasks(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_project(w, 'PRJ-0002', '乙')
    insert_task(w)
    fake = FakeLark()
    del fake.schema['projects']['目标与边界']
    sync = make_sync(w, fake)
    warning = sync.best_effort_push_entity('task', 'JOB-0001')
    assert 'projects' in warning and '目标与边界' in warning and 'missing' in warning
    assert len(fake.calls) == 1
    report = sync.push()
    assert report['pushed_projects'] == report['pushed_tasks'] == 0
    assert any('PRJ-0001' in error and 'no Feishu record' in error for error in report['errors'])
    assert sync.pull()['completed']['projects'] is False
    assert not any('+record-upsert' in call for call in fake.calls)


def test_wrong_table_or_task_link_type_reported_before_write(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, feishu_record_id='rec1')
    insert_task(w)
    fake = FakeLark()
    sync = make_sync(w, fake)
    fake.schema['jobs']['所属项目ID'] = 'text'
    warning = sync.best_effort_push_entity('task', 'JOB-0001')
    assert 'jobs' in warning and '所属项目ID' in warning and 'expected link' in warning
    sync.configure('tok', 'projects', 'projects')
    warning = sync.best_effort_push_entity('task', 'JOB-0001')
    assert 'tasks (projects)' in warning and '任务ID' in warning
    assert not any('+record-upsert' in call for call in fake.calls)


def test_task_link_must_target_configured_project_table(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, feishu_record_id='rec1')
    insert_task(w)
    fake = FakeLark()

    def runner(argv, cwd, timeout):
        result = fake.runner(argv, cwd, timeout)
        if '+field-list' in argv:
            payload = json.loads(result.stdout)
            for field in payload['data']['fields']:
                if field['name'] == '所属项目ID':
                    field['link_table'] = 'tblElsewhere'
            result.stdout = json.dumps(payload)
        return result

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'tblProjects', 'jobs')
    warning = sync.best_effort_push_entity('task', 'JOB-0001')
    assert '所属项目ID links to tblElsewhere, expected tblProjects' in warning
    assert not fake.tables['jobs']


def test_missing_parent_record_id_does_not_mark_synced_or_write_task(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w)
    fake = FakeLark()
    sync = make_sync(w, fake)

    def runner(argv, cwd, timeout):
        result = fake.runner(argv, cwd, timeout)
        if '+record-upsert' in argv:
            result.stdout = '{"ok": true, "data": {}}'
        return result

    sync.runner = runner
    assert 'no record ID' in sync.best_effort_push_entity('task', 'JOB-0001')
    assert not sync._get_project('PRJ-0001')['feishu_synced_hash']
    assert not fake.tables['jobs']
    sync.runner = fake.runner
    assert sync.best_effort_push_entity('task', 'JOB-0001') is None
    assert len(fake.tables['projects']) == 1
    assert fake.tables['jobs']['rec101']['所属项目ID'] == [{'id': 'rec100'}]


def test_push_incremental_skips_unchanged(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w)
    fake = FakeLark()
    sync = make_sync(w, fake)
    first = sync.push()
    assert first['pushed_projects'] == 1
    assert first['pushed_tasks'] == 1
    assert first['skipped'] == 0
    assert first['errors'] == []
    assert first['timed_out'] is False
    assert sync._get_project('PRJ-0001')['feishu_record_id']
    assert sync._get_task('JOB-0001')['feishu_record_id']
    second = sync.push()
    assert second['pushed_projects'] == 0
    assert second['pushed_tasks'] == 0
    assert second['skipped'] == 2


def test_push_deduplicates_by_remote_key(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)  # no local feishu_record_id yet
    fake = FakeLark()
    fake.seed('projects', 'rec-existing', {'项目ID': 'PRJ-0001', '项目名称': '建设', '别名': '', '目标与边界': '',
                                           '状态': ['进行中'], '状态说明': '', '项目目录': '项目/PRJ-0001_建设',
                                           '负责人': ''})
    sync = make_sync(w, fake)
    report = sync.push()
    assert report['pushed_projects'] == 1
    # Existing remote record was reused, not duplicated.
    assert sync._get_project('PRJ-0001')['feishu_record_id'] == 'rec-existing'
    assert len([k for k in fake.tables['projects']]) == 1


def test_push_transient_error_continues(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001')
    insert_project(w, 'PRJ-0002', '另一个')
    fake = FakeLark()
    upserts = []

    def runner(argv, cwd, timeout):
        if '+record-upsert' in argv:
            upserts.append(argv)
            if len(upserts) == 1:
                return SimpleNamespace(returncode=1, stdout='', stderr='boom')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.push()
    assert report['pushed_projects'] == 1  # PRJ-0002 still went through
    assert len(report['errors']) == 1
    assert 'PRJ-0001' in report['errors'][0]
    assert report['timed_out'] is False


# -- pull --------------------------------------------------------------------

def _seed_remote_project(fake, record_id='rec-proj', pid='PRJ-0001', name='建设', aliases='',
                         goal='目标', status='进行中', status_note='', owner=''):
    fake.seed('projects', record_id, {'项目ID': pid, '项目名称': name, '别名': aliases, '目标与边界': goal,
                                      '状态': [status], '状态说明': status_note,
                                      '项目目录': f'项目/{pid}_{name}', '负责人': owner})


def test_pull_creates_missing_records_and_dirs(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-proj', name='建设', aliases='alias1\nalias2', goal='目标', owner='me')
    fake.seed('jobs', 'rec-task', {'任务ID': 'JOB-0001', '所属项目ID': [{'id': 'rec-proj'}], '标题': '任务一',
                                   '目标': '任务目标', '状态': ['进行中'], '进度摘要': '完成A\n完成B',
                                   '下一动作': '下一步', '等待原因': '等人',
                                   '更新时间': '2026-12-08T10:00:00.000+00:00', '执行者': 'agent'})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_projects'] == 1
    assert report['created_tasks'] == 1
    assert report['conflicts'] == []
    assert report['errors'] == []
    project = sync._get_project('PRJ-0001')
    assert project['name'] == '建设'
    assert project['aliases'] == ['alias1', 'alias2']
    assert project['feishu_record_id'] == 'rec-proj'
    base = w.path(project['path'])
    for sub in ('资料', '工作', '成果', '记忆'):
        assert (base / sub).is_dir()
    task = sync._get_task('JOB-0001')
    assert task['project_id'] == 'PRJ-0001'
    assert task['feishu_record_id'] == 'rec-task'
    assert task['registered_by_id'] is task['registered_by_name'] is None
    assert (base / '工作' / task['directory_name'] / '工作稿').is_dir()
    assert (base / '工作' / task['directory_name'] / '过程材料').is_dir()
    assert (base / '成果' / task['directory_name']).is_dir()
    # Id counters advance past the imported ids.
    with w.db().connect() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='next_project_num'").fetchone()['value'] == '2'
        assert conn.execute("SELECT value FROM meta WHERE key='next_task_num'").fetchone()['value'] == '2'


def test_pull_skips_task_without_local_project(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    fake.seed('jobs', 'rec-task', {'任务ID': 'JOB-0001', '所属项目ID': [{'id': 'rec-missing'}], '标题': '任务',
                                   '目标': '', '状态': ['进行中'], '进度摘要': '', '下一动作': '',
                                   '等待原因': '', '更新时间': '', '执行者': ''})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_tasks'] == 0
    assert sync._get_task('JOB-0001') is None


def test_pull_applies_human_edits_without_drift(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, goal='旧目标', status='active')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    project = sync._get_project('PRJ-0001')
    record_id = project['feishu_record_id']
    # A human edits the goal and status directly in Feishu.
    fake.tables['projects'][record_id]['目标与边界'] = '新目标'
    fake.tables['projects'][record_id]['状态'] = ['暂停']
    report = sync.pull()
    assert report['updated_projects'] == 1
    assert report['conflicts'] == []
    assert report['errors'] == []
    project = sync._get_project('PRJ-0001')
    assert project['goal'] == '新目标'
    assert project['status'] == 'paused'


def test_pull_repairs_missing_record_id_when_in_sync(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, aliases=['x'], goal='目标', status='active', status_note='', owner='')
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p', aliases='x', goal='目标')
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_projects'] == 0
    assert report['updated_projects'] == 0
    assert sync._get_project('PRJ-0001')['feishu_record_id'] == 'rec-p'


def test_pull_conflict_detection_both_changed(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, goal='本地原值')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_project('PRJ-0001')['feishu_record_id']
    fake.tables['projects'][record_id]['目标与边界'] = '远端改动'
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET goal='本地改动' WHERE project_id='PRJ-0001'")
    report = sync.pull()
    assert len(report['conflicts']) == 1
    conflict = report['conflicts'][0]
    assert conflict['entity'] == 'project'
    assert conflict['id'] == 'PRJ-0001'
    assert conflict['local']['目标与边界'] == '本地改动'
    assert conflict['remote']['目标与边界'] == '远端改动'
    # Local is left intact, never overwritten.
    assert sync._get_project('PRJ-0001')['goal'] == '本地改动'


def test_pull_applies_human_task_edits_without_drift(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w, goal='旧目标', status='in_progress')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_task('JOB-0001')['feishu_record_id']
    fake.tables['jobs'][record_id]['目标'] = '新目标'
    fake.tables['jobs'][record_id]['状态'] = ['已完成']
    report = sync.pull()
    assert report['updated_tasks'] == 1
    assert report['conflicts'] == []
    task = sync._get_task('JOB-0001')
    assert task['goal'] == '新目标'
    assert task['status'] == 'completed'


def test_handed_off_sync_and_remote_confirmation(tmp_path):
    service = Service(tmp_path, actor_id='bot:original', actor_name='登记人')
    service.call('init')
    pid = service.call('manage_project', {'action': 'create', 'name': '交稿'})['project_id']
    task = service.call('manage_task', {'action': 'create', 'project_id': pid, 'title': '成本'})['task']
    tid = task['task_id']
    service.call('manage_task', {'action': 'update', 'task_id': tid, 'handoff_note': '含税'})
    fake = FakeLark()
    sync = make_sync(service.w, fake)
    sync.push()
    stored = sync._get_task(tid)
    row = fake.tables['jobs'][stored['feishu_record_id']]
    assert row['状态'] == ['已交稿']
    legacy = {k: v for k, v in stored.items() if k not in ('registered_by_id', 'registered_by_name')}
    fields = sync._task_fields(legacy, row['所属项目ID'][0]['id'])
    assert sync._fields_hash(fields) == stored['feishu_synced_hash']
    row['执行者'] = '复核人'
    row['状态'] = ['已完成']
    assert sync.pull()['updated_tasks'] == 1
    opened = service.call('workspace_context', {'task_id': tid})
    assert opened['task']['status'] == 'completed' and not opened['pending_confirm']
    assert opened['task']['last_agent'] == '复核人'
    assert opened['task']['registered_by_id'] == 'bot:original'
    assert opened['task']['registered_by_name'] == '登记人'
    assert sync.push()['pushed_tasks'] == 0
    assert '[confirmed] [JOB-0001] 含税' in opened['project_card']


def test_pull_task_conflict_both_changed(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w, goal='本地原值')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_task('JOB-0001')['feishu_record_id']
    fake.tables['jobs'][record_id]['目标'] = '远端改动'
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE tasks SET goal='本地改动' WHERE task_id='JOB-0001'")
    report = sync.pull()
    assert len(report['conflicts']) == 1
    conflict = report['conflicts'][0]
    assert conflict['entity'] == 'task'
    assert conflict['id'] == 'JOB-0001'
    # Local is left intact.
    assert sync._get_task('JOB-0001')['goal'] == '本地改动'


def test_pull_advances_counters_past_higher_ids(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p', pid='PRJ-0007')
    fake.seed('jobs', 'rec-t', {'任务ID': 'JOB-0003', '所属项目ID': [{'id': 'rec-p'}], '标题': '任务',
                                 '目标': '', '状态': ['进行中'], '进度摘要': '', '下一动作': '',
                                 '等待原因': '', '更新时间': '', '执行者': ''})
    sync = make_sync(w, fake)
    sync.pull()
    with w.db().connect() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='next_project_num'").fetchone()['value'] == '8'
        assert conn.execute("SELECT value FROM meta WHERE key='next_task_num'").fetchone()['value'] == '4'


# -- unified deadline ---------------------------------------------------------

def test_unified_deadline_timed_out_on_slow_transport(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    fake = FakeLark()
    fake.timeout_error = subprocess.TimeoutExpired(cmd='lark-cli', timeout=0.5)
    sync = make_sync(w, fake)
    report = sync.push()
    assert report['timed_out'] is True
    assert report['pushed_projects'] == 0


def test_deadline_elapsed_stops_before_transport(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    fake = FakeLark()
    sync = make_sync(w, fake)
    report = sync.push(timeout=0)
    assert report['timed_out'] is True
    assert fake.calls == []


# -- sync / best-effort -------------------------------------------------------

def test_sync_both_combines_reports(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p')
    sync = make_sync(w, fake)
    report = sync.sync('both')
    assert report['direction'] == 'both'
    assert report['pull']['created_projects'] == 1
    assert report['timed_out'] is False
    assert sync._get_project('PRJ-0001')['feishu_record_id'] == 'rec-p'


def test_sync_invalid_direction(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    with pytest.raises(Error) as exc:
        FeishuSync(w).sync('sideways')
    assert exc.value.code == 'INVALID_ARGUMENT'


def test_best_effort_push_entity_success(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w)
    fake = FakeLark()
    sync = make_sync(w, fake)
    assert sync.best_effort_push_entity('project', 'PRJ-0001') is None
    assert sync._get_project('PRJ-0001')['feishu_record_id']
    assert sync.best_effort_push_entity('task', 'JOB-0001') is None
    assert sync._get_task('JOB-0001')['feishu_record_id']


def test_best_effort_push_task_pushes_parent_project_first(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)  # no feishu_record_id yet
    insert_task(w)
    fake = FakeLark()
    sync = make_sync(w, fake)
    assert sync.best_effort_push_entity('task', 'JOB-0001') is None
    project = sync._get_project('PRJ-0001')
    assert project['feishu_record_id']
    task = sync._get_task('JOB-0001')
    assert task['feishu_record_id']
    # The task link now references the freshly-pushed project record.
    pushed = fake.tables['jobs'][task['feishu_record_id']]['所属项目ID']
    assert pushed == [{'id': project['feishu_record_id']}]


def test_best_effort_push_entity_never_raises(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    fake = FakeLark()
    fake.timeout_error = subprocess.TimeoutExpired(cmd='lark-cli', timeout=0.5)
    sync = make_sync(w, fake)
    warning = sync.best_effort_push_entity('project', 'PRJ-0001')
    assert isinstance(warning, str) and warning


def test_best_effort_push_entity_unconfigured_returns_warning(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    sync = FeishuSync(w)
    assert isinstance(sync.best_effort_push_entity('project', 'PRJ-0001'), str)


# -- deterministic helpers ----------------------------------------------------

def test_lark_executable_returns_string():
    assert isinstance(lark_executable(), str)
    assert lark_executable()


def test_normalize_time():
    assert _normalize_time(None) == ''
    assert _normalize_time('') == ''
    assert _normalize_time('2024-01-01T00:00:00Z') == '2024-01-01T00:00:00.000+00:00'
    assert _normalize_time('2024-01-01 00:00:00+00:00') == '2024-01-01T00:00:00.000+00:00'
    assert _normalize_time(1704067200000) == '2024-01-01T00:00:00.000+00:00'  # ms epoch
    assert _normalize_time(1704067200) == '2024-01-01T00:00:00.000+00:00'      # s epoch


def test_link_ids_graceful():
    assert _link_ids([{'id': 'rec1'}, {'id': 'rec2'}]) == ['rec1', 'rec2']
    assert _link_ids(['rec1']) == ['rec1']
    assert _link_ids('rec1') == ['rec1']
    assert _link_ids(None) == []


# -- regression: conflicted rows must survive the push phase of "both" ---------

def test_sync_both_does_not_overwrite_conflicted_rows(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, goal='本地原值')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_project('PRJ-0001')['feishu_record_id']
    # A human edits the goal in Feishu while the local copy also diverges.
    fake.tables['projects'][record_id]['目标与边界'] = '远端改动'
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET goal='本地改动' WHERE project_id='PRJ-0001'")
    report = sync.sync('both')
    # Pull flags the conflict; the following push must not clobber the remote edit.
    assert len(report['pull']['conflicts']) == 1
    assert report['pull']['conflicts'][0]['entity'] == 'project'
    assert fake.tables['projects'][record_id]['目标与边界'] == '远端改动'
    assert sync._get_project('PRJ-0001')['goal'] == '本地改动'


# -- regression: remote task project reassignment is rejected -----------------

def test_pull_rejects_task_project_reassignment(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', '甲')
    insert_project(w, 'PRJ-0002', '乙')
    insert_task(w, 'JOB-0001', project_id='PRJ-0001')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    task_record = sync._get_task('JOB-0001')['feishu_record_id']
    other_record = sync._get_project('PRJ-0002')['feishu_record_id']
    # A human reassigns the task to another project in Feishu.
    fake.tables['jobs'][task_record]['所属项目ID'] = [{'id': other_record}]
    report = sync.pull()
    assert report['updated_tasks'] == 0
    assert any('reassignment' in err for err in report['errors'])
    # SQLite project_id is never moved while the files stay in the old project.
    assert sync._get_task('JOB-0001')['project_id'] == 'PRJ-0001'


# -- regression: pull re-reads and compares inside the write transaction -------

def test_update_project_rechecks_state_in_write_transaction(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, goal='原值')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_project('PRJ-0001')['feishu_record_id']
    # Simulate a concurrent local edit after the sync point: the row no longer
    # matches its stored hash, so a stale update decision must be refused.
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET goal='并发改动' WHERE project_id='PRJ-0001'")
    remote_fields = sync._remote_project_fields(fake.tables['projects'][record_id])
    conflicts = []
    status = sync._update_project_from_remote(
        'PRJ-0001', remote_fields, record_id, sync._fields_hash(remote_fields),
        conflicts, float('inf'),
    )
    assert status == 'conflict'
    assert len(conflicts) == 1
    assert sync._get_project('PRJ-0001')['goal'] == '并发改动'


def test_update_task_rechecks_state_in_write_transaction(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w, goal='原值')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_task('JOB-0001')['feishu_record_id']
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE tasks SET goal='并发改动' WHERE task_id='JOB-0001'")
    remote_fields = sync._remote_task_fields(fake.tables['jobs'][record_id])
    conflicts = []
    status = sync._update_task_from_remote(
        'JOB-0001', remote_fields, 'PRJ-0001', record_id, sync._fields_hash(remote_fields),
        conflicts, float('inf'),
    )
    assert status == 'conflict'
    assert len(conflicts) == 1
    assert sync._get_task('JOB-0001')['goal'] == '并发改动'


# -- regression: remote create/update must obey local name/alias/path rules ----

def test_pull_rejects_invalid_project_name(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    fake.seed('projects', 'rec-bad', {'项目ID': 'PRJ-0001', '项目名称': 'a/b', '别名': '', '目标与边界': '',
                                       '状态': ['进行中'], '状态说明': '', '项目目录': '项目/PRJ-0001_a/b',
                                       '负责人': ''})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_projects'] == 0
    assert sync._get_project('PRJ-0001') is None
    assert any('name' in err.lower() for err in report['errors'])


def test_pull_rejects_project_name_conflict(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', '建设')
    fake = FakeLark()
    fake.seed('projects', 'rec-p2', {'项目ID': 'PRJ-0002', '项目名称': '建设', '别名': '', '目标与边界': '',
                                      '状态': ['进行中'], '状态说明': '', '项目目录': '项目/PRJ-0002_建设',
                                      '负责人': ''})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_projects'] == 0
    assert sync._get_project('PRJ-0002') is None
    assert any('name' in err.lower() for err in report['errors'])


def test_pull_rejects_project_name_as_alias_conflict(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', '甲', aliases=['建设'])
    fake = FakeLark()
    fake.seed('projects', 'rec-p2', {'项目ID': 'PRJ-0002', '项目名称': '建设', '别名': '', '目标与边界': '',
                                      '状态': ['进行中'], '状态说明': '', '项目目录': '项目/PRJ-0002_建设',
                                      '负责人': ''})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_projects'] == 0
    assert sync._get_project('PRJ-0002') is None
    assert any('alias' in err.lower() for err in report['errors'])


# -- regression: deadline bounds runner timeout and blocks row/DB work ---------

def test_command_timeout_bounded_by_remaining(tmp_path, monkeypatch):
    w = Workspace(tmp_path)
    w.init()
    sync = FeishuSync(w)
    sync.config = {'base_token': 'tok', 'projects_table': 'projects', 'jobs_table': 'jobs'}
    received = []

    def runner(argv, cwd, timeout):
        received.append(timeout)
        return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr='')

    sync.runner = runner
    monkeypatch.setattr(sync, '_remaining', lambda deadline: 0.3)
    sync._command('+record-list', 'projects', ['--limit', '1'], deadline=0.0)
    assert received == [0.3]
    assert all(t <= 0.3 for t in received)


def test_pull_deadline_elapsed_stops_before_transport(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    sync = make_sync(w, fake)
    report = sync.pull(timeout=0)
    assert report['timed_out'] is True
    assert fake.calls == []


# -- regression: record listing validates NDJSON, cursor and no-progress -------

def test_pull_errors_on_missing_ndjson_output(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p')

    def runner(argv, cwd, timeout):
        if '+record-list' in argv:
            # Success but never writes the requested output file.
            return SimpleNamespace(returncode=0, stdout='{"ok": true, "has_more": false}', stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.pull()
    assert report['created_projects'] == 0
    assert any('NDJSON' in err for err in report['errors'])


def test_pull_errors_on_invalid_ndjson_output(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p')

    def runner(argv, cwd, timeout):
        if '+record-list' in argv:
            output = argv[argv.index('--output') + 1]
            dest = Path(cwd) / output
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text('not-json\n', encoding='utf-8')
            return SimpleNamespace(returncode=0, stdout='{"ok": true, "has_more": false}', stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.pull()
    assert report['created_projects'] == 0
    assert any('NDJSON' in err for err in report['errors'])


def test_pull_terminates_on_no_progress_listing(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()

    def runner(argv, cwd, timeout):
        if '+record-list' in argv:
            output = argv[argv.index('--output') + 1]
            dest = Path(cwd) / output
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text('', encoding='utf-8')
            # Server keeps claiming more rows but returns none and no cursor.
            return SimpleNamespace(returncode=0, stdout='{"ok": true, "has_more": true}', stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.pull()
    assert report['timed_out'] is False
    assert report['created_projects'] == 0
    assert report['completed']['projects'] is False
    assert any('pagination' in err.lower() for err in report['errors'])


def test_sync_both_suppresses_push_on_no_progress_pagination(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', '甲', goal='原值')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_project('PRJ-0001')['feishu_record_id']
    fake.tables['projects'][record_id]['目标与边界'] = '远端未读新值'
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET goal='本地改动' WHERE project_id='PRJ-0001'")

    def runner(argv, cwd, timeout):
        if '+record-list' in argv and argv[argv.index('--table-id') + 1] == 'projects':
            output = argv[argv.index('--output') + 1]
            dest = Path(cwd) / output
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text('', encoding='utf-8')
            return SimpleNamespace(returncode=0, stdout='{"ok": true, "has_more": true}', stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.sync('both')
    assert report['pull']['completed']['projects'] is False
    assert report['push']['pushed_projects'] == 0
    assert fake.tables['projects'][record_id]['目标与边界'] == '远端未读新值'


def test_pull_uses_server_next_offset(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p1', pid='PRJ-0001')
    _seed_remote_project(fake, 'rec-p2', pid='PRJ-0002', name='乙')

    def runner(argv, cwd, timeout):
        if '+record-list' in argv and argv[argv.index('--table-id') + 1] == 'projects':
            offset = int(argv[argv.index('--offset') + 1])
            output = argv[argv.index('--output') + 1]
            dest = Path(cwd) / output
            dest.parent.mkdir(parents=True, exist_ok=True)
            rows = list(fake.tables['projects'].values())
            if offset < len(rows):
                page = rows[offset:offset + 1]
                dest.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in page) + '\n',
                                encoding='utf-8')
                return SimpleNamespace(returncode=0, stdout=json.dumps(
                    {'ok': True, 'has_more': True, 'next_offset': offset + 1}), stderr='')
            dest.write_text('', encoding='utf-8')
            return SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'has_more': False}), stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.pull()
    assert report['created_projects'] == 2
    assert sync._get_project('PRJ-0001') is not None
    assert sync._get_project('PRJ-0002') is not None


# -- regression: rejected rows and incomplete tables block the "both" push -----

def test_sync_both_does_not_push_rejected_rows(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', '甲')
    insert_project(w, 'PRJ-0002', '乙')
    insert_task(w, 'JOB-0001', project_id='PRJ-0001', goal='旧目标')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    task_record = sync._get_task('JOB-0001')['feishu_record_id']
    other_record = sync._get_project('PRJ-0002')['feishu_record_id']
    # Remote reassigns the task and edits its goal; local also edits the goal.
    fake.tables['jobs'][task_record]['所属项目ID'] = [{'id': other_record}]
    fake.tables['jobs'][task_record]['目标'] = '远端目标'
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE tasks SET goal='本地目标' WHERE task_id='JOB-0001'")
    report = sync.sync('both')
    # The rejected task's remote link and goal must survive the push phase.
    assert fake.tables['jobs'][task_record]['所属项目ID'] == [{'id': other_record}]
    assert fake.tables['jobs'][task_record]['目标'] == '远端目标'
    assert sync._get_task('JOB-0001')['goal'] == '本地目标'
    assert report['push']['pushed_tasks'] == 0


def test_sync_both_suppresses_push_after_listing_error(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', '甲', goal='原值')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    record_id = sync._get_project('PRJ-0001')['feishu_record_id']
    with w.db().connect(write=True) as conn:
        conn.execute("UPDATE projects SET goal='本地目标' WHERE project_id='PRJ-0001'")

    def runner(argv, cwd, timeout):
        if '+record-list' in argv and argv[argv.index('--table-id') + 1] == 'projects':
            return SimpleNamespace(returncode=1, stdout='', stderr='listing boom')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.sync('both')
    assert report['push']['pushed_projects'] == 0
    # The local edit was never pushed over the (unread) remote state.
    assert fake.tables['projects'][record_id]['目标与边界'] == '原值'


def test_pull_reads_manifest_only_pagination(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p1', pid='PRJ-0001')
    _seed_remote_project(fake, 'rec-p2', pid='PRJ-0002', name='乙')

    def runner(argv, cwd, timeout):
        if '+record-list' in argv and argv[argv.index('--table-id') + 1] == 'projects':
            offset = int(argv[argv.index('--offset') + 1])
            output = argv[argv.index('--output') + 1]
            dest = Path(cwd) / output
            dest.parent.mkdir(parents=True, exist_ok=True)
            rows = list(fake.tables['projects'].values())
            page = rows[offset:offset + 1]
            dest.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in page) + ('\n' if page else ''),
                            encoding='utf-8')
            # Pagination metadata lives only in the sibling manifest, not stdout.
            manifest = dest.with_suffix('.manifest.json')
            manifest.write_text(json.dumps({
                'records_count': len(page),
                'has_more': offset + 1 < len(rows),
                'next_offset': offset + 1 if offset + 1 < len(rows) else None,
            }, ensure_ascii=False), encoding='utf-8')
            return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.pull()
    assert report['created_projects'] == 2
    assert sync._get_project('PRJ-0001') is not None
    assert sync._get_project('PRJ-0002') is not None


def test_pull_errors_on_incomplete_manifest(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-p')

    def runner(argv, cwd, timeout):
        if '+record-list' in argv and argv[argv.index('--table-id') + 1] == 'projects':
            output = argv[argv.index('--output') + 1]
            dest = Path(cwd) / output
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text('', encoding='utf-8')
            manifest = dest.with_suffix('.manifest.json')
            manifest.write_text(json.dumps({'records_count': 5, 'has_more': False}), encoding='utf-8')
            return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.pull()
    assert report['completed']['projects'] is False
    assert any('incomplete' in err for err in report['errors'])


# -- regression: remote alias/name uniqueness applies to create and update -----

def test_pull_rejects_alias_collision_on_create(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', 'Alpha')
    fake = FakeLark()
    fake.seed('projects', 'rec-beta', {'项目ID': 'PRJ-0002', '项目名称': 'Beta', '别名': 'Alpha', '目标与边界': '',
                                        '状态': ['进行中'], '状态说明': '', '项目目录': '项目/PRJ-0002_Beta',
                                        '负责人': ''})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_projects'] == 0
    assert sync._get_project('PRJ-0002') is None
    assert any('alias' in err.lower() for err in report['errors'])


def test_pull_rejects_alias_collision_on_update(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, 'PRJ-0001', 'Alpha')
    insert_project(w, 'PRJ-0002', 'Beta')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    beta_record = sync._get_project('PRJ-0002')['feishu_record_id']
    # Remote adds alias "Alpha" to Beta, which collides with the Alpha project.
    fake.tables['projects'][beta_record]['别名'] = 'Alpha'
    report = sync.pull()
    assert report['updated_projects'] == 0
    assert any('alias' in err.lower() for err in report['errors'])
    assert sync._get_project('PRJ-0002')['aliases'] == []


def test_pull_rejects_alias_equal_to_own_name(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    fake.seed('projects', 'rec-p', {'项目ID': 'PRJ-0001', '项目名称': 'Alpha', '别名': 'Alpha', '目标与边界': '',
                                     '状态': ['进行中'], '状态说明': '', '项目目录': '项目/PRJ-0001_Alpha',
                                     '负责人': ''})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert report['created_projects'] == 0
    assert sync._get_project('PRJ-0001') is None
    assert any('differ' in err.lower() for err in report['errors'])


def test_pull_guards_remote_ids_and_normalizes_rich_text_status_and_time(tmp_path):
    import datetime as dt

    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, status='暂停', goal={'text': '项目目标'})
    _seed_remote_project(fake, 'invalid', pid='PRJ-1/../../x')
    remote = {'任务ID': [{'text': 'JOB-0001'}], '所属项目ID': [{'id': 'rec-proj'}],
              '标题': [{'text': '设计/'}, {'label': '校验'}], '目标': {'label': '目标'},
              '状态': [{'label': '等待'}], '更新时间': '昨天', '执行者': 'agent'}
    fake.seed('jobs', 'task', remote)
    fake.seed('jobs', 'invalid-task', {**remote, '任务ID': 'JOB-1/../../x'})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert {item['id'] for item in report['rejected']} == {'JOB-1/../../x', 'PRJ-1/../../x'}
    project, task = sync._get_project('PRJ-0001'), sync._get_task('JOB-0001')
    assert project['goal'] == '项目目标'
    assert task['title'] == '设计/校验' and task['goal'] == '目标'
    assert task['directory_name'] == 'JOB-0001_设计_校验'
    assert w.path(project['path'] + '/工作/' + task['directory_name'] + '/工作稿').is_dir()
    assert dt.datetime.fromisoformat(task['updated_at']).tzinfo
    fake.tables['jobs']['task']['目标'] = {'text': '再次更新'}
    assert sync.pull()['updated_tasks'] == 1
    assert sync._get_task('JOB-0001')['updated_at'] == task['updated_at']
    fake.tables['projects']['rec-proj']['状态'] = ['未识别']
    fake.tables['jobs']['task']['状态'] = ['未知']
    report = sync.pull()
    assert {'JOB-0001', 'PRJ-0001'} <= {item['id'] for item in report['rejected']}
    assert sync._get_project('PRJ-0001')['status'] == 'paused'
    assert sync._get_task('JOB-0001')['status'] == 'blocked'


def test_pull_rejects_alias_in_task_tree_and_cleans_up(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake)
    sync = make_sync(w, fake)
    sync.pull()
    base = w.path(sync._get_project('PRJ-0001')['path'])
    (base / '成果').rmdir()
    try:
        (base / '成果').symlink_to(base / '资料', target_is_directory=True)
    except OSError:
        pytest.skip('directory symlinks unavailable')
    fake.seed('jobs', 'task', {'任务ID': 'JOB-0001', '所属项目ID': [{'id': 'rec-proj'}],
                               '标题': '任务', '状态': ['进行中']})
    assert sync.pull()['rejected'] == [{'entity': 'task', 'id': 'JOB-0001'}]
    assert not any((base / '资料').iterdir()) and not any((base / '工作').iterdir())
    assert sync._get_task('JOB-0001') is None


def test_pull_replays_sparse_overlapping_pages_and_stops_at_terminal_cursor(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake, 'rec-a', name='甲')
    _seed_remote_project(fake, 'rec-b', pid='PRJ-0002', name='乙')
    first, second = fake.tables['projects'].values()
    pages = {0: ([first], True, 7), 7: ([], True, 19),
             19: ([first, second], True, 30), 30: ([], False, 99)}
    seen = []

    def runner(argv, cwd, timeout):
        if '+record-list' not in argv or argv[argv.index('--table-id') + 1] != 'projects':
            return fake.runner(argv, cwd, timeout)
        offset = int(argv[argv.index('--offset') + 1])
        assert offset not in seen
        seen.append(offset)
        rows, more, cursor = pages[offset]
        dest = Path(cwd) / argv[argv.index('--output') + 1]
        dest.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        data = {'has_more': more, 'next_offset': cursor, 'records_count': len(rows)}
        return SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'data': data}), stderr='')

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.pull()
    assert seen == [0, 7, 19, 30]
    assert report['completed'] == {'projects': True, 'tasks': True}
    assert not report['errors'] and not report['conflicts']
    assert report['created_projects'] == 2 and report['updated_projects'] == 0
    assert sync._project_id_by_record() == {'rec-a': 'PRJ-0001', 'rec-b': 'PRJ-0002'}


def test_pull_skips_missing_and_malformed_links_without_guessing_parent(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    fake = FakeLark()
    _seed_remote_project(fake)
    links = [{}, {'所属项目ID': None}, {'所属项目ID': []},
             {'所属项目ID': [{'name': '建设'}, None, {'id': 'rec-unknown'}]},
             {'所属项目ID': [{'id': 'rec-proj'}]}]
    for i, link in enumerate(links, 1):
        fake.seed('jobs', f'rec-{i}', {'任务ID': f'JOB-{i:04d}', '标题': '任务',
                                      '状态': [{'label': '进行中'}], **link})
    sync = make_sync(w, fake)
    report = sync.pull()
    assert not report['errors'] and report['created_tasks'] == 1
    assert [(t['task_id'], t['project_id']) for t in sync._fetch_tasks()] == [('JOB-0005', 'PRJ-0001')]


@pytest.mark.parametrize('fields', [None, {'name': '负责人'}, [None], [{'name': ['负责人']}],
                                    [{'name': '负责人', 'type': 'text'}, {'name': '负责人', 'type': 'user'}]])
def test_malformed_project_schema_blocks_both_directions(tmp_path, fields):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, owner='本地')
    fake = FakeLark()

    def runner(argv, cwd, timeout):
        if '+field-list' in argv and argv[argv.index('--table-id') + 1] == 'projects':
            payload = {'ok': True, 'data': {'fields': fields}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr='')
        return fake.runner(argv, cwd, timeout)

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    report = sync.sync('both')
    assert report['pull']['completed']['projects'] is False
    assert report['pull']['errors'] and report['push']['pushed_projects'] == 0
    assert not any('+record-upsert' in call for call in fake.calls)
    assert sync._get_project('PRJ-0001')['owner'] == '本地'


def test_people_owner_survives_unrequested_user_payload_after_write(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w, owner='本地')
    fake = FakeLark()
    fake.schema['projects']['负责人'] = 'user'
    people = [{'id': 'ou_example', 'name': '甲'}, {'id': 'ou_other', 'name': '乙'}]
    _seed_remote_project(fake, owner=people)

    def runner(argv, cwd, timeout):
        response = fake.runner(argv, cwd, timeout)
        if '+record-list' in argv and '--filter-json' not in argv and 'projects' in argv:
            # Replay a CLI that also echoes an unrequested people column.
            dest = Path(cwd) / argv[argv.index('--output') + 1]
            row = json.loads(dest.read_text(encoding='utf-8'))
            dest.write_text(json.dumps({**row, '负责人': people}), encoding='utf-8')
        return response

    sync = FeishuSync(w, runner=runner)
    sync.configure('tok', 'projects', 'jobs')
    assert sync.push()['pushed_projects'] == 1
    remote = fake.tables['projects']['rec-proj']
    assert remote['负责人'] == people
    remote['目标与边界'] = '已复核'
    report = sync.sync('both')
    assert report['pull']['updated_projects'] == 1 and not report['pull']['errors']
    assert report['push']['pushed_projects'] == 0
    local = sync._get_project('PRJ-0001')
    assert (local['owner'], local['goal']) == ('本地', '已复核')
    writes = [json.loads(c[c.index('--json') + 1]) for c in fake.calls if '+record-upsert' in c]
    assert len(writes) == 1 and '负责人' not in writes[0]
    assert remote['负责人'] == people


@pytest.mark.parametrize('options', [None, [], [{'name': '待验收'}]])
def test_missing_handoff_option_warns_without_demotion_or_blocking_other_rows(tmp_path, options):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    insert_task(w, status='handed_off')
    insert_task(w, tid='JOB-0002')
    fake = FakeLark()
    fake.task_options = options
    sync = make_sync(w, fake)
    report = sync.push()
    assert not report['errors'] and report['pushed_tasks'] == 1
    assert '已交稿' in report['warnings'][0] and 'JOB-0001' in report['warnings'][0]
    assert '已交稿' in sync.best_effort_push_entity('task', 'JOB-0001')
    assert sync._get_task('JOB-0001')['status'] == 'handed_off'
    assert sync._get_task('JOB-0001')['feishu_synced_hash'] is None
    fake.task_options = ['已交稿']
    assert sync.push()['pushed_tasks'] == 1


@pytest.mark.parametrize('missing_column', [True, False])
def test_pull_same_handed_off_status_keeps_legacy_timestamp(tmp_path, missing_column):
    w = Workspace(tmp_path)
    w.init()
    insert_project(w)
    stamp = '2020-01-01T00:00:00+00:00'
    insert_task(w, status='handed_off', updated_at=stamp)
    if missing_column:
        with w.db().connect(write=True) as conn:
            conn.execute('ALTER TABLE tasks DROP COLUMN handed_off_at')
    fake = FakeLark()
    sync = make_sync(w, fake)
    sync.push()
    tid = 'JOB-0001'
    row = fake.tables['jobs'][sync._get_task(tid)['feishu_record_id']]
    row['标题'] = '新标题'
    row['更新时间'] = '2026-01-01T00:00:00+00:00'
    assert sync.pull()['updated_tasks'] == 1
    task = sync._get_task(tid)
    assert task['title'] == '新标题' and task['updated_at'].startswith('2026')
    assert task['handed_off_at'] == stamp
    assert Service(tmp_path).call('manage_task', {'action': 'list'})['dormant_handed_off_count'] == 1


def test_windows_lark_uses_path_and_npm_native_binary(tmp_path, monkeypatch):
    from aiws import feishu_sync

    monkeypatch.setattr(feishu_sync, 'os', SimpleNamespace(name='nt'))
    paths = {'lark-cli': str(tmp_path / 'custom/LARK-CLI.EXE')}
    monkeypatch.setattr(feishu_sync.shutil, 'which', paths.get)
    assert lark_executable() == paths['lark-cli']
    for prefix in ('npm', 'node_modules/.bin'):
        shim = tmp_path / prefix / 'lark-cli.cmd'
        paths['lark-cli'] = str(shim)
        packages = tmp_path / ('npm/node_modules' if prefix == 'npm' else 'node_modules')
        binary = packages / '@larksuite/cli/bin/lark-cli.exe'
        binary.parent.mkdir(parents=True)
        binary.touch()
        assert lark_executable() == str(binary)
    shim = tmp_path / 'another/lark-cli.cmd'
    entry = shim.parent / 'node_modules/@larksuite/cli/dist/main.js'
    entry.parent.mkdir(parents=True)
    entry.touch()
    shim.write_text(r'"%_prog%" "%dp0%\node_modules\@larksuite\cli\dist\main.js" %*', encoding='utf-8')
    paths.update({'lark-cli': str(shim), 'node.exe': str(tmp_path / 'node.exe')})
    assert feishu_sync._lark_command() == [paths['node.exe'], str(entry)]
    shim.unlink()
    paths['lark-cli.exe'] = str(tmp_path / 'bin/lark-cli.exe')
    assert lark_executable() == paths['lark-cli.exe']
