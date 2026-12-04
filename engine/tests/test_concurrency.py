import multiprocessing as mp

import pytest

from aiws.core import Error, Workspace
from aiws.jobs import Artifacts, Jobs


def writer(root, jid, paths, content, ready, start, results):
    artifacts = Artifacts(Workspace(root))
    ready.put(True)
    if not start.wait(20):
        raise TimeoutError('writer did not receive start signal')
    replies = []
    for path in paths:
        try:
            replies.append(('saved', artifacts.save(jid, path, content)['path']))
        except Error as error:
            replies.append((error.code, f'{path}: {error.message} ({error.__cause__!r})'))
            break
    results.put(replies)


def race(root, jid, path_groups):
    ctx = mp.get_context('spawn')
    ready, start, results = ctx.Queue(), ctx.Event(), ctx.Queue()
    processes = [ctx.Process(target=writer, args=(root, jid, paths, str(i).encode(), ready, start, results))
                 for i, paths in enumerate(path_groups)]
    for process in processes:
        process.start()
    try:
        for _ in processes:
            ready.get(timeout=20)
        start.set()
        replies = []
        for _ in processes:
            replies.extend(results.get(timeout=45))
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
        return replies
    finally:
        start.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        ready.close()
        results.close()


def test_real_processes(tmp_path):
    w = Workspace(tmp_path)
    w.init()
    project = w.project_create('并发')
    scope = {'include_company': True, 'include_professional': False,
             'project_ids': [project['project_id']], 'topic_ids': []}
    jid = Jobs(w).create('并发', '保护成果', scope)['job_id']
    base = project['path'] + '/工作/' + jid + '/'

    separate = [[base + f'{prefix}{i}.txt' for i in range(8)] for prefix in ('a', 'b')]
    replies = race(str(tmp_path), jid, separate)
    assert sorted(replies) == sorted(('saved', path) for paths in separate for path in paths), replies
    for i, paths in enumerate(separate):
        assert all((w.root / path).read_text() == str(i) for path in paths)

    shared = base + 'shared.txt'
    replies = race(str(tmp_path), jid, [[shared], [shared]])
    assert sorted(code for code, _ in replies) == ['CONFLICT', 'saved'], replies
    with pytest.raises(Error) as failure:
        Artifacts(w).save(jid, '公司知识/公司档案/制度.txt', b'draft')
    assert failure.value.code == 'CONFIRMATION_REQUIRED'
    assert {item['path'] for item in Jobs(w).get(jid)['artifacts']} == set(separate[0] + separate[1] + [shared])
    assert list(w.path('.workspace/history/conflicts').rglob('*'))
