import pytest

from aiws.core import Error, Workspace
from aiws.projects import Projects
from aiws.service import Service


def test_project_rename_rejects_duplicate_with_stale_project_cache(tmp_path):
    service = Service(tmp_path)
    service.call('init', {})
    first = service.call('create_project', {'name': '原项目'})
    second = service.call('create_project', {'name': '另一项目'})
    projects = Projects(Workspace(tmp_path))
    original = projects.get(first['project_id'])

    other = service.call('get_project', {'project_id': second['project_id']})
    service.call('update_project', dict(project_id=second['project_id'],
                                       expected_hash=other['state_hash'], patch={'name': 'Café'}))

    with pytest.raises(Error) as error:
        projects.update(first['project_id'], original['state_hash'], {'name': ' Cafe\u0301 '})
    assert error.value.code == 'CONFLICT'
    assert projects.get(first['project_id']) == original


@pytest.mark.parametrize('name', ['a/b', 'a\\b', '  ', '.', ' .. '])
def test_project_rename_rejects_invalid_names(tmp_path, name):
    service = Service(tmp_path)
    service.call('init', {})
    original = service.call('create_project', {'name': '原项目'})
    pid = original['project_id']
    current = service.call('get_project', {'project_id': pid})

    with pytest.raises(Error) as error:
        service.call('update_project', dict(project_id=pid, expected_hash=current['state_hash'],
                                            patch={'name': name}))
    assert error.value.code == 'INVALID_NAME'
    assert service.call('get_project', {'project_id': pid}) == current


def test_project_rename_normalizes_names_and_aliases_and_preserves_cas(tmp_path):
    service = Service(tmp_path)
    service.call('init', {})
    original = service.call('create_project', {'name': '原项目'})
    pid = original['project_id']
    current = service.call('get_project', {'project_id': pid})

    renamed = service.call('update_project', dict(
        project_id=pid, expected_hash=current['state_hash'],
        patch={'name': ' Cafe\u0301 ', 'aliases': [' Re\u0301f ', 'Réf', '新别名 ']}))
    assert renamed['name'] == 'Café'
    assert renamed['aliases'] == ['Réf', '新别名']
    assert renamed['path'] == original['path']

    listed = service.call('list_projects', {'query': 'Café'})
    assert [item['project_id'] for item in listed['items']] == [pid]
    for name in ('Café', 'Réf'):
        result = service.call('open_work', {'intent': '继续工作', 'project': name})
        assert result['reason'] == 'no_task'
        assert [item['project_id'] for item in result['projects']] == [pid]

    with pytest.raises(Error) as error:
        service.call('update_project', dict(project_id=pid, expected_hash=current['state_hash'],
                                            patch={'name': '过期改名'}))
    assert error.value.code == 'CONFLICT'
    assert service.call('get_project', {'project_id': pid})['name'] == 'Café'


def test_project_update_rejects_blank_normalized_alias(tmp_path):
    service = Service(tmp_path)
    service.call('init', {})
    project = service.call('create_project', {'name': '原项目'})
    pid = project['project_id']
    current = service.call('get_project', {'project_id': pid})

    with pytest.raises(Error) as error:
        service.call('update_project', dict(project_id=pid, expected_hash=current['state_hash'],
                                            patch={'aliases': ['有效别名', '  ']}))
    assert error.value.code == 'INVALID_ARGUMENT'
    assert service.call('get_project', {'project_id': pid}) == current


def test_project_metadata_update_preserves_rename_with_stale_cache(tmp_path):
    service = Service(tmp_path)
    service.call('init', {})
    project = service.call('create_project', {'name': '原项目'})
    pid = project['project_id']
    projects = Projects(Workspace(tmp_path))
    current = projects.get(pid)
    renamed = service.call('update_project', dict(
        project_id=pid, expected_hash=current['state_hash'], patch={'name': '新项目'}))

    updated = projects.update(pid, renamed['state_hash'], {'status_note': '说明'})

    assert updated['name'] == '新项目'
    assert updated['status_note'] == '说明'
