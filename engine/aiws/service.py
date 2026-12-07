import base64
from contextlib import nullcontext
from copy import deepcopy
import hashlib
from importlib import import_module
import json
import os
from .core import Workspace, Error
from .platform_runtime import file_lock


# These operations change workspace-wide allocation/authority, or reconcile
# pending rows across all projects. Exclude ordinary operations until complete.
_EXCLUSIVE_OPERATIONS = {
    'create_project', 'migrate_feishu', 'rollback_feishu', 'reconcile_remote',
}
# Serialize a same-task service transaction across its file check, Git snapshot
# and checkpoint. Resume and contextual reads acquire this same guard after
# resolving a bound session. Low-level file and revision locks remain in place.
_JOB_WRITES = {
    'checkpoint_job', 'claim_job', 'renew_claim', 'release_job', 'record_task_feedback', 'prepare_handoff', 'accept_handoff', 'acknowledge_handoff', 'mark_context_read',
    'request_publication', 'resolve_publication', 'checkout_draft', 'commit_draft',
    'save_scenario', 'apply_scenario', 'save_work_checkpoint', 'save_orchestration', 'save_artifact', 'receive_source', 'write_work_file',
    'publish_file', 'move_work_file', 'delete_work_file', 'record_sent', 'recover_artifacts',
}
_PROJECT_OPERATIONS = {'get_project', 'update_project', 'append_timeline', 'initialize_project_git',
                       'save_memory_note', 'delete_memory_note'}

# Keep routing metadata at module scope, and load and construct only the target
# service. Instances belong to the Workspace passed to the current dispatch.
_METHODS = {
    'get_project': ('projects', 'Projects', 'get'),
    'update_project': ('projects', 'Projects', 'update'),
    'get_project_overview': ('context', 'Context', 'overview'),
    'mark_context_read': ('context', 'Context', 'mark_read'),
    'save_work_checkpoint': ('context', 'Context', 'save'),
    'write_work_file': ('files', 'Files', 'write'),
    'publish_file': ('files', 'Files', 'publish'),
    'move_work_file': ('files', 'Files', 'move'),
    'delete_work_file': ('files', 'Files', 'delete'),
    'job_directories': ('files', 'Files', 'directories'),
    'recover_artifacts': ('jobs', 'Artifacts', 'recover'),
    'create_job': ('jobs', 'Jobs', 'create'),
    'list_jobs': ('jobs', 'Jobs', 'query'),
    'list_jobs_full': ('jobs', 'Jobs', 'list'),
    'record_task_feedback': ('jobs', 'Jobs', 'record_feedback'),
    'get_orchestration': ('jobs', 'Jobs', 'get_orchestration'),
    'save_orchestration': ('jobs', 'Jobs', 'save_orchestration'),
    'claim_job': ('workflow', 'Workflow', 'claim'),
    'renew_claim': ('workflow', 'Workflow', 'renew'),
    'release_job': ('workflow', 'Workflow', 'release'),
    'resolve_job': ('workflow', 'Workflow', 'resolve'),
    'bind_session': ('workflow', 'Workflow', 'bind'),
    'prepare_handoff': ('workflow', 'Workflow', 'prepare_handoff'),
    'read_handoff': ('workflow', 'Workflow', 'read_handoff'),
    'accept_handoff': ('workflow', 'Workflow', 'accept_handoff'),
    'acknowledge_handoff': ('workflow', 'Workflow', 'acknowledge_handoff'),
    'append_timeline': ('timeline', 'Timeline', 'append'),
    'list_project_memory': ('timeline', 'Timeline', 'list_memory'),
    'read_project_memory': ('timeline', 'Timeline', 'read_memory'),
    'list_memory_notes': ('memories', 'Memories', 'list'),
    'read_memory_note': ('memories', 'Memories', 'read'),
    'save_memory_note': ('memories', 'Memories', 'save'),
    'delete_memory_note': ('memories', 'Memories', 'delete'),
    'update_index': ('retrieval', 'Retrieval', 'update'),
    'search_sources': ('retrieval', 'Retrieval', 'search'),
    'read_source': ('retrieval', 'Retrieval', 'read'),
    'read_project_file': ('retrieval', 'Retrieval', 'read_project_file'),
    'compare_project_file': ('retrieval', 'Retrieval', 'compare_project_file'),
    'doctor': ('maintenance', 'Maintenance', 'doctor'),
    'report_issue': ('feedback', 'Feedback', 'report_issue'),
    **{name: ('scenarios', 'Scenarios', name) for name in (
        'record_host_binding', 'list_host_bindings', 'request_publication',
        'resolve_publication', 'list_decisions', 'record_sent', 'list_sent',
        'read_sent_version', 'checkout_draft', 'commit_draft', 'list_scenarios',
        'read_scenario', 'save_scenario', 'apply_scenario',
    )},
}
_RECORD_LOOKUPS = {'list_decisions': ('decision_id', 'decisions'), 'list_sent': ('sent_id', 'sent')}

