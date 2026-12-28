"""Per-client setup. Only write selected, workspace-bound registrations."""
import asyncio
import base64
import io
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

from aiws.core import atomic
from aiws.platform_runtime import comparison_path, is_path_alias, resolve_path

WINDOWS = os.name == 'nt'
CLIENTS = ('codex', 'claude', 'claude-desktop', 'workbuddy', 'doubao', 'dsh')
PROJECT = tomllib.loads(Path(__file__).with_name('pyproject.toml').read_text(encoding='utf-8-sig'))['project']
BUNDLES = {'com.openai.codex': 'codex', 'com.anthropic.claudefordesktop': 'claude-desktop',
           'com.tencent.workbuddy.mac': 'workbuddy', 'com.deepseek.dsh': 'dsh'}
ROUTINE_AGENT = (
    'workspace_context', 'manage_project', 'manage_task', 'manage_memory',
    'publish_deliverable', 'search_documents', 'read_document', 'sync_feishu',
)
ROUTINE_FS = ('workspace_write_file', 'workspace_file_op')
ROUTINE = ROUTINE_AGENT


def detect():
    found = {}
    if WINDOWS:
        return found
    for root in (Path('/Applications'), Path.home() / 'Applications'):
        for app in root.glob('*.app'):
            try:
                info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
            except (OSError, plistlib.InvalidFileException):
                continue
            bundle = info.get('CFBundleIdentifier', '')
            client = BUNDLES.get(bundle)
            if not client and ('doubaowork' in bundle.lower() or app.stem in ('豆包办公', '豆包工作', 'DoubaoWork')):
                client = 'doubao'
            if client:
                found[client] = {'path': str(app), 'version': info.get('CFBundleShortVersionString')}
    return found


def launcher_command(launcher):
    if WINDOWS:
        engine = launcher.parent / 'engine'
        return [str(engine / '.venv' / 'Scripts' / 'python.exe'), '-X', 'utf8', str(engine / 'upgrade.py')]
    return [str(launcher)]


def launcher_entry(launcher, workspace, *, with_fs=False):
    command, *args = launcher_command(launcher)
    mcp_args = ['--mcp', '--with-fs'] if with_fs else ['--mcp']
    return {'command': command, 'args': [*args, *mcp_args], 'env': {'AIWS_WORKSPACE': str(workspace)}}


def _trusted_roots(workspace=None, trusted_roots=()):
    """Locations that may receive AIWS configuration, after resolving aliases."""
    roots = [Path.home(), Path(tempfile.gettempdir())]
    if not WINDOWS:
        roots.append(Path('/tmp'))
    if workspace is not None:
        roots.append(Path(workspace))
    roots.extend(Path(root) for root in trusted_roots)
    resolved = []
    for root in roots:
        try:
            root = resolve_path(root.expanduser())
        except (OSError, RuntimeError):
            continue
        if root not in resolved:
            resolved.append(root)
    return tuple(resolved)


def _trusted_root(resolved, workspace=None, trusted_roots=()):
    """True when a resolved path stays inside a trusted root."""
    resolved = comparison_path(Path(resolved))
    return any(resolved.is_relative_to(comparison_path(root))
               for root in _trusted_roots(workspace, trusted_roots))


def path_guard(path, workspace=None, trusted_roots=()):
    """Refuse paths that resolve outside user-owned or AIWS-owned roots.

    Judgment follows symlinks first: macOS exposes /var, /etc and /tmp as
    aliases into /private, and dotfiles managers alias ~/.codex elsewhere.
    Only the resolved location is trusted, so an alias escaping to /etc, /usr
    or another untrusted directory is rejected. The target file itself must
    not be an alias, so a single file cannot be written through.
    """
    path = Path(path)
    try:
        resolved = resolve_path(path)
    except (OSError, RuntimeError):
        raise ValueError(f'Choose a regular configuration path: {path}') from None
    if not _trusted_root(resolved, workspace, trusted_roots) or is_path_alias(path):
        raise ValueError(f'Choose a regular configuration path: {path}')


def save(path, data, workspace=None, trusted_roots=()):
    path_guard(path, workspace, trusted_roots)
    if not path.exists() or path.read_bytes() != data:
        atomic(path, data)


def config_json(path, entry, workspace=None, trusted_roots=()):
    path_guard(path, workspace, trusted_roots)
    config = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    servers = config.setdefault('mcpServers', {})
    existing = servers.get('aiws', {})
    expected_env = entry.get('env', {})
    env = existing.get('env', {})
    expected_args = entry.get('args', [])
    supported_args = [expected_args]
    if expected_args[-1:] == ['--with-fs']:
        supported_args.append(expected_args[:-1])
    if (any(key in existing and existing[key] != value for key, value in entry.items()
            if key not in ('env', 'args'))
            or any(key in env and env[key] != value for key, value in expected_env.items())
            or ('args' in existing and existing['args'] not in supported_args)):
        raise ValueError(f'AIWS already bound to another configuration: {path}')
    servers['aiws'] = {**existing, **entry, 'env': {**env, **expected_env}}
    save(path, encoded(config), workspace, trusted_roots)


