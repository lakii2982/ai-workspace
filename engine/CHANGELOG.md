# 变更记录

## [未发布]

### 兼容性变更

- 任务简版回包的 `omitted` 各字段值由提示字符串改为包含 `shown`、`total` 和 `reason` 的对象。调用方将原来用于展示的字符串读取改为 `.reason`，用 `.shown` 和 `.total` 读取数量。兼容旧版时可按值类型分别解析。按原有 `expand` 指令展开完整任务。

### 变更

- 任务检查点支持按顺序追加 `completed` 并按精确字符串去重。回包提供本次更新的列表计数，包括完成记录实际增删数量。
- 任务支持 `new → review` 和 `in_progress → completed`。检查点可传 `status="auto"` 推导阶段，完成仍需显式提交并通过验收和交付校验。检查点回包提供 `status_source`，任务摘要在进展与阶段可能不一致时提供 `status_hint`。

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
