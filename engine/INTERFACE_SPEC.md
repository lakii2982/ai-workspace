# AI WorkSpace v2 接口与数据契约

所有入口（stdio / Streamable HTTP MCP 与 CLI）共用 `aiws.service.Service`。CLI 输出 `{"ok": true, "result": ...}` 或 `{"ok": false, "error": {"code": ..., "message": ...}}`（失败退出码 1）。

### MCP 回包与兼容模式

- stdio 和 Streamable HTTP 默认在唯一的 `content[0].text` 中返回紧凑 JSON，沿用上述成功与错误结构，不再重复发送 `structuredContent` 或声明 `outputSchema`。兼容两种版本的客户端可先取 `structuredContent`，缺失时解析首个文本块的 JSON。
- 默认 MCP 项目、任务对象省略内部 `name_key` 和空的 `feishu_record_id`、`feishu_synced_hash`、`feishu_synced_at`，保留已有同步值、告警和自定义 `metadata`。`directories` 仅保留 `abs` 下的绝对路径。
- 默认 MCP 的任务列表、建单、更新、上下文会省略空文本、空扩展字段及空业务列表，调用者按空值处理。建单不重复返回项目相对路径、项目时间、任务目录名、与创建时间相同的更新时间、空文件清单及 `directories.abs` 的 `project_dir` 和 `memory_dir`，项目根目录见 `project.abs_path`，保留资料、任务、工作稿、过程材料、成果目录。
- 依赖旧字段或结构化输出的客户端可在启动 MCP 服务时设置 `AIWS_MCP_LEGACY_OUTPUT=1` 恢复原有字段和双份输出，包括按更新时间列出最多 50 条项目记忆的旧版 `memory_index`。CLI 与 Service 默认使用 L0 简报，其余项目、任务和目录字段保持原样。

### 建单身份

- MCP 在 `--mcp` 之后、CLI 在 `task`、`job` 或 `call` 之前传身份参数。优先级为 `--actor-file`、`--actor-id` / `--actor-name`、进程环境变量 `AIWS_ACTOR_ID` / `AIWS_ACTOR_NAME`。ID 与名称去除两端空白，未指定的参数沿用对应环境变量。身份按服务实例绑定，同一 HTTP 服务的客户端共享该身份。工具入参不变。
- 每次查询上下文或建单时重读指定的 JSON 文件。文件必须提供非空字符串 `id`，无冒号时转为 `orca:<小写 id>`，已有前缀时原样保留。`name` 可选，缺省时沿用参数或环境中的名称。文件不可读、格式错误或缺少有效 ID 时只记警告，按无身份处理，不回退到其他 ID。未绑定或仅有名称也可正常建单。
- `workspace_context.current_actor` 始终返回当前身份，例如 `{"id":"orca:abc","name":"售前"}`，无名称时省略 `name`，无身份时返回 `null`。
- 任务对象的只读字段 `registered_by_id` 和 `registered_by_name` 保存本地建单时的快照。旧 v2 库首次本地建单在事务内补齐可空列。历史任务、v1 导入和飞书拉入的任务留空。后续更新、交接、发布与飞书同步均保留原值。默认 MCP 仅省略值为 `null` 的归属字段，保留 `metadata` 内的同名键。CLI、Service 和 `AIWS_MCP_LEGACY_OUTPUT=1` 保留空值。

