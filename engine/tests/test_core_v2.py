import copy
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from aiws import files as files_module, maintenance as maintenance_module
from aiws.core import Error, Workspace, put_json, sha256_bytes
from aiws.files import Files
from aiws.maintenance import Maintenance
from aiws.projects import Projects
from aiws.retrieval import Retrieval
from aiws.service import Service
from aiws.tasks import Tasks


@pytest.fixture
def workspace(tmp_path):
    store = Workspace(tmp_path / 'workspace')
    store.init()
    return store


@pytest.fixture
def work(workspace):
    project = Projects(workspace).create('客户项目')
    result = Tasks(workspace).create(project['project_id'], '报价/设计\\审阅\n复核')
    return project, result['task'], result['directories']


def expect(code, function, *args, **kwargs):
    with pytest.raises(Error) as caught:
        function(*args, **kwargs)
    assert caught.value.code == code


def test_project_lookup_and_pagination(workspace):
    projects = Projects(workspace)
    p1 = projects.create(' Cafe\u0301 ', aliases=[' 报价 ', '报价', 'Re\u0301sumé'],
                         goal='预算确认', owner='李')
    p2 = projects.create('方案', aliases=['方案别名'], status='paused')
    expect('CONFLICT', projects.create, '别名冲突', aliases=['报价'])
    assert p1['name'] == 'Café'
    assert p1['aliases'] == ['报价', 'Résumé']
    assert p1['created_at'] == p1['updated_at']
    assert projects.get(p1['project_id']) == p1
    assert set(path.name for path in workspace.path(p1['path']).iterdir()) == {'资料', '工作', '成果', '记忆'}
    assert projects.resolve('PRJ-0001'.lower()) == [p1]
    assert projects.resolve(' RE\u0301SUMÉ ') == [p1]
    assert projects.resolve('报价') == [p1]
    expect('CONFLICT', projects.create, 'CAFÉ')
    expect('CONFLICT', projects.create, 'RE\u0301SUMÉ')
    expect('NOT_FOUND', projects.get, 'PRJ-9999')
    expect('INVALID_ARGUMENT', projects.create, 'Bad', aliases=['   '])
    expect('INVALID_ARGUMENT', projects.create, 'Bad', aliases=['ok', 1])
    expect('INVALID_ARGUMENT', projects.create, 'Bad', status='closed')
    assert projects.list(query='预算')['items'] == [p1]
    assert projects.list(query='方案', status='active')['total'] == 0
    assert projects.list(limit=1) == {'items': [p1], 'total': 2, 'has_more': True, 'next_offset': 1}
    assert projects.list(limit=1, offset=1)['items'] == [p2]
    expect('INVALID_ARGUMENT', projects.list, limit=True)
    expect('INVALID_ARGUMENT', projects.list, offset=-1)
    expect('INVALID_ARGUMENT', projects.list, status='closed')
    expect('CONFLICT', projects.update, p2['project_id'], name='CAFE\u0301')
    expect('INVALID_ARGUMENT', projects.update, p2['project_id'], owner=3)
    expect('INVALID_ARGUMENT', projects.update, p2['project_id'], aliases=('报价',))
    updated = projects.update(p2['project_id'], name='新方案', aliases=['客戶'],
                              goal='验收', status='completed', status_note='已通过', owner='王')
    assert updated['path'] == p2['path']
    assert updated['updated_at'] > p2['updated_at']
    assert updated['status_note'] == '已通过'
    assert projects.resolve('方案') == []
    assert projects.resolve('新方案') == [updated]


def test_project_directory_conflict_leaves_counter_unchanged(workspace):
    occupied = workspace.path('项目/PRJ-0001_已有')
    occupied.mkdir()
    projects = Projects(workspace)
    expect('CONFLICT', projects.create, '已有')
    assert occupied.is_dir()
    assert projects.create('新项目')['project_id'] == 'PRJ-0001'