READ_OPERATIONS = frozenset({
    'list_projects', 'get_project', 'get_project_overview', 'get_orchestration',
    'list_jobs', 'resolve_job', 'resume_job', 'resume_session',
    'prepare_work_context', 'list_project_memory', 'read_project_memory',
    'list_memory_notes', 'read_memory_note', 'list_sent', 'read_sent_version',
    'list_decisions', 'search_sources', 'read_source', 'read_project_file',
    'compare_project_file', 'read_handoff', 'read_scenario', 'list_scenarios',
    'read_result_page',
})
# Keep result budgets and continuations for CLI-only reads. read_result_page
# already applies its own budget and can only page an original operation.
_PAGEABLE_READ_OPERATIONS = (READ_OPERATIONS - {'read_result_page'}) | {
    'doctor', 'feishu_query', 'job_directories', 'list_host_bindings',
    'list_jobs_full', 'read_memory_version',
}
BRIEF_BYTES = 16 * 1024
DEFAULT_RESULT_BYTES = 64 * 1024
TEXT_LIMIT = 800
_RESUME_SECTIONS = {'work_context', 'memory', 'reading_queue', 'artifacts', 'integrity'}
_LIST_READS = {'list_project_memory', 'list_sent', 'list_decisions', 'search_sources'}
_PROSE_FIELDS = {
    'text', 'content', 'snippet', 'body', 'current_body', 'summary', 'impact',
    'reason', 'next_action', 'description', 'note', 'channel', 'goal', 'title',
    'resume_note', 'working_on', 'status_note', 'instructions', 'feedback',
}
_PROSE_LISTS = {
    'completed', 'acceptance', 'decisions', 'local_decisions', 'next_steps',
    'open_issues', 'pending_updates',
}
_PROTECTED_FIELDS = {
    'jid', 'job_id', 'status', 'status_hint', 'revision', 'project_id', 'decision_id', 'source_hash',
    'scope', 'directories', 'has_more', 'next_offset', 'next_cursor', 'omitted',
    'expand', 'brief_budget', 'totals', 'truncation', 'artifact_count',
}
_SECONDARY_SECTIONS = {'reading_queue', 'artifact_integrity', 'recent_results'}
_PAGED_LISTS = {'items', 'matches'}
_ATOMIC_RESULTS = {'get_orchestration': 'orchestration', 'read_sent_version': 'content_hex'}


def _result_budget():
    try:
        value = int(os.environ.get('AIWS_RESULT_BUDGET', DEFAULT_RESULT_BYTES))
    except ValueError:
        return DEFAULT_RESULT_BYTES
    return min(256 * 1024, max(8 * 1024, value))


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False).encode('utf-8'))


def _result_size(value):
    return _json_size({'ok': True, 'result': value})


def _protected(key):
    return key in _PROTECTED_FIELDS or any(
        key.startswith(prefix) or key.endswith(suffix)
        for prefix, suffix in (('total_', '_total'), ('omitted_', '_omitted'))
    )


def _at(value, path):
    for key in path:
        value = value[key]
    return value


def _path_label(path):
    # JSON pointer escaping disambiguates field names containing slashes.
    return '/'.join(str(key).replace('~', '~0').replace('/', '~1') for key in path) or '/'


def _action(operation, **args):
    return {'operation': operation, **args}