### MCP 启动参数
- 默认：`aiws --mcp`（等价 `stdio` 传输，8 个核心领域工具；附加 `--with-fs` 启用 2 个沙箱文件工具）。
- 常驻共享 HTTP 模式：`aiws --mcp --transport streamable-http --host 127.0.0.1 --port 18761 [--path /mcp] [--with-fs]`（默认无状态 `stateless_http=True`，平滑重启升级不失效客户端会话；如需有状态会话可加 `--stateful-http`）。亦支持通过环境变量 `AIWS_MCP_TRANSPORT`、`AIWS_MCP_HOST`、`AIWS_MCP_PORT`、`AIWS_MCP_PATH`、`AIWS_MCP_STATEFUL_HTTP` 配置。
- HTTP 默认仅在回环地址允许免鉴权。其他监听地址必须显式指定 `AIWS_MCP_AUTH_TOKEN` 或 `--auth-token`（命令行优先）。设置后每次请求须传 `Authorization: Bearer <token>`，未通过返回 HTTP 401。工具的同步业务调用在线程中执行。
- 监听 `127.0.0.1`、`localhost` 或 `::1` 时，SDK 校验 `Host` 和请求中提供的 `Origin`，不匹配时分别返回 421 和 403。HTTP 请求体上限为 4 MiB，包含 JSON 和 Base64 编码开销，超限返回 413。
- 仅在 `--stateful-http` 模式下，连续 30 分钟没有进行中请求的会话会过期，客户端收到 404 后需重新初始化。保持 GET 流连接的会话不会闲置过期。并发会话上限为 10,000，达到上限后新建会话返回 503。
- stdio 可用 `AIWS_MCP_IDLE_EXIT_SECONDS` 设置闲置自退秒数（默认 `0` 关闭）。运行中的工具不计入闲置时间，宿主须支持重连。

## 1. MCP 工具（默认 8 个核心工具 + `--with-fs` 2 个沙箱文件工具）

### `workspace_context(project?, task_id?, session_id?, query='', limit=20, include_dormant=false)`
聊天会话统一入口与任务续接入口，始终返回 `workspace` 根路径：
- `task_id` 显式命中（或 `session_id` 已绑定任务，或明确 `project` + `query` 唯一命中活跃任务）：返回 `status="opened"`，包含 `project`、`task`、`changed_since_checkpoint`（自上次检查点后的文件增删改）、`directories`（含绝对路径 `directories.abs`）、`files`（磁盘实时扫描的 `drafts`/`process`/`deliverables`）、`publications`、`memory_index` 与 `templates`。
- 明确 `project` 但未定位唯一任务：返回 `status="project_overview"`，列出活跃任务、记忆索引、模板和最近发布；**不会**在无 `query` 时盲目把新意图挂到唯一存量任务上。
- 未定位项目或存在歧义：返回 `status="candidates"` 与可读候选（零写入）。
- 默认 `memory_index` 为 L0 简报。所有状态都展示最多 3 条全局记忆，已定位项目时再展示最多 5 条项目记忆。各范围内按置顶优先、`decision > preference > fact`、`updated` 降序排列。模板和归档记忆不参与排名及计数。
- 各项含 `id`（原 `path` 对应的工作区相对路径）、`scope`、`kind`、`summary`、`pinned`。`memory_counts[scope][kind]` 是可用总数，`memory_omitted_count` 是未展示条数。三字段合计按紧凑 UTF-8 JSON 限制在 1500 字节内，摘要可缩短，无法容纳的完整 ID 计入未展示条数。预览通常读取前 1 KiB，必要时继续读取未结束的文件头。
- 有遗漏或准备决策时，用 `manage_memory(action='list', query=...)` 在相应范围检索全文，再将 `id` 作为 `name` 传给 `read`。项目记忆同时传 `project_id`，全局记忆传 `scope='workspace'`。

