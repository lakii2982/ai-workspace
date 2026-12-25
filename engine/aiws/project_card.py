"""Rebuildable Markdown views of committed task decisions, under the workspace lock."""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .core import Error, now
from .memories import Memories, normalized_decision as normalized
from .platform_runtime import read_shared_bytes

SECTIONS = ('硬约束与口径', '当前有效决策', '踩坑与卡点')
EMPTY = '\n\n'.join('## ' + name for name in SECTIONS) + '\n'
ENTRY = re.compile(r'- \[(confirmed|tentative)\] (?:\[(JOB-[0-9]+)\] )?(.+)')
MAX_BYTES = 3072
MAX_ITEMS = 20
CARD = 'PROJECT_CARD.md'
ARCHIVE = 'PROJECT_CARD_ARCHIVE.md'


@dataclass(frozen=True)
class Decision:
    job: str
    section: str
    confidence: str
    text: str
    stamp: str = ''
    replaces: tuple = ()  # (job, normalized text) pairs as of the explicit replacement

    @property
    def key(self):
        return self.job, normalized(self.text)

    @property
    def line(self):
        source = f'[{self.job}] ' if self.job else ''
        return f'- [{self.confidence}] {source}{self.text}'

    @property
    def protected(self):
        return self.confidence == 'confirmed' or self.section == SECTIONS[0]


def task_columns(conn):
    return {col[0] for col in conn.execute('SELECT * FROM tasks LIMIT 0').description}


def _stamp_column(columns):
    return 'COALESCE(handed_off_at, updated_at)' if 'handed_off_at' in columns else 'updated_at'


def _cutoff():
    return (dt.datetime.fromisoformat(now()) - dt.timedelta(days=14)).isoformat()


def dormant_filter(conn):
    return f"(status = 'handed_off' AND {_stamp_column(task_columns(conn))} < ?)", _cutoff()


def _parse(raw, result=None):
    section = SECTIONS[1]
    for line in raw.decode('utf-8-sig', errors='replace').splitlines():
        if line.startswith('## ') and line[3:].strip() in SECTIONS:
            section = line[3:].strip()
        elif line.startswith('## 已废止 · '):
            section = SECTIONS[1]
        elif (match := ENTRY.fullmatch(line)) and match[3].strip():
            yield Decision(match[2] or '', section, match[1], match[3])
        elif line.strip() and result is not None:
            result['project_card_warning'] = {'code': 'PROJECT_CARD_INVALID',
                                              'message': '有些行无法识别。请检查 .history/ 原稿，手写条目用 - [confirmed] 加正文。'}


def _read(memory, project, name):
    path = memory._guard_path((Path(project['path']) / '记忆' / name).as_posix())
    try:
        return path, read_shared_bytes(path)
    except FileNotFoundError:
        return path, None


def legacy_entries(w, project, tid):
    """Import only tagged v1 lines, never arbitrary historical task notes."""
    _, raw = _read(Memories(w), project, CARD)
    return [d for d in _parse(raw or b'') if d.job == tid]


def _render(items):
    sections = []
    for name in SECTIONS:
        lines = [item.line for item in items if item.section == name]
        sections.append('\n'.join(['## ' + name, *lines]))
    return ('\n\n'.join(sections) + '\n').encode()


def _partition(items, dormant):
    """Hard constraints first, then confirmed, recent tentative, sleeping tentative."""
    def priority(item):
        sleeping = item.job in dormant and item.confidence == 'tentative'
        return (not sleeping, item.section == SECTIONS[0], item.protected, item.stamp)

    keep = set()
    size = len(EMPTY.encode())
    for item in sorted(reversed(items), key=priority, reverse=True):
        cost = len(item.line.encode()) + 1
        if size + cost <= MAX_BYTES:
            keep.add(item.key)
            size += cost
        if len(keep) == MAX_ITEMS:
            break
    return ([d for d in items if d.key in keep], [d for d in items if d.key not in keep])


def _warning(exc):
    return {'code': 'PROJECT_CARD_UNAVAILABLE', 'message': str(exc)}


