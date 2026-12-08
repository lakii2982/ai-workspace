---
name: aiws-xlsx
description: 创建或修改 Excel（.xlsx）工作稿时使用。用本机 openpyxl 直接在任务工作稿目录生成或编辑真实 Excel 文件，并用 manage_task 保存检查点。
---

# Excel 工作稿

先通过 `workspace_context` 获取任务真实目录（`directories.abs.drafts_dir`），直接在本机编辑该目录下的 `.xlsx` 文件，不要用 CSV 冒充 Excel 交付。完成后用 `manage_task(action='update', ...)` 更新检查点。

## 生成

用 `{{PYTHON}}` 运行脚本（该环境已装 openpyxl）：

```python
from pathlib import Path
from openpyxl import Workbook
from openpyxl.styles import Font

target = Path('<drafts_dir>') / '报价.xlsx'
target.parent.mkdir(parents=True, exist_ok=True)
wb = Workbook()
ws = wb.active
ws.append(['品名', '单价', '数量', '金额'])
ws['D2'] = '=B2*C2'          # 合计用公式，不写死数值
ws['B2'].number_format = '#,##0.00'
ws.column_dimensions['A'].width = 24
for cell in ws[1]:
    cell.font = Font(bold=True)
wb.save(target)
```

- 合计、小计、税额等派生值一律写公式（`=SUM(...)`、`=B2*C2`），用户改数字后自动更新。
- 金额、日期设 `number_format`，列宽按内容调整，表头加粗。
- 需要引用原件数据时先通过 `search_documents` / `read_document` 回读，不凭记忆填数。

## 修改既有表格

- 先用 `read_document` 或 openpyxl 读取工作表名、表头和公式分布，定位后做最小改动。
- `read_document` 返回公式原文；有缓存值时会同时显示。缓存值来自文件上次保存时的计算结果。
- 分页时将返回的 `next_start` 原样作为下次请求的 `start`，沿用同一文件和工作表，直到 `has_more` 为 false。单元格内容较长时，下一页可能继续返回同一个单元格的后续文本。
- 保留既有公式与格式；只在需要的单元格写值或公式，不整表重写。