### `manage_project(action, project_id?, name?, aliases?, goal?, status?, status_note?, owner?, query='', limit=20, offset=0)`
- `action`: `create` | `update` | `get` | `list`
- 名称规范化使用 Unicode NFC，`name_key = NFC + casefold` 全局唯一索引（新建与改名共用校验），在所有平台一致拒绝 `/`、`\`、`.`、`..`、NUL 及 Windows 保留设备名（如 `CON`、`NUL.txt`）；`:`、`?` 等仅用于展示的名称字符保留在元数据中，目录名由 `directory_label` 在 Windows 下安全清洗。项目名与别名在同一规范键空间内去重，避免后续定位产生歧义。
- `status`: `new` | `active` | `paused` | `completed` | `archived`。

### `manage_task(action, project_id?, task_id?, title?, goal?, status?, working_on?, resume_note?, primary_draft?, completed?, append_completed?, next_steps?, open_issues?, decisions?, handoff_note?, confirm_handoff=false, confirm_decisions?, include_dormant=false, acceptance?, metadata?, agent?, session_id?, query='', limit=20, offset=0)`
- `action`: `create` | `update` | `get` | `list`
- `status` 支持 `new` | `in_progress` | `review` | `handed_off` | `blocked` | `completed` | `cancelled`（`list` 另支持 `active` 与 `all`）。
- `handed_off` 表示已交稿待反馈。旧 v2 库首次交稿时添加可空 `handed_off_at` 列。默认活跃列表及项目概览按 UTC 查询，超过 14 天的交稿只计入 `dormant_handed_off_count`。显式查 `handed_off`、`all` 或直接用任务 ID 仍可找回，改为 `in_progress` 即可恢复。沉默不会关单。
- 定位项目的 `workspace_context` 和任务 `create` 返回 `project_card` 与 `pending_confirm`。默认 MCP 省略空章节。若“当前有效决策”排在硬约束之后，保留分节标题。概览任务行中整组已在卡上展示的决策省略，直接打开任务保留决策列表。提醒列表只给最近三项含暂定条目的近期交稿 ID。Service、CLI 和兼容模式仍给三节 Markdown 和带标题的提醒对象。沉睡任务的暂定项默认隐藏，有遗漏时提供 `dormant_tentative_count`。显式 `include_dormant=true` 可查看卡内沉睡项及 `dormant_sources`，已归档的原文可在归档文件查阅。非空卡下默认项目简报去掉与卡片正文归一化后相同的摘要，保留最多五条置顶，置顶不足两条时补足至两条。全局和旧版索引策略不变。
- `update` 和 `publish` 接受 `decisions=["一句话", {"text":"含税 13%","confidence":"confirmed","section":"硬约束与口径"}]`。任务更新沿用字符串列表替换语义，发布时向原列表去重追加。卡片按任务 ID 与 NFKC、大小写、空白归一化后的文本合并，默认 `tentative`、章节 `当前有效决策`，不自动降级或删除。可选 `handoff_note` 作为一条暂定结论。给便签或发布时给非空决策会进入交稿态，更新时显式状态优先。旧式无参数发布保持原状态。局部同意时传 `confirm_decisions=["原条目全文"]`，按同任务归一化正文匹配，未知或已废止的条目以及与整单确认混用会返回参数错误。局部确认保留原交稿时间。任务已完成后补充的决策仍按各自置信度记录，局部确认不会批准其余条目。整单同意后传 `confirm_handoff=true` 或更新为 `completed`，只升格该任务对应条目。局部确认回执 `confirmation.confirmed`、`confirmation.tentative` 分别列出本任务仍有效的已确认和待复核正文。
- 明确改口径时，用 `decisions=[{"text":"未税报价，税额另列","replaces":"报价含税 13%"}]` 一次替换。`replaces` 本身表示明确认可新口径，继承原硬约束级别，不能与 `tentative` 混用。按本项目中旧正文归一化匹配当时的全部来源，含手写条目。未匹配、同时提交新旧正文或替换为自身时拒绝变更。原条目在归档标记“已废止”，显式回顾沉睡项也不会带回。概览和续接过滤对应任务的旧决策、替换时本项目各任务已有的同文发布备注及默认索引内全文匹配的项目摘要。替换后新发布的同文备注不受影响。任务更新含已执行的替换时整次跳过，返回 `handoff_skipped`，不会改写决策列表、确认新增条目、重新绑定会话或推进文件快照。发布时若把重复替换与其他条目或确认混用，覆盖前返回 `CONFLICT`。请单独提交新变更。任务及发布台账保留原始记录。不会推断近义表达、重写文件或清理自由文本。重新启用旧口径时请在新任务上反向替换。
- 项目目录下 `记忆/PROJECT_CARD.md` 由首次投影创建，依次使用二级标题“硬约束与口径”“当前有效决策”“踩坑与卡点”。每条如 `- [tentative] [JOB-0001] 暂按一组报价`，手写可省去任务 ID。卡片上限共 20 条、3072 UTF-8 字节。优先保留有效硬约束和已确认项，其次保留较新暂定项，沉睡暂定优先移入同级 `PROJECT_CARD_ARCHIVE.md`。超出容量的原文保留在归档，`card_compacted.archived` 和 `protected_overflow` 分别给出归档总数和其中受保护条目数。卡片及归档不进入普通记忆索引。
- 任务行的可空 `card_json` 列在旧库按需补齐，记录章节、置信度、正文和首次写入或复活时间。任务及发布台账先提交，卡片在工作区锁内原子替换，覆盖前快照到 `.history/`。卡片读写失败经 `project_card_warning` 提示，不撤销已提交的任务或成果。下次进入项目或建单会用已提交记录修复投影。旧卡接管前同时读取主卡和归档。同任务同正文的重复行保留已确认状态和硬约束分类。读取不全时暂存新增条目，保留旧文件，待恢复后补录。无法核对的确认或替换请求会被拒绝。带任务 ID 的托管条目以任务记录为准，手改正文、章节或置信度时会提示恢复，人工补充请省略 ID。手写行升回主卡后才清理归档副本。覆盖前比对文件内容，如有并发改动重新读取合并，最多尝试三次。合并或恢复托管行时返回 `card_notice`。持续冲突则保留人工文件，提示后续重试。外部编辑器不参与工作区锁，最终比对与文件替换之间仍有短暂竞态。
- `update` 采用字段级增量合并，自动刷新文件快照基线，不强制 revision CAS 或阻塞 `completed` 的硬门禁。`metadata` 为自由 JSON 扩展对象（可用于上层客户端保留编排图等扩展数据）。`get`/`update` 同时传 `project_id` 时会校验任务归属，拒绝跨项目操作。

### `manage_memory(action, project_id?, name?, content?, kind?, summary?, source?, scope?, query='', limit=50, offset=0, pinned?, status?, supersedes?, expected_hash?, include_archived=false)`
- `action` 仍为 `list`、`read`、`save` 或 `delete`。新建默认 `kind='fact'`、`status='active'`、`pinned=false`。另支持 `decision`、`preference`、`template`。默认范围为 `project`（`项目/.../记忆/`）。无项目且指定模板时使用 `workspace`。
- 全局记忆写入顶层 `记忆/`，全局模板写入 `模板/`。只有标明 `kind: template` 的活跃模板才会被推荐。旧版 `模板/` 中其余 Markdown 只读聚合，默认上下文返回 `migration_hint`。无需迁移，编辑或归档旧记忆会在 `记忆/` 写入新版，保留旧文件。相同子路径以新版为准，仍可用旧 ID 查原件。模板与记忆同名时用完整 ID 区分。
- 新建推荐 1–64 位小写字母、数字、汉字、下划线和连字符组成的 slug，首字符为字母、数字或汉字。读取、更新和删除可用原 slug 或列表给出的 `id`（含扩展名，以 `/` 分隔）。递归扫描 Markdown，包括大写、空格与子目录。忽略隐藏项、`~$*`、`MEMORY.md`、`TIMELINE-archive.md` 和符号链接或联接点。
- 文件头允许省略，写入使用 JSON 字符串、布尔值及字符串数组，保留自定义字段原文。未指定的已有元数据沿用旧值。旧摘要与正文首行推导结果相同时随正文更新，`updated` 自动刷新。`supersedes` 仅保存字符串数组，不改变检索可见性。
- `save` 和 `delete` 可传 `read` 返回的 `sha256` 作为 `expected_hash`。不一致时返回 `CONFLICT`，消息中 `current_hash` 给出当前 SHA-256 或 `missing`。覆盖前将原文件原子保存到同级 `.history/`，返回 `history_path`。元数据备份包含全局及项目记忆和模板，历史版本仅随完整备份保存。
- `delete` 返回 `deleted=true` 和 `status='archived'`，默认列表及读取隐藏归档项。可用 `include_archived=true` 找回，再以原正文、最新哈希和 `status='active'` 保存恢复。工具标注 `destructiveHint=true`。

### `publish_deliverable(action, project_id, task_id?, source?, name?, note='', sent_to='', pub_id?, limit=20, offset=0, decisions?, handoff_note?, confirm_handoff=false, confirm_decisions?)`
- `action`: `publish` | `record_sent` | `list`
- `publish` 校验源文件在任务 `工作/` 下，原子发布到 `成果/<task_dir>/`，覆盖同名旧版前自动归档到 `历史版本/<stem>_<sha[:12]><ext>`，并写入 `publications` 台账。归档指针挂在它代表的旧版本上；轻量 `publication_intents` 用于进程中断后的账本自动补齐，不重写业务字节。覆盖前校验交稿参数，保存当时的任务版本和逐条确认结果。打开、列出或更新任务前先恢复未完成发布。任务版本冲突、被替换口径的有效来源发生变化或旧交稿缺少快照时保留 `pending_recovery`，不将旧指令重新应用到新任务状态。启用飞书自动推送时，按实际提交的任务同步，包含恢复成功的交稿，同一次调用内每项任务最多推送一次，失败返回 `feishu_warning`。
- `record_sent` 记录外部发送对象 `sent_to` 与时间戳；`list` 分页列出发布记录及 `live_exists` / `live_matches`，可区分文件存在与内容仍是该发布版本。列表复用相同 `(mtime_ns, size)` 的文件快照，发布和恢复时始终检查实际内容。无法恢复的意图保留在库中，列表通过 `pending_recovery` 返回发布 ID、状态和错误原因，其他记录可继续处理。

### `search_documents(query, project_id?, include_public=false, include_drafts=false, limit=20, offset=0)`
- 基于 `(mtime_ns, size)` 增量更新 `aiws.sqlite` 索引；`include_public=true` 同时索引 `公共资料/`（及兼容旧目录 `公司知识/`、`专业知识/`）；默认跳过 `工作/`，传 `include_drafts=true` 时单独索引。
- 文件快照、任务基线和文档索引均跳过隐藏目录，以及任意层级下名为 `node_modules`、`venv`、`__pycache__`、`dist`、`build`、`target` 的目录。按完整目录名匹配，Windows 忽略大小写，其他平台区分大小写，同名普通文件和 `build-notes/` 等目录仍按原规则处理。旧基线中的这些目录被排除后，不会产生文件删除提示。
- 检索按工作区相对路径和分块 ID 排序。读取和解析文件时不持 SQLite 写锁，每个文件的索引独立提交，单条数据错误通过 `warnings` 返回。所有查询词须在标题或正文中匹配，过滤后再计算 `total` 和分页。越界页返回空 `matches`、实际总数、`has_more=false` 和 `next_offset=null`。
- 支持 `.md`、`.txt`、`.html`/`.htm`、`.docx`、`.xlsx`、`.pdf` 及中文 1–2 字查询。

### `read_document(path, project_id?, start=1, count=100, sheet?, compare_to?, max_chars=32000)`
- 内存 `BytesIO` 直解并按块分页返回 `chunks`、`total_chunks`、`has_more`、`next_start`、`warnings`；支持传 `compare_to` 返回有界统一 diff。
- 资源硬上限：`MAX_FILE_BYTES = 20 MiB`、`MAX_UNZIPPED_BYTES = 200 MiB`、`MAX_PDF_PAGES = 200`、`MAX_XLSX_CELLS = 50,000`、`MAX_TEXT_CHARS = 2,000,000`。PDF 空页仅作告警跳过，其余可文本页正常提取。

### `sync_feishu(action='status', base_token?, projects_table?, jobs_table?, auto_push=false, timeout=60.0)`
- `action`: `status` | `configure` | `push` | `pull` | `both`
- 仅当飞书字段元数据能确认存在“已交稿”选项时才推送交稿态。选项缺失或不可见时跳过该行并返回 `warnings`（自动推送为 `feishu_warning`），不改本地状态和同步基线，不影响其他任务。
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

项目决策卡异常以非阻断警告返回。`PROJECT_CARD_INVALID` 表示格式异常，`PROJECT_CARD_UNAVAILABLE` 表示投影读写失败。

迁移与升级还可能返回以下错误码。

| 错误码 | 含义 |
| --- | --- |
| `REMOTE_UNCERTAIN` | v1 仍有结果未确认的飞书写入。先在 v1 执行 `aiws call reconcile_remote` 并处理待确认记录，再迁移。 |
| `REMOTE_TIMEOUT` | 迁移读取飞书数据超时。 |
| `REMOTE_ERROR` | 无法读取飞书表，或远端记录、分页、清单校验失败。 |
| `UPGRADE_INTERRUPTED` | 启动器已结束本次工作区激活，迁移中止。 |
| `UPGRADE_BOOTSTRAP_REQUIRED` | 旧版引导程序无法验证 v2 数据，需用 v2 安装器指向原工作区。 |
