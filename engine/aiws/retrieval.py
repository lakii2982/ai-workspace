"""Document extraction, CJK-aware full-text index and bounded document reads (AIWS v2).

Everything is parsed from in-memory bytes (no temp files) under hard resource
limits. The index lives in the single workspace SQLite database
(``doc_files`` / ``doc_chunks`` / ``doc_fts``).
"""
from __future__ import annotations

import difflib
import io
import os
import re
import sqlite3
import zipfile
from html.parser import HTMLParser
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from .core import Error, now, sha256_bytes
from .files import walk_visible_files
from .platform_runtime import comparison_path, is_path_alias, read_shared_bytes, resolve_path

if TYPE_CHECKING:
    from .core import Workspace

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 200
MAX_PDF_OPERATIONS = 200_000
MAX_DOCX_BLOCKS = 50_000
MAX_DOCX_TEXT_PARTS = 250_000
MAX_XLSX_CELLS = 50_000
MAX_XLSX_XML_ELEMENTS = 500_000
MAX_TEXT_CHARS = 2_000_000
MAX_UNZIPPED_BYTES = 200 * 1024 * 1024  # zip-bomb guard for docx / xlsx
CHUNK_STORE_CHARS = 4000
MAX_WARNINGS = 50
MAX_DIFF_LINES = 2000  # bounds the work done by SequenceMatcher
MAX_DIFF_CHARS = 128_000  # per side, including any locator prefixes
# Keep plain 1-based chunk numbers and encode partial positions as integers
# for callers that pass the returned next_start through JSON, MCP, or CLI.
_READ_CURSOR_STRIDE = 1 << 22  # larger than the maximum number of extracted chunks

SUPPORTED_SUFFIXES = frozenset({'.md', '.txt', '.html', '.htm', '.docx', '.xlsx', '.pdf'})
PRUNED_DIRS = frozenset({'记忆', '历史版本'})
DRAFTS_DIR = '工作'
PUBLIC_ROOTS = (
    ('public:公共资料', '公共资料'),
    ('public:公司知识', '公司知识'),
    ('public:专业知识', '专业知识'),
)

_TOKEN_RE = re.compile(r'[A-Za-z0-9_]+|[\u4e00-\u9fff]+')
_CJK_RE = re.compile(r'[\u4e00-\u9fff]+')


