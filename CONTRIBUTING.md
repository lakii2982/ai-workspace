# 贡献指南

本仓库面向 Agent 协作。开发契约以 [AGENTS.md](AGENTS.md) 为准，本文件是给人类读者的摘要。

## 本地准备

开发检查需要 Node.js（CI 使用 22）。`make check-adapters` 可单独检查三个桌面脚本，并用临时绑定验证 Claude 和 DSH。macOS 的 JXA 选择器只检查语法。

```sh
./install.sh "$HOME/AI WorkSpace Dev/Workspace" --agent cli
make bootstrap
make check
```

`install.sh` 会准备 `engine/.venv` 和同级数据目录；`make bootstrap` 设置 Git hooks。之后每次提交前跑 `make check`。

## 分支与提交

- 从 `origin/main` 切短生命周期分支：`feat/…`、`fix/…`、`refactor/…`、`test/…`、`docs/…`、`chore/…`、`ci/…`、`build/…`。
- 提交使用 Conventional Commits：`<type>(<scope>): <说明>`，scope 可用 `upgrade`、`mcp`、`install`、`desktop`、`schema`。
- 一个 PR 只做一件事。PR 标题就是 squash 后的提交标题。
- 不直接推送 `main` / `stable`，不 force push 已推送分支。

## PR

1. 推送分支，`gh pr create --fill`。
2. 等 CI 全绿：`gh pr checks <编号> --watch`。
3. 版本准备 PR 还需主人在 Orca 同意。由 Agent 执行 `gh pr merge <编号> --squash --delete-branch`。

改动涉及安装、升级或桌面打包时，合并前额外跑 `make verify-install`。

## 环境与发布

| 通道 | 来源 | 说明 |
|---|---|---|
| dev | 功能分支 | 临时工作区，允许坏 |
| preview | `main` | 用 `make verify-install` 在临时目录验收 |
| stable | 已发布 tag | 用户 `aiws upgrade` 的默认来源 |

版本变更走 `release/vX.Y.Z` PR。全绿并取得主人在 Orca 的同意后，由 Agent squash 合入。等 main 的 `ci-gate` 通过后从 main 手动触发 `release.yml`。工作流完成双包干净安装验证和 Draft 资产核验后公开 Release，最后快进 stable。详见 [发布流程](AGENTS.md#发布)。

## 数据兼容

`engine/upgrade-schema.txt` 是升级器认可的工作区数据契约，只允许加法变更。需要破坏性变更时，另开 PR：更新 token、在 `engine/aiws/migration.py` 写迁移、补兼容测试，并说明旧版本如何处理。

修改 `engine/upgrade-schema.txt`、`engine/aiws/db.py` 的建表定义、DDL 或 SQLite 版本号时，同一 PR 须同时更新 `engine/aiws/migration.py` 和 `engine/tests/test_migration.py`（或 `test_migration_*.py`）。

## 定时审计

每周日北京时间 04:23 或手动运行 Scheduled audit，独立执行 Apple Silicon 测试与安装冒烟、依赖锁定一致性检查和漏洞审计。它不参与 PR 门禁。依赖检查覆盖 Linux、macOS、Windows 的 Python 3.11 和 3.12，包含测试依赖。

## 不要提交

`.env`、凭据、用户 Workspace 数据、`.aiws-releases/`、虚拟环境。
