import hashlib

from aiws.core import digest, put_json
from aiws.service import Service


def test_read_oldest_sent_version_beyond_first_page(tmp_path, monkeypatch):
    call = Service(tmp_path).call
    call('init', {})
    project_id = call('create_project', {'name': '报价'})['project_id']
    scope = dict(project_ids=[project_id], include_company=False, include_professional=False, topic_ids=[])
    jid = call('create_job', dict(title='报价', goal='核准报价', scope=scope))['job_id']
    args = dict(jid=jid, project_id=project_id)
    name = '报价.txt'
    content = '已发送的报价'
    source_hash = hashlib.sha256(content.encode()).hexdigest()
    draft = call('write_work_file', dict(**args, name=name, content=content))
    published = call('publish_file', dict(**args, source=draft['path'], source_hash=source_hash,
                                         name=name, confirm=True))
    sent = call('record_sent', dict(**args, name=name, source_hash=source_hash))
    folder = tmp_path / '.workspace' / 'sent' / project_id / jid
    (folder / f"{sent['sent_id']}.json").unlink()
    put_json(folder / 'archive' / 'first.json', {**sent, 'recorded_at': '2026-01-01T00:00:00+00:00'})
    for index in range(1, 120):
        sent_id = f'{index:032x}'
        put_json(folder / f'{sent_id}.json', {
            **sent, 'sent_id': sent_id, 'channel': f'渠道 {index}', 'recorded_at': '2026-01-02T00:00:00+00:00',
        })

    hashed = []

    def track_digest(path):
        hashed.append(path)
        return digest(path)

    monkeypatch.setattr('aiws.desk.digest', track_digest)
    version = call('read_sent_version', dict(project_id=project_id, sent_id=sent['sent_id']))
    assert version == dict(state='current', path=published['path'], hash=source_hash,
                           content_hex=content.encode().hex(), encoding='hex')
    assert hashed == [tmp_path / published['path']]
