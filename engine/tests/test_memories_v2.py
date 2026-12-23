"""v2 memories: slug rules, storage locations, tolerant parsing, listing and templates."""
import io
import json
import os
import subprocess

import pytest

import aiws.memories as memories
from aiws.core import Error, Workspace
from aiws.tasks import Tasks
from aiws.memories import KINDS, Memories, parse_note


def make_workspace(tmp_path, *projects):
    w = Workspace(tmp_path / 'ws')
    w.init()
    with w.db().connect(write=True) as conn:
        for pid, name in projects:
            conn.execute(
                'INSERT INTO projects(project_id, name, name_key, path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)',
                (pid, name, name.casefold(), f'项目/{pid} {name}', '2026-01-01', '2026-01-01'),
            )
            (w.root / f'项目/{pid} {name}').mkdir(parents=True, exist_ok=True)
    return w


def code_of(exc_info):
    return exc_info.value.code


@pytest.fixture
def env(tmp_path):
    w = make_workspace(tmp_path, ('P-0001', '客户A'), ('P-0002', '客户B'))
    return w, Memories(w)


def test_kinds_contract():
    assert KINDS == ('fact', 'decision', 'preference', 'template')
    assert Memories.KINDS == KINDS


@pytest.mark.parametrize('name', ['', 'A', 'Upper', '-lead', '_lead', 'has space', 'a/b', '..', 'a.b', 'x' * 65, '报价\n', 'é'])
def test_invalid_slugs_rejected(env, name):
    _, m = env
    with pytest.raises(Error) as exc:
        m.save(name, 'content', project_id='P-0001')
    assert code_of(exc) == 'INVALID_ARGUMENT'
    with pytest.raises(Error) as exc:
        m.read(name, project_id='P-0001')
    assert code_of(exc) == 'INVALID_ARGUMENT'
    with pytest.raises(Error) as exc:
        m.delete(name, project_id='P-0001')
    assert code_of(exc) == 'INVALID_ARGUMENT'


@pytest.mark.parametrize('name', ['a', '0', '报价', '报价-规则_v2', 'x' * 64, '1abc'])
def test_valid_slugs_accepted(env, name):
    _, m = env
    assert m.save(name, 'body', project_id='P-0001')['name'] == name


def test_save_read_roundtrip_in_project_folder(env):
    w, m = env
    saved = m.save('报价规则', '# 报价规则\n\n默认含税。', kind='decision', summary='含税口径', source='会议纪要', project_id='P-0001')
    assert saved['path'] == '项目/P-0001 客户A/记忆/报价规则.md'
    assert saved['abs_path'] == str(w.root / saved['path'])
    assert len(saved['sha256']) == 64
    on_disk = (w.root / saved['path']).read_text(encoding='utf-8')
    assert on_disk.startswith('---\nkind: "decision"\n')
    read = m.read('报价规则', project_id='P-0001')
    assert read['kind'] == 'decision'
    assert read['summary'] == '含税口径'
    assert read['source'] == '会议纪要'
    assert read['content'].startswith('# 报价规则')
    assert read['updated']
    assert read['sha256'] == saved['sha256']
    # other project does not see it
    with pytest.raises(Error) as exc:
        m.read('报价规则', project_id='P-0002')
    assert code_of(exc) == 'NOT_FOUND'


def test_save_overwrites_and_leaves_no_temp_files(env):
    w, m = env
    m.save('note', 'first', project_id='P-0001')
    m.save('note', 'second', project_id='P-0001')
    assert m.read('note', project_id='P-0001')['content'] == 'second'
    assert m.context('P-0001')['memory_index'][0]['summary'] == 'second'
    folder = w.root / '项目/P-0001 客户A/记忆'
    assert {p.name for p in folder.iterdir()} == {'.history', 'note.md'}
    previous, = (folder / '.history').iterdir()
    assert previous.read_text(encoding='utf-8').endswith('first\n')


def test_save_infers_summary_from_first_heading(env):
    _, m = env
    saved = m.save('n', '\n\n## 交期说明\n正文', project_id='P-0001')
    assert saved['summary'] == '交期说明'
    long = m.save('long', 'x' * 500, project_id='P-0001')
    assert len(long['summary']) == 160


