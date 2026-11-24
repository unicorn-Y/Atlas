"""Deterministic GUI-smoke documents: one non-embedded CJK PDF and one Excel.

The PDF deliberately uses ``Type0 / STSong-Light / GBK-EUC-H`` without an
embedded font file. pdf.js therefore must load the CMaps from
``dist/pdfjs/cmaps`` (served through the Electron ``atlas-asset://`` protocol)
and fall back to the standard font data — exactly the Chinese-PDF case that
used to render tofu under a ``file://`` window.
"""

from __future__ import annotations

import sys
from pathlib import Path


def build_pdf(path: Path) -> None:
    chinese = "中文 PDF 冒烟：Atlas 自研协议已启用，字形与 CMap 正常。"
    latin = "Atlas W7 Chinese PDF smoke"
    chinese_hex = chinese.encode("gbk").hex().upper()
    content = (
        "BT /F1 20 Tf 54 760 Td "
        f"<{chinese_hex}> Tj ET\n"
        "BT /F2 16 Tf 54 710 Td "
        f"({latin}) Tj ET\n"
    ).encode("ascii")
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R /F2 7 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light "
        b"/Encoding /GBK-EUC-H /DescendantFonts [5 0 R] >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 2 >> "
        b"/FontDescriptor 8 0 R >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6 "
        b"/FontBBox [-25 -254 1000 880] /ItalicAngle 0 /Ascent 880 /Descent -120 "
        b"/CapHeight 880 /StemV 80 >>",
    ]
    document = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document += f"{index} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref = len(document)
    document += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    document += b"0000000000 65535 f \n"
    for offset in offsets:
        document += f"{offset:010d} 00000 n \n".encode("ascii")
    document += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode("ascii")
    path.write_bytes(bytes(document))


def build_xlsx(path: Path) -> None:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "中文表"
    rows = [
        ("项目", "数量", "备注"),
        ("中文冒烟", 7, "Atlas GUI smoke"),
        ("Excel 预览", 42, "第二行中文"),
        ("终验", 2026, "W7-5"),
    ]
    for row in rows:
        sheet.append(row)
    second = book.create_sheet("第二页")
    second.append(("键", "值"))
    second.append(("协议", "atlas-asset"))
    book.save(path)


def main() -> None:
    root = Path(sys.argv[1])
    root.mkdir(parents=True, exist_ok=True)
    build_pdf(root / "中文冒烟.pdf")
    build_xlsx(root / "中文数据.xlsx")
    (root / "说明.md").write_text(
        "# W7 GUI 冒烟工作区\n\n这个目录只用于 Playwright/Electron 冒烟。\n",
        encoding="utf-8",
    )
    print(f"fixtures ready: {root}")


if __name__ == "__main__":
    main()