def _int_arg(value, field: str, low: int, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        bound = f'{low}..{high}' if high is not None else f'>= {low}'
        raise Error('INVALID_ARGUMENT', f'{field} must be an integer {bound}')
    return value


# --------------------------------------------------------------------- tokens
def cjk_index_text(text: str) -> str:
    """Tokenize for FTS5 ``unicode61`` so 1- and 2-char CJK queries match.

    ASCII/alphanumeric runs are lowercased. Every CJK run is emitted as all of
    its single characters plus all overlapping 2-char bigrams.
    """
    out: list[str] = []
    for run in _TOKEN_RE.findall(text):
        if _CJK_RE.fullmatch(run):
            out.extend(run)
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            out.append(run.lower())
    return ' '.join(out)


def _query_tokens(term: str) -> list[str]:
    """FTS5 query tokens for one search term (a superset filter; verified later)."""
    tokens: list[str] = []
    for run in _TOKEN_RE.findall(term):
        if _CJK_RE.fullmatch(run):
            grams = [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
            tokens.extend(f'"{gram}"' for gram in grams)
        else:
            tokens.append(f'"{run.lower()}"*')
    return tokens


# ----------------------------------------------------------------------- html
def _clean_html_text(parts) -> str:
    return re.sub(r'\s+', ' ', ''.join(parts)).strip()


class _HTMLExtractor(HTMLParser):
    """Visible HTML text only; scripts and styles are ignored, nothing is executed."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[tuple[str, str]] = []
        self.ignored = 0
        self.in_head = 0
        self.in_title = 0
        self.title: list[str] = []
        self.headings: list[tuple[str, list[str]]] = []
        self.body: list[str] = []
        self.tables: list[dict] = []
        self.cells: list[tuple[int, int, int, list[str]]] = []
        self.title_count = 0
        self.heading_counts: dict[str, int] = {}
        self.table_count = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ('script', 'style'):
            self.ignored += 1
            return
        if self.ignored:
            return
        if tag == 'head':
            self.in_head += 1
        elif tag == 'title':
            self.in_title += 1
            self.title = []
        elif tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self.headings.append((tag, []))
            self.body.append('\n')
        elif tag == 'table':
            self.table_count += 1
            self.tables.append({'number': self.table_count, 'row': 0, 'cell': 0})
            self.body.append('\n')
        elif tag == 'tr' and self.tables:
            self._close_cell()
            self.tables[-1]['row'] += 1
            self.tables[-1]['cell'] = 0
        elif tag in ('td', 'th') and self.tables:
            self._close_cell()
            table = self.tables[-1]
            table['cell'] += 1
            self.cells.append((table['number'], table['row'], table['cell'], []))
        elif tag == 'br':
            self._append('\n')

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ('script', 'style'):
            if self.ignored:
                self.ignored -= 1
            return
        if self.ignored:
            return
        if tag == 'head':
            self.in_head = max(0, self.in_head - 1)
        elif tag == 'title':
            text = _clean_html_text(self.title)
            if text:
                self.title_count += 1
                self.out.append((f'html:title:{self.title_count}', text))
            self.title = []
            self.in_title = max(0, self.in_title - 1)
        elif tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') and self.headings:
            level, parts = self.headings.pop()
            text = _clean_html_text(parts)
            if text:
                self.heading_counts[level] = self.heading_counts.get(level, 0) + 1
                self.out.append((f'heading:{level}:{self.heading_counts[level]}', text))
        elif tag in ('td', 'th', 'tr', 'table') and self.tables:
            self._close_cell()
            if tag == 'table':
                self.tables.pop()
                self.body.append('\n')

    def _close_cell(self):
        if self.cells and self.tables and self.cells[-1][0] == self.tables[-1]['number']:
            number, row, cell, parts = self.cells.pop()
            text = _clean_html_text(parts)
            if text:
                self.out.append((f'table:{number}/row:{row}/cell:{cell}', text))

    def handle_data(self, data):
        if not self.ignored:
            self._append(data)

    def _append(self, data):
        if self.in_title:
            self.title.append(data)
        if self.headings:
            self.headings[-1][1].append(data)
        if self.cells:
            self.cells[-1][3].append(data)
        if not (self.in_head or self.in_title or self.headings or self.cells):
            self.body.append(data)

    def chunks(self) -> list[tuple[str, str]]:
        body = _clean_html_text(self.body)
        return self.out + ([('html:body:1', body)] if body else [])


# ----------------------------------------------------------------- extraction
def _decode_text(data: bytes, warnings: list[str]) -> str:
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        warnings.append('File is not valid UTF-8; undecodable bytes were replaced')
        return data.decode('utf-8', errors='replace')


def _check_zip(data: bytes, suffix: str) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        total = sum(info.file_size for info in archive.infolist())
    if total > MAX_UNZIPPED_BYTES:
        raise Error('PARSE_LIMITED', f'{suffix} expands beyond {MAX_UNZIPPED_BYTES // (1024 * 1024)} MiB')


class _TextBudget:
    """Retain only the readable prefix and tell extractors when to stop."""

    def __init__(self, warnings: list[str]):
        self.chunks: list[tuple[str, str]] = []
        self.remaining = MAX_TEXT_CHARS
        self.warnings = warnings

    def add(self, locator: str, text: str) -> bool:
        if not text or (len(text) <= self.remaining and text.isspace()):
            return True
        prefix = text[:self.remaining]
        if prefix:
            self.chunks.append((locator, prefix))
            self.remaining -= len(prefix)
        if len(prefix) == len(text):
            return True
        self.warnings.append(f'Text truncated after {MAX_TEXT_CHARS} characters')
        return False


def _docx_paragraph_parts(paragraph):
    from docx.oxml.ns import qn

    run, hyperlink = qn('w:r'), qn('w:hyperlink')
    visible = {qn(f'w:{tag}') for tag in ('br', 'cr', 'noBreakHyphen', 'ptab', 't', 'tab')}
    for child in paragraph.iterchildren(run, hyperlink):
        runs = (child,) if child.tag == run else child.iterchildren(run)
        for element in runs:
            for part in element.iterchildren(*visible):
                yield str(part)


def _docx_blocks(body):
    from docx.oxml.ns import qn

    p, tbl, tr, tc = (qn(f'w:{tag}') for tag in ('p', 'tbl', 'tr', 'tc'))
    for i, paragraph in enumerate(body.iterchildren(p), 1):
        yield f'paragraph:{i}', _docx_paragraph_parts(paragraph)
    for t, table in enumerate(body.iterchildren(tbl), 1):
        previous = {}
        for r, row in enumerate(table.iterchildren(tr), 1):
            # Keep the same grid positions for merged cells without expanding a whole row.
            current = {}
            grid_before = column = row.grid_before
            for cell in row.iterchildren(tc):
                content = previous.get(column, cell) if cell.vMerge == 'continue' else cell
                for _ in range(cell.grid_span):
                    current[column] = content
                    column += 1
                    yield f'table:{t}/row:{r}/cell:{column - grid_before}', _docx_cell_parts(content, p)
            previous = current
            if not current:
                # Empty rows also consume scan work.
                yield None, ()


def _docx_cell_parts(cell, paragraph_tag):
    for i, paragraph in enumerate(cell.iterchildren(paragraph_tag)):
        if i:
            yield '\n'
        yield from _docx_paragraph_parts(paragraph)


def _extract_docx(data: bytes, warnings: list[str]) -> list[tuple[str, str]]:
    from docx import Document

    _check_zip(data, '.docx')
    doc = Document(io.BytesIO(data))
    budget = _TextBudget(warnings)
    text_parts = iter(range(MAX_DOCX_TEXT_PARTS))
    for i, (locator, parts) in enumerate(_docx_blocks(doc._element.body)):
        if i >= MAX_DOCX_BLOCKS:
            warnings.append(f'DOCX truncated after {MAX_DOCX_BLOCKS} paragraph and cell positions')
            break
        remaining = budget.remaining + 1
        pieces = []
        for part in parts:
            if next(text_parts, None) is None:
                budget.add(locator, ''.join(pieces))
                warnings.append(f'DOCX truncated after scanning {MAX_DOCX_TEXT_PARTS} text fragments')
                return budget.chunks
            if part:
                pieces.append(part[:remaining])
                remaining -= len(pieces[-1])
            if not remaining:
                break
        if not budget.add(locator, ''.join(pieces)):
            break
    return budget.chunks


def _xlsx_cells(sheets, warnings):
    from lxml.etree import iterparse
    from openpyxl.worksheet._reader import CELL_TAG, ROW_TAG, WorkSheetParser

    # Worksheet.iter_rows() pads the reported dimensions. Walk the XML instead
    # so a cell at the bottom right costs one position, just like a cell at A1.
    elements = 0
    for ws in sheets:
        with ws._get_source() as source:
            parser = WorkSheetParser(
                source, ws._shared_strings, epoch=ws.parent.epoch,
                date_formats=ws.parent._date_formats, timedelta_formats=ws.parent._timedelta_formats,
            )
            active_cell = False
            for event, element in iterparse(source, events=('start', 'end'), resolve_entities=False):
                if event == 'start':
                    elements += 1
                    if elements > MAX_XLSX_XML_ELEMENTS:
                        warnings.append(f'XLSX truncated after scanning {MAX_XLSX_XML_ELEMENTS} XML elements')
                        return
                    if element.tag == ROW_TAG:
                        parser.row_counter = int(element.get('r', parser.row_counter + 1))
                        parser.col_counter = 0
                    elif element.tag == CELL_TAG:
                        active_cell = True
                    continue
                if element.tag == CELL_TAG:
                    active_cell = False
                    yield ws.title, parser, element
                if not active_cell:
                    parent = element.getparent()
                    if parent is not None:
                        parent.remove(element)


def _extract_xlsx(data: bytes, sheet: str | None, warnings: list[str]) -> list[tuple[str, str]]:
    from contextlib import closing

    from openpyxl import load_workbook
    from openpyxl.utils.cell import get_column_letter

    _check_zip(data, '.xlsx')
    wb = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
    try:
        if sheet is not None:
            if sheet not in wb.sheetnames:
                raise Error('NOT_FOUND', f'Sheet not found: {sheet}')
            sheets = [ws for ws in wb.worksheets if ws.title == sheet]
        else:
            sheets = list(wb.worksheets)
        budget = _TextBudget(warnings)
        with closing(_xlsx_cells(sheets, warnings)) as cells:
            for i, (title, parser, element) in enumerate(cells):
                if i >= MAX_XLSX_CELLS:
                    warnings.append(f'XLSX truncated after {MAX_XLSX_CELLS} cells')
                    break
                previous_column = parser.col_counter
                cell = parser.parse_cell(element)
                value = cell['value']
                if value is None:
                    continue
                if cell['data_type'] == 'f':
                    text = value if isinstance(value, str) else getattr(value, 'text', '[data table formula]')
                    parser.data_only = True
                    parser.col_counter = previous_column
                    cached = parser.parse_cell(element)['value']
                    parser.data_only = False
                    if cached is not None:
                        text = f'{text} [cached: {cached}]'
                else:
                    text = str(value)
                coord = f"{get_column_letter(cell['column'])}{cell['row']}"
                if not budget.add(f'{title}!{coord}', text):
                    break
        return budget.chunks
    finally:
        wb.close()


class _PDFLimit(MemoryError):
    """Stop pypdf visitors, including visitors inside nested PDF forms."""


def _pdf_pages(reader, root):
    from pypdf import PageObject
    from pypdf.generic import DictionaryObject

    # reader.pages flattens the entire page tree on first access.
    entries = iter(range(10_000))
    inherited_keys = ('/Resources', '/MediaBox', '/CropBox', '/Rotate')

    def walk(ref, inherited, depth):
        if depth > 100 or next(entries, None) is None:
            raise _PDFLimit('PDF page tree scan limit reached (truncated)')
        node = ref.get_object()
        if not isinstance(node, DictionaryObject):
            return
        kind = node.get('/Type')
        if kind == '/Pages' or (kind is None and '/Kids' in node):
            inherited = inherited | {key: node.raw_get(key) for key in inherited_keys if key in node}
            for child in node['/Kids']:
                yield from walk(child, inherited, depth + 1)
        elif kind == '/Page' or kind is None:
            page = PageObject(reader)
            page.indirect_reference = getattr(node, 'indirect_reference', None)
            page.update({key: val for key, val in inherited.items() if key not in node})
            page.update(node)
            yield page

    yield from walk(root, {}, 0)


def _extract_pdf(data: bytes, warnings: list[str]) -> list[tuple[str, str]]:
    from pypdf import PdfReader, apply_configuration

    with apply_configuration(
        stream_parsing_work_maximum_count=MAX_PDF_OPERATIONS,
        stream_decoding_work_maximum_length=MAX_FILE_BYTES,
        array_based_stream_maximum_output_length=MAX_FILE_BYTES,
        zlib_maximum_output_length=MAX_FILE_BYTES,
    ), PdfReader(io.BytesIO(data)) as reader:
        return _read_pdf_pages(reader, warnings)


def _read_pdf_pages(reader, warnings: list[str]) -> list[tuple[str, str]]:
    from pypdf.errors import LimitReachedError

    if reader.is_encrypted:
        try:
            ok = reader.decrypt('')
        except Exception as exc:
            raise Error('PARSE_LIMITED', 'PDF is encrypted') from exc
        if not ok:
            raise Error('PARSE_LIMITED', 'PDF is encrypted')
    root = reader.root_object['/Pages']
    budget = _TextBudget(warnings)
    operations = 0

    def visit_operator(*_):
        nonlocal operations
        operations += 1
        if operations > MAX_PDF_OPERATIONS:
            raise _PDFLimit('PDF content operation limit reached (truncated)')

    try:
        for n, page in enumerate(_pdf_pages(reader, root), 1):
            if n > MAX_PDF_PAGES:
                total = root.get('/Count', 0)
                description = f'{total} pages' if isinstance(total, int) and total >= n else f'at least {n} pages'
                warnings.append(f'PDF has {description}; only the first {MAX_PDF_PAGES} were read (truncated)')
                break
            if not budget.remaining:
                warnings.append(f'Text truncated after {MAX_TEXT_CHARS} characters')
                break
            pieces = []
            remaining = budget.remaining

            def visit_text(text, *_):
                nonlocal remaining
                if text:
                    pieces.append(text[:remaining])
                    remaining -= len(pieces[-1])
                    if len(pieces[-1]) < len(text):
                        raise _PDFLimit(f'Text truncated after {MAX_TEXT_CHARS} characters')

            try:
                text = page.extract_text(visitor_operand_before=visit_operator, visitor_text=visit_text) or ''
            except _PDFLimit as exc:
                budget.add(f'page:{n}', ''.join(pieces))
                warnings.append(str(exc))
                break
            except LimitReachedError:
                warnings.append(f'PDF page {n} exceeded parsing limits (truncated)')
                break
            except Exception:
                warnings.append(f'PDF page {n} could not be read (skipped)')
                continue
            if not text or text.isspace():
                warnings.append(f'PDF page {n} has no extractable text (skipped)')
            elif not budget.add(f'page:{n}', text):
                break
    except _PDFLimit as exc:
        warnings.append(str(exc))
    if not budget.chunks:
        message = next((warning for warning in warnings if 'truncated' in warning), None)
        raise Error('PARSE_LIMITED', message or 'PDF has no extractable text on any scanned page; OCR required')
    return budget.chunks


def _cap_chunks(chunks: list[tuple[str, str]], warnings: list[str]) -> list[tuple[str, str]]:
    budget = _TextBudget(warnings)
    for locator, text in chunks:
        if not budget.add(locator, text):
            break
    return budget.chunks


def extract_bytes(data: bytes, suffix: str, *, sheet: str | None = None) -> tuple[list[tuple[str, str]], list[str]]:
    """Extract ``(locator, text)`` chunks from in-memory file bytes.

    Returns ``(chunks, warnings)``. Raises ``PARSE_LIMITED`` (too big / nothing
    extractable), ``PARSE_UNSUPPORTED`` or ``PARSE_ERROR`` (corrupt input).
    """
    if len(data) > MAX_FILE_BYTES:
        raise Error('PARSE_LIMITED', f'File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB limit')
    suffix = (suffix or '').lower()
    if suffix and not suffix.startswith('.'):
        suffix = '.' + suffix
    if suffix not in SUPPORTED_SUFFIXES:
        raise Error('PARSE_UNSUPPORTED', f'Unsupported format: {suffix}')
    warnings: list[str] = []
    try:
        if suffix in ('.md', '.txt'):
            text = _decode_text(data, warnings)
            if len(text) > MAX_TEXT_CHARS:
                warnings.append(f'Text truncated after {MAX_TEXT_CHARS} characters')
                text = text[:MAX_TEXT_CHARS]
            chunks = [(f'line:{i}', line) for i, line in enumerate(text.splitlines(), 1) if line.strip()]
        elif suffix in ('.html', '.htm'):
            parser = _HTMLExtractor()
            parser.feed(_decode_text(data, warnings))
            parser.close()
            chunks = _cap_chunks(parser.chunks(), warnings)
        elif suffix == '.docx':
            chunks = _extract_docx(data, warnings)
        elif suffix == '.xlsx':
            chunks = _extract_xlsx(data, sheet, warnings)
        else:
            chunks = _extract_pdf(data, warnings)
    except Error:
        raise
    except Exception as exc:
        raise Error('PARSE_ERROR', f'Cannot read {suffix} file: {type(exc).__name__}') from exc
    return chunks, warnings


def _read_limited(path: Path) -> bytes:
    """Read a file for parsing, refusing oversized files before loading them."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise Error('NOT_FOUND', f'Cannot read file: {path.name}') from exc
    if size > MAX_FILE_BYTES:
        raise Error('PARSE_LIMITED', f'File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB limit')
    try:
        return read_shared_bytes(path)
    except OSError as exc:
        raise Error('NOT_FOUND', f'Cannot read file: {path.name}') from exc


def _split_text(text: str, size: int = CHUNK_STORE_CHARS) -> list[str]:
    if len(text) <= size:
        return [text]
    return [text[i:i + size] for i in range(0, len(text), size)]


def _snippet(text: str, terms: list[str], width: int = 160) -> str:
    flat = re.sub(r'\s+', ' ', text).strip()
    lowered = flat.lower()
    pos = -1
    for term in terms:
        pos = lowered.find(term.lower())
        if pos >= 0:
            break
    if pos < 0:
        return flat[:width]
    start = max(0, pos - width // 4)
    piece = flat[start:start + width]
    return ('…' if start > 0 else '') + piece + ('…' if start + width < len(flat) else '')


# ------------------------------------------------------------------ retrieval
class Retrieval:
    """Incremental document index, search and bounded document reads."""

    def __init__(self, w: Workspace):
        self.w = w

    # ------------------------------------------------------------------ roots
    def _projects(self, project_id=None) -> list[tuple[str, str]]:
        if project_id is not None and (not isinstance(project_id, str) or not project_id):
            raise Error('INVALID_ARGUMENT', 'project_id must be a non-empty string')
        with self.w.db().connect() as conn:
            if project_id is not None:
                row = conn.execute('SELECT project_id, path FROM projects WHERE project_id = ?', (project_id,)).fetchone()
                if row is None:
                    raise Error('NOT_FOUND', 'Unknown project')
                rows = [row]
            else:
                rows = conn.execute('SELECT project_id, path FROM projects ORDER BY project_id').fetchall()
        return [(row['project_id'], Path(row['path']).as_posix()) for row in rows]

    def _scopes(self, project_id, include_public: bool, include_drafts: bool):
        """Return [(root_key, workspace-relative base, prune_drafts)] to index/search."""
        scopes = []
        for pid, rel in self._projects(project_id):
            scopes.append((f'project:{pid}', rel, True))
            if include_drafts:
                scopes.append((f'project:{pid}:drafts', f'{rel}/{DRAFTS_DIR}', False))
        if include_public:
            for key, rel in PUBLIC_ROOTS:
                scopes.append((key, rel, False))
        return scopes

    # ------------------------------------------------------------------- walk
    def _walk(self, rel_base: str, prune_drafts: bool) -> dict[str, tuple[Path, os.stat_result]]:
        base = self.w.path(rel_base)
        found: dict[str, tuple[Path, os.stat_result]] = {}
        if not base.is_dir() or is_path_alias(base):
            return found
        # scandir returns paths prefixed by exactly the directory string it received.
        prefix = str(base) + os.sep
        for path, info in walk_visible_files(
            base, exclude_dirs=PRUNED_DIRS, exclude_top=(DRAFTS_DIR,) if prune_drafts else (), skip_errors=True,
        ):
            if os.path.splitext(path)[1].lower() in SUPPORTED_SUFFIXES:
                relative = path.removeprefix(prefix).replace(os.sep, '/')
                found[f'{rel_base}/{relative}'] = (Path(path), info)
        return found

    # ------------------------------------------------------------------ index
    @staticmethod
    def _delete_path(conn, root_key: str, rel: str) -> None:
        conn.execute(
            'DELETE FROM doc_fts WHERE rowid IN (SELECT chunk_id FROM doc_chunks WHERE root_key = ? AND rel_path = ?)',
            (root_key, rel),
        )
        conn.execute('DELETE FROM doc_chunks WHERE root_key = ? AND rel_path = ?', (root_key, rel))
        conn.execute('DELETE FROM doc_files WHERE root_key = ? AND rel_path = ?', (root_key, rel))

    def _index_file(self, conn, root_key: str, rel: str, path: Path, info: os.stat_result) -> str:
        """Parse one file and replace its index rows. Returns its warning text."""
        status, warning, sha, chunks = 'indexed', '', '', []
        try:
            if info.st_size > MAX_FILE_BYTES:
                status = 'skipped'
                warning = f'File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB limit (not indexed)'
            else:
                data = read_shared_bytes(path)
                sha = sha256_bytes(data)
                chunks, warns = extract_bytes(data, path.suffix)
                del data
                warning = '; '.join(warns)
        except Error as exc:
            status, warning, chunks = 'error', f'{exc.code}: {exc.message}', []
        except OSError as exc:
            # Unreadable right now (locked/removed): leave no row so a later run retries.
            return f'Cannot read file: {type(exc).__name__}'
        title = Path(rel).name
        title_fts = cjk_index_text(title)
        # Keep the read, extraction and tokenization outside BEGIN IMMEDIATE.
        # Only one document's parsed representation survives until commit.
        rows = [(locator if k == 1 else f'{locator}#{k}', piece, cjk_index_text(piece))
                for locator, text in chunks for k, piece in enumerate(_split_text(text), 1)]
        del chunks
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            self._delete_path(conn, root_key, rel)
            conn.execute(
                'INSERT INTO doc_files(root_key, rel_path, mtime_ns, size, sha256, status, warning, indexed_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (root_key, rel, info.st_mtime_ns, info.st_size, sha, status, warning, now()),
            )
            for location, piece, tokens in rows:
                cur = conn.execute(
                    'INSERT INTO doc_chunks(root_key, rel_path, title, locator, text, sha256) VALUES (?, ?, ?, ?, ?, ?)',
                    (root_key, rel, title, location, piece, sha),
                )
                cid = cur.lastrowid
                conn.execute(
                    'INSERT INTO doc_fts(rowid, chunk_id, root_key, title, text) VALUES (?, ?, ?, ?, ?)',
                    (cid, cid, root_key, title_fts, tokens),
                )
        return warning

    def update_index(self, project_id=None, *, include_public=False, include_drafts=False) -> dict:
        scopes = self._scopes(project_id, include_public, include_drafts)
        indexed = 0
        stale = []
        pending = []
        warnings = {}
        with self.w.lock('retrieval-index'):
            # Discover changes before taking SQLite's writer lock. A hot search needs no writes.
            with self.w.db().connect() as conn:
                for root_key, rel_base, prune in scopes:
                    existing = {
                        row['rel_path']: row for row in conn.execute(
                            'SELECT rel_path, mtime_ns, size, warning FROM doc_files WHERE root_key = ?', (root_key,)
                        )
                    }
                    seen = self._walk(rel_base, prune)
                    stale.extend((root_key, rel) for rel in existing.keys() - seen.keys())
                    indexed += len(seen)
                    for rel in sorted(seen):
                        path, info = seen[rel]
                        cached = existing.get(rel)
                        if cached and (cached['mtime_ns'], cached['size']) == (info.st_mtime_ns, info.st_size):
                            if cached['warning']:
                                warnings[root_key, rel] = cached['warning']
                        else:
                            pending.append((root_key, rel, path, info))
                            warnings[root_key, rel] = ''  # preserve scan order alongside cached warnings
                if project_id is None:
                    stale.extend(self._orphan_paths(conn))
            if stale or pending:
                with self.w.db().connect(write=True) as conn:
                    # Reuse the connection, not its initial writer transaction.
                    conn.commit()
                    for start in range(0, len(stale), 32):
                        with conn:
                            conn.execute('BEGIN IMMEDIATE')
                            for root_key, rel in stale[start:start + 32]:
                                self._delete_path(conn, root_key, rel)
                    for root_key, rel, path, info in pending:
                        try:
                            warnings[root_key, rel] = self._index_file(conn, root_key, rel, path, info)
                        except (sqlite3.IntegrityError, sqlite3.DataError, ValueError, RuntimeError) as exc:
                            # The per-file transaction restored the old rows. Retry on the next scan.
                            warnings[root_key, rel] = f'Index failed: {type(exc).__name__}: {exc}'
        messages = [f'{rel}: {warning}' for (_, rel), warning in warnings.items() if warning]
        if len(messages) > MAX_WARNINGS:
            extra = len(messages) - MAX_WARNINGS
            messages = messages[:MAX_WARNINGS] + [f'... and {extra} more warnings']
        return {'indexed_files': indexed, 'updated_files': len(pending), 'removed_files': len(stale), 'warnings': messages}

    @staticmethod
    def _orphan_paths(conn):
        """Find indexed scopes belonging to removed projects, including unrequested drafts."""
        projects = {row['project_id'] for row in conn.execute('SELECT project_id FROM projects')}
        for row in conn.execute("SELECT DISTINCT root_key FROM doc_files WHERE root_key LIKE 'project:%'"):
            key = row['root_key']
            if key[len('project:'):].removesuffix(':drafts') not in projects:
                for item in conn.execute('SELECT rel_path FROM doc_files WHERE root_key = ?', (key,)):
                    yield key, item['rel_path']

    # ----------------------------------------------------------------- search
    def search(
        self,
        query: str,
        project_id=None,
        *,
        include_public=False,
        include_drafts=False,
        limit=20,
        offset=0,
    ) -> dict:
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
            raise Error('INVALID_ARGUMENT', 'query must be 1-500 characters')
        _int_arg(limit, 'limit', 1, 100)
        _int_arg(offset, 'offset', 0)
        report = self.update_index(project_id, include_public=include_public, include_drafts=include_drafts)
        root_keys = [key for key, _, _ in self._scopes(project_id, include_public, include_drafts)]
        terms = [t.casefold() for t in query.split()]
        matches: list[dict] = []
        total = 0
        if root_keys:
            tokens = [token for term in terms for token in _query_tokens(term)]
            params = list(root_keys)
            source = 'doc_chunks c'
            where = f'c.root_key IN ({",".join("?" * len(root_keys))})'
            if tokens:
                source = 'doc_fts JOIN doc_chunks c ON c.chunk_id = doc_fts.rowid'
                where += ' AND doc_fts MATCH ?'
                params.append(' AND '.join(tokens))

            def exact_match(title, text):
                haystack = f'{title}\n{text}'.casefold()
                return all(term in haystack for term in terms)

            # FTS is only a candidate filter. Verify substrings before counting or paging.
            # Keep just IDs and sort keys for hits, and return a count even for an empty page.
            sql = f"""
                WITH hits AS (
                    SELECT c.chunk_id, c.rel_path FROM {source}
                    WHERE {where} AND exact_match(c.title, c.text)
                ), page AS (
                    SELECT chunk_id FROM hits ORDER BY rel_path, chunk_id LIMIT ? OFFSET ?
                )
                SELECT counts.total, c.* FROM (SELECT COUNT(*) AS total FROM hits) counts
                LEFT JOIN page ON true LEFT JOIN doc_chunks c ON c.chunk_id = page.chunk_id
                ORDER BY c.rel_path, c.chunk_id
            """
            with self.w.db().connect() as conn:
                conn.create_function('exact_match', 2, exact_match, deterministic=True)
                for row in conn.execute(sql, (*params, limit, min(offset, 2**63 - 1))):
                    total = row['total']
                    if row['chunk_id'] is None:
                        continue
                    key = row['root_key']
                    pid = key[len('project:'):].removesuffix(':drafts') if key.startswith('project:') else None
                    matches.append(
                        {
                            'rel_path': row['rel_path'],
                            'abs_path': str(self.w.root / row['rel_path']),
                            'project_id': pid,
                            'title': row['title'],
                            'locator': row['locator'],
                            'snippet': _snippet(row['text'], terms),
                            'sha256': row['sha256'],
                        }
                    )
        has_more = total > offset + len(matches)
        return {
            'matches': matches,
            'total': total,
            'has_more': has_more,
            'next_offset': offset + len(matches) if has_more else None,
            'warnings': report['warnings'],
        }

    # ------------------------------------------------------------------- read
    def _resolve(self, path, project_id) -> tuple[str, Path]:
        """Resolve an absolute, workspace-relative or project-relative path to (rel, abs)."""
        if not isinstance(path, str) or not path.strip():
            raise Error('INVALID_ARGUMENT', 'path must be a non-empty string')
        path = path.strip()
        raw = Path(path.replace('\\', '/'))
        if '..' in raw.parts or '\x00' in path:
            raise Error('OUT_OF_ROOT', 'Paths cannot contain parent traversal or null bytes')
        project_rel = None
        if project_id is not None:
            (_, project_path), = self._projects(project_id)
            project_rel = Path(project_path)
            project_root = self.w.path(project_rel)
            if project_root != self.w.root / project_rel:
                raise Error('OUT_OF_ROOT', 'Project directory resolves outside its assigned path')
        if raw.is_absolute():
            try:
                rel = comparison_path(resolve_path(raw)).relative_to(comparison_path(self.w.root))
            except ValueError as exc:
                raise Error('OUT_OF_ROOT', 'Absolute path is outside the workspace') from exc
        else:
            if raw.anchor or PureWindowsPath(path).drive:
                raise Error('OUT_OF_ROOT', 'Path has an invalid drive or anchor')
            rel = raw
            if project_rel is not None and not raw.is_relative_to(project_rel):
                rel = project_rel / raw
        target = self.w.path(rel)
        if project_rel is not None and not (
            rel.is_relative_to(project_rel) and target.is_relative_to(project_root)
        ):
            raise Error('OUT_OF_ROOT', 'Path escapes the requested project')
        if not target.is_file():
            raise Error('NOT_FOUND', f'File not found: {path}')
        return rel.as_posix(), target

    @staticmethod
    def _diff_lines(chunks: list[tuple[str, str]]) -> tuple[list[str], bool]:
        lines: list[str] = []
        remaining = MAX_DIFF_CHARS
        for locator, text in chunks:
            prefix = f'{locator}: ' if '!' in locator else ''
            if len(lines) >= MAX_DIFF_LINES or remaining <= len(prefix):
                return lines, True
            window = text[:remaining + 1]
            for line in window.splitlines():
                size = len(prefix) + len(line) + 1
                if len(lines) >= MAX_DIFF_LINES:
                    return lines, True
                if size > remaining:
                    if remaining > len(prefix) + 1:
                        lines.append(prefix + line[:remaining - len(prefix) - 1])
                    return lines, True
                lines.append(prefix + line)
                remaining -= size
            if len(window) < len(text):
                return lines, True
        return lines, False

    def _compare(self, other_rel, other_chunks, rel, chunks, max_chars, *, extraction_limited) -> tuple[str, bool]:
        old, old_limited = self._diff_lines(other_chunks)
        new, new_limited = self._diff_lines(chunks)
        truncated = extraction_limited or old_limited or new_limited
        diff: list[str] = []
        remaining = max_chars
        for line in difflib.unified_diff(old, new, fromfile=other_rel, tofile=rel, lineterm=''):
            size = len(line) + bool(diff)
            if size > remaining:
                if not diff:
                    diff.append(line[:remaining])
                truncated = True
                break
            diff.append(line)
            remaining -= size
        if truncated:
            diff.append('... (diff truncated)')
        return '\n'.join(diff), truncated

    def read_document(
        self,
        path: str,
        project_id=None,
        *,
        start=1,
        count=100,
        sheet=None,
        compare_to=None,
        max_chars=32000,
    ) -> dict:
        """Read content in 1-based chunks.

        Pass next_start back unchanged as start (with the same path and sheet)
        until has_more is false. It can encode an offset within a chunk when
        max_chars cuts that chunk. Offsets count Unicode characters.
        """
        _int_arg(start, 'start', 1)
        _int_arg(count, 'count', 1)
        _int_arg(max_chars, 'max_chars', 1)
        if sheet is not None and not isinstance(sheet, str):
            raise Error('INVALID_ARGUMENT', 'sheet must be a string')
        rel, target = self._resolve(path, project_id)
        other = self._resolve(compare_to, project_id) if compare_to is not None else None
        data = _read_limited(target)
        chunks, warnings = extract_bytes(data, target.suffix, sheet=sheet)
        total = len(chunks)
        offset, index = divmod(start, _READ_CURSOR_STRIDE)
        if offset and (not 1 <= index <= total or offset >= len(chunks[index - 1][1])):
            raise Error('INVALID_ARGUMENT', 'start is not a valid continuation for this document')
        index -= 1
        sliced: list[dict] = []
        used = 0
        while index < total and len(sliced) < count:
            locator, text = chunks[index]
            remaining = max_chars - used
            pending = len(text) - offset
            if sliced and pending > remaining:
                break
            size = min(pending, remaining)
            sliced.append({'locator': locator, 'text': text[offset:offset + size]})
            used += size
            if size < pending:
                offset += size
                break
            index += 1
            offset = 0
        has_more = index < total
        result = {
            'path': rel,
            'abs_path': str(target),
            'sha256': sha256_bytes(data),
            'chunks': sliced,
            'total_chunks': total,
            'start': start,
            'returned': len(sliced),
            'has_more': has_more,
            'next_start': (offset * _READ_CURSOR_STRIDE + index + 1) if has_more else None,
            'warnings': warnings,
        }
        if other is not None:
            other_rel, other_target = other
            other_data = _read_limited(other_target)
            other_chunks, other_warnings = extract_bytes(other_data, other_target.suffix, sheet=sheet)
            extraction_limited = any('truncated' in warning for warning in warnings + other_warnings)
            if other_chunks == chunks and (not extraction_limited or other_data == data):
                diff, truncated = '', False
            else:
                diff, truncated = self._compare(
                    other_rel, other_chunks, rel, chunks, max_chars, extraction_limited=extraction_limited,
                )
            result.update(
                {
                    'compare_to': other_rel,
                    'compare_sha256': sha256_bytes(other_data),
                    'diff': diff,
                    'diff_truncated': truncated,
                }
            )
            result['warnings'] = warnings + [f'compare_to: {w}' for w in other_warnings]
        return result
