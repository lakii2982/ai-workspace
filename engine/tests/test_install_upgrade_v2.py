"""Tests for v2 installer, desktop client tool exposure, and release upgrader."""
from __future__ import annotations

import io
import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tomllib
from urllib.error import HTTPError, URLError
import zipfile

import pytest

import desktop_install
import install_workspace
import upgrade as upgrader
from aiws.core import put_json
from aiws.service import Service

ROOT = Path(__file__).resolve().parents[2]
ENGINE_VERSION = tomllib.loads((ROOT / 'engine/pyproject.toml').read_text(encoding='utf-8'))['project']['version']
V1_BOOTSTRAP_COMMIT = '3275ee0027c61090928d0848a9c048a51ea83609'


def test_install_instructions_default_to_stable():
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    guide = (ROOT / 'engine/INSTALL.md').read_text(encoding='utf-8')
    repo = 'https://github.com/lakii2982/ai-workspace'
    clone = f'git clone --branch stable {repo}.git aiws_core'
    assert f'{repo}/archive/refs/heads/stable.zip' in readme
    assert [line for line in readme.splitlines() if line.startswith('git clone ')] == [clone, clone]
    assert clone in guide


def _make_release_tar(sha: str, *, schema: str = upgrader.SCHEMA, include_runtime=False) -> bytes:
    buf = io.BytesIO()
    prefix = f'ai-workspace-{sha}'
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        def add_bytes(rel: str, data: bytes, mode: int = 0o644):
            info = tarfile.TarInfo(f'{prefix}/{rel}')
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))

        add_bytes('engine/upgrade-schema.txt', (schema + '\n').encode('utf-8'))
        if include_runtime:
            for path in (ROOT / 'engine/aiws').glob('*.py'):
                add_bytes(path.relative_to(ROOT).as_posix(), path.read_bytes())
            add_bytes('engine/upgrade.py', (ROOT / 'engine/upgrade.py').read_bytes())
        else:
            add_bytes('engine/aiws/db.py', (ROOT / 'engine/aiws/db.py').read_bytes())
        add_bytes('install.sh', b'#!/bin/sh\nexit 0\n', 0o755)
        add_bytes('install.ps1', b'exit 0\n')
        add_bytes('engine/workspace_rules.md', (ROOT / 'engine/workspace_rules.md').read_bytes())
    return buf.getvalue()


def test_install_workspace_and_desktop_client_layering(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path / 'home'))
    (tmp_path / 'home').mkdir()

    ws = tmp_path / 'Workspace'
    install_workspace.install(ws, 'cli,codex,claude')

    rules = (ws / 'AGENTS.md').read_text(encoding='utf-8')
    assert 'AIWS 项目' in rules
    assert 'workspace_context' in rules
    code_skill = (ws / 'plugins/aiws/skills/aiws/SKILL.md').read_text(encoding='utf-8')
    assert 'workspace_context' in code_skill and 'AGENTS.md' in code_skill
    assert 'publish_deliverable' in code_skill and rules not in code_skill
    assert (ws / 'CLAUDE.md').read_text(encoding='utf-8').strip() == '@AGENTS.md'

    # Codex config & skills updated without checkout_draft/commit_draft.
    codex_toml = tomllib.loads((ws / '.codex' / 'config.toml').read_text(encoding='utf-8'))
    aiws_cfg = codex_toml['mcp_servers']['aiws']
    assert json.loads((ws / 'plugins/aiws/.codex-plugin/plugin.json').read_bytes())['version'] == ENGINE_VERSION
    assert '--with-fs' not in aiws_cfg['args']
    assert set(aiws_cfg['tools']) == set(desktop_install.ROUTINE_AGENT)

    claude_mcp = json.loads((ws / '.mcp.json').read_text(encoding='utf-8'))
    assert '--with-fs' not in claude_mcp['mcpServers']['aiws']['args']

    docx_skill = (ws / '.claude/skills/aiws-docx/SKILL.md').read_text(encoding='utf-8')
    assert 'checkout_draft' not in docx_skill and 'commit_draft' not in docx_skill
    assert 'workspace_context' in docx_skill

    launcher = ROOT / ('aiws.cmd' if os.name == 'nt' else 'aiws')

    # Desktop sandbox clients receive --with-fs; DSH receives the exact 8 zero-conflict tools.
    wb = desktop_install.configure('workbuddy', ws, launcher, activate=False, source=ROOT)
    wb_json = json.loads(Path(wb['package']).read_text(encoding='utf-8'))
    assert '--with-fs' in wb_json['mcpServers']['aiws']['args']

    cd = desktop_install.configure('claude-desktop', ws, launcher, activate=False, source=ROOT)
    with zipfile.ZipFile(cd['package']) as zf:
        manifest = json.loads(zf.read('manifest.json'))
        assert manifest['version'] == ENGINE_VERSION
        assert manifest['manifest_version'] == '0.3'
        if desktop_install.WINDOWS:
            binding = json.loads(zf.read('server/binding.json'))
            assert '--with-fs' in binding['args']
        else:
            launch_sh = zf.read('server/launch').decode('utf-8')
            assert '--with-fs' in launch_sh

    dsh = desktop_install.configure('dsh', ws, launcher, activate=False, source=ROOT)
    assert json.loads((Path(dsh['package']) / 'package.json').read_bytes())['version'] == ENGINE_VERSION
    dsh_binding = json.loads((Path(dsh['package']) / 'binding.json').read_text(encoding='utf-8'))
    assert {t['name'] for t in dsh_binding['tools']} == set(desktop_install.ROUTINE_AGENT)

    doubao = desktop_install.configure('doubao', ws, launcher, activate=False, source=ROOT)
    with zipfile.ZipFile(doubao['package']) as zf:
        assert 'aiws/SKILL.md' in zf.namelist()
        assert rules in zf.read('aiws/SKILL.md').decode('utf-8')


