---
name: xlsx
description: "Excel 工作簿：创建多表/公式/图表、读取值与公式、改单元格、CSV 互转、转 PDF。"
version: 1.0.0
category: productivity
triggers:
  - pattern: "xlsx|excel|Excel|工作簿|电子表格"
  - pattern: "创建.*表格|生成.*表格|修改.*表格|CSV"
  - command: "/xlsx"
dependencies:
  mcp_servers:
    - filesystem
  python_packages:
    - openpyxl
author: Atlas
tags: [xlsx, excel, spreadsheet, formulas, csv, charts]
related_skills: [docx, pptx, pdf]
---

# XLSX Skill

用 openpyxl 创建、读取和修改 Excel 工作簿。创建规范的 sheet 字段与 Atlas 内置
`create_spreadsheet` 工具兼容；PDF 导出复用 `core/atlas/office` 的 LibreOffice 管线。

## When to Use

- 生成多工作表报表，含表头、列宽、冻结窗格、公式和基础图表
- 读取单元格值（缓存值）与公式，检查工作簿结构
- 修改指定单元格的值或公式
- XLSX ↔ CSV 互转
- 把工作簿导出为 PDF
- NOT for: 需要 Excel 原生透视表、宏（.xlsm 只读取/保存，不执行宏）、复杂条件格式；这些请用 Excel/WPS

## Prerequisites

```bash
C:/Users/youdu/Atlas/core/.venv/Scripts/python.exe -m pip install openpyxl
```

脚本缺少依赖时会打印对应的 `pip install` 命令。PDF 导出需要 LibreOffice
（`soffice`），可用 `ATLAS_SOFFICE` 或 `SOFFICE_PATH` 指定；未安装时会明确报错并提示手动导出。

## Instructions

### Quick Reference

| Task | Command |
|------|---------|
| 创建工作簿 | `python scripts/xlsx_create.py spec.json -o sales.xlsx` |
| 内联 JSON 创建 | `python scripts/xlsx_create.py --json '{"sheets": [...]}' -o sales.xlsx` |
| 读取值与公式 | `python scripts/xlsx_read.py sales.xlsx` |
| 读取纯文本 | `python scripts/xlsx_read.py sales.xlsx --sheet Q1 --format text` |
| 修改单元格 | `python scripts/xlsx_set.py sales.xlsx --sheet Q1 --set A1=地区 --formula C2=SUM(B2:B10)` |
| 导出 CSV | `python scripts/xlsx_csv.py export sales.xlsx -o sales.csv --sheet Q1` |
| 导入 CSV | `python scripts/xlsx_csv.py import sales.csv -o sales.xlsx --infer-types` |
| 转 PDF | `python scripts/xlsx_to_pdf.py sales.xlsx -o sales.pdf` |

所有 `-o/--output` 的父目录会自动创建；输出文件已存在时需加 `--overwrite`。

### 创建：spec.json

```json
{
  "title": "销售报表",
  "sheets": [
    {
      "name": "Q1",
      "header": true,
      "rows": [["地区", "一月", "二月"], ["华东", 100, 120], ["合计", "=SUM(B2:B2)", "=SUM(C2:C2)"]],
      "column_widths": [12, 10, 10],
      "freeze": "A2",
      "chart": {"type": "bar", "title": "月度对比", "data_range": "A1:C3", "anchor": "E2"}
    }
  ]
}
```

`rows` 中任何以 `=` 开头的字符串都会写成公式。sheet 字段：

| 字段 | 说明 |
|------|------|
| `name` | 工作表名（默认 Sheet1/Sheet2...） |
| `rows` | 二维数组，必填 |
| `header` | 首行加粗、浅色填充并冻结 `A2` |
| `column_widths` | 数字数组，按列顺序设置宽度 |
| `freeze` | 自定义冻结窗格（如 `"B2"`），优先于 header 默认值 |
| `chart` | `{"type":"bar|column|line|pie","title","data_range":"A1:C4","anchor":"E2","titles_from_data":true,"categories_range":"A2:A4"}` |

图表可选；`data_range` 只支持同一工作表内的 A1 区域。

### 读取

`xlsx_read.py` 默认输出 JSON：每个工作表的 `rows`（缓存值）、`formulas`
（单元格地址 → 公式）、`merged_cells`、`truncated` 等。用 `--range` 限定区域，
`--max-rows` 限制输出行数（默认 1000）。`--format text` 输出制表符分隔的纯文本；
`--show-formulas` 让公式单元格显示公式。

### 修改

```bash
python scripts/xlsx_set.py sales.xlsx --sheet Q1 --set A1=地区 --set B2=120
python scripts/xlsx_set.py sales.xlsx --sheet Q1 --formula C2=SUM(B2:B10) -o updated.xlsx
```

`--set` 自动推断整数/小数/布尔/`null`；`--formula` 自动补 `=`。省略 `-o` 时原地修改，
输出中的 `changes` 列出每个单元格的旧值和新值。

### CSV 互转

```bash
python scripts/xlsx_csv.py export sales.xlsx -o sales.csv --sheet Q1 --formulas
python scripts/xlsx_csv.py import sales.csv -o sales.xlsx --sheet Q1 --infer-types
```

导出默认写缓存值（`--formulas` 写公式文本），默认编码 `utf-8-sig`；导入默认按文本写入，
`--infer-types` 才会把数字字符串转数字。`--delimiter` 可改分隔符。

### 转 PDF

```bash
python scripts/xlsx_to_pdf.py sales.xlsx
python scripts/xlsx_to_pdf.py sales.xlsx -o out/sales.pdf --overwrite
```

## Pitfalls

- openpyxl **不计算公式**：读取到的公式单元格值是 Excel/LibreOffice 上次保存的缓存值；新建文件里的公式没有缓存值，读出来是 `null`。用 `office_recalculate` 工具或打开/另存一次再读。
- 用 openpyxl **保存已有工作簿**会丢失原文件中的图表、图片等绘制对象，并清除公式缓存值；需要保留就基于原文件重写或改用 LibreOffice 处理。
- `.xlsm` 以 `keep_vba` 模式读写，宏代码不会执行；复杂 VBA 工程仍建议在 Excel 中操作。
- 图表 `data_range` 只支持同一工作表内的 A1:B10 形式，不支持跨表引用。
- 读取大表用 `--range` / `--max-rows`，避免一次性输出几十万行 JSON。
