import asyncio
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib

from mcp.types import CallToolResult, TextContent
import pytest

from aiws.mcp_server import server as mcp_server
from desktop_install import configure, path_guard
from install_workspace import PREVIOUS_RULES, require_mcp_probe_success, save as save_config


def make_posix_installation(checkout, core, env):
    runtime = core / "engine" / ".venv" / "bin"
    runtime.mkdir(parents=True)
    for path in ("aiws", "install.sh", "WORKSPACE.md", "engine/workspace_rules.md", "engine/install_workspace.py", "engine/desktop_install.py", "engine/upgrade.py", "engine/skills/docx/SKILL.md", "engine/skills/xlsx/SKILL.md"):
        (core / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(checkout / path, core / path)

    # Reuse the test interpreter while exercising the real installer and launchers.
    python = runtime / "python"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    for name, module in (("aiws", "aiws"), ("aiws-mcp", "aiws.mcp_server_entry")):
        script = runtime / name
        script.write_text(
            "#!/bin/sh\n"
            f"export PYTHONPATH={shlex.quote(str(checkout / 'engine'))}\n"
            f'exec {shlex.quote(sys.executable)} -m {module} "$@"\n',
        )
        script.chmod(0o755)
    uv = runtime / "uv"
    uv.write_text('#!/bin/sh\ntest "$1" = pip\n')
    uv.chmod(0o755)
    env["PATH"] = f"{runtime}:{env['PATH']}"
    return core / "aiws", python


def make_windows_installation(checkout, core):
    shutil.copytree(checkout / "engine", core / "engine", ignore=shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache"))
    for name in ("WORKSPACE.md", "install.ps1", "install.cmd", "aiws.ps1", "aiws.cmd"):
        shutil.copy2(checkout / name, core / name)
    return core / "aiws.cmd", core / "engine" / ".venv" / "Scripts" / "python.exe"


def test_install_keeps_core_and_workspace_separate(tmp_path):
    checkout = Path(__file__).resolve().parents[2]
    root = tmp_path / "安装 根目录"
    core = root / "aiws_core"
    env = os.environ.copy()
    env.pop("AIWS_WORKSPACE", None)
    if sys.platform == "win32":
        launcher, python = make_windows_installation(checkout, core)
        install_command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", core / "install.ps1"]
        cli_command = [python, "-X", "utf8", core / "engine" / "upgrade.py"]
        server_command = str(python)
        server_args = ["-X", "utf8", str(core / "engine" / "upgrade.py"), "--mcp"]
        agent_flag = "-Agent"
    else:
        launcher, python = make_posix_installation(checkout, core, env)
        install_command = [core / "install.sh"]
        cli_command = [launcher]
        server_command = str(launcher)
        server_args = ["--mcp"]
        agent_flag = "--agent"

    def run(command, *args):
        result = subprocess.run([*command, *args], cwd=tmp_path, env=env, capture_output=True, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    default = root / "Workspace"
    install = run(install_command, agent_flag, "codex")
    assert install["core"] == str(core)
    assert install["workspace"] == str(default)
    assert install["launcher"] == str(launcher)
    assert install["doctor"] == "healthy" and install["mcp"] == "verified"
    assert "custom_rules" not in install
    assert install["clients"][0]["status"] == "awaiting_host_verification"
    assert install["clients"][0]["session_directories"] == [str(default), str(root)]
    assert "open_work" in (root / "AGENTS.md").read_text(encoding="utf-8")
    assert not install["clients"][0].get("custom_instructions")
    root_market = json.loads((root / ".agents/plugins/marketplace.json").read_text(encoding="utf-8"))
    assert root_market["plugins"] == [{"name": "aiws", "source": {"source": "local", "path": "./Workspace/plugins/aiws"}, "category": "Productivity", "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}}]
    config = tomllib.loads((default / ".codex" / "config.toml").read_text(encoding="utf-8"))
    server = {
        "command": server_command, "args": server_args, "env": {"AIWS_WORKSPACE": str(default)},
    }
    registered = config["mcp_servers"]["aiws"].copy()
    approvals = registered.pop("tools")
    registered_tools = {tool.name for tool in asyncio.run(mcp_server.list_tools())}
    excluded_tools = {"publish_file", "resolve_publication", "upgrade_core"}
    assert excluded_tools <= registered_tools
    assert approvals == {tool: {"approval_mode": "approve"} for tool in registered_tools - excluded_tools}
    assert registered == {**server, "required": True}
    root_config = root / ".codex" / "config.toml"
    assert tomllib.loads(root_config.read_text(encoding="utf-8"))["mcp_servers"]["aiws"] == {**registered, "tools": approvals}
    skill = (default / "plugins" / "aiws" / "skills" / "aiws" / "SKILL.md").read_text(encoding="utf-8")
    assert "AIWS 项目、任务和资料操作统一通过 MCP" in skill
    assert "先调用 `open_work` 概括本次意图" in skill
    assert "用户选定项目之前，不创建任务、不写文件" in skill
    assert "记忆/条目/" in skill
    docx_skill = (default / "plugins" / "aiws" / "skills" / "aiws-docx" / "SKILL.md").read_text(encoding="utf-8")
    assert str(python) in docx_skill and "{{PYTHON}}" not in docx_skill
    assert (default / "plugins" / "aiws" / "skills" / "aiws-xlsx" / "SKILL.md").is_file()
    rules = default / "AGENTS.md"
    assert "记忆/条目/" in rules.read_text(encoding="utf-8")
    assert "先调用 `open_work` 概括本次意图" in rules.read_text(encoding="utf-8")
    assert not (default / launcher.name).exists()
    assert not (core / ".workspace").exists()

    notes = default / "START.md"
    notes.write_text("Existing user notes\n")
    rules.write_text("Existing custom rules\n")
    config_path = default / ".codex" / "config.toml"
    original = config_path.read_text(encoding="utf-8")
    config_path.write_text(original.replace("required = true\n", "").split("[mcp_servers.aiws.tools.", 1)[0] + """
[mcp_servers.aiws.tools.resume_job]
approval_mode = "prompt"

[mcp_servers.other]
command = "existing"
""", encoding="utf-8")
    root_config.unlink()
    run(cli_command, "project", "create", "--name", "默认数据")
    (root / "AGENTS.md").write_text("Existing root rules\n")
    repeated=run(install_command, agent_flag, "codex")
    assert repeated["clients"][0]["custom_instructions"] == [str(default),str(root)]
    assert (root / "AGENTS.md").read_text()=="Existing root rules\n"
    assert notes.read_text() == "Existing user notes\n"
    assert rules.read_text() == "Existing custom rules\n"
    assert [entry["path"] for entry in repeated["custom_rules"]] == [str(rules)]
    assert "条目记忆" in repeated["custom_rules"][0]["action"]
    assert "workspace_rules.md" in repeated["custom_rules"][0]["action"]
    upgraded = tomllib.loads(config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert upgraded["other"] == {"command": "existing"}
    assert upgraded["aiws"]["tools"] == {**approvals, "resume_job": {"approval_mode": "prompt"}}
    assert upgraded["aiws"]["required"] is True
    assert tomllib.loads(root_config.read_text(encoding="utf-8"))["mcp_servers"]["aiws"] == upgraded["aiws"]
    assert json.loads((root / ".agents/plugins/marketplace.json").read_text(encoding="utf-8")) == root_market

    custom = root / "另外一个工作空间"
    install = run(install_command, str(custom), agent_flag, "claude")
    assert install["workspace"] == str(custom)
    config = json.loads((custom / ".mcp.json").read_text(encoding="utf-8"))
    server["env"] = {"AIWS_WORKSPACE": str(custom)}
    assert config["mcpServers"]["aiws"] == {"type": "stdio", **server}
    claude_docx = (custom / ".claude" / "skills" / "aiws-docx" / "SKILL.md").read_text(encoding="utf-8")
    assert str(python) in claude_docx and "{{PYTHON}}" not in claude_docx
    assert (custom / ".claude" / "skills" / "aiws-xlsx" / "SKILL.md").is_file()
    assert len(run(cli_command, "project", "list")["result"]["items"]) == 1
    assert run(cli_command, "--workspace", str(custom), "project", "list")["result"]["items"] == []


def test_known_workspace_rules_version_is_eligible_for_upgrade():
    assert "5c15bbe2d0d763e6706e0c5d0ab6c0717fefd1fcec3076b7e647c60565348e24" in PREVIOUS_RULES
    assert "441c79f9f7cbb9c2ea5acee97b5c4cbaa35820ccd2d53160afb084f5a091fbdc" in PREVIOUS_RULES
    assert "f7fe38b67f8f2133e25f9b9ab39ca8987e5f38aabd29742de9d23084f6874832" in PREVIOUS_RULES
    assert "44848b50cf0403a4f9e0bb061ada4c5f9aaa08dff8c3d6a3e5c8cdf9180f345c" in PREVIOUS_RULES


def test_mcp_probe_preserves_core_error_details():
    failure = {"ok": False, "error": {"code": "ENTRY_UNAVAILABLE", "message": "Warm core worker stopped"}}
    text = TextContent(type="text", text=json.dumps(failure))
    for response in (
        CallToolResult(content=[], structuredContent=failure),
        CallToolResult(content=[text], isError=True),
    ):
        with pytest.raises(ValueError, match="MCP list_projects failed: ENTRY_UNAVAILABLE: Warm core worker stopped"):
            require_mcp_probe_success(response)

    response = CallToolResult(content=[TextContent(type="text", text="Connection closed")], isError=True)
    with pytest.raises(ValueError, match="MCP list_projects failed: Connection closed"):
        require_mcp_probe_success(response)


@pytest.fixture
def guard_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def make_test_symlink(link, target, *, target_is_directory=False):
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        # Windows can deny unprivileged symlinks or report an unsupported filesystem.
        if os.name == "nt" and (
            isinstance(exc, NotImplementedError) or getattr(exc, "winerror", None) in {1, 50, 1314}
        ):
            pytest.skip(f"Windows symlink creation unavailable: {exc}")
        raise


def test_path_guard_allows_symlinked_alias_under_workspace(tmp_path, guard_home):
    workspace = tmp_path / "workspace"
    real = workspace / "dotfiles" / "codex"
    real.mkdir(parents=True)
    alias = workspace / ".codex"
    make_test_symlink(alias, real, target_is_directory=True)

    path_guard(alias / "config.toml", workspace=workspace)


def test_path_guard_rejects_symlink_escaping_trusted_roots(tmp_path, guard_home):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # A sibling of the workspace may still be trusted via the system temp root.
    outside = Path(tmp_path.anchor)
    escape = workspace / "outside-alias"
    make_test_symlink(escape, outside, target_is_directory=True)
    assert escape.resolve(strict=True) == outside.resolve(strict=True)

    with pytest.raises(ValueError, match="regular configuration path"):
        path_guard(escape / "aiws-path-guard.toml", workspace=workspace)


def test_path_guard_rejects_symlinked_target_file(guard_home):
    real = guard_home / "real.toml"
    real.write_text("existing\n", encoding="utf-8")
    link = guard_home / ".codex-config.toml"
    make_test_symlink(link, real)

    with pytest.raises(ValueError, match="regular configuration path"):
        path_guard(link)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junctions")
def test_path_guard_rejects_terminal_junction(guard_home):
    from _winapi import CreateJunction

    real = guard_home / "dotfiles"
    real.mkdir()
    junction = guard_home / ".codex"
    CreateJunction(str(real), str(junction))
    assert junction.resolve(strict=True) == real.resolve(strict=True)
    path_guard(junction / "config.toml")

    with pytest.raises(ValueError, match="regular configuration path"):
        path_guard(junction)


def test_install_workspace_save_writes_through_dotfiles_symlink(tmp_path, guard_home, monkeypatch):
    system_temp = tmp_path / "system-temp"
    dotfiles = system_temp / "dotfiles" / "codex"
    dotfiles.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(system_temp))
    make_test_symlink(guard_home / ".codex", dotfiles, target_is_directory=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    save_config(guard_home / ".codex" / "config.toml", b'[mcp_servers.aiws]\n', workspace=workspace)

    assert (dotfiles / "config.toml").read_bytes() == b'[mcp_servers.aiws]\n'


@pytest.mark.parametrize("under_workspace", [True, False], ids=["workspace", "install-root"])
def test_codex_rejects_symlinked_marketplace_before_reading(tmp_path, under_workspace):
    workspace = tmp_path / "Workspace"
    launcher = tmp_path / "aiws_core" / ("aiws.cmd" if os.name == "nt" else "aiws")
    source = Path(__file__).resolve().parents[2]
    root = workspace if under_workspace else tmp_path
    catalog = root / ".agents" / "plugins" / "marketplace.json"
    catalog.parent.mkdir(parents=True)
    real = root / "catalog.json"
    real.write_text("invalid JSON\n", encoding="utf-8")
    make_test_symlink(catalog, real)

    with pytest.raises(ValueError, match="regular configuration path"):
        configure("codex", workspace, launcher, source=source)


def test_path_guard_accepts_plain_and_system_temp_paths(tmp_path):
    plain = tmp_path / "plain" / "config.toml"
    plain.parent.mkdir()
    path_guard(plain)
    save_config(plain, b"ok\n")
    assert plain.read_bytes() == b"ok\n"

    # The system temp path passes the /var symlink on macOS, and /tmp is an
    # alias for /private/tmp; neither prefix is itself a reason to reject.
    path_guard(Path(tempfile.gettempdir()) / "aiws-path-guard.toml")
    if os.name != "nt":
        path_guard(Path("/tmp") / "aiws-path-guard.toml")
