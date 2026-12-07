import subprocess

import pytest
from docx import Document
from aiws.core import Workspace, Error
from aiws import retrieval as retrieval_module
from aiws.git_store import GitStore
from aiws.retrieval import Retrieval


def setup(tmp_path):
    w=Workspace(tmp_path);w.init();p=w.project_create('资料 空格')
    g=GitStore(w,p['project_id']);g.initialize()
    scope={'include_company':False,'include_professional':False,'project_ids':[p['project_id']],'topic_ids':[]}
    return w,p,g,scope


@pytest.fixture
def indexed_git_source(tmp_path):
    workspace, _, git, scope = setup(tmp_path)
    source = git.root / '资料/采购 Report.txt'
    source.write_text('采购三十天', encoding='utf-8')
    retrieval = Retrieval(workspace)
    hit, = retrieval.search('采购', scope)['matches']
    assert hit['sha256'].startswith('git:')
    return git, source, retrieval, scope, hit


def test_git_retrieval_observations_skip_worktree_status(tmp_path, monkeypatch):
    workspace, project, git, scope = setup(tmp_path)
    relative = '资料/采购.txt'
    body = '采购三十天'
    (git.root / relative).write_text(body, encoding='utf-8')
    retrieval = Retrieval(workspace)
    scans = []
    original_git = GitStore._git

    def record_scans(self, *args, **kwargs):
        if args[0] == 'status' or '--ignored' in args:
            scans.append(args)
        return original_git(self, *args, **kwargs)

    monkeypatch.setattr(GitStore, '_git', record_scans)
    hit, = retrieval.search('采购', scope)['matches']
    assert retrieval.read_project_file(project['project_id'], relative)['text'] == body

    monkeypatch.setattr(GitStore, 'blob_oid', lambda self, path, data: None)
    assert retrieval.read(hit['source_id'], scope) == hit
    assert scans == []


def test_git_indexed_read_uses_at_most_three_git_commands(indexed_git_source, monkeypatch):
    _, source, retrieval, scope, hit = indexed_git_source
    git_commands = []
    source_reads = []
    original_git = GitStore._git
    original_read = retrieval_module.read_shared_bytes

    def count_git(self, *args, **kwargs):
        git_commands.append(args)
        return original_git(self, *args, **kwargs)

    def count_source_reads(path):
        if path == source:
            source_reads.append(path)
        return original_read(path)

    monkeypatch.setattr(GitStore, '_git', count_git)
    monkeypatch.setattr(retrieval_module, 'read_shared_bytes', count_source_reads)

    assert retrieval.read(hit['source_id'], scope) == hit
    assert len(git_commands) <= 3, git_commands
    assert source_reads == [source]


