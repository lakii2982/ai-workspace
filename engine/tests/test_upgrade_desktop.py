import gzip
import importlib.util
import io
import json
from pathlib import Path
import sys
from textwrap import dedent
from urllib.error import HTTPError
import pytest

from aiws.core import Error, Workspace
from aiws.jobs import Artifacts, Jobs

engine = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('employee_upgrade', engine / 'upgrade.py')
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


@pytest.fixture
def real_installed_runtime(monkeypatch):
    runtime_command = upgrade.runtime_command
    monkeypatch.setattr(upgrade, 'runtime_command', lambda _release, **kwargs: runtime_command(engine.parent, **kwargs))


@pytest.mark.parametrize('failure', ['backup', 'migration', 'startup', 'activated', None])
@pytest.mark.usefixtures('real_installed_runtime')
def test_activation_preserves_workspace(tmp_path, monkeypatch, failure):
    root = tmp_path / 'core'
    workspace = tmp_path / 'Workspace'
    w = Workspace(workspace)
    w.init()
    p = w.project_create('交付')
    Jobs(w).create('任务', '接续', dict(project_ids=[p['project_id']], include_company=False,
                                    include_professional=False, topic_ids=[]))
    sha = 'a' * 40
    releases, state = upgrade.directories(root, workspace)
    state.mkdir(parents=True)
    candidate = releases / sha
    candidate.mkdir()
    monkeypatch.setattr(upgrade, 'resolve_channel', lambda: (sha, 'stable'))

    def prepare(*args):
        if failure == 'migration':
            raise ValueError('simulated staging migration interrupted')
        return candidate

    monkeypatch.setattr(upgrade, 'prepare', prepare)
    real_cli = upgrade.cli
    def cli(release, workspace, *args):
        if failure == 'backup' and args == ('backup',):
            raise ValueError('simulated backup failure')
        if failure == 'startup' and release == candidate:
            raise ValueError('simulated startup failure')
        if failure == 'activated' and release == candidate and (state / 'active').is_file():
            raise ValueError('simulated failure after activation')
        return real_cli(release, workspace, *args)
    monkeypatch.setattr(upgrade, 'cli', cli)
    if failure:
        with pytest.raises(ValueError, match='simulated'):
            upgrade.upgrade(root, workspace, state)
        assert upgrade.current(root, state) == root
        assert json.loads((state / 'upgrade.json').read_text())['phase'] == 'rolled_back'
    else:
        assert upgrade.upgrade(root, workspace, state)['phase'] == 'complete'
        assert upgrade.current(root, state) == candidate
    assert real_cli(upgrade.current(root, state), workspace, 'job', 'resume',
                    '--params', '{"jid":"JOB-0001"}')['title'] == '任务'


@pytest.mark.usefixtures('real_installed_runtime')
def test_upgrade_rejects_corrupted_backup_before_activation(tmp_path, monkeypatch):
    root, workspace = tmp_path / 'core', tmp_path / 'Workspace'
    Workspace(workspace).init()
    (workspace / 'payload.txt').write_bytes(b'backup payload')
    prior, target = 'a' * 40, 'b' * 40
    releases, state = upgrade.directories(root, workspace)
    state.mkdir(parents=True)
    (releases / prior).mkdir()
    marker = state / 'active'
    marker.write_text(prior, encoding='utf-8')
    monkeypatch.setattr(upgrade, 'resolve_channel', lambda: (target, 'stable'))
    monkeypatch.setattr(upgrade, 'prepare', lambda *args: pytest.fail('corrupted backup reached candidate preparation'))

    real_cli = upgrade.cli

    def cli(release, workspace, *args):
        result = real_cli(release, workspace, *args)
        if args == ('backup',):
            path = Path(result['path'])
            archive = gzip.decompress(path.read_bytes())
            assert archive.count(b'backup payload') == 1
            # Change file contents while retaining the tar structure and manifest.
            path.write_bytes(gzip.compress(archive.replace(b'backup payload', b'tamper payload')))
        return result

    monkeypatch.setattr(upgrade, 'cli', cli)
    with pytest.raises(Error, match='Backup hash mismatch'):
        upgrade.upgrade(root, workspace, state)
    assert marker.read_text(encoding='utf-8') == prior
    assert json.loads((state / 'upgrade.json').read_text(encoding='utf-8'))['phase'] == 'rolled_back'