class _BudgetChanges:
    def __init__(self):
        self.changes = {}
        self.actions = {}

    def add(self, path, shown, total, reason, action=None):
        self.changes[path] = {'shown': shown, 'total': total, 'reason': reason}
        if action:
            self.actions[path] = action

    def discard_hidden(self, path, shown=0):
        for child in list(self.changes):
            if child[:len(path)] != path or len(child) == len(path):
                continue
            if not isinstance(child[len(path)], int) or child[len(path)] >= shown:
                del self.changes[child]
                self.actions.pop(child, None)

    def attach(self, result, actions):
        if not self.changes:
            return result
        result = dict(result)
        existing = result.get('expand', [])
        if isinstance(existing, dict):
            existing = [existing]
        expand = []
        seen = set()
        for action in [*existing, *actions, *self.actions.values()]:
            key = json.dumps(action, ensure_ascii=False, sort_keys=True)
            if key not in seen:
                seen.add(key)
                expand.append(action)
        result['expand'] = expand
        truncation = dict(result.get('truncation', {}))
        omitted = result.get('omitted')
        if isinstance(omitted, dict):
            omitted = result['omitted'] = dict(omitted)
        else:
            omitted = {}
        for path, info in self.changes.items():
            label = _path_label(path)
            prior = truncation.get(label)
            if prior and prior['reason'] == info['reason']:
                info = {**info, 'total': max(info['total'], prior['total'])}
            if len(path) == 1 and isinstance(omitted.get(path[0]), dict):
                info = {**info, 'total': max(info['total'], omitted[path[0]]['total'])}
                omitted[path[0]] = info
            if info['reason'] in ('section omitted', 'list truncated'):
                for child in list(truncation):
                    if child.startswith(label + '/'):
                        first = child[len(label) + 1:].split('/', 1)[0]
                        if info['reason'] == 'section omitted' or (
                                first.isdecimal() and int(first) >= info['shown']):
                            del truncation[child]
            truncation[label] = info
        result['truncation'] = truncation
        return result


def _preview_action(operation, args, row):
    project_id = args.get('project_id')
    if operation == 'list_project_memory':
        if 'event_id' in row:
            return _action('read_project_memory', project_id=project_id,
                           event_id=row['event_id'], include_history=False)
        if 'text' in row:
            return _action('read_project_file', project_id=project_id, path='记忆/TIMELINE.md')
    elif operation == 'search_sources' and 'source_id' in row:
        return _action('read_source', source_id=row['source_id'], scope=args['scope'],
                       expected_hash=row['sha256'])
    elif operation == 'list_decisions' and 'decision_id' in row:
        return _action(operation, project_id=project_id, jid=row['jid'],
                       decision_id=row['decision_id'])
    elif operation == 'list_sent' and 'sent_id' in row:
        return _action(operation, project_id=project_id, jid=row['jid'], sent_id=row['sent_id'])
    elif operation == 'list_memory_notes' and 'name' in row:
        return _action('read_memory_note', project_id=project_id, name=row['name'])
    return None


def _shorten(value, path, changes, *, in_row=False, row_action=None, preview=None):
    if isinstance(value, dict):
        for key, child in list(value.items()):
            if _protected(key):
                continue
            child_path = (*path, key)
            if in_row and key in _PROSE_FIELDS and isinstance(child, str) and len(child) > TEXT_LIMIT:
                value[key] = child[:TEXT_LIMIT]
                changes.add(child_path, TEXT_LIMIT, len(child), 'text truncated', row_action)
            elif isinstance(child, (dict, list)):
                _shorten(child, child_path, changes, in_row=in_row, row_action=row_action,
                         preview=preview)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_path = (*path, index)
            if isinstance(child, (dict, list)):
                action = row_action or (preview(child) if preview and isinstance(child, dict) else None)
                before = len(changes.changes)
                _shorten(child, child_path, changes, in_row=True, row_action=action, preview=preview)
                if preview and isinstance(child, dict) and len(changes.changes) != before:
                    child['text_truncated'] = True
            elif isinstance(child, str) and path and path[-1] in _PROSE_LISTS and len(child) > TEXT_LIMIT:
                value[index] = child[:TEXT_LIMIT]
                changes.add(child_path, TEXT_LIMIT, len(child), 'text truncated', row_action)


def _walk(value, path=()):
    yield path, value
    if isinstance(value, dict):
        for key, child in value.items():
            if not _protected(key):
                yield from _walk(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, (*path, index))


def _resume_actions(args):
    return [_action('resume_job', jid=args['jid'], section=section,
                    **({'project_id': args['project_id']} if args.get('project_id') else {}))
            for section in ('work_context', 'memory', 'reading_queue', 'artifacts', 'integrity')]


def _omitted_units(value):
    return (len(value) or 1) if isinstance(value, (list, str)) else 1


def _record_compaction(before, after, changes, path=()):
    for key, value in before.items():
        child_path = (*path, key)
        if key not in after:
            changes.add(child_path, 0, _omitted_units(value), 'section omitted')
        elif isinstance(value, dict) and isinstance(after[key], dict):
            _record_compaction(value, after[key], changes, child_path)
        elif isinstance(value, list) and isinstance(after[key], list):
            if len(after[key]) != len(value):
                changes.add(child_path, len(after[key]), len(value), 'list truncated')
            for index, (original, shown) in enumerate(zip(value, after[key])):
                if isinstance(original, dict) and isinstance(shown, dict):
                    _record_compaction(original, shown, changes, (*child_path, index))
                elif isinstance(original, str) and isinstance(shown, str) and len(shown) < len(original):
                    changes.add((*child_path, index), len(shown), len(original), 'text truncated')
        elif isinstance(value, str) and isinstance(after[key], str) and len(after[key]) < len(value):
            changes.add(child_path, len(after[key]), len(value), 'text truncated')


