import inspect
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiws import migration as migration_module
from aiws.core import Error, Workspace, load_json, put_json, sha256_bytes
from aiws.files import Files
from aiws.maintenance import Maintenance
from aiws.migration import Migration
from aiws.platform_runtime import workspace_release_key
from aiws.projects import Projects
from aiws.tasks import Tasks


@pytest.mark.parametrize('missing', [
    ('registered_by_id', 'registered_by_name'), ('registered_by_id',), ('registered_by_name',),
])
def test_v2_registration_columns_only_added_on_create(tmp_path, missing):
    w = Workspace(tmp_path)
    w.init()
    pid = Projects(w).create('已有项目')['project_id']
    tasks = Tasks(w)
    fields = {'registered_by_id', 'registered_by_name'}

    def columns():
        with w.db().connect() as conn:
            assert conn.execute('PRAGMA user_version').fetchone()[0] == 2
            return {r['name'] for r in conn.execute('PRAGMA table_info(tasks)')
                    if r['type'] == 'TEXT' and not r['notnull']} & fields

    assert columns() == fields
    tid = tasks.create(pid, '旧任务')['task']['task_id']
    with w.db().connect(write=True) as conn:
        for field in missing:
            conn.execute(f'ALTER TABLE tasks DROP COLUMN {field}')
    for row in (tasks.get(tid), tasks.list()['items'][0], tasks.workspace_context(task_id=tid)['task']):
        assert row['registered_by_id'] is row['registered_by_name'] is None
    assert columns() == fields.difference(missing)

    bound = Tasks(w, actor={'id': 'bot:a', 'name': '甲'})
    with pytest.raises(Error, match='Session ID'):
        bound.create(pid, '回滚', session_id=' ')
    assert columns() == fields.difference(missing)
    new = bound.create(pid, '新任务')['task']
    assert columns() == fields
    assert (new['task_id'], new['registered_by_id'], new['registered_by_name']) == ('JOB-0002', 'bot:a', '甲')
    old = tasks.get(tid)
    assert old['registered_by_id'] is old['registered_by_name'] is None


@pytest.fixture
def v1(tmp_path):
    workspace = Workspace(tmp_path / 'v1')
    put_json(workspace.path('.workspace/config.json'), {
        'schema_version': 1, 'name': 'Prior workspace', 'custom': True,
    })
    workspace.path('项目').mkdir()
    return workspace


def project(w, relative, pid='PRJ-0002', name='项目', **fields):
    put_json(w.path(relative + '/.project.json'),
             {'schema_version': 1, 'project_id': pid, 'name': name, **fields})
    return relative


def job(w, jid, *, project_ids=None, **fields):
    path = w.path(f'.workspace/jobs/{jid}/job.json')
    data = {'schema_version': 1, 'job_id': jid, 'title': f'任务 {jid}', 'directory_name': jid,
            'status': 'review', 'scope': {'project_ids': project_ids or [], 'include_company': True,
                                         'include_professional': False}, **fields}
    put_json(path, data)
    return data


def timeline_event(event_id, state, body, supersedes=()):
    payload = json.dumps({'event_id': event_id, 'memory': {
        'state': state, 'category': 'decision', 'supersedes': list(supersedes),
    }})
    fingerprint = sha256_bytes(body.encode())
    return f'<!-- event:{event_id} hash:{fingerprint} -->\n<!-- aiws-memory:{payload} -->\n{body}<!-- /aiws-event -->\n'


