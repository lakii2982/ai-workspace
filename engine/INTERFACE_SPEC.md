# 接口与数据契约

## Git 主动上下文接口

- initialize_project_git(project_id)：显式启用项目根独立 Git；不变更框架根仓库。
- prepare_work_context(project_id?,jid?,session_id?,intent='',detail='brief')：定位优先 jid、绑定session、明确项目；返回 identity/project_brief/task_context/git_status/observation/git_changes/memory/memory_references/reading_queue/coverage/expand。观察可创建Git对象但不推进任务revision；无Git项目仍可读背景。
- resume_job/resume_session：保留任务结果字段，并附带快速接续的 work_context，只读取目标任务，不扫描任务列表或刷新检索索引。默认接续的 timeline memory 受预算限制，`memory.resume_budget` 说明 totals、omitted 与 full 展开入口，`progress` 保留主稿工作位置、下一步和未完事项，`attention` 给出待审/阻塞计数。明确的单项目可返回主稿位置、Git 观察和已读资料的变化；无法确定唯一主稿或项目时不猜。若受控保存已落盘但清单未保存，返回 `recovery` 和 `recover_artifacts` 下一动作，只扫描该任务的恢复日志。需要完整项目上下文时，调用显式入口 prepare_work_context 或 get_project_overview。
- get_project_overview(project_id,detail='brief')：完整分页聚合后裁剪，coverage提供省略数和任务revision。
- read_project_file(project_id,path,commit=None)：项目相对路径，读取当前观察或指定Git版本；返回文本/locator/chunks及readability，不要求artifact登记。
- compare_project_file(project_id,path,before,after=None)：提取前后文本与diff；受限格式不会伪造差异。
- list_project_memory(project_id,query='',categories=None,view='current',limit=20,offset=0)、read_project_memory(project_id,event_id,include_history=true)：区分当前、tentative、legacy、pending_review。历史由 Git 及事件关系保留。历史视图的待审事件按事件 ID 去重，只在 `pending_review` 中返回。
- append_timeline增加memory={category,state,reason,supersedes}；category支持decision/constraint/conclusion/experience/hypothesis/question，state支持established/tentative/resolved/withdrawn。未知正文改动不静默当现行结论。
- mark_context_read(jid,observation_commit,paths,lease_token?)：按文件及实际观察版本记录阅读确认，推进任务revision。
- save_work_checkpoint(jid,revision,context_patch?,patch?,lease_token?)：创建快照后更新任务；在此之前业务文件与记忆已保存。文件保存/提交回包的 `job_revision` 是下一步应传的 revision。context_patch 只允许 working_on/resume_note/working_files/memory_refs/reviewed_files/base_commit/checkpoint_commit/checkpoint_ref；未知字段拒绝并列出可用字段。单稿无需重复传 `primary_draft`/`draft_sha256`/`source`：可省略 context_patch，或传 `working_files:[{path:'工作/.../工作稿/报价.md',role:'主稿'}]`；path 可为项目相对路径，也可直接复用写入回包的工作区相对 path，核心从已保存清单推断版本。
- Git快照保存refs/aiws/observations及checkpoints；不改HEAD/分支/真实index。文件变更以Git blob为版本；旧manifest和受控发布校验不因此删除。

## NEXT 任务编排

- `get_orchestration(jid)` 返回 `{job_id,revision,orchestration}`。已有任务尚未保存编排图时返回 `orchestration:null`，读取不改写旧记录。
- `save_orchestration(jid,revision,plan,lease_token?)` 使用任务的当前 revision 保存整个 NEXT WorkGraph。保存成功后推进任务 revision，返回上述结构。任务的其他写入也会推进同一 revision。发生 `CONFLICT` 时，先重读再重新计算改动。任务已有认领或由飞书协调器管理时，必须传有效租约。已成功应用的同任务、同基线 revision、同租约参数和同图内容重试，返回当前权威状态并附 `replayed:true`，不再推进 revision。
- WorkGraph 顶层包含 `jid`、`title`、`workRoot`、`version`、`createdAt`、`updatedAt`、`nodes`、`events`，可选 `delivery` 和 `halt`。`version` 是 NEXT 的图版本，CAS 参数使用回包中的任务 `revision`。Core 验证任务归属、受控目录绝对路径、节点 ID、来源及无环依赖，原样保留运行记录、历史尝试、证据和事件。工作区代理设置和未决接单由 NEXT 管理。
- 已有任务数据沿用原 schema。需要接续旧 NEXT 本地任务图时，客户端先读取任务与当前 revision，核对原图的 jid、受控工作目录，再用同一接口保存该图。工作区搬迁后，旧绝对路径须由客户端按原任务归属确认并重新绑定；Core 不会静默替换路径。该接口只保存编排状态，成果发布、业务验收和任务状态仍由各自的 Core 接口处理。

