---
name: pdf
description: "PDF files: create, read, merge, split, forms, secure."
version: 1.1.0
category: productivity
triggers:
  - pattern: "pdf|PDF"
  - pattern: "合并.*pdf|pdf.*合并|拆分.*pdf|pdf.*拆分"
  - pattern: "填.*表单|form.*fill|水印|watermark"
  - command: "/pdf"
dependencies:
  mcp_servers:
    - filesystem
  python_packages:
    - pypdf
    - reportlab
    - pdfplumber
author: Atlas
tags: [pdf, documents, forms, text-extraction, merge, split, security]
related_skills: [docx, xlsx]
---

# PDF Skill

Create PDFs from structured specs, build and fill AcroForm forms, extract text/tables/metadata, merge/split/rotate/watermark, encrypt/decrypt — using pypdf, reportlab, and pdfplumber.

## When to Use

- Generate reports, invoices, multi-page documents as PDF
- Build fillable AcroForms from JSON spec
- Extract text, tables, metadata, form values from PDF
- Merge, split, rotate, extract pages, watermark, stamp, bookmark
- Fill or flatten AcroForm forms; encrypt/decrypt
- NOT for: scanned/image-only PDFs (use OCR); pixel-perfect HTML→PDF (use headless browser)

## Prerequisites

```bash
pip install pypdf reportlab pdfplumber
# pdfplumber is only needed for `pdf_read.py --tables`
# Optional for page rasterization:
pip install pypdfium2
```

## Instructions

### Quick Reference

| Task | Script |
|------|--------|
| Create PDF | `python scripts/pdf_create.py spec.json -o out.pdf` |
| Build form | `python scripts/pdf_make_form.py formspec.json -o form.pdf` |
| Lint form layout | `python scripts/pdf_form_layout.py formspec.json` |
| Extract text | `python scripts/pdf_read.py doc.pdf --text` |
| Extract tables | `python scripts/pdf_read.py doc.pdf --tables --csv-dir t/` |
| Metadata | `python scripts/pdf_read.py doc.pdf --meta` |
| Form fields | `python scripts/pdf_read.py form.pdf --fields` |
| Merge | `python scripts/pdf_merge.py a.pdf b.pdf -o merged.pdf` |
| Split/Rotate | `python scripts/pdf_split.py doc.pdf --pages 1-3,7 -o part.pdf` |
| Fill form | `python scripts/pdf_fill_form.py form.pdf --fields-json vals.json -o filled.pdf` (`--flatten` to bake) |
| Encrypt | `python scripts/pdf_secure.py doc.pdf --encrypt -o enc.pdf --user-password pw` |
| Decrypt | `python scripts/pdf_secure.py enc.pdf --decrypt -o dec.pdf --password pw` |
| Watermark | `python scripts/pdf_watermark.py doc.pdf --stamp mark.pdf -o stamped.pdf` |
| Stamp text/image | `python scripts/pdf_stamp.py doc.pdf -o out.pdf --text "DRAFT" --x 150 --y 400` |
| Pages → PNG | `python scripts/pdf_page_image.py doc.pdf --pages 1-3 --out-dir imgs/` |

Scripts that read an input PDF accept `--password` for encrypted files. The
generation and manipulation scripts accept `--compress` to deflate content
streams.

### JSON Specs

**`pdf_create.py`** accepts:
- Top-level: `title`, `subtitle`, `author`, `subject`, `keywords`, `page_size`
  (`A4`/`A3`/`A5`/`LETTER`/`LEGAL`/`TABLOID` or `[width, height]`), `orientation`,
  `margins` (`{top,right,bottom,left}` or one number), `header`, `footer`,
  `page_numbers` (bool), `page_number_format` (`"Page {page} of {total}"`),
  `font`, `font_size`, `metadata`.
- `content`: list of blocks:
  - `{"type": "title"|"subtitle"|"heading", "text": "...", "level": 1-4}`
  - `{"type": "paragraph"|"quote", "text": "...", "bold": false, "italic": false}`
  - `{"type": "list", "items": ["..."], "ordered": false, "start": 1}`
  - `{"type": "table", "header": ["..."], "rows": [["..."]], "col_widths": [0.4, 0.6]}`
  - `{"type": "image", "path": "logo.png", "width": 160, "caption": "..."}`
  - `{"type": "code", "text": "..."}`, `{"type": "divider"}`,
    `{"type": "spacer", "height": 12}`, `{"type": "page_break"}`
- Relative image paths resolve from the spec file's directory.

**`pdf_make_form.py`** accepts:
- Top-level: `title`, `page_size`, `orientation`, `margins`, `font`, `font_size`,
  and `fields`; alternatively `pages: [{"title": "...", "fields": [...]}]`.
- Field types: `text` (`multiline`, `max_length`), `checkbox` (`checked`),
  `radio` and `choice`/`listbox` (`options`), plus static `heading`,
  `paragraph`, `label` elements.
- Common keys: `name`, `label`, `required`, `value`, `width`, `height`,
  `font_size`, `x`, `y`. Omit `x`/`y` on every element for automatic top-down
  layout (with pagination), or provide both on every element for absolute
  coordinates (PDF points, origin bottom-left).

Run `pdf_form_layout.py formspec.json` first: exit code 1 means bounds,
overlap, duplicate-name or option errors must be fixed before building.

### Procedure

1. **Inspect first:** `pdf_read.py file.pdf --meta`. Check `encrypted` and `likely_scanned_pages`.
2. **Create:** Write JSON spec, run `pdf_create.py`.
3. **Extract:** `--text` gives per-page strings; `--tables` gives row arrays + CSV.
4. **Manipulate:** merge, split, rotate, watermark, stamp.
5. **Forms:** lint → build → fill → verify with `--fields`.
6. **Secure:** encrypt (AES-256) or decrypt.
7. **Verify** before reporting success.

### Pitfalls

- **Scanned PDFs**: empty `extract_text()` = no text layer. Route to OCR.
- **Flattening limits**: reliable for text/checkboxes; exotic widgets may need Ghostscript fallback.
- **Non-Latin form values**: fill values are stored correctly (UTF-16) but may not render if the font lacks glyphs. ReportLab-built widget option/default strings must be ASCII; build the form empty and fill non-Latin values with `pdf_fill_form.py`.
- **Compression**: `--compress` only deflates content streams (0-20% savings).
- **Permission flags don't enforce**: owner-password bits are polite requests, not security.
- **Page indexing**: CLI takes 1-based pages; pypdf APIs are 0-based.