def test_claude_default_layout_binds_both_directories_and_preserves_user_files(tmp_path):
    ws = tmp_path / 'Workspace'
    ws.mkdir()
    launcher = tmp_path / 'aiws_core' / ('aiws.cmd' if os.name == 'nt' else 'aiws')
    other = {'command': 'user-server'}
    put_json(tmp_path / '.mcp.json', {'mcpServers': {'other': other}, 'preferences': {'prompt': False}})
    for _ in range(2):
        assert install_workspace.client_config(ws, launcher, 'claude') == [ws, tmp_path]
        for directory in (ws, tmp_path):
            config = json.loads((directory / '.mcp.json').read_bytes())
            assert config['mcpServers']['aiws'] == {
                'type': 'stdio', **desktop_install.launcher_entry(launcher, ws),
            }
            assert config['mcpServers']['aiws']['env']['AIWS_WORKSPACE'] == str(ws)
        assert config['mcpServers']['other'] == other
        assert config['preferences'] == {'prompt': False}
    assert (tmp_path / 'CLAUDE.md').read_bytes() == b'@AGENTS.md\n'
    assert 'workspace_context' in (tmp_path / 'AGENTS.md').read_text(encoding='utf-8')

    for name in ('AGENTS.md', 'CLAUDE.md'):
        (tmp_path / name).write_bytes(b'custom instructions\r\n')
    install_workspace.client_config(ws, launcher, 'claude')
    for name in ('AGENTS.md', 'CLAUDE.md'):
        assert (tmp_path / name).read_bytes() == b'custom instructions\r\n'
    conflict = {'mcpServers': {'aiws': {'env': {'AIWS_WORKSPACE': 'another workspace'}}}}
    put_json(tmp_path / '.mcp.json', conflict)
    with pytest.raises(ValueError, match='already bound'):
        install_workspace.client_config(ws, launcher, 'claude')
    assert json.loads((tmp_path / '.mcp.json').read_bytes()) == conflict


def test_claude_only_install_stays_in_custom_workspace(tmp_path, monkeypatch, capsys):
    ws = tmp_path / 'Custom Workspace'
    monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path / 'home'))
    install_workspace.install(ws, 'claude')
    report = json.loads(capsys.readouterr().out)
    client, = report['clients']
    assert client['session_directories'] == [str(ws)]
    assert 'marketplace' in client['action'] and 'aiws@aiws-workspace' in client['action']
    assert (ws / '.mcp.json').is_file()
    assert (ws / '.claude-plugin/marketplace.json').is_file()
    assert (ws / 'plugins/aiws/.claude-plugin/plugin.json').is_file()
    assert not (ws / 'plugins/aiws/.codex-plugin').exists()
    for name in ('.mcp.json', 'AGENTS.md', 'CLAUDE.md', '.claude-plugin', 'home/.claude'):
        assert not (tmp_path / name).exists()


def test_code_plugin_manifests_and_upgrade_refresh(tmp_path):
    ws = tmp_path / 'Workspace'
    launcher = ROOT / ('aiws.cmd' if os.name == 'nt' else 'aiws')
    plugin = ws / 'plugins/aiws'
    codex = plugin / '.codex-plugin/plugin.json'
    claude = plugin / '.claude-plugin/plugin.json'
    catalog = ws / '.claude-plugin/marketplace.json'
    desktop_install.configure('codex', ws, launcher)
    manifest = json.loads(claude.read_bytes())
    assert manifest['name'] == 'aiws' and manifest['version'] == ENGINE_VERSION
    assert manifest['license'] == 'MIT' and manifest['description']
    assert {p.parent.name for p in (plugin / 'skills').glob('*/SKILL.md')} == {'aiws', 'aiws-docx', 'aiws-xlsx'}
    market = json.loads(catalog.read_bytes())
    assert market['name'] == 'aiws-workspace' and market['owner']['name']
    item, = market['plugins']
    assert item['name'] == 'aiws' and item['source'] == './plugins/aiws'
    assert item['version'] == ENGINE_VERSION
    original = {p: p.read_bytes() for p in (codex, claude, catalog)}
    desktop_install.configure('codex', ws, launcher)
    assert {p: p.read_bytes() for p in original} == original

    # A pre-upgrade Codex installation has no Claude Code manifest.
    put_json(codex, {'name': 'aiws', 'version': '0.2.0'})
    claude.unlink()
    catalog.unlink()
    refreshed, = install_workspace.refresh_desktop(ws, launcher)
    assert refreshed['client'] == 'codex'
    assert {p: p.read_bytes() for p in original} == original