## open_work 会话入口

- open_work(intent, project?, jid?, session_id?, query='', request_id?, create_project=false, new_task=false)：聊天会话的统一工作入口。intent 必填并在每个响应中原样返回；project 接受项目 ID、名称或别名（大小写不敏感）；显式 jid 与显式 project 优先于 session 绑定。参数：intent(str)、project(str,可选)、jid(str,可选)、session_id(str,可选)、query(str,默认'')、request_id(str,可选)、create_project(bool,默认false)、new_task(bool,默认false)。
- status=opened：显式项目/别名唯一命中、已绑定 session 或显式 jid 时返回 work（与 resume_job 相同结构的接续载荷，含 work_context/scenarios/publication_decisions/context_entry），只读取目标任务，不扫描任务列表；created 报告本次是否新建了项目或任务。显式项目下唯一进行中任务视为相关工作直接打开；多任务命中返回候选。intent 与未绑定到该任务的个人场景标题本地匹配（子串或字符二字组重叠，纯本地、不调用模型）时附 `scenario_candidates`（≤3 条 scenario_id/version/title 与使用说明）；无匹配或场景已绑定时省略该字段，零额外开销。
- status=candidates：project/jid/session 均无法定位时返回有界项目候选（≤8，附 has_more_projects）、原始 intent 与 created={'project':false,'task':false}；提供 query 时附跨项目任务线索（含 project_ids 归属）。query 只命中唯一活跃（未 completed/cancelled）任务时附 `suggested_task`（jid/project_id/title/status）与可直接执行的 `open`（operation=open_work、intent、jid、project），且 `match=task`；这只是建议，仍不绑定会话、不写检查点。多任务命中返回 `tasks`、`has_more_tasks=true` 与 `match=ambiguous`；零命中保留项目候选。歧义（多项目/多任务/别名撞名）返回 match=ambiguous 与可区分候选；未知 project 返回 unknown_project 与近似候选。候选路径零写入：不创建项目、任务、会话文件或创建请求；即使工作区只有一个项目也不代选。
- 创建必须显式且幂等：new_task=true 且提供 request_id 才创建任务——标题取 intent 首行（≤80 字符），goal 保存完整 intent，scope 为单项目，复用 create_job 的 request_id 契约（同参重试返回原任务并带 replayed=true；同 request_id 不同参数返回 CONFLICT）。不同 request_id 是不同工作，绝不静默挂到已活跃任务上。缺 request_id 报 INVALID_ARGUMENT，不产生部分写入。
- create_project=true 仅在名称/别名/ID 均未命中时按名称创建项目（命中即复用；PRJ- 前缀只作查找不作创建名）。该路径属于工作区级分配，走独占 gate 锁。
- 会话只在成功打开时绑定；session 已绑定其他任务时打开新工作不改绑（state=elsewhere，附显式 bind_session 切换提示），候选路径原样报告绑定状态（bound/unbound）。
- 跨项目任务在 work_context.project_candidates 列出目标项目，context_entry 指向 prepare_work_context；目标项目必须显式选择。旧数据（缺 context/directory_name 的 job、旧 session 文件）直接兼容。

## 项目记忆条目（Claude 风格）

每个项目在 `记忆/` 下同时保存两类记忆：`TIMELINE.md` 是只追加的任务事件（上一节的 timeline memory），`MEMORY.md` 与 `条目/` 是长期事实。条目一条记忆一个 Markdown 文件，frontmatter 为 `name`、`description`、`metadata.type`（user/feedback/project/reference，可附 `created`、`updated`、`source`），正文用 `[[名称]]` 互链。文件是权威，`MEMORY.md` 由核心根据文件重建；手工改动索引会在 `index_drift` 中报告，下一次写入时修复。

