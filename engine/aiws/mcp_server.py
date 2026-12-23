"""Zero-conflict in-process MCP server for AI WorkSpace v2."""
from __future__ import annotations

import argparse
from functools import wraps
import json
import os
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import TextContent, ToolAnnotations

from .core import Error
from .platform_runtime import configure_utf8_stdio
from .service import Service

INSTRUCTIONS = (
    'On the first project request, call workspace_context to resolve the project or task '
    'and get its real directory paths. Local Agents may read and edit normal text, code, or '
    'Office files directly inside the task work directory returned by workspace_context; '
    'sandboxed clients without local file access use workspace_write_file and workspace_file_op. '
    'Use search_documents and read_document for rich formats (PDF, DOCX, XLSX, HTML) and '
    'cross-project source lookup. Save progress checkpoints with manage_task, record durable '
    'facts/decisions/templates with manage_memory, publish user-confirmed deliverables with '
    'publish_deliverable, and optionally sync to Feishu Bitable with sync_feishu.'
)


def invoke(operation: str, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an MCP tool directly in-process to the workspace Service."""
    workspace = os.environ.get('AIWS_WORKSPACE')
    if not workspace:
        return {'ok': False, 'error': {'code': 'ENTRY_UNAVAILABLE', 'message': 'AIWS_WORKSPACE is not set'}}
    try:
        service = Service(workspace, legacy_output=os.environ.get('AIWS_MCP_LEGACY_OUTPUT') == '1')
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
        for field in ('feishu_record_id', 'feishu_synced_hash', 'feishu_synced_at'):
            if not row.get(field):
                row.pop(field, None)
    if 'directories' in result:
        result['directories'] = {'abs': result['directories']['abs']}


def build_server(
    *,
    with_fs: bool = False,
    host: str = '127.0.0.1',
    port: int = 8000,
    streamable_http_path: str = '/mcp',
    stateless_http: bool = True,
) -> FastMCP:
    """Create the FastMCP server exposing 8 domain tools (plus 2 FS tools when with_fs=True)."""
    app = FastMCP(
        'AI WorkSpace',
        instructions=INSTRUCTIONS,
        host=host,
        port=port,
        streamable_http_path=streamable_http_path,
        stateless_http=stateless_http,
    )

    def tool(*, annotations: ToolAnnotations):
        if os.environ.get('AIWS_MCP_LEGACY_OUTPUT') == '1':
            return app.tool(annotations=annotations)

        def register(fn):
            @app.tool(annotations=annotations, structured_output=False)
            @wraps(fn)
            def compact(*args, **kwargs):
                payload = fn(*args, **kwargs)
                if payload['ok']:
                    _compact_result(fn.__name__, payload['result'])
                return TextContent(type='text', text=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))

            return compact

        return register

    @tool(annotations=ToolAnnotations(destructiveHint=False))
    def workspace_context(
        project: str | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        query: str = '',
        limit: int = 20,
    ) -> dict[str, Any]:
        """Resolve project/task context, active tasks, changed files since checkpoint, memory index, and real folder paths."""
        return invoke(
            'workspace_context',
            {'project': project, 'task_id': task_id, 'session_id': session_id, 'query': query, 'limit': limit},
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
        status: Literal['new', 'in_progress', 'review', 'blocked', 'completed', 'cancelled', 'active', 'all'] | None = None,
        working_on: str | None = None,
        resume_note: str | None = None,
        primary_draft: str | None = None,
        completed: list[str] | None = None,
        append_completed: list[str] | None = None,
        next_steps: list[str] | None = None,
        open_issues: list[str] | None = None,
        decisions: list[str] | None = None,
        acceptance: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        agent: str | None = None,
        session_id: str | None = None,
        query: str = '',
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Create, update/checkpoint, inspect, or list tasks with disk-backed file snapshots."""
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
        return invoke('manage_task', args)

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
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Publish a confirmed task deliverable (archiving prior versions), record client sends, or list publications."""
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
    parsed = parser.parse_args(argv)
    if not (1 <= parsed.port <= 65535):
        parser.error('--port must be between 1 and 65535')
    if not parsed.path.startswith('/'):
        parser.error('--path must start with /')
    return parsed


def main(argv: list[str] | None = None) -> None:
    configure_utf8_stdio()
    parsed = parse_args(argv)
    build_server(
        with_fs=parsed.with_fs,
        host=parsed.host,
        port=parsed.port,
        streamable_http_path=parsed.path,
        stateless_http=not parsed.stateful_http,
    ).run(transport=parsed.transport)
