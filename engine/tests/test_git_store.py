import multiprocessing as mp
import os
import subprocess
from contextlib import contextmanager

import pytest

from aiws.core import Workspace, Error
from aiws.git_store import GitStore


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args])


@pytest.fixture
def project_git_store(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.init()
    project_id = workspace.project_create('Observation')['project_id']
    store = GitStore(workspace, project_id)
    store.initialize()
    git(store.root, 'config', '--local', 'user.name', 'Test')
    git(store.root, 'config', '--local', 'user.email', 'test@example.com')
    git(store.root, 'config', '--local', 'core.autocrlf', 'false')
    (store.root / '.gitignore').write_bytes(b'*.tmp\n')
    (store.root / 'report.md').write_bytes(b'before\n')
    git(store.root, 'add', '.')
    git(store.root, 'commit', '-m', 'baseline')
    return store


def test_observe_without_status_reuses_unchanged_tree(project_git_store, monkeypatch):
    store = project_git_store
    (store.root / 'draft.md').write_bytes(b'untracked\n')
    (store.root / 'private.tmp').write_bytes(b'ignored\n')
    run_git = GitStore._git
    commands = []

    def track_git(self, *args, **kwargs):
        commands.append(args)
        return run_git(self, *args, **kwargs)

    monkeypatch.setattr(GitStore, '_git', track_git)
    first = store.observe(include_status=False)
    assert all('status' not in args and '--ignored' not in args for args in commands), commands
    assert 'draft.md' in first['files']
    assert 'private.tmp' not in first['files']
    assert first['ignored'] == []
    assert 'git_status' not in first

    fresh_store = GitStore(Workspace(store.w.root), store.project['project_id'])
    for observer, base in ((store, None), (fresh_store, None), (fresh_store, first['head'])):
        commands.clear()
        expected = first if base is None else {
            **first, 'changes': [{'path': 'draft.md', 'old_path': None, 'type': 'A'}],
        }
        assert observer.observe(base, include_status=False) == expected
        assert len(commands) <= 4, commands
        assert all('status' not in args and '--ignored' not in args for args in commands), commands

    draft = store.root / 'draft.md'
    stat = draft.stat()
    os.utime(draft, ns=(stat.st_atime_ns, stat.st_mtime_ns - 10_000_000_000))
    commands.clear()
    assert fresh_store.observe(include_status=False) == first
    assert len(commands) <= 4, commands


def test_observe_without_status_tracks_worktree_changes(project_git_store):
    store = project_git_store
    root = store.root
    report = root / 'report.md'
    # Preserve the Git index stat match while changing the reported bytes.
    git(root, 'config', '--local', 'core.trustctime', 'false')
    old_mtime = report.stat().st_mtime_ns - 10_000_000_000
    os.utime(report, ns=(old_mtime, old_mtime))
    (root / 'delete.md').write_bytes(b'delete me\n')
    (root / 'rename.md').write_bytes(b'rename me\n')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'files for worktree changes')
    first = store.observe(include_status=False)
    index = (root / '.git/index').read_bytes()

    report.write_bytes(b'edited\n')
    os.utime(report, ns=(old_mtime, old_mtime))
    assert git(root, 'diff-files', '--name-only', '--', 'report.md') == b''
    (root / 'delete.md').unlink()
    (root / 'rename.md').rename(root / 'renamed.md')
    (root / 'draft.md').write_bytes(b'new\n')

    observed = store.observe(first['commit'], include_status=False)
    assert {change['path']: (change['type'], change['old_path']) for change in observed['changes']} == {
        'delete.md': ('D', None),
        'draft.md': ('A', None),
        'renamed.md': ('R', 'rename.md'),
        'report.md': ('M', None),
    }
    assert 'delete.md' not in observed['files'] and 'rename.md' not in observed['files']
    assert observed['files']['renamed.md'] == first['files']['rename.md']
    assert observed['files']['report.md'] != first['files']['report.md']
    assert store.read_version(observed['commit'], 'report.md') == b'edited\n'
    assert store.read_version(observed['commit'], 'draft.md') == b'new\n'
    assert (root / '.git/index').read_bytes() == index