def test_registration_snapshot_survives_rename_handoff_and_restore(workspace, tmp_path):
    pid = Projects(workspace).create('协作')['project_id']
    path = tmp_path / 'bot.json'
    bot = Service(workspace.root, actor_file=path)
    create = {'action': 'create', 'project_id': pid, 'title': '报价'}
    put_json(path, {'id': ' AbC ', 'name': ' 初名 '})
    first = bot.call('manage_task', create)['task']
    tid = first['task_id']
    put_json(path, {'id': 'AbC', 'name': '新名'})
    second = bot.call('manage_task', create)['task']
    assert (second['registered_by_id'], second['registered_by_name']) == ('orca:abc', '新名')
    context = bot.call('workspace_context', {'task_id': tid})
    assert context['current_actor'] == {'id': 'orca:abc', 'name': '新名'}
    assert context['task'] == first

    other = Service(workspace.root, actor_id='human:reviewer', actor_name='复核人')
    updated = other.call('manage_task', {'action': 'update', 'task_id': tid, 'agent': '复核',
                                         'handoff_note': '含税'})['task']
    assert updated['last_agent'] == '复核' and updated['status'] == 'handed_off'
    Files(workspace).write_file(pid, 'draft.md', b'draft', task_id=tid)
    other.call('publish_deliverable', {'action': 'publish', 'project_id': pid, 'task_id': tid,
                                       'source': 'draft.md', 'confirm_handoff': True})
    maintenance = Maintenance(workspace)
    restored = maintenance.restore(maintenance.backup()['path'], tmp_path / 'restored')
    for row in (first, updated, Tasks(Workspace(restored['workspace'])).get(tid)):
        assert (row['registered_by_id'], row['registered_by_name']) == ('orca:abc', '初名')


@pytest.mark.parametrize('contents', [None, b'{', b'[]', b'{"name":"bot"}', b'{"id":" "}', b'\xff'])
def test_invalid_actor_file_warns_and_creates_unbound(workspace, tmp_path, contents, caplog):
    path = tmp_path / 'bot.json'
    if contents is not None:
        path.write_bytes(contents)
    svc = Service(workspace.root, actor_file=path, actor_id='bot:other')
    pid = Projects(workspace).create('协作')['project_id']
    assert svc.call('workspace_context')['current_actor'] is None
    caplog.clear()
    task = svc.call('manage_task', {'action': 'create', 'project_id': pid, 'title': '照常建单'})['task']
    assert task['registered_by_id'] is task['registered_by_name'] is None
    assert '--actor-file' in caplog.text


def test_task_create_merge_and_filters(workspace, work):
    project, original, directories = work
    pid, tid = project['project_id'], original['task_id']
    task_store = Tasks(workspace)
    assert original['directory_name'] == 'JOB-0001_报价_设计_审阅_复核'
    assert directories['abs']['drafts_dir'] == str(workspace.root / directories['drafts_dir'])
    assert all(workspace.path(directories[key]).is_dir() for key in (
        'work_dir', 'drafts_dir', 'process_dir', 'deliverables_dir',
    ))
    other = task_store.create(pid, '复盘', goal='关键字', acceptance=['可运行'],
                              next_steps=['检查'], metadata={'domain': 'ops'}, agent='Codex', session_id='s')
    assert other['files'] == {'drafts': [], 'process': [], 'deliverables': []}
    assert task_store.session_task_id('s') == other['task']['task_id']
    assert task_store.session_task_id('missing') is None
    assert task_store.list(query='关键字')['items'] == [other['task']]
    expect('NOT_FOUND', task_store.create, 'PRJ-9999', '任务')
    expect('NOT_FOUND', task_store.get, 'JOB-9999')
    expect('INVALID_ARGUMENT', task_store.create, pid, '  ')
    expect('INVALID_ARGUMENT', task_store.create, pid, 'Bad', next_steps='not a list')
    expect('INVALID_ARGUMENT', task_store.create, pid, 'Bad', metadata=[])
    expect('INVALID_ARGUMENT', task_store.create, pid, 'Bad', status='undefined')
    expect('INVALID_ARGUMENT', task_store.list, status='undefined')
    expect('INVALID_ARGUMENT', task_store.list, limit=101)
    task_store.update(tid, completed=['第一项'], metadata={'orchestration': {'nodes': []}, 'key': 1})
    result = task_store.update(
        tid, title='新标题', goal='预算', status='completed', working_on='报价', resume_note='回读',
        primary_draft='报价.md', append_completed=['第一项', '第二项', '第二项'], next_steps=[],
        open_issues=['价格'], decisions=['采用 A'], acceptance=['清晰'], metadata={'key': None},
        agent='reviewer', session_id='s',
    )
    saved = result['task']
    assert saved['completed'] == ['第一项', '第二项']
    assert saved['metadata'] == {'orchestration': {'nodes': []}, 'key': None}
    assert saved['status'] == 'completed'
    assert saved['working_on'] == '报价' and saved['resume_note'] == '回读'
    assert saved['primary_draft'] == '报价.md'
    assert saved['open_issues'] == ['价格'] and saved['decisions'] == ['采用 A']
    assert saved['last_agent'] == 'reviewer'
    assert result['directories'] == directories
    assert task_store.session_task_id('s') == tid
    assert task_store.list(project_id=pid)['total'] == 1
    assert task_store.list(status='completed')['items'] == [saved]
    for value in ('all', '', None):
        assert task_store.list(status=value, limit=1)['next_offset'] == 1
    assert task_store.update(tid, completed=['替换'], append_completed=['替换', '保留'])['task']['completed'] == [
        '替换', '保留',
    ]
    expect('INVALID_ARGUMENT', task_store.update, tid, append_completed=[2])
    expect('INVALID_ARGUMENT', task_store.update, tid, working_on=False)


