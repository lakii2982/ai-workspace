"""Human-editable Markdown memories and templates for AIWS v2.

Memories are plain Markdown files. Project memories live in
``<project>/记忆/<name>.md``; workspace-level notes and templates live in
``模板/<name>.md``. An optional ``---`` frontmatter block carries ``kind``,
``summary``, ``updated`` and ``source``. The parser is deliberately tolerant:
a note edited by hand (no frontmatter, free Markdown, stray lines) is always
readable and never rejected.
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import TYPE_CHECKING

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
_FM_LINE = re.compile(r'^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$')
_CJK_RUN = re.compile(r'[\u4e00-\u9fff]+')


def _check_int(value, field: str, low: int, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        bound = f'{low}..{high}' if high is not None else f'>= {low}'
        raise Error('INVALID_ARGUMENT', f'{field} must be an integer {bound}')
    return value


def _collapse(text: str) -> str:
    return re.sub(r'\s+', ' ', text).strip()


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


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def parse_note(text: str) -> tuple[dict, str]:
    """Split ``text`` into (metadata, body). Never raises.

    Frontmatter is honoured only when the first non-empty line is ``---`` and a
    closing ``---`` exists. Anything else is treated as plain Markdown body.
    """
    text = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    lines = text.split('\n')
    meta: dict = {}
    body = text
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is not None and lines[first].strip() == '---':
        end = next((i for i in range(first + 1, len(lines)) if lines[i].strip() == '---'), None)
        if end is not None:
            for line in lines[first + 1:end]:
                match = _FM_LINE.match(line.strip())
                if match:
                    meta[match.group(1).lower()] = _unquote(match.group(2))
            body = '\n'.join(lines[end + 1:])
    return meta, body.strip('\n')


class Memories:
    """Memory notes (facts, decisions, preferences) and reusable templates."""

    KINDS = KINDS

    def __init__(self, w: Workspace):
        self.w = w

    # ------------------------------------------------------------------ paths
    def _validate_name(self, name) -> str:
        if not isinstance(name, str) or not SLUG_RE.fullmatch(name):
            raise Error(
                'INVALID_ARGUMENT',
                'Memory name must be 1-64 chars of a-z, 0-9, Chinese, "_" or "-" and start with a letter, digit or Chinese',
            )
        return name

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

    def _folder(self, project_id, scope, kind=None) -> str:
        """Workspace-relative POSIX folder that holds notes for this scope."""
        self._validate_scope(scope)
        if scope == 'workspace' or (project_id is None and kind == 'template'):
            return TEMPLATE_DIR
        if project_id is None:
            raise Error('INVALID_ARGUMENT', 'project_id is required for scope=project')
        return f'{Path(self._project_path(project_id)).as_posix()}/{MEMORY_DIR}'

    def _rel(self, folder: str, name: str) -> str:
        return f'{folder}/{name}.md'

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
        return name.lower() not in RESERVED_FILES

    # ---------------------------------------------------------------- parsing
    def _load(self, path: Path, rel: str, *, preview=False) -> dict:
        """Only context previews are bounded. Full reads retain the exact byte hash."""
        if preview:
            with open_shared_read(path) as stream:
                raw = stream.read(PREVIEW_BYTES)
            text = raw.decode('utf-8-sig', errors='ignore')
            # A long source line can push the closing marker beyond the preview.
            # Keep completed fields without treating the partial line as a summary.
            if len(raw) == PREVIEW_BYTES and text.lstrip().startswith('---'):
                lines = text.lstrip().splitlines()
                if lines[0].strip() == '---' and not any(line.strip() == '---' for line in lines[1:]):
                    text = '\n'.join([*lines[:-1], '---'])
        else:
            raw = read_shared_bytes(path)
            text = raw.decode('utf-8-sig', errors='replace')
        meta, body = parse_note(text)
        kind = meta.get('kind', '').strip().lower()
        if kind not in KINDS:
            kind = 'fact'
        summary = _collapse(meta.get('summary', ''))[:SUMMARY_MAX] or _infer_summary(body)
        updated = meta.get('updated', '').strip()
        if not updated:
            try:
                updated = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).isoformat()
            except OSError:
                updated = ''
        note = {
            'name': path.stem,
            'kind': kind,
            'summary': summary,
            'updated': updated,
            'source': _collapse(meta.get('source', '')),
            'content': body,
            'path': rel,
            'abs_path': str(path),
        }
        if not preview:
            note['sha256'] = sha256_bytes(raw)
        return note

    # ------------------------------------------------------------------- API
    def list(
        self,
        project_id=None,
        *,
        scope='project',
        kind=None,
        query='',
        limit=50,
        offset=0,
        _preview=False,
    ) -> dict:
        self._validate_scope(scope)
        if kind is not None:
            self._validate_kind(kind)
        _check_int(limit, 'limit', 1, 100)
        _check_int(offset, 'offset', 0)
        if not isinstance(query, str):
            raise Error('INVALID_ARGUMENT', 'query must be a string')
        folder = self._folder(project_id, scope, kind)
        base = self._guard_path(folder)
        needle = query.strip().casefold()
        notes: list[dict] = []
        if base.is_dir():
            for path in sorted(base.iterdir(), key=lambda p: p.name):
                if not self._is_note_file(path) or is_path_alias(path) or not path.is_file():
                    continue
                if not SLUG_RE.fullmatch(path.stem):
                    # A hand-made file whose name cannot be addressed by slug.
                    continue
                try:
                    note = self._load(path, self._rel(folder, path.stem), preview=_preview and not needle)
                except OSError:
                    continue
                if kind is not None and note['kind'] != kind:
                    continue
                if needle:
                    hay = f"{note['name']}\n{note['summary']}\n{note['content']}".casefold()
                    if needle not in hay:
                        continue
                notes.append(note)
        notes.sort(key=lambda n: (n['updated'], n['name']), reverse=True)
        total = len(notes)
        window = notes[offset:offset + limit]
        has_more = offset + len(window) < total
        items = [
            {key: note[key] for key in ('name', 'kind', 'summary', 'updated', 'source', 'path', 'abs_path')}
            for note in window
        ]
        return {
            'items': items,
            'total': total,
            'has_more': has_more,
            'next_offset': offset + len(window) if has_more else None,
        }

    def list_index(self, project_id=None, *, scope='project', limit=50) -> list[dict]:
        """Compact summaries for workspace_context."""
        return self.list(project_id, scope=scope, limit=limit, _preview=True)['items']

    def read(self, name, *, project_id=None, scope='project') -> dict:
        self._validate_name(name)
        folder = self._folder(project_id, scope)
        rel = self._rel(folder, name)
        path = self._guard_path(rel)
        if not path.is_file():
            raise Error('NOT_FOUND', f'Memory not found: {name}')
        try:
            return self._load(path, rel)
        except OSError as exc:
            raise Error('NOT_FOUND', f'Memory not readable: {name}') from exc

    def save(
        self,
        name,
        content,
        *,
        kind='fact',
        summary='',
        source='',
        project_id=None,
        scope='project',
    ) -> dict:
        self._validate_name(name)
        self._validate_kind(kind)
        if not isinstance(content, str) or not content.strip():
            raise Error('INVALID_ARGUMENT', 'content must be non-empty text')
        if not isinstance(summary, str) or not isinstance(source, str):
            raise Error('INVALID_ARGUMENT', 'summary and source must be strings')
        body = content.replace('\r\n', '\n').replace('\r', '\n').strip('\n')
        final_summary = _collapse(summary)[:SUMMARY_MAX] or _infer_summary(body)
        folder = self._folder(project_id, scope, kind)
        rel = self._rel(folder, name)
        header = [
            '---',
            f'kind: {kind}',
            f'summary: {final_summary}',
            f'updated: {now()}',
        ]
        if _collapse(source):
            header.append(f'source: {_collapse(source)}')
        header.append('---')
        data = ('\n'.join(header) + '\n\n' + body + '\n').encode('utf-8')
        with self.w.lock(f'memory:{rel}'):
            path = self._guard_path(rel)
            atomic(path, data)
            return self._load(self._guard_path(rel), rel)

    def delete(self, name, *, project_id=None, scope='project') -> dict:
        self._validate_name(name)
        folder = self._folder(project_id, scope)
        rel = self._rel(folder, name)
        with self.w.lock(f'memory:{rel}'):
            path = self._guard_path(rel)
            if not path.is_file():
                raise Error('NOT_FOUND', f'Memory not found: {name}')
            path.unlink()
        return {'deleted': True, 'name': name, 'path': rel}

    def match_templates(self, query='', limit=3) -> list[dict]:
        """Lightweight template lookup used to suggest reusable templates."""
        _check_int(limit, 'limit', 1, 100)
        if not isinstance(query, str):
            raise Error('INVALID_ARGUMENT', 'query must be a string')
        base = self._guard_path(TEMPLATE_DIR)
        if not base.is_dir():
            return []
        needle = query.strip().casefold()
        words = [w for w in re.split(r'\s+', needle) if len(w) >= 2 and not _CJK_RUN.fullmatch(w)]
        grams: set[str] = set()
        for run in _CJK_RUN.findall(needle):
            grams.update([run] if len(run) == 1 else (run[i:i + 2] for i in range(len(run) - 1)))
        scored: list[tuple[float, str, dict]] = []
        for path in sorted(base.iterdir(), key=lambda p: p.name):
            if not self._is_note_file(path) or is_path_alias(path) or not path.is_file():
                continue
            try:
                note = self._load(path, self._rel(TEMPLATE_DIR, path.stem))
            except OSError:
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
            scored.append((score, path.stem, note))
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
