"""Integration tests for AIWS v2 zero-conflict MCP server, Service, and CLI."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
import pytest

from aiws.core import put_json
from aiws.mcp_server import build_server, parse_args
from aiws.service import Service

EXPECTED_AGENT_TOOLS = {
    'workspace_context',
    'manage_project',
    'manage_task',
    'manage_memory',
    'publish_deliverable',
    'search_documents',
    'read_document',
    'sync_feishu',
}
EXPECTED_FS_TOOLS = EXPECTED_AGENT_TOOLS | {'workspace_write_file', 'workspace_file_op'}
CONFLICTING_GENERIC_NAMES = {'read_file', 'write_file', 'list_files', 'search_files', 'edit_file'}


def _payload(response) -> dict:
    assert not response.isError, response.content
    assert response.structuredContent is None
    block, = response.content
    assert block.type == 'text'
    payload = json.loads(block.text)
    assert block.text == json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return payload


def _mcp_params(workspace: Path, *, with_fs: bool = False) -> StdioServerParameters:
    args = ['-X', 'utf8', '-m', 'aiws.mcp_server_entry']
    if with_fs:
        args.append('--with-fs')
    return StdioServerParameters(
        command=sys.executable,
        args=args,
        env={**os.environ, 'AIWS_WORKSPACE': str(workspace), 'PYTHONUTF8': '1'},
    )


def _run_cli(workspace: Path, *argv: str, stdin_text: str | None = None, check: bool = True) -> dict:
    proc = subprocess.run(
        [sys.executable, '-X', 'utf8', '-m', 'aiws', '--workspace', str(workspace), *argv],
        input=stdin_text,
        capture_output=True,
        encoding='utf-8',
        env={**os.environ, 'PYTHONUTF8': '1'},
    )
    if check:
        assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_mcp_default_agent_profile_zero_conflict_and_workflow(tmp_path, monkeypatch):
    monkeypatch.delenv('AIWS_ACTOR_ID', raising=False)
    workspace = tmp_path / 'ws'
    Service(workspace).call('init', {})

    async def exercise():
        async with stdio_client(_mcp_params(workspace, with_fs=False)) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                catalog = {tool.name: tool for tool in (await session.list_tools()).tools}
                memory = catalog['manage_memory']
                assert memory.annotations.destructiveHint is True
                assert memory.inputSchema['required'] == ['action']
                assert {'status', 'pinned', 'expected_hash', 'supersedes', 'include_archived'} <= set(
                    memory.inputSchema['properties'])
                tools = set(catalog)
                assert tools == EXPECTED_AGENT_TOOLS
                assert tools.isdisjoint(CONFLICTING_GENERIC_NAMES)

                initial = _payload(await session.call_tool('workspace_context', {}))
                assert initial['ok'] is True
                assert initial['result']['status'] == 'candidates'
                assert initial['result']['current_actor'] is None
                assert workspace.samefile(initial['result']['workspace'])

                created_proj = _payload(await session.call_tool(
                    'manage_project',
                    {'action': 'create', 'name': '秋季采购', 'goal': '报价整理'},
                ))
                assert created_proj['ok'] is True
                assert 'name_key' not in created_proj['result']
                assert 'feishu_record_id' not in created_proj['result']
                pid = created_proj['result']['project_id']

                created_task = _payload(await session.call_tool(
                    'manage_task',
                    {'action': 'create', 'project_id': pid, 'title': '整理报价', 'session_id': 'chat-1',
                     'metadata': {'registered_by_id': None, 'registered_by_name': '扩展'}},
                ))
                assert created_task['ok'] is True
                task = created_task['result']['task']
                assert 'registered_by_id' not in task and 'registered_by_name' not in task
                assert task['metadata'] == {'registered_by_id': None, 'registered_by_name': '扩展'}
                tid = task['task_id']
                drafts_dir = Path(created_task['result']['directories']['abs']['drafts_dir'])
                sources_dir = Path(created_task['result']['directories']['abs']['sources_dir'])

                # Local Agent writes directly into disk work folder without a proxy file tool.
                (drafts_dir / '报价.md').write_text('# 报价\n交期：10天\n', encoding='utf-8')
                (sources_dir / '询价单.txt').write_text('要求交期不超过14天。\n', encoding='utf-8')

                updated = _payload(await session.call_tool(
                    'manage_task',
                    {
                        'action': 'update',
                        'task_id': tid,
                        'working_on': '核对交期',
                        'primary_draft': '报价.md',
                        'append_completed': ['初稿完成'],
                        'metadata': {'custom': {'step': 1}, 'name_key': 'keep', 'feishu_record_id': None},
                    },
                ))
                assert updated['ok'] is True
                assert updated['result']['task']['metadata'] == {
                    'custom': {'step': 1}, 'name_key': 'keep', 'feishu_record_id': None,
                    'registered_by_id': None, 'registered_by_name': '扩展',
                }

                # Add another file after checkpoint so diff_task_baseline spots it on resume.
                (drafts_dir / '补充说明.md').write_text('补充条款\n', encoding='utf-8')
                resumed = _payload(await session.call_tool('workspace_context', {'session_id': 'chat-1'}))
                assert resumed['ok'] is True
                assert resumed['result']['status'] == 'opened'
                assert any(d['path'].endswith('补充说明.md') and d['change'] == 'added'
                           for d in resumed['result']['changed_since_checkpoint'])

                hits = _payload(await session.call_tool(
                    'search_documents', {'query': '交期', 'project_id': pid},
                ))
                assert hits['ok'] is True and hits['result']['total'] >= 1
                doc = _payload(await session.call_tool(
                    'read_document', {'path': '资料/询价单.txt', 'project_id': pid},
                ))
                assert doc['ok'] is True and '14天' in doc['result']['chunks'][0]['text']

                mem = _payload(await session.call_tool(
                    'manage_memory',
                    {'action': 'save', 'project_id': pid, 'name': 'client-pref', 'kind': 'preference',
                     'content': '金额保留两位小数', 'pinned': True, 'supersedes': ['previous']},
                ))
                assert mem['ok'] is True
                context = _payload(await session.call_tool('workspace_context', {'task_id': tid}))['result']
                assert set(context['directories']) == {'abs'}
                assert context['directories']['abs']['drafts_dir'] == str(drafts_dir)
                note, = context['memory_index']
                assert 'abs_path' not in note and note['id'] == mem['result']['path']
                assert note['pinned'] and mem['result']['supersedes'] == ['previous']
                assert 'feishu_synced_at' not in context['task']
                request = {'project_id': pid, 'name': note['id']}
                conflict = _payload(await session.call_tool('manage_memory', {
                    **request, 'action': 'save', 'content': 'stale', 'expected_hash': '0' * 64}))
                assert conflict['error']['code'] == 'CONFLICT'
                assert mem['result']['sha256'] in conflict['error']['message']
                archived = _payload(await session.call_tool('manage_memory', {
                    **request, 'action': 'delete', 'expected_hash': mem['result']['sha256']}))
                assert archived['result']['status'] == 'archived'
                previous = _payload(await session.call_tool('manage_memory', {
                    **request, 'action': 'read', 'include_archived': True}))
                assert previous['result']['content'] == '金额保留两位小数'
                restored = _payload(await session.call_tool('manage_memory', {
                    **request, 'action': 'save', 'content': '金额保留两位小数', 'status': 'active',
                    'expected_hash': previous['result']['sha256']}))
                assert restored['result']['status'] == 'active'
                error = _payload(await session.call_tool('manage_task', {'action': 'get', 'task_id': 'missing'}))
                assert error['ok'] is False and error['error']['code'] == 'NOT_FOUND'
                tpl = _payload(await session.call_tool(
                    'manage_memory',
                    {'action': 'save', 'name': 'quote-tpl', 'kind': 'template', 'content': '模板正文'},
                ))
                assert tpl['ok'] is True and tpl['result']['path'] == '模板/quote-tpl.md'

                pub = _payload(await session.call_tool(
                    'publish_deliverable',
                    {'action': 'publish', 'project_id': pid, 'task_id': tid, 'source': '报价.md', 'sent_to': '采购部'},
                ))
                assert pub['ok'] is True
                assert Path(pub['result']['abs_target_path']).is_file()

                feishu = _payload(await session.call_tool('sync_feishu', {'action': 'status'}))
                assert feishu['ok'] is True and feishu['result']['configured'] is False

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))


def test_mcp_legacy_output_matches_cli_context(tmp_path, monkeypatch):
    monkeypatch.delenv('AIWS_ACTOR_ID', raising=False)
    workspace = tmp_path / 'ws'
    svc = Service(workspace)
    svc.call('init', {})
    pid = svc.call('manage_project', {'action': 'create', 'name': '旧客户端'})['project_id']
    task = svc.call('manage_task', {'action': 'create', 'project_id': pid, 'title': '报价'})['task']
    svc.call('manage_memory', {'action': 'save', 'project_id': pid, 'name': 'rule', 'content': '正文'})
    args = {'task_id': task['task_id']}
    cli = _run_cli(workspace, 'call', 'workspace_context', '--params', json.dumps(args))
    assert 'name_key' in cli['result']['project'] and 'feishu_record_id' in cli['result']['task']
    assert 'drafts_dir' in cli['result']['directories']
    assert cli['result']['current_actor'] is None
    assert cli['result']['task']['registered_by_id'] is cli['result']['task']['registered_by_name'] is None
    assert cli['result']['memory_index'][0]['scope'] == 'project'
    from aiws.memories import Memories
    cli['result']['memory_index'] = Memories(svc.w).list_index(pid)
    assert 'abs_path' in cli['result']['memory_index'][0]
    cli['result'].pop('memory_counts')
    cli['result'].pop('memory_omitted_count')
    monkeypatch.setenv('AIWS_MCP_LEGACY_OUTPUT', '1')

    async def exercise():
        async with stdio_client(_mcp_params(workspace)) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                response = await session.call_tool('workspace_context', args)
                assert response.structuredContent == json.loads(response.content[0].text) == cli

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))


def test_actor_options_cli_and_stdio(tmp_path, monkeypatch):
    workspace = tmp_path / 'ws'
    svc = Service(workspace)
    svc.call('init')
    pid = svc.call('manage_project', {'action': 'create', 'name': '共享'})['project_id']
    monkeypatch.setenv('AIWS_ACTOR_ID', ' human:Env ')
    monkeypatch.setenv('AIWS_ACTOR_NAME', ' 默认 ')
    assert _run_cli(workspace, 'call', 'workspace_context')['result']['current_actor'] == {
        'id': 'human:Env', 'name': '默认'}
    create = ['create', '--project', pid, '--title', '报价']
    task = _run_cli(workspace, '--actor-id', ' bot:One ', 'job', *create)['result']['task']
    assert (task['registered_by_id'], task['registered_by_name']) == ('bot:One', '默认')
    task = _run_cli(workspace, '--actor-name', ' 指定 ', 'task', *create)['result']['task']
    assert (task['registered_by_id'], task['registered_by_name']) == ('human:Env', '指定')

    path = tmp_path / 'Orca Bots' / 'bot.json'
    put_json(path, {'id': ' bot:Case ', 'name': ' 文件 '})
    options = ['--actor-id', 'bot:Two', '--actor-name', '指定', '--actor-file', str(path)]
    ctx = _run_cli(workspace, *options, 'call', 'workspace_context')['result']
    assert ctx['current_actor'] == {'id': 'bot:Case', 'name': '文件'}

    async def exercise():
        params = _mcp_params(workspace)
        params.args.extend(options)
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                initial = _payload(await session.call_tool('workspace_context', {}))['result']
                assert initial['current_actor'] == ctx['current_actor']
                put_json(path, {'id': 'ABC', 'name': '新名'})
                args = {'action': 'create', 'project_id': pid, 'title': '交期'}
                task = _payload(await session.call_tool('manage_task', args))['result']['task']
                assert (task['registered_by_id'], task['registered_by_name']) == ('orca:abc', '新名')

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    monkeypatch.delenv('AIWS_ACTOR_ID')
    assert _run_cli(workspace, '--actor-name', '仅名称', 'call', 'workspace_context')['result']['current_actor'] is None


def test_actor_is_scoped_to_server_and_never_a_tool_argument(tmp_path, monkeypatch):
    monkeypatch.setenv('AIWS_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('AIWS_ACTOR_ID', 'bot:env')
    monkeypatch.delenv('AIWS_ACTOR_NAME', raising=False)
    svc = Service(tmp_path)
    svc.call('init')
    pid = svc.call('manage_project', {'action': 'create', 'name': '共享'})['project_id']
    first = build_server()
    second = build_server(actor_id='bot:second', actor_name='乙')
    assert os.environ['AIWS_ACTOR_ID'] == 'bot:env' and 'AIWS_ACTOR_NAME' not in os.environ
    monkeypatch.setenv('AIWS_ACTOR_ID', 'bot:changed')

    async def call(app, tool, **args):
        block, = await app.call_tool(tool, args)
        return json.loads(block.text)['result']

    async def exercise():
        schemas = {t.name: t.inputSchema for t in await first.list_tools()}
        assert schemas.keys() == EXPECTED_AGENT_TOOLS
        assert schemas == {t.name: t.inputSchema for t in await second.list_tools()}
        for schema in schemas.values():
            assert not any('actor' in k or 'registered_by' in k for k in schema['properties'])
        a, b = await asyncio.gather(*(call(app, 'manage_task', action='create', project_id=pid, title=title)
                                      for app, title in ((first, '甲'), (second, '乙'))))
        assert a['task']['registered_by_id'] == 'bot:env' and 'registered_by_name' not in a['task']
        tid = b['task']['task_id']
        opened = await call(first, 'workspace_context', task_id=tid)
        assert opened['current_actor'] == {'id': 'bot:env'}
        overview = await call(second, 'workspace_context', project=pid)
        assert overview['current_actor'] == {'id': 'bot:second', 'name': '乙'}
        updated = await call(first, 'manage_task', action='update', task_id=tid, agent='甲')
        direct = await call(first, 'manage_task', action='get', task_id=tid)
        listed = await call(first, 'manage_task', action='list', query=tid)
        for row in (b['task'], opened['task'], updated['task'], direct, listed['items'][0],
                    next(t for t in overview['tasks'] if t['task_id'] == tid)):
            assert (row['registered_by_id'], row['registered_by_name']) == ('bot:second', '乙')

    asyncio.run(exercise())


def test_mcp_with_fs_exposes_sandbox_file_tools(tmp_path):
    workspace = tmp_path / 'ws'
    Service(workspace).call('init', {})
    pid = Service(workspace).call('manage_project', {'action': 'create', 'name': '桌面项目'})['project_id']
    tid = Service(workspace).call('manage_task', {'action': 'create', 'project_id': pid, 'title': '草稿'})['task']['task_id']

    async def exercise():
        async with stdio_client(_mcp_params(workspace, with_fs=True)) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = {tool.name for tool in (await session.list_tools()).tools}
                assert tools == EXPECTED_FS_TOOLS

                w1 = _payload(await session.call_tool(
                    'workspace_write_file',
                    {'project_id': pid, 'task_id': tid, 'path': 'draft.txt', 'content': 'v1'},
                ))
                assert w1['ok'] is True
                rel = w1['result']['path']

                raw_b64 = base64.b64encode(b'binary-bytes').decode('ascii')
                w2 = _payload(await session.call_tool(
                    'workspace_write_file',
                    {'project_id': pid, 'path': '资料/bin.dat', 'content_base64': raw_b64},
                ))
                assert w2['ok'] is True

                listing = _payload(await session.call_tool(
                    'workspace_file_op', {'action': 'list', 'project_id': pid, 'path': '资料'},
                ))
                assert any(item['name'] == 'bin.dat' for item in listing['result']['items'])

                moved = _payload(await session.call_tool(
                    'workspace_file_op',
                    {'action': 'move', 'project_id': pid, 'task_id': tid,
                     'path': rel, 'destination': rel.replace('/工作稿/', '/过程材料/')},
                ))
                assert moved['ok'] is True

                deleted = _payload(await session.call_tool(
                    'workspace_file_op',
                    {'action': 'delete', 'project_id': pid, 'task_id': tid, 'path': moved['result']['to']},
                ))
                assert deleted['ok'] is True
                assert (workspace / deleted['result']['archived_path']).is_file()

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))


def test_cli_commands_and_forced_v1_migration(tmp_path):
    workspace = tmp_path / 'ws'
    assert _run_cli(workspace, 'init')['result']['schema_version'] == 2
    assert _run_cli(workspace, 'doctor')['result']['healthy'] is True
    assert _run_cli(workspace, 'doctor', '--fast')['result']['mode'] == 'fast'

    proj = _run_cli(workspace, 'project', 'create', '--name', '测试项目')['result']
    pid = proj['project_id']
    assert _run_cli(workspace, 'project', 'list', '--query', '测试')['result']['total'] == 1

    task = _run_cli(workspace, 'task', 'create', '--project', pid, '--title', '首稿任务')['result']
    tid = task['task']['task_id']
    assert _run_cli(workspace, 'job', 'list', '--project', pid)['result']['total'] == 1

    (Path(task['directories']['abs']['sources_dir']) / 'doc.md').write_text('交付验收条款', encoding='utf-8')
    search = _run_cli(workspace, 'search', '--project', pid, '--query', '验收')['result']
    assert search['total'] == 1

    feishu = _run_cli(workspace, 'feishu', 'status')['result']
    assert feishu['configured'] is False

    meta_backup = _run_cli(workspace, 'backup', '--metadata-only')['result']
    assert meta_backup['metadata_only'] is True and Path(meta_backup['path']).is_file()
    restored_dir = tmp_path / 'restored'
    restored = _run_cli(
        workspace, 'restore', '--params', json.dumps({'archive': meta_backup['path'], 'destination': str(restored_dir)}),
    )['result']
    assert restored['health']['healthy'] is True

    via_stdin = _run_cli(workspace, 'call', 'manage_task', '--params', '-', stdin_text=json.dumps({'action': 'get', 'task_id': tid}))
    assert via_stdin['result']['task_id'] == tid

    bad = _run_cli(workspace, 'call', 'unknown_op', check=False)
    assert bad['ok'] is False and bad['error']['code'] == 'INVALID_ARGUMENT'

    # Forced one-time migration via CLI on a v1 workspace.
    v1 = tmp_path / 'v1-ws'
    (v1 / '.workspace' / 'jobs' / 'JOB-0001').mkdir(parents=True)
    (v1 / '项目' / 'PRJ-0001_旧项目' / '资料').mkdir(parents=True)
    put_json(v1 / '.workspace' / 'config.json', {'schema_version': 1, 'name': 'v1'})
    put_json(v1 / '项目' / 'PRJ-0001_旧项目' / '.project.json', {
        'schema_version': 1, 'project_id': 'PRJ-0001', 'name': '旧项目', 'aliases': [], 'status': 'active',
    })
    put_json(v1 / '.workspace' / 'jobs' / 'JOB-0001' / 'job.json', {
        'schema_version': 1, 'job_id': 'JOB-0001', 'title': '旧任务', 'goal': '迁移测试',
        'status': 'in_progress', 'last_agent': 'codex', 'updated_at': '2026-01-01T00:00:00Z',
        'scope': {'include_company': False, 'include_professional': False, 'project_ids': ['PRJ-0001']},
        'revision': 1, 'acceptance': [], 'completed': [], 'next_steps': [], 'open_issues': [],
        'decisions': [], 'artifacts': [], 'sources': [],
    })
    migrated_list = _run_cli(v1, 'project', 'list')['result']
    assert [item['project_id'] for item in migrated_list['items']] == ['PRJ-0001']
    assert json.loads((v1 / '.workspace' / 'config.json').read_text(encoding='utf-8'))['schema_version'] == 2


def test_feishu_auto_push_failure_never_breaks_local_writes(tmp_path):
    workspace = tmp_path / 'ws'
    svc = Service(workspace)
    svc.call('init', {})
    # Configure invalid/unreachable lark binary implicitly by pointing at empty feishu config with auto_push=True.
    svc.call('sync_feishu', {
        'action': 'configure', 'base_token': 'b1', 'projects_table': 't1', 'jobs_table': 't2', 'auto_push': True,
    })
    proj = svc.call('manage_project', {'action': 'create', 'name': '本地优先'})
    assert proj['project_id'] == 'PRJ-0001'
    # Regardless of whether lark-cli exists on host, local create/update succeeds!
    task = svc.call('manage_task', {'action': 'create', 'project_id': 'PRJ-0001', 'title': '本地任务'})
    assert task['task']['task_id'] == 'JOB-0001'


def test_mcp_parse_args_defaults_and_validation(monkeypatch):
    for key in ('AIWS_MCP_WITH_FS', 'AIWS_MCP_TRANSPORT', 'AIWS_MCP_HOST', 'AIWS_MCP_PORT', 'AIWS_MCP_PATH', 'AIWS_MCP_STATEFUL_HTTP'):
        monkeypatch.delenv(key, raising=False)
    defaults = parse_args([])
    assert defaults.transport == 'stdio'
    assert defaults.host == '127.0.0.1'
    assert defaults.port == 8000
    assert defaults.path == '/mcp'
    assert defaults.stateful_http is False

    custom = parse_args(['--transport', 'streamable-http', '--host', '127.0.0.1', '--port', '18761', '--path', '/aiws', '--with-fs'])
    assert custom.transport == 'streamable-http'
    assert custom.port == 18761
    assert custom.path == '/aiws'
    assert custom.with_fs is True

    with pytest.raises(SystemExit):
        parse_args(['--port', '70000'])
    with pytest.raises(SystemExit):
        parse_args(['--path', 'mcp'])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def test_mcp_streamable_http_stateless_and_restart_resilient(tmp_path):
    workspace = tmp_path / 'ws-http'
    Service(workspace).call('init', {})
    port = _free_port()
    url = f'http://127.0.0.1:{port}/mcp'
    env = {**os.environ, 'AIWS_WORKSPACE': str(workspace), 'PYTHONUTF8': '1'}

    def start_proc():
        return subprocess.Popen(
            [
                sys.executable, '-X', 'utf8', '-m', 'aiws.mcp_server_entry',
                '--transport', 'streamable-http', '--host', '127.0.0.1', '--port', str(port),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def wait_listening(proc, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(f'HTTP MCP exited early: {proc.stderr.read().decode(errors="replace")}')
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                if sock.connect_ex(('127.0.0.1', port)) == 0:
                    return
            time.sleep(0.1)
        raise AssertionError('Timed out waiting for streamable-http MCP server')

    async def exercise():
        async with (
            httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(10.0, read=300.0)) as client,
            streamable_http_client(url, http_client=client) as (read_stream, write_stream, _),
        ):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = {tool.name for tool in (await session.list_tools()).tools}
                assert tools == EXPECTED_AGENT_TOOLS
                res = _payload(await session.call_tool('workspace_context', {}))
                assert res['ok'] is True
                assert workspace.samefile(res['result']['workspace'])

    proc = start_proc()
    try:
        wait_listening(proc)
        asyncio.run(exercise())
        # Verify clean HTTP response without leaving stale session state after restart.
        proc.terminate()
        proc.wait(timeout=5)
        proc = start_proc()
        wait_listening(proc)
        asyncio.run(exercise())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_mcp_loopback_http_request_limits():
    from aiws.mcp_server import build_server

    async def exercise():
        app = build_server().streamable_http_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:8000',
            headers={'Accept': 'application/json, text/event-stream'},
        ) as client:
            request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
            assert (await client.post('/mcp', json=request)).status_code == 200
            for headers, status in [({'Host': 'example.org'}, 421), ({'Origin': 'https://example.org'}, 403)]:
                response = await client.post('/mcp', headers=headers, json=request)
                assert response.status_code == status
            response = await client.post('/mcp', json={**request, 'params': {'padding': 'x' * (4 * 1024 * 1024)}})
            assert response.status_code == 413

    asyncio.run(exercise())


@pytest.mark.parametrize('legacy', ['0', '1'])
def test_http_bearer_auth_and_concurrent_tools(monkeypatch, legacy):
    import threading
    from aiws import mcp_server

    monkeypatch.delenv('AIWS_MCP_AUTH_TOKEN', raising=False)
    monkeypatch.setenv('AIWS_MCP_LEGACY_OUTPUT', legacy)
    args = ['--transport', 'streamable-http', '--host']
    for host in ('0.0.0.0', '::', 'example.org'):
        with pytest.raises(SystemExit):
            parse_args([*args, host])
    for host in ('localhost', '::1', '127.0.0.1'):
        assert not parse_args([*args, host]).auth_token
    monkeypatch.setenv('AIWS_MCP_AUTH_TOKEN', 'test-token')
    parsed = parse_args([*args, '0.0.0.0'])
    assert parse_args([*args, '0.0.0.0', '--auth-token', 'override']).auth_token == 'override'
    with pytest.raises(SystemExit):
        parse_args([*args, '0.0.0.0', '--auth-token', ' '])
    started, release = threading.Event(), threading.Event()

    def invoke(operation, params, actor_options=None):
        if operation == 'sync_feishu':
            started.set()
            assert release.wait(5), 'other requests blocked behind the synchronous worker'
        return {'ok': True, 'result': {'operation': operation}}

    monkeypatch.setattr(mcp_server, 'invoke', invoke)

    async def exercise():
        server = mcp_server.build_server(host=parsed.host, auth_token=parsed.auth_token)
        app = server.streamable_http_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
            headers={'Accept': 'application/json, text/event-stream'},
        ) as client:
            for headers in ({}, {'Authorization': 'Bearer wrong'}, {'Authorization': 'Basic test-token'}):
                response = await client.post('/mcp', headers=headers, json={})
                assert response.status_code == 401 and response.headers['www-authenticate'] == 'Bearer'
            client.headers['Authorization'] = 'Bearer test-token'

            async def call(name, request_id):
                response = await client.post('/mcp', json={
                    'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
                    'params': {'name': name, 'arguments': {}},
                })
                assert response.status_code == 200
                assert name in response.text and 'isError":true' not in response.text

            slow = asyncio.create_task(call('sync_feishu', 1))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                await asyncio.wait_for(call('workspace_context', 2), 2)
                assert not slow.done()
            finally:
                release.set()
                await slow

    asyncio.run(exercise())


def test_stdio_idle_exit_allows_long_calls_and_resets_on_requests(tmp_path, monkeypatch):
    monkeypatch.delenv('AIWS_MCP_IDLE_EXIT_SECONDS', raising=False)
    assert parse_args([]).idle_seconds == 0
    monkeypatch.setenv('AIWS_MCP_IDLE_EXIT_SECONDS', '0')
    assert parse_args([]).idle_seconds == 0
    monkeypatch.setenv('AIWS_MCP_IDLE_EXIT_SECONDS', 'nan')
    with pytest.raises(SystemExit):
        parse_args([])
    assert parse_args(['--transport', 'streamable-http']).idle_seconds == 0

    async def exercise():
        code = """
