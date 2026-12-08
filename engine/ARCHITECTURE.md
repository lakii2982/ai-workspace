# AI WorkSpace 架构设计（v2）

AI WorkSpace 的核心定位是 **Agent 友好的本地项目文件管理与跨会话任务续接层**，保持单机即开即用、职责清晰、零重复造轮。

## 1. 数据权威与存储分层

- **磁盘目录即文件唯一权威**：项目目录布局为 `项目/PRJ-XXXX_<名称>/{资料,工作,成果,记忆}`；任务目录位于 `工作/JOB-XXXX_<标题>/{工作稿,过程材料}` 与 `成果/JOB-XXXX_<标题>/`。Agent 直接读写任务目录文件，不再维护易撕裂的 `job.artifacts` 镜像清单、事件日志与恢复目录。覆盖或软删前旧文件自动归档至 `.history/`，正式定稿覆盖前归档至 `历史版本/`。
- **单一本地 SQLite（`.workspace/aiws.sqlite`，WAL 模式）**：统一管理项目注册表（`NFC + casefold` 唯一键）、任务状态与扩展 `metadata`、会话绑定、文件快照与任务基线（`file_snapshots` / `task_file_baselines`）、发布与发送台账（`publications`），以及跨格式文档全文索引（`doc_files` / `doc_chunks` / `doc_fts`）。所有连接在 `finally:` 中显式关闭，兼容 Windows。
- **人类可自由编辑的统一 Markdown 记忆**：`项目/.../记忆/<slug>.md` 与全局 `模板/<slug>.md` 使用轻量 frontmatter + Markdown 正文，容忍人类直接用文本编辑器改动或省略 frontmatter。

## 2. 入口与工具职责分离

- **进程内直连 Service**：stdio MCP server 在进程内直接调用 `Service(workspace).call(...)`，无多进程冷启动与转发线程。
- **按客户端能力分层暴露 MCP 工具**：
  - **本地 Agent（8 个领域工具）**：`workspace_context`、`manage_project`、`manage_task`、`manage_memory`、`publish_deliverable`、`search_documents`、`read_document`、`sync_feishu`。本地 Agent 直接用自身文件/编辑/终端工具操作任务目录，消除命名和职责冲突。
  - **桌面沙箱客户端（`--with-fs`，共 10 个工具）**：额外提供 `workspace_write_file` 与 `workspace_file_op`。
- **增量文件快照取代影子 Git**：使用 `(mtime_ns, size, sha256)` 对比上次任务基线返回 `changed_since_checkpoint`，零外部 Git 依赖、无残留观察 refs。

## 3. 文档提取与检索

- 全部文档（MD/TXT/HTML/DOCX/XLSX/PDF）从内存 `io.BytesIO` 直接解析，无临时文件二次落盘。
- 解析前执行资源上限检查（单文件 ≤ 20 MiB、ZIP 解压 ≤ 200 MiB、PDF ≤ 200 页、XLSX ≤ 50,000 单元格、文本 ≤ 200 万字符）。
- PDF 遇单页无文本（如扫描封面/签章页）跳过并附告警，继续提取其余可文本页面；全篇无文本才报 `PARSE_LIMITED`。
- 中文检索采用 `unicode61` 配合 unigram+bigram 分词与原文精确校验，稳定支持 1~2 字及长词检索。

## 4. 强制一次性 v1→v2 迁移与飞书同步

- **强制迁移**：当 v2 核心遇到 `schema_version == 1` 的旧工作区时，在工作区排他锁下自动完成元信息备份（不动业务大文件）、活跃飞书全量拉取、损坏/ID 不符任务隔离（`.workspace/migrations/quarantined/`）、重名消歧、四套记忆合并与 SQLite 原子提交；失败时整库回滚保持 v1 现场无损。
- **解耦飞书同步（`feishu_sync.py`）**：本地 SQLite 始终是唯一主权威。飞书多维表仅同步人类可读字段，允许团队在飞书直接修改状态或标题；按字段哈希增量 `push` / `pull`，双向并发修改显式返回 `conflicts`，全流程受统一 `deadline` 约束。
