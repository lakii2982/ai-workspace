import hashlib
import json
import re
from collections import Counter, defaultdict, deque
from pathlib import Path
from .core import Error, atomic, digest, load, now, put_json
from .platform_runtime import directory_label, read_shared_bytes

STATES={'new','in_progress','review','completed','blocked','cancelled'}
PROGRESS_LISTS=('completed','next_steps','open_issues','decisions')
TEXT_LISTS=('acceptance',*PROGRESS_LISTS)
TRANSITIONS={
    'new': {'new', 'in_progress', 'review', 'blocked', 'cancelled'},
    'in_progress': {'in_progress', 'review', 'completed', 'blocked', 'cancelled'},
    'review': {'review', 'in_progress', 'completed', 'blocked', 'cancelled'},
    'blocked': {'blocked', 'in_progress', 'review', 'cancelled'},
    'completed': {'completed'},
    'cancelled': {'cancelled'},
}
REQUIRED=('job_id','title','goal','status','last_agent','updated_at','scope','revision',
          'acceptance','completed','next_steps','open_issues','decisions','artifacts','sources')
GRAPH_SOURCES={'dsh','bridge','workspace','supervisor'}
GRAPH_STATUSES={'blocked','ready','dispatching','running','stopping','stopped','succeeded','failed','superseded'}
RUN_STATUSES={'running','succeeded','failed'}
GRAPH_ID=re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
GRAPH_FIELDS={'jid','title','workRoot','version','createdAt','updatedAt','nodes','events','delivery','halt'}
class Jobs:
    def __init__(self,w):
        self.w=w
        self._validated_orchestrations = {}
    @staticmethod
    def validate_context(context):
        allowed={'working_on','resume_note','working_files','memory_refs','reviewed_files',
                 'base_commit','checkpoint_commit','checkpoint_ref'}
        if not isinstance(context,dict):
            raise Error('INVALID_ARGUMENT','Context patch must be an object')
        unknown=set(context)-allowed
        if unknown:
            raise Error('INVALID_ARGUMENT','Unknown context field(s): '+', '.join(sorted(unknown))+
                        '. Allowed: '+', '.join(sorted(allowed)))
        for key in ('working_on','resume_note','checkpoint_commit','checkpoint_ref'):
            if key in context and not isinstance(context[key],str):
                raise Error('INVALID_ARGUMENT','Context text must be a string')
        if context.get('base_commit') is not None and not isinstance(context['base_commit'],str):
            raise Error('INVALID_ARGUMENT','Invalid base commit')
        for key in ('working_files','reviewed_files'):
            if key in context:
                if not isinstance(context[key],list):raise Error('INVALID_ARGUMENT','Expected file list')
                for item in context[key]:
                    if not isinstance(item,dict) or not isinstance(item.get('path'),str):
                        raise Error('INVALID_ARGUMENT','Expected file path')
                    if key=='reviewed_files' and not isinstance(item.get('observation_commit'),str):
                        raise Error('INVALID_ARGUMENT','Expected read version')
        if 'memory_refs' in context and (not isinstance(context['memory_refs'],list) or any(not isinstance(x,str) for x in context['memory_refs'])):
            raise Error('INVALID_ARGUMENT','Expected memory event IDs')
    def file(self,jid):
        if not isinstance(jid,str) or not jid.startswith('JOB-') or not jid[4:].isdigit(): raise Error('INVALID_ARGUMENT','Invalid job ID')
        return self.w.path(f'.workspace/jobs/{jid}/job.json')
    def validate(self,j):
        if not isinstance(j,dict):raise Error('INVALID_DATA','Job record must be an object')
        missing=[k for k in REQUIRED if k not in j]
        if missing:raise Error('INVALID_DATA','Missing job fields: '+', '.join(missing))
        self.validate_context(j.get('context',{}))
        if j.get('schema_version')!=1: raise Error('SCHEMA_UNSUPPORTED','Unsupported job schema')
        self.file(j['job_id']);self.w.scope(j['scope'])
        if j.get('status') not in STATES or type(j.get('revision')) is not int or j['revision']<1: raise Error('INVALID_DATA','Invalid state/revision')
        for k in ['title','goal','last_agent','updated_at']:
            if not isinstance(j.get(k),str) or not j[k]: raise Error('INVALID_DATA',f'Invalid {k}')
        for k in TEXT_LISTS:
            if not isinstance(j.get(k),list) or any(not isinstance(x,str) for x in j[k]):raise Error('INVALID_DATA',f'Invalid {k}')
        for key,fields in [('artifacts',['path','hash','purpose','status']),('sources',['source_id','locator','hash'])]:
            if not isinstance(j.get(key),list):raise Error('INVALID_DATA',f'Invalid {key}')
            for item in j[key]:
                if not isinstance(item,dict) or any(not isinstance(item.get(f),str) for f in fields):raise Error('INVALID_DATA',f'Invalid {key} record')
                if key=='artifacts':self.w.allowed(item['path'],j['scope'],drafts=True)
        return j

    def _validate_work_root(self, job, work_root):
        # Reuse the same directory name advertised by resume_job/job_directories.
        name = job.get('directory_name', job['job_id'])
        if not isinstance(name, str) or Path(name).name != name or name in ('', '.', '..'):
            raise Error('INVALID_DATA', 'Invalid task directory name')
        root = Path(work_root)
        if work_root in (str(root), root.as_posix()) and root.is_relative_to(self.w.root):
            relative = root.relative_to(self.w.root)
            for pid in job['scope']['project_ids']:
                project = self.w.project_for(pid)
                if relative == Path(project['path']) / '工作' / name:
                    if self.w.path(relative) == root and (not root.exists() or root.is_dir()):
                        return
        raise Error('INVALID_SCOPE', "Orchestration workRoot must be this task's owned work directory")

    @staticmethod
    def _validate_orchestration(jid, graph):
        """Validate WorkGraph identity and structure without dropping runtime fields."""
        def text(record, fields):
            if any(not isinstance(record.get(field), str) for field in fields):
                raise Error('INVALID_ARGUMENT', 'Invalid orchestration text: ' + ', '.join(fields))

        def node_id(value):
            return (isinstance(value, str) and GRAPH_ID.fullmatch(value)
                    and value not in ('prototype', 'constructor'))

        if not isinstance(graph, dict) or not set(graph) <= GRAPH_FIELDS or graph.get('jid') != jid:
            raise Error('INVALID_ARGUMENT', 'Expected a WorkGraph belonging to this job')
        text(graph, ('title', 'workRoot', 'createdAt', 'updatedAt'))
        if not graph['title'] or type(graph.get('version')) is not int or graph['version'] < 1:
            raise Error('INVALID_ARGUMENT', 'Invalid orchestration title or version')
        nodes = graph.get('nodes')
        if not isinstance(nodes, dict):
            raise Error('INVALID_ARGUMENT', 'Orchestration nodes must be an object')
        remaining = {}
        successors = defaultdict(list)
        for key, node in nodes.items():
            if not node_id(key) or not isinstance(node, dict) or node.get('id') != key:
                raise Error('INVALID_ARGUMENT', 'Orchestration node ID must match its map key')
            text(node, ('title', 'source', 'plannedAgent', 'status', 'updatedAt'))
            if not node['title'] or not node['plannedAgent'] or node['source'] not in GRAPH_SOURCES:
                raise Error('INVALID_ARGUMENT', 'Invalid orchestration node title, agent, or source')
            if node['status'] not in GRAPH_STATUSES or type(node.get('attempt')) is not int or node['attempt'] < 0:
                raise Error('INVALID_ARGUMENT', 'Invalid orchestration node state')
            if not isinstance(node.get('artifacts'), list):
                raise Error('INVALID_ARGUMENT', 'Invalid orchestration artifacts')
            for artifact in node['artifacts']:
                if not isinstance(artifact, dict):
                    raise Error('INVALID_ARGUMENT', 'Invalid orchestration artifact')
                text(artifact, ('ref', 'sha256', 'name', 'mime'))
            dependencies = node.get('dependencies')
            if (not isinstance(dependencies, list)
                    or any(not node_id(dep) or dep not in nodes or dep == key for dep in dependencies)
                    or len(set(dependencies)) != len(dependencies)):
                raise Error('INVALID_ARGUMENT', 'Invalid orchestration dependencies')
            remaining[key] = len(dependencies)
            for dependency in dependencies:
                successors[dependency].append(key)
            if 'run' in node:
                run = node['run']
                if not isinstance(run, dict):
                    raise Error('INVALID_ARGUMENT', 'Invalid orchestration run')
                text(run, ('id', 'source', 'status', 'agent', 'protocol', 'startedAt'))
                if run['source'] not in {'dsh', 'bridge'} or run['status'] not in RUN_STATUSES:
                    raise Error('INVALID_ARGUMENT', 'Invalid orchestration run')
        ready = deque(key for key, count in remaining.items() if not count)
        visited = 0
        while ready:
            visited += 1
            for successor in successors[ready.popleft()]:
                remaining[successor] -= 1
                if not remaining[successor]:
                    ready.append(successor)
        if visited != len(nodes):
            raise Error('INVALID_ARGUMENT', 'Orchestration dependencies contain a cycle')
        events = graph.get('events')
        if not isinstance(events, list):
            raise Error('INVALID_ARGUMENT', 'Invalid orchestration events')
        for event in events:
            if not isinstance(event, dict) or ('nodeId' in event and not node_id(event['nodeId'])):
                raise Error('INVALID_ARGUMENT', 'Invalid orchestration event')
            # Events can refer to nodes from an earlier plan.
            text(event, ('at', 'type', 'summary'))
            if 'dedupeKey' in event:
                text(event, ('dedupeKey',))
        for field, fields in (('delivery', ('evidence', 'at')), ('halt', ('reason', 'at'))):
            if field not in graph:
                continue
            record = graph[field]
            if not isinstance(record, dict):
                raise Error('INVALID_ARGUMENT', f'Invalid orchestration {field}')
            if 'confirmedAt' in record:
                text(record, ('confirmedAt',))
            text(record, fields)
        if 'delivery' in graph:
            hashes = graph['delivery'].get('hashes')
            if not isinstance(hashes, list) or any(not isinstance(value, str) for value in hashes):
                raise Error('INVALID_ARGUMENT', 'Invalid orchestration delivery hashes')

    @staticmethod
    def _orchestration_result(job):
        return {key: job.get(key) for key in ('job_id', 'revision', 'orchestration')}

    @staticmethod
    def _orchestration_hash(graph, lease_token=None):
        request = json.dumps([lease_token, graph], sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(request.encode()).hexdigest()

    @staticmethod
    def _matches_orchestration_receipt(receipt, revision, fingerprint, field='hash'):
        return (isinstance(receipt, dict) and type(receipt.get('revision')) is int
                and receipt['revision'] == revision and receipt.get(field) == fingerprint)

    def get_orchestration(self, jid):
        """Read the graph, reusing validation for its exact revision and contents."""
        job = self.get(jid)
        graph = job.get('orchestration')
        revision = job['revision']
        receipt = job.get('orchestration_receipt')
        result = self._orchestration_result(job)
        if graph is None:
            if isinstance(receipt, dict) and isinstance(receipt.get('hash'), str):
                raise Error('INVALID_DATA', 'Stored orchestration is missing')
            return result

        lease = job.get('lease')
        lease_token = lease.get('token') if isinstance(lease, dict) else None
        try:
            fingerprint = self._orchestration_hash(graph, lease_token)
        except (TypeError, ValueError, RecursionError) as exc:
            raise Error('INVALID_DATA', 'Stored orchestration must be finite JSON data') from exc

        key = (revision, fingerprint)
        if isinstance(graph, dict) and graph.get('jid') == jid and (
            self._matches_orchestration_receipt(receipt, revision, fingerprint)
            or self._matches_orchestration_receipt(receipt, revision, fingerprint, 'graph_hash')
            or self._validated_orchestrations.get(jid) == key
        ):
            return result

        try:
            self._validate_orchestration(jid, graph)
        except Error as exc:
            raise Error('INVALID_DATA', exc.message) from exc
        self._validate_work_root(job, graph['workRoot'])
        # Service creates a fresh Jobs per request. Keep only proof of the
        # exact revision and graph verified as part of this request.
        self._validated_orchestrations[jid] = key
        return result

    def save_orchestration(self, jid, revision, plan, lease_token=None):
        from .remote_store import enabled
        from .workflow import check_lease

        path = self.file(jid)
        if type(revision) is not int or revision < 1 or (lease_token is not None and not isinstance(lease_token, str)):
            raise Error('INVALID_ARGUMENT', 'Expected a positive job revision and optional lease token')
        with self.w.lock('job:' + jid):
            job = self.get(jid)
            check_lease(job, lease_token, require=enabled(self.w))
            self._validate_orchestration(jid, plan)
            self._validate_work_root(job, plan['workRoot'])
            try:
                fingerprint = self._orchestration_hash(plan, lease_token)
            except (TypeError, ValueError, RecursionError) as exc:
                raise Error('INVALID_ARGUMENT', 'Orchestration plan must be finite JSON data') from exc
            committed_revision = revision + 1
            if revision < job['revision']:
                if not self._matches_orchestration_receipt(job.get('orchestration_receipt'), committed_revision,
                                                           fingerprint):
                    # The job record is the commit point; a snapshot of a future
                    # revision alone cannot authorize replay of an interrupted write.
                    checkpoint = path.parent / 'checkpoints' / f'{committed_revision:08}.json'
                    prior = load(checkpoint) if checkpoint.is_file() else {}
                    if not self._matches_orchestration_receipt(prior.get('orchestration_receipt'), committed_revision,
                                                               fingerprint):
                        raise Error('CONFLICT', 'Job revision changed')
                return {**self._orchestration_result(job), 'replayed': True}
            if revision != job['revision']:
                raise Error('CONFLICT', 'Job revision changed')
            receipt = {'revision': committed_revision, 'hash': fingerprint}
            if lease_token is not None and not job.get('lease'):
                # Local unclaimed jobs accept tokens that readers cannot
                # reconstruct. Keep the request hash for exact replay.
                receipt['graph_hash'] = self._orchestration_hash(plan)
            job.update(orchestration=plan, orchestration_receipt=receipt, revision=committed_revision, updated_at=now())
            return self._orchestration_result(self.persist(job))

    def scan(self):
        """Load every job, isolating unreadable records instead of failing the caller."""
        jobs, issues = [], []
        for path in sorted(self.w.path('.workspace/jobs').glob('JOB-*/job.json')):
            jid = path.parent.name
            relative = path.relative_to(self.w.root).as_posix()
            try:
                jobs.append(self.get(jid))
            except Error as e:
                issues.append(dict(job_id=jid, path=relative, code=e.code, message=e.message))
            except Exception as e:
                issues.append(dict(job_id=jid, path=relative, code='INTERNAL_ERROR',
                                   message=type(e).__name__))
        return jobs, issues
    # Strict on purpose: migration and full dumps must fail loudly on corrupt data.
    def list(self): return [self.get(p.parent.name) for p in sorted(self.w.path('.workspace/jobs').glob('JOB-*/job.json'))]
    def get(self,jid):
        from .remote_store import enabled, RemoteStore
        if enabled(self.w):
            self.file(jid)
            return self.validate(RemoteStore(self.w).job(jid))
        p=self.file(jid)
        if not p.exists():raise Error('NOT_FOUND','Job not found')
        return self.validate(load(p))
    def persist(self,j):
        self.validate(j)
        from .remote_store import enabled, RemoteStore
        if enabled(self.w):RemoteStore(self.w).write_job(j,j['revision']-1)
        folder=self.file(j['job_id']).parent
        # Snapshot first; job.json is the commit point. Extra uncommitted snapshots are harmless.
        put_json(folder/'checkpoints'/f'{j["revision"]:08}.json',j)
        put_json(folder/'job.json',j)
        self.handoff(j)
        return j
    def handoff(self,j):
        view={k:j[k] for k in ('job_id','title','status','revision')}
        view['next_steps']=[x[:500] for x in j['next_steps'][:5]]
        view['open_issues']=[x[:500] for x in j['open_issues'][:5]]
        view['recover']='aiws job resume --params '+json.dumps({'jid':j['job_id']})
        text='# Task handoff\n\nDerived; use resume for current authority.\n\n'+json.dumps(view,ensure_ascii=False,indent=2)+'\n'
        atomic(self.file(j['job_id']).parent/'HANDOFF.md',text.encode())
    def _job_for_create_request(self, jid, remote):
        from .remote_store import RemoteStore

        try:
            return self.get(jid)
        except Error as exc:
            if exc.code == 'NOT_FOUND':
                return None
            # The remote store also uses this error for a row without canonical data.
            if remote and exc.code == 'REMOTE_NOT_READY' and RemoteStore(self.w).read_row('jobs', jid) is None:
                return None
            raise

    def _matches_create_payload(self, job, jid, request_key, payload):
        if job['job_id'] != jid or job['scope'] != payload['scope']:
            return False
        # Older jobs lack an owner key and can only be identified by payload.
        if job.get('create_request_key', request_key) != request_key:
            return False
        original = job
        if job['revision'] > 1:
            # Checkpoint edits can change the creation fields. Use revision 1
            # only after confirming that a committed job still owns this ID.
            initial = self.file(jid).parent / 'checkpoints' / '00000001.json'
            if initial.is_file():
                original = load(initial)
        return (original.get('job_id') == jid
                and original.get('directory_name') == job.get('directory_name')
                and all(original.get(key) == payload[key] for key in ('title', 'goal', 'scope', 'acceptance'))
                and original.get('last_agent') == payload['agent'])

    def create(self,title,goal,scope,acceptance=None,agent='codex',request_id=None):
        self.w.scope(scope)
        from .remote_store import enabled
        remote = enabled(self.w)
        if remote and (not scope['project_ids'] or not request_id):raise Error('INVALID_ARGUMENT','Project scope and stable request_id required')
        with self.w.lock('jobs-create'):
            request_file=None
            request_key = None
            missing_jid = None
            occupied_jid = None
            if request_id is not None:
                if not isinstance(request_id,str) or not request_id:raise Error('INVALID_ARGUMENT','Invalid request ID')
                payload=dict(title=title,goal=goal,scope=scope,acceptance=acceptance or [],agent=agent)
                request_key = hashlib.sha256(request_id.encode()).hexdigest()
                request_file = self.w.path(f'.workspace/create-requests/{request_key}.json')
                if request_file.exists():
                    prior=load(request_file)
                    if prior['payload']!=payload:raise Error('CONFLICT','Request ID reused')
                    previous_jid = prior['jid']
                    job = self._job_for_create_request(previous_jid, remote)
                    if job is None:
                        missing_jid = previous_jid
                    elif self._matches_create_payload(job, previous_jid, request_key, payload):
                        return {**job, 'replayed': True}
                    else:
                        occupied_jid = previous_jid
            ids = {p.name: int(p.name[4:]) for p in self.w.path('.workspace/jobs').glob('JOB-*')
                   if p.is_dir() and p.name[4:].isdigit()}
            if occupied_jid is not None:
                # The authoritative job can exist before its local mirror.
                ids[occupied_jid] = int(occupied_jid[4:])
            if missing_jid in ids and not self.file(missing_jid).exists():
                # A snapshot without job.json has not claimed the next ID.
                highest_other = max((number for name, number in ids.items() if name != missing_jid), default=0)
                if missing_jid == f'JOB-{highest_other + 1:04d}':
                    del ids[missing_jid]
            jid = f'JOB-{max(ids.values(), default=0) + 1:04d}'
            j=dict(schema_version=1,job_id=jid,title=title,goal=goal,acceptance=acceptance or [],status='new',scope=scope,revision=1,last_agent=agent,completed=[],next_steps=[],open_issues=[],decisions=[],artifacts=[],sources=[],updated_at=now())
            j['create_request_key'] = request_key
            label=''.join(c if c not in '/\\\n\r' else '_' for c in title)[:60]
            j['directory_name']=jid+'_'+directory_label(label)
            # A remote row can become visible before persist() finishes the
            # local mirror. Guard the allocation's new task through that point.
            with self.w.lock('service-job:'+jid):
                job = self.persist(j)
                if request_file is not None:
                    put_json(request_file, dict(schema_version=1, payload=payload, jid=jid))
                    return {**job, 'replayed': False}
            return job
    def unpromoted(self,j):
        """工作稿有文件但成果目录为空的分组；完成前必须移交成果或降级为过程材料。"""
        pending=[]
        for pid in j['scope']['project_ids']:
            project=self.w.project_for(pid);name=j.get('directory_name',j['job_id'])
            drafts=self.w.path(project['path']+'/工作/'+name+'/工作稿')
            if not drafts.is_dir():continue
            files=[x for x in drafts.rglob('*') if x.is_file() and x.stat().st_size>0]
            if not files:continue
            done=self.w.path(project['path']+'/成果/'+name)
            delivered=[] if not done.is_dir() else [x for x in done.rglob('*') if x.is_file() and '历史版本' not in x.relative_to(done).parts]
            if delivered:continue
            pending.append({'project_id':pid,'work':drafts.relative_to(self.w.root).as_posix(),'deliverables':done.relative_to(self.w.root).as_posix(),'files':[x.relative_to(drafts).as_posix() for x in files[:10]],'count':len(files)})
        return pending
    @staticmethod
    def verification_shape(checks,acceptance):
        """Shape rules shared by every checkpoint; files are read only on completion."""
        if not isinstance(checks,list) or len(checks)!=len(acceptance):
            raise Error('ACCEPTANCE_REQUIRED','One evidence record per acceptance criterion required')
        for criterion,check in zip(acceptance,checks):
            if not isinstance(check,dict) or check.get('criterion')!=criterion:
                raise Error('ACCEPTANCE_REQUIRED','Evidence must name its acceptance criterion')
            path,hashed=check.get('path'),check.get('hash')
            if bool(path)!=bool(hashed):
                raise Error('ACCEPTANCE_REQUIRED','Evidence path and hash must be given together')
            if path is not None and (not isinstance(path,str) or not isinstance(hashed,str)):
                raise Error('ACCEPTANCE_REQUIRED','Invalid evidence reference')
        return checks
    def checkpoint(self,jid,revision,patch,reopen=False,lease_token=None,completed_mode='replace',
                   *,_include_receipt=False):
        allowed={'title','goal','acceptance','status','last_agent','verification','context',
                 'completed_mode','blocked',*PROGRESS_LISTS}
        if not isinstance(patch,dict) or not set(patch)<=allowed:
            managed=set(patch)&{'artifacts','sources'} if isinstance(patch,dict) else set()
            if managed:
                raise Error('INVALID_ARGUMENT',f'{", ".join(sorted(managed))} is managed by save_artifact/publish_file; remove it from the checkpoint patch')
            raise Error('INVALID_ARGUMENT','Unknown or immutable job fields')
        patch = dict(patch)
        # The MCP wrapper forwards the patch without a separate mode parameter.
        completed_mode = patch.pop('completed_mode', completed_mode)
        if completed_mode not in ('replace', 'append'):
            raise Error('INVALID_ARGUMENT', 'completed_mode must be replace or append')
        if 'blocked' in patch and type(patch['blocked']) is not bool:
            raise Error('INVALID_ARGUMENT', 'blocked must be a boolean')
        with self.w.lock('job:'+jid):
            j=self.get(jid)
            from .workflow import check_lease
            from .remote_store import enabled
            check_lease(j,lease_token,require=enabled(self.w))
            if j['revision']!=revision:raise Error('CONFLICT','Job revision changed')
            blocked = patch.pop('blocked', j['status'] == 'blocked')
            for field in PROGRESS_LISTS:
                if field in patch and (not isinstance(patch[field], list)
                                       or any(not isinstance(item, str) for item in patch[field])):
                    raise Error('INVALID_DATA', f'Invalid {field}')
            if 'completed' in patch and completed_mode == 'append':
                patch['completed'] = list(dict.fromkeys(j['completed'] + patch['completed']))

            new=patch.get('status',j['status'])
            status_source = 'explicit' if 'status' in patch else 'unchanged'
            if new == 'auto':
                status_source = 'auto'
                if patch.get('open_issues', j['open_issues']) or blocked:
                    new = 'blocked'
                elif patch.get('completed', j['completed']) and not patch.get('next_steps', j['next_steps']):
                    new = 'review'
                else:
                    new = 'in_progress'
                patch['status'] = new
            acceptance=patch.get('acceptance',j['acceptance'])
            if 'verification' in patch:
                self.verification_shape(patch['verification'],acceptance)
            if new not in TRANSITIONS[j['status']] and not (reopen and j['status']=='completed' and new=='in_progress'):raise Error('INVALID_STATE','Invalid transition; completed jobs require explicit reopen')
            if new=='completed' and j['status']!='completed':
                if not acceptance or patch.get('open_issues',j['open_issues']):raise Error('ACCEPTANCE_REQUIRED','Acceptance criteria and resolved blockers required')
                pending=self.unpromoted(j)
                if pending:
                    p=pending[0]
                    raise Error('DELIVERABLE_REQUIRED',f"工作稿仍有{p['count']}份文件而成果目录为空：{p['work']}；定稿用 publish_file 发布到 {p['deliverables']}，不交付的移入过程材料")
                checks=patch.get('verification',j.get('verification',[]))
                self.verification_shape(checks,acceptance)
                for check in checks:
                    if not check.get('path'):continue
                    self.w.allowed(check['path'],j['scope'],drafts=True)
                    if digest(self.w.path(check['path']))!=check['hash']:raise Error('CONFLICT','Verification evidence changed')
                delivered={a['hash'] for a in j['artifacts'] if a['purpose']=='deliverable' and a['status']=='approved'}
                if delivered and not any(c.get('hash') in delivered for c in checks):
                    raise Error('ACCEPTANCE_REQUIRED','Evidence must reference a published deliverable')
            if _include_receipt:
                list_changes = {
                    field: dict(before=len(j[field]), after=len(patch[field]), added=None, removed=None)
                    for field in PROGRESS_LISTS if field in patch
                }
                receipt = {'list_changes': list_changes, 'status_source': status_source}
                if 'completed' in list_changes:
                    before = Counter(j['completed'])
                    after = Counter(patch['completed'])
                    list_changes['completed'].update(added=(after - before).total(),
                                                     removed=(before - after).total())
                    receipt['completed_mode'] = completed_mode
            j.update(patch)
            if new in ('completed','cancelled'):j['lease']={}
            j['revision']+=1;j['updated_at']=now()
            saved = self.persist(j)
            return {**saved, **receipt} if _include_receipt else saved

    def record_feedback(self, jid, feedback, lease_token=None):
        """Keep a user instruction on this task without promoting it to project memory."""
        if not isinstance(feedback, str) or not feedback.strip() or len(feedback) > 2000:
            raise Error('INVALID_ARGUMENT', 'Task feedback must be 1..2000 characters')
        with self.w.lock('job:'+jid):
            j=self.get(jid)
            from .workflow import check_lease
            from .remote_store import enabled
            check_lease(j, lease_token, require=enabled(self.w))
            text=feedback.strip()
            if text in j['decisions']:
                return dict(job_id=jid, feedback=text, scope='task', revision=j['revision'], replayed=True)
            j['decisions'].append(text)
            j['revision']+=1;j['updated_at']=now();self.persist(j)
            return dict(job_id=jid, feedback=text, scope='task', revision=j['revision'])
    def resume(self,jid,detail="brief"):
        return self.resume_record(self.get(jid), detail)

    def resume_record(self,j,detail="brief"):
        if detail not in ("brief","full"):raise Error("INVALID_ARGUMENT","detail must be brief or full")
        if detail=="brief":return self.brief_record(j)
        result = dict(j, artifact_integrity=list(self.artifact_integrity(j)))
        result.pop('orchestration_receipt', None)
        return result

    def artifact_integrity(self, j):
        """Verify artifact rows for the integrity section and full resume."""
        for a in j['artifacts']:
            p=self.w.path(a['path'])
            try:
                matches=p.is_file() and digest(p)==a['hash']
            except FileNotFoundError:
                matches=False
            yield {**a,'integrity':'ok' if matches else 'changed_or_missing'}

    def brief(self,jid):
        return self.brief_record(self.get(jid))

    def brief_record(self,j):
        jid=j['job_id']
        fields=['job_id','title','goal','status','revision','scope','updated_at','last_agent','acceptance','next_steps','open_issues','decisions']
        result={k:j[k] for k in fields}
        omitted={}
        result['completed'] = j['completed']
        for key, value in result.items():
            if isinstance(value, str) and len(value) > 800:
                result[key] = value[:800]
                omitted[key] = dict(shown=800, total=len(value), reason='text truncated')
            elif isinstance(value, list):
                latest = key == 'completed'
                items, limit = (value[-3:], 300) if latest else (value[:8], 500)
                result[key] = [item[:limit] for item in items]
                if len(items) < len(value):
                    reason = f'latest {len(items)} of {len(value)}' if latest else 'list truncated'
                elif any(len(item) > limit for item in items):
                    reason = 'item text truncated'
                else:
                    continue
                omitted[key] = dict(shown=len(items), total=len(value), reason=reason)
        status = j['status']
        if (status == 'new' and j['revision'] > 1) or (
            status in ('new', 'in_progress') and j['completed'] and not j['next_steps']
        ):
            result['status_hint'] = f"任务状态仍为 {status}，请在下次 checkpoint 显式设置状态或传 status='auto'。"
        result['lease']={k:v for k,v in j.get('lease',{}).items() if k!='token'}
        result['artifact_count']=len(j['artifacts'])
        result['integrity']='not_checked; use detail=full for full verification'
        result['omitted']=omitted
        result['expand']={'operation':'resume_job','jid':jid,'detail':'full'}
        result['directories']=[{'project_id':p['project_id'],'work':p['path']+'/工作/'+j.get('directory_name',jid),'deliverables':p['path']+'/成果/'+j.get('directory_name',jid)} for p in [self.w.project_for(pid) for pid in j['scope']['project_ids']]]
        return result

    def query(self,project_id=None,query='',status='active',limit=20,offset=0):
        from .remote_store import enabled, RemoteStore, normalize_query_status
        status=normalize_query_status(status)
        if enabled(self.w):return RemoteStore(self.w).query(project_id,query,status,limit,offset)
        if type(limit) is not int or not 1<=limit<=100 or type(offset) is not int or offset<0:raise Error('INVALID_ARGUMENT','Invalid pagination')
        if project_id is not None and project_id not in {p['project_id'] for p in self.w.projects()}:raise Error('INVALID_SCOPE','Unknown project')
        rows=[]; jobs, issues = self.scan()
        for j in jobs:
            if project_id and project_id not in j['scope']['project_ids']:continue
            if status=='active' and j['status'] in ('completed','cancelled'):continue
            if status and status!='active' and j['status']!=status:continue
            if query and query.casefold() not in (j['job_id']+' '+j['title']+' '+j['goal']).casefold():continue
            rows.append({k:j[k] for k in ['job_id','title','status','revision','updated_at']})
        page=rows[offset:offset+limit]
        for row in page:row['title']=row['title'][:160]
        return {'items':page,'has_more':offset+limit<len(rows),'next_offset':offset+limit if offset+limit<len(rows) else None,
                'skipped':[{'job_id':i['job_id'],'code':i['code']} for i in issues]}

class Artifacts:
    def __init__(self,w):self.w=w;self.jobs=Jobs(w)
    def save(self,jid,relative,content,expected_hash=None,confirm=False,purpose='draft',lease_token=None,allow_closed=False,receive=False,source_ref=None):
        j=self.jobs.get(jid)
        from .workflow import check_lease
        from .remote_store import enabled
        # 已关闭任务无人持有、也不会被并发编辑：仅允许有确认留痕的"事后补发布"（存量迁移）跳过租约。
        closed=allow_closed and j['status'] in ('completed','cancelled')
        check_lease(j,lease_token,require=enabled(self.w) and not closed)
        kind,pid,status=self.w.allowed(relative,j['scope'],drafts=True)
        parts=Path(relative).parts
        if kind=='project':
            project=self.w.project_for(pid)
            sub=Path(relative).relative_to(project['path']).parts
            if not sub or sub[0] not in ('资料','工作','成果'):raise Error('INVALID_SCOPE','Project metadata is tool-managed')
            if sub[0]=='工作' and (len(sub)<3 or sub[1] not in (jid,j.get('directory_name',jid))):raise Error('INVALID_SCOPE','Draft must belong to this job')
        formal=kind!='project' or '工作' not in parts
        if receive and (kind!='project' or sub[0]!='资料' or purpose!='source'):
            raise Error('INVALID_SCOPE','Attachments belong in the selected project sources')
        if formal and not receive and not confirm:raise Error('CONFIRMATION_REQUIRED','Explicit confirmation required to publish formal knowledge')
        if not isinstance(content,bytes):raise Error('INVALID_ARGUMENT','Artifact content must be bytes')
        with self.w.lock(self.w.path_lock_key(relative)):
            target=self.w.path(relative)
            relative=target.relative_to(self.w.root).as_posix()
            actual=digest(target) if target.exists() else None
            incoming=hashlib.sha256(content).hexdigest()
            if receive and actual==incoming:
                original={'path':relative,'hash':incoming,'purpose':'source','status':'original'}
                with self.w.lock('job:'+jid):
                    latest=self.jobs.get(jid)
                    if original not in latest['artifacts']:
                        latest['artifacts']=[a for a in latest['artifacts'] if Path(a['path'])!=Path(relative)]+[original]
                        latest['revision']+=1;latest['updated_at']=now();self.jobs.persist(latest)
                return {**original,'replayed':True,'job_revision':latest['revision']}
            if receive and actual is not None and not confirm:
                raise Error('CONFIRMATION_REQUIRED','Confirm replacement of the previous source version')
            if actual!=expected_hash:
                conflict=self.w.path(f'.workspace/history/conflicts/{jid}/{hashlib.sha256(content).hexdigest()}')
                atomic(conflict,content)
                raise Error('CONFLICT','File changed; incoming revision preserved in history/conflicts')
            artifact={'path':relative,'hash':incoming,'purpose':purpose,
                      'status':'original' if receive else 'approved' if formal else 'draft'}
            # Keep enough intent in the durable journal to repair a crash after
            # the bytes are committed but before job.json can be advanced.
            event={'schema_version':1,'job_id':jid,'path':relative,'old_hash':actual,'new_hash':artifact['hash'],
                   'confirmed':confirm and not receive,'actor':'local-user' if confirm else j['last_agent'],
                   'time':now(),'artifact':artifact}
            if receive and source_ref is not None:event['source_ref']=source_ref
            event_id=hashlib.sha256((relative+now()).encode()).hexdigest()
            if target.exists():
                atomic(self.w.path(f'.workspace/history/files/{actual}'),read_shared_bytes(target))
                if kind=='project' and sub[0]=='成果':
                    archive=target.parent/'历史版本'/(target.stem+'_'+actual[:12]+target.suffix)
                    atomic(archive,read_shared_bytes(target))
            put_json(self.w.path(f'.workspace/history/events/{event_id}.json'),{**event,'phase':'prepared'})
            recovery_key=hashlib.sha256(relative.encode()).hexdigest()
            recovery_record=self.w.path(f'.workspace/recovery/{jid}/{recovery_key}.json')
            put_json(recovery_record,{**event,'phase':'prepared'})
            atomic(target,content)
            put_json(self.w.path(f'.workspace/history/events/{event_id}.json'),{**event,'phase':'committed'})
            artifact={**artifact,'hash':digest(target)}
            with self.w.lock('job:'+jid):
                latest=self.jobs.get(jid)
                latest['artifacts']=[a for a in latest['artifacts']
                                     if Path(a['path'])!=Path(relative)]+[artifact]
                latest['revision']+=1;latest['updated_at']=now();self.jobs.persist(latest)
            recovery_record.unlink(missing_ok=True)
            result={**artifact,'job_revision':latest['revision']}
            return {**result,'replayed':False} if receive else result

    def _classify_recovery(self, job, event):
        """Classify an intent without changing bytes or job state."""
        artifact=event.get('artifact')
        if not isinstance(artifact,dict) or set(artifact)!={'path','hash','purpose','status'} or artifact['path']!=event.get('path'):
            return None, 'invalid_journal'
        try:
            self.w.allowed(artifact['path'],job['scope'],drafts=True)
            target=self.w.path(artifact['path'])
            actual=digest(target) if target.is_file() else None
        except Error:
            return artifact, 'outside_scope'
        current=next((a for a in job['artifacts'] if a['path']==artifact['path']),None)
        if current == artifact:
            return artifact, 'completed'
        if actual == artifact['hash']:
            # The disk has the intended version.  A missing record or the
            # recorded old version are the only safe metadata repairs.
            if current is None or current.get('hash') == event.get('old_hash'):
                return artifact, 'recoverable'
            return artifact, 'metadata_conflict'
        if actual == event.get('old_hash') and (current is None or current.get('hash') == actual):
            return artifact, 'not_written'
        return artifact, 'changed_or_missing'

    def recovery_status(self, jid, job=None):
        """Read only this job's recovery journal for normal resume."""
        self.jobs.file(jid)
        folder=self.w.path(f'.workspace/recovery/{jid}')
        records=[] if not folder.is_dir() else [load(path) for path in sorted(folder.glob('*.json'))]
        job=job or self.jobs.get(jid)
        recoverable=[];pending=[]
        for event in records:
            if event.get('job_id')!=jid:
                continue
            artifact,state=self._classify_recovery(job,event)
            if state in ('completed','not_written'):continue
            item={'path':artifact.get('path') if artifact else event.get('path'),'state':state}
            (recoverable if state=='recoverable' else pending).append(item)
        return {'recoverable':recoverable,'pending':pending}

    def recover(self, jid, lease_token=None):
        """Backfill artifact metadata for a committed, intact local file.

        Recovery never writes business bytes.  It only accepts journal entries
        emitted by :meth:`save`, validates the current task scope, and leaves
        a manually changed file as an actionable pending item.
        """
        from .remote_store import enabled
        from .workflow import check_lease
        self.jobs.file(jid)
        with self.w.lock('job:'+jid):
            job=self.jobs.get(jid)
            check_lease(job,lease_token,require=enabled(self.w))
            recovered=[];pending=[];recovered_intents=[]
            recovery_folder=self.w.path(f'.workspace/recovery/{jid}')
            # New saves have a job-local journal so resume is bounded.  The
            # historical fallback is only used by an explicit repair command.
            event_paths=(sorted(recovery_folder.glob('*.json')) if recovery_folder.is_dir()
                         else sorted(self.w.path('.workspace/history/events').glob('*.json')))
            for event_path in event_paths:
                event=load(event_path)
                if event.get('job_id')!=jid:
                    continue
                artifact,state=self._classify_recovery(job,event)
                if state in ('completed','not_written'):
                    continue
                if state!='recoverable':
                    pending.append({'path':artifact.get('path') if artifact else event.get('path'),'state':state})
                    continue
                job['artifacts']=[a for a in job['artifacts'] if a['path']!=artifact['path']]+[artifact]
                recovered.append(artifact)
                if recovery_folder.is_dir() and event_path.is_relative_to(recovery_folder):
                    recovered_intents.append(event_path)
            if recovered:
                job['revision']+=1;job['updated_at']=now()
                self.jobs.persist(job)
                for event_path in recovered_intents:event_path.unlink(missing_ok=True)
            return {'job_id':jid,'recovered':recovered,'pending':pending,
                    'revision':job['revision']}