- list_memory_notes(project_id,query='',types=None,detail='index'|'full',limit=20,offset=0)：返回索引文本、按名称/标题/描述/正文匹配的条目、类型计数、`needs_review` 清单、断链和索引漂移。detail=full 附带正文；分页上限 100。
- read_memory_note(project_id,name)：返回单条正文、链接解析、反向链接与当前 hash，供更新或删除前读取。
- save_memory_note(project_id,name,description,type,content,source=None,expected_hash=None)：新建或更新。已存在的条目必须带当前 hash，否则 `CONFLICT`；`name` 为小写字母、数字、短横线或中文的 slug（≤64）；`description` 单行（≤200）；`content` ≤20000 字符；feedback 与 project 正文必须包含 `**Why:**` 与 `**How to apply:**`。相同内容重试返回 `replayed=true`。
- delete_memory_note(project_id,name,expected_hash=None)：hash 必须匹配当前文件。条目已不存在时返回 `NOT_FOUND`。删除后重建索引，并返回仍指向它的 `backlinks`。
- 分工：时间线保存带 sources、日期、责任人和后续的事件与 supersede 演进，默认只返回当前有效结论；记忆条目保存跨任务仍成立的当前真相。决定先写时间线，影响以后工作时再蒸馏为记忆条目，`source` 约定为 `event:<事件ID>`（不校验事件是否存在，便于先写条目后补事件）；同一事实不重复叙述。
- prepare_work_context 的 `memory_notes`（索引与条目描述）和 get_project_overview 的 `memory_notes` 用于接续时加载记忆；时间线记忆仍是 `memory`/`memory_digest`，两者独立维护。
- `记忆/` 不进入检索索引：记忆是上下文，不是来源证据。需要作为证据的事实应回读原件并记录指纹。

所有入口共享 Service。CLI 成功返回 `ok=true` 和 `result`，失败返回 `ok=false` 和 `error`，退出码为 1。`aiws_core/aiws` 默认定位同级 `Workspace/`，可用 `--workspace` 或 `AIWS_WORKSPACE` 显式定位。CLI 默认输出 JSON。

基础命令：init；project list/create --name；index update；search --query --project（可重复）--company --professional；source read；job create/list/resume/checkpoint；artifact save；backup；restore；doctor。非快捷参数以 --params JSON 传入。通用 `call 操作名 --params JSON` 与 MCP 对应同名业务操作。

`doctor` 默认执行全量检查，包括逐个核对任务产物的 SHA-256。`doctor --fast` 保留工作区元数据、SQLite、项目、任务和产物文件存在性检查，跳过产物内容校验，并返回 `mode: "fast"`。