def test_claude_marketplace_merges_and_rejects_conflicting_sources(tmp_path):
    ws = tmp_path / 'Workspace'
    launcher = ROOT / 'aiws'
    catalog = ws / '.claude-plugin/marketplace.json'
    other = {'name': 'other', 'source': './other'}
    market = {'name': 'custom', 'owner': {'name': 'Owner'}, 'plugins': [other]}
    put_json(catalog, market)
    for _ in range(2):
        result = desktop_install.configure('claude', ws, launcher)
        assert 'aiws@custom' in result['action']
        updated = json.loads(catalog.read_bytes())
        assert updated['owner'] == market['owner']
        kept, aiws = updated['plugins']
        assert kept == other and aiws['version'] == ENGINE_VERSION
    aiws['source'] = './other-aiws'
    put_json(catalog, updated)
    with pytest.raises(ValueError, match='Another aiws plugin'):
        desktop_install.configure('claude', ws, launcher)
    assert json.loads(catalog.read_bytes()) == updated


def test_windows_launcher_entry_quotes_unicode_arguments(monkeypatch):
    from pathlib import PureWindowsPath

    monkeypatch.setattr(desktop_install, 'WINDOWS', True)
    root = PureWindowsPath(r'C:\AI WorkSpace\分支 & 资料')
    workspace = PureWindowsPath(r"C:\用户\O'Neil & 合同")
    entry = desktop_install.launcher_entry(root / 'aiws.cmd', workspace, with_fs=True)
    assert entry == {
        'command': str(root / 'engine/.venv/Scripts/python.exe'),
        'args': ['-X', 'utf8', str(root / 'engine/upgrade.py'), '--mcp', '--with-fs'],
        'env': {'AIWS_WORKSPACE': str(workspace)},
    }
    command = desktop_install.shell_command([entry['command'], '--workspace', workspace])
    assert command.endswith(r"'C:\用户\O''Neil & 合同'")
    assert command.startswith('& ')


def test_path_guard_rejects_symlink(tmp_path):
    target = tmp_path / 'real.json'
    target.write_text('{}', encoding='utf-8')
    link = tmp_path / 'link.json'
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip('Symlinks require elevated privileges on this Windows host')
    with pytest.raises(ValueError, match='regular configuration path'):
        desktop_install.path_guard(link, tmp_path)