def bound_brief_payload(payload, *, project_id=None):
    """Keep the existing compact resume layout for oversized brief responses."""
    if _result_size(payload) <= BRIEF_BYTES:
        return payload

    def preview(value):
        return value[:240] if isinstance(value, str) else value

    jid = payload['job_id']
    args = {'jid': jid}
    if project_id:
        args['project_id'] = project_id
    expand = _action('resume_job', detail='full', **args)
    work = payload.get('work_context', {})
    task = work.get('task_context') or {}
    progress = work.get('progress', {})
    publications = {}
    for pid, page in payload.get('publication_decisions', {}).items():
        items = page['items']
        pending = items[0] if items else None  # Desk sorts pending decisions first.
        kept = ('jid', 'project_id', 'decision_id', 'state', 'source_hash', 'name')
        publications[pid] = {
            **{key: value for key, value in page.items() if _protected(key)},
            'items': [{key: pending[key] for key in kept if key in pending}] if pending else [],
            'expand': _action('list_decisions', project_id=pid, jid=jid),
        }
        if len(items) > 1:
            publications[pid].update(has_more=True, next_offset=1)
    compact = {key: value for key, value in payload.items() if _protected(key) or key == 'integrity'}
    if 'pending_review_total' in work.get('attention', {}):
        compact['pending_review_total'] = work['attention']['pending_review_total']
    compact.update(
        title=preview(payload.get('title')), goal=preview(payload.get('goal')),
        task={'working_on': preview(progress.get('working_on', '')),
              'resume_note': preview(progress.get('resume_note', '')),
              'next_steps': [preview(value) for value in progress.get('next_steps', [])[:3]],
              'open_issues': [preview(value) for value in progress.get('open_issues', [])[:3]],
              'open_issue_total': work.get('attention', {}).get('unresolved_issue_total',
                                                               len(task.get('open_issues', [])))},
        primary_draft=work.get('primary_draft'), publication_decisions=publications,
        recovery=payload.get('recovery'), brief_budget={'limit': BRIEF_BYTES, 'expand': expand},
    )
    # A removed standard section is represented by its path; continuations
    # recover the authoritative layout, including fields absent in brief.
    changes = _BudgetChanges()
    _record_compaction(payload, compact, changes)
    compact = changes.attach(compact, _resume_actions(args))
    return _fit_result('resume_job', compact, args, BRIEF_BYTES)


