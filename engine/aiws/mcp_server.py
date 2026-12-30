"""Zero-conflict in-process MCP server for AI WorkSpace v2."""
from __future__ import annotations

import argparse
from functools import wraps
import hmac
import ipaddress
import json
import os
import queue
import sys
import threading
from typing import Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, ToolAnnotations
from starlette.responses import Response

from .core import Error
from .platform_runtime import configure_utf8_stdio
from .service import Service, actor_defaults

INSTRUCTIONS = (
    'On the first project request, call workspace_context to resolve the project or task '
    'and get its real directory paths. Local Agents may read and edit normal text, code, or '
    'Office files directly inside the task work directory returned by workspace_context; '
    'sandboxed clients without local file access use workspace_write_file and workspace_file_op. '
    'Use search_documents and read_document for rich formats (PDF, DOCX, XLSX, HTML) and '
    'cross-project source lookup. Save progress checkpoints with manage_task, record durable '
    'facts/decisions/templates with manage_memory, publish user-confirmed deliverables with '
    'publish_deliverable, and optionally sync to Feishu Bitable with sync_feishu. Read project_card on '
    'create/resume. When relevant, ask briefly about pending_confirm without blocking new work. '
    'Silence never confirms tentative decisions.'
)


def invoke(operation: str, args: dict[str, Any], actor_options: dict | None = None) -> dict[str, Any]:
    """Dispatch an MCP tool directly in-process to the workspace Service."""
    workspace = os.environ.get('AIWS_WORKSPACE')
    if not workspace:
        return {'ok': False, 'error': {'code': 'ENTRY_UNAVAILABLE', 'message': 'AIWS_WORKSPACE is not set'}}
    try:
        service = Service(workspace, legacy_output=os.environ.get('AIWS_MCP_LEGACY_OUTPUT') == '1',
                          **(actor_options or {}))
        return {'ok': True, 'result': service.call(operation, args)}
    except Error as exc:
        return {'ok': False, 'error': {'code': exc.code, 'message': exc.message}}
    except (TypeError, ValueError) as exc:
        return {'ok': False, 'error': {'code': 'INVALID_ARGUMENT', 'message': str(exc)}}
    except Exception as exc:
        return {'ok': False, 'error': {'code': 'INTERNAL_ERROR', 'message': f'{type(exc).__name__}: {exc}'}}


def _compact_result(operation: str, result: dict) -> None:
    """Trim only known response objects, never arbitrary task metadata or sync payloads."""
    if operation not in ('workspace_context', 'manage_project', 'manage_task'):
        return
    rows = [result]
    for field in ('project', 'task'):
        if field in result:
            rows.append(result[field])
    for field in ('projects', 'tasks', 'items'):
        rows.extend(result.get(field, ()))
    for row in rows:
        row.pop('name_key', None)
        for field in ('registered_by_id', 'registered_by_name'):
            if row.get(field) is None:
                row.pop(field, None)
        for field in ('feishu_record_id', 'feishu_synced_hash', 'feishu_synced_at'):
            if not row.get(field):
                row.pop(field, None)
    if 'directories' in result:
        result['directories'] = {'abs': result['directories']['abs']}
    creating = operation == 'manage_task' and 'project' in result and 'task' in result
    if operation in ('workspace_context', 'manage_task'):
        for row in rows[1:]:
            for key in ('aliases', 'goal', 'status_note', 'owner', 'working_on', 'resume_note',
                        'primary_draft', 'completed', 'next_steps', 'open_issues', 'decisions',
                        'acceptance', 'metadata'):
                if key in row and not row[key]:
                    del row[key]
    if creating:
        task = result['task']
        if task.get('updated_at') == task.get('created_at'):
            task.pop('updated_at', None)
        task.pop('directory_name', None)
        for key in ('project_dir', 'memory_dir'):
            result['directories']['abs'].pop(key, None)
        for key in ('created_at', 'updated_at', 'path'):
            result['project'].pop(key, None)
        if not any(result['files'].values()):
            del result['files']
    if 'project_card' in result:
        # Remove only complete duplicates from overview rows. Direct task reads retain their list.
        lines = set(result['project_card'].splitlines())
        for task in result.get('tasks', ()):
            if task.get('decisions') and all(
                any(f"- [{state}] [{task['task_id']}] {text}" in lines for state in ('confirmed', 'tentative'))
                for text in task['decisions']
            ):
                del task['decisions']
        sections = []
        for section in result['project_card'].strip().split('\n\n'):
            title, _, body = section.partition('\n')
            if body:
                lines = body.removeprefix('- ').replace('\n- ', '\n')
                sections.append(lines if not sections and title == '## 当前有效决策' else title[3:] + '\n' + lines)
        result['project_card'] = '\n\n'.join(sections)
        result['pending_confirm'] = [row['task_id'] for row in result['pending_confirm']]
        if not result.get('dormant_handed_off_count'):
            result.pop('dormant_handed_off_count', None)