def test_existing_desktop_registrations_update_in_place(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', staticmethod(lambda: home))
    ws = tmp_path / 'Workspace'
    launcher = ROOT / ('aiws.cmd' if os.name == 'nt' else 'aiws')
    desktop = ws / '.workspace/desktop'
    v1_entry = desktop_install.launcher_entry(launcher, ws)
    registered = {
        'mcpServers': {
            'aiws': {'type': 'stdio', **v1_entry, 'timeout': 83,
                     'env': {**v1_entry['env'], 'SHARED_SETTING': 'preserved'}},
            'other': {'command': 'user-server'},
        },
        'preferences': {'prompt': False},
    }
    workbuddy = home / '.workbuddy/mcp.json'
    package = desktop / 'workbuddy/aiws-mcp.json'
    for path in (package, workbuddy):
        put_json(path, registered)
    binding = desktop / 'dsh/binding.json'
    put_json(binding, {'tools': [{'name': 'open_work'}, {'name': 'checkout_draft'}],
                       'user_config': {'preserve': True}})
    put_json(binding.parent / 'package.json', {'custom': 'user data', 'dsh': {'bundle': {'extra': True}}})
    assert {result['client'] for result in install_workspace.refresh_desktop(ws, launcher)} == {'dsh', 'workbuddy'}
    for path in (package, workbuddy):
        current = json.loads(path.read_text(encoding='utf-8'))
        installed = current['mcpServers']['aiws']
        assert installed['args'] == [*v1_entry['args'], '--with-fs']
        assert installed['env'] == registered['mcpServers']['aiws']['env']
        assert installed['timeout'] == 83
        assert current['mcpServers']['other'] == registered['mcpServers']['other']
        assert current['preferences'] == registered['preferences']
    current = json.loads(binding.read_text(encoding='utf-8'))
    assert {tool['name'] for tool in current['tools']} == set(desktop_install.ROUTINE_AGENT)
    assert current['user_config'] == {'preserve': True}
    saved_package = json.loads((binding.parent / 'package.json').read_text(encoding='utf-8'))
    assert saved_package['custom'] == 'user data'
    assert saved_package['dsh']['bundle'] == {'extra': True, 'patch': './cordis.patch.yml'}


def test_upgrade_fast_backup_and_candidate_trial_rollback(tmp_path, monkeypatch):
    root = tmp_path / 'core'
    root.mkdir()
    (root / 'engine').mkdir()
    (root / 'engine/aiws').mkdir()
    (root / 'engine/aiws/db.py').touch()
    (root / 'engine/upgrade-schema.txt').write_text(upgrader.SCHEMA + '\n', encoding='utf-8')
    (root / 'engine/workspace_rules.md').write_text((ROOT / 'engine/workspace_rules.md').read_text(encoding='utf-8'), encoding='utf-8')

    ws = tmp_path / 'ws'
    Service(ws).call('init', {})
    pid = Service(ws).call('manage_project', {'action': 'create', 'name': '升级项目'})['project_id']
    assert pid == 'PRJ-0001'

    sha = 'a' * 40
    releases, state = upgrader.directories(root, ws)
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('AIWS_UPGRADE_SHA', sha)

    def fake_runtime_cmd(release, *, mcp=False):
        mod = 'aiws.mcp_server_entry' if mcp else 'aiws'
        return [sys.executable, '-X', 'utf8', '-m', mod]

    def fake_run(argv, env=None):
        # Skip heavy venv creation during install step inside unit test.
        if any(Path(arg).name in ('install.sh', 'install.ps1') for arg in argv):
            return ''
        res = subprocess.run(argv, env={**os.environ, **(env or {}), 'PYTHONPATH': str(ROOT / 'engine')},
                             capture_output=True, encoding='utf-8')
        if res.returncode:
            raise RuntimeError((res.stderr or res.stdout)[-1000:])
        return res.stdout

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.close()

    calls = []
    real_cli = upgrader.cli

    def tracked_cli(release, workspace, operation, *args, **kwargs):
        if release == root and operation == 'restore':
            raise RuntimeError('Backup exceeds the per-file limit')
        calls.append((release, operation))
        return real_cli(release, workspace, operation, *args, **kwargs)

    monkeypatch.setattr(upgrader, 'cli', tracked_cli)
    put_json(ws / '.workspace/next-office/cache.json', {})
    put_json(ws / '.workspace/migrations/v1-backup-old.tar.gz', {})
    tar_bytes = _make_release_tar(sha)
    monkeypatch.setattr(upgrader, 'runtime_command', fake_runtime_cmd)
    monkeypatch.setattr(upgrader, 'run', fake_run)
    monkeypatch.setattr(upgrader, 'urlopen', lambda url, timeout=90: _FakeResp(tar_bytes))

    result = upgrader.upgrade(root, ws, state)
    assert result['phase'] == 'complete'
    assert result['target'] == sha
    assert result['backup']['metadata_only'] is True
    assert Path(result['backup']['path']).is_file()
    assert calls == [(releases / sha, op) for op in ('backup', 'restore', 'init', 'doctor', 'task')]
    with tarfile.open(result['backup']['path']) as archive:
        assert '.workspace/aiws.sqlite' in archive.getnames()
        assert '.workspace/next-office/cache.json' not in archive.getnames()
        assert '.workspace/migrations/v1-backup-old.tar.gz' not in archive.getnames()
    assert upgrader.current(root, state).name == sha

    second = upgrader.upgrade(root, ws, state)
    assert second['phase'] == 'current' and second['version'] == sha

    # Rollback when new release verification fails.
    sha2 = 'b' * 40
    monkeypatch.setenv('AIWS_UPGRADE_SHA', sha2)
    monkeypatch.setattr(upgrader, 'urlopen', lambda url, timeout=90: _FakeResp(_make_release_tar(sha2)))
    monkeypatch.setattr(upgrader, 'verify', lambda release, workspace: (_ for _ in ()).throw(RuntimeError('boom')))
    with pytest.raises(RuntimeError, match='boom'):
        upgrader.upgrade(root, ws, state)
    assert upgrader.current(root, state).name == sha
    assert json.loads((state / 'upgrade.json').read_text(encoding='utf-8'))['phase'] == 'rolled_back'


def _install_test_runtime(root, dependencies):
    from pathlib import Path
    import os
    import subprocess
    import venv

    engine = root / 'engine'
    runtime = engine / '.venv'
    venv.create(runtime, with_pip=False)
    python = runtime / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    purelib = Path(subprocess.check_output(
        [python, '-X', 'utf8', '-c', "import sysconfig;print(sysconfig.get_path('purelib'))"],
        encoding='utf-8').strip())
    (purelib / 'aiws-test.pth').write_text(
        f'import sys, site; site.addsitedir({str(dependencies)!r}); sys.path.insert(0, {str(engine)!r})\n',
        encoding='utf-8')
    if os.name != 'nt':
        launcher = python.parent / 'aiws'
        launcher.write_text(
            '#!/bin/sh\nbase=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
            'exec "$base/python" -X utf8 -m aiws "$@"\n',
            encoding='utf-8')
        launcher.chmod(0o755)
    return python


@pytest.fixture
def installed_v1(tmp_path):
    original = subprocess.run(
        ['git', 'archive', V1_BOOTSTRAP_COMMIT, 'engine/upgrade.py', 'engine/upgrade-schema.txt',
         'engine/aiws', 'aiws', 'aiws.cmd'],
        cwd=ROOT, capture_output=True, check=False,
    )
    if original.returncode:
        message = 'The checkout does not contain the published v1 bootstrap commit'
        if os.environ.get('CI'):
            pytest.fail(message)
        pytest.skip(message)
    root = tmp_path / 'installed-v1'
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(original.stdout)) as package:
        package.extractall(root, filter='data')
    dependencies = sysconfig.get_path('purelib')
    python = _install_test_runtime(root, dependencies)
    workspace = tmp_path / 'Workspace'
    command = [python, '-X', 'utf8', '-m', 'aiws', '--workspace', workspace]
    subprocess.run([*command, 'init'], check=True, capture_output=True)
    created = json.loads(subprocess.check_output([*command, 'project', 'create', '--name', '旧项目'], encoding='utf-8'))
    project = created['result']
    job_params = {'title': '从旧启动器升级', 'goal': '迁移回归', 'scope': {
        'project_ids': [project['project_id']], 'include_company': False,
        'include_professional': False, 'topic_ids': [],
    }}
    created = json.loads(subprocess.check_output(
        [*command, 'job', 'create', '--params', json.dumps(job_params)], encoding='utf-8'))
    return root, workspace, python, dependencies, project, created['result']


