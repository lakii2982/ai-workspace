# AI WorkSpace

让任何 AI 在接入后都能高效管理本地项目资料与任务进度，并在跨会话间可靠续接。项目文件保存在你的本地工作空间，目录本身就是唯一的文件事实来源。

推荐从稳定发布通道 `stable` 安装。想试用尚未发布的改动，可选择开发预览通道 `main`。

AI WorkSpace **原生支持 Windows**、macOS 和 Linux。Windows 用户无需安装 WSL，[下载稳定版 ZIP](https://github.com/lakii2982/ai-workspace/archive/refs/heads/stable.zip) 并解压后，双击 `engine\setup-desktop.cmd` 即可选择工作空间和桌面客户端。

## 把链接交给你的 Agent

在能操作本机终端的 Agent 中，发送这一句话：

> https://github.com/lakii2982/ai-workspace 帮我安装 AI WorkSpace。请读取仓库的初始化指南，克隆 `stable` 分支，在本机安装并验证，完成后带我开始第一个项目。

Agent 会下载程序、准备 Python 环境、初始化资料目录，并验证 CLI 和 MCP。默认安装在 `~/AI WorkSpace/`，也可指定其他数据目录。本地模式无需飞书账号。

| 安装根目录内 | 用途 |
|---|---|
| `aiws_core/` | Git 检出、安装器、命令入口、核心代码、测试与 Python 环境。 |
| `Workspace/` | 项目资料、工作稿、成果、可读 Markdown 记忆/模板与本地 SQLite 状态库。 |

## 核心设计（v2）

- **零冲突 MCP 工具分层**：
  - 本地 Agent（Codex、Claude Code、DSH、豆包等）默认只暴露 **8 个纯领域工具**（`workspace_context`、`manage_project`、`manage_task`、`manage_memory`、`publish_deliverable`、`search_documents`、`read_document`、`sync_feishu`），不注入通用读写删工具，不与 Agent 内置文件/编辑/终端工具冲突。
  - 无本机文件权限的桌面沙箱端（Claude Desktop、WorkBuddy）通过 `--with-fs` 额外获得 `workspace_write_file` 与 `workspace_file_op`。
- **磁盘目录即唯一文件权威**：任务的工作稿、过程材料与定稿直接以真实磁盘目录为准；不再维护容易断裂的镜像清单、多套事件/恢复日志或影子 Git 快照。文件变更通过轻量 SQLite 快照对比感知。
- **单本地 SQLite 状态层**：项目（`NFC + casefold` 唯一约束）、任务、会话绑定、文件快照、发布台账与跨格式全文索引收口至 `.workspace/aiws.sqlite`（WAL 模式）。
- **可手工编辑的记忆**  项目和工作区各有 `记忆/` 目录，工作区 `模板/` 存放可复用模板。旧版全局记忆仍可读取，覆盖和软删前会自动保留原件。
- **强制一次性 v1→v2 迁移**：升级或首次在 v1 工作区运行 v2 时自动完成元信息备份、活跃飞书全量拉取、异常任务隔离与数据迁移。
- **可选轻量飞书同步**：本地 SQLite 永远是主权威，`sync_feishu` 以人类可读列增量同步多维表格，支持统一超时控制与冲突提示。

## 自己从终端安装

确认系统已有 Git 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。

在 Windows PowerShell 中运行：

```powershell
New-Item -ItemType Directory -Force "$HOME/AI WorkSpace" | Out-Null
Set-Location "$HOME/AI WorkSpace"
git clone --branch stable https://github.com/lakii2982/ai-workspace.git aiws_core
.\aiws_core\install.cmd -Agent codex
.\aiws_core\aiws.cmd doctor
```

在 macOS 或 Linux 终端中运行：

```sh
mkdir -p "$HOME/AI WorkSpace"
cd "$HOME/AI WorkSpace"
git clone --branch stable https://github.com/lakii2982/ai-workspace.git aiws_core
./aiws_core/install.sh --agent codex
./aiws_core/aiws doctor
```

客户端参数可选 `codex`、`claude`（Claude Code）、`claude-desktop`、`workbuddy`、`doubao`、`dsh` 或 `cli`。在 `Workspace/` 打开 Agent 会话，参阅 `Workspace/START.md` 开始使用。

- [Agent 初始化指南、手工安装与排障](engine/INSTALL.md)
- [日常工作流程](engine/USER_GUIDE.md)
- [架构设计](engine/ARCHITECTURE.md)
- [CLI / MCP 接口和数据契约](engine/INTERFACE_SPEC.md)
- [MIT 许可证](LICENSE)

## 员工桌面版与升级

- 在 core 目录中，Windows 双击 `engine\setup-desktop.cmd`，macOS 双击 `engine/setup-desktop.command` 选择工作空间和桌面客户端。
- 内置办公技能 `aiws-docx` / `aiws-xlsx` 指导 Agent 直接在任务工作稿目录运行本机 `python-docx` / `openpyxl` 编辑真实 Office 文件。
- 运行 `aiws upgrade` 可从 `stable` 通道升级（设置 `AIWS_CHANNEL=preview` 跟踪 `main`，设置 `AIWS_UPGRADE_SHA=<40位SHA>` 钉住版本）。v2 升级用候选版本创建[元数据备份](engine/USER_GUIDE.md)并演练恢复，通过校验后再切换版本。升级后重开桌面会话刷新工具清单。
  默认通道仅在提交查询返回 404 或 422 且分支查询确认 `stable` 不存在时回退到 `main`。网络故障、服务异常或无法确认分支缺失时会停止升级。

## 参与开发

仓库的开发契约是 [AGENTS.md](AGENTS.md)，摘要见 [CONTRIBUTING.md](CONTRIBUTING.md)。克隆后执行一次 `make bootstrap`，提交前运行 `make check`，涉及安装或升级改动再运行 `make verify-install`。
