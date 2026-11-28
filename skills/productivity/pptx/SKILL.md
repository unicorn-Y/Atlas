---
name: pptx
description: "PowerPoint 演示文稿：创建多页幻灯片、读取文本、追加/修改、转 PDF。"
version: 1.0.0
category: productivity
triggers:
  - pattern: "pptx|ppt|PowerPoint|幻灯片|演示文稿"
  - pattern: "做.*PPT|生成.*演示|修改.*幻灯片"
  - command: "/pptx"
dependencies:
  mcp_servers:
    - filesystem
  python_packages:
    - python-pptx
    - Pillow
author: Atlas
tags: [pptx, powerpoint, slides, presentation, images, notes]
related_skills: [docx, xlsx, pdf]
---

# PPTX Skill

用 python-pptx 创建、读取和追加/修改 PowerPoint 演示文稿。创建规范的 slide 字段与
Atlas 内置 `create_presentation` 工具兼容；PDF 导出复用 `core/atlas/office` 的
LibreOffice 管线。

## When to Use

- 生成多页演示文稿：标题页、标题+正文、项目符号、图片、演讲者备注
- 读取既有 PPTX 的全部文本、表格、图片数量与备注
- 向已有演示文稿追加 slide，修改标题/正文/备注，或删除 slide
- 把 PPTX 导出为 PDF
- NOT for: 复杂动画、母版设计、SmartArt、精确版式还原；这些请用 PowerPoint/WPS

## Prerequisites

```bash
C:/Users/youdu/Atlas/core/.venv/Scripts/python.exe -m pip install python-pptx Pillow
```

脚本缺少依赖时会打印对应的 `pip install` 命令。PDF 导出需要 LibreOffice
（`soffice`），可用 `ATLAS_SOFFICE` 或 `SOFFICE_PATH` 指定；未安装时会明确报错并提示手动导出。

## Instructions

### Quick Reference

| Task | Command |
|------|---------|
| 创建演示文稿 | `python scripts/pptx_create.py spec.json -o deck.pptx` |
| 内联 JSON 创建 | `python scripts/pptx_create.py --json '{"slides": [...]}' -o deck.pptx` |
| 读取（JSON） | `python scripts/pptx_read.py deck.pptx` |
| 读取（纯文本） | `python scripts/pptx_read.py deck.pptx --format text` |
| 追加 slide | `python scripts/pptx_edit.py deck.pptx --append extra.json -o deck2.pptx` |
| 改标题/备注 | `python scripts/pptx_edit.py deck.pptx --set-title 1="新标题" --set-notes 1="讲稿"` |
| 改项目符号 | `python scripts/pptx_edit.py deck.pptx --set-bullets 2="第一点|第二点"` |
| 删除 slide | `python scripts/pptx_edit.py deck.pptx --delete 3` |
| 转 PDF | `python scripts/pptx_to_pdf.py deck.pptx -o deck.pdf` |

所有 `-o/--output` 的父目录会自动创建；输出文件已存在时需加 `--overwrite`。

### 创建：spec.json

```json
{
  "title": "2026 产品规划",
  "slides": [
    {"layout": "title", "title": "2026 产品规划", "subtitle": "产品部"},
    {"layout": "content", "title": "目标", "bullets": ["增长 20%", {"text": "重点客户", "level": 1}]},
    {"layout": "content", "title": "架构", "image": "arch.png", "notes": "讲一下架构图"}
  ]
}
```

slide 字段：

| 字段 | 说明 |
|------|------|
| `layout` | 名称或索引：`title`/`content`/`section`/`two_content`/`comparison`/`title_only`/`blank`，也可用模板中的 layout 名称或整数索引 |
| `title` | 标题文本 |
| `subtitle` | 副标题（title layout 的第二个占位符） |
| `bullets` | 字符串数组，或 `{"text": "...", "level": 1}` 数组 |
| `image` | 图片路径字符串，或 `{"path","left","top","width","height"}`（英寸） |
| `notes` | 演讲者备注 |

顶层 `title` 写入演示文稿属性。图片路径相对 JSON 文件所在目录。

### 读取

`pptx_read.py` 默认输出 JSON：每页的 `layout`、`title`、`shapes`
（text 段落及 level / picture / table）和 `notes`。`--format text` 输出带缩进的提纲。

### 修改与追加

```bash
python scripts/pptx_edit.py deck.pptx --append extra.json -o deck2.pptx
python scripts/pptx_edit.py deck.pptx --set-title 1="新标题" --set-bullets 2="要点一|要点二"
python scripts/pptx_edit.py deck.pptx --set-notes 1="讲稿内容" --delete 3 -o updated.pptx
```

- `--append` 接受与 `pptx_create.py` 相同的 `{"slides": [...]}` 或 slide 数组；
  `--append-json` 可直接传内联 JSON（与 `--append` 二选一）。
- `--set-title`、`--set-bullets`、`--set-notes` 使用 `SLIDE=TEXT`，slide 从 1 开始；
  `--set-bullets` 用 `|` 分隔多条。
- `--delete` 可重复；所有编号都基于修改前的原始页序。
- 省略 `-o` 时原地修改。追加和修改可同时进行（追加的 slide 从末尾开始编号）。

### 转 PDF

```bash
python scripts/pptx_to_pdf.py deck.pptx
python scripts/pptx_to_pdf.py deck.pptx -o out/deck.pdf --overwrite
```

## Pitfalls

- `layout` 依赖模板默认版式；自定义模板的版式名称可用 `pptx_read.py` 输出的 `layout` 字段查看。
- `--set-bullets` 会清空正文占位符后重写，原有文字样式（颜色、字号）不保留。
- `--delete` 的编号按修改前计算；删除 3 和 5 后不要再用新页序重复调用同一次脚本。
- python-pptx 不渲染动画和切换效果，导出 PDF 时也只呈现静态页面。
- LibreOffice 缺失时无法导出 PDF；用 `ATLAS_SOFFICE` 指定路径或手动用 PowerPoint/WPS 导出。
