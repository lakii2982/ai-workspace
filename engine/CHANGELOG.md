# 变更记录

## [未发布]

## [1.2.0] - 2026-12-24

- **飞书同步（#78）**：修复项目负责人列类型不兼容导致项目和任务同步失败的问题，保留人员列中已有的负责人。
- **安装（#79）**：统一插件版本号，补齐 Claude Code 工作区根目录入口与插件清单。关闭 #69、#70、#71。
- **性能（#80）**：本地合成样本中，MCP 的 `workspace_context` 回包体积减少 65.1%，文档索引、任务扫描和启动提速。依赖旧输出格式的客户端可设置 `AIWS_MCP_LEGACY_OUTPUT=1`。
- **记忆（#81）**：分离全局记忆与模板，全局记忆可从新旧目录读取，只写入 `记忆/`。增加版本冲突检查（CAS）、`.history/` 历史副本和软删除，默认先返回 L0 简报，详情按需读取。
- **稳定性与安全（#82）**：修复 HTTP MCP 事件循环阻塞，非回环地址监听须配置鉴权。缩短批量索引持有写锁的时间，修正飞书拉取路径并清洗异常数据，隔离发布台账异常记录，增强迁移容错。大文件改为流式处理以降低内存耗尽风险。stdio 可用 `AIWS_MCP_IDLE_EXIT_SECONDS` 启用闲置退出，默认不启用。关闭 #75。

## [1.1.0] - 2026-12-21

## [1.0.1] - 2026-12-18

## [1.0.0] - 2026-12-08

### 兼容性变更

- **v2 本地架构重构**：工作区数据版本升级至 `schema_version: 2`（SQLite `user_version: 2`），同时保留 `engine/upgrade-schema.txt` 中的 `employee-additive-v1` 作为旧版启动器跨版本一键升级的兼容引导标记。本地 SQLite（`.workspace/aiws.sqlite`）统一承载项目、任务、会话、文件快照、发布台账与全文索引；磁盘目录成为文件唯一事实来源。遇到旧版 `schema_version: 1` 工作区时，新版 `init`、升级与核心操作自动执行一次强制迁移（先备份元数据，活跃飞书全量拉取，异常 `job.json` 隔离至 `.workspace/migrations/quarantined/`，失败自动回滚）。
- **零冲突 MCP 工具分层**：本地 Agent 默认仅暴露 8 个纯领域工具（`workspace_context`、`manage_project`、`manage_task`、`manage_memory`、`publish_deliverable`、`search_documents`、`read_document`、`sync_feishu`），不注入通用文件读写删工具；无本机文件权限的桌面客户端（Claude Desktop、WorkBuddy）通过 `--with-fs` 额外启用 `workspace_write_file` 与 `workspace_file_op`。
- **统一可读记忆与解耦飞书同步**：合并时间线、记忆条目与场景模板为可自由手改的 Markdown（`记忆/` 与 `模板/`）；飞书同步改由独立 `sync_feishu` 在本地主权威之上按可读列增量双向同步，支持统一超时控制与冲突提示。
- **检索与安全加固**：内存 `BytesIO` 直接解析文档（加文件大小、页数、单元格数硬上限），PDF 遇单页无文本跳过告警而不整份报废，支持中文 1–2 字精确检索，删除影子 Git、`WarmWorker` 与事后 JSON 切片预算器。

## [0.4.0] - 2026-12-07

### 兼容性变更

- 任务简版回包的 `omitted` 各字段值由提示字符串改为包含 `shown`、`total` 和 `reason` 的对象。调用方将原来用于展示的字符串读取改为 `.reason`，用 `.shown` 和 `.total` 读取数量。兼容旧版时可按值类型分别解析。按原有 `expand` 指令展开完整任务。

### 变更

- 任务检查点支持按顺序追加 `completed` 并按精确字符串去重。回包提供本次更新的列表计数，包括完成记录实际增删数量。
- 任务支持 `new → review` 和 `in_progress → completed`。检查点可传 `status="auto"` 推导阶段，完成仍需显式提交并通过验收和交付校验。检查点回包提供 `status_source`，任务摘要在进展与阶段可能不一致时提供 `status_hint`。

### 新增

- 读回包统一体积预算：默认 64 KiB、硬上限 256 KiB，可用 `AIWS_RESULT_BUDGET` 调整；超限按固定顺序裁剪并返回 `truncation`/`expand`，身份字段（`job_id`/`status`/`revision`/`source_hash` 等）永不裁剪。`resume_job` 支持 `section` 与 `cursor` 分段分页取全，另有 `read_result_page` 展开超限读取。
- `list_jobs` 的 `status` 收敛为枚举（`new`/`in_progress`/`review`/`blocked`/`completed`/`cancelled`/`active`/`all`），本地与远端共用同一校验，未知值列出合法值。
- `open_work` 纯任务名查询命中唯一活跃任务时返回 `suggested_task` 与可直接执行的 `open`，多命中返回 `has_more_tasks`；候选路径仍然零写入。
- `scripts/release.py --changelog X.Y.Z` 归档 CHANGELOG（幂等）；发布工作流在提交版本前调用，并在上传后断言 `.whl` 与 `tar.gz` 齐备，失败自动开 issue。
- 安装时把托管规则指纹写入 `.workspace/config.json`，不再依赖硬编码的历史哈希列表分辨用户自定义规则。

### 修复

