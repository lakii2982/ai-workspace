# 在 Agent 会话里开始工作

在这个工作空间打开支持 AIWS 的 Agent（如 Codex、Claude Code），像交代工作一样说出需求：

> 帮我把秋季采购的报价和交期整理成一页文档。

Agent 会调用 `workspace_context` 定位项目和任务目录：

| 目的 | 你可以怎么说 |
|---|---|
| 检索原件依据 | “这里的交期出自哪份资料哪一页？” |
| 隔天续接 | “接着改秋季采购那份报价，补充最新交期。” |
| 定稿发布 | “刚看的版本可以定稿了。” |
| 沉淀记忆/模板 | “以后报价比对都按这个格式出，记下来。” |

项目内的目录分工：
- `资料/`：存放原件与参考资料（支持 PDF / DOCX / XLSX / HTML / Markdown / TXT 检索与分页回读）
- `工作/JOB-.../`：保存 `工作稿/` 与 `过程材料/`，本地 Agent 可直接在此编辑
- `成果/JOB-.../`：保存用户确认后的正式定稿，旧版自动进入同级 `历史版本/`
- `记忆/`：保存普通 Markdown 格式的项目事实、决定与偏好，可随时手工编辑

## 查看安装与运行状态

从默认安装的 `Workspace/` 运行以下命令（自定义路径在子命令前加 `--workspace "<路径>"`）：

```sh
../aiws_core/aiws doctor
../aiws_core/aiws project list
../aiws_core/aiws task list
```

Windows 从同一目录执行 `..\aiws_core\aiws.cmd doctor`。更多细节见 [日常工作流程](https://github.com/lakii2982/ai-workspace/blob/main/engine/USER_GUIDE.md) 与 [接口契约](https://github.com/lakii2982/ai-workspace/blob/main/engine/INTERFACE_SPEC.md)。