@pytest.mark.usefixtures('real_installed_runtime')
def test_upgrade_backfills_memory_and_reports_custom_rules(tmp_path, monkeypatch):
    root = tmp_path / 'core'
    workspace = tmp_path / 'Workspace'
    w = Workspace(workspace)
    w.init()
    p = w.project_create('交付')
    pid = p['project_id']
    project = workspace / p['path']
    # A workspace upgraded from a core that predates entry memory: projects
    # lack the layout, and the rules file is a local customization.
    (project / '记忆/MEMORY.md').unlink()
    (project / '记忆/条目').rmdir()
    (workspace / 'AGENTS.md').write_text('旧版定制规则\n', encoding='utf-8')
    sha = 'd' * 40
    releases, state = upgrade.directories(root, workspace)
    state.mkdir(parents=True)
    candidate = releases / sha
    (candidate / 'engine').mkdir(parents=True)
    (candidate / 'engine/workspace_rules.md').write_text('新版默认规则\n', encoding='utf-8')
    monkeypatch.setattr(upgrade, 'resolve_channel', lambda: (sha, 'stable'))
    monkeypatch.setattr(upgrade, 'prepare', lambda *args: candidate)
    record = upgrade.upgrade(root, workspace, state)
    assert record['phase'] == 'complete'
    assert record['memory_backfill'] == [pid]
    assert '条目记忆' in record['workspace_rules']
    assert (project / '记忆/条目').is_dir()
    assert (project / '记忆/MEMORY.md').is_file()
    # The customized rules are reported, never overwritten.
    assert (workspace / 'AGENTS.md').read_text(encoding='utf-8') == '旧版定制规则\n'