class Projection:
    """Capture rows in the task transaction. Only touch files after commit."""
    def __init__(self, w):
        self.memory = Memories(w)
        self.result = {}
        self.project = None
        self.retired = set()
        self.confirmed_job = None

    def capture(self, conn, project, columns=None):
        self.project = project
        columns = columns or task_columns(conn)
        stamp = _stamp_column(columns)
        ledger = 'card_json' if 'card_json' in columns else 'NULL'
        self.rows = conn.execute(
            f'SELECT task_id, title, status, {stamp} AS stamp, {ledger} AS ledger FROM tasks '
            f"WHERE project_id=? AND (status='handed_off' OR {ledger} IS NOT NULL) ORDER BY task_id",
            (project['project_id'],)).fetchall()

    def refresh(self, *, include_dormant=False, context=False):
        if self.project is None:
            return set()
        baseline = self.result.copy()
        for attempt in range(3):
            try:
                texts = self._refresh(include_dormant, context)
                if attempt:
                    self.result['card_notice'] = '检测到同时编辑，已重新读取并合并手写条目。' + self.result.get('card_notice', '')
                return texts
            except Exception as exc:
                # A projection failure must never roll back a committed publication.
                if isinstance(exc, Error) and exc.code == 'CONFLICT' and attempt < 2:
                    self.result.clear()
                    self.result.update(baseline)
                    continue
                self.result['project_card_warning'] = _warning(exc)
                return set()

    def _load(self):
        managed = {row['task_id'] for row in self.rows if row['ledger'] is not None}
        items = {}
        for row in self.rows:
            for fields in json.loads(row['ledger'] or '[]'):
                item = Decision(row['task_id'], *fields)
                items[item.key] = item

        files = self._merge_manual(items, managed)
        replaced = {tuple(key): item.job for item in items.values() for key in item.replaces}
        self.retired = set(replaced)
        return files, managed, items, replaced

    def replacement_targets(self, conn, project):
        """Freeze exact sources, including manual lines. Later decisions may reinstate a rule."""
        self.capture(conn, project)
        files, _, items, replaced = self._load()
        if not files:
            raise Error('CONFLICT', '暂时无法核对旧口径，请检查项目决策卡后重试。')
        return {key: item for key, item in items.items() if key not in replaced}

    def _refresh(self, include_dormant, context):
        cutoff = _cutoff()
        waiting = {row['task_id']: row for row in self.rows if row['status'] == 'handed_off'}
        dormant = {tid for tid, row in waiting.items() if row['stamp'] < cutoff}
        files, managed, items, replaced = self._load()
        retired = [(items[key], job) for key, job in replaced.items() if key in items]
        ordered = sorted((d for key, d in items.items() if key not in replaced), key=lambda d: (d.stamp, d.job))
        if self.confirmed_job:
            self.result['confirmation'] = {
                state: [d.text for d in ordered if d.job == self.confirmed_job and d.confidence == state]
                for state in ('confirmed', 'tentative')
            }
        hot, archive = _partition(ordered, dormant)
        if archive:
            self.result['card_compacted'] = {'archived': len(archive),
                                             'protected_overflow': sum(d.protected for d in archive)}
        if context:
            self._context(ordered, hot, waiting, dormant, include_dormant)
        if files and managed:
            try:
                self._write(files, hot, archive, retired)
            except (Error, OSError) as exc:
                if isinstance(exc, Error) and exc.code == 'CONFLICT':
                    raise
                self.result['project_card_warning'] = _warning(exc)
        return {normalized(d.text) for d in hot} if context else set()

    def _merge_manual(self, items, managed):
        files = {}
        for name in (ARCHIVE, CARD):
            try:
                path, raw = _read(self.memory, self.project, name)
            except (Error, OSError) as exc:
                self.result['project_card_warning'] = _warning(exc)
                files.clear()
                break
            files[name] = path, raw
            for item in _parse(raw or b'', self.result):
                if item.job not in managed:
                    items[item.key] = item
                elif item.key not in items:
                    self.result['card_notice'] = ('带任务编号的条目按任务记录恢复。手改原稿见 .history/，'
                                                  '另加手写条目请省略任务编号。')
        return files

    def _context(self, ordered, hot, waiting, dormant, include_dormant):
        visible = [d for d in hot if include_dormant or d.job not in dormant or d.confidence == 'confirmed']
        sleeping = sum(d.job in dormant and d.confidence == 'tentative' for d in ordered)
        if sleeping:
            self.result['dormant_tentative_count'] = sleeping
        pending = {d.job for d in visible if d.job in waiting and d.job not in dormant
                   and d.confidence == 'tentative'}
        recent = sorted(pending, key=lambda job: (waiting[job]['stamp'], job), reverse=True)
        self.result['pending_confirm'] = [{'task_id': job, 'title': waiting[job]['title']} for job in recent[:3]]
        self.result['project_card'] = _render(visible).decode()
        if include_dormant and sleeping:
            self.result['dormant_sources'] = sorted({d.job for d in visible if d.job in dormant
                                                     and d.confidence == 'tentative'})

    def _write(self, files, hot, archive, retired):
        # Write the archive first. Replaying the same state after interruption is a no-op.
        for name, group in ((ARCHIVE, archive), (CARD, hot)):
            path, old = files[name]
            extra = b''
            if name == ARCHIVE:
                extra = ''.join(f'\n## 已废止 · 由 {job} 替换\n{item.line}\n' for item, job in retired).encode()
            if not group and not extra and old is None:
                continue
            data = _render(group) + extra
            if old != data:
                self.memory._replace_with_history(path, old, data, True)


def card_context(w, conn, project, *, include_dormant=False):
    view = Projection(w)
    view.result = {'project_card': '', 'pending_confirm': []}
    view.capture(conn, project)
    texts = view.refresh(include_dormant=include_dormant, context=True)
    return view.result, texts, view.retired
