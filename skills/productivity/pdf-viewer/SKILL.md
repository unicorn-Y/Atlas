---
name: pdf-viewer
description: "PDF 查看器：打开工作区 PDF，按页/大纲读取文本、搜索并跟随页面锚点。"
version: 1.0.0
category: productivity
triggers:
  - pattern: "查看.*pdf|打开.*PDF|PDF.*查看器|pdf.*预览"
  - command: "/pdf-viewer"
dependencies:
  mcp_servers: []
  python_packages:
    - pypdf
author: Atlas
tags: [pdf, viewer, pages, outline]
related_skills: [pdf, docx-viewer, pptx-viewer, xlsx-viewer]
---

# PDF Viewer Skill

在 Atlas 文档查看器面板中打开并讨论 PDF，用页面锚点引用原文。

## When to Use

- 用户要求查看/引用 PDF 的某一页或某段文字
- 需要在长 PDF 中搜索关键词、跳转到命中页
- 需要检查文件是否被外部程序修改
- NOT for：生成/合并/拆分 PDF 用 `pdf` 技能

## Instructions

1. `document_viewer` + `action="open"` + `path`：返回 `outline`、
   `page_count`、`document_id` 与 `viewer`。
2. 读正文用 `action="text"`，页面锚点形如 `page:3`；一次窗口 24 KiB，
   不够再带返回的锚点继续。
3. 搜索用 `action="search"`，再用 `action="show"` + `anchor="page:N"` 定位。
4. 页数很多时先看大纲/前几页，不要一次性请求全文。

## Viewer Contract

- 面板入口：`POST /api/office/viewer/open|text|search|show|check`
- Agent 入口：`document_viewer`
- 页面锚点：`page:1` 起；大纲锚点由解析器返回，直接透传即可
- 不返回二进制；需要页图时用 `office_render` 渲染 PNG 后走视觉