def _fit_result(operation, result, args, limit):
    listed = operation in _LIST_READS and not (args.get('sent_id') or args.get('decision_id'))
    oversized = _result_size(result) > limit
    if not oversized and not listed:
        return result
    changes = _BudgetChanges()
    original = result
    result = deepcopy(result) if isinstance(result, dict) else {'items': deepcopy(result)}
    preview = (lambda row: _preview_action(operation, args, row)) if listed or operation == 'list_memory_notes' else None
    atomic_field = _ATOMIC_RESULTS.get(operation)
    if oversized and atomic_field in result:
        value = result.pop(atomic_field)
        changes.add((atomic_field,), 0, _omitted_units(value), 'section omitted')
    _shorten(result, (), changes, preview=preview)
    if not oversized and not changes.changes:
        return original

    fallback = _action('read_result_page', read_operation=operation, arguments=args)
    actions = [fallback]
    if operation in ('resume_job', 'resume_session') and result.get('job_id'):
        actions.extend(_resume_actions({**args, 'jid': result['job_id']}))

    def rendered():
        return changes.attach(result, actions)

    if _result_size(rendered()) <= limit:
        return rendered()

    # Keep a prefix of each collection, prioritizing space reclaimed. Retain
    # one record where possible so callers can still act on the summary.
    lists = [(path, len(value), _json_size(value)) for path, value in _walk(result)
             if path and isinstance(value, list) and len(value) > 1
             and path[-1] not in _SECONDARY_SECTIONS]
    for path, total, _ in sorted(lists, key=lambda item: item[2], reverse=True):
        try:
            values = _at(result, path)
        except (IndexError, KeyError):
            continue
        low, high = 1, len(values) - 1

        def trim(shown):
            parent = _at(result, path[:-1])
            parent[path[-1]] = values[:shown]
            changes.add(path, shown, total, 'list truncated')
            if len(path) == 1 and path[0] in _PAGED_LISTS and (
                    'next_offset' in result or operation == 'search_sources'):
                offset = args.get('offset', 0) + shown
                result.update(has_more=True, next_offset=offset)
                changes.actions[path] = _action(operation, **{**args, 'offset': offset})

        # Test a conservative reduction first, then maximize the retained prefix
        # of the first list whose reduction can bring the envelope under budget.
        trim(low)
        if _result_size(rendered()) <= limit:
            while low < high:
                middle = (low + high + 1) // 2
                trim(middle)
                if _result_size(rendered()) <= limit:
                    low = middle
                else:
                    high = middle - 1
            trim(low)
            changes.discard_hidden(path, low)
            return rendered()
        changes.discard_hidden(path, 1)
        if _result_size(rendered()) <= limit:
            return rendered()

    for path, value in list(_walk(result)):
        if path and path[-1] in _SECONDARY_SECTIONS and isinstance(value, (list, dict)) and value:
            _at(result, path[:-1])[path[-1]] = [] if isinstance(value, list) else {}
            changes.discard_hidden(path)
            changes.add(path, 0, len(value), 'section omitted')
            if _result_size(rendered()) <= limit:
                return rendered()

    # Top-level prose and structural text are the last previews to shrink.
    texts = [(path, value) for path, value in _walk(result) if path and isinstance(value, str)
             and len(value) > 240 and (path[-1] in _PROSE_FIELDS | {'index_text', 'diff', 'content_hex'}
                                      or isinstance(path[-1], int) and len(path) >= 2
                                      and path[-2] in _PROSE_LISTS)]
    for path, value in sorted(texts, key=lambda pair: len(pair[1]), reverse=True):
        _at(result, path[:-1])[path[-1]] = value[:240]
        total = changes.changes.get(path, {}).get('total', len(value))
        changes.add(path, 240, total, 'text truncated', changes.actions.get(path))
        if _result_size(rendered()) <= limit:
            return rendered()

    # If the preview cannot fit, keep the root identities and use lossless
    # pages to recover the other fields, including individually oversized rows.
    result = {key: value for key, value in result.items() if _protected(key) or key == 'integrity'}
    changes = _BudgetChanges()
    original = original if isinstance(original, dict) else {'items': original}
    for key, value in original.items():
        if key not in result:
            changes.add((key,), 0, _omitted_units(value), 'section omitted')
    if any(original.get(key) for key in _PAGED_LISTS) and 'next_offset' in result:
        # The lossless action handles a first row too large for an ordinary page.
        result.update(has_more=True, next_offset=None)
    limited = rendered()
    if _result_size(limited) > limit:
        raise Error('RESULT_TOO_LARGE', 'Result identity and continuation exceed the configured byte budget')
    return limited


def bound_result(operation, result, *, args=None):
    if operation not in _PAGEABLE_READ_OPERATIONS or operation == 'resume_job' and (args or {}).get('section'):
        return result
    return _fit_result(operation, result, args or {}, _result_budget())


def _page_parts(value, max_bytes, path=()):
    part = {'path': list(path), 'value': value}
    container = isinstance(value, (dict, list))
    if not (container and value and not path) and _json_size(part) <= max_bytes:
        yield part
    elif container and value:
        entries = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in entries:
            yield from _page_parts(child, max_bytes, (*path, key))
    elif isinstance(value, str):
        # JSON escapes take at most six bytes per character. Bound each
        # fragment independently so any character, including controls, fits.
        size = (max_bytes - _json_size({'path': list(path), 'text': '', 'offset': len(value)})) // 6
        if size < 1:
            raise Error('RESULT_TOO_LARGE', 'Result path exceeds the configured byte budget')
        for offset in range(0, len(value), size):
            yield {'path': list(path), 'text': value[offset:offset + size], 'offset': offset}
    else:
        raise Error('RESULT_TOO_LARGE', 'Result field exceeds the configured byte budget')


