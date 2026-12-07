import json
import subprocess
import sys
import tarfile

from aiws import jobs as jobs_module
from aiws.core import Workspace, Error, put_json
from aiws.service import Service
from aiws.jobs import Jobs
from aiws.maintenance import Maintenance
from aiws.retrieval import Retrieval
import pytest

def test_backup_restore_new_path(tmp_path):
    root=tmp_path/'original';w=Workspace(root);w.init();p=w.project_create('采购')
    s={'include_company':False,'include_professional':False,'project_ids':[p['project_id']],'topic_ids':[]}
    (root/p['path']/'资料/a.txt').write_text('采购周期30天')
    j=Jobs(w).create('采购方案','形成改进建议',s)
    artifact=p['path']+'/工作/'+j['job_id']+'/draft.txt'
    Service(root).call('save_artifact',{'jid':j['job_id'],'relative':artifact,'content':'原件事实：采购周期30天。建议：核实订单波动。'})
    b=Maintenance(w).backup();target=tmp_path/'restored'
    result=Maintenance(w).restore(b['path'],target)
    assert result['health']['healthy']
    restored=Workspace(target)
    assert Jobs(restored).resume(j['job_id'],detail='full')['artifact_integrity'][0]['integrity']=='ok'
    assert Retrieval(restored).search('采购周期',s)['matches']
    with pytest.raises(Error):Maintenance(w).restore(b['path'],target)

def test_internal_symlink_isolation(tmp_path):
    w=Workspace(tmp_path);w.init();a=w.project_create('A');b=w.project_create('B')
    (tmp_path/b['path']/'资料/b.txt').write_text('秘密')
    (tmp_path/a['path']/'资料/link.txt').symlink_to(tmp_path/b['path']/'资料/b.txt')
    s={'include_company':False,'include_professional':False,'project_ids':[a['project_id']],'topic_ids':[]}
    result=Retrieval(w).search('秘密',s)
    assert not result['matches'] and result['index']['failures'][0]['code']=='OUT_OF_ROOT'


def test_restore_preserves_and_reports_preexisting_stale_reference(tmp_path):
    root=tmp_path/'original';w=Workspace(root);w.init();p=w.project_create('旧资料')
    scope=dict(include_company=False,include_professional=False,project_ids=[p['project_id']],topic_ids=[])
    j=Jobs(w).create('任务','目标',scope)
    relative=p['path']+'/工作/'+j['job_id']+'/draft.txt'
    Service(root).call('save_artifact',dict(jid=j['job_id'],relative=relative,content='recorded'))
    w.path(relative).write_text('externally changed before backup')
    backup=Maintenance(w).backup()
    result=Maintenance(w).restore(backup['path'],tmp_path/'restored')
    assert result['health']['restored_fidelity']
    assert not result['health']['healthy']
    assert result['health']['preexisting_changed_artifacts']==[relative]
    assert (tmp_path/'restored'/relative).read_text()=='externally changed before backup'


def test_restore_preserves_artifact_integrity_after_a_case_only_rename(tmp_path):
    w = Workspace(tmp_path / 'original')
    w.init()
    p = w.project_create('采购')
    scope = dict(include_company=False, include_professional=False, project_ids=[p['project_id']], topic_ids=[])
    job = Jobs(w).create('汇总报价', '持久化原稿', scope)
    relative = p['path'] + '/工作/' + job['job_id'] + '/Draft.txt'
    Service(w.root).call('save_artifact', dict(jid=job['job_id'], relative=relative, content='报价'))
    original = w.path(relative)
    renamed = original.rename(original.with_name('temporary.txt')).rename(original.with_name('draft.txt'))
    changed = [] if original.is_file() else [relative]
    assert Maintenance(w).doctor()['changed_artifacts'] == changed
    backup = Maintenance(w).backup()
    with tarfile.open(backup['path'], 'r:gz') as archive:
        assert renamed.relative_to(w.root).as_posix() in archive.getnames()
        assert relative not in archive.getnames()

    destination = tmp_path / 'restored'
    restored = Maintenance(w).restore(backup['path'], destination)
    assert restored['health']['restored_fidelity']
    assert restored['health']['healthy'] == (not changed)
    assert restored['health']['preexisting_changed_artifacts'] == changed
    assert Maintenance(Workspace(destination)).doctor()['changed_artifacts'] == changed


