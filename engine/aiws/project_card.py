"""Rebuildable Markdown views of committed task decisions, under the workspace lock."""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from .core import Error, now
from .memories import Memories, normalized_decision as normalized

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
    retired_publications: tuple | None = None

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
        return path, memory.w.read_managed_bytes(path)
    except FileNotFoundError:
        return path, None


def _strongest(previous, item):
    if previous is None:
        return item
    return replace(item, section=SECTIONS[0] if previous.section == SECTIONS[0] else item.section,
                   confidence='confirmed' if previous.confidence == 'confirmed' else item.confidence)


def legacy_entries(w, project, tid):
    """Import only tagged v1 lines, never arbitrary historical task notes."""
    memory = Memories(w)
    items = {}
    for name in (ARCHIVE, CARD):
        _, raw = _read(memory, project, name)
        for item in _parse(raw or b''):
            if item.job == tid:
                items[item.key] = _strongest(items.get(item.key), item)
    return list(items.values())


def import_rows(w, project, tid, rows, stamp):
    """Claim legacy sources only after both reads succeed, keeping stronger evidence."""
    for item in legacy_entries(w, project, tid):
        row = rows.setdefault(normalized(item.text), [item.section, item.confidence, item.text, stamp])
        if item.confidence == 'confirmed':
            row[1] = 'confirmed'
        if item.section == SECTIONS[0]:
            row[0] = item.section


def legacy_publication_ids(conn, project, cutoffs):
    if not cutoffs:
        return []
    pubs = conn.execute('SELECT pub_id, note, published_at FROM publications WHERE project_id=?',
                        (project['project_id'],))
    return [pub['pub_id'] for pub in pubs if pub['published_at'] <= cutoffs.get(normalized(pub['note']), '')]