def test_save_validation(env):
    _, m = env
    for kwargs in (
        dict(content='', kind='fact'),
        dict(content='   \n', kind='fact'),
        dict(content='ok', kind='opinion'),
    ):
        with pytest.raises(Error) as exc:
            m.save('n', project_id='P-0001', **kwargs)
        assert code_of(exc) == 'INVALID_ARGUMENT'
    with pytest.raises(Error) as exc:
        m.save('n', 'ok', project_id='P-0001', scope='global')
    assert code_of(exc) == 'INVALID_ARGUMENT'


def test_unknown_project_is_not_found(env):
    _, m = env
    with pytest.raises(Error) as exc:
        m.save('n', 'ok', project_id='P-9999')
    assert (code_of(exc), exc.value.message) == ('NOT_FOUND', 'Unknown project')
    for call in (lambda: m.read('n', project_id='P-9999'), lambda: m.list('P-9999'), lambda: m.delete('n', project_id='P-9999')):
        with pytest.raises(Error) as exc:
            call()
        assert code_of(exc) == 'NOT_FOUND'


def test_project_scope_requires_project_unless_template(env):
    w, m = env
    with pytest.raises(Error) as exc:
        m.save('n', 'ok')
    assert code_of(exc) == 'INVALID_ARGUMENT'
    with pytest.raises(Error) as exc:
        m.list()
    assert code_of(exc) == 'INVALID_ARGUMENT'
    saved = m.save('周报', '# 周报模板', kind='template')
    assert saved['path'] == '模板/周报.md'
    assert (w.root / '模板/周报.md').is_file()
    assert m.list(kind='template')['total'] == 1


def test_workspace_scope_uses_memory_folder(env):
    w, m = env
    saved = m.save('team-rule', '全员规则', scope='workspace')
    assert saved['path'] == '记忆/team-rule.md'
    assert m.read('team-rule', scope='workspace')['kind'] == 'fact'
    assert [i['name'] for i in m.list(scope='workspace')['items']] == ['team-rule']
    # project_id is ignored in workspace scope
    assert m.read('team-rule', scope='workspace', project_id='P-0001')['path'] == '记忆/team-rule.md'
    deleted = m.delete('team-rule', scope='workspace')
    assert deleted['deleted'] and deleted['status'] == 'archived'
    assert m.list(scope='workspace')['total'] == 0
    assert (w.root / deleted['history_path']).read_bytes().endswith('全员规则\n'.encode())


def test_delete_and_missing(env):
    w, m = env
    m.save('gone', 'x', project_id='P-0001')
    result = m.delete('gone', project_id='P-0001')
    assert result['deleted'] and result['name'] == 'gone' and result['status'] == 'archived'
    assert result['path'] == '项目/P-0001 客户A/记忆/gone.md'
    assert (w.root / result['history_path']).is_file()
    assert m.read('gone', project_id='P-0001', include_archived=True)['content'] == 'x'
    with pytest.raises(Error) as exc:
        m.delete('gone', project_id='P-0001')
    assert code_of(exc) == 'NOT_FOUND'
    with pytest.raises(Error) as exc:
        m.read('gone', project_id='P-0001')
    assert code_of(exc) == 'NOT_FOUND'


# ------------------------------------------------------ human-edited notes
def put(w, rel, text, *, binary=None):
    path = w.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if binary is not None:
        path.write_bytes(binary)
    else:
        path.write_text(text, encoding='utf-8')
    return path


FOLDER = '项目/P-0001 客户A/记忆'


@pytest.mark.skipif(os.name == 'nt', reason='symlink creation needs privileges on Windows')
@pytest.mark.parametrize('alias_at', ['note', 'folder', 'project', 'templates'])
def test_memory_refuses_aliases_within_workspace(env, alias_at):
    w, m = env
    victim = put(w, '项目/P-0002 客户B/记忆/note.md', 'other project')
    requested = w.root / FOLDER
    kwargs = {'project_id': 'P-0001'}
    if alias_at == 'note':
        requested.mkdir()
        alias = requested / 'note.md'
        alias.symlink_to(victim)
    elif alias_at == 'folder':
        alias = requested
        alias.symlink_to(victim.parent, target_is_directory=True)
    elif alias_at == 'project':
        alias = requested.parent
        alias.rmdir()
        alias.symlink_to(victim.parent.parent, target_is_directory=True)
    else:
        alias = w.root / '模板'
        if alias.is_dir():
            alias.rmdir()
        alias.symlink_to(victim.parent, target_is_directory=True)
        kwargs = {'scope': 'workspace'}

    for operation in (lambda: m.save('note', 'overwrite', **kwargs),
                      lambda: m.delete('note', **kwargs),
                      lambda: m.read('note', **kwargs)):
        with pytest.raises(Error) as exc:
            operation()
        assert code_of(exc) == 'OUT_OF_ROOT'
    assert alias.is_symlink()
    assert victim.read_text(encoding='utf-8') == 'other project'
    if alias_at == 'note':
        assert m.list(**kwargs)['items'] == []
    else:
        with pytest.raises(Error) as exc:
            m.list(**kwargs)
        assert code_of(exc) == 'OUT_OF_ROOT'
    if alias_at == 'templates':
        with pytest.raises(Error) as exc:
            m.match_templates('other project')
        assert code_of(exc) == 'OUT_OF_ROOT'


