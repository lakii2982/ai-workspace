# AI WorkSpace v2 接口与数据契约

所有入口（stdio / Streamable HTTP MCP 与 CLI）共用 `aiws.service.Service`。CLI 输出 `{"ok": true, "result": ...}` 或 `{"ok": false, "error": {"code": ..., "message": ...}}`（失败退出码 1）。

### MCP 回包与兼容模式

- stdio 和 Streamable HTTP 默认在唯一的 `content[0].text` 中返回紧凑 JSON，沿用上述成功与错误结构，不再重复发送 `structuredContent` 或声明 `outputSchema`。兼容两种版本的客户端可先取 `structuredContent`，缺失时解析首个文本块的 JSON。
- 默认 MCP 项目、任务对象省略内部 `name_key` 和空的 `feishu_record_id`、`feishu_synced_hash`、`feishu_synced_at`，保留已有同步值、告警和自定义 `metadata`。`directories` 仅保留 `abs` 下的绝对路径。`memory_index` 仅保留工作区相对路径 `path`，可与 `workspace` 拼接得到绝对路径。
- 依赖旧字段或结构化输出的客户端可在启动 MCP 服务时设置 `AIWS_MCP_LEGACY_OUTPUT=1` 恢复原有字段和双份输出。CLI 与 Service 保留原有字段。

### MCP 启动参数
- 默认：`aiws --mcp`（等价 `stdio` 传输，8 个核心领域工具；附加 `--with-fs` 启用 2 个沙箱文件工具）。
- 常驻共享 HTTP 模式：`aiws --mcp --transport streamable-http --host 127.0.0.1 --port 18761 [--path /mcp] [--with-fs]`（默认无状态 `stateless_http=True`，平滑重启升级不失效客户端会话；如需有状态会话可加 `--stateful-http`）。亦支持通过环境变量 `AIWS_MCP_TRANSPORT`、`AIWS_MCP_HOST`、`AIWS_MCP_PORT`、`AIWS_MCP_PATH`、`AIWS_MCP_STATEFUL_HTTP` 配置。
- HTTP 默认仅在回环地址允许免鉴权。其他监听地址必须显式指定 `AIWS_MCP_AUTH_TOKEN` 或 `--auth-token`（命令行优先）。设置后每次请求须传 `Authorization: Bearer <token>`，未通过返回 HTTP 401。工具的同步业务调用在线程中执行。
- stdio 可用 `AIWS_MCP_IDLE_EXIT_SECONDS` 设置闲置自退秒数（默认 `0` 关闭）。运行中的工具不计入闲置时间，宿主须支持重连。

## 1. MCP 工具（默认 8 个核心工具 + `--with-fs` 2 个沙箱文件工具）

### `workspace_context(project?, task_id?, session_id?, query='', limit=20)`
聊天会话统一入口与任务续接入口，始终返回 `workspace` 根路径：
- `task_id` 显式命中（或 `session_id` 已绑定任务，或明确 `project` + `query` 唯一命中活跃任务）：返回 `status="opened"`，包含 `project`、`task`、`changed_since_checkpoint`（自上次检查点后的文件增删改）、`directories`（含绝对路径 `directories.abs`）、`files`（磁盘实时扫描的 `drafts`/`process`/`deliverables`）、`publications`、`memory_index` 与 `templates`。
- 明确 `project` 但未定位唯一任务：返回 `status="project_overview"`，列出活跃任务、记忆索引、模板和最近发布；**不会**在无 `query` 时盲目把新意图挂到唯一存量任务上。
- 未定位项目或存在歧义：返回 `status="candidates"` 与可读候选（零写入）。
- `memory_index` 每份笔记仅读取前 1 KiB 生成预览。超长 frontmatter 或靠后的摘要可能不完整，需用 `manage_memory` 的 `read` 读取全文，`list` 的正文查询仍覆盖整份笔记。

