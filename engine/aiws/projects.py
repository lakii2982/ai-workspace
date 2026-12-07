"""Project metadata updates through the same coordinator."""
import unicodedata

from .core import Error, digest, normalize_project_name, put_json
from .remote_store import enabled,RemoteStore

class Projects:
    def __init__(self,w):self.w=w
    def get(self,project_id):
        p=self.w.project_for(project_id)
        if not p:raise Error('NOT_FOUND','Project not found')
        if enabled(self.w):
            r=RemoteStore(self.w);row=r.read_row('projects',project_id);data=r.decode('projects',row)
            return {**data,'state_hash':row['数据指纹']}
        return {**p,'state_hash':digest(self.w.path(p['path']+'/.project.json'))}
    def update(self,project_id,expected_hash,patch):
        if not isinstance(patch, dict) or not set(patch) <= {'name', 'aliases', 'status', 'status_note', 'goal', 'owner'}:
            raise Error('INVALID_ARGUMENT', 'Unknown project field')
        # Keep the CAS, name check and write in one lock for all metadata writers.
        with self.w.lock('projects'):
            self.w._projects_cache = None
            self.w._project_lookup.pop(project_id, None)
            p = self.get(project_id)
            if p.pop('state_hash') != expected_hash:
                raise Error('CONFLICT', 'Project changed')
            if 'status' in patch and patch['status'] not in ('new', 'active', 'paused', 'completed', 'archived'):
                raise Error('INVALID_ARGUMENT', 'Invalid status')
            updates = {}
            for field, value in patch.items():
                if field == 'name':
                    value = normalize_project_name(value)
                    if any(other['project_id'] != project_id
                           and unicodedata.normalize('NFC', other['name'].strip()) == value
                           for other in self.w.projects()):
                        raise Error('CONFLICT', 'Project name exists')
                elif field == 'aliases':
                    if not isinstance(value, list) or any(not isinstance(alias, str) or not alias.strip() for alias in value):
                        raise Error('INVALID_ARGUMENT', 'Invalid aliases')
                    value = list(dict.fromkeys(unicodedata.normalize('NFC', alias.strip()) for alias in value))
                elif not isinstance(value, str):
                    raise Error('INVALID_ARGUMENT', 'Invalid text')
                updates[field] = value
            p.update(updates)
            if enabled(self.w):
                RemoteStore(self.w).write('projects', project_id, p, expected_hash)
            put_json(self.w.path(p['path']+'/.project.json'), {k: v for k, v in p.items() if k != 'path'})
            self.w._projects_cache = None
            self.w._project_lookup.pop(project_id, None)
            return self.get(project_id)