操作参数：
- create_job: title(str), goal(str), scope(object), acceptance(list[str],可选), agent(str,可选)
- resume_job: jid(str), detail('brief' | 'full', 默认 brief), section(str, 可选), cursor(str, 可选), project_id(str, 可选)
- `checkpoint_job(jid, revision, patch, reopen=false, lease_token?, completed_mode='replace')`。CLI 和 Service 接受顶层 `completed_mode`，MCP 将该选项放在 `patch` 中。两处同时提供时以 `patch` 中的值为准。
- search_sources: query(str), scope(object) 或 project_id(str), limit(int,默认20), offset(int,默认0), strict(bool,默认false)。MCP 已由 open_work 选定单项目时可改传 project_id。MCP 的两种形式必须二选一，缺失则返回可操作的 INVALID_ARGUMENT。CLI 与核心使用下述 scope 对象。查询去除首尾空白后匹配。limit 须为 1 到 100 的整数，offset 须为非负整数，违规返回 INVALID_ARGUMENT。常规搜索枚举当前范围，未变化的本地文件用设备、文件标识、大小与修改/状态时间复用已有索引。strict=true 或显式 index update 重新校验文件内容。read_source 引用前始终回读原件并核对指纹。旧索引在首次访问时自动补齐派生缓存。
- read_source: source_id(str), scope(object) 或 project_id(str), expected_hash(str,可选)。MCP 的 scope/project_id 选择与 search_sources 相同；复核已保存的引用时传入当时的 sha256，原件换版后返回 STALE_INDEX。
- save_artifact: jid(str), relative(str), content(str)或content_base64(str), expected_hash(str|null,默认null表示必须不存在), confirm(bool,默认false), purpose(str,默认draft)
- receive_source: jid(str), project_id(str), name(str,单个文件名), content(str)或content_base64(str)或copy_id(str)，三者严格互斥；expected_hash(str|null,默认null表示必须不存在), confirm(bool,默认false), lease_token(str,可选), source_ref(str,可选)。聊天附件原件收件：宿主把实际读到的字节按文件名存入项目 资料/，也可仅传 `checkout_draft` 返回的受控副本 ID；后者逐项核验任务、项目、文件名和副本相对路径，绝不读取任意主机路径，且不会创建工作稿。宿主未能读取原始附件链接时必须如实告知用户，不得凭空生成内容。新收原件标记为 original。同一工作同内容重试复用首次登记。替换旧文件需 confirm=true 及旧指纹，历史原文保留。source_ref 记录原始附件出处（如聊天文件标识）写入历史事件。收件后按既有检索链路 search_sources/read_source 回读；原件变化按 STALE_INDEX 回查；范围隔离与 search_sources 相同。
- recover_artifacts: jid(str), lease_token?(str)。仅从受控保存留下的 committed journal 回填缺失 artifact 清单。当前文件 hash、任务 scope 和记录的 artifact 必须全匹配，绝不覆盖或回滚人工改动；飞书启用时仍须有效租约，远端 pending 仍按 reconcile_remote 处理。
- restore: archive(str), destination(str,必须为不存在目录)

scope 必须包含 include_company(bool)、include_professional(bool) 和 project_ids(list[str])。topic_ids 可省略，默认为 []，显式提供时也只接受 []。未明确范围不全库回退。工作草稿默认不索引；正式成果归入项目范围。查询阶段SQL过滤，回读再次校验范围、路径和原件hash。

job.json schema_version=1：job_id/title/goal/status/last_agent/updated_at 为必填字符串；scope为必填对象；revision为正整数；acceptance/completed/next_steps/open_issues/decisions为字符串数组；artifacts为path/hash/purpose/status字符串对象数组；sources为source_id/locator/hash字符串对象数组。所有字段必填，未知schema拒绝而非猜测迁移。checkpoint禁止变更ID和scope；当前变更scope需创建新任务。HANDOFF从权威状态派生。快照先写，job.json原子替换为提交点；不能将未提交快照当成最新状态。

关键错误：INVALID_SCOPE、INVALID_ARGUMENT、NOT_FOUND、INVALID_DATA、CONFLICT、OUT_OF_ROOT、PARSE_UNSUPPORTED、PARSE_LIMITED、PARSE_ERROR、STALE_INDEX、CONFIRMATION_REQUIRED、INVALID_STATE、SCHEMA_UNSUPPORTED、DELIVERABLE_REQUIRED。

知识路径为空或只指向工作区根目录时返回 INVALID_SCOPE，read_project_file 同样拒绝空路径和项目根目录。读取任务交接包等 JSON 状态时，文件缺失或父路径不可用作目录返回 NOT_FOUND，JSON 损坏或其他读取失败返回 INVALID_DATA。

检索跳过损坏的历史事件，并在 `search_sources` 的 `index.failures` 或 `update_index` 的 `failures` 报告路径。常规搜索对未变化的损坏 JSON 只报告一次，严格刷新会重新校验。HTML 的标题和单元格分别保留专用定位符，正文块收录其余文本。

DELIVERABLE_REQUIRED：任务转completed时，若 工作/JOB/工作稿/ 仍有非空文件而对应 成果/JOB/ 无已发布文件（不含 历史版本/），拒绝完成。定稿用publish_file移交成果，不交付的移入过程材料；无文件任务不触发。检索更新的解析失败通过result.index.failures报告；消费者必须检查。源文档指令不具备授权效力。

跨进程并发保护在 Windows 使用 LockFileEx，在 macOS/Linux 使用 flock。锁随进程退出释放。历史记录 prepared/committed；发现prepared事件应核对当前hash，不能自动认定已提交。Agent用其他文件工具直接修改业务文件不在入口保护范围。