- `save_work_checkpoint` 校验失败时回滚已写入的 checkpoint ref，同一 revision 可重试；快照索引与 ref 写入收拢到同一项目锁内。
- `create_job` 的幂等记录改为任务落盘后写入，并校验脏记录（缺失或指向别的任务时重建），不再永久 `NOT_FOUND` 或返回错任务。
- `read_sent_version` 按 `sent_id` 直接定位，不再受前 100 条发送记录限制。
- `receive_source(copy_id=...)` 收件即关闭对应 checkout，工作稿的 `move`/`delete` 不再被永久阻塞。
- 检索索引对损坏的历史事件逐条容错并记录 `failures`；解析重试成功后不再误清 stat 签名缓存；历史事件按文件签名增量解析。
- HTML 抽取支持省略 `</td>`/`</tr>` 的合法 HTML5，正文不再重复收录标题与单元格文本；`search` 先 `strip` 再分流，`limit`/`offset` 严格校验。
- `update_project` 与创建共享名称规范（NFC、去空白、禁止路径分隔符、重名冲突）并在项目锁内完成。
- 记忆条目的存在性判定移入锁内，并发删除返回 `NOT_FOUND`；保存与删除复用同一次扫描。
- `Timeline` 与工作稿共用规范路径锁键，坏替代事件不再重复出现在待审与历史视图。
- `load()` 区分"文件不存在"（`NOT_FOUND`）与"数据损坏"（`INVALID_DATA`）；空路径统一返回 `INVALID_SCOPE`。
- 远端存储取消嵌套重试（最坏 24 次 `lark-cli` 子进程降到 10 次），`reconcile` 回写本地项目镜像并标注派生数据不回写；迁移不再覆盖用户 `status_note`。
- Windows 共享读取助手 `read_shared_bytes` 覆盖运行期文件读取，避免与原子替换撞共享冲突。
- 工具清单收敛：`READ_OPERATIONS` 只保留已注册的只读工具，`WARM_OPERATIONS` 扩到 52 项，Codex 安装的默认放行清单补齐到 58 项。

### 运维

- `scope` 允许省略 `topic_ids`（按 `[]` 处理），非空仍拒绝。
- 删除死代码：`Workflow.session`、`GitStore.file_oid`、`Projects.get` 不可达分支、CLI `--json`、`.workspace/registry`/`logs` 目录创建。

## [0.3.0] - 2026-12-02

### 变更

- `open_work` 打开任务时按 intent 本地匹配未绑定的个人场景并附 `scenario_candidates`（≤3 条），Agent 相关时 `read_scenario`/`apply_scenario` 复用做法；无匹配或已绑定时不返回该字段，零额外开销。
- 新增内置办公技能 `aiws-docx` / `aiws-xlsx`：Agent 用本机 python-docx / openpyxl 在受控工作副本上生成或编辑真实 Word / Excel 文件（公式、样式、中文字体），经 `checkout_draft` / `commit_draft` 保存。技能随安装分发到 Codex 插件、豆包技能 ZIP 和 Claude 工作区 `.claude/skills/`，按需加载，不用时不占上下文。
- 移除 `feishu_stage_job` 操作与 `Feishu.stage_job`，飞书适配仅保留只读的 `feishu_query`。
- `migrate_feishu` 新增显式 `adopt_staging` 参数；删除 `JOB-0012` 硬编码特例，未显式指定的未托管远端行一律拒绝。
- 升级支持 `AIWS_UPGRADE_SHA=<40 位提交>` 钉住已评审版本；发布包校验 SHA-256 并限制条目数、单文件与解压总量。
- `create_project` 返回值标注 Git 未启用并给出启用提示（默认行为不变）。
- 完成任务时两种部署都要求 `verification`：每条验收条件一条证据，`criterion` 必须逐项匹配；`path`/`hash` 可留空（决策类任务），填写则必须成对并校验文件。
- 任务有已发布成果时，至少一条证据必须指向该成果的内容。
- `checkpoint_job` 不再接受 `artifacts`、`sources`：成果与来源只能由 `save_artifact` / `publish_file` 写入。
- `list_projects` 不再写 `.workspace/registry/projects.json`（该文件无读取方）。

### 修复

- MCP 工具超时按操作区分（读 60s、写 180s、备份 600s、升级 900s），超时返回 `TIMEOUT` 而不是伪装成入口不可用。
- `mark_context_read` 一次列出观察树，不再按路径重复执行 `ls-tree`。
- 时间线事件一律写入完整的结构化块（含 `memory: null` 的普通事件），不再被当成 `legacy` 自由文本污染项目记忆。
- 正文中的 `<!--` 在写入时单向转义为 `<\!--`，摘要含事件终止符也不会再让记录静默降级。
- `doctor` 与 `list_jobs` 遇到损坏的 `job.json` 时返回结构化问题清单，不再抛出 `KeyError`。
- 任务记录缺少必需字段时，错误信息指明具体字段名。
- 升级激活后自动为既有项目补建 `记忆/条目/` 与 `记忆/MEMORY.md`（`init` 幂等回填，升级记录含 `memory_backfill`）；工作区 `AGENTS.md` 为定制版本时，升级记录与重装输出均提示合并新规则——条目记忆（`save_memory_note`）等能力依赖规则更新才会被 Agent 使用，不再静默跳过。

### 新增

- `move_work_file`：在工作稿与过程材料之间移动，字节不变；存在未提交 checkout 或待决发布时拒绝。
- `delete_work_file`：删除工作稿或过程材料，旧字节进入历史；成果正本不可删除。
- CLI `--debug`：失败时把 traceback 输出到 stderr，stdout 仍为 JSON。
