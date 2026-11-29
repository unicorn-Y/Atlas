---
name: xlsx-viewer
description: "Excel 查看器：打开 .xlsx，按工作表/单元格锚点读取公式与值、搜索并跟随选区。"
version: 1.0.0
category: productivity
triggers:
  - pattern: "查看.*xlsx|打开.*Excel|工作簿.*查看器|xlsx.*预览"
  - command: "/xlsx-viewer"
dependencies:
  mcp_servers: []
  python_packages:
    - openpyxl
author: Atlas
tags: [xlsx, excel, viewer, sheets, formulas]
related_skills: [xlsx, docx-viewer, pdf-viewer, pptx-viewer]
---

# XLSX Viewer Skill

在 Atlas 文档查看器面板中按工作表讨论电子表格，区分公式与缓存值。

## When to Use

- 用户要求查看某个工作表/单元格区域或公式
- 需要先确认公式重算结果再回答数字问题
- 需要读取用户当前选区/工作表锚点
- NOT for：写入/批量改表用 `xlsx` 技能；公式重算用 `office_recalculate`

## Instructions

1. `document_viewer` + `action="open"` + `path`：返回 `outline`（工作表名）、
   `sheet_count`、`document_id`。
2. `action="text"` + `anchor="sheet:Sheet1"` 读取解析后的单元格文本；
   公式以解析器给出的形式为准，需要缓存值时先 `office_recalculate`。
3. 搜索用 `action="search"` + `query`；跳转用 `action="show"` + `anchor`。
4. 大表只读目标区域，不要请求整个工作簿。

## Viewer Contract

- 面板入口：`POST /api/office/viewer/open|text|search|show|check`
- Agent 入口：`document_viewer`；读取原始结构也可用 `read_office`
- 锚点：工作表锚点由解析器返回，直接透传
- 外部修改检查：`document_viewer` + `action="check"`