@pytest.mark.parametrize('replace_during_hash', [False, True], ids=['before-read', 'during-hash'])
def test_git_indexed_read_rejects_replaced_source(
    indexed_git_source, tmp_path, monkeypatch, replace_during_hash,
):
    _, source, retrieval, scope, hit = indexed_git_source
    replacement = tmp_path / 'replacement.txt'
    replacement.write_text('采购六十天', encoding='utf-8')
    if replace_during_hash:
        original_git = GitStore._git

        def replace_while_hashing(self, *args, **kwargs):
            if 'hash-object' in args and '--stdin' in args:
                replacement.replace(source)
            return original_git(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(GitStore, '_git', replace_while_hashing)
            assert retrieval.read(hit['source_id'], scope) == hit
        assert source.read_text(encoding='utf-8') == '采购六十天'
    else:
        replacement.replace(source)

    with pytest.raises(Error, match='^Original changed; search again$') as error:
        retrieval.read(hit['source_id'], scope)
    assert error.value.code == 'STALE_INDEX'


@pytest.mark.parametrize('condition', [
    'deleted', 'no repository', 'hash failure', 'case rename', 'staged case rename',
    'ignored', 'nested repository',
])
def test_git_indexed_read_observes_when_fast_path_unavailable(
    indexed_git_source, tmp_path, monkeypatch, condition,
):
    git, source, retrieval, scope, hit = indexed_git_source
    observed = []
    original_observe = GitStore.observe

    def record_observe(self, *args, **kwargs):
        observed.append(self.root)
        return original_observe(self, *args, **kwargs)

    monkeypatch.setattr(GitStore, 'observe', record_observe)

    if condition == 'deleted':
        source.unlink()
    elif condition == 'no repository':
        (git.root / '.git').rename(tmp_path / 'moved-git')
    elif condition in ('case rename', 'staged case rename'):
        if condition == 'staged case rename':
            git._git('add', '--', source.relative_to(git.root).as_posix())
        temporary = source.with_name('case-rename.txt')
        source.rename(temporary)
        temporary.rename(source.with_name('采购 report.txt'))
    elif condition == 'ignored':
        (git.root / '.gitignore').write_text('*.txt\n', encoding='utf-8')
    elif condition == 'nested repository':
        subprocess.run(['git', '-C', str(source.parent), 'init', '--quiet'], check=True)
    elif condition == 'hash failure':
        failed_hashes = []
        original_git = GitStore._git

        def fail_hash(self, *args, **kwargs):
            if 'hash-object' in args and '--stdin' in args:
                failed_hashes.append(args)
                return original_git(self, *args, '--aiws-invalid-test-option', **kwargs)
            return original_git(self, *args, **kwargs)

        monkeypatch.setattr(GitStore, '_git', fail_hash)

    if condition == 'hash failure':
        assert retrieval.read(hit['source_id'], scope) == hit
        assert len(failed_hashes) == 1
    else:
        with pytest.raises(Error) as error:
            retrieval.read(hit['source_id'], scope)
        if condition == 'no repository':
            assert error.value.code == 'GIT_NOT_INITIALIZED'
        else:
            assert error.value.code == 'STALE_INDEX'
            assert error.value.message == 'Original changed; search again'
    assert observed == [git.root]


@pytest.mark.parametrize('use_git_filters', [False, True], ids=['plain', 'utf16-clean'])
def test_git_indexed_read_matches_observation_with_git_filters(tmp_path, monkeypatch, use_git_filters):
    workspace, _, git, scope = setup(tmp_path)
    relative = '资料/采购 要求.txt'
    encoding = 'utf-16-le' if use_git_filters else 'utf-8'
    content = '采购三十天\r\n第二行\r\n'.encode(encoding)
    (git.root / relative).write_bytes(content)
    if use_git_filters:
        (git.root / '.gitattributes').write_text(
            '*.txt text working-tree-encoding=UTF-16LE\n', encoding='utf-8',
        )
    config = ('-c', 'core.autocrlf=false')

    # Git 2.54.0 (Apple Git-157): both forms matched the staged blob. The
    # encoding attribute produced a UTF-8 LF blob that differed from the raw input.
    path_oid = git._git(*config, 'hash-object', '--', relative).stdout.strip()
    command = ['git', '-C', str(git.root), *config, 'hash-object', '--stdin']
    stdin_oid = subprocess.run(
        [*command, '--path=' + relative], input=content, capture_output=True, check=True,
    ).stdout.strip()
    raw_oid = subprocess.run(
        command, input=content, capture_output=True, check=True,
    ).stdout.strip()
    assert path_oid == stdin_oid
    assert (path_oid != raw_oid) is use_git_filters

    retrieval = Retrieval(workspace)
    hit, = retrieval.search('三十天', scope)['matches']
    assert hit['sha256'] == 'git:' + path_oid.decode()

    observed = []
    original_observe = GitStore.observe

    def record_observe(self, *args, **kwargs):
        observed.append(self.root)
        return original_observe(self, *args, **kwargs)

    monkeypatch.setattr(GitStore, 'observe', record_observe)
    normal = retrieval.read(hit['source_id'], scope)
    assert observed == ([git.root] if use_git_filters else [])
    observed.clear()
    monkeypatch.setattr(GitStore, 'blob_oid', lambda self, path, data: None)
    fallback = retrieval.read(hit['source_id'], scope)

    assert observed == [git.root]
    assert normal == fallback == hit
    assert normal['snippet'] == '采购三十天'


def test_git_indexed_read_preserves_text_auto_historical_crlf(tmp_path):
    workspace, _, git, scope = setup(tmp_path)
    relative = '资料/采购.txt'
    content = '采购三十天\r\n'.encode()
    (git.root / relative).write_bytes(content)
    attributes = git.root / '.gitattributes'
    attributes.write_text('*.txt text=auto\n', encoding='utf-8')
    retrieval = Retrieval(workspace)
    normalized, = retrieval.search('采购', scope)['matches']

    # A newly checked-out HEAD can contain a blob staged before text=auto.
    attributes.unlink()
    git._git('-c', 'core.autocrlf=false', 'add', '--', relative)
    git._git('-c', 'user.name=Test', '-c', 'user.email=test@example.com',
             'commit', '--quiet', '-m', 'Store raw CRLF')
    attributes.write_text('*.txt text=auto\n', encoding='utf-8')
    head_oid = git._git('rev-parse', 'HEAD:' + relative).stdout.decode().strip()
    assert normalized['sha256'] != 'git:' + head_oid

    with pytest.raises(Error, match='^Original changed; search again$') as error:
        retrieval.read(normalized['source_id'], scope)
    assert error.value.code == 'STALE_INDEX'

    preserved, = retrieval.search('采购', scope)['matches']
    assert preserved['sha256'] == 'git:' + head_oid
    assert retrieval.read(preserved['source_id'], scope) == preserved


def test_git_indexed_read_preserves_safecrlf_error(tmp_path):
    workspace, _, git, scope = setup(tmp_path)
    source = git.root / '资料/采购.txt'
    source.write_bytes('采购三十天\n'.encode())
    retrieval = Retrieval(workspace)
    hit, = retrieval.search('采购', scope)['matches']

    (git.root / '.gitattributes').write_text('*.txt text eol=crlf\n', encoding='utf-8')
    git._git('config', 'core.safecrlf', 'true')
    with pytest.raises(Error) as error:
        retrieval.read(hit['source_id'], scope)
    assert error.value.code == 'GIT_ERROR'


def test_git_index_untracked_changed_removed_and_scope(tmp_path,monkeypatch):
    w,p,g,s=setup(tmp_path);r=Retrieval(w)
    f=g.root/'资料/采购.txt';f.write_text('采购三十天')
    first=r.search('采购',s);hit=first['matches'][0]
    assert hit['sha256'].startswith('git:')
    assert '三十天' in r.read(hit['source_id'],s)['snippet']
    # No parsing and no scan of another unselected project on an unchanged search.
    other=w.project_create('其他');(w.root/other['path']/'资料/坏.docx').write_bytes(b'bad')
    calls=[];original=r._extract_bytes
    monkeypatch.setattr(r,'_extract_bytes',lambda *a:(calls.append(a) or original(*a)))
    assert r.search('采购',s)['index']['changed_files']==0
    assert not calls
    f.write_text('采购六十天')
    with pytest.raises(Error) as e:r.read(hit['source_id'],s)
    assert e.value.code=='STALE_INDEX'
    assert not r.search('三十天',s)['matches']
    assert r.search('六十天',s)['matches']
    f.rename(g.root/'资料/改名.txt')
    assert r.search('六十天',s)['matches'][0]['source_path'].endswith('改名.txt')
    (g.root/'资料/改名.txt').unlink()
    assert not r.search('六十天',s)['matches']


def test_git_document_versions_and_unregistered_work_file(tmp_path):
    w,p,g,s=setup(tmp_path);r=Retrieval(w)
    f=g.root/'资料/要求.docx'
    d=Document();d.add_paragraph('原要求三十天');d.save(f)
    before=g.observe()['commit']
    d=Document();d.add_paragraph('新要求六十天');d.save(f)
    result=r.compare_project_file(p['project_id'],'资料/要求.docx',before)
    assert '三十天' in result['before']['text']
    assert '六十天' in result['after']['text']
    assert '新要求' in result['diff']
    draft=g.root/'工作/手放入.txt';draft.write_text('尚未登记的主稿')
    value=r.read_project_file(p['project_id'],'工作/手放入.txt')
    assert value['text']=='尚未登记的主稿'
    for returned_path in (value['source_path'],str(w.path(value['source_path']))):
        assert r.read_project_file(p['project_id'],returned_path)==value
    other=w.project_create('另一个项目')
    with pytest.raises(Error):
        r.read_project_file(other['project_id'],value['source_path'])
    with pytest.raises(Error):
        r.read_project_file(other['project_id'],str(w.path(value['source_path'])))
    import hashlib
    assert value['sha256']==hashlib.sha256('尚未登记的主稿'.encode()).hexdigest()
    assert not r.search('尚未登记',s)['matches']
    unsupported=g.root/'资料/附件.bin';unsupported.write_bytes(b'opaque')
    assert r.read_project_file(p['project_id'],'资料/附件.bin')['readability']=='unsupported'
    with pytest.raises(Error):r.read_project_file(p['project_id'],'../逃逸.txt')


def test_literal_root_and_publication_status(tmp_path):
    from aiws.jobs import Jobs, Artifacts
    w=Workspace(tmp_path);w.init()
    a=w.project_create('A_%');b=w.project_create('A_X')
    scope={'include_company':False,'include_professional':False,'project_ids':[a['project_id']],'topic_ids':[]}
    job=Jobs(w).create('publish','verify',scope)
    target=a['path']+'/成果/报告.md'
    Artifacts(w).save(job['job_id'],target,b'published',confirm=True)
    (w.root/b['path']/'资料/source.txt').write_text('other project')
    r=Retrieval(w);r.update()
    GitStore(w,a['project_id']).initialize()
    hit=r.search('published',scope)['matches'][0]
    assert hit['source_status']=='approved'
    both={**scope,'project_ids':[a['project_id'],b['project_id']]}
    assert r.search('other project',both)['matches']
    # Updating one literal root never removes a similarly named project's rows.
    r.update(scope)
    with r.connect() as db:
        assert db.execute('SELECT count(*) FROM sources WHERE project_id=?',(b['project_id'],)).fetchone()[0]


@pytest.mark.parametrize('use_git', [False, True])
def test_publication_approval_follows_only_case_aliases_with_approved_bytes(tmp_path, use_git):
    from aiws.jobs import Jobs, Artifacts

    w = Workspace(tmp_path)
    w.init()
    project = w.project_create('资料')
    scope = {'include_company': False, 'include_professional': False, 'project_ids': [project['project_id']], 'topic_ids': []}
    job = Jobs(w).create('publish', 'verify', scope)
    target = project['path'] + '/成果/Report.md'
    content = b'approved publication\r\nsecond line\r\n'
    Artifacts(w).save(job['job_id'], target, content, confirm=True)
    if use_git:
        git = GitStore(w, project['project_id'])
        git.initialize()
        git._git('config', 'core.autocrlf', 'true')

    original = w.path(target)
    renamed = original.with_name('report.md')
    case_alias = renamed.exists() and original.samefile(renamed)
    if case_alias:
        temporary = original.with_name('case-rename.md')
        original.rename(temporary)
        temporary.rename(renamed)
    else:
        renamed.write_bytes(content)

    retrieval = Retrieval(w)
    matches = {hit['source_path'].rsplit('/', 1)[-1]: hit['source_status']
               for hit in retrieval.search('publication', scope)['matches']}
    assert matches == ({'report.md': 'approved'} if case_alias else {'Report.md': 'approved', 'report.md': 'original'})

    renamed.write_bytes(b'edited publication')
    hits = retrieval.search('edited', scope)['matches']
    assert [hit['source_status'] for hit in hits] == ['original']


@pytest.mark.parametrize('extension',['xlsx','pdf'])
def test_binary_document_old_and_new_versions(tmp_path,extension):
    w,p,g,scope=setup(tmp_path)
    path=g.root/('资料/input.'+extension)
    def write(text):
        if extension=='xlsx':
            from openpyxl import Workbook
            book=Workbook();book.active['A1']=text;book.save(path)
        else:
            from reportlab.pdfgen import canvas
            page=canvas.Canvas(str(path));page.drawString(30,700,text);page.save()
    write('old maintenance 30 days')
    before=g.observe()['commit']
    write('new maintenance 90 days')
    compared=Retrieval(w).compare_project_file(p['project_id'],'资料/input.'+extension,before)
    assert '30 days' in compared['before']['text']
    assert '90 days' in compared['after']['text']
    assert compared['diff']