def _read_page(value, cursor, *, name, identity, action):
    limit = _result_budget()
    revision_view = value
    if isinstance(value, dict) and isinstance(value.get('coverage'), dict) and 'computed_at' in value['coverage']:
        revision_view = {**value, 'coverage': {key: entry for key, entry in value['coverage'].items()
                                               if key != 'computed_at'}}
    token = hashlib.sha256(json.dumps([action, identity, limit, revision_view],
                                      ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    prefix = f'{name}:{token}:'
    offset = 0
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor.startswith(prefix):
            raise Error('INVALID_ARGUMENT', 'Cursor does not match this read; restart without a cursor')
        suffix = cursor[len(prefix):]
        if not (1 <= len(suffix) <= 15 and suffix.isascii() and suffix.isdecimal()):
            raise Error('INVALID_ARGUMENT', 'Invalid result cursor')
        offset = int(suffix)
        if not offset:
            raise Error('INVALID_ARGUMENT', 'Invalid result cursor')

    def page(items, end, total):
        next_cursor = prefix + str(end) if end < total else None
        result = {**identity, 'items': items, 'next_cursor': next_cursor,
                  'total': total, 'has_more': next_cursor is not None}
        if end < total or offset:
            result['truncation'] = {name: {'shown': len(items), 'total': total,
                                           'reason': 'section paginated'}}
            result['expand'] = [{**action, **({'cursor': next_cursor} if next_cursor else {})}]
        return result

    # Reserve room for the largest pagination metadata. Parts are exact slices
    # of the source; their enumeration is independent of the requested offset.
    max_offset = 10**15 - 1
    reserve = _result_size(page([], max_offset, max_offset + 1))
    max_bytes = limit - reserve - 2
    if max_bytes < 1:
        raise Error('RESULT_TOO_LARGE', 'Result identity and continuation exceed the configured byte budget')
    parts = list(_page_parts(value, max_bytes))
    if offset >= len(parts):
        raise Error('INVALID_ARGUMENT', 'Cursor is outside the result; restart without a cursor')
    page_items, used = [], 0
    for part in parts[offset:]:
        item_bytes = _json_size(part) + (2 if page_items else 0)
        if used + item_bytes > max_bytes:
            break
        used += item_bytes
        page_items.append(part)
    return page(page_items, offset + len(page_items), len(parts))


def _brief_omissions(result, job, *, project_id=None):
    omitted_fields = result['omitted']
    if not omitted_fields:
        return result
    args = {'jid': job['job_id'], **({'project_id': project_id} if project_id else {})}
    changes = _BudgetChanges()
    for key, omission in omitted_fields.items():
        values = result[key]
        if isinstance(omission, dict):
            changes.add((key,), **omission)
        elif isinstance(values, str):
            changes.add((key,), len(values), len(job[key]), 'text truncated')
        elif len(values) < len(job[key]):
            changes.add((key,), len(values), len(job[key]), 'list truncated')
        if isinstance(values, list):
            originals = job[key][-len(values):] if key == 'completed' else job[key]
            for index, (shown, original) in enumerate(zip(values, originals)):
                if len(shown) < len(original):
                    changes.add((key, index), len(shown), len(original), 'text truncated')
    return changes.attach(result, _resume_actions(args))


class Service:
    def __init__(self,root):self.w=Workspace(root)
    def call(self,operation,args):
        # Metadata caches are scoped to a request, not a long-lived service.
        w=Workspace(self.w.root)
        if operation=='init':return w.init()
        if not w.path('.workspace/config.json').exists():raise Error('NOT_FOUND','Run init first')
        if operation in ('backup', 'restore'):
            from .maintenance import Maintenance
            maintenance = Maintenance(w)
            return maintenance.backup() if operation == 'backup' else maintenance.restore(**args)
        gate=w.path('.workspace/gate.lock')
        # open_work creates a project only when the caller explicitly passes
        # create_project; that workspace-wide allocation needs the exclusive gate.
        exclusive=operation in _EXCLUSIVE_OPERATIONS or (operation=='open_work' and isinstance(args,dict) and bool(args.get('create_project')))
        with file_lock(gate, exclusive=exclusive):
            key=None
            if operation in _JOB_WRITES and isinstance(args.get('jid'),str):
                key='service-job:'+args['jid']
            elif operation in _PROJECT_OPERATIONS and isinstance(args.get('project_id'),str):
                key='service-project:'+args['project_id']
            with w.lock(key) if key is not None else nullcontext():
                return self.dispatch(operation,args,workspace=w)
    def dispatch(self,operation,args,*,workspace=None):
        w=workspace if workspace is not None else self.w
        if operation == 'read_result_page':
            return self._read_result_page(w, **args)
        result = self._dispatch(operation, args, w)
        if operation == 'resume_job' and args.get('detail', 'brief') == 'brief' and not args.get('section'):
            result = bound_brief_payload(result, project_id=args.get('project_id'))
        elif operation == 'resume_session':
            result = bound_brief_payload(result)
        return bound_result(operation, result, args=args)

    def _read_result_page(self, workspace, read_operation, arguments, cursor=None):
        if not isinstance(read_operation, str) or read_operation not in _PAGEABLE_READ_OPERATIONS:
            raise Error('INVALID_ARGUMENT', 'read_operation must be a supported read operation')
        if not isinstance(arguments, dict) or 'cursor' in arguments:
            raise Error('INVALID_ARGUMENT', 'Supply the original read arguments without a cursor')
        if read_operation == 'resume_job' and arguments.get('section') is not None:
            raise Error('INVALID_ARGUMENT', 'Use resume_job with section and cursor directly')
        result = self._dispatch(read_operation, arguments, workspace)
        identity = {'read_operation': read_operation}
        if isinstance(result, dict):
            identity.update({key: result[key] for key in ('job_id', 'status', 'revision', 'project_id')
                             if key in result})
        return _read_page(result, cursor, name=read_operation, identity=identity,
                          action=_action('read_result_page', read_operation=read_operation,
                                         arguments=arguments))

    def _dispatch(self, operation, args, w):
        if operation=='reconcile_remote':
            from .remote_store import RemoteStore
            return RemoteStore(w).reconcile()
        if operation in ('migrate_feishu','rollback_feishu'):
            from .migration import Migration
            return (Migration(w).run if operation=='migrate_feishu' else Migration(w).rollback)(**args)
        if operation=='feishu_query':
            from .feishu import Feishu
            args=dict(args)
            args.setdefault('projection',['项目ID','项目名称','状态'] if args.get('entity')=='projects' else ['任务ID','标题','所属项目ID','所属项目名称','状态','版本号'])
            return Feishu(w).rows(**args)
        if operation == 'list_projects':
            return w.project_query(**args)
        if operation == 'create_project':
            return w.project_create(**args)
        if operation in ('resume_job', 'resume_session', 'open_work'):
            def resume(jid,detail='brief',project_id=None,section=None,cursor=None):
                if detail not in ('brief', 'full'):
                    raise Error('INVALID_ARGUMENT', 'detail must be brief or full')
                if section is not None and (not isinstance(section, str) or section not in _RESUME_SECTIONS):
                    raise Error('INVALID_ARGUMENT', 'Unknown resume section')
                if cursor is not None and section is None:
                    raise Error('INVALID_ARGUMENT', 'A resume cursor requires a section')
                from .jobs import Jobs

                jobs = Jobs(w)
                jobs.file(jid)  # Validate identity before using it as a lock key.
                with w.lock('service-job:'+jid):
                    job=jobs.get(jid)
                    if section is not None:
                        project_ids = job['scope']['project_ids']
                        if project_id is not None and project_id not in project_ids:
                            raise Error('INVALID_SCOPE', 'Project outside task')
                        if project_id is None and len(project_ids) != 1 and section in ('memory', 'reading_queue'):
                            raise Error('INVALID_SCOPE', 'Select a project_id in the task scope for this section')
                        if section == 'artifacts':
                            data = job['artifacts']
                        elif section == 'integrity':
                            data = list(jobs.artifact_integrity(job))
                        else:
                            from .context import Context

                            context = Context(w)
                            if section == 'memory':
                                data = context.memories(project_id or project_ids[0])
                            else:
                                data = context.prepare_record(job, detail='full', project_id=project_id)
                                if section == 'reading_queue':
                                    data = data.get('reading_queue')
                        action = _action('resume_job', jid=jid, section=section,
                                         **({'project_id': project_id} if project_id else {}))
                        identity = {key: job[key] for key in ('job_id', 'status', 'revision', 'scope')}
                        if project_id or len(project_ids) == 1:
                            identity['project_id'] = project_id or project_ids[0]
                        return _read_page(data, cursor, name=section, identity={**identity, 'section': section},
                                          action=action)
                    from .context import Context
                    from .jobs import Artifacts
                    from .scenarios import Scenarios

                    result=jobs.resume_record(job, detail=detail)
                    recovery=Artifacts(w).recovery_status(jid, job)
                    if recovery['recoverable'] or recovery['pending']:
                        result['recovery']={**recovery,
                            'next_action':dict(operation='recover_artifacts',jid=jid)}
                    result['work_context']=Context(w).prepare_record(job,detail=detail,project_id=project_id)
                    desktop = Scenarios(w)
                    result['scenarios'] = desktop.bindings(jid)
                    result['publication_decisions'] = {
                        pid: desktop.list_decisions(pid, jid=jid, limit=10)
                        for pid in job['scope']['project_ids']
                        if w.path(f'.workspace/decisions/{pid}/{jid}').is_dir()
                    }
                    if len(job['scope']['project_ids'])!=1 or not result['work_context'].get('observation'):
                        result['context_entry']=dict(operation='prepare_work_context',jid=jid)
                    return _brief_omissions(result, job, project_id=project_id) if detail=='brief' else result

            if operation == 'resume_job':
                return resume(**args)
            if operation == 'resume_session':
                from .workflow import Workflow

                def resume_session(session_id):
                    return resume(Workflow(w).session_job_id(session_id))

                return resume_session(**args)

            from .entry import Entry

            def open_resume(jid, detail='brief', project_id=None):
                result = resume(jid, detail, project_id)
                return bound_brief_payload(result, project_id=project_id) if detail == 'brief' else result

            return Entry(w, open_resume).open(**args)
        if operation == 'prepare_work_context':
            def prepare_context(project_id=None,jid=None,session_id=None,intent='',detail='brief'):
                # Resolve the binding once; it could be rebound during this call.
                if session_id and not jid:
                    from .workflow import Workflow

                    jid=Workflow(w).session_job_id(session_id,missing_ok=True)
                from .context import Context

                context = Context(w)
                if jid:
                    from .jobs import Jobs

                    Jobs(w).file(jid)
                    with w.lock('service-job:'+jid):
                        return context.prepare(project_id=project_id,jid=jid,intent=intent,detail=detail)
                return context.prepare(project_id=project_id,intent=intent,detail=detail)

            return prepare_context(**args)
        if operation=='initialize_project_git':
            from .git_store import GitStore
            return GitStore(w,args['project_id']).initialize()
        if operation=='read_memory_version':
            from .retrieval import Retrieval
            return Retrieval(w).read_project_file(args['project_id'],'记忆/TIMELINE.md',args['commit'])
        if operation == 'checkpoint_job':
            from .jobs import Jobs

            jobs = Jobs(w)
            result = jobs.checkpoint(**args, _include_receipt=True)
            brief = jobs.brief_record(result)
            brief.update(list_changes=result['list_changes'], status_source=result['status_source'])
            if 'completed_mode' in result:
                brief['completed_mode'] = result['completed_mode']
            return brief
        if operation in ('save_artifact','receive_source'):
            args=dict(args)
            content=args.pop('content',None);encoded=args.pop('content_base64',None)
            copy_id=args.get('copy_id') if operation=='receive_source' else None
            if sum(value is not None for value in (content,encoded,copy_id))!=1:
                raise Error('INVALID_ARGUMENT','Supply text, base64, or controlled copy_id, exclusively')
            if copy_id is None:
                args['content']=base64.b64decode(encoded,validate=True) if encoded is not None else content.encode('utf-8')
            if operation == 'receive_source':
                from .files import Files
                return Files(w).receive(**args)
            from .jobs import Artifacts
            return Artifacts(w).save(**args)
        route = _METHODS.get(operation)
        if route is None:
            raise Error('INVALID_ARGUMENT','Unknown operation')
        if operation in _RECORD_LOOKUPS:
            id_field, folder = _RECORD_LOOKUPS[operation]
            args = dict(args)
            record_id = args.pop(id_field, None)
            if record_id is not None:
                from .core import load
                from .desk import identifier
                from .scenarios import Scenarios
                project_id, jid = args['project_id'], args.get('jid')
                if any(args.get(key) is not None for key in ('state', 'name', 'source_hash')) or args.get('offset', 0):
                    raise Error('INVALID_ARGUMENT', 'Read by ID uses project_id and optional jid without filters or offset')
                w.project_for(project_id)
                identifier(record_id)
                directory = w.path(f'.workspace/{folder}/{project_id}')
                desktop = Scenarios(w) if jid or operation == 'list_sent' else None
                if jid:
                    desktop.task_folder(jid, project_id)
                    paths = [directory / jid / (record_id + '.json')]
                else:
                    paths = sorted(directory.glob('JOB-*/' + record_id + '.json'))
                for path in paths:
                    if path.is_file():
                        record = load(w.path(path.relative_to(w.root)))
                        if operation == 'list_sent':
                            record['version'] = desktop.sent_version(record)
                        result = {'items': [record], 'next_offset': None, 'has_more': False}
                        if operation == 'list_decisions':
                            result.update(total=1, pending_total=int(record['state'] == 'pending'))
                        return result
                raise Error('NOT_FOUND', 'Record not found in the selected scope')
        module_name, class_name, method_name = route
        module = import_module('.' + module_name, __package__)
        target = getattr(module, class_name)(w)
        result = getattr(target, method_name)(**args)
        if operation in ('get_project','create_job'):
            result['context_entry']=dict(operation='prepare_work_context',**({'jid':result['job_id']} if operation=='create_job' else {'project_id':result['project_id']}))
        if operation == 'release_job':
            return target.jobs.brief(args['jid'])
        if operation in ('claim_job','renew_claim'):
            return {'job_id':result['job_id'],'revision':result['revision'],'lease':result['lease']}
        return result