def test_observe_without_status_tracks_head_advance_and_switch(project_git_store):
    store = project_git_store
    root = store.root
    first = store.observe(include_status=False)
    git(root, 'commit', '--allow-empty', '-m', 'advance HEAD without changing files')
    same_files = store.observe(first['commit'], include_status=False)
    assert same_files == {**first, 'head': git(root, 'rev-parse', 'HEAD').decode().strip(), 'changes': []}
    assert same_files['head'] != first['head']

    (root / 'report.md').write_bytes(b'committed update\n')
    git(root, 'add', 'report.md')
    git(root, 'commit', '-m', 'advance HEAD with changed files')
    advanced = store.observe(first['commit'], include_status=False)
    assert advanced['head'] == git(root, 'rev-parse', 'HEAD').decode().strip()
    assert advanced['commit'] != first['commit']
    assert advanced['commit'] == git(root, 'rev-parse', 'refs/aiws/observations/latest').decode().strip()
    assert advanced['files']['report.md'] == git(root, 'rev-parse', 'HEAD:report.md').decode().strip()
    assert advanced['changes'] == [{'path': 'report.md', 'old_path': None, 'type': 'M'}]

    git(root, 'checkout', '--quiet', '--detach', first['head'])
    switched = store.observe(advanced['commit'], include_status=False)
    assert switched['head'] == first['head']
    assert switched['commit'] != advanced['commit']
    assert switched['commit'] == git(root, 'rev-parse', 'refs/aiws/observations/latest').decode().strip()
    assert switched['files'] == first['files']
    assert switched['changes'] == advanced['changes']


def test_observe_without_status_rechecks_git_index_and_attributes(project_git_store):
    store = project_git_store
    root = store.root
    (root / 'report.md').write_bytes(b'before\r\n')
    (root / 'private.tmp').write_bytes(b'ignored\n')
    first = store.observe(include_status=False)
    assert store.read_version(first['commit'], 'report.md') == b'before\r\n'
    assert 'private.tmp' not in first['files']

    git(root, 'add', '-f', 'private.tmp')
    staged = store.observe(include_status=False)
    assert store.read_version(staged['commit'], 'private.tmp') == b'ignored\n'
    assert staged == store.observe(include_status=False)

    (root / '.git/info/attributes').write_text('*.md text eol=lf\n', encoding='ascii')
    normalized = store.observe(include_status=False)
    assert normalized['commit'] != staged['commit']
    assert store.read_version(normalized['commit'], 'report.md') == b'before\n'
    assert normalized == store.observe(include_status=False)

    git(root, 'rm', '--cached', 'private.tmp')
    unstaged = store.observe(include_status=False)
    assert 'private.tmp' not in unstaged['files']
    assert unstaged['files'] == store.observe()['files']


def test_observe_modes_match_with_autocrlf_checkout(project_git_store):
    store = project_git_store
    root = store.root
    base = git(root, 'rev-parse', 'HEAD').decode().strip()
    git(root, 'config', '--local', 'core.autocrlf', 'true')

    # Force Git to write both files with checkout line endings.
    (root / '.gitignore').unlink()
    (root / 'report.md').unlink()
    git(root, 'checkout', '--', '.gitignore', 'report.md')
    (root / 'draft.md').write_bytes(b'untracked\r\n')
    (root / 'private.tmp').write_bytes(b'ignored\r\n')

    light = store.observe(base, include_status=False)
    full = store.observe(base, include_status=True)
    status = full.pop('git_status')
    assert status['status'] == [{'path': 'draft.md', 'index': '?', 'worktree': '?'}]
    assert status['ignored'] == full['ignored'] == ['private.tmp']
    assert light == {**full, 'ignored': []}
    assert store.observe(base, include_status=False) == light
    assert light['changes'] == [
        {'path': '.gitignore', 'old_path': None, 'type': 'M'},
        {'path': 'draft.md', 'old_path': None, 'type': 'A'},
        {'path': 'report.md', 'old_path': None, 'type': 'M'},
    ]
    for path, content in {
        '.gitignore': b'*.tmp\r\n', 'report.md': b'before\r\n', 'draft.md': b'untracked\r\n',
    }.items():
        assert (root / path).read_bytes() == content
        assert store.read_version(light['commit'], path) == content
    assert git(root, 'show', 'HEAD:.gitignore') == b'*.tmp\n'
    assert git(root, 'show', 'HEAD:report.md') == b'before\n'