def write(w, relative, text):
    path = w.path(relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


@pytest.mark.parametrize('root', ['项目/build', '项目/build/相机'])
def test_migrated_project_prefix_does_not_hide_file_deletions(v1, root):
    project(v1, root)
    job(v1, 'JOB-0004', project_ids=['PRJ-0002'])
    relative = f'{root}/资料/报价.md'
    quote = write(v1, relative, '报价')
    v1.ensure_ready()
    quote.unlink()
    assert Files(v1).diff_task_baseline('JOB-0004', 'PRJ-0002') == [
        {'path': relative, 'change': 'deleted'},
    ]


def test_forced_migration_preserves_paths_notes_and_publication_history(v1):
    nested = project(v1, '项目/地区/相机', name='Cafe\u0301', owner='林')
    project(v1, '项目/另一个目录', pid='PRJ-0005', name='CAFÉ')
    graph = {'jid': 'JOB-0004', 'nodes': [{'id': 'test'}]}
    original = job(v1, 'JOB-0004', project_ids=['PRJ-0002', 'PRJ-0005'],
                   orchestration=graph, acceptance=['实际交付'], completed=['已收集'],
                   context={'resume_note': '继续报价', 'working_on': '第一版'})
    job(v1, 'JOB-0008', title='未分配')
    source = write(v1, f'{nested}/资料/问题.md', '原始附件')
    work = write(v1, f'{nested}/工作/JOB-0004/工作稿/客户报价.md', '业务草稿')
    deliverable = write(v1, f'{nested}/成果/JOB-0004/报价.md', '完成版')
    old_bytes = b'old deliverable'
    old_hash = sha256_bytes(old_bytes)
    history = write(v1, '.workspace/history/files/' + old_hash, old_bytes.decode())
    put_json(v1.path('.workspace/sent/PRJ-0002/JOB-0004/event.json'), {
        'sent_id': 'legacy-send-1', 'jid': 'JOB-0004', 'name': '报价.md', 'source_hash': old_hash,
        'channel': '客户群', 'recorded_at': '2026-01-01T00:00:00Z',
    })
    put_json(v1.path('.workspace/sessions/a.json'), {'session_id': 'A', 'jid': 'JOB-0004'})
    put_json(v1.path('.workspace/sessions/b.json'), {'session_id': 'B', 'jid': 'JOB-9999'})
    entry = f'{nested}/记忆/条目'
    write(v1, entry + '/scope.md', '---\nname: scope\ndescription: 范围\nmetadata:\n'
          '  type: project\n  updated: 2026-01-01\n  source: 文件A\n---\n\n# 正文\n\n正文内容\n')
    write(v1, entry + '/preference.md', '---\ndescription: 偏好\nmetadata:\n  type: feedback\n---\n\n先验收')
    write(v1, entry + '/user.md', '---\ndescription: 用户\nmetadata:\n  type: user\n---\n\n关注项目')
    write(v1, entry + '/reference.md', '---\ndescription: 参考\nmetadata:\n  type: reference\n---\n\n资料索引')
    old_notes = '# Timeline\n' + ''.join((
        timeline_event('before', 'established', '旧结论\n'),
        timeline_event('after', 'established', '现行结论\n', ['before']),
        timeline_event('maybe', 'tentative', '待确认\n'),
        timeline_event('obsolete', 'tentative', '废止前\n'),
        timeline_event('void', 'withdrawn', '废止中\n', ['obsolete']),
    ))
    timeline = write(v1, f'{nested}/记忆/TIMELINE.md', old_notes)
    put_json(v1.path('.workspace/scenarios/reusable.json'), {
        'scenario_id': 'reusable', 'versions': [
            {'version': 1, 'title': '旧标题', 'instructions': '旧步骤'},
            {'version': 2, 'title': '复用场景', 'instructions': '新步骤', 'source_job': 'JOB-0004'},
        ],
    })
    for relative in ('.workspace/index/cache', '.workspace/backups/existing',
                     '.workspace/locks/legacy', '.workspace/gate.lock'):
        write(v1, relative, 'exclude')

    config = v1.ensure_ready()
    assert config['migrated_from'] == 1 and config['schema_version'] == 2 and config['custom']
    report = load_json(v1.path('.workspace/migrations/v1-to-v2-report.json'))
    assert report['projects'] == 3
    assert report['tasks'] == 2
    assert report['sessions'] == report['publications'] == report['templates'] == 1
    assert report['file_snapshots'] == 3
    assert report['memories'] == 5
    assert any('renamed' in warning for warning in report['warnings'])
    assert any('missing session ID or task' in warning for warning in report['warnings'])
    with tarfile.open(v1.path(report['backup'])) as archive:
        names = archive.getnames()
    assert f'{nested}/.project.json' in names and f'{nested}/记忆/TIMELINE.md' in names
    assert '.workspace/config.json' in names and '.workspace/jobs/JOB-0004/job.json' in names
    assert not any('/资料/' in name or '/成果/' in name or '/工作/' in name for name in names)
    assert not any(name.startswith(('.workspace/index', '.workspace/backups', '.workspace/locks',
                                    '.workspace/migrations', '.workspace/gate.lock')) for name in names)
    assert Projects(v1).get('PRJ-0002')['path'] == nested
    assert Projects(v1).get('PRJ-0002')['name'] == 'Café'
    assert Projects(v1).get('PRJ-0005')['name'] == 'CAFÉ (PRJ-0005)'
    assert Projects(v1).get('PRJ-0000')['name'] == '未分配任务'
    task = Tasks(v1).get('JOB-0004')
    assert task['registered_by_id'] is task['registered_by_name'] is None
    assert task['metadata'] == {'orchestration': graph, 'legacy_scope': original['scope']}
    assert task['resume_note'] == '继续报价' and task['working_on'] == '第一版'
    assert task['acceptance'] == ['实际交付'] and task['completed'] == ['已收集']
    assert Tasks(v1).get('JOB-0008')['project_id'] == 'PRJ-0000'
    assert Tasks(v1).session_task_id('A') == 'JOB-0004' and Tasks(v1).session_task_id('B') is None
    assert [p.read_text(encoding='utf-8') for p in (source, work, deliverable)] == ['原始附件', '业务草稿', '完成版']
    assert Files(v1).diff_task_baseline('JOB-0004', 'PRJ-0002') == []
    sent = Files(v1).list_publications('PRJ-0002')['items'][0]
    assert sent['pub_id'] == 'legacy-send-1' and sent['sent_to'] == '客户群'
    assert sent['target_path'] == deliverable.relative_to(v1.root).as_posix()
    assert sent['archived_path'] == history.relative_to(v1.root).as_posix()
    for slug, kind in (('scope', 'fact'), ('preference', 'preference'),
                       ('user', 'preference'), ('reference', 'fact')):
        assert v1.path(f'{nested}/记忆/{slug}.md').read_text(encoding='utf-8').startswith(f'---\nkind: {kind}\n')
    note = v1.path(f'{nested}/记忆/scope.md').read_text(encoding='utf-8')
    assert note == '---\nkind: fact\nsummary: 范围\nupdated: 2026-01-01\nsource: 文件A\n---\n\n# 正文\n\n正文内容\n'
    decisions = v1.path(f'{nested}/记忆/migrated-decisions.md').read_text(encoding='utf-8')
    assert 'kind: decision' in decisions and '现行结论' in decisions and '待确认' in decisions
    assert '旧结论' not in decisions and '废止前' not in decisions and '废止中' not in decisions
    assert not timeline.exists()
    assert v1.path(f'{nested}/记忆/TIMELINE-archive.md').read_text(encoding='utf-8') == old_notes
    template = v1.path('模板/reusable.md').read_text(encoding='utf-8')
    assert 'kind: template' in template and 'summary: 复用场景' in template and '新步骤' in template
    assert '旧步骤' not in template
    context = Tasks(v1).workspace_context(task_id='JOB-0004', query='复用场景')
    # The four original files in 记忆/条目/ are now addressable alongside the migrated notes.
    from aiws.memories import Memories
    notes = Memories(v1).list('PRJ-0002')['items']
    assert {f'{nested}/记忆/{name}.md' for name in ('scope', '条目/scope', 'migrated-decisions')} <= {
        note['id'] for note in notes
    }
    assert context['memory_counts']['project'] == {'decision': 1, 'fact': 6, 'preference': 2}
    assert context['memory_omitted_count'] == 4
    assert context['memory_index'][0]['id'] == f'{nested}/记忆/migrated-decisions.md'
    assert context['templates'][0]['name'] == 'reusable'
    assert Maintenance(v1).doctor()['healthy']
    assert Projects(v1).create('新项目')['project_id'] == 'PRJ-0006'
    assert Tasks(v1).create('PRJ-0002', '新任务')['task']['task_id'] == 'JOB-0009'
    assert not v1.init()['migrated']
    assert Migration(v1).migrate_v1_to_v2() == report
    assert len(list(v1.path('.workspace/migrations').glob('v1-backup-*.tar.gz'))) == 1


def test_mismatched_and_corrupt_job_records_are_quarantined(v1):
    project(v1, '项目/产品')
    job(v1, 'JOB-0003', project_ids=['PRJ-0002'], job_id='JOB-9999')
    invalid = write(v1, '.workspace/jobs/JOB-0004/job.json', '{ corrupted')
    good = job(v1, 'JOB-0005', project_ids=['PRJ-0002'])
    wrong = v1.path('.workspace/jobs/JOB-0003/job.json')
    wrong_bytes, invalid_bytes = wrong.read_bytes(), invalid.read_bytes()
    report = v1.init()['migration']
    assert report['tasks'] == 1
    assert {item['task_id'] for item in report['quarantined']} == {'JOB-0003', 'JOB-0004'}
    quarantine = v1.path('.workspace/migrations/quarantined')
    assert (quarantine / 'JOB-0003_job.json').read_bytes() == wrong.read_bytes() == wrong_bytes
    assert (quarantine / 'JOB-0004_job.json').read_bytes() == invalid.read_bytes() == invalid_bytes
    assert Tasks(v1).list(status='all')['items'][0]['task_id'] == good['job_id']


def _active(w):
    config = {'schema_version': 1, 'mode': 'active', 'base_token': 'fake',
              'projects_table': 'tblProjects', 'jobs_table': 'tblJobs', 'coordinator': 'old'}
    put_json(w.path('.workspace/feishu.json'), config)
    return config


def test_active_feishu_import_reads_all_pages_and_remote_only_jobs(v1):
    _active(v1)
    project(v1, '项目/旧目录', pid='PRJ-0002', name='本地名称')
    job(v1, 'JOB-0009', project_ids=['PRJ-0002'], title='过期任务名称')
    draft = write(v1, '项目/旧目录/工作/JOB-0009/工作稿/保留.txt', '原草稿')
    write(v1, '.workspace/jobs/JOB-0042/job.json', '{invalid mirror')
    manifest_hash = 'abc123'
    put_json(v1.path(f'.workspace/manifests/{manifest_hash}.json'), {
        'schema_version': 1, 'artifacts': [], 'sources': [], 'completed': ['清单内容'],
    })
    remote_dir = '项目/远端组/远端'
    write(v1, f'{remote_dir}/记忆/已有.md', '备份应包括没有本地项目镜像的记忆')

    def row(record_id, **data):
        return {'record_id': record_id, '执行数据': json.dumps(data)}

    pages = {
        ('tblProjects', 0): [row('rec1', project_id='PRJ-0002', path='项目/新目录', name='Remote')],
        ('tblProjects', 100): [row('rec2', project_id='PRJ-0012', path=remote_dir, name='远端项目')],
        ('tblJobs', 0): [row('rec3', job_id='JOB-0009', title='新任务名称', scope={'project_ids': ['PRJ-0002']})],
        ('tblJobs', 100): [row('rec4', job_id='JOB-0042', title='远端独有', manifest_hash=manifest_hash,
                              scope={'project_ids': ['PRJ-0012'], 'include_company': True})],
    }
    calls = []

    def runner(argv, timeout):
        assert argv[1:3] == ['base', '+record-list']
        assert 0 < timeout <= 20
        key = argv[argv.index('--table-id') + 1], int(argv[argv.index('--offset') + 1])
        calls.append(key)
        output = v1.path(argv[argv.index('--output') + 1])
        records = pages[key]
        output.write_text('\n'.join(json.dumps(row) for row in records), encoding='utf-8')
        put_json(output.with_suffix('.manifest.json'), {
            'has_more': key[1] == 0, 'next_offset': 100, 'records_count': len(records),
        })
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'ok': True, 'data': {}}))

    report = Migration(v1).migrate_v1_to_v2(feishu_runner=runner, deadline_seconds=20)
    assert calls == list(pages)
    assert report['projects'] == report['tasks'] == 2
    assert Projects(v1).get('PRJ-0002')['name'] == 'Remote'
    assert Projects(v1).get('PRJ-0002')['path'] == '项目/旧目录'
    assert draft.read_text(encoding='utf-8') == '原草稿'
    assert v1.path('项目/旧目录/.project.json').is_file()
    assert Projects(v1).get('PRJ-0012')['path'] == remote_dir
    latest_job = Tasks(v1).get('JOB-0009')
    assert latest_job['title'] == '新任务名称' and latest_job['project_id'] == 'PRJ-0002'
    remote_job = Tasks(v1).get('JOB-0042')
    assert remote_job['title'] == '远端独有'
    assert remote_job['feishu_record_id'] == 'rec4'
    assert remote_job['completed'] == ['清单内容']
    assert remote_job['metadata']['legacy_scope']['include_company'] is True
    assert v1.path('.workspace/jobs/JOB-0042/job.json').read_text() == '{invalid mirror'
    assert report['quarantined'][0]['task_id'] == 'JOB-0042'
    assert load_json(v1.path('.workspace/feishu.json')) == {
        'schema_version': 2, 'base_token': 'fake', 'projects_table': 'tblProjects',
        'jobs_table': 'tblJobs', 'auto_push': False, 'legacy_mode': 'active',
    }
    with tarfile.open(v1.path(report['backup'])) as archive:
        assert f'{remote_dir}/记忆/已有.md' in archive.getnames()