def test_context_resolution_order(workspace, work):
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    projects, tasks = Projects(workspace), Tasks(workspace)
    other = projects.create('另一项目', aliases=['另一'])
    expect('CONFLICT', projects.update, pid, aliases=['另一'])
    other_task = tasks.create(other['project_id'], '另一任务', session_id='s')['task']
    assert tasks.workspace_context(session_id='s')['task'] == other_task
    overview = tasks.workspace_context(project=pid, session_id='s')
    assert overview['status'] == 'project_overview'
    assert overview['tasks'] == [task]
    assert all(key in overview for key in ('workspace', 'memory_index', 'publications', 'templates'))
    assert tasks.workspace_context(project='共同')['reason'] == 'unknown_project'
    assert tasks.workspace_context(project='未知', limit=1)['reason'] == 'unknown_project'
    selected = tasks.workspace_context(query='报价')
    assert selected['workspace'] == str(workspace.root)
    assert selected['reason'] == 'select_project_or_task'
    assert selected['tasks'] == [task]
    assert tasks.workspace_context()['tasks'] == []
    expect('INVALID_SCOPE', tasks.workspace_context, project=other['name'], task_id=tid)
    (Path(dirs['abs']['drafts_dir']) / '回读.md').write_bytes(b'draft')
    opened = tasks.workspace_context(project=pid, query='报价', session_id='s')
    assert opened['status'] == 'opened'
    assert opened['workspace'] == str(workspace.root)
    assert tasks.session_task_id('s') == tid
    assert opened['changed_since_checkpoint'] == [{'path': dirs['drafts_dir'] + '/回读.md', 'change': 'added'}]
    assert opened['files']['drafts'][0]['name'] == '回读.md'
    assert tasks.workspace_context(project=other['name'], session_id='s')['status'] == 'project_overview'
    assert tasks.workspace_context(project=pid, task_id=tid)['task'] == task
    tasks.create(pid, '报价审核')
    assert tasks.workspace_context(project=pid, query='报价')['status'] == 'project_overview'
    assert tasks.workspace_context(project=pid, query='无匹配', session_id='s')['task'] == task


def test_disk_snapshots_are_cached_and_task_scoped(workspace, work, monkeypatch):
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    files = Files(workspace)
    existing = workspace.path(dirs['drafts_dir']) / '改.md'
    original = workspace.path(dirs['sources_dir']) / '原.txt'
    existing.write_bytes(b'x')
    original.write_bytes(b'old')
    files.save_task_baseline(tid, pid)
    calls = []
    actual_digest = files_module.digest

    def tracked(path):
        calls.append(path.name)
        return actual_digest(path)

    monkeypatch.setattr(files_module, 'digest', tracked)
    assert files.refresh_project_snapshots(pid) == {'project_id': pid, 'files': 2, 'updated': 0}
    assert calls == []
    existing.write_bytes(b'changed')
    original.unlink()
    process = workspace.path(dirs['process_dir'])
    (process / '新增.txt').write_bytes(b'new')
    (process / '~$draft').write_bytes(b'ignored')
    (process / '.cache').mkdir()
    (process / '.cache/data').write_bytes(b'ignored')
    (workspace.path(dirs['deliverables_dir']) / '历史版本').mkdir()
    (workspace.path(dirs['deliverables_dir']) / '历史版本/old').write_bytes(b'history')
    elsewhere = Tasks(workspace).create(pid, '另一个任务')['directories']
    (workspace.path(elsewhere['drafts_dir']) / 'elsewhere').write_bytes(b'unrelated')
    changes = files.diff_task_baseline(tid, pid)
    assert {item['path']: item['change'] for item in changes} == {
        dirs['sources_dir'] + '/原.txt': 'deleted',
        dirs['drafts_dir'] + '/改.md': 'modified',
        dirs['process_dir'] + '/新增.txt': 'added',
        dirs['deliverables_dir'] + '/历史版本/old': 'added',
    }
    assert [item['path'] for item in changes] == sorted(item['path'] for item in changes)
    assert set(calls) == {'改.md', '新增.txt', 'old', 'elsewhere'}
    output = files.list_task_files(project, task)
    assert output['deliverables'] == []
    assert len(output['process']) == 1
    entry = output['process'][0]
    assert entry == {'path': dirs['process_dir'] + '/新增.txt', 'abs_path': str(process / '新增.txt'),
                     'name': '新增.txt', 'size': 3, 'mtime_ns': (process / '新增.txt').stat().st_mtime_ns}
    Tasks(workspace).update(tid, resume_note='saved')
    assert files.diff_task_baseline(tid, pid) == []