def _loopback(host: str) -> bool:
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _BearerAuth:
    def __init__(self, app, token):
        self.app = app
        self.expected = b'Bearer ' + token.encode('ascii')

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            headers = [value for key, value in scope['headers'] if key.lower() == b'authorization']
            if len(headers) != 1 or not hmac.compare_digest(headers[0], self.expected):
                response = Response(status_code=401, headers={'WWW-Authenticate': 'Bearer'})
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)


class _WorkspaceServer(FastMCP):
    auth_token = ''
    active_tools = 0
    last_finished = 0.0

    def streamable_http_app(self):
        if not self.auth_token and not _loopback(self.settings.host):
            raise ValueError('Non-loopback HTTP requires an authentication token')
        app = super().streamable_http_app()
        if self.auth_token:
            app.add_middleware(_BearerAuth, token=self.auth_token)
        return app

    async def _idle_input(self, seconds):
        # The SDK's default stdin reader blocks in a worker until the host closes
        # its pipe. A daemon on a duplicate descriptor can stay blocked at exit
        # without holding Python's stdin lock. Bound read-ahead to one line.
        lines = queue.Queue(maxsize=1)

        def read_lines():
            try:
                with os.fdopen(os.dup(sys.stdin.fileno()), 'rb') as stream:
                    for line in stream:
                        lines.put(line)
            finally:
                lines.put(None)

        threading.Thread(target=read_lines, daemon=True).start()
        while True:
            deadline = anyio.current_time() + seconds
            while True:
                try:
                    remaining = max(0, deadline - anyio.current_time())
                    line = await anyio.to_thread.run_sync(lines.get, True, remaining)
                    break
                except queue.Empty:
                    deadline = (anyio.current_time() if self.active_tools else self.last_finished) + seconds
                    if deadline <= anyio.current_time():
                        return
            if line is None:
                return
            yield line.decode('utf-8')

    async def run_idle_stdio(self, seconds):
        # End the input stream like a normal EOF so MCP drains and closes.
        async with stdio_server(stdin=self._idle_input(seconds)) as (reader, writer):
            server = self._mcp_server
            await server.run(reader, writer, server.create_initialization_options())


