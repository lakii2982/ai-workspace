"""v2 retrieval: extraction limits, CJK FTS, incremental index, search and bounded reads."""
import io
import os
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook
from reportlab.pdfgen.canvas import Canvas

import aiws.retrieval as retrieval
from aiws.core import Error, Workspace
from aiws.retrieval import Retrieval, cjk_index_text, extract_bytes


def make_workspace(tmp_path, *projects):
    w = Workspace(tmp_path / 'ws')
    w.init()
    with w.db().connect(write=True) as conn:
        for pid, name in projects:
            conn.execute(
                'INSERT INTO projects(project_id, name, name_key, path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)',
                (pid, name, name.casefold(), f'项目/{pid} {name}', '2026-01-01', '2026-01-01'),
            )
            (w.root / f'项目/{pid} {name}').mkdir(parents=True, exist_ok=True)
    return w


@pytest.fixture
def env(tmp_path):
    w = make_workspace(tmp_path, ('P-0001', '客户A'), ('P-0002', '客户B'))
    return w, Retrieval(w), w.root / '项目/P-0001 客户A', w.root / '项目/P-0002 客户B'


def put(path, text='', *, data=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is not None:
        path.write_bytes(data)
    else:
        path.write_text(text, encoding='utf-8')
    return path


def docx_bytes(paragraphs=(), cells=()):
    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    if cells:
        table = doc.add_table(rows=1, cols=len(cells))
        for i, text in enumerate(cells):
            table.cell(0, i).text = text
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def xlsx_bytes(sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, cells in sheets.items():
        ws = wb.create_sheet(title)
        for coord, value in cells.items():
            ws[coord] = value
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def pdf_bytes(pages):
    """pages: list of text or None (blank / image-only page)."""
    buffer = io.BytesIO()
    canvas = Canvas(buffer)
    for text in pages:
        if text:
            canvas.drawString(72, 700, text)
        canvas.showPage()
    canvas.save()
    return buffer.getvalue()


def code_of(exc_info):
    return exc_info.value.code


# --------------------------------------------------------------- tokenizer
def test_cjk_index_text_emits_unigrams_and_bigrams():
    assert cjk_index_text('报价单') == '报 价 单 报价 价单'
    assert cjk_index_text('秋') == '秋'
    assert cjk_index_text('Hello World_2 报价') == 'hello world_2 报 价 报价'
    assert cjk_index_text('采购30天,交期!') == '采 购 采购 30 天 交 期 交期'
    assert cjk_index_text('') == ''
    assert cjk_index_text('§%^&') == ''


# ----------------------------------------------------- extract_bytes: text
def test_extract_markdown_and_text_lines():
    chunks, warnings = extract_bytes('# 标题\n\n正文一\n  \n正文二\n'.encode('utf-8'), '.md')
    assert chunks == [('line:1', '# 标题'), ('line:3', '正文一'), ('line:5', '正文二')]
    assert warnings == []
    assert extract_bytes(b'a\nb', '.TXT')[0] == [('line:1', 'a'), ('line:2', 'b')]
    assert extract_bytes(b'a', 'txt')[0] == [('line:1', 'a')]  # suffix without dot
    bom, _ = extract_bytes('\ufeff首行'.encode('utf-8'), '.md')
    assert bom == [('line:1', '首行')]


def test_extract_invalid_utf8_falls_back_with_warning():
    chunks, warnings = extract_bytes(b'ok line\n\xff\xfe bad', '.txt')
    assert [t for _, t in chunks][0] == 'ok line'
    assert len(chunks) == 2 and '\ufffd' in chunks[1][1]
    assert warnings and 'UTF-8' in warnings[0]


def test_extract_rejects_oversized_before_parsing(monkeypatch):
    monkeypatch.setattr(retrieval, 'MAX_FILE_BYTES', 10)
    with pytest.raises(Error) as exc:
        extract_bytes(b'x' * 11, '.pdf')  # never reaches the PDF parser
    assert code_of(exc) == 'PARSE_LIMITED'
    assert extract_bytes(b'x' * 10, '.txt')[0] == [('line:1', 'x' * 10)]
    assert retrieval.MAX_FILE_BYTES == 10  # patched value
    monkeypatch.undo()
    assert retrieval.MAX_FILE_BYTES == 20 * 1024 * 1024
    assert (retrieval.MAX_PDF_PAGES, retrieval.MAX_XLSX_CELLS, retrieval.MAX_TEXT_CHARS) == (200, 50_000, 2_000_000)


def test_extract_text_char_cap(monkeypatch):
    monkeypatch.setattr(retrieval, 'MAX_TEXT_CHARS', 20)
    text = '\n'.join(['0123456789'] * 10)
    chunks, warnings = extract_bytes(text.encode(), '.md')
    assert sum(len(t) for _, t in chunks) <= 20
    assert any('truncated' in w for w in warnings)


def test_extract_unsupported_suffix():
    with pytest.raises(Error) as exc:
        extract_bytes(b'x', '.png')
    assert code_of(exc) == 'PARSE_UNSUPPORTED'
    assert 'Unsupported format: .png' in exc.value.message


# ------------------------------------------------------ extract_bytes: html
def test_extract_html_structure_and_ignored_scripts():
    html = (
        '<html><head><title>报价页</title><style>.x{}</style></head><body>'
        '<script>alert("SECRET")</script><h1>总览</h1><h2>细则</h2>'
        '<p>正文 <b>内容</b></p>'
        '<table><tr><th>项</th><td>价格</td></tr><tr><td>A</td><td>10</td></tr></table>'
        '</body></html>'
    )
    chunks, warnings = extract_bytes(html.encode(), '.html')
    got = dict(chunks)
    assert got['html:title:1'] == '报价页'
    assert got['heading:h1:1'] == '总览'
    assert got['heading:h2:1'] == '细则'
    assert got['table:1/row:1/cell:1'] == '项'
    assert got['table:1/row:1/cell:2'] == '价格'
    assert got['table:1/row:2/cell:2'] == '10'
    assert '正文 内容' in got['html:body:1']
    assert 'SECRET' not in ' '.join(got.values()) and 'x{}' not in ' '.join(got.values())
    assert warnings == []
    assert extract_bytes(b'<p>hi</p>', '.htm')[0] == [('html:body:1', 'hi')]


def test_extract_malformed_html_does_not_crash():
    chunks, _ = extract_bytes(b'<div><table><tr><td>a<h1>b</div></h2>', '.html')
    assert chunks


# ------------------------------------------------------ extract_bytes: docx
def test_extract_docx_paragraphs_and_tables():
    chunks, _ = extract_bytes(docx_bytes(['第一段', '', '第二段'], cells=['单元A', '单元B']), '.docx')
    assert dict(chunks) == {
        'paragraph:1': '第一段',
        'paragraph:3': '第二段',
        'table:1/row:1/cell:1': '单元A',
        'table:1/row:1/cell:2': '单元B',
    }


def test_extract_corrupt_docx_is_parse_error():
    with pytest.raises(Error) as exc:
        extract_bytes(b'not a zip', '.docx')
    assert code_of(exc) == 'PARSE_ERROR'


def test_extract_docx_stops_reading_blocks_at_text_limit(monkeypatch):
    parsed = []
    original = retrieval._docx_paragraph_parts

    def read_parts(paragraph):
        parsed.append(paragraph)
        yield from original(paragraph)

    monkeypatch.setattr(retrieval, '_docx_paragraph_parts', read_parts)
    monkeypatch.setattr(retrieval, 'MAX_TEXT_CHARS', 10)
    data = docx_bytes(['ab', 'c' * 50, 'unread paragraph'], cells=['unread cell'])
    assert extract_bytes(data, '.docx') == (
        [('paragraph:1', 'ab'), ('paragraph:2', 'c' * 8)],
        ['Text truncated after 10 characters'],
    )
    assert len(parsed) == 2


def test_extract_docx_preserves_merged_grid_cells():
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(1, 1)).text = 'merged'
    buffer = io.BytesIO()
    doc.save(buffer)
    chunks, warnings = extract_bytes(buffer.getvalue(), '.docx')
    assert chunks == [(f'table:1/row:{row}/cell:{cell}', 'merged') for row in (1, 2) for cell in (1, 2)]
    assert warnings == []


# ------------------------------------------------------ extract_bytes: xlsx
def test_extract_xlsx_cells_and_sheet_filter():
    data = xlsx_bytes({'数据': {'A1': '标题', 'B2': 42, 'C3': ''}, '汇总': {'A1': '合计'}})
    chunks, warnings = extract_bytes(data, '.xlsx')
    assert dict(chunks) == {'数据!A1': '标题', '数据!B2': '42', '汇总!A1': '合计'}
    assert warnings == []
    only, _ = extract_bytes(data, '.xlsx', sheet='汇总')
    assert only == [('汇总!A1', '合计')]
    with pytest.raises(Error) as exc:
        extract_bytes(data, '.xlsx', sheet='不存在')
    assert code_of(exc) == 'NOT_FOUND'


def test_extract_xlsx_cell_cap_stops_streaming(monkeypatch):
    cells = {f'A{i}': f'v{i}' for i in range(1, 31)}
    data = xlsx_bytes({'S': cells})
    monkeypatch.setattr(retrieval, 'MAX_XLSX_CELLS', 10)
    chunks, warnings = extract_bytes(data, '.xlsx')
    assert len(chunks) == 10
    assert chunks[0] == ('S!A1', 'v1')
    assert any('truncated after 10 cells' in w for w in warnings)


def test_extract_xlsx_at_exact_cap_has_no_warning(monkeypatch):
    data = xlsx_bytes({'S': {f'A{i}': 'x' for i in range(1, 6)}})
    monkeypatch.setattr(retrieval, 'MAX_XLSX_CELLS', 5)
    chunks, warnings = extract_bytes(data, '.xlsx')
    assert len(chunks) == 5 and warnings == []


def test_extract_sparse_xlsx_does_not_expand_grid_and_charges_empty_cells(monkeypatch):
    from openpyxl.worksheet._read_only import ReadOnlyWorksheet
    from openpyxl.worksheet._reader import WorkSheetParser

    def no_grid(*args, **kwargs):
        pytest.fail('sparse sheets must not iterate their rectangular dimensions')

    seen = []
    original = WorkSheetParser.parse_cell

    def record_cell(parser, element):
        seen.append(element.get('r'))
        return original(parser, element)

    monkeypatch.setattr(ReadOnlyWorksheet, 'iter_rows', no_grid)
    monkeypatch.setattr(WorkSheetParser, 'parse_cell', record_cell)
    data = xlsx_bytes({'S': {'A1': '', 'M10000': '', 'XFD1048576': 'far value'}})
    monkeypatch.setattr(retrieval, 'MAX_XLSX_CELLS', 2)
    assert extract_bytes(data, '.xlsx') == ([], ['XLSX truncated after 2 cells'])
    assert seen == ['A1', 'M10000']
    monkeypatch.setattr(retrieval, 'MAX_XLSX_CELLS', 3)
    assert extract_bytes(data, '.xlsx') == ([('S!XFD1048576', 'far value')], [])
    assert seen[-3:] == ['A1', 'M10000', 'XFD1048576']


def test_extract_xlsx_bounds_work_on_rows_without_cells(monkeypatch):
    wb = Workbook()
    ws = wb.active
    for row in range(1, 100):
        ws.row_dimensions[row].height = 15
    ws['A100'] = 'unread'
    buffer = io.BytesIO()
    wb.save(buffer)
    monkeypatch.setattr(retrieval, 'MAX_XLSX_XML_ELEMENTS', 30)
    assert extract_bytes(buffer.getvalue(), '.xlsx') == (
        [],
        ['XLSX truncated after scanning 30 XML elements'],
    )


def test_extract_xlsx_formula_and_cached_value():
    source = xlsx_bytes({'S': {'A1': 3, 'A2': '=A1*2', 'A3': '=A2-6', 'A4': '=A3+4'}})
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as original, zipfile.ZipFile(buffer, 'w') as updated:
        for name in original.namelist():
            data = original.read(name)
            if name == 'xl/worksheets/sheet1.xml':
                data = data.replace(b'<f>A1*2</f><v></v>', b'<f>A1*2</f><v>6</v>')
                data = data.replace(b'<f>A2-6</f><v></v>', b'<f>A2-6</f><v>0</v>')
            updated.writestr(name, data)
    assert extract_bytes(buffer.getvalue(), '.xlsx') == ([
        ('S!A1', '3'),
        ('S!A2', '=A1*2 [cached: 6]'),
        ('S!A3', '=A2-6 [cached: 0]'),
        ('S!A4', '=A3+4'),
    ], [])


def test_extract_xlsx_closes_workbook_on_error(monkeypatch):
    closed = []
    import openpyxl

    real = openpyxl.load_workbook

    def spy(*args, **kwargs):
        wb = real(*args, **kwargs)
        original = wb.close
        wb.close = lambda: (closed.append(True), original())[1]
        return wb

    monkeypatch.setattr(openpyxl, 'load_workbook', spy)
    data = xlsx_bytes({'S': {'A1': 'x'}})
    with pytest.raises(Error):
        extract_bytes(data, '.xlsx', sheet='nope')
    extract_bytes(data, '.xlsx')
    assert closed == [True, True]


def test_zip_bomb_guard(monkeypatch):
    monkeypatch.setattr(retrieval, 'MAX_UNZIPPED_BYTES', 100)
    with pytest.raises(Error) as exc:
        extract_bytes(docx_bytes(['x' * 50]), '.docx')
    assert code_of(exc) == 'PARSE_LIMITED'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('a.txt', 'x' * 500)
    with pytest.raises(Error) as exc:
        extract_bytes(buffer.getvalue(), '.xlsx')
    assert code_of(exc) == 'PARSE_LIMITED'


# -------------------------------------------------------- extract_bytes: pdf
def test_pdf_blank_first_page_does_not_block_text_pages():
    chunks, warnings = extract_bytes(pdf_bytes([None, '报价 page two']), '.pdf')
    assert [loc for loc, _ in chunks] == ['page:2']
    assert 'page two' in chunks[0][1]
    assert warnings == ['PDF page 1 has no extractable text (skipped)']


def test_pdf_all_blank_raises_parse_limited():
    with pytest.raises(Error) as exc:
        extract_bytes(pdf_bytes([None, None]), '.pdf')
    assert code_of(exc) == 'PARSE_LIMITED'


def test_pdf_page_cap_warns_and_reads_prefix(monkeypatch):
    monkeypatch.setattr(retrieval, 'MAX_PDF_PAGES', 2)
    chunks, warnings = extract_bytes(pdf_bytes(['p one', 'p two', 'p three']), '.pdf')
    assert [loc for loc, _ in chunks] == ['page:1', 'page:2']
    assert any('3 pages' in w and 'truncated' in w for w in warnings)


def test_pdf_page_cap_with_blank_scanned_range_raises(monkeypatch):
    monkeypatch.setattr(retrieval, 'MAX_PDF_PAGES', 1)
    with pytest.raises(Error) as exc:
        extract_bytes(pdf_bytes([None, 'text on page two']), '.pdf')
    assert code_of(exc) == 'PARSE_LIMITED'


def test_pdf_stops_extraction_at_text_limit_without_flattening(monkeypatch):
    from pypdf import PageObject, PdfReader

    def no_flatten(*args, **kwargs):
        pytest.fail('PDF read must not flatten every page')

    visited = []
    original = PageObject.extract_text

    def extract(page, **kwargs):
        visited.append(page)
        return original(page, **kwargs)

    monkeypatch.setattr(PdfReader, '_flatten', no_flatten)
    monkeypatch.setattr(PageObject, 'extract_text', extract)
    monkeypatch.setattr(retrieval, 'MAX_TEXT_CHARS', 10)
    chunks, warnings = extract_bytes(pdf_bytes(['a' * 50, 'second page']), '.pdf')
    assert chunks == [('page:1', 'a' * 10)]
    assert warnings == ['Text truncated after 10 characters']
    assert len(visited) == 1


def test_corrupt_pdf_is_parse_error():
    with pytest.raises(Error) as exc:
        extract_bytes(b'%PDF-1.4 garbage', '.pdf')
    assert code_of(exc) in ('PARSE_ERROR', 'PARSE_LIMITED')


# ------------------------------------------------------------ update_index
def test_update_index_incremental_and_removal(env, monkeypatch):
    w, r, a, _ = env
    put(a / '资料/a.md', '采购周期30天')
    put(a / '资料/b.txt', '价格表')
    first = r.update_index('P-0001')
    assert first == {'indexed_files': 2, 'updated_files': 2, 'removed_files': 0, 'warnings': []}

    calls = []
    real = retrieval.extract_bytes
    monkeypatch.setattr(retrieval, 'extract_bytes', lambda *args, **kwargs: (calls.append(1), real(*args, **kwargs))[1])
    again = r.update_index('P-0001')
    assert (again['indexed_files'], again['updated_files'], again['removed_files']) == (2, 0, 0)
    assert calls == []  # unchanged files are not re-parsed

    put(a / '资料/a.md', '采购周期45天')
    (a / '资料/a.md').touch()
    changed = r.update_index('P-0001')
    assert (changed['updated_files'], len(calls)) == (1, 1)
    assert r.search('45天', 'P-0001')['total'] == 1
    assert r.search('30天', 'P-0001')['total'] == 0  # stale chunks gone

    (a / '资料/b.txt').unlink()
    removed = r.update_index('P-0001')
    assert (removed['indexed_files'], removed['removed_files']) == (1, 1)
    assert r.search('价格表', 'P-0001')['total'] == 0
    with w.db().connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM doc_files').fetchone()[0] == 1
        chunks = conn.execute('SELECT COUNT(*) FROM doc_chunks').fetchone()[0]
        fts = conn.execute('SELECT COUNT(*) FROM doc_fts').fetchone()[0]
        assert chunks == fts == 1


def test_index_batches_changes_across_scopes_and_skips_hot_writes(env, monkeypatch):
    w, r, a, b = env
    old = put(a / 'old.md', 'obsolete')
    r.update_index()
    old.unlink()
    put(a / 'broken.docx', data=b'invalid')
    put(a / 'first.md', 'active')
    put(b / 'second.md', 'active')
    db = type(w.db())
    original = db.connect
    writes = []

    def tracked(self, *, write=False):
        if write:
            writes.append(True)
        return original(self, write=write)

    monkeypatch.setattr(db, 'connect', tracked)
    report = r.update_index()
    assert (report['removed_files'], report['updated_files']) == (1, 3)
    with w.db().connect() as conn:
        assert sorted(row[0] for row in conn.execute('SELECT status FROM doc_files')) == ['error', 'indexed', 'indexed']
    assert r.search('active')['total'] == 2
    assert len(writes) == 1


def test_update_index_exclusions(env):
    _, r, a, _ = env
    put(a / '资料/keep.md', 'keepword')
    put(a / '资料/.hidden.md', 'hiddenword')
    put(a / '资料/~$lock.docx', 'lockword')
    put(a / '.history/old.md', 'historyword')
    put(a / '记忆/m.md', 'memoryword')
    put(a / '资料/记忆/nested.md', 'nestedmemoryword')
    put(a / '成果/历史版本/v1.md', 'versionword')
    put(a / '工作/draft.md', 'draftword')
    put(a / '资料/image.png', 'binary', data=b'\x89PNG')
    report = r.update_index('P-0001')
    assert report['indexed_files'] == 1
    for word in ('hiddenword', 'lockword', 'historyword', 'memoryword', 'nestedmemoryword', 'versionword', 'draftword'):
        assert r.search(word, 'P-0001')['total'] == 0, word
    assert r.search('keepword', 'P-0001')['total'] == 1


def test_update_index_scopes_projects_and_drafts(env):
    _, r, a, b = env
    put(a / '资料/a.md', 'alphaword')
    put(a / '工作/任务/draft.md', 'draftalpha')
    put(b / '资料/b.md', 'betaword')
    assert r.update_index()['indexed_files'] == 2
    assert r.update_index('P-0002')['indexed_files'] == 1
    with_drafts = r.update_index('P-0001', include_drafts=True)
    assert with_drafts['indexed_files'] == 2 and with_drafts['updated_files'] == 1
    hit = r.search('draftalpha', 'P-0001', include_drafts=True)
    assert hit['total'] == 1 and hit['matches'][0]['project_id'] == 'P-0001'
    assert hit['matches'][0]['rel_path'] == '项目/P-0001 客户A/工作/任务/draft.md'
    assert r.search('draftalpha', 'P-0001')['total'] == 0
    assert r.search('draftalpha')['total'] == 0


def test_update_index_public_and_legacy_roots(env):
    w, r, a, _ = env
    put(a / 'x.md', 'projectonly')
    put(w.root / '公共资料/规范.md', 'publicword')
    put(w.root / '公司知识/旧.md', 'companyword')
    put(w.root / '专业知识/旧.md', 'proword')
    assert r.update_index()['indexed_files'] == 1
    report = r.update_index(include_public=True)
    assert report['indexed_files'] == 4
    keys = {m['project_id'] for word in ('publicword', 'companyword', 'proword') for m in r.search(word, include_public=True)['matches']}
    assert keys == {None}
    assert r.search('publicword')['total'] == 0  # not searched without include_public
    assert r.search('companyword', 'P-0001', include_public=True)['total'] == 1


def test_update_index_unknown_project(env):
    _, r, _, _ = env
    with pytest.raises(Error) as exc:
        r.update_index('P-9999')
    assert code_of(exc) == 'NOT_FOUND'
    with pytest.raises(Error) as exc:
        r.search('x', 'P-9999')
    assert code_of(exc) == 'NOT_FOUND'


def test_update_index_drops_rows_of_deleted_projects(env):
    w, r, a, b = env
    put(a / 'a.md', 'ghostword')
    put(b / 'b.md', 'liveword')
    r.update_index()
    with w.db().connect(write=True) as conn:
        conn.execute('DELETE FROM projects WHERE project_id = ?', ('P-0001',))
    report = r.update_index()
    assert report['removed_files'] == 1
    assert r.search('ghostword')['total'] == 0
    assert r.search('liveword')['total'] == 1


def test_update_index_records_parse_failures_as_warnings(env):
    _, r, a, _ = env
    put(a / '扫描件.pdf', '', data=pdf_bytes([None]))
    put(a / 'broken.docx', '', data=b'junk')
    put(a / 'good.md', 'goodword')
    first = r.update_index('P-0001')
    assert first['indexed_files'] == 3 and first['updated_files'] == 3
    assert len(first['warnings']) == 2
    assert any('扫描件.pdf' in w and 'PARSE_LIMITED' in w for w in first['warnings'])
    assert any('broken.docx' in w and 'PARSE_ERROR' in w for w in first['warnings'])
    second = r.update_index('P-0001')
    assert second['updated_files'] == 0 and second['warnings'] == first['warnings']  # cached, still reported
    assert r.search('goodword', 'P-0001')['total'] == 1


def test_update_index_oversize_file_is_skipped_without_reading(env, monkeypatch):
    _, r, a, _ = env
    put(a / 'big.md', 'x' * 100)
    monkeypatch.setattr(retrieval, 'MAX_FILE_BYTES', 50)

    def boom(path):
        raise AssertionError('oversized file must not be read')

    monkeypatch.setattr(retrieval, 'read_shared_bytes', boom)
    report = r.update_index('P-0001')
    assert report['indexed_files'] == 1
    assert 'exceeds' in report['warnings'][0]


def test_update_index_pdf_with_blank_first_page_indexes_text(env):
    _, r, a, _ = env
    put(a / 'mixed.pdf', '', data=pdf_bytes([None, 'Quarterly pricing sheet']))
    report = r.update_index('P-0001')
    assert report['indexed_files'] == 1
    assert any('page 1 has no extractable text' in w for w in report['warnings'])
    found = r.search('pricing', 'P-0001')
    assert found['total'] == 1 and found['matches'][0]['locator'] == 'page:2'


def test_long_chunk_is_split_but_fully_searchable(env):
    _, r, a, _ = env
    put(a / 'big.md', 'x' * 5000 + ' tailmarker')
    assert r.search('tailmarker', 'P-0001')['total'] == 1


# ------------------------------------------------------------------ search
def test_search_cjk_single_double_and_multichar(env):
    _, r, a, _ = env
    put(a / '资料/秋季.md', '秋季报价与交期说明')
    put(a / '资料/other.md', '春季安排')
    for query, expected in (('秋', 1), ('报价', 1), ('交期', 1), ('秋季报价', 1), ('报价与交期', 1), ('季', 2), ('夏', 0), ('价期', 0)):
        assert r.search(query, 'P-0001')['total'] == expected, query
    hit = r.search('报价', 'P-0001')['matches'][0]
    assert set(hit) == {'rel_path', 'abs_path', 'project_id', 'title', 'locator', 'snippet', 'sha256'}
    assert hit['rel_path'] == '项目/P-0001 客户A/资料/秋季.md'
    assert hit['abs_path'] == str(a / '资料/秋季.md')
    assert hit['project_id'] == 'P-0001' and hit['title'] == '秋季.md' and hit['locator'] == 'line:1'
    assert '报价' in hit['snippet'] and len(hit['sha256']) == 64


def test_search_has_no_bigram_false_positives(env):
    _, r, a, _ = env
    put(a / 'split.md', '报价和价单是两件事')  # has 报价 and 价单 bigrams but not 报价单
    put(a / 'whole.md', '请给我报价单')
    result = r.search('报价单', 'P-0001')
    assert [m['title'] for m in result['matches']] == ['whole.md']


def test_search_verifies_candidates_before_sql_pagination(env):
    _, r, a, _ = env
    put(a / 'a.md', '报价和价单 §')
    put(a / 'b.md', '报价单')
    put(a / 'c.md', '报价单 §')
    put(a / 'd.md', '报价单 §')
    first = r.search('报价单 §', limit=1)
    assert (first['total'], first['next_offset'], first['matches'][0]['title']) == (2, 1, 'c.md')
    second = r.search('报价单 §', limit=1, offset=first['next_offset'])
    assert second['matches'][0]['title'] == 'd.md' and not second['has_more']
    beyond = r.search('报价单 §', offset=10**100)
    assert beyond['total'] == 2 and beyond['matches'] == []


def test_search_ascii_case_prefix_and_multiterm(env):
    _, r, a, _ = env
    put(a / 'a.md', 'Purchase Order A-2026 approved')
    put(a / 'b.md', 'purchase order B-2027 pending')
    assert r.search('PURCHASE', 'P-0001')['total'] == 2
    assert r.search('purch', 'P-0001')['total'] == 2
    assert r.search('purchase approved', 'P-0001')['total'] == 1
    assert r.search('a-2026', 'P-0001')['total'] == 1
    assert r.search('order 2027', 'P-0001')['total'] == 1
    assert r.search('approved pending', 'P-0001')['total'] == 0


def test_search_mixed_ascii_cjk_term(env):
    _, r, a, _ = env
    put(a / 'a.md', '采购周期30天 编号A-2026')
    assert r.search('周期30', 'P-0001')['total'] == 1
    assert r.search('30天', 'P-0001')['total'] == 1
    assert r.search('采购 A-2026', 'P-0001')['total'] == 1
    assert r.search('周期31', 'P-0001')['total'] == 0


def test_search_symbol_only_query_falls_back_to_substring(env):
    _, r, a, _ = env
    put(a / 'sym.md', '折扣 §12 条款')
    put(a / 'plain.md', '没有符号')
    assert [m['title'] for m in r.search('§', 'P-0001')['matches']] == ['sym.md']
    assert [m['title'] for m in r.search('§12', 'P-0001')['matches']] == ['sym.md']
    assert r.search('条款 §', 'P-0001')['total'] == 1
    assert r.search('$$', 'P-0001')['total'] == 0


def test_search_fts_operators_are_inert(env):
    _, r, a, _ = env
    put(a / 'a.md', 'alpha beta')
    for query in ('alpha OR', '"unbalanced', 'NEAR(', '*', 'alpha AND NOT beta', "it's"):
        r.search(query, 'P-0001')  # must not raise


def test_search_matches_file_name_via_title(env):
    _, r, a, _ = env
    put(a / '报价模板.md', '内容无关')
    assert r.search('报价模板', 'P-0001')['total'] == 1


def test_search_formats(env):
    _, r, a, _ = env
    put(a / 'a.docx', '', data=docx_bytes(['采购周期30天'], cells=['采购表格']))
    put(a / 'a.xlsx', '', data=xlsx_bytes({'费用': {'B2': '采购预算'}}))
    put(a / 'a.html', '<h1>采购标题</h1>')
    put(a / 'a.pdf', '', data=pdf_bytes(['purchasing pdf']))
    got = {m['locator'].split(':')[0].split('!')[0] for m in r.search('采购', 'P-0001')['matches']}
    assert {'paragraph', 'table', '费用', 'heading'} <= got
    assert r.search('purchasing', 'P-0001')['matches'][0]['locator'] == 'page:1'
    sheet = r.search('采购预算', 'P-0001')['matches'][0]
    assert sheet['locator'] == '费用!B2'


def test_search_project_isolation(env):
    _, r, a, b = env
    put(a / 'a.md', '共享词 alphasecret')
    put(b / 'b.md', '共享词 betasecret')
    assert r.search('betasecret', 'P-0001')['total'] == 0
    assert r.search('alphasecret', 'P-0002')['total'] == 0
    both = r.search('共享词')
    assert both['total'] == 2
    assert {m['project_id'] for m in both['matches']} == {'P-0001', 'P-0002'}


def test_search_pagination_deterministic_order(env):
    _, r, a, _ = env
    for name in ('c.md', 'a.md', 'b.md'):
        put(a / name, 'common line 1\ncommon line 2')
    full = r.search('common', 'P-0001')
    keys = [(m['rel_path'], m['locator']) for m in full['matches']]
    assert full['total'] == 6 and keys == sorted(keys)
    assert [m['title'] for m in full['matches']] == ['a.md', 'a.md', 'b.md', 'b.md', 'c.md', 'c.md']
    pages = []
    offset = 0
    while True:
        page = r.search('common', 'P-0001', limit=4, offset=offset)
        pages.extend((m['rel_path'], m['locator']) for m in page['matches'])
        if not page['has_more']:
            assert page['next_offset'] is None
            break
        assert page['next_offset'] == offset + 4
        offset = page['next_offset']
    assert pages == keys
    beyond = r.search('common', 'P-0001', offset=99)
    assert (beyond['matches'], beyond['total'], beyond['has_more'], beyond['next_offset']) == ([], 6, False, None)


@pytest.mark.parametrize('query', ['', '   ', 'x' * 501, None, 5])
def test_search_query_validation(env, query):
    _, r, _, _ = env
    with pytest.raises(Error) as exc:
        r.search(query, 'P-0001')
    assert code_of(exc) == 'INVALID_ARGUMENT'


@pytest.mark.parametrize('kwargs', [{'limit': 0}, {'limit': 101}, {'limit': True}, {'limit': 1.5}, {'offset': -1}, {'offset': '0'}])
def test_search_paging_validation(env, kwargs):
    _, r, _, _ = env
    with pytest.raises(Error) as exc:
        r.search('x', 'P-0001', **kwargs)
    assert code_of(exc) == 'INVALID_ARGUMENT'
    assert len('x' * 500) == 500
    r.search('x' * 500, 'P-0001')  # boundary accepted


def test_search_auto_updates_index_and_returns_warnings(env):
    _, r, a, _ = env
    put(a / 'late.md', 'lateword')
    assert r.search('lateword', 'P-0001')['total'] == 1
    put(a / 'scan.pdf', '', data=pdf_bytes([None]))
    result = r.search('lateword', 'P-0001')
    assert any('scan.pdf' in w for w in result['warnings'])


def test_search_snippet_centers_on_match(env):
    _, r, a, _ = env
    put(a / 'long.md', 'filler ' * 100 + 'NEEDLE here ' + 'tail ' * 100)
    snippet = r.search('needle', 'P-0001')['matches'][0]['snippet']
    assert 'NEEDLE' in snippet and len(snippet) <= 170


def test_index_survives_unreadable_file_race(env, monkeypatch):
    _, r, a, _ = env
    put(a / 'gone.md', 'goneword')
    put(a / 'ok.md', 'okword')
    real = retrieval.read_shared_bytes

    def flaky(path):
        if str(path).endswith('gone.md'):
            raise PermissionError('locked')
        return real(path)

    monkeypatch.setattr(retrieval, 'read_shared_bytes', flaky)
    report = r.update_index('P-0001')
    assert report['indexed_files'] == 2
    assert any('gone.md' in w for w in report['warnings'])
    monkeypatch.undo()
    assert r.search('goneword', 'P-0001')['total'] == 1  # retried on the next run


# ----------------------------------------------------------- read_document
def test_read_document_path_forms(env):
    w, r, a, _ = env
    put(a / '资料/doc.md', '一\n二\n三')
    rel = '项目/P-0001 客户A/资料/doc.md'
    by_ws = r.read_document(rel)
    by_proj = r.read_document('资料/doc.md', 'P-0001')
    by_abs = r.read_document(str(a / '资料/doc.md'))
    by_abs_proj = r.read_document(str(a / '资料/doc.md'), 'P-0001')
    ws_with_proj = r.read_document(rel, 'P-0001')
    for result in (by_ws, by_proj, by_abs, by_abs_proj, ws_with_proj):
        assert result['path'] == rel
        assert result['abs_path'] == str(a / '资料/doc.md')
        assert [c['text'] for c in result['chunks']] == ['一', '二', '三']
    assert by_ws['sha256'] == by_proj['sha256'] and len(by_ws['sha256']) == 64
    assert (by_ws['total_chunks'], by_ws['start'], by_ws['returned'], by_ws['has_more'], by_ws['next_start']) == (3, 1, 3, False, None)
    assert by_ws['warnings'] == []


def test_read_document_public_and_errors(env, tmp_path):
    w, r, a, _ = env
    put(w.root / '公共资料/规范.md', '公共规范')
    assert r.read_document('公共资料/规范.md')['chunks'][0]['text'] == '公共规范'
    for bad, code in (
        ('项目/不存在.md', 'NOT_FOUND'),
        ('项目', 'NOT_FOUND'),  # directory
        ('../outside.md', 'OUT_OF_ROOT'),
        ('', 'INVALID_ARGUMENT'),
        (str(tmp_path / 'elsewhere.md'), 'OUT_OF_ROOT'),
    ):
        with pytest.raises(Error) as exc:
            r.read_document(bad)
        assert code_of(exc) == code, bad
    with pytest.raises(Error) as exc:
        r.read_document('x.md', 'P-9999')
    assert code_of(exc) == 'NOT_FOUND'


def test_read_and_compare_reject_path_escape_and_workspace_fallback(env):
    w, r, a, b = env
    put(a / 'local.md', 'local')
    public = put(w.root / '公共资料/secret.md', 'public')
    sibling = put(b / 'private.md', 'other project')
    for bad, code in (
        ('../P-0002 客户B/private.md', 'OUT_OF_ROOT'),
        ('..\\P-0002 客户B\\private.md', 'OUT_OF_ROOT'),
        ('missing/../local.md', 'OUT_OF_ROOT'),
        (str(sibling), 'OUT_OF_ROOT'),
        ('项目/P-0002 客户B/private.md', 'NOT_FOUND'),
        (str(public), 'OUT_OF_ROOT'),
        ('公共资料/secret.md', 'NOT_FOUND'),
    ):
        with pytest.raises(Error) as exc:
            r.read_document(bad, 'P-0001')
        assert code_of(exc) == code
        with pytest.raises(Error) as exc:
            r.read_document('local.md', 'P-0001', compare_to=bad)
        assert code_of(exc) == code

    with pytest.raises(Error) as exc:
        r.read_document('公共资料/../项目/P-0001 客户A/local.md')
    assert code_of(exc) == 'OUT_OF_ROOT'
    with pytest.raises(Error) as exc:
        r.read_document('公共资料/secret.md', compare_to='../private.md')
    assert code_of(exc) == 'OUT_OF_ROOT'
    with pytest.raises(Error) as exc:
        r.read_document(str(a / 'local.md'), 'P-9999')
    assert code_of(exc) == 'NOT_FOUND'


@pytest.mark.skipif(os.name == 'nt', reason='symlink creation needs privileges on Windows')
def test_read_and_compare_reject_symlink_target_outside_scope(env, tmp_path):
    _, r, a, b = env
    put(a / 'local.md', 'local')
    os.symlink(put(b / 'private.md', 'other project'), a / 'cross.md')
    os.symlink(put(tmp_path / 'outside.md', 'outside workspace'), a / 'outside.md')
    for path in ('cross.md', 'outside.md'):
        with pytest.raises(Error) as exc:
            r.read_document(path, 'P-0001')
        assert code_of(exc) == 'OUT_OF_ROOT'
        with pytest.raises(Error) as exc:
            r.read_document('local.md', 'P-0001', compare_to=path)
        assert code_of(exc) == 'OUT_OF_ROOT'


def test_read_document_slicing_and_pagination(env):
    _, r, a, _ = env
    put(a / 'lines.md', '\n'.join(f'line {i}' for i in range(1, 11)))
    page = r.read_document('lines.md', 'P-0001', start=3, count=4)
    assert [c['locator'] for c in page['chunks']] == ['line:3', 'line:4', 'line:5', 'line:6']
    assert (page['returned'], page['has_more'], page['next_start'], page['total_chunks']) == (4, True, 7, 10)
    last = r.read_document('lines.md', 'P-0001', start=page['next_start'], count=100)
    assert (last['returned'], last['has_more'], last['next_start']) == (4, False, None)
    beyond = r.read_document('lines.md', 'P-0001', start=50)
    assert (beyond['chunks'], beyond['returned'], beyond['has_more']) == ([], 0, False)


def test_read_document_max_chars_budget(env):
    _, r, a, _ = env
    put(a / 'wide.md', '\n'.join(['a' * 10, 'b' * 10, 'c' * 10]))
    page = r.read_document('wide.md', 'P-0001', max_chars=25)
    assert [c['text'] for c in page['chunks']] == ['a' * 10, 'b' * 10]
    assert page['has_more'] is True and page['next_start'] == 3

def test_read_document_cursor_resumes_within_an_oversized_chunk(env):
    _, r, a, _ = env
    line = '一二三四五六七八九十' * 5
    put(a / 'huge.txt', f'{line}\nnext')
    start = 1
    received = []
    for offset in range(0, 50, 10):
        page = r.read_document('huge.txt', 'P-0001', start=start, max_chars=10)
        assert page['start'] == start and page['total_chunks'] == 2
        assert page['chunks'] == [{'locator': 'line:1', 'text': line[offset:offset + 10]}]
        assert page['has_more'] and page['next_start'] is not None
        received.append(page['chunks'][0]['text'])
        start = page['next_start']
    assert ''.join(received) == line
    assert start == 2
    last = r.read_document('huge.txt', 'P-0001', start=start, max_chars=10)
    assert last['chunks'] == [{'locator': 'line:2', 'text': 'next'}]
    assert last['has_more'] is False and last['next_start'] is None


@pytest.mark.parametrize('kwargs', [{'start': 0}, {'count': 0}, {'max_chars': 0}, {'start': True}, {'count': '3'}, {'sheet': 5}])
def test_read_document_validation(env, kwargs):
    _, r, a, _ = env
    put(a / 'x.md', 'x')
    with pytest.raises(Error) as exc:
        r.read_document('x.md', 'P-0001', **kwargs)
    assert code_of(exc) == 'INVALID_ARGUMENT'


def test_read_document_xlsx_sheet(env):
    _, r, a, _ = env
    put(a / 'book.xlsx', '', data=xlsx_bytes({'一月': {'A1': '收入'}, '二月': {'A1': '支出'}}))
    both = r.read_document('book.xlsx', 'P-0001')
    assert [c['locator'] for c in both['chunks']] == ['一月!A1', '二月!A1']
    only = r.read_document('book.xlsx', 'P-0001', sheet='二月')
    assert only['chunks'] == [{'locator': '二月!A1', 'text': '支出'}]
    with pytest.raises(Error) as exc:
        r.read_document('book.xlsx', 'P-0001', sheet='三月')
    assert code_of(exc) == 'NOT_FOUND'


def test_read_document_pdf_blank_page_warning(env):
    _, r, a, _ = env
    put(a / 'p.pdf', '', data=pdf_bytes([None, 'second page text']))
    result = r.read_document('p.pdf', 'P-0001')
    assert [c['locator'] for c in result['chunks']] == ['page:2']
    assert result['warnings'] == ['PDF page 1 has no extractable text (skipped)']


def test_read_document_oversize_rejected_before_read(env, monkeypatch):
    _, r, a, _ = env
    put(a / 'big.md', 'x' * 100)
    monkeypatch.setattr(retrieval, 'MAX_FILE_BYTES', 50)
    with pytest.raises(Error) as exc:
        r.read_document('big.md', 'P-0001')
    assert code_of(exc) == 'PARSE_LIMITED'


def test_read_document_unsupported(env):
    _, r, a, _ = env
    put(a / 'pic.png', '', data=b'\x89PNG')
    with pytest.raises(Error) as exc:
        r.read_document('pic.png', 'P-0001')
    assert code_of(exc) == 'PARSE_UNSUPPORTED'


def test_read_document_compare_to_unified_diff(env):
    _, r, a, _ = env
    put(a / 'v1.md', '价格 100\n交期 30天\n付款 月结')
    put(a / 'v2.md', '价格 120\n交期 30天\n付款 月结\n新增条款')
    result = r.read_document('v2.md', 'P-0001', compare_to='v1.md')
    assert result['compare_to'] == '项目/P-0001 客户A/v1.md'
    assert result['diff_truncated'] is False
    diff = result['diff']
    assert diff.startswith('--- 项目/P-0001 客户A/v1.md\n+++ 项目/P-0001 客户A/v2.md')
    assert '-价格 100' in diff and '+价格 120' in diff and '+新增条款' in diff
    assert ' 交期 30天' in diff
    assert 'diff' not in r.read_document('v2.md', 'P-0001')
    same = r.read_document('v1.md', 'P-0001', compare_to='v1.md')
    assert same['diff'] == ''


def test_read_document_compare_diff_truncated_to_max_chars(env):
    _, r, a, _ = env
    put(a / 'old.md', '\n'.join(f'old {i}' for i in range(200)))
    put(a / 'new.md', '\n'.join(f'new {i}' for i in range(200)))
    result = r.read_document('new.md', 'P-0001', compare_to='old.md', max_chars=300)
    assert result['diff_truncated'] is True
    assert len(result['diff']) <= 300 + len('\n... (diff truncated)')
    assert result['diff'].endswith('(diff truncated)')


def test_read_document_compare_bounds_diff_input_and_output_work(env, monkeypatch):
    _, r, a, _ = env
    put(a / 'old.md', '\n'.join(['old'] * 1000))
    put(a / 'new.md', '\n'.join(['new', 'z' * 5000] * 1000))
    monkeypatch.setattr(retrieval, 'MAX_DIFF_LINES', 20)
    monkeypatch.setattr(retrieval, 'MAX_DIFF_CHARS', 40)

    def diff(old, new, **kwargs):
        assert old and new
        for lines in (old, new):
            assert len(lines) <= 20 and sum(len(line) + 1 for line in lines) <= 40
        yield 'first line'
        yield 'x' * 1000
        pytest.fail('the diff iterator must stop at the output limit')

    monkeypatch.setattr(retrieval.difflib, 'unified_diff', diff)
    result = r.read_document('new.md', 'P-0001', max_chars=25, compare_to='old.md')
    assert result['diff_truncated'] is True
    assert result['diff'] == 'first line\n... (diff truncated)'


def test_read_document_diff_marks_uncompared_input(env, monkeypatch):
    _, r, a, _ = env
    put(a / 'old.md', 'same\nold tail')
    put(a / 'new.md', 'same\nnew tail')
    monkeypatch.setattr(retrieval, 'MAX_DIFF_LINES', 1)
    result = r.read_document('new.md', 'P-0001', compare_to='old.md')
    assert result['diff_truncated'] is True
    assert '(diff truncated)' in result['diff']


def test_read_document_diff_marks_truncation_during_extraction(env, monkeypatch):
    _, r, a, _ = env
    put(a / 'old.md', 'same\nold tail')
    put(a / 'new.md', 'same\nnew tail')
    monkeypatch.setattr(retrieval, 'MAX_TEXT_CHARS', 5)
    result = r.read_document('new.md', 'P-0001', compare_to='old.md')
    assert result['diff_truncated'] is True
    assert result['diff'] == '... (diff truncated)'
    same = r.read_document('new.md', 'P-0001', compare_to='new.md')
    assert same['diff'] == '' and same['diff_truncated'] is False


def test_read_document_compare_xlsx_cells_and_missing(env):
    _, r, a, _ = env
    put(a / 'a.xlsx', '', data=xlsx_bytes({'S': {'A1': 'old'}}))
    put(a / 'b.xlsx', '', data=xlsx_bytes({'S': {'A1': 'new'}}))
    diff = r.read_document('b.xlsx', 'P-0001', compare_to='a.xlsx')['diff']
    assert '-S!A1: old' in diff and '+S!A1: new' in diff
    with pytest.raises(Error) as exc:
        r.read_document('b.xlsx', 'P-0001', compare_to='missing.xlsx')
    assert code_of(exc) == 'NOT_FOUND'


@pytest.mark.skipif(os.name == 'nt', reason='symlink creation needs privileges on Windows')
def test_symlinked_files_and_dirs_are_not_indexed(env, tmp_path):
    _, r, a, _ = env
    outside = put(tmp_path / 'outside' / 'secret.md', 'outsidesecret')
    put(a / 'real.md', 'realword')
    os.symlink(outside, a / 'link.md')
    os.symlink(outside.parent, a / 'linkdir')
    assert r.update_index('P-0001')['indexed_files'] == 1
    assert r.search('outsidesecret', 'P-0001')['total'] == 0


def test_index_parses_without_writer_and_rolls_back_only_one_file(env, monkeypatch):
    import sqlite3

    w, r, a, _ = env
    put(a / 'b.md', 'old')
    r.update_index()
    for name in ('a', 'b', 'c'):
        put(a / f'{name}.md', f'new-{name}')
    with w.db().connect(write=True) as conn:
        conn.execute("""CREATE TRIGGER fail_one BEFORE INSERT ON doc_chunks WHEN NEW.title='b.md'
                        BEGIN SELECT RAISE(ABORT, 'bad chunk'); END""")
    real_extract = retrieval.extract_bytes
    parsed = []

    def extract(data, suffix):
        # A separate connection must acquire the write lock immediately on every parse.
        probe = sqlite3.connect(w.db_path, timeout=0)
        try:
            probe.execute('BEGIN IMMEDIATE')
            probe.execute("INSERT OR REPLACE INTO meta VALUES ('probe', ?)", (data.decode(),))
            probe.commit()
        finally:
            probe.close()
        parsed.append(data)
        return real_extract(data, suffix)

    monkeypatch.setattr(retrieval, 'extract_bytes', extract)
    report = r.update_index()
    assert parsed == [b'new-a', b'new-b', b'new-c']
    assert len(report['warnings']) == 1 and 'bad chunk' in report['warnings'][0]
    with w.db().connect(write=True) as conn:
        assert dict(conn.execute('SELECT title, text FROM doc_chunks')) == {
            'a.md': 'new-a', 'b.md': 'old', 'c.md': 'new-c',
        }
        assert conn.execute('SELECT COUNT(*) FROM doc_fts').fetchone()[0] == 3
        conn.execute('DROP TRIGGER fail_one')
    assert r.update_index()['updated_files'] == 1
    assert parsed[-1] == b'new-b'
