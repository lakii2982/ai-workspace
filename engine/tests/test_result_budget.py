import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from aiws.context import Context
from aiws.core import Error, Workspace, digest
from aiws.jobs import Jobs
from aiws.service import Service
from aiws.timeline import Timeline


BUDGET_ENV = 'AIWS_RESULT_BUDGET'


def response_bytes(result):
    return json.dumps({'ok': True, 'result': result}, ensure_ascii=False).encode('utf-8')


def create_task(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.init()
    project = workspace.project_create('报价交付')
    scope = dict(project_ids=[project['project_id']], topic_ids=[],
                 include_company=False, include_professional=False)
    job = Jobs(workspace).create('实施核对', '汇总交付条件', scope)
    return workspace, project, job


def append_constraint(workspace, project, number, reason):
    timeline_path = workspace.path(project['path'] + '/记忆/TIMELINE.md')
    return Timeline(workspace).append(
        project['project_id'], f'constraint-{number}', '2026-12-01', '2026-12-01',
        'fact', f'约束{number}：' + '约束说明' * 40, '生效', '范围说明' * 20,
        '用户', '继续核对', ['会议记录'], digest(timeline_path),
        memory=dict(category='constraint', state='established', reason=reason, supersedes=[]),
    )


@pytest.fixture(scope='module')
def large_workspace(tmp_path_factory):
    workspace, project, job = create_task(tmp_path_factory.mktemp('result-budget'))
    for number in range(150):
        append_constraint(workspace, project, number, '原因说明' * 60)
    service = Service(workspace.root)
    completed = []
    jid = job['job_id']
    for checkpoint in range(20):
        completed.extend(f'步骤{checkpoint} 完成项 {item}：' + '详细说明' * 40 for item in range(6))
        job = service.call('checkpoint_job', {
            'jid': jid, 'revision': job['revision'],
            'patch': dict(completed=completed, next_steps=[f'待办{i}' for i in range(20)],
                          open_issues=[f'问题{i}' for i in range(10)]),
        })
    return workspace, project, job


@pytest.mark.parametrize(('configured', 'limit'),
                         [(None, 64 * 1024), ('invalid', 64 * 1024), ('9999999', 256 * 1024)],
                         ids=['default-budget', 'invalid-budget', 'clamped-maximum'])
def test_six_reads_fit_budget_on_large_workspace(large_workspace, monkeypatch, configured, limit):
    if configured is None:
        monkeypatch.delenv(BUDGET_ENV, raising=False)
    else:
        monkeypatch.setenv(BUDGET_ENV, configured)
    workspace, project, job = large_workspace
    service = Service(workspace.root)
    jid, pid = job['job_id'], project['project_id']
    calls = (
        ('resume_job', dict(jid=jid)),
        ('resume_job', dict(jid=jid, detail='full')),
        ('prepare_work_context', dict(jid=jid, project_id=pid)),
        ('prepare_work_context', dict(jid=jid, project_id=pid, detail='full')),
        ('get_project_overview', dict(project_id=pid, detail='full')),
        ('list_project_memory', dict(project_id=pid, limit=20)),
    )
    sizes = {(operation, args.get('detail', 'brief')): len(response_bytes(service.call(operation, args)))
             for operation, args in calls}
    assert all(size <= limit for size in sizes.values()), sizes


def reconstruct_section(items):
    values, children = {}, {}
    for item in items:
        path = tuple(item['path'])
        if 'value' in item:
            assert path not in values
            values[path] = item['value']
        else:
            previous = values.get(path, '')
            assert item['offset'] == len(previous)
            values[path] = previous + item['text']
        for depth, element in enumerate(path):
            children.setdefault(path[:depth], set()).add(element)

    def read(path):
        if path in values:
            assert path not in children
            return values[path]
        keys = children[path]
        if all(type(key) is int for key in keys):
            assert keys == set(range(len(keys)))
            return [read((*path, index)) for index in range(len(keys))]
        return {key: read((*path, key)) for key in keys}

    return read(())


def collect_pages(first, read_next, budget):
    page = first
    identity = 'section' if 'section' in first else 'read_operation'
    items, cursors = [], set()
    while True:
        assert page[identity] == first[identity]
        assert page['items']
        assert len(response_bytes(page)) <= budget
        items.extend(page['items'])
        cursor = page['next_cursor']
        if cursor is None:
            return items
        assert cursor not in cursors
        cursors.add(cursor)
        page = read_next(cursor)


def test_resume_memory_pages_reconstruct_the_full_section(large_workspace, monkeypatch):
    monkeypatch.delenv(BUDGET_ENV, raising=False)
    workspace, _, job = large_workspace
    expected = Context(workspace).prepare_record(Jobs(workspace).get(job['job_id']), detail='full')['memory']
    assert len(expected['items']) == 150
    assert len(response_bytes(expected)) > 256 * 1024
    args = dict(jid=job['job_id'], detail='full', section='memory')
    service = Service(workspace.root)

    async def first_mcp_page():
        env = {**os.environ, 'AIWS_WORKSPACE': str(workspace.root)}
        env.pop('AIWS_LAUNCHER', None)
        params = StdioServerParameters(command=sys.executable, args=['-m', 'aiws.mcp_server_entry'], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                resume = next(tool for tool in tools.tools if tool.name == 'resume_job')
                assert {'section', 'cursor'} <= set(resume.inputSchema['properties'])
                raw = await session.call_tool('resume_job', args)
                assert not raw.isError, raw
                payload = raw.structuredContent or json.loads(raw.content[0].text)
                assert payload['ok'], payload
                return payload['result']

    page = asyncio.run(first_mcp_page())
    assert page['section'] == 'memory'
    assert page['next_cursor']
    items = collect_pages(page, lambda cursor: service.call('resume_job', {**args, 'cursor': cursor}),
                          64 * 1024)
    assert reconstruct_section(items) == expected


def test_oversize_memory_text_round_trips_across_pages(tmp_path, monkeypatch):
    monkeypatch.setenv(BUDGET_ENV, '8192')
    workspace, project, job = create_task(tmp_path)
    reason = '现场约束 "A/B" 为\\字符🙂\n' * 1100
    append_constraint(workspace, project, 0, reason)
    expected = Context(workspace).prepare_record(Jobs(workspace).get(job['job_id']), detail='full')['memory']
    assert expected['items'][0]['memory']['reason'] == reason
    service = Service(workspace.root)
    args = dict(jid=job['job_id'], detail='full', section='memory')
    page = service.call('resume_job', args)

    items = collect_pages(page, lambda cursor: service.call('resume_job', {**args, 'cursor': cursor}), 8192)
    assert sum('text' in item for item in items) > 1
    assert reconstruct_section(items) == expected


def test_pressure_preserves_long_artifact_path_and_publication_identity(tmp_path, monkeypatch):
    monkeypatch.setenv(BUDGET_ENV, '8192')
    workspace, project, job = create_task(tmp_path)
    service = Service(workspace.root)
    jid, pid = job['job_id'], project['project_id']
    work = service.call('job_directories', {'jid': jid})[0]['work']
    components = ['technical-requirements-' * 3 + str(index) for index in range(8)]
    path = '/'.join([work, '工作稿', *components, '实施核对.md'])
    draft = service.call('save_artifact', dict(jid=jid, relative=path, content='核对条件'))
    relative = path.removeprefix(project['path'] + '/')
    assert len(relative) > 500
    approval_draft = service.call('write_work_file', dict(jid=jid, project_id=pid,
                                                         name='报价.md', content='报价待审核'))
    long_text = '等待确认的交付范围和现场条件' * 1000
    job = service.call('checkpoint_job', {
        'jid': jid, 'revision': approval_draft['job_revision'],
        'patch': dict(status='in_progress', goal=long_text, next_steps=[long_text],
                      context=dict(working_files=[dict(path=path, role='主稿')], resume_note=long_text)),
    })
    decision = service.call('request_publication', dict(jid=jid, project_id=pid,
                            name='报价.md', target_name='定稿.md', reason=long_text))

    result = service.call('resume_job', dict(jid=jid))
    assert len(response_bytes(result)) <= 8192
    assert result['truncation']
    assert {key: result[key] for key in ('job_id', 'status', 'revision')} == {
        key: job[key] for key in ('job_id', 'status', 'revision')}
    primary = result.get('work_context', result)['primary_draft']
    assert primary['path'] == relative
    pending = result['publication_decisions'][pid]['items'][0]
    assert pending['decision_id'] == decision['decision_id']
    assert pending['source_hash'] == approval_draft['hash'] == decision['source_hash']
    args = dict(jid=jid, section='artifacts')
    artifacts = collect_pages(service.call('resume_job', args),
                              lambda cursor: service.call('resume_job', {**args, 'cursor': cursor}), 8192)
    assert any(item['path'] == draft['path'] == path and item['hash'] == draft['hash']
               for item in reconstruct_section(artifacts))


@pytest.mark.parametrize('configured', ['8192', '1'], ids=['minimum-budget', 'clamped-minimum'])
def test_minimum_budget_explains_omissions_and_provides_expansion(large_workspace, monkeypatch, configured):
    monkeypatch.setenv(BUDGET_ENV, configured)
    workspace, project, _ = large_workspace
    service = Service(workspace.root)
    result = service.call('get_project_overview', dict(project_id=project['project_id'], detail='full'))

    assert len(response_bytes(result)) <= 8192
    assert result['truncation']
    for path, omission in result['truncation'].items():
        assert path
        assert 0 <= omission['shown'] < omission['total']
        assert omission['reason']
    action = next(action for action in result['expand'] if action['operation'] == 'read_result_page')
    operation, args = action['operation'], {key: value for key, value in action.items() if key != 'operation'}
    assert args['read_operation'] == 'get_project_overview'
    assert args['arguments']['project_id'] == project['project_id']
    expanded = service.call(operation, args)
    assert expanded['items']
    assert len(response_bytes(expanded)) <= 8192


def test_small_read_preserves_original_serialized_response(tmp_path, monkeypatch):
    monkeypatch.delenv(BUDGET_ENV, raising=False)
    workspace, _, job = create_task(tmp_path)
    service = Service(workspace.root)
    args = dict(jid=job['job_id'])
    original = service._dispatch('resume_job', args, workspace)
    assert original['omitted'] == {}
    assert original['expand']['operation'] == 'resume_job'
    assert response_bytes(service.call('resume_job', args)) == response_bytes(original)


def test_memory_list_body_preview_and_exact_read(tmp_path):
    workspace, project, _ = create_task(tmp_path)
    append_constraint(workspace, project, 0, '客户确认的原始约束\n' * 120)
    service = Service(workspace.root)
    pid = project['project_id']
    raw = Timeline(workspace).read_memory(pid, 'constraint-0', include_history=False)
    result = service.call('list_project_memory', dict(project_id=pid))
    listed = result['items'][0]

    assert listed['event_id'] == raw['event_id']
    for field in ('body', 'current_body'):
        assert len(raw[field]) > 800
        assert listed[field] == raw[field][:800]
    action = next(action for action in result['expand'] if action['operation'] == 'read_project_memory')
    operation, args = action['operation'], {key: value for key, value in action.items() if key != 'operation'}
    assert service.call(operation, args) == raw


def test_resume_cursor_rejects_timeline_changes_without_job_revision(tmp_path, monkeypatch):
    monkeypatch.setenv(BUDGET_ENV, '8192')
    workspace, project, job = create_task(tmp_path)
    for number in range(8):
        append_constraint(workspace, project, number, '约定解释' * 200)
    service = Service(workspace.root)
    args = dict(jid=job['job_id'], section='memory')
    page = service.call('resume_job', args)
    assert page['next_cursor']
    append_constraint(workspace, project, 8, '新增约定')
    assert Jobs(workspace).get(job['job_id'])['revision'] == page['revision']
    with pytest.raises(Error, match='Cursor does not match'):
        service.call('resume_job', {**args, 'cursor': page['next_cursor']})


def test_decision_sent_and_source_previews_have_exact_read_actions(tmp_path):
    workspace, project, job = create_task(tmp_path)
    service = Service(workspace.root)
    jid, pid = job['job_id'], project['project_id']
    key = dict(jid=jid, project_id=pid)
    draft = service.call('write_work_file', {**key, 'name': '报价.md', 'content': '客户报价'})
    full_text = '已经和客户核对价格与范围。' * 100
    decision = service.call('request_publication', {
        **key, 'name': '报价.md', 'target_name': '审批报价.md', 'reason': full_text,
    })
    service.call('resolve_publication', {
        **key, 'decision_id': decision['decision_id'], 'approve': True, 'source_hash': draft['hash'],
    })
    sent = service.call('record_sent', {
        **key, 'name': '审批报价.md', 'source_hash': draft['hash'], 'channel': full_text,
    })
    scope = job['scope']
    source = workspace.path(project['path'] + '/资料/说明.txt')
    source.write_text(full_text, encoding='utf-8')

    for operation, args, field, id_field, row_id in [
        ('list_decisions', key, 'reason', 'decision_id', decision['decision_id']),
        ('list_sent', key, 'channel', 'sent_id', sent['sent_id']),
        ('search_sources', dict(query='客户核对', scope=scope), 'snippet', 'source_id', None),
    ]:
        result = service.call(operation, args)
        listing_key = 'matches' if operation == 'search_sources' else 'items'
        row = result[listing_key][0]
        assert row['text_truncated']
        assert row[field] == full_text[:800]
        assert result['truncation'][f'{listing_key}/0/{field}']['total'] == len(full_text)
        if row_id:
            assert row[id_field] == row_id
        action = next(action for action in result['expand'] if action.get(id_field) == row[id_field])
        followup = service.call(action['operation'], {key: value for key, value in action.items()
                                                      if key != 'operation'})
        original = followup['items'][0] if 'items' in followup else followup
        assert original[field] == full_text


def test_large_verified_sent_version_round_trips_without_a_partial_file(tmp_path, monkeypatch):
    monkeypatch.setenv(BUDGET_ENV, '8192')
    workspace, project, job = create_task(tmp_path)
    service = Service(workspace.root)
    key = dict(jid=job['job_id'], project_id=project['project_id'])
    content = '客户交付版本🙂' * 1200
    draft = service.call('write_work_file', {**key, 'name': '报价.md', 'content': content})
    decision = service.call('request_publication', {
        **key, 'name': '报价.md', 'target_name': '定稿.md', 'reason': '已确认',
    })
    service.call('resolve_publication', {
        **key, 'decision_id': decision['decision_id'], 'approve': True, 'source_hash': draft['hash'],
    })
    sent = service.call('record_sent', {**key, 'name': '定稿.md', 'source_hash': draft['hash']})
    arguments = dict(project_id=key['project_id'], sent_id=sent['sent_id'])
    preview = service.call('read_sent_version', arguments)
    assert preview['hash'] == draft['hash']
    assert 'content_hex' not in preview
    assert preview['truncation']['content_hex']['total'] == len(content.encode()) * 2

    args = dict(read_operation='read_sent_version', arguments=arguments)
    first = service.call('read_result_page', args)
    pages = collect_pages(first, lambda cursor: service.call('read_result_page', {**args, 'cursor': cursor}),
                          8192)
    expanded = reconstruct_section(pages)
    assert expanded['hash'] == draft['hash']
    assert bytes.fromhex(expanded['content_hex']).decode() == content
