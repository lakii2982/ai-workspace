---
name: aiws-xlsx
description: 创建或修改 Excel（.xlsx）工作稿时使用。用本机 openpyxl 在受控工作副本上生成或编辑真实 Excel 文件，再提交保存。
---

# Excel 工作稿

生成与编辑都在 `checkout_draft` 返回的工作副本上进行，完成后 `commit_draft` 保存。不要直接写项目的 `工作稿/` 目录，也不要用 CSV 冒充 Excel 交付。

## 流程

1. 新建：`checkout_draft(jid, project_id, name, create=true)`，`name` 以 `.xlsx` 结尾。修改既有主稿：同名调用但不带 `create`。
2. 用返回的 `path`（工作副本绝对路径）运行本机 Python 生成或修改表格。
3. `commit_draft(jid, copy_id)` 保存，用回包的 `job_revision` 继续后续保存与检查点。

## 生成

用 `{{PYTHON}}` 运行脚本（该环境已装 openpyxl）：

```python
from openpyxl import Workbook
from openpyxl.styles import Font

wb = Workbook()
ws = wb.active
ws.append(['品名', '单价', '数量', '金额'])
ws['D2'] = '=B2*C2'          # 合计用公式，不写死数值
ws['B2'].number_format = '#,##0.00'
ws.column_dimensions['A'].width = 24
for cell in ws[1]:
    cell.font = Font(bold=True)
wb.save('<工作副本路径>')
```

- 合计、小计、税额等派生值一律写公式（`=SUM(...)`、`=B2*C2`），用户改数字后自动更新。
- 金额、日期设 `number_format`，列宽按内容调整，表头加粗。
- 需要引用原件数据时先经 `search_sources` / `read_source` 回读，不凭记忆填数。

## 修改既有表格

- 先读副本的工作表名、表头和公式分布，定位后做最小改动。
- 保留既有公式与格式；只在需要的单元格写值或公式，不整表重写。