def test_snapshots_baselines_and_index_skip_dependency_and_build_dirs(workspace, work):
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    ignored = (
        'node_modules', '.git', '.venv', 'venv', '__pycache__', 'dist', 'build', '.next',
        '.nuxt', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.tox', '.turbo', '.cache', 'target',
    )
    expected = set()
    for key in ('sources_dir', 'drafts_dir', 'deliverables_dir'):
        root = workspace.path(dirs[key]) / '客户资料'
        for name in ignored:
            nested = root / name / 'nested'
            nested.mkdir(parents=True)
            (nested / 'ignored.md').write_bytes(b'ignored')
        for name in ('说明.md', '模板/报价.md', 'build-notes/方案.md', 'node_modules备份/清单.txt'):
            path = root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'tracked')
            expected.add(path.relative_to(workspace.root).as_posix())

    Files(workspace).save_task_baseline(tid, pid)
    Retrieval(workspace).update_index(pid, include_drafts=True)
    with workspace.db().connect() as conn:
        for table in ('file_snapshots', 'task_file_baselines', 'doc_files'):
            assert {row[0] for row in conn.execute(f'SELECT rel_path FROM {table}')} == expected, table


@pytest.mark.parametrize('windows', [False, True])
def test_ignore_rules_match_only_exact_directory_names(workspace, work, monkeypatch, windows):
    monkeypatch.setattr(files_module, 'WINDOWS', windows)
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    source = dirs['sources_dir']
    docs = {f'{source}/文档/Build/报价.md', f'{source}/文档/Node_Modules/清单.txt', f'{source}/文档/DIST/资料.md'}
    paths = docs | {f'{source}/{name}' for name in ('build', 'dist', 'target')}
    for path in paths:
        file = workspace.path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b'tracked')
    files = Files(workspace)
    files.save_task_baseline(tid, pid)
    Retrieval(workspace).update_index(pid)
    tracked = paths - docs if windows else paths
    with workspace.db().connect() as conn:
        assert {row[0] for row in conn.execute('SELECT rel_path FROM file_snapshots')} == tracked
        assert {row[0] for row in conn.execute('SELECT rel_path FROM doc_files')} == (docs & tracked)
    for path in paths:
        workspace.path(path).unlink()
    assert files.diff_task_baseline(tid, pid) == [{'path': path, 'change': 'deleted'} for path in sorted(tracked)]


@pytest.mark.parametrize('dependency_name', ['node_modules', 'Node_Modules'])
def test_refresh_prunes_old_dependencies_without_reporting_deletions(workspace, work, monkeypatch, dependency_name):
    monkeypatch.setattr(files_module, 'WINDOWS', dependency_name == 'Node_Modules')
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    dependency = workspace.path(dirs['sources_dir']) / f'代码/{dependency_name}/pkg/a.md'
    dependency.parent.mkdir(parents=True)
    dependency.write_bytes(b'olddependency')
    files, retrieval = Files(workspace), Retrieval(workspace)
    # Populate all tables with the pre-exclusion scanner.
    with monkeypatch.context() as legacy:
        legacy.setattr(files_module, 'IGNORED_DIR_NAMES', frozenset())
        files.save_task_baseline(tid, pid)
        assert retrieval.update_index(pid)['indexed_files'] == 1
    tables = ('file_snapshots', 'task_file_baselines', 'doc_files', 'doc_chunks', 'doc_fts')
    with workspace.db().connect() as conn:
        for table in tables:
            assert conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 1, table

    assert files.diff_task_baseline(tid, pid) == []
    assert retrieval.update_index(pid)['removed_files'] == 1
    files.save_task_baseline(tid, pid)
    with workspace.db().connect() as conn:
        for table in tables:
            assert not conn.execute(f'SELECT 1 FROM {table}').fetchone(), table
    assert dependency.read_bytes() == b'olddependency'


