from __future__ import annotations
import contextlib
import datetime as dt
import hashlib
import json
import os
import tempfile
import unicodedata
from copy import deepcopy
from pathlib import Path

from .platform_runtime import directory_label, file_lock, invalid_windows_component, is_path_alias, read_shared_bytes, read_utf8, replace_file, resolve_path

class Error(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)

def normalize_project_name(name):
    if not isinstance(name, str):
        raise Error('INVALID_NAME', 'Project name must be one directory component')
    name = unicodedata.normalize('NFC', name.strip())
    if not name or '/' in name or '\\' in name or name in ('.', '..'):
        raise Error('INVALID_NAME', 'Project name must be one directory component')
    return name

def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()

def digest(path):
    return hashlib.sha256(read_shared_bytes(path)).hexdigest()

def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.aiws-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        replace_file(name, path)
        if os.name != 'nt':
            d = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(d)
            finally: os.close(d)
    finally:
        if os.path.exists(name): os.unlink(name)

def put_json(path, value):
    atomic(path, (json.dumps(value, ensure_ascii=False, indent=2)+'\n').encode())

def load(path):
    try:
        value = json.loads(read_utf8(path))
    except (FileNotFoundError, NotADirectoryError) as e:
        raise Error('NOT_FOUND', f'Missing data file: {Path(path).name}') from e
    except (OSError, ValueError) as e:
        raise Error('INVALID_DATA', f'Cannot read {Path(path).name}: {type(e).__name__}') from e
    if not isinstance(value, dict) or value.get('schema_version') != 1:
        raise Error('SCHEMA_UNSUPPORTED', 'Expected schema_version 1')
    return value