def test_doctor_fast_checks_artifact_files_without_reading_contents(tmp_path, monkeypatch):
    w = Workspace(tmp_path)
    w.init()
    project = w.project_create('采购')
    scope = dict(include_company=False, include_professional=False, project_ids=[project['project_id']])
    job = Jobs(w).create('汇总报价', '持久化原稿', scope)
    relative = f"{project['path']}/工作/{job['job_id']}/draft.txt"
    Service(w.root).call('save_artifact', dict(jid=job['job_id'], relative=relative, content='original'))
    path = w.path(relative)
    digest = jobs_module.digest
    digest_calls = []

    def count_digest(artifact_path):
        digest_calls.append(artifact_path)
        return digest(artifact_path)

    monkeypatch.setattr(jobs_module, 'digest', count_digest)
    doctor = Maintenance(w)
    healthy = dict(healthy=True, sqlite='ok', projects=1, jobs=1, changed_artifacts=[], issues=[],
                   timeline_unstructured={}, memory_review={})
    assert doctor.doctor(fast=True) == {**healthy, 'mode': 'fast'}
    assert digest_calls == []
    assert doctor.doctor() == healthy
    assert digest_calls == [path]

    path.write_text('modified', encoding='utf-8')
    digest_calls.clear()
    unhealthy = {**healthy, 'healthy': False, 'changed_artifacts': [relative]}
    assert doctor.doctor(fast=True) == {**healthy, 'mode': 'fast'}
    assert digest_calls == []
    assert doctor.doctor() == unhealthy
    assert digest_calls == [path]

    path.unlink()
    digest_calls.clear()
    assert doctor.doctor(fast=True) == {**unhealthy, 'mode': 'fast'}
    path.mkdir()
    assert doctor.doctor(fast=True) == {**unhealthy, 'mode': 'fast'}
    assert digest_calls == []


def test_doctor_fast_preserves_workspace_diagnostics(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    project = w.project_create('采购')
    pid = project['project_id']
    job_store = Jobs(w)
    job = job_store.create('汇总报价', '持久化原稿',
                           dict(include_company=False, include_professional=False, project_ids=[pid]))
    job_path = job_store.file(job['job_id'])
    put_json(job_path, {**job, 'revision': 0})
    memory = w.path(project['path']) / '记忆'
    (memory / 'TIMELINE.md').write_text('<!-- event:legacy -->\n', encoding='utf-8')
    (memory / '条目' / 'bad.md').write_text('Incomplete memory note', encoding='utf-8')

    doctor = Maintenance(Workspace(tmp_path))
    full = doctor.doctor()
    assert full['sqlite'] == 'ok'
    assert not full['healthy'] and full['projects'] == 1 and full['jobs'] == 0
    assert full['issues'] == [dict(job_id=job['job_id'], path=job_path.relative_to(w.root).as_posix(),
                                   code='INVALID_DATA', message='Invalid state/revision')]
    assert full['timeline_unstructured'] == {pid: 1}
    assert full['memory_review'][pid]['warnings'][0]['path'] == f"{project['path']}/记忆/条目/bad.md"
    assert doctor.doctor(fast=True) == {**full, 'mode': 'fast'}


def test_doctor_fast_cli(tmp_path):
    Workspace(tmp_path).init()
    result = subprocess.run([sys.executable, '-m', 'aiws', '--workspace', str(tmp_path), 'doctor', '--fast'],
                            check=True, capture_output=True, text=True, encoding='utf-8')
    assert json.loads(result.stdout) == {'ok': True, 'result': Maintenance(Workspace(tmp_path)).doctor(fast=True)}