def test_update_and_resume_use_the_refresh_snapshot_once(workspace, work, monkeypatch):
    project, task, dirs = work
    tasks = Tasks(workspace)
    drafts = Path(dirs['abs']['drafts_dir'])
    (drafts / 'nested').mkdir()
    (drafts / 'nested/z.txt').write_bytes(b'one')
    (drafts / 'a.txt').write_bytes(b'two')
    (drafts / '.hidden').write_bytes(b'skip')
    (drafts / 'nested/历史版本').mkdir()
    (drafts / 'nested/历史版本/archive').write_bytes(b'old')
    expected = Files(workspace).list_task_files(project, task)
    assert [item['name'] for item in expected['drafts']] == ['a.txt', 'z.txt']
    walks = []
    original = Files._walk_files

    def tracked(self, relative, **kwargs):
        walks.append(relative)
        return original(self, relative, **kwargs)

    monkeypatch.setattr(Files, '_walk_files', tracked)
    assert tasks.update(task['task_id'])['files'] == expected
    opened = tasks.workspace_context(task_id=task['task_id'])
    assert opened['files'] == expected and opened['changed_since_checkpoint'] == []
    assert walks == [dirs[key] for key in ('sources_dir', 'work_dir', 'deliverables_dir')] + [
        project['path'] + '/' + area for area in ('资料', '工作', '成果')]


def test_publish_archives_and_records_sent(workspace, work):
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    files = Files(workspace)
    source = files.write_file(pid, '报价.md', b'first', task_id=tid)
    first = files.publish(pid, tid, '报价.md', note='初版')
    assert re.fullmatch(r'PUB-[a-f0-9]{12}', first['pub_id'])
    assert first['file_hash'] == source['sha256']
    assert first['note'] == '初版' and first['sent_at'] is None
    assert files.diff_task_baseline(tid, pid) == []
    process = workspace.path(dirs['process_dir']) / '修订.md'
    process.write_bytes(b'second')
    second = files.publish(pid, tid, process.relative_to(workspace.path(project['path'])).as_posix(),
                           name='报价.md', sent_to='试点客户')
    assert second['sent_at'] and second['sent_to'] == '试点客户'
    assert workspace.path(second['target_path']).read_bytes() == b'second'
    assert second['archived_path'] is None
    with workspace.db().connect() as conn:
        first = workspace.db().row_to_publication(conn.execute(
            'SELECT * FROM publications WHERE pub_id = ?', (first['pub_id'],)).fetchone())
    assert first['archived_path'].endswith(f"/历史版本/报价_{first['file_hash'][:12]}.md")
    assert workspace.path(first['archived_path']).read_bytes() == b'first'
    replay = files.publish(pid, tid, process.relative_to(workspace.root).as_posix(), name='报价.md')
    assert replay['archived_path'] is None
    sent = files.record_sent(pid, name='报价.md', task_id=tid, sent_to='交付群')
    assert sent['pub_id'] == replay['pub_id']
    assert files.record_sent(pid, pub_id=first['pub_id'], sent_to='客户 A')['sent_to'] == '客户 A'
    expect('NOT_FOUND', files.record_sent, pid, name='不存在')
    expect('NOT_FOUND', files.publish, pid, tid, 'missing.md')
    for filename in ('.', '..', '.secret', 'folder/file', 'folder\\file', 'con.txt', 'file.', 'a:x'):
        expect('INVALID_ARGUMENT', files.publish, pid, tid, '报价.md', name=filename)
    expect('INVALID_SCOPE', files.publish, pid, tid, '资料/原件.md')
    other = Projects(workspace).create('别的项目')
    expect('INVALID_SCOPE', files.publish, other['project_id'], tid, '报价.md')
    page = files.list_publications(pid, task_id=tid, limit=2)
    assert page['total'] == 3 and page['next_offset'] == 2
    assert all(item['live_exists'] for item in page['items'])
    workspace.path(second['target_path']).unlink()
    assert not files.list_publications(pid)['items'][0]['live_exists']


