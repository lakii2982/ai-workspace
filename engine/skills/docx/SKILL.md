---
name: aiws-docx
description: 创建或修改 Word（.docx）工作稿时使用。用本机 python-docx 直接在任务工作稿目录生成或编辑真实 Word 文件，并用 manage_task 保存检查点。
---

# Word 工作稿

先通过 `workspace_context` 获取任务真实目录（`directories.abs.drafts_dir`），直接在本机编辑该目录下的 `.docx` 文件，不要把 Markdown 当 Word 交付。完成后用 `manage_task(action='update', ...)` 更新检查点。

## 生成

用 `{{PYTHON}}` 运行脚本（该环境已装 python-docx）：

```python
from pathlib import Path
from docx import Document

target = Path('<drafts_dir>') / '方案.docx'
target.parent.mkdir(parents=True, exist_ok=True)
doc = Document()
doc.add_heading('标题', level=1)
doc.add_paragraph('要点一', style='List Bullet')
table = doc.add_table(rows=2, cols=3)
table.style = 'Table Grid'
doc.save(target)
```

- 结构用样式表达（Heading、List Bullet、Table Grid），不用空行、星号或全角空格排版。
- 中文正文设置字体：`doc.styles['Normal'].font.name` 之外，还要设 East Asian 字体（`rPr` 的 `w:eastAsia`，如"宋体"或"PingFang SC"）。
- 需要引用原件数据时先用 `search_documents` / `read_document` 读取，再写入正文。

## 修改既有文档

- 先读取目标 `.docx` 的段落、表格数量与样式，定位后做最小改动，保留原有格式。
- 不重建整篇覆盖；只增删改需要的段落、表格行或文字。
