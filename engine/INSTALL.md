# 安装与初始化（v2）

## 给本地 Agent 的执行指南

用户把仓库链接交给你并要求安装时，在本机终端按以下顺序执行：

1. 检查 `git --version` 和 `uv --version`。缺 uv 时参考 [uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/)。
2. 选定安装根目录（默认 `$HOME/AI WorkSpace`），在该目录执行 `git clone --branch stable https://github.com/lakii2982/ai-workspace.git aiws_core` 克隆稳定版。
3. 在安装根目录执行安装命令（安装器自动配置 Python 3.12 依赖、`init`、`doctor` 与 MCP 探针）：
   - Windows PowerShell：`.\aiws_core\install.cmd -Agent codex`
   - Windows 图形安装器可双击 `aiws_core\engine\setup-desktop.cmd`，按需勾选 Claude Code 或 Claude Desktop。
   - macOS / Linux：`./aiws_core/install.sh --agent codex`
   - 客户端可选 `codex`、`claude`（Claude Code）、`claude-desktop`、`workbuddy`、`doubao`、`dsh`、`cli`（多选用逗号分隔）。
   - 指定既有或自定义数据目录：`./aiws_core/install.sh "<数据目录>" --agent codex`（若该目录为 v1 工作区，安装器会自动完成一次性强制升级迁移）。
4. 向用户报告安装输出中的 `workspace`、`doctor`、`mcp` 状态，以及后续可在会话中直接发给 Agent 的第一句需求。

## 客户端配置差异（零冲突分层）

- **Codex / Claude Code / DSH / 豆包**：本机拥有完整文件读写与终端工具，安装器默认仅暴露 **8 个纯领域 MCP 工具**，无通用文件读写工具冲突。
  - Codex 写入 `.codex/config.toml` 并配置 `plugins/aiws` 技能插件（含 `aiws-docx` / `aiws-xlsx`）；
  - Claude Code 写入 `.mcp.json`、`CLAUDE.md` 与 `.claude/skills/`。默认布局下，从安装根目录或其下的 `Workspace/` 打开会话，MCP 都绑定同一个 `Workspace/`。首次使用时按 Claude Code 提示批准项目 MCP。已有的其他 MCP 服务和自定义入口文档会保留。自定义布局仅配置数据目录。
- **Claude Desktop / WorkBuddy**：无宿主机文件系统访问权限，安装器自动为 MCP 入口附加 `--with-fs`，额外提供 `workspace_write_file` 与 `workspace_file_op`。
- 路径守卫仅允许将配置文件写入用户目录、系统临时目录、当前工作空间或默认布局的安装根目录内，拒绝将配置写入符号链接或 junction。

## Orca 多 Bot 共用工作区

在 Orca 中收起全局 `aiws` 入口，为每个 Bot 单独配置 stdio 服务。都使用安装根下的稳定启动器 `aiws_core/aiws` 和同一个工作区，每个 Bot 指向自己的 `bot.json`。在参数文本框里保留路径两侧的内层双引号，避免带空格的路径被拆开。例如：

```sh
"/Users/example/AI WorkSpace/aiws_core/aiws" --workspace "/Users/example/AI WorkSpace/Workspace" --mcp --actor-file "/Users/example/Orca Bots/sales/bot.json"
```

分别调用 `workspace_context`，核对 `workspace` 相同、`current_actor.id` 各自正确。不要把服务指向 `.aiws-releases/` 下的具体版本。升级单独执行 `aiws upgrade`，不带身份参数。

## OpenClaw 多 Agent 接入

多个 Agent 共用同一工作区和权限时，可启动一个常驻进程，在各客户端配置 Streamable HTTP 地址 `http://127.0.0.1:18761/mcp`。升级后重启常驻进程。不同工作区或权限边界请分开运行，分配不同端口和令牌。

```sh
./aiws_core/aiws --mcp --transport streamable-http --host 127.0.0.1 --port 18761
```

默认回环地址无需令牌。监听非回环地址（包括 `0.0.0.0` 和 `::`）时，启动前必须设置 `AIWS_MCP_AUTH_TOKEN`，也支持 `--auth-token`。优先通过宿主注入环境变量，避免令牌出现在命令行。设置后所有请求都须携带 `Authorization: Bearer <token>`。跨机器访问请限制访问来源并通过 HTTPS 反向代理或安全隧道连接，服务本身仅提供 HTTP。持有同一令牌的客户端共享该服务的全部工具权限。

如果保留 stdio，建议按以下顺序控制进程数量。

1. 在支持该选项的 OpenClaw 版本中，将 `mcp.sessionIdleTtlMs` 设为 `1800000`（30 分钟），合并到已有配置并保留其他字段。在 [#75 的 OpenClaw 2026.10.10 环境](https://github.com/lakii2982/ai-workspace/issues/75) 中，未设置或设为 `0` 时不会按闲置时间回收。只给需要的 Agent 注册专用工作区，避免在全局 `mcp.servers` 中重复加载多套 stdio 服务。
2. 核对各工作区启动路径与版本。旧版 58 工具实现会额外调用子进程，当前默认 8 个领域工具在进程内执行。先备份，再逐个升级旧工作区，验证连接后移除重复注册。
3. 仅在宿主能自动重连且仍有遗留进程时，可给 AIWS 的 stdio 子进程设置 `AIWS_MCP_IDLE_EXIT_SECONDS=2100`（35 分钟，晚于上述宿主回收时间）。默认未设置或 `0` 时关闭。收到新请求或工具运行结束后重新计时，运行中的工具不会因闲置超时被中断。该设置不影响 HTTP 服务。

验证时可用临时会话调用 `tools/list`，等过回收时间后检查相关进程是否退出，再发起请求确认能重连。

## 启用 Claude Code 插件（可选）

选择 `claude` 或 `codex` 时，安装器会在数据目录生成 Claude Code 本地插件市场和 `plugins/aiws`，共用 `aiws`、`aiws-docx`、`aiws-xlsx` 三个技能。插件不重复注册 MCP。已有安装如需补齐 Claude Code 的项目入口，使用原数据目录重新运行安装器并选择 `--agent claude`。

安装器无需 Claude CLI，也不会更改 Claude 的用户级配置。若要在 Claude Code 中启用插件，可在默认安装根目录手动运行以下命令（默认用户级安装）。自定义数据目录或已有市场使用安装报告中 `claude` 的 `action` 所列路径和市场名。

```sh
claude plugin marketplace add ./Workspace
claude plugin install aiws@aiws-workspace
claude plugin list
```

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
