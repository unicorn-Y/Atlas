---
name: docx
description: "Word 文档：创建、读取文本与表格、批注、修订标记、按文本替换、导出 PDF。"
version: 1.0.0
category: productivity
triggers:
  - pattern: "docx|word文档|Word 文档"
  - pattern: "创建.*文档|生成.*文档|编辑.*文档|Word.*报告"
  - command: "/docx"
dependencies:
  mcp_servers:
    - filesystem
  python_packages:
    - python-docx
    - Pillow
author: Atlas
tags: [docx, word, documents, tables, images, header-footer, pdf]
related_skills: [xlsx, pptx, pdf]
---

# DOCX Skill

用 python-docx 创建、读取和修改 Word 文档。创建规范的 block 字段与 Atlas 内置
`create_document` 工具兼容；PDF 导出复用 `core/atlas/office` 的 LibreOffice 管线。

## When to Use

- 生成报告、合同、说明文档等 `.docx` 文件（标题/段落/列表/表格/图片/分页/页眉页脚）
- 读取 Word 文档的正文、表格、页眉页脚，供摘要或检查
- 按文本批量替换（例如改名、改年份），保留段落与表格结构
- 读取或添加批注，读取/写入/接受/拒绝修订（tracked changes）
- 把 DOCX 导出为 PDF
- NOT for: 复杂排版还原（页边距、样式表、目录）请直接用 Word/WPS；扫描件 OCR 用 `pdf` 技能；原生 Office UI 编辑不在范围内

## Prerequisites

```bash
# Atlas 仓库内使用 core 虚拟环境
C:/Users/youdu/Atlas/core/.venv/Scripts/python.exe -m pip install python-docx Pillow
```

所有脚本在缺少依赖时会打印对应的 `pip install` 命令。PDF 导出需要本机安装
LibreOffice（`soffice`）；也可用环境变量 `ATLAS_SOFFICE` 或 `SOFFICE_PATH` 指定
`soffice.exe`。未安装 LibreOffice 时脚本会明确报错并提示手动导出。

## Instructions

### Quick Reference

| Task | Command |
|------|---------|
| 创建文档 | `python scripts/docx_create.py spec.json -o report.docx` |
| 内联 JSON 创建 | `python scripts/docx_create.py --json '{"blocks": [...]}' -o report.docx` |
| 读取（JSON） | `python scripts/docx_read.py report.docx` |
| 读取（纯文本） | `python scripts/docx_read.py report.docx --format text` |
| 按文本替换 | `python scripts/docx_replace.py report.docx --replace "旧文本=新文本"` |
| 用映射文件替换 | `python scripts/docx_replace.py report.docx --replacements map.json -o updated.docx` |
| 列出批注 | `python scripts/docx_comments.py report.docx --list` |
| 添加批注 | `python scripts/docx_comments.py report.docx --add "请补充数据来源" --quote "本季度营收"` |
| 列出修订 | `python scripts/docx_track_changes.py report.docx list` |
| 插入/删除修订 | `python scripts/docx_track_changes.py report.docx insert --paragraph 3 --text "（待核实）"` |
| 接受/拒绝全部修订 | `python scripts/docx_track_changes.py report.docx accept -o final.docx` |
| 转 PDF | `python scripts/docx_to_pdf.py report.docx -o report.pdf` |

所有 `-o/--output` 的父目录会自动创建；输出文件已存在时需加 `--overwrite`。

### 创建：spec.json

```json
{
  "title": "2026 年季度报告",
  "header": "内部资料",
  "footer": "第 {page} 页 / 共 {pages} 页",
  "blocks": [
    {"type": "heading", "text": "概览", "level": 1},
    {"type": "paragraph", "text": "本季度营收同比增长 12%。", "bold": true},
    {"type": "bullets", "items": ["要点 A", {"text": "子要点", "level": 1}]},
    {"type": "table", "header": true, "rows": [["季度", "营收"], ["Q1", "100"]]},
    {"type": "image", "path": "chart.png", "width": 5.5},
    {"type": "page_break"}
  ]
}
```

支持的 block：

| type | 字段 |
|------|------|
| `title` | `text`（标题样式） |
| `heading` | `text`, `level`（1-6） |
| `paragraph` | `text`, `style`（可选样式名）, `bold`, `italic` |
| `bullets` / `list` | `items`（字符串或 `{"text","level"}`）, `style`: `bullet`/`number` |
| `table` | `rows`（二维数组）, `header`（首行加粗并跨页重复）, `style` |
| `image` | `path`（相对 spec 所在目录）, `width`, `height`（英寸） |
| `page_break` | 无 |

顶层 `title` 会写入文档属性并生成 Title 段落；`header`/`footer` 支持
`{page}`、`{pages}` 页码字段。命令行 `--title`、`--header`、`--footer` 可覆盖 spec 值。

### 读取

`docx_read.py` 默认输出 JSON：每段的 `index`/`style`/`text`、每个表格的
`rows`/`row_count`/`column_count`、以及 `headers`/`footers`。`--format text`
输出便于人读的提纲。

### 替换

```bash
python scripts/docx_replace.py report.docx --replace "2025=2026" --replace "旧公司名=新公司名"
python scripts/docx_replace.py report.docx --replacements map.json --ignore-case -o updated.docx
```

替换覆盖正文、表格（含嵌套表格）、页眉和页脚；`--replacements` 接受
`{"旧文本": "新文本"}` JSON 对象。省略 `-o` 时原地修改，输出中的
`replacements` 是实际替换次数。

### 批注与修订

`docx_comments.py` / `docx_track_changes.py` 直接编辑 OOXML 的
`comments.xml` 与 `w:ins`/`w:del` 标记，其余 ZIP 成员原样保留：

- 批注锚定到正文段落：用 `--paragraph N`（1 起）或 `--quote "唯一文本"` 定位；
  同一段落命中多段文本时脚本会要求改用 `--paragraph`。
- 修订支持 `insert`（在段末插入带作者/时间的 `w:ins`）与 `delete`
  （把段落 run 包进 `w:del` 并转 `w:delText`）；`accept`/`reject` 处理全文。
- 默认原地修改，`-o` 输出到新文件；写回是原子替换，源文件不会留下半成品。
- Agent 侧等价工具是 `review_document`（action: list/list_revisions/add/insert/delete/accept/reject）。

### 转 PDF

```bash
python scripts/docx_to_pdf.py report.docx
python scripts/docx_to_pdf.py report.docx -o out/report.pdf --overwrite
```

## Pitfalls

- python-docx 不重新分页、不计算页码；`{page}`/`{pages}` 是 Word 打开时更新的域。
- 跨 run 的替换会把段落文本合并到第一个 run，段落内局部字体格式可能丢失。
- 图片路径相对 JSON 文件所在目录；不存在时脚本会报出解析后的绝对路径。
- LibreOffice 不在 PATH 时优先设置 `ATLAS_SOFFICE`，不要复制 `soffice.exe` 单独放置。
- 读取不会提取文本框、脚注中的文字；批注正文用 `docx_comments.py --list` 单独读取。
- 修订的定位按整段处理；需要局部文字级修订时先用 `--quote` 确认段落，再在 Word 里微调。