### `manage_project(action, project_id?, name?, aliases?, goal?, status?, status_note?, owner?, query='', limit=20, offset=0)`
- `action`: `create` | `update` | `get` | `list`
- 名称规范化使用 Unicode NFC，`name_key = NFC + casefold` 全局唯一索引（新建与改名共用校验），在所有平台一致拒绝 `/`、`\`、`.`、`..`、NUL 及 Windows 保留设备名（如 `CON`、`NUL.txt`）；`:`、`?` 等仅用于展示的名称字符保留在元数据中，目录名由 `directory_label` 在 Windows 下安全清洗。项目名与别名在同一规范键空间内去重，避免后续定位产生歧义。
- `status`: `new` | `active` | `paused` | `completed` | `archived`。

### `manage_task(action, project_id?, task_id?, title?, goal?, status?, working_on?, resume_note?, primary_draft?, completed?, append_completed?, next_steps?, open_issues?, decisions?, acceptance?, metadata?, agent?, session_id?, query='', limit=20, offset=0)`
- `action`: `create` | `update` | `get` | `list`
- `status` 支持 `new` | `in_progress` | `review` | `blocked` | `completed` | `cancelled`（`list` 另支持 `active` 与 `all`）。
- `update` 采用字段级增量合并，自动刷新文件快照基线，不强制 revision CAS 或阻塞 `completed` 的硬门禁。`metadata` 为自由 JSON 扩展对象（可用于上层客户端保留编排图等扩展数据）。`get`/`update` 同时传 `project_id` 时会校验任务归属，拒绝跨项目操作。

### `manage_memory(action, project_id?, name?, content?, kind?, summary?, source?, scope?, query='', limit=50, offset=0)`
- `action`: `list` | `read` | `save` | `delete`
- `kind`: `fact` | `decision` | `preference` | `template`；`scope`: `project`（`项目/.../记忆/<name>.md`）或 `workspace`（`模板/<name>.md`；当 `project_id` 为空且 `kind='template'` 时自动归入 `workspace`）。
- 解析器容忍人类直接用编辑器修改或省略 frontmatter，不报异常。

### `publish_deliverable(action, project_id, task_id?, source?, name?, note='', sent_to='', pub_id?, limit=20, offset=0)`
- `action`: `publish` | `record_sent` | `list`
- `publish` 校验源文件在任务 `工作/` 下，原子发布到 `成果/<task_dir>/`，覆盖同名旧版前自动归档到 `历史版本/<stem>_<sha[:12]><ext>`，并写入 `publications` 台账。归档指针挂在它代表的旧版本上；轻量 `publication_intents` 用于进程中断后的账本自动补齐，不重写业务字节。
- `record_sent` 记录外部发送对象 `sent_to` 与时间戳；`list` 分页列出发布记录及 `live_exists` / `live_matches`，可区分文件存在与内容仍是该发布版本。列表复用相同 `(mtime_ns, size)` 的文件快照，发布和恢复时始终检查实际内容。无法恢复的意图保留在库中，列表通过 `pending_recovery` 返回发布 ID、状态和错误原因，其他记录可继续处理。

### `search_documents(query, project_id?, include_public=false, include_drafts=false, limit=20, offset=0)`
- 基于 `(mtime_ns, size)` 增量更新 `aiws.sqlite` 索引；`include_public=true` 同时索引 `公共资料/`（及兼容旧目录 `公司知识/`、`专业知识/`）；默认跳过 `工作/`，传 `include_drafts=true` 时单独索引。
- 检索按工作区相对路径和分块 ID 排序。读取和解析文件时不持 SQLite 写锁，每个文件的索引独立提交，单条数据错误通过 `warnings` 返回。所有查询词须在标题或正文中匹配，过滤后再计算 `total` 和分页。越界页返回空 `matches`、实际总数、`has_more=false` 和 `next_offset=null`。
- 支持 `.md`、`.txt`、`.html`/`.htm`、`.docx`、`.xlsx`、`.pdf` 及中文 1–2 字查询。

### `read_document(path, project_id?, start=1, count=100, sheet?, compare_to?, max_chars=32000)`
- 内存 `BytesIO` 直解并按块分页返回 `chunks`、`total_chunks`、`has_more`、`next_start`、`warnings`；支持传 `compare_to` 返回有界统一 diff。
- 资源硬上限：`MAX_FILE_BYTES = 20 MiB`、`MAX_UNZIPPED_BYTES = 200 MiB`、`MAX_PDF_PAGES = 200`、`MAX_XLSX_CELLS = 50,000`、`MAX_TEXT_CHARS = 2,000,000`。PDF 空页仅作告警跳过，其余可文本页正常提取。

### `sync_feishu(action='status', base_token?, projects_table?, jobs_table?, auto_push=false, timeout=60.0)`
- `action`: `status` | `configure` | `push` | `pull` | `both`
- 配置文件 `.workspace/feishu.json`（`schema_version: 2`），不保存密钥，调用 `lark-cli --as user`。
- 仅同步人类可读字段，按内容哈希增量收发；双端同时改动时返回 `conflicts` 而不破坏任何一端；受统一 `timeout` 截止时间约束。
- 推送和拉取通过 `base +field-list` 校验目标表。项目 `owner` 仅映射名为 `负责人` 的文本列，缺少该文本列时从双向同步和增量哈希中排除，保留本地值。必需字段缺失或类型不兼容时停止该表同步，通过 `errors` 或自动推送的 `feishu_warning` 返回表和字段信息。任务仅在取得父项目飞书记录 ID 后推送。
- 拉取按行校验项目和任务 ID、状态及目录安全性，非法记录进入 `rejected` 并保留本地数据。富文本取文本内容，无法解析的任务更新时间沿用本地时间，新任务使用当前时间。

### 沙箱客户端扩展工具（仅 `--with-fs` 模式暴露）
- `workspace_write_file(project_id, path, content?, content_base64?, task_id?, expected_hash?)`：写入 `资料/` 或 `工作/`，覆盖前归档旧版至 `.history/`。提供 `expected_hash` 时目标必须仍存在且内容一致，过期写入不会重建已删除文件。
- `workspace_file_op(action, project_id, path='', destination?, task_id?, limit=100, offset=0)`：`action` 为 `list` | `move` | `delete`（软删除移入 `.history/`，禁止删改 `成果/`）；目录列表原生分页，移动采用 no-clobber 语义。

## 2. CLI 与强制 v1→v2 迁移

- 常用命令：`init`、`migrate`、`doctor [--fast]`、`backup [--metadata-only]`、`restore --params JSON`、`project create|list|get|update`、`task|job create|list|get|update`、`search --query ... [--project ...] [--public] [--drafts]`、`feishu status|sync`、`call <op> --params JSON`。
- 数据契约：工作区 `config.json` 与 SQLite `user_version` 为 2；`engine/upgrade-schema.txt` 保留 `employee-additive-v1` 作为旧启动器跨版本引导兼容标记，不再用于表示工作区数据版本。检测到 `schema_version == 1` 时，`init` 与所有业务操作在排他锁下强制执行 `Migration.migrate_v1_to_v2()`（先备份元数据到 `.workspace/migrations/`，活跃飞书全量拉取并以其 canonical 数据为准，ID 不符/损坏任务隔离至 `.workspace/migrations/quarantined/`，事务失败整库回滚），成功后写入 `schema_version: 2`。旧版 `aiws upgrade` 通过受控 CLI 验证委托、恢复引导与 durable undo 完成一键升级。

迁移时损坏或非法的会话、发送记录和场景也会逐条复制到隔离目录，保留原件。重复的 `sent_id` 自动分配新发布 ID。详见 `.workspace/migrations/v1-to-v2-report.json` 的 `quarantined` 与 `warnings`。

## 3. 错误码

`INVALID_ARGUMENT`、`INVALID_NAME`、`INVALID_SCOPE`、`NOT_FOUND`、`CONFLICT`、`OUT_OF_ROOT`、`INVALID_DATA`、`SCHEMA_UNSUPPORTED`、`PARSE_UNSUPPORTED`、`PARSE_LIMITED`、`PARSE_ERROR`、`ENTRY_UNAVAILABLE`、`INTERNAL_ERROR`。
