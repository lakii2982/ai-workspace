import asyncio
import importlib.util
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import tomllib
import zipfile

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import Implementation
from aiws.service import Service

engine = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('desktop_install', engine / 'desktop_install.py')
desktop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(desktop)


def test_clients_preserve_settings_and_office_binding(tmp_path, monkeypatch):
    home = tmp_path / 'employee'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    workspace = tmp_path / '资料 & docs'
    Service(workspace).call('init', {})
    launcher = engine.parent / ('aiws.cmd' if desktop.WINDOWS else 'aiws')
    entry = desktop.launcher_entry(launcher, workspace)
    config = workspace / '.codex/config.toml'
    config.parent.mkdir()
    config.write_text('[mcp_servers.other]\ncommand="existing"\n')
    desktop.codex_config(config, entry)
    before = config.read_bytes()
    desktop.codex_config(config, entry)
    servers = tomllib.loads(before.decode())['mcp_servers']
    assert before == config.read_bytes() and servers['other']
    assert {key: servers['aiws'][key] for key in entry} == entry
    with pytest.raises(ValueError, match='already bound'):
        desktop.codex_config(config, {**entry, 'command': 'different'})
    path = home / '.workbuddy/mcp.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"mcpServers":{"old":{"command":"existing"}}}')
    desktop.configure('workbuddy', workspace, launcher)
    servers = json.loads(path.read_text(encoding='utf-8'))['mcpServers']
    assert set(servers) == {'aiws', 'old'}
    assert servers['aiws'] == {'type': 'stdio', **entry}
    result = desktop.configure('claude-desktop', workspace, launcher)
    node = shutil.which('node')
    with zipfile.ZipFile(result['package']) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        extension = tmp_path / 'extension'
        archive.extractall(extension)
        server = str(extension / manifest['server']['entry_point'])
        if desktop.WINDOWS:
            assert manifest['compatibility']['platforms'] == ['win32']
            assert json.loads(archive.read('server/binding.json')) == entry
    if desktop.WINDOWS:
        params = StdioServerParameters(command=node, args=[server]) if node else StdioServerParameters(**entry)
    else:
        os.chmod(server, 0o755)
        params = StdioServerParameters(command=server)

    async def probe():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w, client_info=Implementation(name='test-client',version='1')) as session:
                await session.initialize()
                receipt = await session.call_tool('verify_desktop_binding', {})
                assert not receipt.isError, receipt.content
                payload = receipt.structuredContent or json.loads(receipt.content[0].text)
                assert payload['result']['workspace'] == str(workspace)
    asyncio.run(probe())
    assert Service(workspace).call('list_host_bindings', {})['items'][0]['client'] == 'test-client'
    skill = desktop.configure('doubao', workspace, launcher)
    with zipfile.ZipFile(skill['package']) as archive:
        text = archive.read('aiws/SKILL.md').decode()
        assert str(workspace) in text
        xlsx_skill = archive.read('aiws-xlsx/SKILL.md').decode()
        assert 'checkout_draft' in xlsx_skill and '{{PYTHON}}' not in xlsx_skill
        if desktop.WINDOWS:
            assert 'PowerShell' in text and entry['command'] in text
            assert entry['command'] in archive.read('aiws-docx/SKILL.md').decode()
        else:
            assert str(engine / '.venv/bin/python') in archive.read('aiws-docx/SKILL.md').decode()
    plugin = desktop.configure('dsh', workspace, launcher)
    binding = json.loads((Path(plugin['package']) / 'binding.json').read_bytes())
    assert binding['command'] == entry['command'] and binding['args'] == entry['args'][:-1]
    assert 'commit_draft' in {tool['name'] for tool in binding['tools']}
    if node:
        run = subprocess.run([node, '--input-type=module', '-e', """
            import {apply} from './index.mjs';
            const tools = new Map();
            apply({tools:{register(tool){tools.set(tool.name,tool)}}});
            const response=JSON.parse(await tools.get('aiws_list_jobs').execute({}, {signal:new AbortController().signal}));
            if (!response.ok) throw Error('DSH bridge did not return a job list');
        """], cwd=plugin['package'], encoding='utf-8', capture_output=True)
        assert run.returncode == 0, run.stderr


def test_windows_entry_passes_unicode_arguments_without_cmd(monkeypatch):
    monkeypatch.setattr(desktop, 'WINDOWS', True)
    root = PureWindowsPath(r'C:\AI WorkSpace\分支 & 资料')
    workspace = PureWindowsPath(r"C:\用户\O'Neil & 合同")
    entry = desktop.launcher_entry(root / 'aiws.cmd', workspace)
    assert entry['command'] == str(root / 'engine/.venv/Scripts/python.exe')
    assert entry['args'] == ['-X', 'utf8', str(root / 'engine/upgrade.py'), '--mcp']
    assert entry['env'] == {'AIWS_WORKSPACE': str(workspace)}
    assert desktop.shell_command([entry['command'], '--workspace', workspace]).endswith(
        r"'C:\用户\O''Neil & 合同'")