import time
from aiws import mcp_server
def invoke(*args):
    time.sleep(1.2)
    return {'ok': True, 'result': {'done': True}}
mcp_server.invoke = invoke
mcp_server.main()
"""
        proc = await asyncio.create_subprocess_exec(
            sys.executable, '-X', 'utf8', '-c', code,
            env={**os.environ, 'AIWS_MCP_IDLE_EXIT_SECONDS': '0.8', 'AIWS_WORKSPACE': str(tmp_path)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

        async def request(method, params, request_id=None):
            message = {'jsonrpc': '2.0', 'method': method, 'params': params}
            if request_id is not None:
                message['id'] = request_id
            proc.stdin.write((json.dumps(message) + '\n').encode())
            await proc.stdin.drain()
            if request_id is not None:
                response = json.loads(await asyncio.wait_for(proc.stdout.readline(), 10))
                assert response['id'] == request_id
                return response['result']

        try:
            await request('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                         'clientInfo': {'name': 'test', 'version': '1'}}, 1)
            await request('notifications/initialized', {})
            result = await request('tools/call', {'name': 'workspace_context', 'arguments': {}}, 2)
            assert json.loads(result['content'][0]['text'])['result']['done']
            await asyncio.sleep(0.45)
            assert (await request('tools/list', {}, 3))['tools']
            await asyncio.sleep(0.45)
            assert proc.returncode is None
            assert await asyncio.wait_for(proc.wait(), 5) == 0  # host still holds stdin open
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.communicate()

    asyncio.run(exercise())


@pytest.mark.parametrize('legacy', [False, True])
def test_project_card_stdio_contract(tmp_path, monkeypatch, legacy):
    from aiws.files import Files

    monkeypatch.setenv('AIWS_MCP_LEGACY_OUTPUT', '1' if legacy else '0')
    service = Service(tmp_path)
    service.call('init')
    pid = service.call('manage_project', {'action': 'create', 'name': '卡片'})['project_id']

    async def exercise():
        async with stdio_client(_mcp_params(tmp_path)) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **params):
                    response = await session.call_tool(name, params)
                    if legacy:
                        payload = response.structuredContent
                        assert payload == json.loads(response.content[0].text)
                    else:
                        payload = _payload(response)
                    assert payload['ok'], payload
                    return payload['result']

                created = await call('manage_task', action='create', project_id=pid, title='报价')
                tid = created['task']['task_id']
                assert bool(created['project_card']) == legacy
                Files(service.w).write_file(pid, 'a.md', b'quote', task_id=tid)
                await call('publish_deliverable', action='publish', project_id=pid, task_id=tid,
                           source='a.md', decisions=['甲', '乙'])
                result = await call('manage_task', action='update', task_id=tid, confirm_decisions=['甲'])
                assert result['confirmation'] == {'confirmed': ['甲'], 'tentative': ['乙']}
                overview = await call('workspace_context', project=pid)
                resume = await call('workspace_context', task_id=tid)
                following = await call('manage_task', action='create', project_id=pid, title='下一单')
                for ctx in (overview, resume, following):
                    assert ctx['pending_confirm'] == ([{'task_id': tid, 'title': '报价'}] if legacy else [tid])
                    lines = f'[confirmed] [{tid}] 甲\n[tentative] [{tid}] 乙'
                    if legacy:
                        lines = (f'## 硬约束与口径\n\n## 当前有效决策\n- [confirmed] [{tid}] 甲\n'
                                 f'- [tentative] [{tid}] 乙\n\n## 踩坑与卡点\n')
                    assert ctx['project_card'] == lines
                assert ('decisions' in overview['tasks'][0]) == legacy
                assert resume['task']['decisions'] == ['甲', '乙']
                # A different job quoting a legacy task is not a duplicate.
                other = following['task']['task_id']
                await call('manage_task', action='update', task_id=other, decisions=[f'引用 [{tid}] 报价'])
                with service.w.db().connect(write=True) as conn:
                    conn.execute('UPDATE tasks SET decisions_json=? WHERE task_id=?', ('["报价"]', tid))
                overview = await call('workspace_context', project=pid)
                by_id = {row['task_id']: row for row in overview['tasks']}
                assert by_id[tid]['decisions'] == ['报价']

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
