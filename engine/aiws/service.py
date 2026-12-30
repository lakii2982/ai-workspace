"""Unified v2 application service shared by CLI, MCP, and installer."""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
from pathlib import Path
from typing import Any

from .core import Error, Workspace, load_json
from .platform_runtime import read_utf8

_log = logging.getLogger(__name__)


def actor_defaults(actor_id, actor_name):
    """Capture process defaults for one service or server instance."""
    return (os.getenv('AIWS_ACTOR_ID', '') if actor_id is None else actor_id,
            os.getenv('AIWS_ACTOR_NAME', '') if actor_name is None else actor_name)


def _require(args: dict[str, Any], *keys: str) -> None:
    for key in keys:
        if key not in args or args[key] is None:
            raise Error('INVALID_ARGUMENT', f'Missing required argument: {key}')


def _opt_str(args: dict[str, Any], key: str, default: str) -> str:
    value = args.get(key)
    return default if value is None else value


def _opt_int(args: dict[str, Any], key: str, default: int) -> int:
    value = args.get(key)
    return default if value is None else value


def _opt_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key)
    if value is None:
        return default
    if type(value) is not bool:
        raise Error('INVALID_ARGUMENT', f'{key} must be a boolean')
    return value


def _maybe_push_feishu(workspace: Workspace, entity: str, identity: str) -> str | None:
    from .feishu_sync import FeishuSync

    syncer = FeishuSync(workspace)
    if not syncer.auto_push_enabled():
        return None
    return syncer.best_effort_push_entity(entity, identity)


