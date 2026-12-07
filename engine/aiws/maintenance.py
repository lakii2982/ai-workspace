from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
from .core import Error, Workspace, digest, load, now
from .jobs import Jobs
from .platform_runtime import file_lock, is_path_alias, replace_file
from .retrieval import Retrieval

class Maintenance:
    def __init__(self,w):self.w=w
    def doctor(self, fast=False):
        if type(fast) is not bool:
            raise Error('INVALID_ARGUMENT', 'fast must be a boolean')
        load(self.w.path('.workspace/config.json'))
        projects = self.w.projects()
        job_store = Jobs(self.w)
        jobs, issues = job_store.scan()
        with Retrieval(self.w).connect() as db: integrity=db.execute('PRAGMA integrity_check').fetchone()[0]
        if fast:
            bad = [artifact['path'] for job in jobs for artifact in job['artifacts']
                   if not self.w.path(artifact['path']).is_file()]
        else:
            bad = [artifact['path'] for job in jobs for artifact in job_store.artifact_integrity(job)
                   if artifact['integrity'] != 'ok']
        from .timeline import Timeline
        unstructured={p['project_id']:Timeline(self.w).unstructured_count(p['project_id']) for p in projects}
        unstructured={k:v for k,v in unstructured.items() if v}
        from .memories import Memories
        memory_review={}
        for p in projects:
            notes=Memories(self.w).overview(p['project_id'])
            if notes.get('warnings') or notes.get('index_drift'):
                memory_review[p['project_id']]={k:notes[k] for k in ('warnings','index_drift')
                                                if k in notes}
        result = {'healthy':integrity=='ok' and not bad and not issues,'sqlite':integrity,'projects':len(projects),
                  'jobs':len(jobs),'changed_artifacts':bad,'issues':issues,
                  'timeline_unstructured':unstructured,'memory_review':memory_review}
        if fast:
            result['mode'] = 'fast'
        return result
    def backup(self):
        # All mutating services take the shared workspace gate; backup takes exclusive gate.
        with self.w.lock('backup'):
            with file_lock(self.w.path('.workspace/gate.lock')):
                files={}
                project_git={p['path']+'/.git' for p in self.w.projects()
                             if (self.w.path(p['path'])/'.git').is_dir()}
                for p in self.w.root.rglob('*'):
                    rel=p.relative_to(self.w.root)
                    if any(x in rel.parts for x in ('.venv','__pycache__','.pytest_cache')):continue
                    relative=rel.as_posix()
                    if '.git' in rel.parts and not any(relative.startswith(g+'/') for g in project_git):continue
                    if relative.startswith(('.workspace/backups/','.workspace/index/','.workspace/locks/')) or relative=='.workspace/gate.lock':continue
                    if is_path_alias(p):raise Error('OUT_OF_ROOT','Backup refuses symbolic links and junctions')
                    if p.is_file():files[relative]=digest(p)
                name='backup-'+now().replace(':','-')+'.tar.gz'
                target=self.w.path('.workspace/backups/'+name)
                with tempfile.NamedTemporaryFile(dir=target.parent,delete=False) as tmp:temp=Path(tmp.name)
                try:
                    with tarfile.open(temp,'w:gz') as tar:
                        for rel,sha in files.items():
                            p=self.w.path(rel)
                            tar.add(p,arcname=rel,recursive=False)
                            if digest(p)!=sha:raise Error('CONFLICT','File changed during backup; retry with writers idle')
                        import io
                        data=json.dumps({'schema_version':1,'files':files}).encode()
                        entry=tarfile.TarInfo('BACKUP_MANIFEST.json');entry.size=len(data);tar.addfile(entry,io.BytesIO(data))
                    replace_file(temp,target)
                finally:temp.unlink(missing_ok=True)
                return {'path':str(target),'sha256':digest(target),'files':len(files)}
    def restore(self,archive,destination):
        target=Path(destination).expanduser().absolute()
        if target.exists():raise Error('CONFLICT','Restore requires a new destination directory')
        with self._verified_backup(archive, target.parent) as (w, hashes):
            baseline = set(self._backup_artifact_changes(w, hashes, self._archived_jobs(w)))
            remote_config=w.path('.workspace/feishu.json')
            if remote_config.exists():
                from .core import put_json
                config=load(remote_config);config.update(mode='staging',authority='local',restored_snapshot=True)
                put_json(remote_config,config)
            w.init();index=Retrieval(w).update();health=Maintenance(w).doctor()
            if health['sqlite']!='ok' or set(health['changed_artifacts'])!=baseline:raise Error('INVALID_DATA','Restore introduced integrity differences')
            health['preexisting_changed_artifacts']=sorted(baseline)
            health['restored_fidelity']=True
            w.root.rename(target)
        return {'workspace':str(target),'health':health,'index':index}

    def verify_upgrade_backup(self, archive, parent):
        """Validate recovery data and derive artifact differences from the backup hashes."""
        with self._verified_backup(archive, parent) as (w, hashes):
            archived_jobs = list(self._archived_jobs(w))
            from .remote_store import enabled
            # Active Feishu jobs can contain newer artifact references than the
            # on-disk job records. The final doctor reads the active authority.
            jobs = Jobs(self.w).scan()[0] if enabled(self.w) else archived_jobs
            return self._backup_artifact_changes(w, hashes, jobs)

    @staticmethod
    def _archived_jobs(w):
        for path in w.root.glob('.workspace/jobs/JOB-*/job.json'):
            yield load(path)

    @staticmethod
    def _backup_artifact_changes(w, hashes, jobs):
        changed = []
        for job in jobs:
            for artifact in job['artifacts']:
                relative = artifact['path']
                archived_hash = hashes.get(relative)
                if archived_hash is None:
                    # A case-insensitive filesystem can resolve an alternate spelling.
                    original = w.path(relative)
                    if original.is_file():
                        archived_hash = digest(original)
                if archived_hash != artifact['hash']:
                    changed.append(relative)
        return changed

    @staticmethod
    @contextmanager
    def _verified_backup(archive, parent):
        with tarfile.open(archive,'r:gz') as tar:
            members=tar.getmembers()
            for m in members:
                p=Path(m.name)
                if p.anchor or '..' in p.parts or p.as_posix()!=m.name or not m.isfile():raise Error('OUT_OF_ROOT','Unsafe backup member')
            names=[m.name for m in members]
            if len(names)!=len({os.path.normcase(name) for name in names}):raise Error('INVALID_DATA','Duplicate backup member')
            manifest=json.load(tar.extractfile('BACKUP_MANIFEST.json'))
            if manifest.get('schema_version')!=1 or set(names)!=(set(manifest['files'])|{'BACKUP_MANIFEST.json'}):raise Error('INVALID_DATA','Invalid backup manifest')
            parent.mkdir(parents=True,exist_ok=True)
            staging=Path(tempfile.mkdtemp(prefix='.aiws-restore-',dir=parent))
            try:
                w=Workspace(staging)
                for m in members:
                    p=w.path(m.name);p.parent.mkdir(parents=True,exist_ok=True)
                    with tar.extractfile(m) as src,p.open('wb') as out:shutil.copyfileobj(src,out)
                for rel,sha in manifest['files'].items():
                    if digest(staging/rel)!=sha:raise Error('INVALID_DATA','Backup hash mismatch')
                yield w, manifest['files']
            finally:
                if staging.exists():shutil.rmtree(staging)