@pytest.mark.parametrize('tamper', [False, True], ids=['preserves-existing-drift', 'rolls-back-new-drift'])
def test_upgrade_apply_runs_fast_preflight_and_full_final_doctor(tmp_path, monkeypatch, capsys, tamper):
    root = tmp_path / 'core'
    workspace = (tmp_path / 'Workspace').resolve()
    w = Workspace(workspace)
    w.init()
    project = w.project_create('交付')
    job = Jobs(w).create('任务', '接续', dict(project_ids=[project['project_id']], include_company=False,
                                          include_professional=False, topic_ids=[]))
    folder = f"{project['path']}/工作/{job['directory_name']}/工作稿"
    artifacts = Artifacts(w)
    intact, modified, missing = [artifacts.save(job['job_id'], f'{folder}/{name}.txt', b'original')['path']
                                 for name in ('intact', 'modified', 'missing')]
    (workspace / modified).write_bytes(b'edited!!')
    (workspace / missing).unlink()

    prior, target = 'a' * 40, 'b' * 40
    releases, state = upgrade.directories(root, workspace)
    state.mkdir(parents=True)
    previous, candidate = releases / prior, releases / target
    previous.mkdir()
    candidate.mkdir()
    marker = state / 'active'
    marker.write_text(prior, encoding='utf-8')
    monkeypatch.setattr(upgrade, '__file__', str(root / 'engine' / 'upgrade.py'))
    monkeypatch.setattr(sys, 'argv', ['aiws', '--workspace', str(workspace), 'upgrade', '--apply'])
    monkeypatch.setenv('AIWS_WORKSPACE', str(workspace))
    monkeypatch.setenv('AIWS_LAUNCHER', str(root / 'aiws'))
    monkeypatch.setenv('AIWS_UPGRADE_SHA', target)
    monkeypatch.setenv('PYTHONPATH', str(engine))
    monkeypatch.setattr(upgrade, 'prepare', lambda *args: candidate)

    # Record doctor at the maintenance boundary so any call made inside restore
    # counts too. The runtime still parses real CLI arguments and hashes real files.
    trace = tmp_path / 'doctor.jsonl'
    tracer = tmp_path / 'trace_cli.py'
    tracer.write_text(dedent('''\
        import json
        from pathlib import Path
        import sys

        from aiws.cli import main
        from aiws.maintenance import Maintenance

        release, marker, trace, artifact = sys.argv[1:5]
        del sys.argv[1:5]
        doctor = Maintenance.doctor

        def traced_doctor(self, fast=False):
            active = Path(marker).read_text(encoding='utf-8')
            if artifact and active == release and not fast:
                # Equal size and different bytes require a content check.
                Path(artifact).write_bytes(b'tampered')
            result = doctor(self, fast=fast)
            with Path(trace).open('a', encoding='utf-8') as stream:
                print(json.dumps([release, str(self.w.root), active, fast, sorted(result['changed_artifacts'])]),
                      file=stream)
            return result

        Maintenance.doctor = traced_doctor
        main()
        '''), encoding='utf-8')

    def runtime_command(release, **launcher_options):
        assert not launcher_options, 'upgrade --apply was forwarded to the workspace CLI'
        return [sys.executable, tracer, release.name, marker, trace, str(workspace / intact) if tamper else '']

    monkeypatch.setattr(upgrade, 'runtime_command', runtime_command)

    if tamper:
        with pytest.raises(ValueError, match='file fingerprints'):
            upgrade.main()
    else:
        assert upgrade.main() == 0
        assert json.loads(capsys.readouterr().out)['result']['phase'] == 'complete'

    calls = [json.loads(line) for line in trace.read_text(encoding='utf-8').splitlines()]
    final_changes = sorted([missing, modified, intact] if tamper else [missing, modified])
    assert calls == [
        [root.name, str(workspace), prior, True, [missing]],
        [target, str(workspace), target, False, final_changes],
    ]
    record = json.loads((state / 'upgrade.json').read_text(encoding='utf-8'))
    assert record['phase'] == ('rolled_back' if tamper else 'complete')
    assert Path(record['backup']['path']).is_file()
    assert upgrade.current(root, state) == (previous if tamper else candidate)
    assert (workspace / modified).read_bytes() == b'edited!!'
    assert not (workspace / missing).exists()
    assert Jobs(w).get(job['job_id'])['title'] == '任务'


