"""Stable launcher and reversible, per-workspace core activation for local installs."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys

from aiws.core import atomic, put_json

try:
    from aiws.platform_runtime import file_lock, resolve_path, workspace_release_key
except ModuleNotFoundError as error:
    if os.name == 'nt' or error.name != 'aiws.platform_runtime':
        raise
    import fcntl

    @contextmanager
    def file_lock(path, *, exclusive=True):
        with path.open('a+b') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield stream

    def workspace_release_key(workspace):
        return hashlib.sha256(os.fsencode(workspace)).hexdigest()

    def resolve_path(path):
        return path.resolve()

WINDOWS = os.name == 'nt'
REPOSITORY = 'lakii2982/ai-workspace'
# The original bootstrap checks this marker literally before it installs a release.
SCHEMA = 'employee-additive-v1'
MAX_MEMBERS = 20000
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024


def urlopen(*args, **kwargs):
    from urllib.request import urlopen as open_url

    return open_url(*args, **kwargs)


def run(argv, env=None):
    import subprocess

    result = subprocess.run(argv, env=env, capture_output=True, encoding='utf-8', errors='replace')
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout)[-1500:])
    return result.stdout


def directories(root, workspace):
    key = workspace_release_key(workspace)
    return root / '.aiws-releases', root / '.aiws-releases' / 'workspaces' / key


def runtime_command(release, *, mcp=False):
    runtime = release / 'engine' / '.venv'
    if WINDOWS:
        module = 'aiws.mcp_server_entry' if mcp else 'aiws'
        return [str(runtime_python(release)), '-X', 'utf8', '-m', module]
    return [str(runtime / 'bin' / ('aiws-mcp' if mcp else 'aiws'))]


def runtime_python(release):
    runtime = release / 'engine' / '.venv'
    return runtime / ('Scripts/python.exe' if WINDOWS else 'bin/python')


def installer_command(release, workspace):
    if WINDOWS:
        return ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-File', release / 'install.ps1', '-Workspace', workspace, '-Agent', 'cli']
    return [release / 'install.sh', workspace, '--agent', 'cli']


def refresh_desktop(root, release, workspace):
    engine = release / 'engine'
    launcher = root / ('aiws.cmd' if WINDOWS else 'aiws')
    return json.loads(run([runtime_python(release), '-X', 'utf8', engine / 'install_workspace.py',
                           '--refresh-desktop', workspace, launcher]))


def current(root, state):
    marker = state / 'active'
    if not marker.exists():
        return root
    version = marker.read_text().strip()
    if not re.fullmatch(r'[0-9a-f]{40}', version):
        raise ValueError('Invalid active release')
    return root / '.aiws-releases' / version


def unpack(package, sha, destination):
    """Extract a release archive with explicit size limits; returns the file count."""
    import shutil

    members = package.getmembers()
    if len(members) > MAX_MEMBERS:
        raise ValueError(f'Release archive has too many entries ({len(members)})')
    total, count = 0, 0
    for item in members:
        parts = PurePosixPath(item.name).parts
        if (not parts or parts[0] != 'ai-workspace-' + sha
                or any(part == '..' or part.endswith(('.', ' '))
                       or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                       or PureWindowsPath(part).is_reserved() for part in parts)):
            raise ValueError('Unexpected release archive path')
        if item.isdir():
            continue
        if not item.isfile() or len(parts) < 2:
            raise ValueError('Unexpected release archive entry')
        if item.size > MAX_FILE_BYTES:
            raise ValueError(f'Release entry too large: {item.name}')
        total += item.size
        if total > MAX_TOTAL_BYTES:
            raise ValueError('Release archive expands beyond the size limit')
        path = destination / Path(*parts[1:])
        path.parent.mkdir(parents=True, exist_ok=True)
        with package.extractfile(item) as content, path.open('xb') as output:
            shutil.copyfileobj(content, output)
        path.chmod(0o755 if item.mode & 0o111 else 0o644)
        count += 1
    return count


def get_archive(sha, archive):
    import shutil
    import tarfile

    url = f'https://codeload.github.com/{REPOSITORY}/tar.gz/{sha}'
    with urlopen(url, timeout=90) as response, archive.open('wb') as output:
        shutil.copyfileobj(response, output)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    with tarfile.open(archive, 'r:gz') as package:
        unpack(package, sha, archive.parent / 'source')
    return checksum


def resolve_main():
    """Testing seam over the preview channel resolution."""
    return resolve_channel('preview')[0]


def branch_missing(ref):
    """Confirm a ref does not exist; any other API failure propagates."""
    from urllib.error import HTTPError
    from urllib.request import Request

    req = Request(f'https://api.github.com/repos/{REPOSITORY}/branches/{ref}',
                  headers={'User-Agent': 'aiws-local-upgrade'})
    try:
        with urlopen(req, timeout=20):
            return False
    except HTTPError as error:
        if error.code == 404:
            return True
        raise


def resolve_channel(channel=None):
    """Resolve the release channel to a commit SHA."""
    from urllib.error import HTTPError
    from urllib.request import Request

    pinned = os.environ.get('AIWS_UPGRADE_SHA')
    if pinned:
        if not re.fullmatch(r'[0-9a-f]{40}', pinned):
            raise ValueError('AIWS_UPGRADE_SHA must be a 40-character commit ID')
        return pinned, 'pinned'
    channel = (channel or os.environ.get('AIWS_CHANNEL') or 'stable').strip()
    if channel not in ('stable', 'preview'):
        raise ValueError(f'Unknown upgrade channel: {channel}')
    refs = ('stable', 'main') if channel == 'stable' else ('main',)
    for ref in refs:
        req = Request(f'https://api.github.com/repos/{REPOSITORY}/commits/{ref}',
                      headers={'User-Agent': 'aiws-local-upgrade'})
        try:
            with urlopen(req, timeout=20) as response:
                sha = json.load(response)['sha']
        except HTTPError as error:
            # A commit lookup alone cannot establish that stable is absent.
            if error.code == 404 and ref == 'main':
                continue
            if error.code in (404, 422) and branch_missing(ref):
                continue
            raise
        if not re.fullmatch(r'[0-9a-f]{40}', sha):
            raise ValueError('Invalid release SHA')
        return sha, ref
    raise ValueError('No release channel is available')


def prepare(root, sha, scratch):
    import shutil

    releases = root / '.aiws-releases'
    target = releases / sha
    with file_lock(releases / 'build.lock'):
        ready = target / '.ready'
        if ready.is_file() and ready.read_text() == sha:
            return target
        checksum = get_archive(sha, scratch / 'release.tar.gz')
        source = scratch / 'source'
        if (source / 'engine/upgrade-schema.txt').read_text(encoding='utf-8').strip() != SCHEMA:
            raise ValueError('Release requires a dedicated data migration')
        if WINDOWS and not (source / 'install.ps1').is_file():
            raise ValueError('Release does not include a Windows installer')
        if target.exists():
            if (target.is_symlink() or getattr(target, 'is_junction', lambda: False)()
                    or not (target / '.building').is_file()):
                raise ValueError('Unrecognized release directory')
            shutil.rmtree(target)
        (source / '.building').touch()
        shutil.copytree(source, target)
        run(installer_command(target, scratch / 'build-test'))
        atomic(target / '.archive-sha256', (checksum + '\n').encode())
        atomic(ready, sha.encode())
        (target / '.building').unlink()
        return target


def cli(release, workspace, *args, hold_migration=False):
    env = {**os.environ, 'AIWS_WORKSPACE': str(workspace)}
    env['AIWS_INTERNAL_CANDIDATE_VERIFY'] = '1'
    env.pop('AIWS_HOLD_V1_MIGRATION', None)
    if hold_migration:
        env['AIWS_HOLD_V1_MIGRATION'] = str(workspace)
    raw = run([*runtime_command(release), '--workspace', workspace, *args], env)
    result = json.loads(raw)
    if not result['ok']:
        raise RuntimeError(str(result['error']))
    return result['result']


def is_v2_release(release: Path) -> bool:
    return (release / 'engine/aiws/db.py').is_file()


def verify(release, workspace, *, hold_migration=False):
    init_result = cli(release, workspace, 'init', hold_migration=hold_migration)
    health = cli(release, workspace, 'doctor', '--fast')
    if health.get('healthy') is not True or health.get('sqlite') != 'ok':
        raise ValueError(f'Workspace verification failed: {health}')
    cli(release, workspace, 'task', 'list', '--params', '{"limit":1,"status":"all"}')
    return init_result, health


def restore_trial(candidate, workspace, backup, trial, *, legacy):
    if legacy:
        # The v1 CLI's public restore disables Feishu authority and rejects
        # corrupt mirrors. The candidate must see the exact backed-up input.
        from aiws.core import Workspace
        from aiws.maintenance import Maintenance

        staged = Workspace(trial)
        staged.root.mkdir()
        Maintenance(staged)._extract(backup['path'], staged)
    else:
        cli(candidate, workspace, 'restore', '--params', json.dumps(
            dict(archive=backup['path'], destination=str(trial))))


def finish_migration(workspace, *, rollback, finalize=None):
    from aiws.migration import finish_upgrade_migration

    finish_upgrade_migration(workspace, rollback=rollback, finalize=finalize)


def legacy_undo_pending(workspace, record):
    return (record.get('schema_version') == 1
            and (workspace / '.workspace/migrations/v1-to-v2-undo').is_dir())


def legacy_commit_pending(root, state, record):
    if record.get('schema_version') != 1 or record.get('phase') != 'complete':
        return False
    release = current(root, state)
    return release.name == record.get('target') and is_v2_release(release)


def recover_activation(workspace, state, record, phase, **details):
    def restore_launcher():
        restore_pointer(state / 'active', record['previous'])
        record.update(phase=phase, **details)
        put_json(state / 'upgrade.json', record)

    if record.get('migration_undo') or record.get('schema_version') == 1:
        # A candidate subprocess can outlive its launcher. End activation
        # under the same lock that the subprocess uses to check its journal.
        finish_migration(workspace, rollback=True, finalize=restore_launcher)
    else:
        restore_launcher()


_BOOTSTRAP_SHIM = '''# AI WorkSpace v2 bootstrap
import os
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
release = root / '.aiws-releases' / {target!r}
runtime = release / 'engine' / '.venv'
python = runtime / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
command = [str(python), '-X', 'utf8', str(release / 'engine/upgrade.py'), *sys.argv[1:]]
os.environ['AIWS_BOOTSTRAP_ROOT'] = str(root)
if os.name == 'nt':
    from aiws.platform_runtime import bind_child_process_lifetime
    bind_child_process_lifetime()
    sys.exit(subprocess.call(command))
os.execv(command[0], command)
'''


def install_legacy_bootstrap(root, release):
    bootstrap = root / 'engine/upgrade.py'
    if not WINDOWS and '/.aiws-releases/bootstrap.py"' in (root / 'aiws').read_text(encoding='utf-8'):
        bootstrap = root / '.aiws-releases/bootstrap.py'
    with file_lock(release.parent / 'build.lock'):
        if bootstrap.is_symlink() or not bootstrap.is_file():
            raise ValueError('Cannot replace the legacy launcher bootstrap')
        original = bootstrap.read_text(encoding='utf-8')
        if original.startswith('# AI WorkSpace v2 bootstrap\n'):
            return
        if "SCHEMA = 'employee-additive-v1'" not in original or 'def verify(release, workspace, expected):' not in original:
            raise ValueError('Unrecognized legacy launcher bootstrap')
        if not runtime_python(release).is_file() or not (release / 'engine/upgrade.py').is_file():
            raise ValueError('Candidate bootstrap runtime is incomplete')
        atomic(bootstrap, _BOOTSTRAP_SHIM.format(target=release.name).encode(), sync=True)


def legacy_activation_command(release, workspace, record, operation):
    import tempfile

    root = release.parent.parent
    _, state = directories(root, workspace)
    launcher = root / ('engine/upgrade.py' if WINDOWS else 'aiws')
    if Path(os.environ.get('AIWS_LAUNCHER', '')) != launcher or current(root, state) != release:
        raise ValueError('Legacy activation must run through the installed AIWS launcher')
    previous = record['previous']
    if previous is not None and not re.fullmatch(r'[0-9a-f]{40}', previous):
        raise ValueError('Invalid previous release')
    previous = root if previous is None else release.parent / previous
    if operation != ('init',):
        return cli(previous, workspace, *operation)

    # v1 has already checked its own verification view. Validate v2 against
    # the archived input before the final v1 backfill call can change live data.
    with tempfile.TemporaryDirectory(dir=state) as stage:
        trial = Path(stage) / 'trial'
        restore_trial(release, workspace, record['backup'], trial, legacy=True)
        verify(release, trial)
    rules_note(release, workspace)
    # This subprocess runs while the original launcher is holding session.lock.
    install_legacy_bootstrap(root, release)
    try:
        result, _ = verify(release, workspace, hold_migration=True)
    except Exception:
        finish_migration(workspace, rollback=True)
        raise
    return result


def refresh_after_activation(root, release, workspace, state, record):
    if (release / 'engine/install_workspace.py').is_file():
        try:
            desktop = refresh_desktop(root, release, workspace)
        except (OSError, ValueError, RuntimeError) as error:
            desktop = [{'status': 'blocked', 'detail': str(error)}]
        if desktop:
            record['desktop'] = desktop
            put_json(state / 'upgrade.json', record)


def settle_activation(root, workspace, state, record):
    if record.get('phase') == 'activating':
        recover_activation(workspace, state, record, 'recovered')
    elif legacy_commit_pending(root, state, record):
        finish_migration(workspace, rollback=False)
        refresh_after_activation(root, current(root, state), workspace, state, record)
        record['schema_version'] = 2
        put_json(state / 'upgrade.json', record)
    elif legacy_undo_pending(workspace, record):
        recover_activation(workspace, state, record, 'recovered')


def rules_note(release, workspace):
    """Explain when customized workspace rules differ from the release defaults."""
    rules = workspace / 'AGENTS.md'
    default = release / 'engine' / 'workspace_rules.md'
    if not rules.is_file() or not default.is_file():
        return None
    if rules.read_text(encoding='utf-8') == default.read_text(encoding='utf-8'):
        return None
    installer = 'install.ps1' if WINDOWS else 'install.sh'
    return ('工作区 AGENTS.md 与新版默认规则不同，升级未覆盖；'
            '请对照 engine/workspace_rules.md 合并 workspace_context / manage_memory 等新约定，'
            f'或备份后重跑 {installer} 更新规则')


def upgrade(root, workspace, state):
    import tempfile

    journal = state / 'upgrade.json'
    marker = state / 'active'
    record = json.loads(journal.read_text(encoding='utf-8')) if journal.exists() else {}
    settle_activation(root, workspace, state, record)
    previous = current(root, state)
    sha, channel = resolve_channel()
    if previous.name == sha:
        return {'phase': 'current', 'version': sha, 'channel': channel}
    prior = None if previous == root else previous.name
    record = dict(schema_version=2, phase='preparing', target=sha, previous=prior, channel=channel)
    put_json(journal, record)

    def create_backup(release, *args):
        backup = cli(release, workspace, 'backup', *args)
        record.update(phase='backup_created', backup=backup)
        put_json(journal, record)

    try:
        is_v2_prev = is_v2_release(previous)
        if not is_v2_prev:
            create_backup(previous)
        with tempfile.TemporaryDirectory(dir=state) as stage:
            scratch = Path(stage)
            candidate = prepare(root, sha, scratch)
            if not is_v2_release(candidate):
                raise ValueError('This launcher requires an AI WorkSpace v2 release')
            # Keep v2 metadata selection and restore limits on the same release.
            if is_v2_prev:
                create_backup(candidate, '--metadata-only')
            trial = scratch / 'trial'
            restore_trial(candidate, workspace, record['backup'], trial, legacy=not is_v2_prev)
            verify(candidate, trial)
            archive = candidate / '.archive-sha256'
            if archive.is_file():
                record.update(archive_sha256=archive.read_text().strip())
                put_json(journal, record)
            note = rules_note(candidate, workspace)
            if note:
                record.update(workspace_rules=note)
            record.update(phase='activating', migration_undo=not is_v2_prev)
            put_json(journal, record)
            atomic(marker, sha.encode())
            if not is_v2_prev:
                init_result, _ = verify(candidate, workspace, hold_migration=True)
                if init_result.get('migrated'):
                    record.update(migrated=init_result.get('migration'))
            complete = {**record, 'phase': 'complete'}
            put_json(journal, complete)
    except Exception as error:
        recover_activation(workspace, state, record, 'rolled_back', detail=str(error))
        raise
    if complete['migration_undo']:
        finish_migration(workspace, rollback=False)
    refresh_after_activation(root, candidate, workspace, state, complete)
    return complete


def restore_pointer(marker, prior):
    if prior is None:
        marker.unlink(missing_ok=True)
    else:
        atomic(marker, prior.encode())


def _runtime_path(path):
    if not WINDOWS:
        return path
    from aiws.platform_runtime import comparison_path
    return os.path.normcase(comparison_path(path.resolve()))


def main():
    forwarded_root = os.environ.pop('AIWS_BOOTSTRAP_ROOT', None)
    root = Path(forwarded_root) if forwarded_root else resolve_path(Path(__file__).resolve().parents[1])
    args = sys.argv[1:]
    workspace = Path(os.environ.get('AIWS_WORKSPACE', root.parent / 'Workspace'))
    for index, arg in enumerate(args):
        if arg == '--workspace' and index + 1 < len(args):
            workspace = Path(args[index + 1])
        elif arg.startswith('--workspace='):
            workspace = Path(arg.partition('=')[2])
    workspace = resolve_path(workspace.expanduser())
    launcher = root / 'engine' / 'upgrade.py' if WINDOWS else root / 'aiws'
    os.environ.update(AIWS_WORKSPACE=str(workspace), AIWS_LAUNCHER=str(launcher))
    _, state = directories(root, workspace)
    state.mkdir(parents=True, exist_ok=True)
    operation = [arg for i, arg in enumerate(args) if arg != '--workspace' and
                 not arg.startswith('--workspace=') and (i == 0 or args[i - 1] != '--workspace')]
    session_lock = state / 'session.lock'
    if operation in (['upgrade'], ['upgrade', '--apply']):
        with file_lock(session_lock):
            result = upgrade(root, workspace, state)
        print(json.dumps({'ok': True, 'result': result}, ensure_ascii=False))
        return 0

    journal = state / 'upgrade.json'
    mcp = bool(operation) and operation[0] == '--mcp'
    mcp_args = operation[1:] if mcp else []
    while True:
        with file_lock(session_lock, exclusive=False) as lock:
            interrupted = json.loads(journal.read_text(encoding='utf-8')) if journal.exists() else {}
            if (interrupted.get('phase') != 'activating' and not legacy_undo_pending(workspace, interrupted)
                    and not legacy_commit_pending(root, state, interrupted)):
                release = current(root, state)
                # A forwarded bootstrap may be running another release's interpreter.
                local = (release == root and not forwarded_root
                         and _runtime_path(Path(sys.prefix)) == _runtime_path(root / 'engine' / '.venv'))
                if local and not mcp:
                    from aiws.cli import main as cli_main
                    return cli_main(args)
                command = runtime_command(release, mcp=mcp)
                if mcp:
                    break
                if WINDOWS:
                    import subprocess
                    return subprocess.call([*command, *args])
                os.set_inheritable(lock.fileno(), True)
                os.execv(command[0], [*command, *args])
        with file_lock(session_lock):
            interrupted = json.loads(journal.read_text(encoding='utf-8'))
            settle_activation(root, workspace, state, interrupted)
    # Like the external MCP process, never hold the session lock for the server lifetime.
    if local:
        from aiws.mcp_server import main as mcp_main
        return mcp_main(mcp_args)
    if WINDOWS:
        import subprocess
        return subprocess.call([*command, *mcp_args])
    os.execv(command[0], [*command, *mcp_args])


if __name__ == '__main__':
    try:
        if WINDOWS:
            from aiws.platform_runtime import bind_child_process_lifetime
            bind_child_process_lifetime()
        sys.exit(main())
    except Exception as error:
        print(json.dumps({'ok': False, 'error': {'code': 'UPGRADE_OR_LAUNCH_FAILED', 'message': str(error)}}))
        sys.exit(1)