def ledger_rows(raw):
    if raw is None:
        return [], True
    data = json.loads(raw)
    return (data['pending_import'], True) if isinstance(data, dict) else (data, False)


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
        self.retired_publications = set()
        self.legacy_replacements = {}
        self.confirmed_job = None
        self.updated_task = None
        self.staged_copies = set()
        self.previous_lines = set()

    def expect_previous(self, tid, raw):
        # A legitimate promotion changes the stored line before the file is rendered.
        for fields in ledger_rows(raw)[0]:
            item = Decision(tid, *fields)
            self.previous_lines.add((item.section, item.line))

    def capture(self, conn, project, columns=None):
        self.project = project
        columns = columns or task_columns(conn)
        stamp = _stamp_column(columns)
        ledger = 'card_json' if 'card_json' in columns else 'NULL'
        self.rows = conn.execute(
            f'SELECT task_id, title, status, {stamp} AS stamp, {ledger} AS ledger FROM tasks '
            f"WHERE project_id=? AND (status='handed_off' OR {ledger} IS NOT NULL) ORDER BY task_id",
            (project['project_id'],)).fetchall()

    def finish_imports(self, conn):
        """Finish previously deferred takeovers under the workspace lock before rebuilding."""
        changed = False
        for row in self.rows:
            raw = row['ledger']
            if not raw or not raw.startswith('{'):
                continue
            records, pending = ledger_rows(raw)
            if not pending:
                continue
            rows = {normalized(record[2]): record for record in records}
            try:
                import_rows(self.memory.w, self.project, row['task_id'], rows, row['stamp'])
            except (OSError, Error) as exc:
                self.result['project_card_warning'] = _warning(exc)
                continue
            conn.execute('UPDATE tasks SET card_json=? WHERE task_id=? AND card_json=?',
                         (json.dumps(list(rows.values()), ensure_ascii=False), row['task_id'], raw))
            changed = True
        if changed:
            self.capture(conn, self.project)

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
        managed = set()
        items = {}
        for row in self.rows:
            records, pending = ledger_rows(row['ledger'])
            if not pending:
                managed.add(row['task_id'])
            for fields in records:
                item = Decision(row['task_id'], *fields)
                items[item.key] = item

        replaced = {tuple(key): item.job for item in items.values() for key in item.replaces}
        self.retired = set(replaced)
        files = self._merge_manual(items, managed)
        self.retired_publications = {pub for item in items.values() for pub in item.retired_publications or ()}
        # For older ledgers the only available cutoff is the replacement row's timestamp.
        self.legacy_replacements = {text: item.stamp for item in items.values()
                                    if item.retired_publications is None for _, text in item.replaces}
        return files, items, replaced

    def replacement_targets(self, conn, project):
        """Freeze exact sources, including manual lines. Later decisions may reinstate a rule."""
        self.capture(conn, project)
        files, items, replaced = self._load()
        if not files:
            raise Error('CONFLICT', '暂时无法核对旧口径，请检查项目决策卡后重试。')
        return {key: item for key, item in items.items() if key not in replaced}

    def _refresh(self, include_dormant, context):
        cutoff = _cutoff()
        waiting = {row['task_id']: row for row in self.rows if row['status'] == 'handed_off'}
        dormant = {tid for tid, row in waiting.items() if row['stamp'] < cutoff}
        files, items, replaced = self._load()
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
        ledgers = [row['ledger'] for row in self.rows if row['ledger']]
        if files and ledgers and not any(raw.startswith('{') for raw in ledgers):
            try:
                self._write(files, hot, archive, retired)
            except (Error, OSError) as exc:
                if isinstance(exc, Error) and exc.code == 'CONFLICT':
                    raise
                self.result['project_card_warning'] = _warning(exc)
        return {normalized(d.text) for d in hot} if context else set()

    def _merge_manual(self, items, managed):
        files = {}
        recorded = set(items)
        for name in (ARCHIVE, CARD):
            try:
                path, raw = _read(self.memory, self.project, name)
            except (Error, OSError) as exc:
                self.result['project_card_warning'] = _warning(exc)
                files.clear()
                break
            files[name] = path, raw
            copies = self.staged_copies.copy() if name == ARCHIVE else set()
            for item in _parse(raw or b'', self.result):
                if (item.section, item.line) in copies:
                    copies.remove((item.section, item.line))
                    continue
                if item.job not in managed:
                    if item.key not in recorded:
                        items[item.key] = _strongest(items.get(item.key), item) if item.job else item
                elif ((item.section, item.line) not in self.previous_lines
                      and (item.key not in items or item.line != items[item.key].line
                           or (item.key not in self.retired and item.section != items[item.key].section))):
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
        archive_path, old_archive = files[ARCHIVE]
        card_path, old_card = files[CARD]
        extra = ''.join(f'\n## 已废止 · 由 {job} 替换\n{item.line}\n' for item, job in retired).encode()
        final = _render(archive) + extra
        card = _render(hot)
        # Stage demotions without removing the only copy of any promoted manual
        # line. A crash anywhere leaves a union that _merge_manual can de-duplicate.
        if old_card != card and (hot or old_card is not None):
            cold_keys = {item.key for item in _parse(old_archive or b'')}
            promotions = [item for item in hot if item.key in cold_keys]
            staged = _render([*archive, *promotions]) + extra
            if (archive or extra) and old_archive != staged:
                self.memory._replace_with_history(archive_path, old_archive, staged, True)
                old_archive = staged
                # On conflict, read these rows from the edited main card only. Preserve
                # pre-existing archive rows and any new or modified external lines.
                self.staged_copies.update((item.section, item.line) for item in archive
                                          if not item.job and item.key not in cold_keys)
            self.memory._replace_with_history(card_path, old_card, card, True)
            self.staged_copies.clear()
        if (archive or extra or old_archive is not None) and old_archive != final:
            self.memory._replace_with_history(archive_path, old_archive, final, True)


def card_context(w, conn, project, *, include_dormant=False):
    view = Projection(w)
    view.result = {'project_card': '', 'pending_confirm': []}
    view.capture(conn, project)
    view.finish_imports(conn)
    texts = view.refresh(include_dormant=include_dormant, context=True)
    view.retired_publications.update(legacy_publication_ids(conn, project, view.legacy_replacements))
    return view.result, texts, view.retired, view.retired_publications
