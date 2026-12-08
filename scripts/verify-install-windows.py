"""Install with Windows PowerShell, then operate the same workspace via CLI and MCP."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def run_json(command):
    run = subprocess.run(command, stdout=subprocess.PIPE)
    if run.returncode:
        raise RuntimeError(f'{command[0]} exited {run.returncode}: {run.stdout.decode("utf-8", errors="replace")}')
    return json.loads(run.stdout)


async def probe_registration(workspace, project_id):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = json.loads((workspace / '.mcp.json').read_bytes())
    entry = config['mcpServers']['aiws']
    params = StdioServerParameters(command=entry['command'], args=entry['args'], env=entry['env'])
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            for tool, args in (('workspace_context', {}), ('manage_project', {'action': 'list'})):
                response = await session.call_tool(tool, args)
                assert not response.isError, response.content
                value = response.structuredContent or json.loads(response.content[0].text)
                assert value['ok'], value
                if tool == 'workspace_context':
                    assert workspace.samefile(value['result']['workspace']), value
                else:
                    assert [item['project_id'] for item in value['result']['items']] == [project_id]


def smoke():
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as stage:
        workspace = Path(stage) / '采购 资料'
        report = run_json(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                           '-File', root / 'engine/setup-desktop.ps1', '-Workspace', workspace,
                           '-Agent', 'codex,claude'])
        assert report['ok'] and report['doctor'] == 'healthy' and report['mcp'] == 'verified', report
        cli = [root / 'aiws.cmd', '--workspace', workspace]
        assert run_json([*cli, 'doctor'])['result']['healthy']
        project = run_json([*cli, 'project', 'create', '--name', '采购项目'])['result']
        assert project['name'] == '采购项目', project
        if os.environ.get('AIWS_UPGRADE_SHA'):
            upgrade = run_json([*cli, 'upgrade'])['result']
            assert upgrade['phase'] == 'complete' and upgrade['target'] == os.environ['AIWS_UPGRADE_SHA'], upgrade
            assert upgrade['archive_sha256'] and Path(upgrade['backup']['path']).is_file()
            assert run_json([*cli, 'upgrade'])['result']['phase'] == 'current'
        python = root / 'engine/.venv/Scripts/python.exe'
        subprocess.run([python, '-X', 'utf8', __file__, workspace, project['project_id']], check=True)
        print('Verified Windows PowerShell install, CLI and registered MCP workspace.')


if __name__ == '__main__':
    if len(sys.argv) == 3:
        asyncio.run(asyncio.wait_for(probe_registration(Path(sys.argv[1]), sys.argv[2]), timeout=60))
    else:
        smoke()