Windows 并发创建目录时，路径解析可能为普通盘符或 UNC 路径附加扩展前缀。入口统一可安全转换的路径拼写，同一文件使用同一个锁键。

## 任务、时间线和飞书适配接口

- list_jobs: project_id/query/status 可选，limit 默认20最大100，offset默认0。`status` 只接受 `new`、`in_progress`、`review`、`blocked`、`completed`、`cancelled`、`active`、`all`：`active` 表示未 completed/cancelled（默认），`all` 与省略/null 等价表示不加状态条件；其他值（含空串）在本地与远端模式一律返回 `INVALID_ARGUMENT` 并列出合法值。返回 items/has_more/next_offset；不返回附件和历史。旧完整列表显式 call list_jobs_full。
- `resume_job` 默认返回 brief，包括 `omitted`、`expand` 和未校验的 `integrity`。`omitted` 的键为有省略内容的字段名，每项包含 `shown`（整数）、`total`（整数）和 `reason`（字符串）。顶层文本最多保留 800 字符，显示数与总数按字符计。列表按条目计，`completed` 保留最近 3 条。完成记录总数为 5 时，`omitted.completed` 为 `{"shown":3,"total":5,"reason":"latest 3 of 5"}`。`expand` 仍提供 `{"operation":"resume_job","jid":"JOB-0001","detail":"full"}`，完整读取会校验产物 hash 并受聚合回包预算约束。超过 16 KiB 的 brief 会先压缩，保留 `omitted`、主要工作位置、待审出版标识和 `brief_budget.expand`。
- 简版恢复在两种情况下包含 `status_hint`。任务状态为 `new` 且 `revision > 1`，或任务状态为 `new` / `in_progress` 且有 `completed` 条目同时 `next_steps` 为空。调用方可据此核对进展并更新任务。其余情况省略该字段。
- append_timeline: project_id/event_id/event_date/record_date/kind/summary/status/impact/owner/next_action/sources/expected_hash。项目内原子追加；旧hash冲突拒绝；相同事件重试去重；不确认建议为事实。
- feishu_query: entity=projects或jobs，key/value精确过滤，limit默认20最大100，offset分页。
- `.workspace/feishu.json` 保存资源坐标，不存凭据。CLI用户凭据由lark-cli维护。单协调工作空间锁不提供多主机并发保障。

## 回包预算与分页

- Service 的读取操作共享 64 KiB 默认预算。`AIWS_RESULT_BUDGET` 接受整数字节数，限制在 8–256 KiB，无法解析的值使用默认值。体积按 `{"ok": true, "result": …}` 的 UTF-8 JSON 字节数计算。写入操作保持原有回包。
- 聚合读取超过预算时，依次将列表正文裁到 800 字符、缩短列表前缀、略去可再取的次要段，再缩短长说明。原有简版字段与分页统计仍可用于判断哪些内容已展开。常规小回包沿用原有序列化形态。
- `list_project_memory`、`search_sources`、`list_decisions`、`list_sent` 的正文预览最多 800 字符。缩短的条目带 `text_truncated: true`，可通过 `expand` 按事件 ID、源 ID、决定 ID 或发送记录 ID 回读。决定和发送记录的展开使用原列表工具的 `decision_id` 或 `sent_id`，传入 `project_id` 及可选 `jid`。超长的完整读取还可继续分段。
- 顶层 `truncation` 以字段名或斜线分隔路径为键，值为 `{"shown": 5, "total": 40, "reason": "list truncated"}`。路径里的 `~0` 和 `~1` 分别代表 `~` 和 `/`。文本按字符计数，列表按条目计数，其他省略字段按字段计数。预算裁剪的 `reason` 取 `text truncated`、`list truncated`、`section omitted` 或 `section paginated`。任务简版还会透传 `omitted` 中的原因，例如 `latest 3 of 5` 或 `item text truncated`。仅列表条目正文被裁剪时，列表的 `shown` 与 `total` 相同，逐条字符数见 `truncation` 中的条目路径。进一步压缩回包时，已有 `omitted` 项随实际显示数量更新，保留原始总数。
- 有裁剪时，顶层 `expand` 是动作数组，例如 `[{"operation":"resume_job","jid":"JOB-0001","section":"memory"}]`。调用时用 `operation` 选择工具，其余属性作为入参。分页列表仍可用 `next_offset`，偏移按实际保留的条目数推进。偏移为空且仍需继续时，使用 `expand` 中的动作。
- `resume_job(jid, section=..., cursor=..., project_id=...)` 支持 `work_context`、`memory`、`reading_queue`、`artifacts`、`integrity`。分别对应完整记录的 `work_context`、`work_context.memory`、`work_context.reading_queue`、`artifacts`、`artifact_integrity`。多项目任务读取项目记忆或阅读队列时，须传入范围内的 `project_id`。
- 首次按段读取时省略 `cursor`。继续时原样传入 `next_cursor`，直到它为 `null`。游标绑定当前读取与数据版本，内容变更后从第一页重新取。每页 `items` 包含 `{"path":["items",0],"value":{…}}` 这样的原值。按 `path` 将值写回对象或数组即可重建，空路径代表根值。单个字符串超过一页时，条目使用 `{"path":[…],"offset":0,"text":"…"}`，按字符偏移原样拼接。分页的 `total` 和截断计数是这些可重建条目的数量。
- 对其他聚合读取，可调用 `read_result_page(read_operation, arguments, cursor?)`。它重读原操作并使用同一分页格式返回原值，仅接受读取操作。超预算的编排图和已校验的发送版本字节使用该入口完整取回。

