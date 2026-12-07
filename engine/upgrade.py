"""Stable launcher and reversible, per-workspace core activation for local installs."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

# Keep bootstrap dependencies in the original installation. A candidate never
# replaces or moves its predecessor's interpreter or in-use work files.
from aiws.core import atomic, put_json

try:
    from aiws.platform_runtime import file_lock, workspace_release_key
except ModuleNotFoundError as error:
    # adopt_legacy copies this bootstrap into a predecessor's POSIX venv.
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

WINDOWS = os.name == 'nt'
REPOSITORY = 'lakii2982/ai-workspace'
SCHEMA = 'employee-additive-v1'
# A release is a source tree, not a data dump. Refuse archives that would
# exhaust the disk before anything is written outside the scratch directory.
MAX_MEMBERS = 20000
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024


def run(argv, env=None):
    result = subprocess.run(argv, env=env, capture_output=True, encoding='utf-8')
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
        return [str(runtime / 'Scripts' / 'python.exe'), '-X', 'utf8', '-m', module]
    return [str(runtime / 'bin' / ('aiws-mcp' if mcp else 'aiws'))]


def installer_command(release, workspace):
    if WINDOWS:
        return ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-File', release / 'install.ps1', '-Workspace', workspace, '-Agent', 'cli']
    return [release / 'install.sh', workspace, '--agent', 'cli']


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
    url = f'https://codeload.github.com/{REPOSITORY}/tar.gz/{sha}'
    with urlopen(url, timeout=90) as response, archive.open('wb') as output:
        shutil.copyfileobj(response, output)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    with tarfile.open(archive, 'r:gz') as package:
        unpack(package, sha, archive.parent / 'source')
    return checksum


def resolve_main():
    """Testing seam over the preview channel resolution.

    Production upgrade paths call ``resolve_channel`` directly; this wrapper
    keeps the pinning contract (``AIWS_UPGRADE_SHA``) testable without network.
    """
    return resolve_channel('preview')[0]


def branch_missing(ref):
    """Confirm a ref does not exist; any other API failure propagates."""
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
    """Resolve the release channel to a commit SHA.

    ``stable`` is the default and follows the published release branch.
    ``preview`` follows main. Until the first release creates ``stable``,
    the stable channel falls back to main so existing installs can upgrade.
    ``AIWS_UPGRADE_SHA`` pins an installation to one reviewed commit; the
    journal records the archive checksum either way.
    """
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
            if error.code == 404:
                continue
            # The commits API answers 422 for a branch that does not exist yet.
            # Only fall back after the branches API confirms the ref is missing;
            # permission, rate-limit or server errors must never silently
            # switch the release channel.
            if error.code == 422 and branch_missing(ref):
                continue
            raise
        if not re.fullmatch(r'[0-9a-f]{40}', sha):
            raise ValueError('Invalid release SHA')
        return sha, ref
    raise ValueError('No release channel is available')


def prepare(root, sha, scratch):
    releases = root / '.aiws-releases'
    target = releases / sha
    # Different workspaces may upgrade to the same release concurrently.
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
        # A venv embeds its absolute installation path. Build at its final path.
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


def cli(release, workspace, *args):
    env = {**os.environ, 'AIWS_WORKSPACE': str(workspace)}
    raw = run([*runtime_command(release), '--workspace', workspace, *args], env)
    result = json.loads(raw)
    if not result['ok']:
        raise RuntimeError(str(result['error']))
    return result['result']


def verify(release, workspace, expected):
    actual = cli(release, workspace, 'doctor')
    if any(key == 'changed_artifacts' or key.startswith('changed_artifacts/')
           for key in actual.get('truncation', {})):
        raise ValueError('Workspace verification failed: incomplete file fingerprints')
    for key in ('sqlite', 'projects', 'jobs'):
        if actual[key] != expected[key]:
            raise ValueError(f'Workspace verification failed: {key}')
    if sorted(actual['changed_artifacts']) != sorted(expected['changed_artifacts']):
        raise ValueError('Workspace verification failed: file fingerprints')
    tasks = cli(release, workspace, 'job', 'list', '--params', '{"limit":1,"status":null}')
    if tasks['items']:
        cli(release, workspace, 'job', 'resume', '--params', json.dumps({'jid': tasks['items'][0]['job_id']}))


def rules_note(release, workspace):
    """Explain when workspace rules predate the release and were left alone.

    Upgrades never overwrite AGENTS.md: a customized copy would lose the
    user's edits, and agents keep following stale rules silently. New
    capabilities such as entry memory only activate once the rules mention
    them, so the upgrade record must say so.
    """
    rules = workspace / 'AGENTS.md'
    default = release / 'engine' / 'workspace_rules.md'
    if not rules.is_file() or not default.is_file():
        return None
    if rules.read_text(encoding='utf-8') == default.read_text(encoding='utf-8'):
        return None
    installer = 'install.ps1' if WINDOWS else 'install.sh'
    return ('工作区 AGENTS.md 与新版默认规则不同，升级未覆盖；'
            '条目记忆（save_memory_note）等新能力要合并 engine/workspace_rules.md '
            f'的新约定后才会被 Agent 使用，或备份后重跑 {installer} 更新规则')


def upgrade(root, workspace, state):
    from aiws.core import Workspace
    from aiws.maintenance import Maintenance

    previous = current(root, state)
    journal = state / 'upgrade.json'
    marker = state / 'active'
    # An interrupted activation can only be pending in the short interval
    # between the atomic pointer write and the final journal update.
    record = json.loads(journal.read_text(encoding='utf-8')) if journal.exists() else {}
    if record.get('phase') == 'activating':
        restore_pointer(marker, record['previous'])
        record.update(phase='recovered')
        put_json(journal, record)
        previous = current(root, state)
    sha, channel = resolve_channel()
    if previous.name == sha:
        return {'phase': 'current', 'version': sha, 'channel': channel}
    prior = None if previous == root else previous.name
    record = dict(schema_version=1, phase='preparing', target=sha, previous=prior, channel=channel)
    put_json(journal, record)
    try:
        # The bootstrap's runtime supports fast doctor even when the active
        # or requested release predates the flag. An adopted legacy launcher
        # can still run this script in its original, older environment.
        maintenance = Maintenance(Workspace(workspace))
        verify_backup = getattr(maintenance, 'verify_upgrade_backup', None)
        live = None
        if verify_backup is not None:
            bootstrap_release = Path(__file__).resolve().parents[1]
            live = cli(bootstrap_release, workspace, 'doctor', '--fast')
            if live['sqlite'] != 'ok':
                raise ValueError('Workspace verification failed: sqlite')
        backup = cli(previous, workspace, 'backup')
        record.update(phase='backup_created', backup=backup)
        put_json(journal, record)
        with tempfile.TemporaryDirectory(dir=state) as stage:
            scratch = Path(stage)
            if live is None:
                restored = cli(previous, workspace, 'restore', '--params', json.dumps(
                    dict(archive=backup['path'], destination=str(scratch / 'trial'))))
                live = restored['health']
            else:
                live['changed_artifacts'] = verify_backup(backup['path'], scratch)
            candidate = prepare(root, sha, scratch)
            archive = candidate / '.archive-sha256'
            if archive.is_file():
                record.update(archive_sha256=archive.read_text().strip())
                put_json(journal, record)
            record.update(phase='activating')
            put_json(journal, record)
            atomic(marker, sha.encode())
            verify(current(root, state), workspace, live)
        # Backfill additive workspace structure (e.g. 记忆/条目/ and MEMORY.md
        # for projects created before entry memory) with the active release.
        active = current(root, state)
        backfilled = cli(active, workspace, 'init').get('memory_backfill')
        if backfilled:
            record.update(memory_backfill=backfilled)
        note = rules_note(active, workspace)
        if note:
            record.update(workspace_rules=note)
        record.update(phase='complete')
        put_json(journal, record)
        return record
    except Exception as error:
        restore_pointer(marker, prior)
        record.update(phase='rolled_back', detail=str(error))
        put_json(journal, record)
        raise


def restore_pointer(marker, prior):
    if prior is None:
        marker.unlink(missing_ok=True)
    else:
        atomic(marker, prior.encode())


def adopt_legacy(root, workspace):
    """Bootstrap the previous split-directory release in place, retaining its old runtime."""
    if WINDOWS:
        return False
    launcher = root / 'aiws'
    if not launcher.is_file() or launcher.is_symlink():
        return False
    original = launcher.read_bytes()
    legacy_hash = '13b268aceef2424dfdf025366b91db325a24382cd0235ac6ec08ae8e034e189d'
    shim = (b'#!/bin/sh\nset -eu\nbase=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
            b'exec "$base/engine/.venv/bin/python" "$base/.aiws-releases/bootstrap.py" "$@"\n')
    if original == shim:
        return True
    if hashlib.sha256(original).hexdigest() != legacy_hash:
        return False
    releases, state = directories(root, workspace)
    state.mkdir(parents=True, exist_ok=True)
    with file_lock(releases / 'adopt.lock'):
        if launcher.read_bytes() == shim:
            return True
        upgrade(root, workspace, state)
        atomic(releases / 'legacy-launcher', original)
        atomic(releases / 'bootstrap.py', Path(__file__).read_bytes())
        # Replace only after checking the candidate. Preserve the executable bit
        # across rename; a power loss leaves either launcher runnable.
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as temp:
            temp.write(shim)
            temp.flush()
            os.fchmod(temp.fileno(), 0o755)
            os.fsync(temp.fileno())
        Path(temp.name).replace(launcher)
    return True


def main():
    root = Path(__file__).resolve().parents[1]
    args = sys.argv[1:]
    workspace = Path(os.environ.get('AIWS_WORKSPACE', root.parent / 'Workspace'))
    # argparse also accepts --workspace after the operation.
    for index, arg in enumerate(args):
        if arg == '--workspace' and index + 1 < len(args):
            workspace = Path(args[index + 1])
        elif arg.startswith('--workspace='):
            workspace = Path(arg.partition('=')[2])
    workspace = workspace.expanduser().resolve()
    launcher = root / 'engine' / 'upgrade.py' if WINDOWS else root / 'aiws'
    os.environ.update(AIWS_WORKSPACE=str(workspace), AIWS_LAUNCHER=str(launcher))
    _, state = directories(root, workspace)
    state.mkdir(parents=True, exist_ok=True)
    operation = [arg for i, arg in enumerate(args) if arg != '--workspace' and
                 not arg.startswith('--workspace=') and (i == 0 or args[i-1] != '--workspace')]
    session_lock = state / 'session.lock'
    if operation in (['upgrade'], ['upgrade', '--apply']):
        with file_lock(session_lock):
            result = upgrade(root, workspace, state)
        print(json.dumps({'ok': True, 'result': result}, ensure_ascii=False))
        return 0

    journal = state / 'upgrade.json'
    mcp = operation == ['--mcp']
    while True:
        with file_lock(session_lock, exclusive=False) as lock:
            interrupted = json.loads(journal.read_text(encoding='utf-8')) if journal.exists() else {}
            if interrupted.get('phase') != 'activating':
                command = runtime_command(current(root, state), mcp=mcp)
                if mcp:
                    # Each tool call goes through the launcher and sees the
                    # latest release. An idle server must not block upgrades.
                    break
                if WINDOWS:
                    return subprocess.call([*command, *args])
                os.set_inheritable(lock.fileno(), True)
                os.execv(command[0], [*command, *args])
        with file_lock(session_lock):
            interrupted = json.loads(journal.read_text(encoding='utf-8'))
            if interrupted.get('phase') == 'activating':
                restore_pointer(state / 'active', interrupted['previous'])
                put_json(journal, {**interrupted, 'phase': 'recovered'})
    if WINDOWS:
        return subprocess.call(command)
    os.execv(command[0], command)


if __name__ == '__main__':
    try:
        if WINDOWS:
            from aiws.platform_runtime import bind_child_process_lifetime
            bind_child_process_lifetime()
        sys.exit(main())
    except Exception as error:
        print(json.dumps({'ok': False, 'error': {'code': 'UPGRADE_OR_LAUNCH_FAILED', 'message': str(error)}}))
        sys.exit(1)