@pytest.mark.skipif(os.name != 'nt', reason='junctions are specific to Windows')
def test_memory_save_and_delete_refuse_junction(env):
    w, m = env
    victim = put(w, '项目/P-0002 客户B/记忆/note.md', 'other project')
    alias = w.root / FOLDER
    subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(alias), str(victim.parent)], check=True)
    for operation in (lambda: m.save('note', 'overwrite', project_id='P-0001'),
                      lambda: m.delete('note', project_id='P-0001'),
                      lambda: m.read('note', project_id='P-0001')):
        with pytest.raises(Error) as exc:
            operation()
        assert code_of(exc) == 'OUT_OF_ROOT'
    assert victim.read_text(encoding='utf-8') == 'other project'


def test_note_without_frontmatter_is_readable_and_listed(env):
    w, m = env
    put(w, f'{FOLDER}/手写.md', '# 客户喜欢周五下午沟通\n\n- 不要打电话\n')
    note = m.read('手写', project_id='P-0001')
    assert note['kind'] == 'fact'
    assert note['summary'] == '客户喜欢周五下午沟通'
    assert note['content'].startswith('# 客户喜欢周五下午沟通')
    listed = m.list('P-0001')
    assert listed['total'] == 1
    assert listed['items'][0]['summary'] == '客户喜欢周五下午沟通'
    assert listed['items'][0]['updated']  # falls back to file mtime


def test_note_with_garbage_before_separator_never_errors(env):
    w, m = env
    put(w, f'{FOLDER}/杂乱.md', '随手记一句话\nkind decision???\n---\nsome: thing\n---\n后面的正文\n')
    note = m.read('杂乱', project_id='P-0001')
    assert note['kind'] == 'fact'
    assert note['summary'] == '随手记一句话'
    assert '后面的正文' in note['content']


def test_horizontal_rule_not_mistaken_for_frontmatter(env):
    w, m = env
    put(w, f'{FOLDER}/rule.md', '# 标题\n\n---\n\n正文 kind: decision\n')
    note = m.read('rule', project_id='P-0001')
    assert note['kind'] == 'fact'
    assert note['summary'] == '标题'


def test_unterminated_frontmatter_is_plain_body(env):
    w, m = env
    put(w, f'{FOLDER}/open.md', '---\nkind: decision\n没有结束符\n')
    note = m.read('open', project_id='P-0001')
    assert note['kind'] == 'fact'
    assert note['content'].startswith('---')


def test_unknown_kind_and_extra_fields_default_gracefully(env):
    w, m = env
    put(w, f'{FOLDER}/odd.md', '---\nkind: weird\nowner: 小王\nupdated: 2026-03-01T00:00:00+00:00\n---\n\n# 来自人工\n')
    note = m.read('odd', project_id='P-0001')
    assert note['kind'] == 'fact'
    assert note['summary'] == '来自人工'
    assert note['updated'] == '2026-03-01T00:00:00+00:00'
    assert note['source'] == ''


def test_crlf_bom_and_invalid_utf8_are_tolerated(env):
    w, m = env
    put(w, f'{FOLDER}/win.md', '', binary='\ufeff---\r\nkind: preference\r\nsummary: "带引号"\r\n---\r\n\r\n正文\r\n'.encode('utf-8'))
    note = m.read('win', project_id='P-0001')
    assert (note['kind'], note['summary'], note['content']) == ('preference', '带引号', '正文')
    put(w, f'{FOLDER}/bad.md', '', binary=b'# ok\n\xff\xfe broken')
    assert m.read('bad', project_id='P-0001')['summary'] == 'ok'