def build_server(
    *,
    with_fs: bool = False,
    host: str = '127.0.0.1',
    port: int = 8000,
    streamable_http_path: str = '/mcp',
    stateless_http: bool = True,
    auth_token: str = '',
    actor_file: str | None = None,
    actor_id: str | None = None,
    actor_name: str | None = None,
) -> _WorkspaceServer:
    """Create the FastMCP server exposing 8 domain tools (plus 2 FS tools when with_fs=True)."""
    app = _WorkspaceServer(
        'AI WorkSpace',
        instructions=INSTRUCTIONS,
        host=host,
        port=port,
        streamable_http_path=streamable_http_path,
        stateless_http=stateless_http,
    )

    app.auth_token = auth_token
    actor_id, actor_name = actor_defaults(actor_id, actor_name)
    actor_options = dict(actor_file=actor_file, actor_id=actor_id, actor_name=actor_name)
    legacy = os.environ.get('AIWS_MCP_LEGACY_OUTPUT') == '1'

    def tool(*, annotations: ToolAnnotations):
        def register(fn):
            def dispatch(*args, **kwargs):
                payload = fn(*args, **kwargs)
                if legacy:
                    return payload
                if payload['ok']:
                    _compact_result(fn.__name__, payload['result'])
                return TextContent(type='text', text=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))

            @app.tool(annotations=annotations, structured_output=None if legacy else False)
            @wraps(fn)
            async def run(*args, **kwargs):
                app.active_tools += 1
                try:
                    return await anyio.to_thread.run_sync(lambda: dispatch(*args, **kwargs))
                finally:
                    app.active_tools -= 1
                    app.last_finished = anyio.current_time()

            return run

        return register

    @tool(annotations=ToolAnnotations(destructiveHint=False))
    def workspace_context(
        project: str | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        query: str = '',
        limit: int = 20,
        include_dormant: bool = False,
    ) -> dict[str, Any]:
        """Resolve project/task context, active tasks, changed files since checkpoint, memory index, and real folder paths."""
        return invoke(
            'workspace_context',
            {'project': project, 'task_id': task_id, 'session_id': session_id, 'query': query, 'limit': limit,
             'include_dormant': include_dormant},
            actor_options,
        )

    @tool(annotations=ToolAnnotations(destructiveHint=False))
    def manage_project(
        action: Literal['create', 'update', 'get', 'list'],
        project_id: str | None = None,
        name: str | None = None,
        aliases: list[str] | None = None,
        goal: str | None = None,
        status: Literal['new', 'active', 'paused', 'completed', 'archived'] | None = None,
        status_note: str | None = None,
        owner: str | None = None,
        query: str = '',
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Create, update, inspect, or list projects with NFC+case-folded uniqueness checks."""
        return invoke(
            'manage_project',
            {
                'action': action,
                'project_id': project_id,
                'name': name,
                'aliases': aliases,
                'goal': goal,
                'status': status,
                'status_note': status_note,
                'owner': owner,
                'query': query,
                'limit': limit,
                'offset': offset,
            },
        )

    @tool(annotations=ToolAnnotations(destructiveHint=False))
    def manage_task(
        action: Literal['create', 'update', 'get', 'list'],
        project_id: str | None = None,
        task_id: str | None = None,
        title: str | None = None,
        goal: str | None = None,
        status: Literal['new', 'in_progress', 'review', 'blocked', 'handed_off', 'completed', 'cancelled', 'active', 'all'] | None = None,
        working_on: str | None = None,
        resume_note: str | None = None,
        primary_draft: str | None = None,
        completed: list[str] | None = None,
        append_completed: list[str] | None = None,
        next_steps: list[str] | None = None,
        open_issues: list[str] | None = None,
        decisions: list[str | dict[str, str]] | None = None,
        handoff_note: str | None = None,
        confirm_handoff: bool = False,
        confirm_decisions: list[str] | None = None,
        include_dormant: bool = False,
        acceptance: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        agent: str | None = None,
        session_id: str | None = None,
        query: str = '',
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Create, inspect, list or update tasks. On update, decisions are strings or {text, confidence?, section?, replaces?}.
        Tentative by default. Only for approved changes, set replaces to the exact old text.
        Use handed_off for feedback. confirm_decisions accepts exact texts for partial approval.
        confirm_handoff closes and confirms all. On create, include_dormant explicitly recalls sleeping decisions.
        """
        args: dict[str, Any] = {
            'action': action,
            'project_id': project_id,
            'task_id': task_id,
            'title': title,
            'goal': goal,
            'working_on': working_on,
            'resume_note': resume_note,
            'primary_draft': primary_draft,
            'completed': completed,
            'append_completed': append_completed,
            'next_steps': next_steps,
            'open_issues': open_issues,
            'decisions': decisions,
            'handoff_note': handoff_note,
            'confirm_handoff': confirm_handoff,
            'confirm_decisions': confirm_decisions,
            'include_dormant': include_dormant,
            'acceptance': acceptance,
            'metadata': metadata,
            'agent': agent,
            'session_id': session_id,
            'query': query,
            'limit': limit,
            'offset': offset,
        }
        if status is not None:
            args['status'] = status
        return invoke('manage_task', args, actor_options)

    @tool(annotations=ToolAnnotations(destructiveHint=True))
    def manage_memory(
        action: Literal['list', 'read', 'save', 'delete'],
        project_id: str | None = None,
        name: str | None = None,
        content: str | None = None,
        kind: Literal['fact', 'decision', 'preference', 'template'] | None = None,
        summary: str | None = None,
        source: str | None = None,
        scope: Literal['project', 'workspace'] | None = None,
        query: str = '',
        limit: int = 50,
        offset: int = 0,
        pinned: bool | None = None,
        status: Literal['active', 'archived'] | None = None,
        supersedes: list[str] | None = None,
        expected_hash: str | None = None,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        """List/search (query), read, save or archive memories/templates. Use a slug or listed id as name."""
        return invoke(
            'manage_memory',
            {
                'action': action,
                'project_id': project_id,
                'name': name,
                'content': content,
                'kind': kind,
                'summary': summary,
                'source': source,
                'scope': scope,
                'pinned': pinned,
                'status': status,
                'supersedes': supersedes,
                'expected_hash': expected_hash,
                'include_archived': include_archived,
                'query': query,
                'limit': limit,
                'offset': offset,
            },
        )

    @tool(annotations=ToolAnnotations(destructiveHint=False))
    def publish_deliverable(
        action: Literal['publish', 'record_sent', 'list'],
        project_id: str,
        task_id: str | None = None,
        source: str | None = None,
        name: str | None = None,
        note: str = '',
        sent_to: str = '',
        pub_id: str | None = None,
        decisions: list[str | dict[str, str]] | None = None,
        handoff_note: str | None = None,
        confirm_handoff: bool = False,
        confirm_decisions: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Publish approved files, record sends or list. Supply decisions (strings or {text, confidence?, section?, replaces?})
        or handoff_note to mark handed_off. Use replaces only for approved changes, with the exact old text.
        Only explicit confirm_handoff closes and confirms all task decisions.
        """
        return invoke(
            'publish_deliverable',
            {
                'action': action,
                'project_id': project_id,
                'task_id': task_id,
                'source': source,
                'name': name,
                'note': note,
                'sent_to': sent_to,
                'pub_id': pub_id,
                'decisions': decisions,
                'handoff_note': handoff_note,
                'confirm_handoff': confirm_handoff,
                'confirm_decisions': confirm_decisions,
                'limit': limit,
                'offset': offset,
            },
        )

    @tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    def search_documents(
        query: str,
        project_id: str | None = None,
        include_public: bool = False,
        include_drafts: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Incrementally index and search DOCX, XLSX, PDF, HTML, Markdown, and TXT documents (with CJK 1-2 char support)."""
        return invoke(
            'search_documents',
            {
                'query': query,
                'project_id': project_id,
                'include_public': include_public,
                'include_drafts': include_drafts,
                'limit': limit,
                'offset': offset,
            },
        )

    @tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    def read_document(
        path: str,
        project_id: str | None = None,
        start: int = 1,
        count: int = 100,
        sheet: str | None = None,
        compare_to: str | None = None,
        max_chars: int = 32000,
    ) -> dict[str, Any]:
        """Read bounded chunks from PDF, DOCX, XLSX, HTML, Markdown, or TXT files, optionally diffing against an archived copy."""
        return invoke(
            'read_document',
            {
                'path': path,
                'project_id': project_id,
                'start': start,
                'count': count,
                'sheet': sheet,
                'compare_to': compare_to,
                'max_chars': max_chars,
            },
        )

    @tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=True))
    def sync_feishu(
        action: Literal['status', 'configure', 'push', 'pull', 'both'] = 'status',
        base_token: str | None = None,
        projects_table: str | None = None,
        jobs_table: str | None = None,
        auto_push: bool = False,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Check status, configure, push, pull, or two-way sync projects and tasks with Feishu Bitable."""
        return invoke(
            'sync_feishu',
            {
                'action': action,
                'base_token': base_token,
                'projects_table': projects_table,
                'jobs_table': jobs_table,
                'auto_push': auto_push,
                'timeout': timeout,
            },
        )

    if with_fs:
        @tool(annotations=ToolAnnotations(destructiveHint=False))
        def workspace_write_file(
            project_id: str,
            path: str,
            content: str | None = None,
            content_base64: str | None = None,
            task_id: str | None = None,
            expected_hash: str | None = None,
        ) -> dict[str, Any]:
            """Write text or base64 bytes into project sources or task work folders, archiving overwritten files."""
            return invoke(
                'workspace_write_file',
                {
                    'project_id': project_id,
                    'path': path,
                    'content': content,
                    'content_base64': content_base64,
                    'task_id': task_id,
                    'expected_hash': expected_hash,
                },
            )

        @tool(annotations=ToolAnnotations(destructiveHint=False))
        def workspace_file_op(
            action: Literal['list', 'move', 'delete'],
            project_id: str,
            path: str = '',
            destination: str | None = None,
            task_id: str | None = None,
            limit: int = 100,
            offset: int = 0,
        ) -> dict[str, Any]:
            """List, move, or soft-delete (archive to .history) files in project sources or task work folders."""
            return invoke(
                'workspace_file_op',
                {
                    'action': action,
                    'project_id': project_id,
                    'path': path,
                    'destination': destination,
                    'task_id': task_id,
                    'limit': limit,
                    'offset': offset,
                },
            )

    return app


server = build_server(with_fs=False)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='aiws-mcp', add_help=True)
    parser.add_argument('--actor-file', help='Bot JSON file with id and optional name')
    parser.add_argument('--actor-id', help='Task registration ID')
    parser.add_argument('--actor-name', help='Task registration display name')
    parser.add_argument(
        '--with-fs',
        action='store_true',
        default=os.environ.get('AIWS_MCP_WITH_FS') == '1',
        help='Expose sandboxed workspace_write_file and workspace_file_op tools',
    )
    parser.add_argument(
        '--transport',
        choices=('stdio', 'streamable-http'),
        default=os.environ.get('AIWS_MCP_TRANSPORT', 'stdio'),
        help='MCP transport mode (default: stdio)',
    )
    parser.add_argument(
        '--host',
        default=os.environ.get('AIWS_MCP_HOST', '127.0.0.1'),
        help='Bind host for streamable-http transport (default: 127.0.0.1)',
    )
    parser.add_argument(
        '--port',
        type=int,
        default=int(os.environ.get('AIWS_MCP_PORT', '8000')),
        help='Bind port for streamable-http transport (default: 8000)',
    )
    parser.add_argument(
        '--path',
        default=os.environ.get('AIWS_MCP_PATH', '/mcp'),
        help='HTTP endpoint path for streamable-http transport (default: /mcp)',
    )
    parser.add_argument(
        '--stateful-http',
        action='store_true',
        default=os.environ.get('AIWS_MCP_STATEFUL_HTTP') == '1',
        help='Use stateful HTTP sessions instead of stateless streamable-http (default: stateless)',
    )
    parser.add_argument('--auth-token', default=os.environ.get('AIWS_MCP_AUTH_TOKEN', ''),
                        help='HTTP bearer token (prefer AIWS_MCP_AUTH_TOKEN)')
    parsed = parser.parse_args(argv)
    parsed.idle_seconds = 0
    if parsed.transport == 'streamable-http':
        if not _loopback(parsed.host) and not parsed.auth_token:
            parser.error('Non-loopback HTTP requires --auth-token or AIWS_MCP_AUTH_TOKEN')
        if any(not 33 <= ord(char) <= 126 for char in parsed.auth_token):
            parser.error('HTTP bearer token must contain only visible ASCII characters')
    else:
        try:
            parsed.idle_seconds = float(os.environ.get('AIWS_MCP_IDLE_EXIT_SECONDS') or 0)
            if not 0 <= parsed.idle_seconds <= threading.TIMEOUT_MAX:
                raise ValueError
        except ValueError:
            parser.error('AIWS_MCP_IDLE_EXIT_SECONDS must be a finite non-negative timeout')
    if not (1 <= parsed.port <= 65535):
        parser.error('--port must be between 1 and 65535')
    if not parsed.path.startswith('/'):
        parser.error('--path must start with /')
    return parsed


def main(argv: list[str] | None = None) -> None:
    configure_utf8_stdio()
    parsed = parse_args(argv)
    app = build_server(
        with_fs=parsed.with_fs,
        host=parsed.host,
        port=parsed.port,
        streamable_http_path=parsed.path,
        stateless_http=not parsed.stateful_http,
        auth_token=parsed.auth_token,
        actor_file=parsed.actor_file, actor_id=parsed.actor_id, actor_name=parsed.actor_name,
    )
    if parsed.idle_seconds:
        anyio.run(app.run_idle_stdio, parsed.idle_seconds)
    else:
        app.run(transport=parsed.transport)