def test_windows_prepare_uses_final_path_and_reuses_ready_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(upgrade, 'WINDOWS', True)
    releases = tmp_path / '.aiws-releases'
    releases.mkdir()
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    sha = 'c' * 40
    source = scratch / 'source'
    (source / 'engine').mkdir(parents=True)
    (source / 'engine/upgrade-schema.txt').write_text(upgrade.SCHEMA, encoding='utf-8')
    (source / 'install.ps1').touch()
    target = releases / sha
    seen = []
    monkeypatch.setattr(upgrade, 'get_archive', lambda *_args: 'checksum')

    def run(command):
        assert (target / 'install.ps1').is_file()
        assert (target / '.building').is_file()
        assert not (target / '.ready').exists()
        seen.append(command)

    monkeypatch.setattr(upgrade, 'run', run)
    assert upgrade.prepare(tmp_path, sha, scratch) == target
    assert upgrade.prepare(tmp_path, sha, scratch) == target
    assert seen == [['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                     '-File', target / 'install.ps1', '-Workspace', scratch / 'build-test', '-Agent', 'cli']]
    assert (target / '.archive-sha256').read_text(encoding='utf-8').strip() == 'checksum'
    assert not (target / '.building').exists()


def test_stable_channel_falls_back_to_main_before_first_release(monkeypatch):
    seen = []

    def respond(url, timeout=None):
        seen.append(url.full_url)
        if url.full_url.endswith('/commits/stable'):
            raise HTTPError(url.full_url, 404, 'Not Found', None, None)
        return io.BytesIO(json.dumps({'sha': 'b' * 40}).encode())

    monkeypatch.delenv('AIWS_CHANNEL', raising=False)
    monkeypatch.setattr(upgrade, 'urlopen', respond)
    assert upgrade.resolve_channel() == ('b' * 40, 'main')
    assert seen == [
        'https://api.github.com/repos/lakii2982/ai-workspace/commits/stable',
        'https://api.github.com/repos/lakii2982/ai-workspace/commits/main',
    ]


def test_stable_channel_falls_back_when_commits_api_answers_422(monkeypatch):
    # GitHub's commits API returns 422 (not 404) for a branch that does not
    # exist; the branches API confirms the ref is missing before falling back.
    seen = []

    def respond(url, timeout=None):
        seen.append(url.full_url)
        if url.full_url.endswith('/commits/stable'):
            raise HTTPError(url.full_url, 422, 'Unprocessable Entity', None, None)
        if url.full_url.endswith('/branches/stable'):
            raise HTTPError(url.full_url, 404, 'Not Found', None, None)
        return io.BytesIO(json.dumps({'sha': 'b' * 40}).encode())

    monkeypatch.delenv('AIWS_CHANNEL', raising=False)
    monkeypatch.setattr(upgrade, 'urlopen', respond)
    assert upgrade.resolve_channel() == ('b' * 40, 'main')
    assert seen == [
        'https://api.github.com/repos/lakii2982/ai-workspace/commits/stable',
        'https://api.github.com/repos/lakii2982/ai-workspace/branches/stable',
        'https://api.github.com/repos/lakii2982/ai-workspace/commits/main',
    ]


def test_stable_422_with_existing_branch_does_not_fall_back(monkeypatch):
    seen = []

    def respond(url, timeout=None):
        seen.append(url.full_url)
        if url.full_url.endswith('/commits/stable'):
            raise HTTPError(url.full_url, 422, 'Unprocessable Entity', None, None)
        return io.BytesIO(json.dumps({'name': 'stable'}).encode())

    monkeypatch.delenv('AIWS_CHANNEL', raising=False)
    monkeypatch.setattr(upgrade, 'urlopen', respond)
    with pytest.raises(HTTPError) as failure:
        upgrade.resolve_channel()
    assert failure.value.code == 422
    assert seen == [
        'https://api.github.com/repos/lakii2982/ai-workspace/commits/stable',
        'https://api.github.com/repos/lakii2982/ai-workspace/branches/stable',
    ]


@pytest.mark.parametrize('code', [403, 429, 500])
def test_stable_api_failures_never_fall_back_silently(monkeypatch, code):
    seen = []

    def respond(url, timeout=None):
        seen.append(url.full_url)
        raise HTTPError(url.full_url, code, 'Error', None, None)

    monkeypatch.delenv('AIWS_CHANNEL', raising=False)
    monkeypatch.setattr(upgrade, 'urlopen', respond)
    with pytest.raises(HTTPError) as failure:
        upgrade.resolve_channel()
    assert failure.value.code == code
    assert seen == ['https://api.github.com/repos/lakii2982/ai-workspace/commits/stable']


def test_preview_channel_reads_main(monkeypatch):
    seen = []

    def respond(url, timeout=None):
        seen.append(url.full_url)
        return io.BytesIO(json.dumps({'sha': 'c' * 40}).encode())

    monkeypatch.setenv('AIWS_CHANNEL', 'preview')
    monkeypatch.setattr(upgrade, 'urlopen', respond)
    assert upgrade.resolve_channel() == ('c' * 40, 'main')
    assert seen == ['https://api.github.com/repos/lakii2982/ai-workspace/commits/main']


def test_unknown_channel_is_rejected(monkeypatch):
    monkeypatch.setattr(upgrade, 'urlopen', lambda *args, **kwargs: pytest.fail('should not fetch'))
    with pytest.raises(ValueError, match='channel'):
        upgrade.resolve_channel('nightly')