def test_empty_note_does_not_break_listing(env):
    w, m = env
    put(w, f'{FOLDER}/empty.md', '')
    note = m.read('empty', project_id='P-0001')
    assert (note['kind'], note['summary'], note['content']) == ('fact', '', '')
    assert m.list('P-0001')['total'] == 1


def test_save_over_human_note_has_no_hash_requirement(env):
    w, m = env
    put(w, f'{FOLDER}/edited.md', '人工写的')
    m.save('edited', 'agent 更新后的内容', project_id='P-0001')
    assert m.read('edited', project_id='P-0001')['content'] == 'agent 更新后的内容'


def test_parse_note_helper_never_raises():
    for text in ('', '---', '---\n---', '\ufeff', '\n\n---\n:::\n---\nbody', '---\nkind:\n---'):
        meta, body = parse_note(text)
        assert isinstance(meta, dict) and isinstance(body, str)


# ----------------------------------------------------------------- listing
def test_list_skips_v1_archive_index_and_hidden_files(env):
    w, m = env
    put(w, f'{FOLDER}/TIMELINE-archive.md', '# 旧时间线 v1')
    put(w, f'{FOLDER}/MEMORY.md', '# 旧索引')
    put(w, f'{FOLDER}/.hidden.md', 'x')
    put(w, f'{FOLDER}/~$lock.md', 'x')
    put(w, f'{FOLDER}/notes.txt', 'not markdown')
    put(w, f'{FOLDER}/Has Space.md', 'addressable by id')
    (w.root / f'{FOLDER}/条目').mkdir()
    put(w, f'{FOLDER}/real.md', '# 真正的记忆')
    result = m.list('P-0001')
    assert {i['name'] for i in result['items']} == {'real', 'Has Space'}
    assert result['total'] == 2


def test_list_empty_when_folder_missing(env):
    _, m = env
    assert m.list('P-0002') == {'items': [], 'total': 0, 'has_more': False, 'next_offset': None}


def test_list_item_shape_and_filters(env):
    _, m = env
    m.save('a-fact', '# 交期是三周', kind='fact', project_id='P-0001')
    m.save('b-decision', '# 选供应商甲', kind='decision', summary='供应商决定', project_id='P-0001')
    m.save('c-pref', 'Prefers email', kind='preference', project_id='P-0001')
    result = m.list('P-0001')
    assert result['total'] == 3
    assert set(result['items'][0]) == {
        'name', 'kind', 'summary', 'updated', 'source', 'path', 'abs_path',
        'id', 'scope', 'pinned', 'status', 'supersedes',
    }
    assert [i['name'] for i in m.list('P-0001', kind='decision')['items']] == ['b-decision']
    assert [i['name'] for i in m.list('P-0001', query='供应商')['items']] == ['b-decision']
    assert [i['name'] for i in m.list('P-0001', query='EMAIL')['items']] == ['c-pref']
    assert [i['name'] for i in m.list('P-0001', query='三周')['items']] == ['a-fact']  # matches body
    assert m.list('P-0001', query='不存在')['total'] == 0


def test_list_pagination_is_stable(env):
    _, m = env
    for i in range(5):
        m.save(f'n{i}', f'# note {i}', project_id='P-0001')
    first = m.list('P-0001', limit=2)
    assert (first['total'], len(first['items']), first['has_more'], first['next_offset']) == (5, 2, True, 2)
    second = m.list('P-0001', limit=2, offset=first['next_offset'])
    assert second['has_more'] is True and second['next_offset'] == 4
    third = m.list('P-0001', limit=2, offset=second['next_offset'])
    assert (len(third['items']), third['has_more'], third['next_offset']) == (1, False, None)
    names = [i['name'] for page in (first, second, third) for i in page['items']]
    assert sorted(names) == [f'n{i}' for i in range(5)] and len(set(names)) == 5


@pytest.mark.parametrize(
    'kwargs',
    [
        {'limit': 0},
        {'limit': 101},
        {'limit': True},
        {'limit': '5'},
        {'offset': -1},
        {'kind': 'bogus'},
        {'scope': 'global'},
        {'query': 5},
    ],
)
def test_list_validation(env, kwargs):
    _, m = env
    with pytest.raises(Error) as exc:
        m.list('P-0001', **kwargs)
    assert code_of(exc) == 'INVALID_ARGUMENT'


