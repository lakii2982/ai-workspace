import asyncio
from functools import wraps
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aiws import mcp_server
from aiws.context import Context
from aiws.core import Error, Workspace
from aiws.desk import Desktop
from aiws.entry import Entry
from aiws.feedback import Feedback
from aiws.feishu import Feishu
from aiws.files import Files
from aiws.git_store import GitStore
from aiws.jobs import Artifacts, Jobs
from aiws.maintenance import Maintenance
from aiws.memories import Memories
from aiws.migration import Migration
from aiws.projects import Projects
from aiws.remote_store import RemoteStore
from aiws.retrieval import Retrieval
from aiws.scenarios import Scenarios
from aiws.service import Service
from aiws.timeline import Timeline
from aiws.workflow import Workflow


@pytest.mark.parametrize(('operation', 'id_key', 'required_services'), [
    ('list_projects', 'project_id', []),
    ('list_jobs', 'job_id', [Jobs]),
])
def test_list_operations_construct_only_required_services(tmp_path, monkeypatch, operation,
                                                         id_key, required_services):
    workspace = Workspace(tmp_path)
    workspace.init()
    project = workspace.project_create('Dispatch project')
    scope = dict(project_ids=[project['project_id']], include_company=False,
                 include_professional=False, topic_ids=[])
    job = Jobs(workspace).create('Dispatch task', 'Exercise service construction', scope)
    expected_id = {'project_id': project['project_id'], 'job_id': job['job_id']}[id_key]
    service = Service(tmp_path)
    constructed = []

    def track_constructor(original):
        @wraps(original)
        def construct(instance, *args, **kwargs):
            constructed.append(type(instance))
            return original(instance, *args, **kwargs)
        return construct

    service_classes = (
        Artifacts, Context, Desktop, Entry, Feedback, Feishu, Files, GitStore, Jobs,
        Maintenance, Memories, Migration, Projects, RemoteStore, Retrieval, Scenarios,
        Timeline, Workflow,
    )
    constructors = {cls: track_constructor(cls.__init__) for cls in service_classes}
    for cls, constructor in constructors.items():
        monkeypatch.setattr(cls, '__init__', constructor)

    result = service.call(operation, {})

    assert constructed == required_services
    assert [item[id_key] for item in result['items']] == [expected_id]


