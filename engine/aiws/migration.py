"""Verified cutover with explicit manifests; no business file moves."""
import platform
from .core import Error, put_json, now
from .remote_store import RemoteStore, enabled
from .jobs import Jobs

class Migration:
    def __init__(self,w):self.w=w
    def run(self,assignments=None,activate=False,adopt_staging=None):
        if enabled(self.w):raise Error('INVALID_STATE','Already active')
        assignments=assignments or {};adopt_staging=adopt_staging or {}
        projects=self.w.projects();known={p['project_id'] for p in projects}
        jobs=Jobs(self.w).list()
        unresolved=[]
        for j in jobs:
            if not j['scope']['project_ids']:
                pid=assignments.get(j['job_id'])
                if pid not in known:unresolved.append(j['job_id'])
                else:j['scope']['project_ids']=[pid]
        if unresolved:raise Error('UNASSIGNED_JOBS','Explicit project assignments required: '+','.join(unresolved))
        if not list(self.w.path('.workspace/backups').glob('backup-*.tar.gz')):raise Error('BACKUP_REQUIRED','Create backup before migration')
        remote=RemoteStore(self.w)
        results=[];status_notes=[]
        for p in projects:
            # A user-authored note is durable project state, not migration output.
            # Only fill a missing/blank note; never overwrite it (rollback cannot
            # restore the original after the cutover).
            note=p.get('status_note')
            preserved=isinstance(note,str) and bool(note.strip())
            data={**p,'status_note':note if preserved else '由aiws统一维护；文件保留原目录'}
            results.append(remote.write('projects',p['project_id'],data,bootstrap=True))
            status_notes.append({'project_id':p['project_id'],'status_note_preserved':preserved})
        for j in jobs:
            # Migration alone may adopt an explicitly named staging record, never an arbitrary record.
            row=remote.read_row('jobs',j['job_id'],retries=3)
            adopt=adopt_staging.get(j['job_id'])
            if row and not row.get('执行数据') and adopt!=row.get('操作ID'):
                raise Error('CONFLICT','Unmanaged remote row')
            remote.write_job_migration(j)
            actual=remote.job(j['job_id'])
            if actual!=j:raise Error('INVALID_DATA','Migration roundtrip mismatch '+j['job_id'])
            results.append({'job_id':j['job_id'],'revision':j['revision'],'verified':True})
        manifest=dict(schema_version=1,time=now(),projects=len(projects),jobs=len(jobs),assignments=assignments,status_notes=status_notes,verified=True)
        put_json(self.w.path('.workspace/migration/latest.json'),manifest)
        if activate:
            self.w.invalidate_projects_cache()
            for j in jobs:put_json(Jobs(self.w).file(j['job_id']),j)
            config=remote.config;config.update(mode='active',authority='feishu',coordinator=platform.node()+':'+str(self.w.root))
            put_json(self.w.path('.workspace/feishu.json'),config)
        return {**manifest,'activated':activate}
    def rollback(self):
        if not enabled(self.w):raise Error('INVALID_STATE','Not active')
        remote=RemoteStore(self.w)
        if list(self.w.path('.workspace/remote-pending').glob('*.json')):raise Error('REMOTE_UNCERTAIN','Resolve pending writes first')
        # Capture remote authority before switching to local; never resurrect stale cache.
        self.w.invalidate_projects_cache()
        for project in remote.projects():
            put_json(self.w.path(project['path']+'/.project.json'),{k:v for k,v in project.items() if k!='path'})
        for path in self.w.path('.workspace/jobs').glob('JOB-*/job.json'):
            j=remote.job(path.parent.name);put_json(path,j)
        config=remote.config;config.update(mode='staging',authority='local')
        put_json(self.w.path('.workspace/feishu.json'),config)
        return {'authority':'local','remote_records_preserved':True}