def test_context_index_reads_only_prefix_but_queries_search_full_body(env, monkeypatch):
    w, m = env
    saved = m.save('long', '正文' * 10000 + '末尾关键词', kind='decision', summary='摘要',
                   source='长来源' * 300, project_id='P-0001')
    data = (w.root / saved['path']).read_bytes()

    class Preview(io.BytesIO):
        def readline(self, *args):
            pytest.fail('read past generated L0 fields')

        def read(self, size=-1):
            assert size == 1024
            return super().read(size)

    with monkeypatch.context() as patch:
        patch.setattr(memories, 'open_shared_read', lambda path: Preview(data))
        patch.setattr(memories, 'read_shared_bytes', lambda path: pytest.fail('full read'))
        patch.setattr(memories, 'sha256_bytes', lambda raw: pytest.fail('hash'))
        item, = m.list_index('P-0001')
        assert item['kind'] == 'decision' and item['summary'] == '摘要'
        assert m.context('P-0001')['memory_index'][0]['summary'] == '摘要'
    assert m.list('P-0001', query='末尾关键词')['total'] == 1
    assert m.read('long', project_id='P-0001')['sha256'] == saved['sha256']


def test_list_index_is_compact_items(env):
    _, m = env
    m.save('x', '# one', project_id='P-0001')
    index = m.list_index('P-0001', limit=10)
    assert isinstance(index, list) and index[0]['name'] == 'x'
    assert 'content' not in index[0]
    assert m.list_index(scope='workspace') == []


# --------------------------------------------------------------- templates
def test_match_templates(env):
    w, m = env
    m.save('报价单模板', '# 报价单\n含税价、交期、有效期', kind='template', scope='workspace')
    m.save('weekly-report', '# Weekly report template', kind='template', scope='workspace')
    m.save('会议纪要', '# 会议纪要\n议题与决议', kind='template', scope='workspace')
    put(w, '模板/手写模板.md', '# 合同审阅清单\n逐条核对')  # human-made, no frontmatter
    assert [t['name'] for t in m.match_templates('客户报价')][:1] == ['报价单模板']
    assert m.match_templates('weekly')[0]['name'] == 'weekly-report'
    assert m.match_templates('WEEKLY REPORT')[0]['name'] == 'weekly-report'
    assert not m.match_templates('合同')
    put(w, '模板/手写模板.md', '---\nkind: template\n---\n# 合同审阅清单\n逐条核对')
    assert m.match_templates('合同')[0]['name'] == '手写模板'
    first = m.match_templates('报价')[0]
    assert set(first) == {'name', 'summary', 'path', 'abs_path'}
    assert first['path'] == '模板/报价单模板.md'
    assert first['abs_path'] == str(w.root / '模板/报价单模板.md')
    assert m.match_templates('完全无关的东西xyz') == []
    assert len(m.match_templates('', limit=2)) == 2
    assert len(m.match_templates('模板')) <= 3


def test_match_templates_default_limit_and_validation(env):
    _, m = env
    for i in range(6):
        m.save(f't{i}', f'# common 模板 {i}', kind='template', scope='workspace')
    assert len(m.match_templates('common')) == 3
    assert len(m.match_templates('common', limit=5)) == 5
    for bad in (0, 101, True):
        with pytest.raises(Error) as exc:
            m.match_templates('x', limit=bad)
        assert code_of(exc) == 'INVALID_ARGUMENT'


def test_match_templates_without_folder_is_empty(tmp_path):
    w = Workspace(tmp_path / 'fresh')
    w.init()
    assert Memories(w).match_templates('anything') == []


