import multiprocessing as mp
import subprocess
from contextlib import contextmanager

import pytest

from aiws.core import Workspace, Error
from aiws.git_store import GitStore


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args])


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