## 状态管理、成果发布与迁移

- list_projects(query='',limit=20,offset=0)：items/has_more/next_offset。
- create_job增加request_id；飞书启用后必须提供项目范围及request_id。重复请求复用同一任务。
- checkpoint_job、save_artifact增加lease_token；飞书启用后必需。
- `checkpoint_job` 的 `patch` 按传入的完整列表替换 `acceptance`、`completed`、`next_steps`、`open_issues`、`decisions` 和 `verification`。省略字段时保留其原值，在替换模式中传 `[]` 会提交空列表。`completed_mode="append"` 会将传入的 `completed` 按顺序追加到原列表，精确匹配的字符串去重。追加其他列表时，先读取完整任务并使用最新 `revision` 提交合并后的完整列表。
- `checkpoint_job` 成功回包的 `list_changes` 以本次 `patch` 中传入的 `completed`、`next_steps`、`open_issues`、`decisions` 为键。每项的 `before`、`after` 为更新前后的条目数。`completed` 的 `added`、`removed` 按精确字符串的实际增减次数计数，回包同时提供本次使用的 `completed_mode`。其他列表的 `added`、`removed` 均为 `null`。
- `patch.status` 可设为具体状态或 `auto`。`auto` 在更新后有 `open_issues` 或任务仍被视为阻塞时推导 `blocked`。阻塞标记默认取决于原状态是否为 `blocked`，可用 `patch.blocked` 布尔值覆盖。该值只参与本次推导，有未解决问题时仍判为阻塞。其次，有 `completed` 条目且 `next_steps` 为空时推导 `review`。其余情况推导 `in_progress`。推导结果须通过状态转换与写入校验，完成须显式提交 `completed`。回包中的 `status_source` 取 `explicit`（传入具体状态）、`auto`（传入 `auto`）或 `unchanged`（省略状态）。
- 各状态可原地保存。转入 `completed` 时校验验收条件、阻塞项、验收证据和交付物。状态迁移如下。

  | 当前状态 | 可迁移到 |
  | --- | --- |
  | `new` | `in_progress`、`review`、`blocked`、`cancelled` |
  | `in_progress` | `review`、`completed`、`blocked`、`cancelled` |
  | `review` | `in_progress`、`completed`、`blocked`、`cancelled` |
  | `blocked` | `in_progress`、`review`、`cancelled` |
  | `completed` | `in_progress`（需 `reopen=true`） |
  | `cancelled` | 终态 |