def test_sandbox_write_move_archive_and_delete(workspace, work):
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    files = Files(workspace)
    expect('CONFLICT', files.write_file, pid, 'draft.md', b'bad', task_id=tid, expected_hash='')
    draft = files.write_file(pid, 'draft.md', b'version 1', task_id=tid)
    assert draft['path'] == dirs['drafts_dir'] + '/draft.md'
    expect('CONFLICT', files.write_file, pid, 'draft.md', b'bad', task_id=tid, expected_hash='')
    expect('CONFLICT', files.write_file, pid, 'draft.md', b'bad', task_id=tid, expected_hash='stale')
    expect('CONFLICT', files.write_file, pid, 'missing.md', b'stale recreate',
           task_id=tid, expected_hash='unused')
    files.write_file(pid, 'missing.md', b'new file', task_id=tid)
    updated = files.write_file(pid, draft['path'], b'version 2', expected_hash=draft['sha256'])
    assert updated['sha256'] == sha256_bytes(b'version 2')
    assert workspace.path(updated['archived_path']).read_bytes() == b'version 1'
    assert '/.history/' in updated['archived_path']
    assert re.search(r'_[0-9]{8}T[0-9]{6}Z_[a-f0-9]{10}\.md$', updated['archived_path'])
    files.write_file(pid, '资料/原.txt', b'original')
    assert [item['name'] for item in files.list_dir(pid, '资料')['items']] == ['原.txt']
    assert {item['name'] for item in files.list_dir(pid)['items']} == {'资料', '工作', '成果', '记忆', '.history'}
    expect('CONFLICT', files.move_file, pid, draft['path'], '资料/原.txt')
    moved = files.move_file(pid, 'draft.md', '资料/moved.md', task_id=tid)
    assert moved['from'] == draft['path']
    assert workspace.path(moved['to']).read_bytes() == b'version 2'
    gone = files.delete_file(pid, moved['to'])
    assert gone['deleted_path'] == moved['to']
    assert not workspace.path(gone['deleted_path']).exists()
    assert workspace.path(gone['archived_path']).read_bytes() == b'version 2'
    expect('OUT_OF_ROOT', files.write_file, pid, '../escape', b'bad')
    expect('OUT_OF_ROOT', files.write_file, pid, 'C:\\escape.txt', b'bad')
    expect('OUT_OF_ROOT', files.write_file, pid, '项目/别处/资料/forbidden', b'bad')
    for relative in ('成果/已交付', '记忆/条目', '.history/file', '.workspace/file'):
        expect('INVALID_SCOPE', files.write_file, pid, relative, b'bad')
        expect('INVALID_SCOPE', files.move_file, pid, '资料/原.txt', relative)
        expect('INVALID_SCOPE', files.delete_file, pid, relative)


@pytest.mark.skipif(os.name != 'nt', reason='junctions are specific to Windows')
def test_scan_excludes_windows_junctions(workspace, work, tmp_path):
    _, _, dirs = work
    other = tmp_path / 'outside'
    other.mkdir()
    (other / 'external.txt').write_bytes(b'outside')
    junction = Path(dirs['abs']['drafts_dir']) / 'junction'
    subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(junction), str(other)], check=True)
    assert list(Files(workspace)._walk_files(dirs['drafts_dir'])) == []


def test_sandbox_and_backup_reject_aliases(workspace, work, tmp_path):
    project, _, _ = work
    outside = tmp_path / 'outside'
    outside.mkdir()
    link = workspace.path(project['path'] + '/资料') / 'linked'
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Directory symlinks are unavailable')
    (outside / 'ignored').write_bytes(b'skip')
    assert list(Files(workspace)._walk_files(project['path'] + '/资料')) == []
    (outside / 'ignored').unlink()
    expect('OUT_OF_ROOT', Files(workspace).write_file, project['project_id'], '资料/linked/a.txt', b'invalid')
    expect('OUT_OF_ROOT', Maintenance(workspace).backup)
    assert list(outside.iterdir()) == []


def test_doctor_full_and_fast(workspace, work):
    project, task, dirs = work
    maintenance = Maintenance(workspace)
    workspace.path(dirs['sources_dir'] + '/readme').write_bytes(b'readme')
    assert maintenance.doctor(fast=True) == {
        'healthy': True, 'schema_version': 2, 'sqlite': 'ok', 'projects': 1,
        'tasks': 1, 'missing_paths': [], 'mode': 'fast',
    }
    with workspace.db().connect() as conn:
        assert not conn.execute('SELECT 1 FROM file_snapshots').fetchone()
    assert maintenance.doctor()['healthy']
    with workspace.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM file_snapshots').fetchone()[0] == 1
    workspace.path(dirs['process_dir']).rmdir()
    assert maintenance.doctor()['missing_paths'] == [dirs['process_dir']]
    Tasks(workspace).update(task['task_id'], status='cancelled')
    assert maintenance.doctor()['healthy']
    with workspace.db().connect(write=True) as conn:
        conn.execute('PRAGMA user_version = 1')
    assert not maintenance.doctor()['healthy']
    with workspace.db().connect(write=True) as conn:
        conn.execute('PRAGMA user_version = 2')
    put_json(workspace.path('.workspace/config.json'), {'schema_version': 1})
    assert not maintenance.doctor()['healthy']
    assert Projects(workspace).get(project['project_id']) == project