def test_observe_default_preserves_ignored_and_optional_git_status(project_git_store):
    store = project_git_store
    root = store.root
    (root / 'report.md').write_bytes(b'edited\n')
    (root / 'draft.md').write_bytes(b'untracked\n')
    (root / 'private.tmp').write_bytes(b'ignored\n')

    default = store.observe()
    commit = git(root, 'rev-parse', 'refs/aiws/observations/latest').decode().strip()
    files = store.file_oids(commit)
    assert 'private.tmp' not in files
    assert default == {
        'commit': commit,
        'ref': f'refs/aiws/observations/{commit}',
        'files': files,
        'changes': [{'path': path, 'old_path': None, 'type': 'A'} for path in files],
        'ignored': ['private.tmp'],
        'head': git(root, 'rev-parse', 'HEAD').decode().strip(),
        'unsupported_repositories': [],
    }
    assert store.observe(include_status=True) == {
        **default,
        'git_status': {
            'enabled': True,
            'head': default['head'],
            'branch': git(root, 'symbolic-ref', '--short', 'HEAD').decode().strip(),
            'status': [
                {'path': 'report.md', 'index': ' ', 'worktree': 'M'},
                {'path': 'draft.md', 'index': '?', 'worktree': '?'},
            ],
            'ignored': ['private.tmp'],
        },
    }


def _observe_then_snapshot(workspace_root, project_id):
    workspace = Workspace(workspace_root)
    store = GitStore(workspace, project_id)
    store.initialize()
    (store.root / 'report.md').write_text('draft', encoding='utf-8')
    checkpoint_ref = 'refs/aiws/checkpoints/review'
    workspace_lock = workspace.lock
    run_git = store._git
    lock_keys = []
    operations = []
    active_lock = None

    @contextmanager
    def track_lock(key):
        nonlocal active_lock
        with workspace_lock(key):
            lock_keys.append(key)
            active_lock = len(lock_keys)
            try:
                yield
            finally:
                active_lock = None

    def track_git(*args, **kwargs):
        if args[0] == 'write-tree' or checkpoint_ref in args:
            operations.append((args[0], active_lock))
        return run_git(*args, **kwargs)

    workspace.lock = track_lock
    store._git = track_git
    observation = store.observe()
    checkpoint = store.snapshot('review')

    lock_key = 'git:' + project_id
    assert lock_keys == [lock_key, lock_key]
    assert operations == [
        ('write-tree', 1),
        ('write-tree', 2),
        ('rev-parse', 2),
        ('update-ref', 2),
    ], operations
    assert checkpoint['ref'] == checkpoint_ref
    assert checkpoint['commit'] == observation['commit']
    for result in (observation, checkpoint):
        assert git(store.root, 'rev-parse', result['ref']).decode().strip() == result['commit']


def test_snapshot_publishes_checkpoint_under_observation_lock(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.init()
    project_id = workspace.project_create('Checkpoint lock')['project_id']
    # A same-key lock reentry must fail this test without hanging the runner.
    process = mp.get_context('spawn').Process(target=_observe_then_snapshot, args=(tmp_path, project_id))
    process.start()
    try:
        process.join(15)
        assert not process.is_alive(), 'observe() followed by snapshot() did not return within 15 seconds'
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)


def test_git_snapshot_mixed_changes(tmp_path):
    w = Workspace(tmp_path); w.init(); p = w.project_create('中文 项目')
    s = GitStore(w, p['project_id']); assert not s.enabled
    s.initialize(); root = s.root
    (root/'方案 空格.md').write_text('初稿')
    git(root, 'add', '.')
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-m', 'baseline')
    head = git(root, 'rev-parse', 'HEAD'); index = (root/'.git/index').read_bytes()
    a = s.snapshot('first')
    assert git(root, 'rev-parse', 'HEAD') == head
    assert (root/'.git/index').read_bytes() == index
    assert s.read_version(a['commit'], '方案 空格.md').decode() == '初稿'
    (root/'方案 空格.md').write_text('暂存')
    git(root, 'add', '方案 空格.md')
    (root/'方案 空格.md').write_text('又修改')
    (root/'新资料.pdf').write_bytes(b'pdf')
    index = (root/'.git/index').read_bytes()
    b = s.observe(a['commit'])
    assert {x['path'] for x in b['changes']} == {'方案 空格.md','新资料.pdf'}
    assert (root/'.git/index').read_bytes() == index
    assert s.observe()['commit'] == b['commit']
    assert s.read_version(b['commit'],'方案 空格.md').decode() == '又修改'
    with pytest.raises(Error): s.snapshot('first')
    (root/'方案 空格.md').rename(root/'改名.md')
    c = s.observe(b['commit'])
    assert any(x['type']=='R' and x['old_path']=='方案 空格.md' for x in c['changes'])
    (root/'改名.md').unlink()
    assert any(x['type']=='D' for x in s.observe(c['commit'])['changes'])