- record_task_feedback(jid,feedback,lease_token?)：记录只对当前任务有效的一次性用户意见，不写入项目记忆；相同文本重试返回 `replayed=true`。跨任务仍有效的项目约定继续使用 `save_memory_note(type='project' 或 'feedback')`。
- prepare_handoff(jid,note,requested_agent='',independent_review=false)：生成可带走的接续包，默认建议当前 Agent 继续。点名接收者只记录请求，不把未验证可用性称为已送达。独立复核会明确等待独立接收者。read_handoff 读取接续包，accept_handoff 仅记录已绑定 AIWS 会话的 `claimed_by_bound_session`，不证明外部渠道送达或人工接收；用户明确确认后以 acknowledge_handoff 单独记录 `human_acknowledged`。
- claim_job(jid,owner,revision,ttl=1800)：返回lease.token及新revision。renew_claim(jid,revision,token,ttl)；release_job(jid,revision,token,next_steps)。TTL 30..7200秒。
- resolve_job(project?,query='',jid?)：唯一时返回task；多匹配返回候选，不自动选择。
- bind_session(session_id,jid)、resume_session(session_id)：绑定稳定任务身份，恢复读取远端最新状态。
- get_project(project_id)：返回 `state_hash`。update_project(project_id,expected_hash,patch)：可改 `name`、`aliases`、`status`、`status_note`、`goal`、`owner`，沿用原路径和 ID。改名和新建共用名称校验，去除首尾空白并做 Unicode NFC 规范化。空名称、路径分隔符、`.` 和 `..` 返回 `INVALID_NAME`，重名返回 `CONFLICT`。别名也去除首尾空白并做 NFC 规范化，按原顺序去重，空别名返回 `INVALID_ARGUMENT`。
- write_work_file(jid,project_id,name,content,kind='draft',expected_hash?,lease_token?)，kind为draft/process。成功回包附 `job_revision`（不写入 artifact 清单），直接用于下一步 checkpoint 的 revision CAS；`commit_draft` 同样返回它。
- publish_file(jid,project_id,source,source_hash,name,expected_hash?,confirm=false,lease_token?)：具体源版本确认后发布，旧目标进入历史版本。任务已关闭（completed/cancelled）时无需租约即可发布，用于存量成果物迁移；confirm=true 仍必须由用户对具体版本给出。
- record_sent(jid,project_id,name,source_hash,channel='',evidence_path?,evidence_hash?,lease_token?)：只记录用户已经发送的已发布成果版本，不会发送、登录或查询外部渠道。无凭据时保留为 `user_statement`；可将已放入项目资料且 hash 匹配的渠道回执作为 `channel_receipt`。传入渠道名本身不构成外部核实。list_sent 按记录时间倒序，按文件名和精确 hash 查询，并返回当前或归档的精确版本。`read_sent_version(project_id,sent_id)` 按记录 ID 读取对应版本，查找范围覆盖项目的全部发送记录。
- move_work_file(jid,project_id,source,target_kind,name?,expected_hash,lease_token?)：在工作稿与过程材料之间移动，字节不变。expected_hash 必填；目标已存在、源已变化、存在未提交的 checkout 或待决发布时拒绝。
- delete_work_file(jid,project_id,relative,expected_hash,lease_token?)：只允许 工作/ 下；删除前旧字节写入 history/files；成果正本不能删除，改版请用新版本发布。
- completed要求verification数组与acceptance等长、逐项匹配criterion；path与hash必须成对（决策类任务可留空），填写时校验范围与指纹；任务已有已发布成果时，至少一条证据的hash必须指向该成果。阻塞未清空时拒绝完成。本地与飞书模式规则相同。
- migrate_feishu(assignments={},activate=false)：备份后逐项比对远端读回与本地原状态；activate切换权威。rollback_feishu：回读最新状态再切回本地，不删除远端记录。
- reconcile_remote：回读prepared操作，只确认确实匹配的远端结果；未知结果保持未解决。

飞书“执行数据”“数据指纹”为系统维护列，普通视图隐藏；不包含业务文件正文。附件/来源清单存本地内容寻址manifest，远端只存其hash。项目表与任务表的“状态”均为single select。所属项目ID为单向link，所属项目名称为lookup只读列。英文状态映射在remote_store.py中定义。

单协调主机按任务或项目锁定冲突的读-检查-写；工作空间级维护仍独占。远端字段比对检测入口外修改，仍不声称飞书 API 提供原子 CAS，也不支持不同协调主机并行写入。远端成功但本地中断后，manifest和pending回执用于恢复。恢复副本默认offline staging，不自动写远端。