@pytest.mark.parametrize('fault', ['none', 'failure', 'interrupted'])
def test_origin_main_v1_one_command_upgrade(installed_v1, tmp_path, monkeypatch, fault):
    root, workspace, python, dependencies, project, job = installed_v1
    config = workspace / '.workspace/config.json'
    timeline = workspace / project['path'] / '记忆/TIMELINE.md'
    original_config, original_timeline = config.read_bytes(), timeline.read_bytes()
    sha = 'c' * 40
    releases, state = upgrader.directories(root, workspace)
    candidate = releases / sha
    archive = tmp_path / 'candidate.tar.gz'
    archive.write_bytes(_make_release_tar(
        sha, schema=(ROOT / 'engine/upgrade-schema.txt').read_text().strip(), include_runtime=True))
    monkeypatch.setenv('AIWS_UPGRADE_SHA', sha)
    script = root / 'engine/upgrade.py'
    harness = tmp_path / 'start-unmodified-v1.py'
    # The real v1 module owns locking, backup, preparation, verification and
    # activation. Substitute only archive transport and dependency installation.
    harness.write_text(inspect.getsource(_install_test_runtime) + '''
import importlib.util
import os
from pathlib import Path
import sys

script, workspace, archive, dependencies, candidate, fault = sys.argv[1:]
spec = importlib.util.spec_from_file_location('original_v1_upgrade', script)
legacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)
legacy.urlopen = lambda *args, **kwargs: open(archive, 'rb')
original_run = legacy.run

def run(argv, env=None):
    for arg in argv:
        if Path(arg).name in ('install.sh', 'install.ps1'):
            _install_test_runtime(Path(arg).parent, dependencies)
            return ''
    output = original_run(argv, env)
    if str(argv[0]).startswith(candidate + os.sep) and argv[-1] == 'init':
        if fault == 'failure':
            raise RuntimeError('injected failure after legacy init migrated live data')
        if fault == 'interrupted':
            os._exit(42)
    return output

legacy.run = run
sys.argv = [script, '--workspace', workspace, 'upgrade']
sys.exit(legacy.main())
''', encoding='utf-8')
    first = subprocess.run([python, '-X', 'utf8', harness, script, workspace, archive, dependencies, candidate, fault],
                           capture_output=True, encoding='utf-8', check=False, timeout=30)
    assert (candidate / '.ready').read_text() == sha
    assert script.read_text(encoding='utf-8').startswith('# AI WorkSpace v2 bootstrap')
    assert json.loads(config.read_text(encoding='utf-8'))['schema_version'] == 2
    undo = workspace / '.workspace/migrations/v1-to-v2-undo'
    assert undo.is_dir()

    def launch(*operation):
        output = subprocess.check_output([python, '-X', 'utf8', script, '--workspace', workspace, *operation],
                                         encoding='utf-8', timeout=30)
        return json.loads(output)['result']

    if fault == 'none':
        assert first.returncode == 0, first.stderr or first.stdout
        assert json.loads(first.stdout)['result']['phase'] == 'complete'
    else:
        assert first.returncode == (42 if fault == 'interrupted' else 1), first.stderr or first.stdout
        old_health = launch('doctor')
        assert old_health['jobs'] == 1
        assert config.read_bytes() == original_config
        assert timeline.read_bytes() == original_timeline
        assert not (workspace / '.workspace/aiws.sqlite').exists()
        assert not undo.exists()
        assert upgrader.current(root, state) == root
        assert launch('upgrade')['phase'] == 'complete'
    tasks = launch('task', 'list', '--params', '{"status":"all"}')['items']
    assert [item['task_id'] for item in tasks] == [job['job_id']]
    assert upgrader.current(root, state) == candidate
    assert not undo.exists()
    assert json.loads(config.read_text(encoding='utf-8'))['schema_version'] == 2


