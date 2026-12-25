"""Human-editable Markdown memories and templates, with read-only v2 fallback."""
from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from .core import Error, atomic, now, sha256_bytes
from .platform_runtime import invalid_windows_component, is_path_alias, open_shared_read, read_shared_bytes

if TYPE_CHECKING:
    from .core import Workspace

KINDS = ('fact', 'decision', 'preference', 'template')
SCOPES = ('project', 'workspace')
MEMORY_DIR = '记忆'
TEMPLATE_DIR = '模板'
# v1 leftovers that live next to memories but are not memory notes.
RESERVED_FILES = frozenset({'timeline-archive.md', 'memory.md'})
SLUG_RE = re.compile(r'[a-z0-9\u4e00-\u9fff][a-z0-9\u4e00-\u9fff_-]{0,63}')
SUMMARY_MAX = 160
PREVIEW_BYTES = 1024
BRIEF_BYTES = 1500
PRIORITY = {'decision': 3, 'preference': 2, 'fact': 1}
_FIELDS = {'kind', 'summary', 'updated', 'source', 'pinned', 'status', 'supersedes'}
_FM_LINE = re.compile(r'^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$')
_CJK_RUN = re.compile(r'[\u4e00-\u9fff]+')


def _check_int(value, field: str, low: int, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        bound = f'{low}..{high}' if high is not None else f'>= {low}'
        raise Error('INVALID_ARGUMENT', f'{field} must be an integer {bound}')
    return value


def _collapse(text: str) -> str:
    return re.sub(r'\s+', ' ', text).strip()


def normalized_decision(text: str) -> str:
    return _collapse(unicodedata.normalize('NFKC', text).casefold())


def _infer_summary(body: str) -> str:
    """First non-empty heading/line of the body, without leading '#' marks."""
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or set(stripped) <= {'-', '*', '_', '='}:
            continue
        stripped = re.sub(r'^#+\s*', '', stripped).strip()
        if stripped:
            return _collapse(stripped)[:SUMMARY_MAX]
    return ''


def _value(key: str, value: str):
    """Decode our JSON subset, tolerating older unquoted and hand-written values."""
    value = value.strip()
    if value.startswith(('"', '[')):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                decoded.encode('utf-8')
                return decoded
            if key == 'supersedes' and isinstance(decoded, list) and all(isinstance(x, str) for x in decoded):
                for entry in decoded:
                    entry.encode('utf-8')
                return decoded
        except (ValueError, RecursionError):
            pass
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def _split(text: str) -> tuple[dict, str, str]:
    """Keep unmanaged lines verbatim, including indentation, comments and line endings."""
    text = text.lstrip('\ufeff')
    opening = re.match(r'\s*---[ \t]*(?:\r\n?|\n)', text)
    if opening:
        closing = re.compile(r'^---[ \t]*\r?$', re.M).search(text, opening.end())
        if closing:
            meta, extra = {}, []
            # Split on LF only. JSON strings may contain Unicode line separators.
            for line in text[opening.end():closing.start()].split('\n')[:-1]:
                match = _FM_LINE.fullmatch(line.rstrip('\r'))
                if match:
                    key = match[1].lower()
                    meta[key] = _value(key, match[2])
                    if key in _FIELDS:
                        continue
                extra.append(line + '\n')
            return meta, text[closing.end():], ''.join(extra)
    return {}, text, ''


def parse_note(text: str) -> tuple[dict, str]:
    """Tolerate plain Markdown, incomplete headers and older scalar syntax."""
    meta, body, _ = _split(text)
    return meta, body.replace('\r\n', '\n').replace('\r', '\n').strip('\n')


def _preview(path: Path) -> bytes:
    with open_shared_read(path) as stream:
        raw = stream.read(PREVIEW_BYTES)
        # A human may put status after a long source or custom field. Finish
        # an open header, without hashing or reading the rest of the body.
        if len(raw) < PREVIEW_BYTES:
            return raw
        lines = raw.removeprefix(b'\xef\xbb\xbf').lstrip().split(b'\n')
        if lines[0].strip() != b'---' or any(line.rstrip() == b'---' for line in lines[1:-1]):
            return raw
        # Keep the common path bounded to 1 KiB even with a very long source.
        fields = {line.partition(b':')[0] for line in lines[1:-1]}
        if {b'kind', b'status', b'pinned', b'updated', b'summary'} <= fields:
            return b'\n'.join(lines[:-1]) + b'\n---\n'
        # Don't buffer an unbounded custom field or an unterminated header.
        head = lines[:-1]
        partial = lines[-1]
        while True:
            chunk = stream.readline(PREVIEW_BYTES)
            if not chunk:
                return raw
            line = partial + chunk
            partial = b''
            while not chunk.endswith(b'\n'):
                chunk = stream.readline(PREVIEW_BYTES)
                if not chunk:
                    break
            if line.rstrip() == b'---':
                return b'\n'.join(head) + b'\n---\n'
            key = line.partition(b':')[0].strip().lower()
            if key in (b'kind', b'status', b'pinned', b'updated', b'summary') and key not in fields:
                head.append(line.rstrip())
                fields.add(key)


def _brief(notes: list[dict], counts: dict) -> dict:
    """Budget the compact UTF-8 JSON including counts; never truncate a lookup ID."""
    total = sum(sum(group.values()) for group in counts.values())
    items = []
    result = {'memory_index': items, 'memory_counts': counts, 'memory_omitted_count': total}

    def size():
        return len(json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode())

    summaries = {}
    for note in notes:
        summaries[note['id']] = note['summary']
        item = {key: note[key] for key in ('id', 'scope', 'kind', 'pinned')}
        item['summary'] = ''
        items.append(item)
        if size() > BRIEF_BYTES:
            items.pop()
        else:
            result['memory_omitted_count'] -= 1
    remaining = BRIEF_BYTES - size()
    for i, item in enumerate(items):
        summary = summaries[item['id']]
        allowance = remaining // (len(items) - i)
        # Measure escaped text as transmitted, including JSON control escapes.
        for char in _collapse(summary):
            cost = len(json.dumps(char, ensure_ascii=False).encode()) - 2
            if cost > allowance:
                break
            item['summary'] += char
            allowance -= cost
            remaining -= cost
    return result


class Memories:
    """Memory notes (facts, decisions, preferences) and reusable templates."""

    KINDS = KINDS

    def __init__(self, w: Workspace):
        self.w = w

    # ------------------------------------------------------------------ paths
    def _validate_scope(self, scope) -> str:
        if scope not in SCOPES:
            raise Error('INVALID_ARGUMENT', f'scope must be one of {", ".join(SCOPES)}')
        return scope

    def _validate_kind(self, kind) -> str:
        if kind not in KINDS:
            raise Error('INVALID_ARGUMENT', f'kind must be one of {", ".join(KINDS)}')
        return kind

    def _project_path(self, project_id) -> str:
        if not isinstance(project_id, str) or not project_id:
            raise Error('INVALID_ARGUMENT', 'project_id must be a non-empty string')
        with self.w.db().connect() as conn:
            row = conn.execute('SELECT path FROM projects WHERE project_id = ?', (project_id,)).fetchone()
        if row is None:
            raise Error('NOT_FOUND', 'Unknown project')
        return row['path']

    def _folders(self, project_id, scope, kind=None) -> tuple[str, ...]:
        self._validate_scope(scope)
        if scope == 'workspace' or (project_id is None and kind == 'template'):
            return (MEMORY_DIR, TEMPLATE_DIR)
        if project_id is None:
            raise Error('INVALID_ARGUMENT', 'project_id is required for scope=project')
        return (f'{Path(self._project_path(project_id)).as_posix()}/{MEMORY_DIR}',)

    def _locate(self, name, folders, kind=None, *, saving=False) -> str:
        """Exact workspace-relative IDs stay confined to the selected memory roots."""
        if kind is not None:
            self._validate_kind(kind)
        if isinstance(name, str) and SLUG_RE.fullmatch(name):
            current = f'{folders[0]}/{name}.md'
            name = current
            if len(folders) == 2:
                legacy = f'{TEMPLATE_DIR}/{Path(current).name}'
                if kind == 'template':
                    name = legacy
                elif not self._guard_path(current).exists():
                    path = self._guard_path(legacy)
                    if path.is_file() and (not saving or self._load(path, legacy, preview=True)['kind'] != 'template'):
                        name = legacy
        if (not isinstance(name, str) or '\\' in name or '\x00' in name
                or not name.startswith(tuple(folder + '/' for folder in folders))
                or any(not part or part.startswith(('.', '~$')) for part in name.split('/'))
                or not self._is_note_file(Path(name))):
            raise Error('INVALID_ARGUMENT', 'Use a memory slug or its exact listed id within this scope')
        return name

    def _guard_path(self, relative: str) -> Path:
        rel = Path(relative)
        if rel.anchor or '..' in rel.parts:
            raise Error('OUT_OF_ROOT', 'Use a relative path without parent traversal')
        ancestor = self.w.root
        for part in rel.parts:
            if invalid_windows_component(part):
                raise Error('OUT_OF_ROOT', 'Invalid component in managed path')
            ancestor /= part
            if is_path_alias(ancestor):
                raise Error('OUT_OF_ROOT', 'Memory paths cannot contain symbolic links or junctions')
        path = self.w.path(rel)
        if path != ancestor:
            raise Error('OUT_OF_ROOT', 'Memory path resolves outside its assigned location')
        return path

    @staticmethod
    def _is_note_file(path: Path) -> bool:
        name = path.name
        if name.startswith('.') or name.startswith('~$') or not name.lower().endswith('.md'):
            return False
        if name.lower() == 'project_card.md' and path.parent.name == MEMORY_DIR and '项目' in path.parts:
            return False
        return name.lower() not in RESERVED_FILES

    # ---------------------------------------------------------------- parsing
    def _load(self, path: Path, rel: str, *, preview=False) -> dict:
        """Only context previews are bounded. Full reads retain the exact byte hash."""
        raw = _preview(path) if preview else read_shared_bytes(path)
        meta, body = parse_note(raw.decode('utf-8-sig', errors='replace'))
        kind = meta.get('kind', '').strip().lower()
        if kind not in KINDS:
            kind = 'fact'
        summary = meta.get('summary', '') or _infer_summary(body)
        updated = meta.get('updated', '').strip()
        if not updated:
            try:
                updated = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).isoformat()
            except OSError:
                updated = ''
        note = {
            'name': path.stem,
            'id': rel,
            'scope': 'workspace' if rel.startswith((MEMORY_DIR + '/', TEMPLATE_DIR + '/')) else 'project',
            'pinned': meta.get('pinned', '').lower() == 'true',
            'status': 'archived' if meta.get('status', '').lower() == 'archived' else 'active',
            'supersedes': meta['supersedes'] if isinstance(meta.get('supersedes'), list) else [],
            'kind': kind,
            'summary': summary,
            'updated': updated,
            'source': meta.get('source', ''),
            'content': body,
            'path': rel,
            'abs_path': str(path),
        }
        if not preview:
            note['sha256'] = sha256_bytes(raw)
        return note

    def _walk(self, base: Path) -> Iterator[Path]:
        if not base.is_dir():
            return
        for path in sorted(base.iterdir()):
            if path.name.startswith(('.', '~$')) or '\\' in path.name or is_path_alias(path):
                continue
            if path.is_dir():
                yield from self._walk(path)
            elif self._is_note_file(path) and path.is_file():
                yield path

    def _scan(self, folder: str, *, preview=False) -> Iterator[dict]:
        for path in self._walk(self._guard_path(folder)):
            rel = path.relative_to(self.w.root).as_posix()
            try:
                yield self._load(path, rel, preview=preview)
            except OSError:
                continue

    def _notes(self, folders, *, preview=False, migration=None) -> Iterator[dict]:
        current = set()
        for folder in folders:
            for note in self._scan(folder, preview=preview):
                if folder == MEMORY_DIR:
                    current.add(note['id'].partition('/')[2])
                elif folder == TEMPLATE_DIR and note['kind'] != 'template':
                    if migration is not None:
                        migration['migration_hint'] = '模板/ 中仍有旧记忆，兼容只读。新记忆写入记忆/。'
                    if note['id'].partition('/')[2] in current:
                        continue
                yield note

    def context(self, project_id=None, *, card_texts=None) -> dict:
        counts, selected, hints = {}, [], {}
        for scope, limit in (('workspace', 3), ('project', 5)):
            if scope == 'project' and project_id is None:
                continue
            counts[scope] = dict.fromkeys(PRIORITY, 0)
            active = []
            for note in self._notes(self._folders(project_id, scope), preview=True, migration=hints):
                if note['status'] == 'archived' or note['kind'] == 'template':
                    continue
                counts[scope][note['kind']] += 1
                if scope == 'project' and card_texts and normalized_decision(note['summary']) in card_texts:
                    continue
                active.append(note)
            active.sort(key=lambda n: (n['pinned'], PRIORITY[n['kind']], n['updated']), reverse=True)
            if scope == 'project' and card_texts:
                limit = min(limit, max(2, sum(note['pinned'] for note in active)))
            selected.extend(active[:limit])
        return {**_brief(selected, counts), **hints}

    def list(
        self,
        project_id=None,
        *,
        scope='project',
        kind=None,
        query='',
        limit=50,
        offset=0,
        include_archived=False,
        _preview=False,
    ) -> dict:
        self._validate_scope(scope)
        if kind is not None:
            self._validate_kind(kind)
        _check_int(limit, 'limit', 1, 100)
        _check_int(offset, 'offset', 0)
        if not isinstance(query, str):
            raise Error('INVALID_ARGUMENT', 'query must be a string')
        if type(include_archived) is not bool:
            raise Error('INVALID_ARGUMENT', 'include_archived must be a boolean')
        folders = self._folders(project_id, scope, kind)
        needle = query.strip().casefold()
        notes = []
        for note in self._notes(folders, preview=_preview and not needle):
            if not include_archived and note['status'] == 'archived':
                continue
            if kind is not None and note['kind'] != kind:
                continue
            if needle and needle not in f"{note['id']}\n{note['summary']}\n{note['content']}".casefold():
                continue
            note.pop('content')
            note.pop('sha256', None)
            notes.append(note)
        notes.sort(key=lambda n: (n['updated'], n['id']), reverse=True)
        total = len(notes)
        window = notes[offset:offset + limit]
        has_more = offset + len(window) < total
        return {
            'items': window,
            'total': total,
            'has_more': has_more,
            'next_offset': offset + len(window) if has_more else None,
        }

    def list_index(self, project_id=None, *, scope='project', limit=50) -> list[dict]:
        """Compact summaries for workspace_context."""
        return self.list(project_id, scope=scope, limit=limit, _preview=True)['items']

    def read(self, name, *, project_id=None, scope='project', kind=None, include_archived=False) -> dict:
        if type(include_archived) is not bool:
            raise Error('INVALID_ARGUMENT', 'include_archived must be a boolean')
        rel = self._locate(name, self._folders(project_id, scope, kind), kind)
        path = self._guard_path(rel)
        if path.is_file():
            try:
                note = self._load(path, rel)
            except OSError as exc:
                raise Error('NOT_FOUND', f'Memory not readable: {name}') from exc
            if (kind is None or note['kind'] == kind) and (include_archived or note['status'] != 'archived'):
                return note
        raise Error('NOT_FOUND', f'Memory not found: {name}')

    def save(
        self, name, content, *, kind=None, summary=None, source=None, project_id=None,
        scope='project', pinned=None, status=None, supersedes=None, expected_hash=None,
    ) -> dict:
        if not isinstance(content, str) or not content.strip():
            raise Error('INVALID_ARGUMENT', 'content must be non-empty text')
        if any(value is not None and not isinstance(value, str) for value in (summary, source)):
            raise Error('INVALID_ARGUMENT', 'summary and source must be strings')
        if pinned is not None and type(pinned) is not bool:
            raise Error('INVALID_ARGUMENT', 'pinned must be a boolean')
        if status is not None and status not in ('active', 'archived'):
            raise Error('INVALID_ARGUMENT', 'status must be active or archived')
        if supersedes is not None and (not isinstance(supersedes, list)
                                       or not all(isinstance(item, str) for item in supersedes)):
            raise Error('INVALID_ARGUMENT', 'supersedes must be a list of strings')
        with self.w.lock('workspace'):
            folders = self._folders(project_id, scope, kind)
            rel = self._locate(name, folders, kind, saving=True)
            return self._write(rel, content, expected_hash, kind=kind, summary=summary, source=source,
                               pinned=pinned, status=status, supersedes=supersedes)

    def _write(self, rel, content, expected_hash, **changes) -> dict:
        """Called under the workspace lock; content=None marks a soft deletion."""
        path = self._guard_path(rel)
        if path.exists() and not path.is_file():
            raise Error('CONFLICT', 'Memory target is not a regular file')
        old = read_shared_bytes(path) if path.is_file() else None
        current = sha256_bytes(old) if old is not None else None
        if expected_hash is not None and not isinstance(expected_hash, str):
            raise Error('INVALID_ARGUMENT', 'expected_hash must be a string')
        if expected_hash is not None and expected_hash != current:
            raise Error('CONFLICT', f'Memory changed or missing; current_hash={current or "missing"}')
        meta, body, extra = _split(old.decode('utf-8-sig', errors='replace') if old is not None else '')
        old_kind = meta.get('kind', '').strip().lower()
        if old_kind not in KINDS:
            old_kind = 'fact'
        kind = changes.get('kind') or old_kind
        if content is None and (old is None or meta.get('status', '').lower() == 'archived'
                                or kind != old_kind):
            raise Error('NOT_FOUND', f'Memory not found: {rel}')

        if rel.startswith(TEMPLATE_DIR + '/'):
            if old is not None and old_kind != 'template':
                if kind == 'template':
                    raise Error('CONFLICT', 'A read-only legacy memory occupies this template ID')
                rel = MEMORY_DIR + '/' + rel.partition('/')[2]
                path = self._guard_path(rel)
                if path.exists():
                    raise Error('CONFLICT', 'Use the current memory ID in 记忆/')
            elif kind != 'template':
                raise Error('INVALID_ARGUMENT', 'Only templates can be written in 模板/')
        elif rel.startswith(MEMORY_DIR + '/') and kind == 'template':
            raise Error('INVALID_ARGUMENT', 'Save templates under 模板/')

        if old is None and not SLUG_RE.fullmatch(path.stem):
            raise Error('INVALID_ARGUMENT', 'New memory names must use a 1-64 character slug')
        if content is not None:
            if meta.get('summary') == _infer_summary(body):
                meta.pop('summary')  # refresh auto-generated summaries on edit
            body = content.replace('\r\n', '\n').replace('\r', '\n').strip('\n')
        values = {
            'kind': kind,
            'status': 'archived' if meta.get('status', '').lower() == 'archived' else 'active',
            'pinned': meta.get('pinned', '').lower() == 'true',
            'updated': now(),
            'summary': meta.get('summary', ''),
            'source': meta.get('source', ''),
            'supersedes': meta['supersedes'] if isinstance(meta.get('supersedes'), list) else [],
        }
        values.update({key: value for key, value in changes.items() if value is not None})
        values['summary'] = values['summary'] or _infer_summary(body)
        header = ''.join(f'{key}: {json.dumps(value, ensure_ascii=False)}\n' for key, value in values.items())
        data = ('---\n' + header + extra + '---\n\n' + body.strip('\r\n') + '\n').encode('utf-8')
        history = self._replace_with_history(path, old, data)
        result = self._load(self._guard_path(rel), rel)
        if history:
            result['history_path'] = history
        return result

    def _replace_with_history(self, path, old, data):
        history = None
        if old is not None:
            archive = path.parent / '.history' / f'{path.stem[:40]}-{uuid.uuid4().hex}.md'
            history = archive.relative_to(self.w.root).as_posix()
            atomic(self._guard_path(history), old)
        atomic(self._guard_path(path.relative_to(self.w.root).as_posix()), data)
        return history

    def delete(self, name, *, project_id=None, scope='project', kind=None, expected_hash=None) -> dict:
        with self.w.lock('workspace'):
            rel = self._locate(name, self._folders(project_id, scope, kind), kind)
            note = self._write(rel, None, expected_hash, kind=kind, status='archived')
        return {'deleted': True, **{key: note[key] for key in ('name', 'path', 'history_path', 'status', 'sha256')}}

    def match_templates(self, query='', limit=3) -> list[dict]:
        """Lightweight template lookup used to suggest reusable templates."""
        _check_int(limit, 'limit', 1, 100)
        if not isinstance(query, str):
            raise Error('INVALID_ARGUMENT', 'query must be a string')
        needle = query.strip().casefold()
        words = [w for w in re.split(r'\s+', needle) if len(w) >= 2 and not _CJK_RUN.fullmatch(w)]
        grams: set[str] = set()
        for run in _CJK_RUN.findall(needle):
            grams.update([run] if len(run) == 1 else (run[i:i + 2] for i in range(len(run) - 1)))
        scored: list[tuple[float, str, dict]] = []
        for note in self._scan(TEMPLATE_DIR, preview=True):
            if note['kind'] != 'template' or note['status'] == 'archived':
                continue
            if needle:
                try:
                    note = self._load(self._guard_path(note['id']), note['id'])
                except OSError:
                    continue
                if note['kind'] != 'template' or note['status'] == 'archived':
                    continue
            label = f"{note['name']}\n{note['summary']}".casefold()
            body = note['content'].casefold()
            score = 0.0
            if needle:
                if needle in label:
                    score += 5
                elif needle in body:
                    score += 2
                score += sum(1.0 for token in words if token in label)
                score += sum(0.5 for token in words if token in body and token not in label)
                score += sum(0.5 for gram in grams if gram in label)
                score += sum(0.25 for gram in grams if gram in body and gram not in label)
                if score <= 0:
                    continue
            scored.append((score, note['id'], note))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [
            {
                'name': note['name'],
                'summary': note['summary'],
                'path': note['path'],
                'abs_path': note['abs_path'],
            }
            for _, _, note in scored[:limit]
        ]