def test_failure_before_final_config_restores_v1_and_retries(v1, monkeypatch):
    relative = project(v1, '项目/原项目')
    original_feishu = {**_active(v1), 'mode': 'staging'}
    put_json(v1.path('.workspace/feishu.json'), original_feishu)
    job(v1, 'JOB-0003', project_ids=['PRJ-0002'])
    original_config = v1.path('.workspace/config.json').read_bytes()
    timeline = write(v1, f'{relative}/记忆/TIMELINE.md', timeline_event('keep', 'established', '保留\n'))
    original_timeline = timeline.read_bytes()
    draft = write(v1, f'{relative}/工作/JOB-0003/工作稿/保留.txt', '此文件不可改变')
    put = migration_module.put_json

    def interrupted(path, value, **kwargs):
        if Path(path).name == 'config.json':
            put(path, value, **kwargs)
            raise OSError('simulated final config failure')
        put(path, value, **kwargs)

    monkeypatch.setattr(migration_module, 'put_json', interrupted)
    with pytest.raises(OSError, match='simulated final config failure'):
        v1.ensure_ready()
    assert v1.path('.workspace/config.json').read_bytes() == original_config
    assert load_json(v1.path('.workspace/feishu.json')) == original_feishu
    assert timeline.read_bytes() == original_timeline
    assert draft.read_text(encoding='utf-8') == '此文件不可改变'
    assert not v1.path(f'{relative}/记忆/TIMELINE-archive.md').exists()
    assert not v1.path(f'{relative}/记忆/migrated-decisions.md').exists()
    assert not v1.path(f'{relative}/成果').exists()
    assert not v1.db_path.exists()
    assert not v1.path('.workspace/migrations/v1-to-v2-report.json').exists()
    assert not list(v1.path('.workspace/migrations').glob('.v2-*'))
    assert list(v1.path('.workspace/migrations').glob('v1-backup-*.tar.gz'))
    monkeypatch.setattr(migration_module, 'put_json', put)
    assert v1.init()['migration']['tasks'] == 1


