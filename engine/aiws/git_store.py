"""Project-local Git versions without changing the user's index or branch."""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from .core import Error, atomic


OBSERVATIONS = 'refs/aiws/observations/'


class GitStore:
    def __init__(self, w, project_id):
        self.w = w
        self.project = w.project_for(project_id)
        self.root = w.path(self.project['path'])

    @property
    def enabled(self):
        return (self.root / '.git').is_dir()

    def _git(self, *args, env=None, check=True, input=None):
        r = subprocess.run(['git', '-C', str(self.root), *args], capture_output=True,
                           env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0', **(env or {})},
                           timeout=120, input=input)
        if check and r.returncode:
            raise Error('GIT_ERROR', r.stderr.decode(errors='replace').strip())
        return r

    def blob_oid(self, path, content):
        """Return a blob OID when the captured worktree bytes are already canonical."""
        if not self.enabled or any(os.path.lexists(self.root / parent / '.git')
                                   for parent in Path(path).parents if parent.parts):
            return None
        # Confirm the exact Git path is tracked or visible to Git. An ignored
        # path can still be tracked in HEAD, which the observation can resolve.
        listed = self._git('--git-dir=.git', '--work-tree=.', 'ls-files', '-t', '-z',
                           '--cached', '--others', '--exclude-standard', '--',
                           ':(literal)' + path, check=False)
        entries = listed.stdout.split(b'\0')
        filename = os.fsencode(path)
        tracked = b'H ' + filename in entries
        if listed.returncode or not (tracked or b'? ' + filename in entries):
            return None
        # hash-object does not enforce these git add checks.
        settings = self._git('config', '--type=bool', '--null', '--get-regexp',
                             r'^core\.(safecrlf|sparsecheckout|ignorecase)$', check=False)
        if (settings.returncode not in (0, 1)
                or b'core.safecrlf\ntrue\0' in settings.stdout
                or b'core.sparsecheckout\ntrue\0' in settings.stdout):
            return None
        # The user's index can retain the pre-rename spelling on a
        # case-insensitive filesystem. Check the actual path before using it.
        if tracked and b'core.ignorecase\ntrue\0' in settings.stdout and not self._matches_spelling(path):
            return None
        result = self._git('-c', 'core.autocrlf=false', 'hash-object', '--stdin',
                           '--path=' + path, input=content, check=False)
        if result.returncode or not self.enabled:
            return None
        oid = result.stdout.decode().strip()
        # git add can preserve existing CRLF using its index, even when
        # hash-object normalizes it. Let observe resolve any conversion.
        algorithm = 'sha1' if len(oid) == 40 else 'sha256'
        digest = hashlib.new(algorithm, f'blob {len(content)}\0'.encode(), usedforsecurity=False)
        digest.update(content)
        return oid if digest.hexdigest() == oid else None

    def _matches_spelling(self, path):
        directory = self.root
        for part in Path(path).parts:
            with os.scandir(directory) as entries:
                if not any(entry.name == part for entry in entries):
                    return False
            directory /= part
        return True

    def initialize(self):
        with self.w.lock('git:' + self.project['project_id']):
            if (self.root / '.git').exists() and not self.enabled:
                raise Error('GIT_LAYOUT_UNSUPPORTED', 'Use a project-local Git directory')
            if not self.enabled:
                self._git('init', '--quiet')
                # Runtime environments are not business versions. Preserve existing rules.
                ignore = self.root / '.git' / 'info' / 'exclude'
                with ignore.open('a') as f:
                    f.write('\n**/.venv/\n**/__pycache__/\n**/.pytest_cache/\n**/.DS_Store\n**/dist/\n**/build/\n')
            return self.inspect()

    def inspect(self):
        if not self.enabled:
            return dict(enabled=False, head=None, branch=None, status=[], ignored=[])
        head = self._git('rev-parse', '--verify', 'HEAD', check=False)
        branch = self._git('symbolic-ref', '--quiet', '--short', 'HEAD', check=False)
        status = self._git('status', '--porcelain=v1', '-z', '--untracked-files=all').stdout
        parts = status.split(b'\0')
        rows = []
        i = 0
        while i < len(parts):
            entry = parts[i]
            i += 1
            if not entry:
                continue
            code = entry[:2].decode()
            row = {'path': os.fsdecode(entry[3:]), 'index': code[0], 'worktree': code[1]}
            if 'R' in code or 'C' in code:
                row['old_path'] = os.fsdecode(parts[i]); i += 1
            rows.append(row)
        ignored = [os.fsdecode(p) for p in self._git('ls-files', '--others', '--ignored', '--exclude-standard', '-z').stdout.split(b'\0') if p]
        return dict(enabled=True, head=head.stdout.decode().strip() if head.returncode == 0 else None,
                    branch=branch.stdout.decode().strip() or None, status=rows, ignored=ignored)

    def _nested_repositories(self):
        roots = []
        for current, dirs, files in os.walk(self.root):
            relative = Path(current).relative_to(self.root)
            if relative.parts and ('.git' in dirs or '.git' in files):
                roots.append(relative.as_posix())
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d not in ('.git', '.venv', '__pycache__', '.pytest_cache')]
        return roots

    def _resolve(self, commit):
        if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-fA-F]{40,64}', commit):
            raise Error('INVALID_ARGUMENT', 'A full Git commit object ID is required')
        result = self._git('rev-parse', '--verify', commit + '^{commit}', check=False)
        if result.returncode:
            raise Error('GIT_VERSION_MISSING', 'Git version is unavailable')
        return result.stdout.decode().strip()

    def _files(self, commit):
        result = {}
        for item in self._git('ls-tree', '-r', '-z', commit).stdout.split(b'\0'):
            if item:
                meta, path = item.split(b'\t', 1)
                mode, kind, oid = meta.split()
                if kind == b'blob':
                    result[os.fsdecode(path)] = oid.decode()
        return result

    def observe(self, base=None, *, include_status=None):
        """Observe the project. False skips ignored paths and Git status.

        Omitting include_status retains the ignored list. True also returns
        the full inspection as git_status.
        """
        with self.w.lock('git:' + self.project['project_id']):
            return self._observe_locked(base, include_status=include_status)

    def _observation_refs(self, base):
        queries = ['HEAD', OBSERVATIONS + 'latest']
        if base:
            if not isinstance(base, str) or not re.fullmatch(r'[0-9a-fA-F]{40,64}', base):
                raise Error('INVALID_ARGUMENT', 'A full Git commit object ID is required')
            queries.append(base + '^{commit}')
        result = self._git('cat-file', '--batch-check', input=('\n'.join(queries) + '\n').encode())
        objects = [line.split() for line in result.stdout.decode().splitlines()]
        head, previous = [row[0] if row[1] != 'missing' else None for row in objects[:2]]
        if base:
            if objects[2][1] != 'commit':
                raise Error('GIT_VERSION_MISSING', 'Git version is unavailable')
            base = objects[2][0]
        return head, previous, base

    def _user_index(self, git_dir):
        # A plain user index determines ls-files. For layouts with external
        # index data or replaceable trees, let Git resolve everything.
        if any(os.environ.get(key) for key in (
            'GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_REPLACE_REF_BASE',
        )):
            return None
        try:
            if ((git_dir / 'commondir').exists() or (git_dir / 'reftable').exists()
                    or (git_dir / 'refs' / 'replace').exists()
                    or next(git_dir.glob('sharedindex.*'), None) is not None):
                return None
            packed = git_dir / 'packed-refs'
            if packed.exists() and b' refs/replace/' in packed.read_bytes():
                return None
            try:
                index = (git_dir / 'index').read_bytes()
            except FileNotFoundError:
                return b''
            if not index.startswith(b'DIRC') or b'sdir\0\0\0' in index:
                return None
            return index
        except OSError:
            return None

    def _load_observation_cache(self, path, commit):
        try:
            memo = json.loads(path.read_bytes())
            if (isinstance(memo, dict) and memo.get('commit') == commit
                    and isinstance(memo.get('user_index'), str) and isinstance(memo.get('tree'), str)
                    and isinstance(memo.get('snapshot_index'), str)
                    and isinstance(memo.get('tracked'), list)
                    and all(isinstance(path, str) for path in memo['tracked'])
                    and isinstance(memo.get('files'), dict)):
                return memo
        except (OSError, ValueError):
            pass
        return None

    def _observation_seed(self, index, env, head, memo, cacheable):
        if memo and memo.get('head') == head and isinstance(memo.get('seed'), str):
            try:
                seed = base64.b64decode(memo['seed'], validate=True)
                if seed.startswith(b'DIRC'):
                    index.write_bytes(seed)
                    return seed
            except ValueError:
                pass
        if cacheable:
            # The seed comes from HEAD alone. Never carry over stat caches or
            # sidecar data, and check paths with both platform protections.
            options = ('-c', 'core.splitIndex=false', '-c', 'core.fsmonitor=false',
                       '-c', 'core.untrackedCache=false', '-c', 'index.sparse=false',
                       '-c', 'core.protectHFS=true', '-c', 'core.protectNTFS=true')
            result = self._git(*options, 'read-tree', '--no-sparse-checkout', head or '--empty',
                               env=env, check=False)
            if not result.returncode:
                return index.read_bytes()
        self._git('read-tree', head or '--empty', env=env)
        return None

    def _stage_observation(self, env, nested, tracked, user_env, lightweight):
        # Preserve worktree line endings in observations. Leave explicit
        # attributes and the user's own staging configuration in force.
        add = ('-c', 'core.autocrlf=false', 'add')
        # An ignored parent already removes its nested repository;
        # explicitly mentioning it as a pathspec makes git add fail.
        excludes = [':(literal,exclude)' + path for path in nested
                    if self._git('check-ignore', '--quiet', '--', path, check=False).returncode != 0]
        self._git(*add, '-A', '--', '.', *excludes, env=env)
        if nested:
            indexed = [os.fsdecode(p) for p in self._git('ls-files', '-z', env=env).stdout.split(b'\0') if p]
            excluded = [p for p in indexed if any(p == n or p.startswith(n + '/') for n in nested)]
            for start in range(0, len(excluded), 256):
                self._git('update-index', '--force-remove', '--', *excluded[start:start+256], env=env)
        # An ignored file can already be staged (including on an unborn
        # branch). Preserve tracking while snapshotting its disk content.
        if tracked is None:
            tracked = [os.fsdecode(p) for p in self._git('ls-files', '-z', env=user_env).stdout.split(b'\0') if p]
        force = [path for path in tracked if (self.root / path).is_file()
                 and not any(path == n or path.startswith(n + '/') for n in nested)]
        if force and lightweight:
            paths = b''.join(os.fsencode(path) + b'\0' for path in force)
            result = self._git(*add, '-f', '--pathspec-from-file=-', '--pathspec-file-nul',
                               env=env, input=paths, check=False)
            if not result.returncode:
                return tracked
            # Older Git versions have no way to pass all pathspecs on stdin.
            if result.returncode != 129 or b'pathspec-from-file' not in result.stderr:
                raise Error('GIT_ERROR', result.stderr.decode(errors='replace').strip())
        for start in range(0, len(force), 256):
            self._git(*add, '-f', '--', *force[start:start+256], env=env)
        return tracked

    def _observe_locked(self, base=None, *, include_status=None):
        if not self.enabled:
            raise Error('GIT_NOT_INITIALIZED', 'Initialize the project Git repository first')
        lightweight = include_status is False
        if lightweight:
            head, previous, base = self._observation_refs(base)
            ignored = []
        else:
            if base:
                base = self._resolve(base)
            info = self.inspect()
            head, ignored = info['head'], info['ignored']
            old = self._git('rev-parse', '--verify', OBSERVATIONS + 'latest', check=False)
            previous = old.stdout.decode().strip() if old.returncode == 0 else None
        nested = self._nested_repositories()
        git_dir = self.root / '.git'
        memo_path = git_dir / 'aiws-observation.json'
        user_index = self._user_index(git_dir) if not nested else None
        index_digest = hashlib.sha256(user_index).hexdigest() if user_index is not None else None
        memo = self._load_observation_cache(memo_path, previous) if index_digest and previous else None
        same_index = bool(memo and memo['user_index'] == index_digest)
        with tempfile.TemporaryDirectory(dir=git_dir, prefix='aiws-index-') as folder:
            index = Path(folder) / 'index'
            env = {'GIT_INDEX_FILE': str(index)}
            seed = self._observation_seed(index, env, head, memo if lightweight else None,
                                          index_digest is not None)
            tracked = memo['tracked'] if lightweight and same_index else None
            user_env = None
            if user_index is not None and tracked is None:
                # Pin ls-files to the exact user index we fingerprinted.
                copied = Path(folder) / 'user-index'
                if user_index:
                    copied.write_bytes(user_index)
                user_env = {'GIT_INDEX_FILE': str(copied)}
            tracked = self._stage_observation(env, nested, tracked, user_env, lightweight)
            # Always stage against a fresh HEAD index. Matching the resulting
            # index proves tree equality without relying on worktree mtimes.
            if index_digest and self._user_index(git_dir) != user_index:
                index_digest = None
                if lightweight:
                    # Git changed the user's index while we were staging.
                    # Repeat using its current tracked paths.
                    index.unlink()
                    self._observation_seed(index, env, head, None, False)
                    tracked = self._stage_observation(env, nested, None, None, lightweight)
                memo = None
            staged = hashlib.sha256(index.read_bytes()).hexdigest() if index_digest else None
            matches_memo = bool(memo and staged and staged == memo.get('snapshot_index'))
            old_tree = memo['tree'] if lightweight and memo else (
                self._git('rev-parse', previous + '^{tree}').stdout.decode().strip() if previous else None
            )
            tree = old_tree if lightweight and matches_memo else self._git('write-tree', env=env).stdout.decode().strip()
        if tree == old_tree:
            commit = previous
        else:
            author = {'GIT_AUTHOR_NAME': 'AIWS Snapshot', 'GIT_AUTHOR_EMAIL': 'snapshot@aiws.local',
                      'GIT_COMMITTER_NAME': 'AIWS Snapshot', 'GIT_COMMITTER_EMAIL': 'snapshot@aiws.local'}
            parent = previous or head
            args = ['commit-tree', tree] + (['-p', parent] if parent else []) + ['-m', 'AIWS project state snapshot']
            commit = self._git(*args, env=author).stdout.decode().strip()
            # Keep every returned observation available for reading confirmations.
            self._git('update-ref', OBSERVATIONS + commit, commit)
            self._git('update-ref', OBSERVATIONS + 'latest', commit)
        files = memo['files'] if lightweight and memo and tree == old_tree else self._files(commit)
        if index_digest and (not matches_memo or not same_index or memo.get('head') != head):
            try:
                # JSON's ASCII escapes preserve paths outside the filesystem encoding.
                memo = dict(user_index=index_digest, tracked=tracked, snapshot_index=staged,
                            tree=tree, commit=commit, files=files, head=head,
                            seed=base64.b64encode(seed).decode() if seed else None)
                atomic(memo_path, json.dumps(memo).encode())
            except OSError:
                pass
        changes = []
        if base and base != commit:
            tokens = self._git('diff', '--name-status', '-z', '-M', base, commit).stdout.split(b'\0')
            i = 0
            while i < len(tokens) and tokens[i]:
                code = tokens[i].decode(); i += 1
                old_path = None
                path = os.fsdecode(tokens[i]); i += 1
                if code.startswith(('R', 'C')):
                    old_path = path; path = os.fsdecode(tokens[i]); i += 1
                changes.append(dict(path=path, old_path=old_path, type=code[0]))
        elif not base:
            changes = [dict(path=p, old_path=None, type='A') for p in files]
        result = dict(commit=commit, ref=OBSERVATIONS + commit,
                      files=files, changes=changes, ignored=ignored, head=head,
                      unsupported_repositories=nested)
        if include_status:
            result['git_status'] = info
        return result

    def snapshot(self, checkpoint_id=None):
        with self.checkpoint_snapshot(checkpoint_id) as (result, _):
            return result

    @contextmanager
    def checkpoint_snapshot(self, checkpoint_id=None):
        """Yield the snapshot and whether this call created its ref, under the Git lock."""
        with self.w.lock('git:' + self.project['project_id']):
            result = self._observe_locked()
            name = checkpoint_id or uuid.uuid4().hex
            if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name):
                raise Error('INVALID_ARGUMENT', 'Invalid checkpoint identity')
            ref = 'refs/aiws/checkpoints/' + name
            commit = result['commit']
            prior = self._git('rev-parse', '--verify', ref, check=False)
            created = prior.returncode != 0
            if created:
                self._git('update-ref', '--no-deref', ref, commit, '0' * len(commit))
            elif prior.stdout.decode().strip() != commit:
                raise Error('CONFLICT', 'Checkpoint identity already refers to another version')
            yield {**result, 'ref': ref}, created

    def drop_checkpoint(self, ref, commit):
        """Delete the checkpoint ref only if it still points to this commit."""
        self._git('update-ref', '--no-deref', '-d', ref, commit, check=False)

    def file_oids(self, commit):
        return self._files(self._resolve(commit))

    def read_version(self, commit, path):
        commit = self._resolve(commit)
        if path not in self._files(commit):
            raise Error('NOT_FOUND', 'File not present in this Git version')
        return self._git('show', commit + ':' + path).stdout