def _file_version(path):
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class Workspace:
    def __init__(self, root):
        self.root = resolve_path(Path(root).expanduser())
        self.state = self.root / '.workspace'
        self._project_metadata = {}
        self._project_paths = {}
        self._job_cache = {}
        self._remote_projects = None
        self._remote_project_lookup = {}

    def path(self, relative):
        p = Path(relative)
        if p.anchor or '..' in p.parts:
            raise Error('OUT_OF_ROOT', 'Use a relative path without parent traversal')
        cursor = self.root
        for part in p.parts:
            if invalid_windows_component(part):
                raise Error('OUT_OF_ROOT', 'Invalid component in managed path')
            cursor = cursor / part
            if is_path_alias(cursor):
                raise Error('OUT_OF_ROOT', 'Links are not allowed in managed paths')
        resolved = resolve_path(self.root / p)
        if not resolved.is_relative_to(self.root):
            raise Error('OUT_OF_ROOT', 'Path escapes workspace')
        return resolved

    @contextlib.contextmanager
    def lock(self, key):
        folder = self.path('.workspace/locks')
        folder.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(key.encode()).hexdigest()
        with file_lock(folder / name):
            # Read-modify-write callers must start from the state protected by
            # the lock, even if they read the same record while waiting for it.
            if key.startswith('job:'):
                self.invalidate_job_cache(key.removeprefix('job:'))
            elif key == 'projects':
                self.invalidate_projects_cache()
            yield

    def invalidate_job_cache(self, jid):
        self._job_cache.pop(jid, None)

    def invalidate_projects_cache(self):
        self._project_metadata.clear()
        self._project_paths.clear()
        self._remote_projects = None
        self._remote_project_lookup.clear()
        # Task validation depends on registered project paths and scope.
        self._job_cache.clear()

    def read_job(self, jid, path, validate):
        version = _file_version(path)
        cached = self._job_cache.get(jid)
        if cached is not None and cached[0] == version and all(
                _file_version(self.path(relative)) == known for relative, known in cached[2]):
            job = cached[1]
            # A referenced file or directory can become an alias even though
            # the task and project metadata have not changed.
            for artifact in job['artifacts']:
                self.path(artifact['path'])
            return deepcopy(job)
        self.invalidate_job_cache(jid)
        if version is None:
            raise Error('NOT_FOUND', 'Job not found')
        job = validate(load(path))
        # Keep only validated snapshots and never associate bytes read during a
        # concurrent replacement with the replacement file's version.
        projects = []
        for pid in job['scope']['project_ids']:
            meta = self._project_paths.get(pid)
            known = self._project_metadata.get(meta)
            if known is None:
                return job
            projects.append((meta.relative_to(self.root), known[0]))
        if job['job_id'] == jid and _file_version(path) == version:
            self._job_cache[jid] = version, deepcopy(job), projects
        return job

    def _read_project_metadata(self, meta):
        version = _file_version(meta)
        cached = self._project_metadata.get(meta)
        if cached is not None and cached[0] == version:
            return deepcopy(cached[1])
        self._project_metadata.pop(meta, None)
        data = load(meta)
        if version is not None and _file_version(meta) == version:
            self._project_metadata[meta] = version, deepcopy(data)
        return data

    def path_lock_key(self, relative):
        return 'file:' + os.path.normcase(self.path(relative).relative_to(self.root).as_posix())

    def init(self):
        for p in ['公司知识/公司档案','公司知识/产品与技术','公司知识/经营管理','公司知识/规章制度','公司知识/公司资质','专业知识/项目管理','专业知识/供应链管理','专业知识/招投标','专业知识/经营分析','专业知识/文档模板','项目','跨项目专题','待整理'] + ['.workspace/'+p for p in ['index','jobs','locks','history','backups']]:
            self.path(p).mkdir(parents=True, exist_ok=True)
        with self.lock('config'):
            p = self.path('.workspace/config.json')
            if not p.exists(): put_json(p, {'schema_version':1,'name':'AI WorkSpace','created_at':now()})
            else: load(p)
        from .memories import backfill
        backfilled = backfill(self)
        # Backfill scanned the project list; do not leave that snapshot cached
        # on a long-lived instance (init historically never populated it).
        self.invalidate_projects_cache()
        return {'workspace':str(self.root),'schema_version':1,'memory_backfill':backfilled}

    def projects(self):
        from .remote_store import enabled, RemoteStore
        if enabled(self):
            if self._remote_projects is None:
                self._remote_projects = RemoteStore(self).projects()
            return deepcopy(self._remote_projects)
        result, paths = [], {}
        for meta in sorted(self.path('项目').rglob('.project.json')):
            meta = self.path(meta.relative_to(self.root))
            data = self._read_project_metadata(meta)
            pid = data.get('project_id')
            if not isinstance(pid,str) or not pid.startswith('PRJ-') or pid in paths:
                raise Error('DUPLICATE_PROJECT','Invalid or duplicate project identity')
            paths[pid] = meta
            result.append({**data,'path':meta.parent.relative_to(self.root).as_posix()})
        self._project_paths = paths
        return result

    def project_for(self,project_id):
        from .remote_store import enabled,RemoteStore
        if enabled(self):
            if project_id not in self._remote_project_lookup:
                remote=RemoteStore(self);row=remote.read_row('projects',project_id)
                if not row:raise Error('INVALID_SCOPE','Unknown project')
                self._remote_project_lookup[project_id] = remote.decode('projects',row)
            return deepcopy(self._remote_project_lookup[project_id])
        meta = self._project_paths.get(project_id)
        if meta is not None:
            relative = meta.relative_to(self.root)
            if self.path(relative).exists():
                value = self._read_project_metadata(meta)
                if value.get('project_id') == project_id:
                    return {**value, 'path': relative.parent.as_posix()}
        value=next((p for p in self.projects() if p['project_id']==project_id),None)
        if not value:raise Error('INVALID_SCOPE','Unknown project')
        return value

    def project_query(self,query='',limit=20,offset=0):
        if type(limit) is not int or not 1<=limit<=100 or type(offset) is not int or offset<0:raise Error('INVALID_ARGUMENT','Invalid pagination')
        from .remote_store import enabled,RemoteStore
        if enabled(self):
            remote=RemoteStore(self)
            conditions=[] if not query else [[('项目ID' if query.startswith('PRJ-') else '项目名称'),'intersects',query]]
            page=remote.transport.rows('projects',conditions=conditions,limit=limit,offset=offset,projection=['项目ID','项目名称','状态','项目目录'])
            return {'items':[{'project_id':r['项目ID'],'name':r['项目名称'],'status':{'待启动':'new','进行中':'active','暂停':'paused','已完成':'completed','已归档':'archived'}.get((r.get('状态') or [''])[0],'unknown'),'path':r['项目目录']} for r in page['items']], 'has_more':page['has_more'],'next_offset':offset+limit if page['has_more'] else None}
        rows=[p for p in self.projects() if not query or any(query.casefold() in x.casefold() for x in [p['project_id'],p['name']]+p.get('aliases',[]))]
        return {'items':[{k:p[k] for k in ('project_id','name','status','path')} for p in rows[offset:offset+limit]],'has_more':len(rows)>offset+limit,'next_offset':offset+limit if len(rows)>offset+limit else None}

    def project_create(self, name):
        from .remote_store import enabled, RemoteStore
        name = normalize_project_name(name)
        with self.lock('projects'):
            projects = self.projects()
            if any(p['name']==name for p in projects):raise Error('CONFLICT','Project name exists')
            if not invalid_windows_component(name) and self.path('项目/'+name).exists():
                raise Error('CONFLICT','Project directory already exists')
            pid = 'PRJ-'+str(max([int(p['project_id'][4:]) for p in projects]+[0])+1).zfill(4)
            target = self.path('项目/'+pid+'_'+directory_label(name))
            if target.exists():raise Error('CONFLICT','Project directory already exists')
            target.mkdir()
            for sub in ['资料','工作','成果','记忆','记忆/条目']: (target/sub).mkdir()
            data = {'schema_version':1,'project_id':pid,'name':name,'aliases':[],'status':'active'}
            self.invalidate_projects_cache()
            put_json(target/'.project.json',data)
            atomic(target/'记忆/TIMELINE.md',f'# {name} 时间线\n\n项目编号：{pid}\n'.encode())
            from .memories import Memories
            atomic(target/'记忆/MEMORY.md',Memories.index_text(data,[]).encode())
            atomic(target/'PROJECT.md',f'# {name}\n\n项目编号：{pid}\n\n## 背景\n待补充\n\n## 目标\n待补充\n\n## 范围\n本项目资料与成果\n\n## 关键角色\n本地用户：确认与验收\n\n## 当前里程碑\n已立项\n\n## 有效决策\n暂无\n\n## 待确认事项\n暂无\n\n## 权威资料目录\n资料/\n'.encode())
            if enabled(self):
                RemoteStore(self).write('projects',pid,{**data,'path':target.relative_to(self.root).as_posix()})
            created=next(p for p in self.projects() if p['project_id']==pid)
        # Git stays opt-in (AGENTS.md), but the caller must see that it is off.
        return {**created,'git':{'enabled':False,'hint':'Call initialize_project_git to enable change tracking for this project'}}

    def scope(self, scope):
        required = {'include_company', 'include_professional', 'project_ids'}
        supported = required | {'topic_ids'}
        if not isinstance(scope, dict) or not required <= scope.keys() <= supported:
            raise Error('INVALID_SCOPE', 'Explicit complete scope required')
        topic_ids = scope.get('topic_ids', [])
        if (any(type(scope[key]) is not bool for key in ('include_company', 'include_professional'))
                or any(not isinstance(ids, list) or any(not isinstance(item, str) for item in ids)
                       for ids in (scope['project_ids'], topic_ids))):
            raise Error('INVALID_SCOPE', 'Incorrect scope field types')
        for project_id in scope['project_ids']:
            self.project_for(project_id)
        if topic_ids:
            raise Error('INVALID_SCOPE', 'V1 topic registration not enabled; use explicit project scopes')
        # Job records and creation requests persist this same scope object.
        scope.setdefault('topic_ids', topic_ids)
        return scope

    def classify(self, relative):
        parts = Path(relative).parts
        if not parts:
            raise Error('INVALID_SCOPE', 'Path is not a managed knowledge path')
        if parts[0]=='公司知识': return 'company',None,'original'
        if parts[0]=='专业知识': return 'professional',None,'original'
        if len(parts)>=3 and parts[0]=='项目':
            meta=self.path(str(Path(*parts[:2])/'.project.json'))
            if meta.exists():
                p=self.project_for(self._read_project_metadata(meta)['project_id'])
                if not Path(relative).is_relative_to(p['path']):raise Error('INVALID_SCOPE','Project path drift')
                status='draft' if '工作' in parts else 'archived' if '归档' in parts else 'original'
                return 'project',p['project_id'],status
        raise Error('INVALID_SCOPE','Not a registered knowledge location')

    def allowed(self, relative, scope, drafts=False):
        self.path(relative)
        kind,pid,status = self.classify(relative)
        ok = (kind=='company' and scope['include_company']) or (kind=='professional' and scope['include_professional']) or (kind=='project' and pid in scope['project_ids'])
        if not ok or (status=='draft' and not drafts): raise Error('INVALID_SCOPE','Source outside permitted scope')
        return kind,pid,status