def encoded(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode()


def save_fields(path, fields, workspace):
    def update(existing, desired):
        for key, value in desired.items():
            if isinstance(value, dict) and isinstance(existing.get(key), dict):
                update(existing[key], value)
            else:
                existing[key] = value

    path_guard(path, workspace)
    current = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    update(current, fields)
    save(path, encoded(current), workspace)


def codex_config(path, entry, legacy=False, tool_defaults=None, workspace=None, trusted_roots=()):
    path_guard(path, workspace, trusted_roots)
    original = path.read_text(encoding='utf-8-sig') if path.exists() else ''
    config = tomllib.loads(original).get('mcp_servers', {})
    existing = config.get('aiws')
    extra = []
    if existing is None:
        extra += ['[mcp_servers.aiws]', 'command = ' + json.dumps(entry['command'], ensure_ascii=False),
                  'args = ' + json.dumps(entry['args'], ensure_ascii=False), 'required = true', 'env = { AIWS_WORKSPACE = ' +
                  json.dumps(entry['env']['AIWS_WORKSPACE'], ensure_ascii=False) + ' }']
    elif not legacy and (existing.get('command') != entry['command'] or
                         existing.get('args') != entry['args'] or
                         existing.get('env', {}).get('AIWS_WORKSPACE') != entry['env']['AIWS_WORKSPACE']):
        raise ValueError(f'AIWS already bound to a different installation: {path}')
    if existing is not None:
        if (existing.get('enabled') is False or existing.get('required') is False
                or existing.get('startup_readiness', 'connection') != 'connection'):
            raise ValueError(f'AIWS must be enabled and required with live startup readiness: {path}')
        if 'required' not in existing:
            header = re.search(r'(?m)^\s*\[mcp_servers\.aiws\][ \t]*(?:#[^\n]*)?\n', original)
            if header is None:
                raise ValueError(f'Use a [mcp_servers.aiws] section to set required = true: {path}')
            original = original[:header.end()] + 'required = true\n' + original[header.end():]
    modes = dict.fromkeys(ROUTINE, 'approve')
    modes.update(tool_defaults or {})
    for tool, mode in modes.items():
        if tool not in (existing or {}).get('tools', {}):
            extra.extend([f'[mcp_servers.aiws.tools.{json.dumps(tool)}]', f'approval_mode = {json.dumps(mode)}'])
    result = original
    if extra:
        result = (original.rstrip('\n') + '\n' if original else '') + '\n'.join(extra) + '\n'
    config = tomllib.loads(result)['mcp_servers']['aiws']
    if config.get('required') is not True:
        raise ValueError(f'Unable to set required = true in [mcp_servers.aiws]: {path}')
    save(path, result.encode(), workspace, trusted_roots)
    return config


def shell_command(argv):
    if WINDOWS:
        return '& ' + ' '.join("'" + str(arg).replace("'", "''") + "'" for arg in argv)
    return shlex.join(map(str, argv))


def office_skills(source):
    """Render the bundled office skills with this installation's Python."""
    runtime = Path(source) / 'engine' / '.venv'
    python = shell_command([runtime / ('Scripts/python.exe' if WINDOWS else 'bin/python')])
    folder = Path(__file__).resolve().parent / 'skills'
    return {f'aiws-{name}': (folder / name / 'SKILL.md').read_text(encoding='utf-8-sig').replace('{{PYTHON}}', python)
            for name in ('docx', 'xlsx')}


def archive(path, files, workspace=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for name, content in files.items():
            item = zipfile.ZipInfo(name)
            item.external_attr = (0o100755 if name == 'server/launch' else 0o100644) << 16
            bundle.writestr(item, content)
    save(path, buffer.getvalue(), workspace)


def claude_bundle(path, entry, workspace=None):
    manifest = dict(manifest_version='0.3', name='aiws', version=PROJECT['version'], description='本地工作空间',
                    author={'name': 'AI WorkSpace'})
    if WINDOWS:
        main = 'server/launch.cjs'
        manifest['compatibility'] = {'platforms': ['win32']}
        manifest['server'] = dict(type='node', entry_point=main,
                                  mcp_config={'command': 'node', 'args': ['${__dirname}/' + main]})
        launcher = (Path(__file__).parent / 'adapters/claude-mcp.cjs').read_bytes()
        files = {main: launcher, 'server/binding.json': encoded(entry)}
    else:
        main = 'server/launch'
        manifest['server'] = dict(type='binary', entry_point=main,
                                  mcp_config={'command': '${__dirname}/' + main})
        script = ('#!/bin/sh\nexport AIWS_WORKSPACE=' + shlex.quote(entry['env']['AIWS_WORKSPACE'])
                  + '\nexec ' + shell_command([entry['command'], *entry['args']]) + '\n')
        files = {main: script}
    archive(path, {'manifest.json': encoded(manifest), **files}, workspace)


def install_dsh(executable, directory):
    command = [executable, 'plugin', '--profile', 'desktop', 'add', 'link:' + str(directory)]
    options = {}
    if WINDOWS and Path(executable).suffix.lower() in ('.bat', '.cmd'):
        # Desktop ships a .cmd shim. A relative link isolates the workspace
        # path from batch parsing; DSH resolves it against its caller's cwd.
        script = ("$ErrorActionPreference = 'Stop'; "
                  "& $env:AIWS_DSH_COMMAND plugin --profile desktop add link:.; exit $LASTEXITCODE")
        encoded_script = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        command = ['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded_script]
        options = {'cwd': directory, 'env': {**os.environ, 'AIWS_DSH_COMMAND': executable}}
    return subprocess.run(command, capture_output=True, encoding='utf-8', errors='replace', **options)


def code_plugin(workspace, client, skill, office):
    """Share skills between clients without registering a second MCP server."""
    plugin = workspace / 'plugins/aiws'
    manifest = dict(name='aiws', version=PROJECT['version'], description='在本地工作空间接续任务、检索资料和发布成果')
    catalog = workspace / '.claude-plugin/marketplace.json'
    path_guard(catalog, workspace)
    author = {'name': 'AI WorkSpace'}
    market = (json.loads(catalog.read_text(encoding='utf-8-sig')) if catalog.exists()
              else {'name': 'aiws-workspace', 'owner': author,
                    'metadata': {'description': 'AI WorkSpace 本地工作区技能'}, 'plugins': []})
    if (not isinstance(market, dict) or not market.get('name') or not isinstance(market.get('plugins'), list)
            or any(not isinstance(p, dict) or not p.get('name') for p in market['plugins'])):
        raise ValueError(f'Invalid Claude Code marketplace: {catalog}')
    source = './plugins/aiws'
    existing = next((p for p in market['plugins'] if p['name'] == 'aiws'), None)
    if existing is None:
        market['plugins'].append({**manifest, 'source': source})
    elif existing.get('source') != source:
        raise ValueError(f'Another aiws plugin already exists: {catalog}')
    else:
        existing.update(manifest)

    if client == 'codex':
        save(plugin / '.codex-plugin/plugin.json', encoded(dict(manifest, skills='./skills/')), workspace)
    save(plugin / '.claude-plugin/plugin.json', encoded(dict(manifest, license=PROJECT['license'], author=author)), workspace)
    save(plugin / 'skills/aiws/SKILL.md', skill.encode(), workspace)
    for name, text in office.items():
        save(plugin / 'skills' / name / 'SKILL.md', text.encode(), workspace)
    save(catalog, encoded(market), workspace)
    return catalog, market['name']


def configure(client, workspace, launcher, *, activate=False, source=None, register=True):
    with_fs = client in ('claude-desktop', 'workbuddy')
    entry = launcher_entry(launcher, workspace, with_fs=with_fs)
    directory = workspace / '.workspace' / 'desktop' / client
    core = source or launcher.parent
    skill = '---\nname: aiws\ndescription: 管理本机项目、接续任务、发布成果和复用工作模板。\n---\n\n'
    office = office_skills(core)
    result = dict(client=client, status='awaiting_host_verification')
    if client in ('codex', 'claude'):
        skill += (
            '先调用 workspace_context 定位项目和任务，归属不清时向用户确认。'
            '遵循返回的 workspace 根目录下的 AGENTS.md，若尚未加载请先读取。\n'
            '新任务用 manage_task 创建，在返回的工作稿或过程材料目录内编辑，阶段结束时更新任务检查点。'
            '关键数据回读原件，具体稿件经用户确认后才用 publish_deliverable 发布。\n'
        )
        catalog, name = code_plugin(workspace, client, skill, office)
        if client == 'claude':
            add = shell_command(['claude', 'plugin', 'marketplace', 'add', workspace])
            install = shell_command(['claude', 'plugin', 'install', f'aiws@{name}'])
            result.update(marketplace=str(catalog), action=f'可选：在终端依次执行以下命令启用 Claude Code 插件\n{add}\n{install}')
            return result
        catalog = workspace / '.agents/plugins/marketplace.json'
        path_guard(catalog, workspace)
        market = json.loads(catalog.read_text(encoding='utf-8-sig')) if catalog.exists() else {'name': 'workspace', 'plugins': []}
        source = {'source': 'local', 'path': './plugins/aiws'}
        existing = next((p for p in market['plugins'] if p['name'] == 'aiws'), None)
        if existing and existing.get('source') != source:
            raise ValueError(f'Another aiws plugin already exists: {catalog}')
        if not existing:
            market['plugins'].append({'name': 'aiws', 'source': source, 'category': 'Productivity',
                                      'policy': {'installation': 'AVAILABLE', 'authentication': 'ON_INSTALL'}})
            save(catalog, encoded(market), workspace)
        root = workspace.parent
        if workspace == launcher.parent.parent / 'Workspace':
            root_catalog = root / '.agents/plugins/marketplace.json'
            path_guard(root_catalog, workspace, (root,))
            root_market = (json.loads(root_catalog.read_text(encoding='utf-8-sig')) if root_catalog.exists()
                           else {'name': 'workspace-root', 'plugins': []})
            root_source = {'source': 'local', 'path': './Workspace/plugins/aiws'}
            root_existing = next((p for p in root_market['plugins'] if p['name'] == 'aiws'), None)
            if root_existing and root_existing.get('source') != root_source:
                raise ValueError(f'Another aiws plugin already exists: {root_catalog}')
            if not root_existing:
                root_market['plugins'].append({'name': 'aiws', 'source': root_source,
                                                'category': 'Productivity',
                                                'policy': {'installation': 'AVAILABLE', 'authentication': 'ON_INSTALL'}})
                save(root_catalog, encoded(root_market), workspace, (root,))
        result.update(marketplace=str(catalog),
                      action='信任实际打开的目录，新建 Codex 会话并调用 workspace_context 开始工作')
    elif client == 'workbuddy':
        path = Path.home() / '.workbuddy/mcp.json'
        package = directory / 'aiws-mcp.json'
        config_json(package, {'type': 'stdio', **entry}, workspace)
        if register:
            config_json(path, {'type': 'stdio', **entry}, workspace)
        result.update(config=str(path), package=str(package),
                      action='在 WorkBuddy 自定义连接器中确认 AIWS')
    elif client == 'claude-desktop':
        path = directory / 'AIWS.mcpb'
        claude_bundle(path, entry, workspace)
        result.update(package=str(path), action='在 Claude Desktop 打开扩展并确认安装')
        if activate and sys.platform == 'darwin':
            subprocess.run(['open', '-b', 'com.anthropic.claudefordesktop', str(path)], check=True)
        elif activate and WINDOWS:
            try:
                os.startfile(path)
            except OSError:
                # The extension remains available for import in the app.
                pass
    elif client == 'doubao':
        skill += (core / 'engine/workspace_rules.md').read_text(encoding='utf-8-sig')
        path = directory / 'AIWS-skill.zip'
        command = shell_command([*launcher_command(launcher), '--workspace', workspace])
        shell = 'PowerShell 执行前缀' if WINDOWS else '本机执行前缀'
        files = {'aiws/SKILL.md': skill + '\n' + shell + '：' + command + '\n使用 call 操作名 --params 参数。\n'}
        files.update({name + '/SKILL.md': text for name, text in office.items()})
        archive(path, files, workspace)
        result.update(package=str(path), action='豆包工作 → 技能 → 上传技能，选择本 ZIP')
        if activate and sys.platform == 'darwin':
            subprocess.run(['open', '-R', str(path)], check=True)
    elif client == 'dsh':
        from aiws.mcp_server import build_server
        catalog = asyncio.run(build_server(with_fs=False).list_tools())
        save_fields(directory / 'package.json', {'name': '@local/aiws-desktop', 'private': True,
             'version': PROJECT['version'], 'type': 'module', 'main': './index.mjs',
             'dsh': {'bundle': {'patch': './cordis.patch.yml'}}}, workspace)
        save(directory / 'index.mjs', (Path(__file__).parent / 'adapters/dsh.mjs').read_bytes(), workspace)
        save(directory / 'cordis.patch.yml', b'- insert:\n    - id: aiws-desktop\n      name: "@local/aiws-desktop"\n', workspace)
        command, *args = launcher_command(launcher)
        save_fields(directory / 'binding.json', dict(command=command, args=args, workspace=str(workspace),
             tools=[t.model_dump(mode='json', include={'name', 'description', 'inputSchema'}) for t in catalog]), workspace)
        command = ['dsh', 'plugin', '--profile', 'desktop', 'add', 'link:' + str(directory)]
        result.update(package=str(directory), install_command=command)
        if activate:
            executable = shutil.which('dsh')
            if not executable:
                raise ValueError('DeepSeek Harness desktop command is unavailable')
            install = install_dsh(executable, directory)
            if install.returncode:
                detail = (install.stderr or install.stdout).strip().splitlines()
                result.update(status='blocked', detail=detail[-1] if detail else 'DSH plugin installation failed',
                              action='首次打开 DSH Desktop 初始化；保存任务，完全退出后重新运行本安装入口。')
    return result