def test_workspace_dual_read_single_write_and_shadowing(env):
    w, m = env
    (w.root / '记忆').rmdir()  # existing v2 workspace
    old = put(w, '模板/policy.md', '---\nkind: decision\nowner: Ada\n---\n旧口径')
    raw = old.read_bytes()
    m.save('tpl', '旧口径', kind='template')
    assert [item['name'] for item in m.match_templates('旧口径')] == ['tpl']
    assert {n['id'] for n in m.list(scope='workspace')['items']} == {'模板/policy.md', '模板/tpl.md'}
    old_note = m.read('policy', scope='workspace')
    assert old_note['id'] == '模板/policy.md'
    context = Tasks(w).workspace_context()
    assert context['migration_hint'] and context['memory_index'][0]['id'] == old_note['id']
    assert not (w.root / '记忆').exists() and old.read_bytes() == raw
    with pytest.raises(Error, match='read-only'):
        m.save('policy', 'conflicting template', kind='template')
    new = m.save('policy', '新口径', scope='workspace', kind='decision', expected_hash=old_note['sha256'])
    assert new['path'] == '记忆/policy.md'
    assert b'owner: Ada' in (w.root / new['path']).read_bytes()
    assert m.read('policy', scope='workspace')['content'] == '新口径'
    assert m.list(scope='workspace', kind='decision')['total'] == 1
    m.delete('policy', scope='workspace')
    assert not m.list(scope='workspace', kind='decision')['items']
    assert old.read_bytes() == raw
    assert not m.context()['memory_index']
    assert m.read(old_note['id'], scope='workspace')['content'] == '旧口径'


def test_same_slug_template_and_memory_are_independent(env):
    _, m = env
    template = m.save('shared', 'original', kind='template')
    current = m.save('shared', 'new', scope='workspace')
    assert current['kind'] == 'fact' and current['path'] == '记忆/shared.md'
    assert m.read('shared', kind='template') == template
    assert m.read(template['id'], scope='workspace')['content'] == 'original'
    assert 'migration_hint' not in m.context()


def test_recursive_manual_ids_are_scoped_and_round_trip(env):
    w, m = env
    path = f'{FOLDER}/My Notes/README Draft.MD'
    put(w, path, '# original')
    for ignored in ('.history/old.md', 'My Notes/.hidden/file.md', '~$busy/file.md', 'My Notes/MEMORY.md'):
        put(w, f'{FOLDER}/{ignored}', 'ignore')
    item, = m.list('P-0001')['items']
    assert item['id'] == path
    assert m.read(item['id'], project_id='P-0001')['content'] == '# original'
    saved = m.save(item['id'], 'edit', project_id='P-0001')
    assert saved['id'] == path
    assert m.read(saved['id'], project_id='P-0001')['content'] == 'edit'
    for unsafe in (path, '/absolute.md', f'{FOLDER}/../other.md', f'{FOLDER}/.history/old.md',
                   f'{FOLDER}/my\\file.md', f'{FOLDER}/MEMORY.md', f'{FOLDER}//file.md'):
        pid = 'P-0002' if unsafe == path else 'P-0001'
        with pytest.raises(Error):
            m.read(unsafe, project_id=pid)
        with pytest.raises(Error):
            m.save(unsafe, 'bad', project_id=pid)
        with pytest.raises(Error):
            m.delete(unsafe, project_id=pid)


@pytest.mark.skipif(os.name == 'nt', reason='symlink creation needs privileges on Windows')
def test_nested_alias_and_history_alias_are_never_followed(env):
    w, m = env
    other = put(w, '记忆/other.md', 'private')
    saved = m.save('note', 'before', project_id='P-0001')
    for name in ('link', '.history'):
        (w.root / FOLDER / name).symlink_to(other.parent, target_is_directory=True)
    with pytest.raises(Error, match='symbolic'):
        m.read(f'{FOLDER}/link/other.md', project_id='P-0001')
    for operation in (lambda: m.save('note', 'after', project_id='P-0001'),
                      lambda: m.delete('note', project_id='P-0001')):
        with pytest.raises(Error, match='symbolic'):
            operation()
    assert m.read('note', project_id='P-0001') == saved
    assert m.list('P-0001')['total'] == 1 and list(other.parent.iterdir()) == [other]


def test_json_frontmatter_preserves_unknown_lines_and_optional_fields(env):
    w, m = env
    custom = '# comment\r\nOwner: "A: B"  # editor\r\n自定义:\r\n  kind: template\r\n  labels: [X, Y]\r\n'
    path = put(w, '记忆/policy.md', '', binary=('---\r\nkind: decision\r\n' + custom + '---\r\nbefore').encode())
    special = '  "# 标题: 中文"\\路径\n\t第二行  '
    refs = ['旧 规则.md', 'a"b\\c']
    saved = m.save('policy', 'after', scope='workspace', summary=special, source=special,
                   pinned=True, supersedes=refs)
    assert saved['summary'] == saved['source'] == special
    assert saved['supersedes'] == refs and saved['kind'] == 'decision'
    assert custom.encode() in path.read_bytes()
    assert ('summary: ' + json.dumps(special, ensure_ascii=False)).encode() in path.read_bytes()
    assert b'pinned: true' in path.read_bytes() and b'status: "active"' in path.read_bytes()
    updated = m.save(saved['id'], 'next', scope='workspace')
    assert updated['pinned'] and updated['supersedes'] == refs and updated['source'] == special
    assert custom.encode() in path.read_bytes()
    cleared = m.save('policy', 'end', scope='workspace', pinned=False, supersedes=[])
    assert not cleared['pinned'] and cleared['supersedes'] == []