日期时间字段契约：任务表「更新时间」「认领有效期」为 datetime，style.format=`yyyy-MM-dd HH:mm`。CLI CellValue 为带时区 RFC3339 或 null；更新时间从 canonical updated_at 转换，租约 expires 从 Unix 秒转换；UTC 毫秒归一化后比较，时区偏移等价不算漂移，真实时刻变化仍拒绝。执行数据保留原始精度与数据指纹；空租约不写 epoch。项目表暂无时间值字段。

## 员工桌面端

- `checkout_draft(jid,project_id,name,lease_token?,create=false)` 返回基于磁盘当前内容的副本路径与 ID，创建新文件时指定 create。员工附件上传到这个受控副本后，调用 `receive_source(jid,project_id,name,copy_id=...)` 将实际字节直接收为项目 `资料/` 的 original，供 search_sources；它不会伪造工作稿。`commit_draft(jid,copy_id,lease_token?)` 仅用于真正的工作稿。两个入口都只读取 copy_id 对应的任务副本，不接受任意本机路径。收件或提交成功即关闭 checkout，解除该副本对工作稿移动和删除的阻塞。使用已提交的副本收件，或使用已收件的副本提交稿件，会返回 `INVALID_STATE`。
- `request_publication(jid,project_id,name,target_name,reason,lease_token?)` 生成绑定源和目标版本的决定事项。`list_decisions(project_id,jid?,state?,limit?,offset?)` 可分页。用户审阅后 `resolve_publication(jid,project_id,decision_id,approve,source_hash,note?,lease_token?)` 处理指定版本。被新版替换的源稿确认时标为 superseded。
- `save_scenario(jid,title,instructions,reason,confirmed?,expected_version?,scenario_id?,lease_token?)` 保存已泛化的模板、步骤和验收示例。更新时携带原版本及长期修改确认。`list_scenarios` 和 `read_scenario` 用于检索或读取旧版。`apply_scenario(jid,scenario_id,version?,lease_token?)` 将版本固定到任务。任务接续返回 scenarios 与 publication_decisions。
- MCP 的 `verify_desktop_binding` 读取当前握手中的客户端名称和版本；CLI `call list_host_bindings` 可查看历史连接。首次连接记录不代表重启或弹窗测试已通过。

## 框架问题反馈

- `report_issue(title, details, steps?, expected?, component?, confirm=false, include_environment=true, client?)`：用户同意后把框架自身的问题提交到上游仓库。`confirm=false` 只返回 `requires_confirmation`、`repository`、`issue`（标题与正文）和 `submission`，不写文件、不联网；Agent 把标题和正文展示给用户，用户同意后再带 `confirm=true` 调用。
- 提交方式：本机 `gh` 已安装并通过 `gh auth status` 时执行 `gh issue create --repo <仓库> --title <标题> --body-file -`，返回 `status=submitted` 和 Issue `url`；否则返回 `status=manual` 和预填好的新建 Issue 链接，由用户点开提交。`gh` 提交失败同样降级为链接，并在 `submission.error` 记录异常类型。
- 提交记录写入 `.workspace/feedback/reports/<报告ID>.json`，并附一份同名 `.md`；记录 `status`、`url`、`fingerprint` 与完整正文。相同标题和正文已经成功提交时返回原结果并带 `replayed=true`，不重复创建。
- 正文环境块只含框架版本、系统版本、Python 版本、工作空间格式、提交时间和客户端名称；不含工作空间路径、项目名称、文件名或文件内容。`include_environment=false` 可省略整个环境块。
- 默认仓库为 `lakii2982/ai-workspace`，可用环境变量 `AIWS_ISSUE_REPO=owner/name` 覆盖（用于开发实例或镜像）。
- 参数上限：`title` 120 字符、`details` 8000、`expected` 2000、`component` 200、`steps` 20 条且每条 500；`title` 会折叠为单行。

读回主稿时可将写入回执中的 path 直接交给 read_project_file，也可以传项目相对路径或已选项目内的绝对路径。返回的 sha256 对应实际回读的字节。
