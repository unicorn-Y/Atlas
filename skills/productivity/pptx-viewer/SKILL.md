---
name: pptx-viewer
description: "PowerPoint 查看器：打开 .pptx，按 slide 锚点读标题/要点/备注并跟随演示位置。"
version: 1.0.0
category: productivity
triggers:
  - pattern: "查看.*pptx|打开.*PPT|演示文稿.*查看器|pptx.*预览"
  - command: "/pptx-viewer"
dependencies:
  mcp_servers: []
  python_packages:
    - python-pptx
author: Atlas
tags: [pptx, powerpoint, viewer, slides, notes]
related_skills: [pptx, docx-viewer, pdf-viewer, xlsx-viewer]
---

# PPTX Viewer Skill

在 Atlas 文档查看器面板中逐页讨论演示文稿。

## When to Use

- 用户要求查看/点评某几页幻灯片
- 需要读取演讲者备注或页面要点
- 需要把用户当前页（`slide:N`）作为上下文
- NOT for：新建/重排幻灯片用 `pptx` 技能；导出 PDF 用 `export_pdf`

## Instructions

1. `document_viewer` + `action="open"` + `path`：返回 `outline`（每页标题）、
   `slide_count`、`document_id`。
2. `action="text"` + `anchor="slide:3"` 读取该页标题、要点与备注。
3. 搜索用 `action="search"`；跳转用 `action="show"` + `anchor="slide:N"`。
4. 只读需要的页，不要一次拉取全部幻灯片。

## Viewer Contract

- 面板入口：`POST /api/office/viewer/open|text|search|show|check`
- Agent 入口：`document_viewer`
- 锚点：`slide:1` 起；大纲返回 slide 标题索引
- 需要看版式时用 `office_render` 渲染该页为 PNG