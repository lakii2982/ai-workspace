# 日常使用指南（v2）

以下 CLI 示例在 `aiws_core/` 下执行，默认操作同级 `Workspace/`；操作其他目录请在子命令前传 `--workspace "<路径>"`。Windows 使用 `.\aiws.cmd`。

## 1. 本地 Agent 日常工作流

1. **打开/接续工作**：在对话中说出需求和项目即可，Agent 会调用 `workspace_context` 定位项目、加载记忆索引与自上次检查点以来发生变化的文件。
2. **创建项目与任务**：
   ```sh
   ./aiws project create --name '秋季采购'
   ./aiws task create --project PRJ-0001 --title '整理报价与交期'
   ```
3. **直接编辑文件**：任务目录位于 `Workspace/项目/PRJ-0001_秋季采购/工作/JOB-0001_整理报价与交期/工作稿/`（与 `过程材料/`）。本地 Agent（Codex、Claude Code 等）直接使用自身读写/Python 工具生成或修改 Markdown、代码或 `.docx`/`.xlsx`。
4. **检索与读取资料**：将客户原件放入项目的 `资料/` 目录（跨项目公共材料放 `Workspace/公共资料/`）：
   ```sh
   ./aiws search --project PRJ-0001 --query '交期' --public
   ./aiws call read_document --params '{"project_id":"PRJ-0001","path":"资料/合同.pdf","start":1,"count":20}'
   ```
5. **保存检查点**：阶段结束由 Agent 调用 `manage_task(action='update', ...)` 记录进度、下一步和状态，核心自动更新文件快照基线，供下次新开对话无缝接续。
6. **发布定稿与发送记录**：确认终稿后由 Agent 调用 `publish_deliverable(action='publish', ...)` 移交到 `成果/JOB-0001_.../`（旧版自动归档进 `历史版本/`）；发出后可用 `record_sent` 记录发送对象与时间。
7. **项目记忆与工作模板**  项目内的 `记忆/` 存放项目约定，工作区顶层的 `记忆/` 存放通用规则。两处都支持手写 Markdown。可复用模板放在顶层 `模板/` 并在文件头标明 `kind: template`。旧版在这里保存的其他笔记仍可读取。删除会标记为归档，按需可找回。

### 查看谁登记了任务

`workspace_context.current_actor` 显示当前入口的身份。任务的 `registered_by_id` 和 `registered_by_name` 只记录建单时的 ID 与名称。Bot 改名后，新单使用新名，旧单保留原名。交接或更换执行者只影响后续工作记录。未绑定仍可建单，空的归属字段在默认 MCP 中省略，在 CLI 和兼容模式中显示为 `null`。

```sh
./aiws --actor-id human:lin --actor-name "小林" task create --project PRJ-0001 --title "核对交期"
```

Orca 多 Bot 的独立入口配置见[安装指南](INSTALL.md#orca-多-bot-共用工作区)。

## 2. 飞书多维表格可选同步

本地工作空间永远是唯一主权威；需要团队看板同步时（依赖本机已登录的 `lark-cli`）：

```sh
./aiws call sync_feishu --params '{"action":"configure","base_token":"...","projects_table":"...","jobs_table":"...","auto_push":false}'
./aiws feishu status
./aiws feishu sync --direction both
```

- 在飞书表格中修改任务状态、标题或项目说明，下次 `pull`/`both` 会安全合入本地；若双端均已修改则会列出 `conflicts` 由你决定保留哪一边，不再报错锁死。
- 项目负责人只和名为 `负责人` 的文本列双向同步。没有该文本列时，本地 `owner` 和飞书人员列各自保留，其他字段照常同步。如需同步负责人文本，可另外添加该文本列，保留现有人员列。
- 同步前会读取表结构。必需列缺失、类型不符时，按报错中的表和列核对配置。任务的 `所属项目ID` 应关联项目表。新任务会先补推尚无飞书记录 ID 的父项目，父项目失败时任务留在本地待同步。

## 3. 备份、恢复与健康检查

```sh
./aiws doctor                 # 全量检查（含刷新文件快照）
./aiws doctor --fast          # 快速检查结构与数据库
./aiws backup                 # 全量 tar.gz 备份（含业务资料）
./aiws backup --metadata-only # 备份元数据、模板与记忆
./aiws restore --params '{"archive":"...","destination":"/tmp/restored"}'
```

元数据备份包含 SQLite 快照、工作区配置、会话、发布历史、迁移报告和隔离记录。它跳过 `.workspace/` 下的 `backups/`、`locks/`、`next-office/`、旧索引 `index/`、旧锁 `gate.lock` 和 `migrations/` 内的 `*.tar.gz`。业务文件和记忆、模板的 `.history/` 版本需用全量备份保存。

恢复时按解压后大小校验，单文件最多 4 GiB，合计最多 16 GiB，最多 50,000 个条目，清单和 `.workspace/config.json` 各自最多 200 MiB。大库升级前应为快照、备份包和恢复演练预留磁盘空间。

## 4. 从 v1 升级到 v2

运行 `aiws upgrade` 或新版 `./aiws init` / 任意 MCP 调用时，若检测到旧版 `schema_version: 1` 工作区，核心会自动执行**一次性强制迁移**：
- 先将旧 `.workspace/` 元信息与项目 `记忆/` 打包备份到 `.workspace/migrations/`（不动你的资料/工作稿/成果文件）；
- 如原工作区启用了飞书模式，会先拉取全量远端项目与任务；
- 将项目、任务、会话、发布记录及四套记忆统一迁入 `aiws.sqlite` 与标准 `记忆/*.md` / `模板/*.md`；
- ID 不符或损坏的旧 `job.json` 会被隔离保存至 `.workspace/migrations/quarantined/` 并在报告中列出，避免静默覆盖。
