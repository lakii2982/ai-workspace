import contextlib
import hashlib
import sqlite3
from pathlib import Path
import subprocess
import tempfile
import difflib
import re
from html.parser import HTMLParser
from .core import Error, now, load
from .platform_runtime import read_shared_bytes, resolve_path


_HTML_CACHE_SUFFIX = '/html-v2'


def _clean_html_text(parts):
    return re.sub(r'\s+', ' ', ''.join(parts)).strip()


class _HTMLExtractor(HTMLParser):
    """Extract visible HTML text only; this parser never loads or executes markup."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out=[];self.ignored=0;self.in_head=0;self.in_title=0;self.title=[];self.headings=[]
        self.body=[];self.tables=[];self.cells=[]
        self.title_count=0;self.heading_counts={};self.table_count=0

    def handle_starttag(self, tag, attrs):
        tag=tag.lower()
        if tag in ('script','style'):
            self.ignored+=1;return
        if self.ignored:return
        if tag=='head':self.in_head+=1
        elif tag=='title':self.in_title+=1;self.title=[]
        elif tag in ('h1','h2','h3','h4','h5','h6'):
            self.headings.append((tag,[]))
            self.body.append('\n')
        elif tag=='table':
            self.table_count+=1;self.tables.append({'number':self.table_count,'row':0,'cell':0})
            self.body.append('\n')
        elif tag=='tr' and self.tables:
            self._close_cell()
            self.tables[-1]['row']+=1;self.tables[-1]['cell']=0
        elif tag in ('td','th') and self.tables:
            self._close_cell()
            table=self.tables[-1];table['cell']+=1
            self.cells.append((table['number'],table['row'],table['cell'],[]))
        elif tag=='br':
            self._append('\n')

    def handle_endtag(self, tag):
        tag=tag.lower()
        if tag in ('script','style'):
            if self.ignored:self.ignored-=1
            return
        if self.ignored:return
        if tag=='head':self.in_head=max(0,self.in_head-1)
        elif tag=='title':
            text=_clean_html_text(self.title)
            if text:
                self.title_count+=1;self.out.append((f'html:title:{self.title_count}',text))
            self.title=[]
            self.in_title=max(0,self.in_title-1)
        elif tag in ('h1','h2','h3','h4','h5','h6') and self.headings:
            level,parts=self.headings.pop();text=_clean_html_text(parts)
            if text:
                self.heading_counts[level]=self.heading_counts.get(level,0)+1
                self.out.append((f'heading:{level}:{self.heading_counts[level]}',text))
        elif tag in ('td','th','tr','table') and self.tables:
            self._close_cell()
            if tag=='table':
                self.tables.pop()
                self.body.append('\n')

    def _close_cell(self):
        if self.cells and self.cells[-1][0] == self.tables[-1]['number']:
            number,row,cell,parts=self.cells.pop()
            text=_clean_html_text(parts)
            if text:
                self.out.append((f'table:{number}/row:{row}/cell:{cell}',text))

    def handle_data(self, data):
        if not self.ignored:
            self._append(data)

    def _append(self, data):
        if self.in_title:self.title.append(data)
        if self.headings:self.headings[-1][1].append(data)
        if self.cells:self.cells[-1][3].append(data)
        if not (self.in_head or self.in_title or self.headings or self.cells):self.body.append(data)

    def chunks(self):
        body=_clean_html_text(self.body)
        return self.out + ([('html:body:1',body)] if body else [])


def extract_html(path):
    try:
        text=read_shared_bytes(path).decode('utf-8-sig')
    except UnicodeDecodeError as error:
        raise Error('PARSE_LIMITED','HTML is not UTF-8 text') from error
    parser=_HTMLExtractor()
    try:
        parser.feed(text);parser.close()
    except Exception as error:
        raise Error('PARSE_ERROR','Malformed HTML could not be read') from error
    return parser.chunks()


def extract(path):
    ext=path.suffix.lower()
    if ext in ('.md','.txt'):
        return [(f'line:{i}',line) for i,line in enumerate(read_shared_bytes(path).decode('utf-8-sig').splitlines(),1) if line.strip()]
    if ext in ('.html','.htm'):
        return extract_html(path)
    if ext=='.docx':
        from docx import Document
        doc=Document(path)
        out=[(f'paragraph:{i}',p.text) for i,p in enumerate(doc.paragraphs,1) if p.text.strip()]
        out += [(f'table:{t}/row:{r}/cell:{c}',cell.text) for t,table in enumerate(doc.tables,1) for r,row in enumerate(table.rows,1) for c,cell in enumerate(row.cells,1) if cell.text.strip()]
        return out
    if ext=='.xlsx':
        from openpyxl import load_workbook
        from itertools import zip_longest
        formulas=load_workbook(path,read_only=True,data_only=False)
        values=load_workbook(path,read_only=True,data_only=True)
        out=[]
        try:
            # Cached values stream row-by-row alongside the formulas: random
            # access on a read-only sheet re-parses the XML up to the target
            # row, which turns formula-heavy sheets quadratic.
            for sheet in formulas:
                for row,cached_row in zip_longest(sheet.iter_rows(),values[sheet.title].iter_rows(),fillvalue=()):
                    cached={c.coordinate:c.value for c in cached_row if c.value is not None}
                    for cell in row:
                        if cell.value is not None:
                            text=str(cell.value)
                            if cell.data_type=='f': text+=f' [cached={cached.get(cell.coordinate)}; cache may be stale; not recalculated]'
                            out.append((f'{sheet.title}!{cell.coordinate}',text))
        finally: formulas.close();values.close()
        return out
    if ext=='.pdf':
        from pypdf import PdfReader
        out=[]
        for n,p in enumerate(PdfReader(path).pages,1):
            text=p.extract_text() or ''
            if not text.strip(): raise Error('PARSE_LIMITED',f'PDF page {n} has no extractable text; OCR required')
            out.append((f'page:{n}',text))
        return out
    raise Error('PARSE_UNSUPPORTED',f'Unsupported format {ext}')


def _stat_signature(path):
    stat = path.stat()
    return f'{stat.st_dev}/{stat.st_ino}/{stat.st_size}/{stat.st_mtime_ns}/{stat.st_ctime_ns}'


class Retrieval:
    def __init__(self,w): self.w=w
    @contextlib.contextmanager
    def connect(self):
        db=sqlite3.connect(self.w.path('.workspace/index/sources.sqlite'),timeout=30)
        db.row_factory=sqlite3.Row
        try:
            if db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
                db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS sources (source_id TEXT PRIMARY KEY, source_path TEXT, scope_type TEXT, project_id TEXT, title TEXT, locator TEXT, snippet TEXT, sha256 TEXT, indexed_at TEXT, source_status TEXT)')
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(source_id UNINDEXED, snippet, tokenize='trigram')")
            db.execute('CREATE INDEX IF NOT EXISTS sources_by_path ON sources(source_path)')
            db.execute("""
                CREATE TABLE IF NOT EXISTS source_files (
                    root TEXT NOT NULL, path TEXT NOT NULL, version TEXT,
                    status TEXT, error TEXT, PRIMARY KEY(root,path)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS source_file_stats (
                    root TEXT NOT NULL, path TEXT NOT NULL, signature TEXT NOT NULL,
                    PRIMARY KEY(root,path)
                )
            """)
            db.execute('CREATE TABLE IF NOT EXISTS history_event_failures (name TEXT PRIMARY KEY, signature TEXT NOT NULL)')
            # Parsed event files are cacheable by stat signature: once an event
            # is committed its payload never changes, so a warm refresh reuses
            # the approval without reopening it.
            db.execute("""
                CREATE TABLE IF NOT EXISTS history_events (
                    name TEXT PRIMARY KEY, signature TEXT NOT NULL,
                    approved_path TEXT, new_hash TEXT
                )
            """)
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
    def update(self, scope=None, *, strict=True):
        """Refresh selected roots and only replace rows for changed files."""
        if scope is not None:self.w.scope(scope)
        projects = self.w.projects() if scope is None else [
            self.w.project_for(pid) for pid in dict.fromkeys(scope['project_ids'])
        ]
        roots = []
        if scope is None or scope['include_company']:roots.append(('公司知识', None))
        if scope is None or scope['include_professional']:roots.append(('专业知识', None))
        roots += [(p['path'],p['project_id']) for p in projects]
        changed=0;failures={}
        for root,pid in roots:
            # A slow file parser may delay another search in this root, but
            # does not exclude work in unrelated roots or hold a SQLite writer.
            with self.w.lock('index-root:'+root):
                n,errors=self._update_root(root,pid,strict)
            changed+=n
            failures.update((error['path'],error) for error in errors)
        with self.connect() as db:
            count=db.execute('SELECT count(*) FROM sources').fetchone()[0]
        return {'sources':count,'changed_files':changed,'failures':list(failures.values())}

    def _read_approvals(self, root, strict):
        approvals={};failures=[];bad={}
        folder=self.w.path('.workspace/history/events')
        # Share the failure signatures across callers and report each new bad
        # version once. Parsed events are cached by stat signature, so an
        # append-only history costs one read per file instead of one per
        # refresh. Release this lock before doing any source parsing.
        with self.w.lock('index-history-events'), self.connect() as db:
            cached_failures=dict(db.execute('SELECT name, signature FROM history_event_failures'))
            cached_events={r['name']:dict(r) for r in db.execute(
                'SELECT name, signature, approved_path, new_hash FROM history_events')}
            present=set();upserts=[];stale=set()
            for event in sorted(folder.glob('*.json')):
                name=event.name
                present.add(name)
                try:
                    signature=_stat_signature(event)
                except OSError:
                    signature=None
                prior=cached_events.get(name)
                if signature is not None and prior and prior['signature']==signature:
                    path,new_hash=prior['approved_path'],prior['new_hash']
                    if path is not None and new_hash is not None and path.startswith(root+'/'):
                        by_path=approvals.setdefault(path.casefold(),{})
                        by_path.setdefault(path,set()).add(new_hash)
                    continue
                if not strict and signature is not None and cached_failures.get(name)==signature:
                    bad[name]=signature
                    continue
                try:
                    record=load(event)
                    if record.get('phase')!='committed' or not record.get('confirmed'):
                        # Remember irrelevant-but-valid events too: they must
                        # not be reparsed on every refresh either.
                        (upserts.append((name,signature,None,None)) if signature is not None
                         else stale.add(name))
                        continue
                    path=record.get('path');new_hash=record.get('new_hash')
                    if not isinstance(path,str) or not isinstance(new_hash,str):
                        raise Error('INVALID_DATA','Confirmed history event requires a path and hash')
                except Error as error:
                    failures.append({'path':event.relative_to(self.w.root).as_posix(),'code':error.code})
                    if signature is not None and not isinstance(error.__cause__, OSError):
                        bad[name]=signature
                    stale.add(name)
                    continue
                if signature is not None:
                    upserts.append((name,signature,path,new_hash))
                else:
                    stale.add(name)
                if path.startswith(root+'/'):
                    by_path=approvals.setdefault(path.casefold(),{})
                    by_path.setdefault(path,set()).add(new_hash)
            removed=cached_failures.keys()-bad.keys()
            changed=[(name, signature) for name,signature in bad.items() if cached_failures.get(name)!=signature]
            if removed:
                db.executemany('DELETE FROM history_event_failures WHERE name=?',[(name,) for name in removed])
            if changed:
                db.executemany('INSERT OR REPLACE INTO history_event_failures VALUES (?,?)',changed)
            stale |= cached_events.keys()-present
            if stale:
                db.executemany('DELETE FROM history_events WHERE name=?',[(name,) for name in stale])
            if upserts:
                db.executemany('INSERT OR REPLACE INTO history_events VALUES (?,?,?,?)',upserts)
        return approvals,failures

    def _update_root(self, root, pid, strict):
        git=None;observation=None
        if pid:
            from .git_store import GitStore
            git=GitStore(self.w,pid)
            if git.enabled:observation=git.observe(include_status=False)
        if observation is not None:
            candidates=((root+'/'+path,'git:'+oid,path) for path,oid in observation['files'].items())
        else:
            candidates=((p.relative_to(self.w.root).as_posix(),None,None)
                        for p in sorted(self.w.path(root).rglob('*')) if p.is_file())
        with self.connect() as db:
            cached = {r['path']: dict(r) for r in db.execute(
                'SELECT f.*, s.signature FROM source_files AS f '
                'LEFT JOIN source_file_stats AS s USING(root,path) WHERE f.root=?', (root,))}
            # Also see paths from pre-incremental indexes. A first refresh
            # rebuilds those paths individually and prunes deleted ones.
            old={r[0] for r in db.execute(
                'SELECT DISTINCT source_path FROM sources WHERE source_path>=? AND source_path<?',
                (root+'/',root+'0'))}

        approvals,failures=self._read_approvals(root,strict)
        seen=set(); replacements=[]; status_updates=[]; changed=0
        signatures = []
        for rel,version,local in candidates:
            parts=Path(rel).parts
            # Memory is recalled through its own index and is never source evidence.
            if (any(x.startswith('.') or x.startswith('~$') for x in parts)
                    or '工作' in parts or '记忆' in parts):
                continue
            seen.add(rel)
            before=cached.get(rel)
            is_html=Path(rel).suffix.lower() in ('.html','.htm')
            retry_html=is_html and before and before['error']=='PARSE_UNSUPPORTED'
            indexed_version=before['version'] if before else None
            if is_html and indexed_version:
                # The cache key tracks the extractor revision. References in
                # sources still use the original content hash or Git object ID.
                indexed_version=(indexed_version.removesuffix(_HTML_CACHE_SUFFIX)
                                 if indexed_version.endswith(_HTML_CACHE_SUFFIX) else None)
            rows=[];status=None;code=None;signature=None
            try:
                path=self.w.path(rel)
                kind,project_id,status=self.w.classify(rel)
                approved_versions = set()
                for approved_path, hashes in approvals.get(rel.casefold(), {}).items():
                    if approved_path != rel:
                        # Case folding finds possible aliases. The filesystem decides identity.
                        try:
                            if not path.samefile(self.w.path(approved_path)):
                                continue
                        except (OSError, Error):
                            continue
                    approved_versions.update(hashes)
                content=None
                if local is None:
                    signature = _stat_signature(path)
                    if (not strict and before and before['signature'] == signature
                            and indexed_version and not indexed_version.startswith('git:')
                            and before['error'] in (None, 'PARSE_UNSUPPORTED', 'PARSE_LIMITED')
                            and not retry_html):
                        version = indexed_version
                    else:
                        content = read_shared_bytes(path)
                        version = hashlib.sha256(content).hexdigest()
                        if not before or before['signature'] != signature:
                            signatures.append((root, rel, signature))
                    if version in approved_versions:
                        status = 'approved'
                elif approved_versions:
                    content = git.read_version(observation['commit'], local)
                    if hashlib.sha256(content).hexdigest() in approved_versions:
                        status = 'approved'
                if before and indexed_version==version:
                    if before['error'] is None:
                        if before['status']!=status:status_updates.append((status,rel))
                        continue
                    if before['error'] in ('PARSE_UNSUPPORTED','PARSE_LIMITED') and not retry_html:
                        failures.append({'path':rel,'code':before['error']})
                        continue
                    # Transient I/O or runtime failures should not hide a
                    # document forever just because its bytes did not change.
                changed+=1
                if content is None:content=git.read_version(observation['commit'],local)
                for loc,body in self._extract_bytes(content,path.suffix):
                    sid=hashlib.sha256(f'{kind}:{project_id}:{rel}:{loc}'.encode()).hexdigest()[:32]
                    rows.append((sid,rel,kind,project_id,path.name,loc,body,version,now(),status))
            except Exception as e:
                code=e.code if isinstance(e,Error) else 'PARSE_ERROR'
                failures.append({'path':rel,'code':code})
                if before and indexed_version==version and before['error']==code:continue
            # Replacement removes the previous stats row even if the retry
            # succeeded on the same bytes.
            if signature is not None and before and before['signature']==signature:
                signatures.append((root,rel,signature))
            cache_version=version+_HTML_CACHE_SUFFIX if is_html and version is not None else version
            replacements.append((rel,cache_version,status,code,rows))
        removed=(old|cached.keys())-seen
        if not (replacements or removed or status_updates or signatures):return changed,failures
        with self.connect() as db:
            # No file access or parsing inside this write transaction. A path
            # and its FTS entries are replaced together even if a write fails.
            for rel in sorted(removed):self._delete_path(db,root,rel,rel in old)
            for rel,version,status,code,rows in replacements:
                self._delete_path(db,root,rel,rel in old)
                db.executemany('INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,?)',rows)
                db.executemany('INSERT INTO terms VALUES (?,?)',[(r[0],r[6]) for r in rows])
                db.execute('INSERT INTO source_files VALUES (?,?,?,?,?)',(root,rel,version,status,code))
            for status,rel in status_updates:
                db.execute('UPDATE sources SET source_status=? WHERE source_path=?',(status,rel))
                db.execute('UPDATE source_files SET status=? WHERE root=? AND path=?',(status,root,rel))
            db.executemany('INSERT OR REPLACE INTO source_file_stats VALUES (?,?,?)', signatures)
        return changed,failures

    @staticmethod
    def _delete_path(db,root,rel,has_sources):
        if has_sources:
            db.execute('DELETE FROM terms WHERE source_id IN (SELECT source_id FROM sources WHERE source_path=?)',(rel,))
            db.execute('DELETE FROM sources WHERE source_path=?',(rel,))
        db.execute('DELETE FROM source_files WHERE root=? AND path=?',(root,rel))
        db.execute('DELETE FROM source_file_stats WHERE root=? AND path=?',(root,rel))

    def _extract_bytes(self, content, suffix):
        folder=self.w.path('.workspace/index/parse-temp');folder.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as temporary:
            path=Path(temporary)/('source'+suffix)
            path.write_bytes(content)
            return extract(path)

    def read_project_file(self,project_id,path,commit=None):
        from .git_store import GitStore
        project=self.w.project_for(project_id)
        relative=Path(path)
        if '..' in relative.parts or (relative.anchor and not relative.is_absolute()):raise Error('OUT_OF_ROOT','Path must stay in the selected project')
        if relative.is_absolute():
            try: relative=resolve_path(relative).relative_to(self.w.path(project['path']))
            except ValueError:raise Error('OUT_OF_ROOT','File is outside the selected project') from None
        elif relative.parts[:1]==('项目',):
            try: relative=relative.relative_to(project['path'])
            except ValueError:raise Error('INVALID_SCOPE','File belongs to another project') from None
        if not relative.parts:
            raise Error('INVALID_SCOPE','Path is not a managed knowledge path')
        target=self.w.path(project['path']+'/'+relative.as_posix())
        git=GitStore(self.w,project_id)
        version=commit
        if commit is not None or git.enabled:
            if version is None:version=git.observe(include_status=False)['commit']
            content=git.read_version(version,relative.as_posix())
        else:
            if not target.is_file():raise Error('NOT_FOUND','Project file missing')
            content=read_shared_bytes(target)
        result={'project_id':project_id,'path':relative.as_posix(),'source_path':project['path']+'/'+relative.as_posix(),'commit':version,
                'sha256':hashlib.sha256(content).hexdigest()}
        try:
            chunks=self._extract_bytes(content,target.suffix)
            return {**result,'readability':'readable','chunks':[{'locator':loc,'text':text} for loc,text in chunks],'text':'\n'.join(text for _,text in chunks)}
        except Exception as e:
            return {**result,'readability':'limited' if isinstance(e,Error) and e.code=='PARSE_LIMITED' else 'unsupported' if isinstance(e,Error) and e.code=='PARSE_UNSUPPORTED' else 'error','code':e.code if isinstance(e,Error) else 'PARSE_ERROR','chunks':[],'text':''}

    def compare_project_file(self,project_id,path,before,after=None):
        old=self.read_project_file(project_id,path,before)
        new=self.read_project_file(project_id,path,after)
        return {'before':old,'after':new,'diff':'\n'.join(difflib.unified_diff(old['text'].splitlines(),new['text'].splitlines(),fromfile=before,tofile=new['commit'] or 'working')) if old['readability']==new['readability']=='readable' else None}

    def clause(self,scope):
        self.w.scope(scope)
        clauses=[]; args=[]
        if scope['include_company']: clauses.append("scope_type='company'")
        if scope['include_professional']: clauses.append("scope_type='professional'")
        if scope['project_ids']:
            clauses.append('(scope_type=\'project\' AND project_id IN ('+','.join('?' for _ in scope['project_ids'])+'))')
            args.extend(scope['project_ids'])
        return '('+' OR '.join(clauses or ['0'])+')',args
    def search(self,query,scope,limit=20,strict=False,offset=0):
        if not isinstance(query,str):raise Error('INVALID_ARGUMENT','Query length must be 1–500')
        query=query.strip()
        if not 1<=len(query)<=500:raise Error('INVALID_ARGUMENT','Query length must be 1–500')
        if type(limit) is not int or not 1<=limit<=100 or type(offset) is not int or offset<0:
            raise Error('INVALID_ARGUMENT','Invalid pagination')
        clause,args=self.clause(scope)
        if type(strict) is not bool: raise Error('INVALID_ARGUMENT','strict must be a boolean')
        report=self.update(scope, strict=strict)
        if offset >= 2**63:
            return {'matches':[],'index':report}
        with self.connect() as db:
            # Literal matching keeps punctuation and SQL/FTS operators as data.
            if len(query)>=3:
                literal='"'+query.replace('"','""')+'"'
                condition='source_id IN (SELECT source_id FROM terms WHERE terms MATCH ?)'
                match=literal
            else:
                condition='instr(lower(snippet),lower(?))>0'
                match=query
            rows=db.execute('SELECT * FROM sources WHERE '+clause+' AND ('+condition+
                            ' OR instr(lower(title),lower(?))>0) ORDER BY rowid LIMIT ? OFFSET ?',
                            args+[match,query,limit,offset]).fetchall()
        return {'matches':[dict(r) for r in rows],'index':report}

    def _read_git_source(self, value, path):
        from .git_store import GitStore

        git = GitStore(self.w, value['project_id'])
        local = Path(value['source_path']).relative_to(git.project['path']).as_posix()
        expected = value['sha256'][4:]
        try:
            if git.enabled and path.is_file():
                content = read_shared_bytes(path)
                oid = git.blob_oid(local, content)
                if oid is not None:
                    if oid != expected:
                        raise Error('STALE_INDEX', 'Original changed; search again')
                    return content
        except (OSError, subprocess.TimeoutExpired):
            pass
        observation = git.observe(include_status=False)
        if observation['files'].get(local) != expected:
            raise Error('STALE_INDEX', 'Original changed; search again')
        return git.read_version(observation['commit'], local)

    def read(self,source_id,scope,expected_hash=None):
        clause,args=self.clause(scope)
        with self.connect() as db:
            row=db.execute('SELECT * FROM sources WHERE source_id=? AND '+clause,[source_id]+args).fetchone()
        if row is None: raise Error('NOT_FOUND','Source not found in authorized scope')
        value=dict(row)
        if expected_hash is not None and value['sha256']!=expected_hash:
            raise Error('STALE_INDEX','The cited version was replaced; search for current evidence')
        self.w.allowed(value['source_path'],scope)
        path=self.w.path(value['source_path'])
        if value['sha256'].startswith('git:'):
            content=self._read_git_source(value,path)
        else:
            try:
                content=read_shared_bytes(path)
            except FileNotFoundError:
                raise Error('STALE_INDEX','Original changed; update index and search again') from None
            if hashlib.sha256(content).hexdigest()!=value['sha256']:
                raise Error('STALE_INDEX','Original changed; update index and search again')
        chunks=dict(self._extract_bytes(content,path.suffix))
        if value['locator'] not in chunks: raise Error('STALE_INDEX','Locator no longer exists')
        value['snippet']=chunks[value['locator']]
        return value
