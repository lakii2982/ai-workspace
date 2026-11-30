---
name: aiws-docx
description: 创建或修改 Word（.docx）工作稿时使用。用本机 python-docx 在受控工作副本上生成或编辑真实 Word 文件，再提交保存。
---

# Word 工作稿

生成与编辑都在 `checkout_draft` 返回的工作副本上进行，完成后 `commit_draft` 保存。不要直接写项目的 `工作稿/` 目录，也不要把 Markdown 当 Word 交付。

## 流程

1. 新建：`checkout_draft(jid, project_id, name, create=true)`，`name` 以 `.docx` 结尾。修改既有主稿：同名调用但不带 `create`。
2. 用返回的 `path`（工作副本绝对路径）运行本机 Python 生成或修改文档。
3. `commit_draft(jid, copy_id)` 保存，用回包的 `job_revision` 继续后续保存与检查点。

## 生成

用 `{{PYTHON}}` 运行脚本（该环境已装 python-docx）：

```python
from docx import Document

doc = Document()
doc.add_heading('标题', level=1)
doc.add_paragraph('要点一', style='List Bullet')
table = doc.add_table(rows=2, cols=3)
table.style = 'Table Grid'
doc.save('<工作副本路径>')
```

- 结构用样式表达（Heading、List Bullet、Table Grid），不用空行、星号或全角空格排版。
- 中文正文设置字体：`doc.styles['Normal'].font.name` 之外，还要设 East Asian 字体（`rPr` 的 `w:eastAsia`，如"宋体"或"PingFang SC"），否则部分客户端显示为默认西文字体。
- 一页交付物先列要点再生成，控制篇幅，避免溢出到第二页。

## 修改既有文档

- 先读一遍副本结构（段落、表格数量与样式），定位后做最小改动，保留原有格式。
- 不重建整篇覆盖；只增删改需要的段落、表格行或文字。
