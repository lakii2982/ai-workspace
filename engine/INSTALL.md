# 安装与初始化（v2）

## 给本地 Agent 的执行指南

用户把仓库链接交给你并要求安装时，在本机终端按以下顺序执行：

1. 检查 `git --version` 和 `uv --version`。缺 uv 时参考 [uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/)。
2. 选定安装根目录（默认 `$HOME/AI WorkSpace`），克隆 `https://github.com/lakii2982/ai-workspace.git` 到 `aiws_core/`。
3. 在安装根目录执行安装命令（安装器自动配置 Python 3.12 依赖、`init`、`doctor` 与 MCP 探针）：
   - Windows PowerShell：`.\aiws_core\install.cmd -Agent codex`
   - macOS / Linux：`./aiws_core/install.sh --agent codex`
   - 客户端可选 `codex`、`claude`（Claude Code）、`claude-desktop`、`workbuddy`、`doubao`、`dsh`、`cli`（多选用逗号分隔）。
   - 指定既有或自定义数据目录：`./aiws_core/install.sh "<数据目录>" --agent codex`（若该目录为 v1 工作区，安装器会自动完成一次性强制升级迁移）。
4. 向用户报告安装输出中的 `workspace`、`doctor`、`mcp` 状态，以及后续可在会话中直接发给 Agent 的第一句需求。

## 客户端配置差异（零冲突分层）

- **Codex / Claude Code / DSH / 豆包**：本机拥有完整文件读写与终端工具，安装器默认仅暴露 **8 个纯领域 MCP 工具**，无通用文件读写工具冲突。
  - Codex 写入 `.codex/config.toml` 并配置 `plugins/aiws` 技能插件（含 `aiws-docx` / `aiws-xlsx`）；
  - Claude Code 写入 `.mcp.json`、`CLAUDE.md` 与 `.claude/skills/`。
- **Claude Desktop / WorkBuddy**：无宿主机文件系统访问权限，安装器自动为 MCP 入口附加 `--with-fs`，额外提供 `workspace_write_file` 与 `workspace_file_op`。
- 路径守卫仅允许将配置文件写入用户目录、系统临时目录或当前工作空间内，拒绝将配置写入符号链接或 junction。

- **多智能体常驻共享（如 OpenClaw）**：避免每个会话拉起独立 stdio 进程，可通过 `./aiws_core/aiws --mcp --transport streamable-http --host 127.0.0.1 --port <port>` 启动单个常驻无状态 HTTP MCP 服务，在客户端配置 `streamable-http` URL（`http://127.0.0.1:<port>/mcp`）。通过 `./aiws_core/aiws upgrade` 升级后重启常驻进程即可无缝切换到最新 `stable` 版本。

## 开发与验证

```sh
./install.sh            # 初始化 engine/.venv 与同级测试 Workspace
make bootstrap          # 安装 Git hooks
make check              # ruff lint + 全量 pytest
make verify-install     # 临时目录真实安装与 MCP/CLI 冒烟验证
```

Windows 验证命令：
- 测试：`.\engine\.venv\Scripts\python.exe -X utf8 -m pytest engine/tests -q`
- 安装冒烟：`.\engine\.venv\Scripts\python.exe scripts/verify-install-windows.py`