class Service:
    """Stateless per-request service dispatcher for AIWS v2."""

    def __init__(self, root, *, legacy_output=False, actor_file=None, actor_id=None, actor_name=None):
        self.legacy_output = legacy_output
        self.w = Workspace(root)
        self.actor_file = actor_file
        self.actor_id, self.actor_name = actor_defaults(actor_id, actor_name)

    def _current_actor(self) -> dict[str, str] | None:
        actor_id, actor_name = self.actor_id.strip(), self.actor_name.strip()
        if self.actor_file is not None:
            try:
                path = Path(self.actor_file)
                if not path.is_file():
                    raise ValueError('not a regular file')
                data = json.loads(read_utf8(path))
                if not isinstance(data, dict) or not isinstance(data.get('id'), str) or not data['id'].strip():
                    raise ValueError('missing or invalid id')
                actor_id = data['id'].strip()
                if ':' not in actor_id:
                    actor_id = 'orca:' + actor_id.lower()
                if isinstance(data.get('name'), str):
                    actor_name = data['name'].strip() or actor_name
                # JSON can contain lone surrogates that SQLite cannot store.
                (actor_id + actor_name).encode('utf-8')
            except (OSError, ValueError, RecursionError) as exc:
                _log.warning('Cannot load --actor-file %s (%s), continuing unbound', self.actor_file, exc)
                return None
        if not actor_id:
            _log.warning('No actor ID configured, continuing unbound')
            return None
        return {'id': actor_id, **({'name': actor_name} if actor_name else {})}

    def call(self, operation: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        if operation not in ('workspace_context', 'manage_task', 'publish_deliverable'):
            return self._dispatch(operation, args)
        from .handoff import committed_tasks

        result = {}
        with committed_tasks() as changed:
            try:
                result = self._dispatch(operation, args)
            finally:
                # A recovery can commit even when the following action fails. Push outside the lock.
                for tid in sorted(changed):
                    warning = _maybe_push_feishu(self.w, 'task', tid)
                    if warning:
                        result['feishu_warning'] = warning
        return result

    def _dispatch(self, operation, args):
        if args is None:
            params: dict[str, Any] = {}
        elif isinstance(args, dict):
            params = dict(args)
        else:
            raise Error('INVALID_ARGUMENT', 'Operation arguments must be an object')

        w = self.w

        if operation == 'init':
            return w.init()

        if operation == 'restore':
            from .maintenance import Maintenance

            _require(params, 'archive', 'destination')
            return Maintenance(w).restore(params['archive'], params['destination'])

        if operation == 'migrate':
            return self._migrate(w, params)

        w.ensure_ready()

        if operation == 'doctor':
            from .maintenance import Maintenance

            return Maintenance(w).doctor(fast=_opt_bool(params, 'fast', False))

        if operation == 'backup':
            from .maintenance import Maintenance

            return Maintenance(w).backup(metadata_only=_opt_bool(params, 'metadata_only', False))

        if operation == 'workspace_context':
            from .tasks import Tasks

            return Tasks(w, actor=self._current_actor()).workspace_context(
                legacy_output=self.legacy_output,
                include_dormant=_opt_bool(params, 'include_dormant', False),
                project=params.get('project'),
                task_id=params.get('task_id'),
                session_id=params.get('session_id'),
                query=_opt_str(params, 'query', ''),
                limit=_opt_int(params, 'limit', 20),
            )

        if operation == 'manage_project':
            return self._manage_project(w, params)

        if operation == 'manage_task':
            return self._manage_task(w, params)

        if operation == 'manage_memory':
            return self._manage_memory(w, params)

        if operation == 'publish_deliverable':
            return self._publish_deliverable(w, params)

        if operation == 'search_documents':
            from .retrieval import Retrieval

            _require(params, 'query')
            return Retrieval(w).search(
                query=params['query'],
                project_id=params.get('project_id'),
                include_public=_opt_bool(params, 'include_public', False),
                include_drafts=_opt_bool(params, 'include_drafts', False),
                limit=_opt_int(params, 'limit', 20),
                offset=_opt_int(params, 'offset', 0),
            )

        if operation == 'read_document':
            from .retrieval import Retrieval

            _require(params, 'path')
            return Retrieval(w).read_document(
                path=params['path'],
                project_id=params.get('project_id'),
                start=_opt_int(params, 'start', 1),
                count=_opt_int(params, 'count', 100),
                sheet=params.get('sheet'),
                compare_to=params.get('compare_to'),
                max_chars=_opt_int(params, 'max_chars', 32000),
            )

        if operation == 'sync_feishu':
            return self._sync_feishu(w, params)

        if operation == 'workspace_write_file':
            return self._write_file(w, params)

        if operation == 'workspace_file_op':
            return self._file_op(w, params)

        raise Error('INVALID_ARGUMENT', f'Unknown operation: {operation}')

    @staticmethod
    def _migrate(w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .migration import Migration

        config_path = w.path('.workspace/config.json')
        if not config_path.exists():
            raise Error('NOT_FOUND', 'Workspace not initialized; run init first')
        with w.lock('workspace'):
            config = load_json(config_path)
            version = config.get('schema_version')
            if version == 2:
                return {'migrated': False, 'schema_version': 2}
            if version != 1:
                raise Error('SCHEMA_UNSUPPORTED', f'Unsupported workspace schema_version: {version}')
            deadline = params.get('deadline_seconds', 120)
            report = Migration(w).migrate_v1_to_v2(
                feishu_runner=params.get('feishu_runner'),
                deadline_seconds=deadline if deadline is not None else 120,
            )
            return {'migrated': True, 'schema_version': 2, 'report': report}

    @staticmethod
    def _manage_project(w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .projects import Projects

        action = params.get('action')
        projects = Projects(w)
        if action == 'list':
            return projects.list(
                query=_opt_str(params, 'query', ''),
                status=params.get('status'),
                limit=_opt_int(params, 'limit', 20),
                offset=_opt_int(params, 'offset', 0),
            )
        if action == 'get':
            _require(params, 'project_id')
            return projects.get(params['project_id'])
        if action == 'create':
            _require(params, 'name')
            result = projects.create(
                name=params['name'],
                aliases=params.get('aliases'),
                goal=_opt_str(params, 'goal', ''),
                owner=_opt_str(params, 'owner', ''),
                status=_opt_str(params, 'status', 'active'),
            )
            warning = _maybe_push_feishu(w, 'project', result['project_id'])
            if warning:
                result['feishu_warning'] = warning
            return result
        if action == 'update':
            _require(params, 'project_id')
            result = projects.update(
                project_id=params['project_id'],
                name=params.get('name'),
                aliases=params.get('aliases'),
                goal=params.get('goal'),
                status=params.get('status'),
                status_note=params.get('status_note'),
                owner=params.get('owner'),
            )
            warning = _maybe_push_feishu(w, 'project', result['project_id'])
            if warning:
                result['feishu_warning'] = warning
            return result
        raise Error('INVALID_ARGUMENT', 'manage_project action must be create, update, get, or list')

    def _manage_task(self, w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .tasks import Tasks

        action = params.get('action')
        tasks = Tasks(w, actor=self._current_actor() if action == 'create' else None)
        if action == 'list':
            return tasks.list(
                project_id=params.get('project_id'),
                query=_opt_str(params, 'query', ''),
                status=params['status'] if 'status' in params else 'active',
                limit=_opt_int(params, 'limit', 20),
                offset=_opt_int(params, 'offset', 0),
            )
        if action == 'get':
            _require(params, 'task_id')
            return tasks.get(params['task_id'], project_id=params.get('project_id'))
        if action == 'create':
            _require(params, 'project_id', 'title')
            result = tasks.create(
                include_dormant=_opt_bool(params, 'include_dormant', False),
                project_id=params['project_id'],
                title=params['title'],
                goal=_opt_str(params, 'goal', ''),
                status=_opt_str(params, 'status', 'in_progress'),
                acceptance=params.get('acceptance'),
                next_steps=params.get('next_steps'),
                metadata=params.get('metadata'),
                agent=_opt_str(params, 'agent', 'agent'),
                session_id=params.get('session_id'),
            )
            warning = _maybe_push_feishu(w, 'task', result['task']['task_id'])
            if warning:
                result['feishu_warning'] = warning
            return result
        if action == 'update':
            _require(params, 'task_id')
            return tasks.update(
                task_id=params['task_id'],
                project_id=params.get('project_id'),
                title=params.get('title'),
                goal=params.get('goal'),
                status=params.get('status'),
                working_on=params.get('working_on'),
                resume_note=params.get('resume_note'),
                primary_draft=params.get('primary_draft'),
                completed=params.get('completed'),
                append_completed=params.get('append_completed'),
                next_steps=params.get('next_steps'),
                open_issues=params.get('open_issues'),
                decisions=params.get('decisions'),
                handoff_note=params.get('handoff_note'),
                confirm_handoff=_opt_bool(params, 'confirm_handoff', False),
                confirm_decisions=params.get('confirm_decisions'),
                acceptance=params.get('acceptance'),
                metadata=params.get('metadata'),
                agent=params.get('agent'),
                session_id=params.get('session_id'),
            )
        raise Error('INVALID_ARGUMENT', 'manage_task action must be create, update, get, or list')

    @staticmethod
    def _manage_memory(w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .memories import Memories

        action = params.get('action')
        project_id = params.get('project_id')
        kind = params.get('kind')
        scope = params.get('scope')
        if scope is None:
            scope = 'workspace' if (project_id is None and kind == 'template') else 'project'
        memories = Memories(w)
        if action == 'list':
            return memories.list(
                project_id=project_id,
                scope=scope,
                include_archived=_opt_bool(params, 'include_archived', False),
                kind=kind,
                query=_opt_str(params, 'query', ''),
                limit=_opt_int(params, 'limit', 50),
                offset=_opt_int(params, 'offset', 0),
            )
        if action == 'read':
            _require(params, 'name')
            return memories.read(params['name'], project_id=project_id, scope=scope, kind=kind,
                                 include_archived=_opt_bool(params, 'include_archived', False))
        if action == 'save':
            _require(params, 'name', 'content')
            return memories.save(
                params['name'],
                params['content'],
                kind=kind,
                summary=params.get('summary'),
                source=params.get('source'),
                pinned=params.get('pinned'),
                status=params.get('status'),
                supersedes=params.get('supersedes'),
                expected_hash=params.get('expected_hash'),
                project_id=project_id,
                scope=scope,
            )
        if action == 'delete':
            _require(params, 'name')
            return memories.delete(params['name'], project_id=project_id, scope=scope, kind=kind,
                                   expected_hash=params.get('expected_hash'))
        raise Error('INVALID_ARGUMENT', 'manage_memory action must be list, read, save, or delete')

    @staticmethod
    def _publish_deliverable(w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .files import Files

        action = params.get('action')
        files = Files(w)
        if action == 'publish':
            _require(params, 'project_id', 'task_id', 'source')
            return files.publish(
                project_id=params['project_id'],
                task_id=params['task_id'],
                source=params['source'],
                name=params.get('name'),
                note=_opt_str(params, 'note', ''),
                sent_to=_opt_str(params, 'sent_to', ''),
                decisions=params.get('decisions'),
                handoff_note=params.get('handoff_note'),
                confirm_handoff=_opt_bool(params, 'confirm_handoff', False),
                confirm_decisions=params.get('confirm_decisions'),
            )
        if action == 'record_sent':
            _require(params, 'project_id')
            return files.record_sent(
                project_id=params['project_id'],
                pub_id=params.get('pub_id'),
                name=params.get('name'),
                sent_to=_opt_str(params, 'sent_to', ''),
                task_id=params.get('task_id'),
            )
        if action == 'list':
            _require(params, 'project_id')
            return files.list_publications(
                project_id=params['project_id'],
                task_id=params.get('task_id'),
                limit=_opt_int(params, 'limit', 20),
                offset=_opt_int(params, 'offset', 0),
            )
        raise Error('INVALID_ARGUMENT', 'publish_deliverable action must be publish, record_sent, or list')

    @staticmethod
    def _sync_feishu(w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .feishu_sync import FeishuSync

        action = params.get('action') or 'status'
        syncer = FeishuSync(w)
        timeout = params.get('timeout')
        budget = 60.0 if timeout is None else float(timeout)
        if action == 'status':
            return syncer.status()
        if action == 'configure':
            _require(params, 'base_token', 'projects_table', 'jobs_table')
            return syncer.configure(
                base_token=params['base_token'],
                projects_table=params['projects_table'],
                jobs_table=params['jobs_table'],
                auto_push=_opt_bool(params, 'auto_push', False),
            )
        if action in ('push', 'pull', 'both'):
            return syncer.sync(direction=action, timeout=budget)
        raise Error('INVALID_ARGUMENT', 'sync_feishu action must be status, configure, push, pull, or both')

    @staticmethod
    def _write_file(w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .files import Files

        _require(params, 'project_id', 'path')
        content = params.get('content')
        encoded = params.get('content_base64')
        if (content is not None) + (encoded is not None) != 1:
            raise Error('INVALID_ARGUMENT', 'Supply content or content_base64, exclusively')
        if content is not None:
            if not isinstance(content, str):
                raise Error('INVALID_ARGUMENT', 'content must be a string')
            raw = content.encode('utf-8')
        else:
            if not isinstance(encoded, str):
                raise Error('INVALID_ARGUMENT', 'content_base64 must be a string')
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise Error('INVALID_ARGUMENT', 'Invalid base64 content') from exc
        return Files(w).write_file(
            project_id=params['project_id'],
            path=params['path'],
            content_bytes=raw,
            task_id=params.get('task_id'),
            expected_hash=params.get('expected_hash'),
        )

    @staticmethod
    def _file_op(w: Workspace, params: dict[str, Any]) -> dict[str, Any]:
        from .files import Files

        action = params.get('action')
        _require(params, 'project_id')
        files = Files(w)
        if action == 'list':
            return files.list_dir(
                project_id=params['project_id'],
                path=_opt_str(params, 'path', ''),
                task_id=params.get('task_id'),
                limit=_opt_int(params, 'limit', 100),
                offset=_opt_int(params, 'offset', 0),
            )
        if action == 'move':
            _require(params, 'path', 'destination')
            return files.move_file(
                project_id=params['project_id'],
                path=params['path'],
                destination=params['destination'],
                task_id=params.get('task_id'),
            )
        if action == 'delete':
            _require(params, 'path')
            return files.delete_file(
                project_id=params['project_id'],
                path=params['path'],
                task_id=params.get('task_id'),
            )
        raise Error('INVALID_ARGUMENT', 'workspace_file_op action must be list, move, or delete')