@pytest.mark.parametrize('safecrlf', ['false', 'true'])
def test_snapshot_retains_worktree_crlf_with_user_autocrlf(tmp_path, safecrlf):
    workspace = Workspace(tmp_path)
    workspace.init()
    project = workspace.project_create('资料')
    store = GitStore(workspace, project['project_id'])
    store.initialize()
    root = store.root

    git(root, 'config', '--local', 'core.autocrlf', 'true')
    git(root, 'config', '--local', 'core.safecrlf', safecrlf)
    report = '成果/报告.md'
    ignored = '资料/计划.tmp'
    added = '资料/待审.md'
    (root / report).write_bytes(b'approved\r\n')
    git(root, 'add', '--', report)
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-m', 'baseline')
    head = git(root, 'rev-parse', 'HEAD')
    assert git(root, 'show', 'HEAD:' + report) == b'approved\n'

    (root / ignored).write_bytes(b'staged\r\n')
    git(root, 'add', '--', ignored)
    (root / '.gitignore').write_bytes(b'*.tmp\r\n')
    expected = {report: b'approved\r\n', ignored: b'disk\r\n', added: b'new\r\n'}
    for path, content in expected.items():
        (root / path).write_bytes(content)
    index = (root / '.git/index').read_bytes()
    config = (root / '.git/config').read_bytes()

    snapshot = store.observe()
    for path, content in expected.items():
        assert store.read_version(snapshot['commit'], path) == content
    assert git(root, 'rev-parse', 'HEAD') == head
    assert (root / '.git/index').read_bytes() == index
    assert (root / '.git/config').read_bytes() == config
    assert git(root, 'show', ':' + ignored) == b'staged\n'

    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-m', 'user commit')
    assert git(root, 'show', 'HEAD:' + ignored) == b'staged\n'


def test_unborn_ignored_and_external_commits(tmp_path):
    w = Workspace(tmp_path); w.init(); p = w.project_create('初次')
    s = GitStore(w,p['project_id']); s.initialize(); root=s.root
    (root/'.gitignore').write_text('*.tmp\n')
    (root/'忽略.tmp').write_text('temporary')
    first=s.observe()
    assert first['head'] is None and '忽略.tmp' in first['ignored']
    assert '忽略.tmp' not in first['files']
    assert git(root,'symbolic-ref','HEAD')
    (root/'资料.md').write_text('new')
    git(root,'add','.')
    git(root,'-c','user.name=Test','-c','user.email=test@example.com','commit','-m','manual')
    assert s.inspect()['status']==[]
    assert '资料.md' in [c['path'] for c in s.observe(first['commit'])['changes']]


def test_ignored_already_tracked_and_nested_repo(tmp_path):
    w=Workspace(tmp_path);w.init();p=w.project_create('nested')
    s=GitStore(w,p['project_id']);s.initialize();root=s.root
    (root/'tracked.tmp').write_text('track me')
    git(root,'add','tracked.tmp')
    (root/'.gitignore').write_text('*.tmp\n')
    first=s.observe()
    assert 'tracked.tmp' in first['files']
    nested=root/'nested';nested.mkdir()
    git(nested,'init','--quiet')
    (nested/'doc.md').write_text('inner')
    git(nested,'add','.')
    second=s.observe(first['commit'])
    assert second['unsupported_repositories'] == ['nested']
    assert 'nested' not in second['files'] and 'nested/doc.md' not in second['files']
    assert s.observe(first['commit'], include_status=False) == {**second, 'ignored': []}


def test_ignored_parent_with_unborn_nested_repository(tmp_path):
    w=Workspace(tmp_path);w.init();p=w.project_create('ignored parent')
    s=GitStore(w,p['project_id']);s.initialize();root=s.root
    (root/'.gitignore').write_text('runtime/\n')
    nested=root/'runtime'/'sample';nested.mkdir(parents=True)
    git(nested,'init','--quiet')
    (nested/'doc.md').write_text('inner')
    snap=s.observe()
    assert snap['unsupported_repositories']==['runtime/sample']
    assert not any(path.startswith('runtime/') for path in snap['files'])
    assert s.observe()['commit']==snap['commit']