def test_feishu_migration_shares_exact_timeout_budget_across_tables(v1, monkeypatch):
    _active(v1)
    # At this clock reading, (240.1 + 20) - 240.1 rounds up to 20.00000000000003.
    clock = 240.1
    monkeypatch.setattr(migration_module, 'time', SimpleNamespace(monotonic=lambda: clock))
    timeouts = []

    def runner(argv, timeout):
        nonlocal clock
        timeouts.append(timeout)
        clock += 3
        return []

    Migration(v1).migrate_v1_to_v2(feishu_runner=runner, deadline_seconds=20)
    assert timeouts == [20, 17]


def test_feishu_timeout_and_incomplete_pages_keep_v1_ready_for_retry(v1):
    _active(v1)

    def check(runner, code):
        with pytest.raises(Error) as caught:
            Migration(v1).migrate_v1_to_v2(feishu_runner=runner)
        assert caught.value.code == code
        assert not v1.db_path.exists()
        assert load_json(v1.path('.workspace/config.json'))['schema_version'] == 1

    def timed_out(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    check(timed_out, 'REMOTE_TIMEOUT')
    check(lambda argv, timeout: {'records': [], 'has_more': True, 'next_offset': 0}, 'REMOTE_ERROR')
    check(lambda argv, timeout: {'records': [], 'truncated': True}, 'REMOTE_ERROR')


def test_active_feishu_pending_write_requires_reconciliation(v1):
    config = _active(v1)
    pending = '.workspace/remote-pending/jobs-JOB-0042.json'
    put_json(v1.path(pending), {'schema_version': 1, 'identity': 'JOB-0042', 'hash': 'pending'})

    def no_remote_call(argv, timeout):
        pytest.fail('A pending v1 write must be resolved before migration')

    with pytest.raises(Error, match='jobs-JOB-0042') as caught:
        Migration(v1).migrate_v1_to_v2(feishu_runner=no_remote_call)
    assert caught.value.code == 'REMOTE_UNCERTAIN'
    assert load_json(v1.path(pending))['hash'] == 'pending'
    assert load_json(v1.path('.workspace/feishu.json')) == config
    assert not v1.db_path.exists()


def _remote_only_rows(argv, timeout):
    project_row = {'project_id': 'PRJ-0042', 'name': '远端独有', 'path': '项目/分组/远端独有'}
    job_row = {'job_id': 'JOB-0042', 'title': '仅远端任务', 'scope': {'project_ids': ['PRJ-0042']}}
    table = argv[argv.index('--table-id') + 1]
    return [{'record_id': 'recOnly', '执行数据': project_row if table == 'tblProjects' else job_row}]


def test_retry_after_process_dies_after_feishu_rewrite(v1):
    _active(v1)
    write(v1, '项目/分组/远端独有/.project.json', '{invalid project mirror')
    script = '''
import os
from pathlib import Path
import sys
from aiws import migration
from aiws.core import Workspace

put_json = migration.put_json
def write_then_crash(path, data, **kwargs):
    put_json(path, data, **kwargs)
    if Path(path).name == 'feishu.json':
        os._exit(42)

migration.put_json = write_then_crash
'''
    script += inspect.getsource(_remote_only_rows)
    script += '\nMigration = migration.Migration\nMigration(Workspace(sys.argv[1])).migrate_v1_to_v2(_remote_only_rows)\n'
    process = subprocess.run([sys.executable, '-X', 'utf8', '-c', script, str(v1.root)], check=False)
    assert process.returncode == 42
    assert load_json(v1.path('.workspace/config.json'))['schema_version'] == 1
    assert load_json(v1.path('.workspace/feishu.json'))['legacy_mode'] == 'active'
    assert v1.db_path.is_file()

    remote_tables = []

    def run(argv, timeout):
        remote_tables.append(argv[argv.index('--table-id') + 1])
        return _remote_only_rows(argv, timeout)

    report = Migration(v1).migrate_v1_to_v2(run)
    assert remote_tables == ['tblProjects', 'tblJobs']
    assert report['tasks'] == 1
    assert report['quarantined'][0]['source'].endswith('/.project.json')
    assert Tasks(v1).get('JOB-0042')['title'] == '仅远端任务'
    assert not v1.path('.workspace/migrations/v1-to-v2-undo').exists()


def test_overlapping_project_roots_abort_and_grouping_folders_are_allowed(v1):
    root = project(v1, '项目/区域', name='有归属的父目录')
    child = project(v1, '项目/区域/相机', pid='PRJ-0003', name='相机')
    sibling = project(v1, '项目/区域/软件', pid='PRJ-0004', name='软件')
    with pytest.raises(Error, match='Overlapping legacy project paths'):
        v1.init()
    assert not v1.db_path.exists()
    v1.path(root + '/.project.json').unlink()
    assert v1.init()['migration']['projects'] == 2
    assert Projects(v1).get('PRJ-0003')['path'] == child
    assert Projects(v1).get('PRJ-0004')['path'] == sibling


def test_legacy_rollback_only_bootstrap_cannot_migrate_live_data(v1, tmp_path, monkeypatch):
    releases = tmp_path / '.aiws-releases'
    sha = 'a' * 40
    journal = releases / 'workspaces' / workspace_release_key(v1.root) / 'upgrade.json'
    put_json(journal, {'schema_version': 1, 'phase': 'activating', 'target': sha})
    monkeypatch.setattr(migration_module, '__file__', str(releases / sha / 'engine/aiws/migration.py'))
    with pytest.raises(Error, match='v1 bootstrap cannot verify v2 data') as caught:
        v1.ensure_ready()
    assert caught.value.code == 'UPGRADE_BOOTSTRAP_REQUIRED'
    assert load_json(v1.path('.workspace/config.json'))['schema_version'] == 1
    assert not v1.db_path.exists()


@pytest.mark.parametrize('journal_schema', [1, 2])
def test_delayed_candidate_cannot_migrate_after_launcher_recovers(v1, tmp_path, monkeypatch, journal_schema):
    releases = tmp_path / '.aiws-releases'
    sha = 'a' * 40
    journal = releases / 'workspaces' / workspace_release_key(v1.root) / 'upgrade.json'
    put_json(journal, {'schema_version': journal_schema, 'phase': 'recovered', 'target': sha})
    monkeypatch.setattr(migration_module, '__file__', str(releases / sha / 'engine/aiws/migration.py'))
    monkeypatch.setenv('AIWS_HOLD_V1_MIGRATION', str(v1.root))
    with pytest.raises(Error, match='ended this workspace activation') as caught:
        v1.init()
    assert caught.value.code == 'UPGRADE_INTERRUPTED'
    assert load_json(v1.path('.workspace/config.json'))['schema_version'] == 1
    assert not v1.db_path.exists()


def test_bad_history_is_quarantined_and_duplicate_sends_are_preserved(v1):
    project(v1, '项目/甲')
    job(v1, 'JOB-0004', project_ids=['PRJ-0002'])
    sent = '.workspace/sent/PRJ-0002/JOB-0004'
    for folder in ('.workspace/sessions', sent, '.workspace/scenarios'):
        write(v1, f'{folder}/bad.json', '{broken')
    put_json(v1.path('.workspace/sessions/good.json'), {'session_id': 'ok', 'jid': 'JOB-0004'})
    put_json(v1.path('.workspace/scenarios/good.json'), {'versions': [{'instructions': 'hello'}]})
    put_json(v1.path('.workspace/scenarios/invalid.json'), {'versions': []})
    put_json(v1.path(f'{sent}/misplaced.json'), {'name': 'a.txt', 'target_path': '../a.txt'})
    put_json(v1.path(f'{sent}/bad-name.json'), {'name': 'a/b.txt'})
    for name in ('a', 'b'):
        put_json(v1.path(f'{sent}/{name}.json'), {'name': f'{name}.txt', 'sent_id': 'same'})
    report = Migration(v1).migrate_v1_to_v2()
    assert report['sessions'] == report['templates'] == 1
    assert report['publications'] == 2
    assert len(report['quarantined']) == 6
    for item in report['quarantined']:
        assert item['reason'] in report['warnings']
        assert v1.path(item['path']).read_bytes() == v1.path(item['source']).read_bytes()
    assert any('duplicate sent_id' in warning for warning in report['warnings'])
    ids = {row['pub_id'] for row in Files(v1).list_publications('PRJ-0002')['items']}
    assert 'same' in ids and len(ids) == 2 and any(key.startswith('PUB-') for key in ids)


@pytest.mark.parametrize('explicit', [True, False])
def test_migration_keeps_original_handoff_window_and_imports_archive(v1, explicit):
    root = project(v1, '项目/交稿')
    tid = 'JOB-0004'
    original, updated = '2020-01-01T00:00:00+00:00', '2020-01-03T00:00:00+00:00'
    fields = {'handed_off_at': original} if explicit else {}
    job(v1, tid, project_ids=['PRJ-0002'], status='handed_off', updated_at=updated, **fields)
    write(v1, f'{root}/记忆/PROJECT_CARD_ARCHIVE.md', f'## 当前有效决策\n- [tentative] [{tid}] 报价\n')
    v1.ensure_ready()
    tasks = Tasks(v1)
    assert tasks.get(tid)['handed_off_at'] == (original if explicit else updated)
    result = tasks.update(tid, confirm_decisions=['报价'])
    assert result['confirmation'] == {'confirmed': ['报价'], 'tentative': []}
    assert tasks.list()['dormant_handed_off_count'] == 1
