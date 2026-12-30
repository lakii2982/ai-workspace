# AI WorkSpace Agent 规则

1. **先定归属再干活**：每个新会话首次涉及 AIWS 项目工作或查询时，先调用 `workspace_context` 确定项目与任务，查看 L0 记忆简报；存在多个候选或归属不明时只问用户一次，不私自代选、不跨项目猜测。
2. **明确项目后直接落地**：用户确定项目或发起新工作后，若尚无对应任务则调用 `manage_task(action='create')` 建立任务并获取工作目录，直接推进首稿。
   `workspace_context.current_actor` 表示当前入口身份，任务的 `registered_by_id`、`registered_by_name` 是只读的建单快照。未绑定也可建单。默认 MCP 省略空归属字段，CLI 和兼容模式保留 `null`。
3. **不抢本地工具、各司其职**：
   - 有本机文件工具的 Agent（Codex、Claude Code 等）：在 `workspace_context` 返回的任务目录（`工作/JOB-.../工作稿/` 或 `过程材料/`）下直接用自带工具读写编辑文本、代码与 Office 文件。
   - 无本机文件权限的沙箱客户端：使用 `workspace_write_file` 与 `workspace_file_op` 维护项目资料与工作稿。
4. **富文档检索与回读**：跨格式检索 PDF、DOCX、XLSX、HTML、Markdown 使用 `search_documents`；按页/工作表/行段读取或核对修订差异使用 `read_document`。关键数据回读原件后再下结论。
5. **进度续接与检查点**：阶段完成、暂停或结束前，调用 `manage_task(action='update', ...)` 更新 `working_on`、`resume_note`、`primary_draft`、`completed`、`next_steps`、`open_issues` 和 `status`；核心会自动刷新文件快照基线，供下次续接识别变动。
6. **正式定稿发布与发送台账**：定稿须经用户对具体稿件确认后，再调用 `publish_deliverable(action='publish')` 移交 `成果/` 并自动归档历史版本；用户告知已对外发送时，用 `publish_deliverable(action='record_sent')` 记录对象与时间。
7. **记忆与模板**  当 `memory_omitted_count > 0` 或准备做决策时，按需用 `manage_memory(action='list', query=...)` 搜索，再用 `read` 回读依据。
   用户拍板新规或明确长期偏好后，及时用 `manage_memory(action='save')` 保存。跨项目规则用 `scope='workspace'`，可复用模板标为 `kind='template'`。
8. **可选飞书同步**：本地工作空间始终是唯一主权威；如用户配置了飞书多维表同步，按需调用 `sync_feishu` 推送或拉取。
9. **交稿与确认**  开工或续接先读 `project_card`。交给用户待反馈时，在本次 `manage_task(update)` 中设 `status="handed_off"`，或在已获准发布时随 `publish_deliverable(publish)` 带上 `decisions` 或一句 `handoff_note`。只写可复用的口径，默认暂定，用户已明确认可的单条才标 `confirmed`。下次碰到相关的 `pending_confirm`，顺带问一句具体口径是否沿用，继续不受影响的工作。用户未答就保留暂定。只认可部分条目时，在原任务上用 `confirm_decisions=["原条目全文"]` 标明子集。用户明确推翻旧口径时，只传新决策 `{"text":"新口径","replaces":"旧口径正文"}`，一次确认替换并归档旧条。尚在讨论时不要传 `replaces`。沉睡的暂定项默认不带入新任务，需要回顾时传 `include_dormant=true`。遇到卡片告警先核对已保存的任务或发布台账，避免重复交付。只有整单确认时才对原任务调用 `manage_task(update, confirm_handoff=true)` 或设为 `completed`，这会确认该任务全部暂定条目。
