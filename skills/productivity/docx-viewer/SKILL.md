---
name: docx-viewer
description: "Word 文档查看器：在工作区打开 .docx，读取大纲/段落窗口、搜索定位、跟随用户锚点。"
version: 1.0.0
category: productivity
triggers:
  - pattern: "查看.*docx|打开.*Word|Word.*查看器|docx.*预览"
  - command: "/docx-viewer"
dependencies:
  mcp_servers: []
  python_packages:
    - python-docx
author: Atlas
tags: [docx, word, viewer, outline, anchors]
related_skills: [docx, pdf-viewer, pptx-viewer, xlsx-viewer]
---

# DOCX Viewer Skill

在 Atlas 文档查看器面板中打开并讨论 Word 文档，而不是把整篇文档塞进上下文。

## When to Use

- 用户要求“打开/查看这份 Word”，或需要在回复中引用某个段落
- 需要先看大纲再决定读哪一段（长文档、合同、报告）
- 需要在查看器中跳到锚点、搜索关键词、检查外部修改
- NOT for：创建/改写文档内容用 `docx` 技能；PDF 文件用 `pdf-viewer`

## Instructions

1. 调用 `document_viewer` 工具，`action="open"`、`path` 为工作区相对路径。
   返回 `document_id`、`outline`、段落/表格数量与当前 `viewer` 状态。
2. 读取正文时用 `action="text"`，可带 `anchor`（如 `p:12`）与 `max_chars`；
   一次只取一个窗口，窗口不够再按锚点继续。
3. 定位关键词用 `action="search"` + `query`；把命中的 anchor 用
   `action="show"` 呈现给用户。
4. 用户可能在面板里移动位置；`action="open"`（带 `document_id`）或
   `action="check"` 可确认当前视图与文档是否被外部修改。
5. 写入/批注/修订仍走 `docx` 技能的 `review_document` 等工具。

## Viewer Contract

- 面板入口：`POST /api/office/viewer/open|text|search|show|check|documents`
- Agent 入口：`document_viewer`（同一 `office.document_service` 会话）
- 返回字段：`document_id`、`revision`、`outline`、`viewer.anchor`
- 不返回文件二进制；需要原始字节时用查看器的分块读取接口