def test_cas_history_archive_and_restore(env):
    w, m = env
    opts = {'scope': 'workspace'}
    before = m.save('note', 'old', **opts)
    path = w.root / before['path']
    old = path.read_bytes()
    after = m.save('note', 'new', expected_hash=before['sha256'], **opts)
    assert (w.root / after['history_path']).read_bytes() == old
    for operation in (lambda: m.save('note', 'stale', expected_hash=before['sha256'], **opts),
                      lambda: m.delete('note', expected_hash=before['sha256'], **opts)):
        with pytest.raises(Error, match=after['sha256']) as exc:
            operation()
        assert exc.value.code == 'CONFLICT'
    assert len(list((path.parent / '.history').iterdir())) == 1
    raw = path.read_bytes()
    deleted = m.delete('note', expected_hash=after['sha256'], **opts)
    assert (w.root / deleted['history_path']).read_bytes() == raw
    assert m.list(**opts)['total'] == 0
    archived, = m.list(include_archived=True, **opts)['items']
    assert archived['status'] == 'archived'
    restored = m.save(archived['id'], 'new', expected_hash=deleted['sha256'], status='active', **opts)
    assert restored['status'] == 'active' and m.list(**opts)['total'] == 1
    path.unlink()
    with pytest.raises(Error, match='missing'):
        m.save('note', 'gone', expected_hash=restored['sha256'], **opts)
    assert not path.exists()


@pytest.mark.parametrize('opts', [{'pinned': 1}, {'status': 'retired'}, {'supersedes': [42]},
                                  {'supersedes': 'note'}, {'expected_hash': 123}])
def test_optional_field_validation(env, opts):
    _, m = env
    with pytest.raises(Error) as exc:
        m.save('note', 'bad', scope='workspace', **opts)
    assert exc.value.code == 'INVALID_ARGUMENT'


def test_l0_priority_counts_and_json_budget(env):
    w, m = env
    for folder in ('记忆', FOLDER):
        for index in range(55):
            put(w, f'{folder}/fact-{index}.md', '---\nupdated: 2030\n---\n新事实')
        for name, kind, updated, pinned in (
            ('star', 'fact', '1995', True), ('early', 'decision', '2000', False),
            ('late', 'decision', '2001', False), ('pref', 'preference', '2025', False),
        ):
            put(w, f'{folder}/{name}.md', f'---\nkind: {kind}\nupdated: {updated}\n'
                f'pinned: {str(pinned).lower()}\nsummary: ' + '中文"\\' * 100 + '\n---\n正文')
        put(w, f'{folder}/hidden.md', '---\nsource: ' + 'x' * 1500 + '\nstatus: archived\npinned: true\n---\n正文')
    m.save('form', 'template', kind='template')
    m.save('retired', 'old template', kind='template', status='archived')
    result = Tasks(w).workspace_context(project='P-0001')
    brief = {key: value for key, value in result.items() if key.startswith('memory_')}
    assert len(json.dumps(brief, ensure_ascii=False, separators=(',', ':')).encode()) <= 1500
    rows = result['memory_index']
    assert all(set(row) == {'scope', 'kind', 'id', 'pinned', 'summary'} for row in rows)
    assert [row['scope'] for row in rows] == ['workspace'] * 3 + ['project'] * 5
    assert [row['id'].split('/')[-1] for row in rows[:7]] == [
        'star.md', 'late.md', 'early.md', 'star.md', 'late.md', 'early.md', 'pref.md']
    assert all(row['summary'] for row in rows)
    assert result['memory_counts'] == {scope: {'decision': 2, 'preference': 1, 'fact': 56}
                                       for scope in ('project', 'workspace')}
    assert result['memory_omitted_count'] == 110
    assert [row['name'] for row in result['templates']] == ['form']
    assert [item['name'] for item in m.match_templates('old template')] == ['form']
    assert not m.match_templates('retired')