def test_reused_service_reads_fresh_projects(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.init()
    service = Service(tmp_path)

    assert service.call('list_projects', {})['items'] == []
    project = workspace.project_create('Added between requests')
    result = service.call('list_projects', {})

    assert [item['project_id'] for item in result['items']] == [project['project_id']]


# These cases pin the owner method reached through each advertised tool. For
# composite operations, the expected method is the first step unique to that route.
MCP_TARGETS = [
    ('list_projects', Workspace, 'project_query'),
    ('search_sources', Retrieval, 'search'),
    ('read_source', Retrieval, 'read'),
    ('create_job', Jobs, 'create'),
    ('resume_job', Jobs, 'get'),
    ('read_result_page', Workspace, 'project_query'),
    ('get_orchestration', Jobs, 'get_orchestration'),
    ('save_orchestration', Jobs, 'save_orchestration'),
    ('checkpoint_job', Jobs, 'checkpoint'),
    ('record_task_feedback', Jobs, 'record_feedback'),
    ('prepare_handoff', Workflow, 'prepare_handoff'),
    ('read_handoff', Workflow, 'read_handoff'),
    ('accept_handoff', Workflow, 'accept_handoff'),
    ('acknowledge_handoff', Workflow, 'acknowledge_handoff'),
    ('save_artifact', Artifacts, 'save'),
    ('receive_source', Files, 'receive'),
    ('list_jobs', Jobs, 'query'),
    ('claim_job', Workflow, 'claim'),
    ('renew_claim', Workflow, 'renew'),
    ('release_job', Workflow, 'release'),
    ('resolve_job', Workflow, 'resolve'),
    ('open_work', Entry, 'open'),
    ('bind_session', Workflow, 'bind'),
    ('resume_session', Workflow, 'session_job_id'),
    ('write_work_file', Files, 'write'),
    ('move_work_file', Files, 'move'),
    ('delete_work_file', Files, 'delete'),
    ('recover_artifacts', Artifacts, 'recover'),
    ('publish_file', Files, 'publish'),
    ('append_timeline', Timeline, 'append'),
    ('get_project', Projects, 'get'),
    ('update_project', Projects, 'update'),
    ('prepare_work_context', Context, 'prepare'),
    ('initialize_project_git', GitStore, 'initialize'),
    ('get_project_overview', Context, 'overview'),
    ('list_project_memory', Timeline, 'list_memory'),
    ('read_project_memory', Timeline, 'read_memory'),
    ('list_memory_notes', Memories, 'list'),
    ('read_memory_note', Memories, 'read'),
    ('save_memory_note', Memories, 'save'),
    ('delete_memory_note', Memories, 'delete'),
    ('read_project_file', Retrieval, 'read_project_file'),
    ('compare_project_file', Retrieval, 'compare_project_file'),
    ('mark_context_read', Context, 'mark_read'),
    ('save_work_checkpoint', Context, 'save'),
    ('create_project', Workspace, 'project_create'),
    ('checkout_draft', Desktop, 'checkout_draft'),
    ('commit_draft', Desktop, 'commit_draft'),
    ('request_publication', Desktop, 'request_publication'),
    ('resolve_publication', Desktop, 'resolve_publication'),
    ('list_decisions', Desktop, 'list_decisions'),
    ('record_sent', Desktop, 'record_sent'),
    ('list_sent', Desktop, 'list_sent'),
    ('read_sent_version', Desktop, 'read_sent_version'),
    ('save_scenario', Scenarios, 'save_scenario'),
    ('read_scenario', Scenarios, 'read_scenario'),
    ('list_scenarios', Scenarios, 'list_scenarios'),
    ('apply_scenario', Scenarios, 'apply_scenario'),
    ('verify_desktop_binding', Desktop, 'record_host_binding'),
    ('report_issue', Feedback, 'report_issue'),
]

TOOL_ARGUMENTS = dict(
    project_id='PRJ-0001', jid='JOB-0001', session_id='dispatch-session',
    revision=1, plan={}, patch={}, scope={'project_ids': ['PRJ-0001']},
    title='Title', goal='Goal', query='Query', source_id='source', details='Details',
    feedback='Feedback', note='Note', handoff_id='handoff', token='token',
    next_steps=['Next step'], intent='Intent', kind='fact', name='document.md',
    target_name='published.md', target_kind='draft', path='document.md',
    relative='document.md', source='source.md', content='Content',
    event_id='event', event_date='2026-01-01', record_date='2026-01-01',
    summary='Summary', status='active', impact='Impact', owner='Owner',
    next_action='Next action', sources=['source.md'], description='Description',
    type='user', expected_hash='hash', source_hash='hash', before='before',
    observation_commit='commit', paths=['document.md'], copy_id='copy',
    reason='Reason', decision_id='decision', approve=False, sent_id='sent',
    instructions='Instructions', scenario_id='scenario',
    read_operation='list_projects', arguments={},
)
OPTIONAL_ARGUMENTS = {
    'search_sources': {'project_id': 'PRJ-0001'},
    'read_source': {'project_id': 'PRJ-0001'},
    'save_artifact': {'content': 'Content'},
    'receive_source': {'content': 'Content'},
    'prepare_work_context': {'project_id': 'PRJ-0001'},
}


@pytest.fixture(scope='module')
def registered_mcp_tools():
    return {tool.name: tool for tool in asyncio.run(mcp_server.server.list_tools())}


def test_mcp_route_cases_cover_all_registered_tools(registered_mcp_tools):
    assert {name for name, _, _ in MCP_TARGETS} | {'upgrade_core'} == registered_mcp_tools.keys()


class TargetReached(Exception):
    """Stop at the service method so route checks have no business side effects."""


@pytest.mark.parametrize(('tool_name', 'owner', 'method'), MCP_TARGETS,
                         ids=[name for name, _, _ in MCP_TARGETS])
def test_mcp_tool_reaches_expected_handler(tmp_path, monkeypatch, registered_mcp_tools,
                                           tool_name, owner, method):
    workspace = Workspace(tmp_path)
    workspace.init()
    workspace.project_create('Dispatch project')
    service = Service(tmp_path)
    invoked = []

    def invoke(operation, arguments):
        invoked.append(operation)
        try:
            service.call(operation, arguments)
        except TargetReached:
            return {'reached': True}
        return {'reached': False}

    monkeypatch.setattr(mcp_server, 'invoke', invoke)
    client = SimpleNamespace(name='test-client', version='1.0')
    context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(clientInfo=client)))
    monkeypatch.setattr(mcp_server.server, 'get_context', lambda: context)
    required = registered_mcp_tools[tool_name].inputSchema.get('required', ())
    arguments = {name: TOOL_ARGUMENTS[name] for name in required}
    arguments.update(OPTIONAL_ARGUMENTS.get(tool_name, {}))

    with patch.object(owner, method, autospec=True, side_effect=TargetReached) as handler:
        content, = asyncio.run(mcp_server.server.call_tool(tool_name, arguments))

    assert invoked == ['record_host_binding' if tool_name == 'verify_desktop_binding' else tool_name]
    assert json.loads(content.text) == {'reached': True}
    handler.assert_called_once()


def test_mcp_upgrade_reaches_launcher(tmp_path, monkeypatch):
    launcher = str(tmp_path / 'aiws')
    monkeypatch.setenv('AIWS_LAUNCHER', launcher)
    response = SimpleNamespace(stdout='{"ok": true}')
    with patch.object(mcp_server.subprocess, 'run', return_value=response) as run:
        content, = asyncio.run(mcp_server.server.call_tool('upgrade_core', {}))

    assert json.loads(content.text) == {'ok': True}
    run.assert_called_once_with([launcher, 'upgrade'], capture_output=True,
                                encoding='utf-8', timeout=900)


def test_unknown_operation_preserves_error(tmp_path):
    Workspace(tmp_path).init()

    with pytest.raises(Error, match='^Unknown operation$') as error:
        Service(tmp_path).call('unsupported_operation', {})

    assert error.value.code == 'INVALID_ARGUMENT'