def test_checkpoint_failure_rolls_back_task_and_publication(workspace, work, monkeypatch):
    project, task, dirs = work
    pid, tid = project['project_id'], task['task_id']
    files, tasks = Files(workspace), Tasks(workspace)
    files.write_file(pid, 'draft.md', b'old', task_id=tid)
    published = files.publish(pid, tid, 'draft.md')
    files.write_file(pid, 'draft.md', b'new', task_id=tid)
    checkpoint = Files._checkpoint

    def failed(*args):
        raise OSError('checkpoint failed')

    monkeypatch.setattr(Files, '_checkpoint', failed)
    with pytest.raises(OSError):
        tasks.create(pid, '未保存', session_id='rolled back')
    with pytest.raises(OSError):
        tasks.update(tid, goal='failed')
    with pytest.raises(OSError):
        files.publish(pid, tid, 'draft.md')
    assert tasks.session_task_id('rolled back') is None
    assert tasks.get(tid) == task
    assert workspace.path(published['target_path']).read_bytes() == b'old'
    assert list(workspace.path(dirs['deliverables_dir'] + '/历史版本').iterdir()) == []
    assert files.list_publications(pid)['total'] == 1
    assert files.list_publications(pid, offset=10 ** 100)['items'] == []
    monkeypatch.setattr(Files, '_checkpoint', checkpoint)
    assert tasks.create(pid, '未保存')['task']['task_id'] == 'JOB-0002'


def test_full_and_metadata_backup_restore(workspace, work, tmp_path):
    project, task, dirs = work
    workspace.path(dirs['drafts_dir'] + '/work.md').write_bytes(b'draft')
    workspace.path(dirs['memory_dir'] + '/note.md').write_bytes(b'memory')
    workspace.path('模板/template.md').write_bytes(b'template')
    workspace.path('记忆/global.md').write_bytes(b'global')
    for folder in ('模板', '记忆', dirs['memory_dir']):
        history = workspace.path(folder + '/.history')
        history.mkdir()
        (history / 'old.md').write_bytes(b'previous')
    retained = ('feishu.json', 'sessions/a.json', 'history/files/original.tar.gz',
                'migrations/v1-to-v2-report.json', 'migrations/quarantined/job.json')
    full_only = ('migrations/v1-backup-old.tar.gz', 'migrations/archive/older.tar.gz',
                 'next-office/cache/data', 'index/sources.sqlite', 'gate.lock')
    for name in (*retained, *full_only):
        path = workspace.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{}')
    excluded = workspace.path('.venv')
    excluded.mkdir()
    (excluded / 'skip').write_bytes(b'skipped')
    maintenance = Maintenance(workspace)
    for meta in (False, True):
        backup = maintenance.backup(metadata_only=meta)
        with tarfile.open(backup['path']) as archive:
            names = archive.getnames()
            manifest = json.load(archive.extractfile('BACKUP_MANIFEST.json'))
        assert manifest['metadata_only'] is meta
        for name in ('aiws.sqlite', 'config.json', *retained):
            assert '.workspace/' + name in manifest['files']
        for name in full_only:
            assert ('.workspace/' + name in names) is not meta
        assert ('.workspace/next-office' in names) is not meta
        assert not any(name.startswith(('.venv', '.workspace/locks', '.workspace/backups')) for name in names)
        assert dirs['memory_dir'] + '/note.md' in names
        assert '模板/template.md' in names and '记忆/global.md' in names
        for folder in ('模板', '记忆', dirs['memory_dir']):
            assert (folder + '/.history/old.md' in names) is not meta
        assert (dirs['drafts_dir'] + '/work.md' in names) is not meta
        reloaded = maintenance.restore(backup['path'], tmp_path / ('restored-meta' if meta else 'restored'))
        restored = Workspace(reloaded['workspace'])
        assert reloaded['health']['healthy']
        for name in retained:
            assert (restored.state / name).read_bytes() == b'{}'
        for name in full_only:
            assert (restored.state / name).exists() is not meta
        assert Projects(restored).get(project['project_id'])['path'] == project['path']
        assert Tasks(restored).get(task['task_id']) == task
        assert restored.path(dirs['memory_dir'] + '/note.md').read_bytes() == b'memory'
        assert restored.path('记忆/global.md').read_bytes() == b'global'
        assert restored.path(dirs['drafts_dir'] + '/work.md').is_file() is not meta
        expect('CONFLICT', maintenance.restore, backup['path'], reloaded['workspace'])


