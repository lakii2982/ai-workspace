"""Command-line interface for AI WorkSpace v2."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import runpy
import sys
import traceback

from .core import Error
from .platform_runtime import configure_utf8_stdio, resolve_path
from .service import Service


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='aiws', description='Local AI WorkSpace v2 CLI')
    parser.add_argument('--workspace', default=os.environ.get('AIWS_WORKSPACE'))
    parser.add_argument('--actor-file', help='Bot JSON file with id and optional name')
    parser.add_argument('--actor-id', help='Task registration ID')
    parser.add_argument('--actor-name', help='Task registration display name')
    parser.add_argument('--debug', action='store_true', help='Print traceback to stderr on failure')
    parser.add_argument('--fast', action='store_true', help='Skip snapshot rehashing in doctor')
    parser.add_argument('--metadata-only', action='store_true', help='Only archive metadata in backup')
    parser.add_argument(
        'command',
        choices=['init', 'migrate', 'doctor', 'backup', 'restore', 'project', 'task', 'job', 'search', 'feishu', 'call'],
    )
    parser.add_argument('action', nargs='?')
    parser.add_argument('--name')
    parser.add_argument('--title')
    parser.add_argument('--query')
    parser.add_argument('--project')
    parser.add_argument('--public', action='store_true')
    parser.add_argument('--drafts', action='store_true')
    parser.add_argument('--direction', choices=['push', 'pull', 'both'], default='both')
    parser.add_argument('--params', default='{}', help='JSON operation arguments (or - for stdin)')
    return parser


def _resolve_command(parsed: argparse.Namespace, args: dict) -> tuple[str | None, dict]:
    cmd = parsed.command
    action = parsed.action
    if cmd in ('init', 'migrate', 'backup', 'restore'):
        if parsed.metadata_only:
            if cmd != 'backup':
                raise Error('INVALID_ARGUMENT', '--metadata-only is only supported for backup')
            args['metadata_only'] = True
        return cmd, args
    if cmd == 'doctor':
        if parsed.fast:
            args['fast'] = True
        return 'doctor', args
    if parsed.fast:
        raise Error('INVALID_ARGUMENT', '--fast is only supported for doctor')
    if parsed.metadata_only:
        raise Error('INVALID_ARGUMENT', '--metadata-only is only supported for backup')
    if cmd == 'call':
        return action, args
    if cmd == 'project':
        if action not in ('create', 'list', 'get', 'update'):
            raise Error('INVALID_ARGUMENT', 'project action must be create, list, get, or update')
        args['action'] = action
        if parsed.name is not None:
            args['name'] = parsed.name
        if parsed.query is not None:
            args['query'] = parsed.query
        if parsed.project is not None:
            args['project_id'] = parsed.project
        return 'manage_project', args
    if cmd in ('task', 'job'):
        if action not in ('create', 'list', 'get', 'update'):
            raise Error('INVALID_ARGUMENT', f'{cmd} action must be create, list, get, or update')
        args['action'] = action
        if parsed.project is not None:
            args['project_id'] = parsed.project
        if parsed.title is not None:
            args['title'] = parsed.title
        if parsed.query is not None:
            args['query'] = parsed.query
        return 'manage_task', args
    if cmd == 'search':
        if parsed.query is not None:
            args['query'] = parsed.query
        if parsed.project is not None:
            args['project_id'] = parsed.project
        if parsed.public:
            args['include_public'] = True
        if parsed.drafts:
            args['include_drafts'] = True
        return 'search_documents', args
    if cmd == 'feishu':
        if action not in ('status', 'configure', 'push', 'pull', 'sync'):
            raise Error('INVALID_ARGUMENT', 'feishu action must be status, configure, push, pull, or sync')
        args['action'] = parsed.direction if action == 'sync' else action
        return 'sync_feishu', args
    return None, args


def _legacy_activation(parsed: argparse.Namespace, params: dict) -> dict | None:
    """Recognize the four verification calls made by the installed v1 bootstrap."""
    if os.environ.get('AIWS_INTERNAL_CANDIDATE_VERIFY') == '1' or parsed.fast or parsed.metadata_only:
        return None
    if parsed.command in ('doctor', 'init') and parsed.action is None and not params:
        operation = (parsed.command,)
    elif parsed.command == 'job' and parsed.action == 'list' and params == {'limit': 1, 'status': None}:
        operation = ('job', 'list', '--params', json.dumps(params))
    elif (parsed.command == 'job' and parsed.action == 'resume' and set(params) == {'jid'}
          and isinstance(params['jid'], str) and re.fullmatch(r'JOB-[0-9]+', params['jid'])):
        operation = ('job', 'resume', '--params', json.dumps(params))
    else:
        return None
    release = Path(__file__).resolve().parents[2]
    if release.parent.name != '.aiws-releases':
        return None
    from .migration import legacy_activation_record

    workspace = resolve_path(Path(parsed.workspace).expanduser())
    record = legacy_activation_record(workspace, release)
    if not record:
        return None
    upgrade = runpy.run_path(str(release / 'engine/upgrade.py'))
    return upgrade['legacy_activation_command'](release, workspace, record, operation)


def main(argv: list[str] | None = None) -> None:
    configure_utf8_stdio()
    parser = _parser()
    parsed = parser.parse_args(argv)
    try:
        if not parsed.workspace:
            raise Error('NOT_FOUND', 'Specify --workspace or AIWS_WORKSPACE')
        raw = sys.stdin.read() if parsed.params == '-' else parsed.params
        args = json.loads(raw)
        if not isinstance(args, dict):
            raise Error('INVALID_ARGUMENT', 'params must be a JSON object')
        result = _legacy_activation(parsed, args)
        if result is None:
            op, payload = _resolve_command(parsed, args)
            if not op:
                raise Error('INVALID_ARGUMENT', 'Operation name is required')
            service = Service(parsed.workspace, actor_file=parsed.actor_file, actor_id=parsed.actor_id,
                              actor_name=parsed.actor_name)
            result = service.call(op, payload)
        print(json.dumps({'ok': True, 'result': result}, ensure_ascii=False, indent=2))
    except Error as exc:
        if parsed.debug:
            traceback.print_exc()
        print(json.dumps({'ok': False, 'error': {'code': exc.code, 'message': exc.message}}, ensure_ascii=False))
        raise SystemExit(1)
    except (TypeError, ValueError) as exc:
        if parsed.debug:
            traceback.print_exc()
        print(json.dumps({'ok': False, 'error': {'code': 'INVALID_ARGUMENT', 'message': str(exc)}}, ensure_ascii=False))
        raise SystemExit(1)
    except Exception as exc:
        if parsed.debug:
            traceback.print_exc()
        print(
            json.dumps(
                {'ok': False, 'error': {'code': 'INTERNAL_ERROR', 'message': f'{type(exc).__name__}: {exc}'}},
                ensure_ascii=False,
            )
        )
        raise SystemExit(1)