def _v1_archive(workspace, archive):
    manifest = {}
    with tarfile.open(archive, 'w:gz') as tar:
        for path in sorted(workspace.rglob('*')):
            if path.is_file():
                relative = path.relative_to(workspace).as_posix()
                tar.add(path, arcname=relative, recursive=False)
                manifest[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        data = json.dumps({'schema_version': 1, 'files': manifest}).encode()
        info = tarfile.TarInfo('BACKUP_MANIFEST.json')
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return {'path': str(archive)}


@pytest.mark.parametrize('fault', ['trial', 'after_init', 'after_doctor', 'interrupted'])
def test_v1_activation_faults_restore_data_and_selected_runtime(tmp_path, monkeypatch, fault):
    root = tmp_path / 'installed-v1'
    workspace = tmp_path / 'Workspace'
    config = workspace / '.workspace/config.json'
    project = workspace / '项目' / '项目'
    put_json(config, {'schema_version': 1, 'name': '恢复验收'})
    put_json(project / '.project.json', {
        'schema_version': 1, 'project_id': 'PRJ-0001', 'name': '项目',
    })
    timeline = project / '记忆/TIMELINE.md'
    timeline.parent.mkdir()
    timeline.write_bytes('原始内容\n'.encode())
    original_config, original_timeline = config.read_bytes(), timeline.read_bytes()
    sha = 'a' * 40
    releases, state = upgrader.directories(root, workspace)
    state.mkdir(parents=True)
    candidate = releases / sha
    (candidate / 'engine/aiws').mkdir(parents=True)
    (candidate / 'engine/aiws/db.py').touch()
    backup = _v1_archive(workspace, tmp_path / 'v1.tar.gz')
    monkeypatch.setenv('AIWS_UPGRADE_SHA', sha)
    monkeypatch.setattr(upgrader, 'prepare', lambda *args: candidate)
    operations = []

    def fake_cli(release, path, operation, *args, hold_migration=False):
        operations.append((path, operation))
        if release == root:
            assert (path, operation) == (workspace, 'backup')
            return backup
        if path != workspace:
            assert config.read_bytes() == original_config
        if fault == 'trial' and path != workspace:
            raise RuntimeError('injected failure in trial')
        if hold_migration:
            monkeypatch.setenv('AIWS_HOLD_V1_MIGRATION', str(path))
        else:
            monkeypatch.delenv('AIWS_HOLD_V1_MIGRATION', raising=False)
        if operation == 'task':
            return Service(path).call('manage_task', {'action': 'list', 'status': 'all'})
        result = Service(path).call(operation, {'fast': True} if operation == 'doctor' else {})
        if path == workspace:
            if operation == 'init' and fault == 'after_init':
                raise RuntimeError('injected failure after init')
            if operation == 'doctor' and fault == 'after_doctor':
                raise RuntimeError('injected failure after doctor')
            if operation == 'doctor' and fault == 'interrupted':
                raise SystemExit(42)
        return result

    monkeypatch.setattr(upgrader, 'cli', fake_cli)
    if fault == 'interrupted':
        with pytest.raises(SystemExit, match='42'):
            upgrader.upgrade(root, workspace, state)
        assert upgrader.current(root, state) == candidate
        assert json.loads(config.read_text(encoding='utf-8'))['schema_version'] == 2
        launched = []
        monkeypatch.setattr(upgrader, 'runtime_command', lambda rel, mcp=False: [str(rel / 'run')])
        if upgrader.WINDOWS:
            monkeypatch.setattr(subprocess, 'call', lambda argv: launched.append(argv) or 0)
        else:
            monkeypatch.setattr(os, 'execv', lambda executable, argv: launched.append(argv))
        monkeypatch.setattr(upgrader, '__file__', str(root / 'engine/upgrade.py'))
        monkeypatch.setattr(sys, 'argv', ['aiws', '--workspace', str(workspace), '--mcp'])
        upgrader.main()
        assert launched == [[str(root / 'run')]]
        expected_phase = 'recovered'
    else:
        with pytest.raises(RuntimeError, match='injected failure'):
            upgrader.upgrade(root, workspace, state)
        expected_phase = 'rolled_back'
    assert upgrader.current(root, state) == root
    assert json.loads((state / 'upgrade.json').read_text(encoding='utf-8'))['phase'] == expected_phase
    assert config.read_bytes() == original_config
    assert timeline.read_bytes() == original_timeline
    assert not (workspace / '.workspace/aiws.sqlite').exists()
    assert not (project / '记忆/TIMELINE-archive.md').exists()
    if fault != 'trial':
        assert [action for path, action in operations if path != workspace] == ['init', 'doctor', 'task']


def test_launcher_reuses_local_runtime_and_releases_mcp_lock(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from aiws import cli, mcp_server

    root = tmp_path / 'core'
    (root / 'engine').mkdir(parents=True)
    ws = tmp_path / 'workspace'
    monkeypatch.setattr(upgrader, '__file__', str(root / 'engine/upgrade.py'))
    monkeypatch.setattr(sys, 'prefix', str(root / 'engine/.venv'))
    monkeypatch.delenv('AIWS_BOOTSTRAP_ROOT', raising=False)
    monkeypatch.setenv('AIWS_WORKSPACE', str(ws))
    monkeypatch.setenv('AIWS_LAUNCHER', '')
    locks = []
    calls = []

    @contextmanager
    def tracked(path, *, exclusive=True):
        locks.append(exclusive)
        try:
            yield
        finally:
            locks.pop()

    monkeypatch.setattr(upgrader, 'file_lock', tracked)
    monkeypatch.setattr(cli, 'main', lambda args: calls.append(('cli', args, list(locks))))
    monkeypatch.setattr(mcp_server, 'main', lambda args: calls.append(('mcp', args, list(locks))))
    monkeypatch.setattr(sys, 'argv', ['aiws', 'project', 'list'])
    upgrader.main()
    monkeypatch.setattr(sys, 'argv', ['aiws', '--workspace', str(ws), '--mcp', '--with-fs'])
    upgrader.main()
    assert calls == [('cli', ['project', 'list'], [False]), ('mcp', ['--with-fs'], [])]


def test_upgrade_migrates_v1_workspace_and_forwards_with_fs(tmp_path, monkeypatch):
    root = tmp_path / 'core'
    (root / 'engine').mkdir(parents=True)
    (root / 'engine/upgrade-schema.txt').write_text('employee-additive-v1\n', encoding='utf-8')
    (root / 'engine/workspace_rules.md').write_text((ROOT / 'engine/workspace_rules.md').read_text(encoding='utf-8'), encoding='utf-8')

    # Build a v1 workspace.
    ws = tmp_path / 'v1-ws'
    (ws / '.workspace' / 'jobs' / 'JOB-0001').mkdir(parents=True)
    (ws / '项目' / 'PRJ-0001_旧项目' / '资料').mkdir(parents=True)
    put_json(ws / '.workspace' / 'config.json', {'schema_version': 1, 'name': 'v1'})
    put_json(ws / '项目' / 'PRJ-0001_旧项目' / '.project.json', {
        'schema_version': 1, 'project_id': 'PRJ-0001', 'name': '旧项目', 'aliases': [], 'status': 'active',
    })
    put_json(ws / '.workspace' / 'jobs' / 'JOB-0001' / 'job.json', {
        'schema_version': 1, 'job_id': 'JOB-0001', 'title': '旧任务', 'goal': '升级测试',
        'status': 'in_progress', 'last_agent': 'codex', 'updated_at': '2026-01-01T00:00:00Z',
        'scope': {'include_company': False, 'include_professional': False, 'project_ids': ['PRJ-0001']},
        'revision': 1, 'acceptance': [], 'completed': [], 'next_steps': [], 'open_issues': [],
        'decisions': [], 'artifacts': [], 'sources': [],
    })

    # Verify upgrade.verify() triggers forced v1->v2 migration when run on the new release.
    monkeypatch.setattr(upgrader, 'runtime_command', lambda rel, mcp=False: [sys.executable, '-X', 'utf8', '-m', 'aiws'])
    monkeypatch.setattr(upgrader, 'run', lambda argv, env=None: subprocess.check_output(
        argv, env={**os.environ, **(env or {}), 'PYTHONPATH': str(ROOT / 'engine')}, encoding='utf-8',
    ))
    init_res, health = upgrader.verify(ROOT, ws)
    assert init_res['migrated'] is True
    assert health['healthy'] is True
    assert json.loads((ws / '.workspace' / 'config.json').read_text(encoding='utf-8'))['schema_version'] == 2

    # Verify --mcp --with-fs passes --with-fs through upgrade launcher.
    captured = []
    if os.name == 'nt':
        monkeypatch.setattr(subprocess, 'call', lambda argv: captured.append(argv) or 0)
    else:
        monkeypatch.setattr(os, 'execv', lambda path, argv: captured.append(argv))
    monkeypatch.setattr(sys, 'argv', [str(root / 'engine/upgrade.py'), '--workspace', str(ws), '--mcp', '--with-fs'])
    monkeypatch.setattr(upgrader, '__file__', str(root / 'engine/upgrade.py'))
    upgrader.main()
    assert captured and '--with-fs' in captured[0]

    shutil.rmtree(tmp_path, ignore_errors=True)


def test_refresh_desktop_regenerates_claude_desktop_bundle_with_fs(tmp_path):
    ws = tmp_path / 'ws'
    ws.mkdir()
    launcher = ROOT / ('aiws.cmd' if os.name == 'nt' else 'aiws')
    bundle = ws / '.workspace/desktop/claude-desktop/AIWS.mcpb'
    bundle.parent.mkdir(parents=True, exist_ok=True)
    # Seed a legacy v1 Claude Desktop bundle that lacked --with-fs.
    with zipfile.ZipFile(bundle, 'w') as archive:
        archive.writestr('manifest.json', json.dumps({'name': 'aiws'}))
        archive.writestr('server/launch', '#!/bin/sh\nexec aiws --mcp\n')

    refreshed = install_workspace.refresh_desktop(ws, launcher)
    claude_entry = next((item for item in refreshed if item.get('client') == 'claude-desktop'), None)
    assert claude_entry is not None
    assert claude_entry['status'] == 'awaiting_host_verification'
    assert '重新导入' in claude_entry['action']
    with zipfile.ZipFile(bundle) as archive:
        if os.name == 'nt':
            binding = json.loads(archive.read('server/binding.json').decode('utf-8'))
            assert '--with-fs' in binding['args']
        else:
            launch = archive.read('server/launch').decode('utf-8')
            assert '--with-fs' in launch


@pytest.fixture
def channel_api(monkeypatch):
    """Replay GitHub responses and fail immediately on any unexpected ref lookup."""
    monkeypatch.delenv('AIWS_UPGRADE_SHA', raising=False)
    monkeypatch.delenv('AIWS_CHANNEL', raising=False)
    responses = []

    def open_ref(request, timeout):
        assert responses, f'Unexpected request: {request.full_url}'
        path, response = responses.pop(0)
        assert request.full_url == f'https://api.github.com/repos/{upgrader.REPOSITORY}/{path}'
        if isinstance(response, int):
            raise HTTPError(request.full_url, response, 'test error', {}, None)
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(upgrader, 'urlopen', open_ref)
    yield responses
    assert not responses, f'Missing requests: {responses}'


def test_upgrade_default_and_preview_channels(channel_api):
    channel_api.extend([('commits/stable', {'sha': 'a' * 40}), ('commits/main', {'sha': 'b' * 40})])
    assert upgrader.resolve_channel() == ('a' * 40, 'stable')
    assert upgrader.resolve_channel('preview') == ('b' * 40, 'main')


@pytest.mark.parametrize('code', [404, 422])
def test_stable_falls_back_only_after_confirmed_absence(channel_api, code):
    channel_api.extend([('commits/stable', code), ('branches/stable', 404),
                        ('commits/main', {'sha': 'a' * 40})])
    assert upgrader.resolve_channel() == ('a' * 40, 'main')


@pytest.mark.parametrize('code', [404, 422])
def test_stable_commit_error_with_existing_branch_never_uses_main(channel_api, code):
    channel_api.extend([('commits/stable', code), ('branches/stable', {'name': 'stable'})])
    with pytest.raises(HTTPError) as error:
        upgrader.resolve_channel()
    assert error.value.code == code


@pytest.mark.parametrize('confirmation', [None, 404, 422])
@pytest.mark.parametrize('failure', [403, 429, 500, 503, URLError('offline'), TimeoutError('timeout')])
def test_stable_lookup_failure_never_uses_main(channel_api, confirmation, failure):
    if confirmation is None:
        channel_api.append(('commits/stable', failure))
    else:
        channel_api.extend([('commits/stable', confirmation), ('branches/stable', failure)])
    with pytest.raises(HTTPError if isinstance(failure, int) else type(failure)) as error:
        upgrader.resolve_channel()
    if isinstance(failure, int):
        assert error.value.code == failure
    else:
        assert error.value is failure


def test_stable_invalid_sha_never_uses_main(channel_api):
    channel_api.append(('commits/stable', {'sha': 'truncated'}))
    with pytest.raises(ValueError, match='Invalid release SHA'):
        upgrader.resolve_channel()


def test_upgrade_sha_overrides_channel_without_network(channel_api, monkeypatch):
    monkeypatch.setenv('AIWS_CHANNEL', 'preview')
    monkeypatch.setenv('AIWS_UPGRADE_SHA', 'b' * 40)
    assert upgrader.resolve_channel() == ('b' * 40, 'pinned')
    assert upgrader.resolve_channel('stable') == ('b' * 40, 'pinned')
    for invalid in ('b' * 39, 'g' * 40, 'b' * 41):
        monkeypatch.setenv('AIWS_UPGRADE_SHA', invalid)
        with pytest.raises(ValueError, match='AIWS_UPGRADE_SHA'):
            upgrader.resolve_channel()


def test_windows_setup_lists_claude_code_separately_from_desktop():
    script = (ROOT / 'engine/setup-desktop.ps1').read_text(encoding='utf-8-sig')
    assert "'Claude Code' = 'claude'" in script
    assert "'Claude Desktop' = 'claude-desktop'" in script


def test_windows_runtime_matches_resolved_short_and_extended_paths(monkeypatch):
    import ntpath
    from pathlib import PureWindowsPath

    class WindowsPath(PureWindowsPath):
        def resolve(self):
            return WindowsPath(str(self).replace('AIWORK~1', 'AI WorkSpace'))

    monkeypatch.setattr(upgrader, 'WINDOWS', True)
    monkeypatch.setattr(upgrader.os.path, 'normcase', ntpath.normcase)
    expected = WindowsPath(r'C:\AI WorkSpace\engine\.venv')
    prefix = WindowsPath(r'\\?\c:\AIWORK~1\Engine\.venv')
    assert upgrader._runtime_path(prefix) == upgrader._runtime_path(expected)
    assert upgrader._runtime_path(prefix) != upgrader._runtime_path(expected.parent / 'other')


def test_bom_reinstall_preserves_existing_config_and_rules(tmp_path):
    from aiws.core import Workspace

    ws = tmp_path / 'Workspace'
    workspace = Workspace(ws)
    workspace.init()
    marker = workspace.state / 'config.json'
    marker.write_text('{"schema_version":2,"name":"我的工作区"}', encoding='utf-8-sig')
    workspace.init()
    rules = ws / 'AGENTS.md'
    rules.write_text('规则\n', encoding='utf-8-sig')
    assert not install_workspace.sync_rules(rules, '规则\n', workspace.state)
    assert install_workspace.managed_rules_digest(workspace.state) == install_workspace.rules_digest('规则\n'.encode())
    assert json.loads(marker.read_bytes())['name'] == '我的工作区'

    config = ws / '.codex/config.toml'
    config.parent.mkdir()
    config.write_text('model = "custom"\n', encoding='utf-8-sig')
    catalog = ws / '.agents/plugins/marketplace.json'
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"name":"custom","plugins":[]}', encoding='utf-8-sig')
    launcher = tmp_path / 'core/aiws'
    install_workspace.client_config(ws, launcher, 'codex')
    desktop_install.configure('codex', ws, launcher, source=ROOT)
    result = tomllib.loads(config.read_text(encoding='utf-8-sig'))
    assert result['model'] == 'custom' and 'aiws' in result['mcp_servers']
    assert json.loads(catalog.read_bytes())['name'] == 'custom'