def test_large_sqlite_restore_limits(workspace, work, tmp_path):
    maintenance = Maintenance(workspace)
    backup = maintenance.backup(metadata_only=True)
    destination = tmp_path / 'restored'
    # Simulate large headers while streaming the real small snapshot and verifying its hash.
    with tarfile.open(backup['path']) as source, patch('tarfile.open') as opener:
        members = [copy.copy(member) for member in source.getmembers()]
        db = next(member for member in members if member.name == '.workspace/aiws.sqlite')
        archive = opener.return_value.__enter__.return_value
        archive.__iter__.return_value = members
        archive.extractfile.side_effect = lambda member: source.extractfile(member.name)

        db.size = 4 * 1024**3 + 1
        with pytest.raises(Error, match='per-file limit') as caught:
            maintenance.restore(backup['path'], destination)
        assert caught.value.code == 'INVALID_DATA'
        assert not destination.exists()

        db.size = 4 * 1024**3
        result = maintenance.restore(backup['path'], destination)
        assert result['health']['healthy'] and result['health']['sqlite'] == 'ok'
        assert Tasks(Workspace(destination)).get(work[1]['task_id']) == work[1]


def test_restore_bounds_in_memory_manifest(workspace, tmp_path, monkeypatch):
    backup = Maintenance(workspace).backup(metadata_only=True)
    monkeypatch.setattr(maintenance_module, 'MAX_MANIFEST_BYTES', 1)
    expect('INVALID_DATA', Maintenance(workspace).restore, backup['path'], tmp_path / 'restored')


def test_restore_rejects_oversized_config_before_extraction(workspace, tmp_path):
    config = tarfile.TarInfo('.workspace/config.json')
    config.size = 200 * 1024**2 + 1
    destination = tmp_path / 'restored'
    with patch('tarfile.open') as opener:
        archive = opener.return_value.__enter__.return_value
        archive.__iter__.return_value = [config]
        archive.extractfile.side_effect = AssertionError('Oversized config must not be read')
        with pytest.raises(Error, match='config size limit') as caught:
            Maintenance(workspace).restore(tmp_path / 'oversize.tar.gz', destination)
    assert caught.value.code == 'INVALID_DATA'
    assert not destination.exists()


def _archive(path, entries, *, manifest=None):
    with tarfile.open(path, 'w:gz') as archive:
        hashes = {}
        for name, value in entries:
            info = tarfile.TarInfo(name)
            if value is None:
                info.type, info.linkname = tarfile.SYMTYPE, '/tmp'
                archive.addfile(info)
            else:
                info.size = len(value)
                archive.addfile(info, io.BytesIO(value))
                hashes[name] = hashlib.sha256(value).hexdigest()
        value = json.dumps({'schema_version': 2, 'files': hashes if manifest is None else manifest}).encode()
        info = tarfile.TarInfo('BACKUP_MANIFEST.json')
        info.size = len(value)
        archive.addfile(info, io.BytesIO(value))


@pytest.mark.parametrize(('entries', 'code'), [
    ([('../escape', b'x')], 'OUT_OF_ROOT'),
    ([('/outside', b'x')], 'OUT_OF_ROOT'),
    ([('C:\\outside', b'x')], 'OUT_OF_ROOT'),
    ([('link', None)], 'OUT_OF_ROOT'),
    ([('A/item', b'x'), ('a/other', b'y')], 'INVALID_DATA'),
    ([('a', b'x'), ('a', b'x')], 'INVALID_DATA'),
    ([('a', b'x'), ('a/b', b'y')], 'INVALID_DATA'),
])
def test_restore_rejects_unsafe_members(workspace, tmp_path, entries, code):
    source, destination = tmp_path / 'bad.tar.gz', tmp_path / 'restored'
    _archive(source, entries)
    expect(code, Maintenance(workspace).restore, source, destination)
    assert not destination.exists()
    assert not (tmp_path / 'escape').exists()


@pytest.mark.parametrize(('limit', 'size'), [('MAX_MEMBERS', 1), ('MAX_FILE_BYTES', 1), ('MAX_TOTAL_BYTES', 3)])
def test_restore_enforces_limits(workspace, tmp_path, monkeypatch, limit, size):
    source, destination = tmp_path / 'oversize.tar.gz', tmp_path / 'restored'
    _archive(source, [('file', b'123'), ('other', b'456')])
    monkeypatch.setattr(maintenance_module, limit, size)
    expect('INVALID_DATA', Maintenance(workspace).restore, source, destination)
    assert not destination.exists()


def test_restore_checks_manifest_and_doctor(workspace, tmp_path):
    source, destination = tmp_path / 'bad.tar.gz', tmp_path / 'restored'
    maintenance = Maintenance(workspace)
    _archive(source, [('file', b'123')], manifest={'file': 'wrong'})
    expect('INVALID_DATA', maintenance.restore, source, destination)
    _archive(source, [('file', b'123')])
    expect('INVALID_DATA', maintenance.restore, source, destination)
    assert not destination.exists()
