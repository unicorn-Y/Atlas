"""Replace text in a DOCX while keeping paragraph and run formatting.

Searches body paragraphs, tables (including nested tables), headers, and
footers. Replacements first try individual runs; when a phrase spans several
runs the paragraph text is rebuilt in its first run, so character formatting
inside that paragraph may collapse but paragraph/table styles survive.

Examples::

    python scripts/docx_replace.py report.docx --replace "旧=新" --replace "2024=2025"
    python scripts/docx_replace.py report.docx --replacements map.json -o updated.docx
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from _common import SkillError, require, run_cli, write_json


def _iter_paragraphs(container: Any) -> Iterable[Any]:
    yield from container.paragraphs
    for table in container.tables:
        for row in table.rows:
            for cell in row.cells:
                yield from _iter_paragraphs(cell)


def _replace_in_paragraph(paragraph: Any, pairs: list[tuple[str, str]], ignore_case: bool) -> int:
    total = 0
    for old, new in pairs:
        if not old:
            continue
        haystack = paragraph.text
        if ignore_case:
            if old.casefold() not in haystack.casefold():
                continue
        elif old not in haystack:
            continue

        replaced_in_runs = False
        for run in paragraph.runs:
            text = run.text
            if not text:
                continue
            if ignore_case:
                pattern = re.compile(re.escape(old), re.IGNORECASE)
                updated, count = pattern.subn(lambda _match, replacement=new: replacement, text)
            else:
                count = text.count(old)
                updated = text.replace(old, new) if count else text
            if count:
                run.text = updated
                total += count
                replaced_in_runs = True

        if replaced_in_runs:
            continue
        # The phrase spans runs: rebuild the paragraph text in the first run.
        if ignore_case:
            pattern = re.compile(re.escape(old), re.IGNORECASE)
            updated, count = pattern.subn(lambda _match, replacement=new: replacement, haystack)
        else:
            count = haystack.count(old)
            updated = haystack.replace(old, new) if count else haystack
        if not count:
            continue
        if paragraph.runs:
            paragraph.runs[0].text = updated
            for run in paragraph.runs[1:]:
                run._r.getparent().remove(run._r)
        else:
            paragraph.add_run(updated)
        total += count
    return total


def _parse_pairs(args: argparse.Namespace) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if args.replacements:
        path = Path(args.replacements).expanduser()
        if not path.is_file():
            raise SkillError(f"替换表文件不存在：{path}")
        try:
            mapping = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise SkillError(f"替换表 JSON 解析失败：{exc}") from exc
        if not isinstance(mapping, dict):
            raise SkillError("--replacements 文件必须是 {\"旧文本\": \"新文本\"} 对象")
        pairs.extend((str(old), str(new)) for old, new in mapping.items())
    for raw in args.replace or []:
        old, separator, new = raw.partition("=")
        if not separator:
            raise SkillError(f"--replace 需要 OLD=NEW 格式：{raw!r}")
        pairs.append((old, new))
    if not pairs:
        raise SkillError("没有替换规则：请用 --replace OLD=NEW 或 --replacements map.json")
    return pairs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="按文本查找替换 DOCX 内容（正文/表格/页眉页脚）")
    parser.add_argument("input", help="输入 .docx 文件")
    parser.add_argument("--replace", action="append", metavar="OLD=NEW",
                        help="替换规则，可重复")
    parser.add_argument("--replacements", metavar="MAP.json",
                        help="JSON 对象文件：{\"旧文本\": \"新文本\"}")
    parser.add_argument("-o", "--output", help="输出路径；省略则原地修改")
    parser.add_argument("--ignore-case", action="store_true", help="忽略大小写匹配")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() != ".docx":
        raise SkillError(f"只支持 .docx 文件：{source}")
    pairs = _parse_pairs(args)
    output = Path(args.output).expanduser() if args.output else source
    if output != source and output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")

    docx = require("docx", "python-docx")
    try:
        document = docx.Document(str(source))
    except Exception as exc:
        raise SkillError(f"无法打开 DOCX：{exc}") from exc

    counts = {"body": 0, "headers": 0, "footers": 0}
    for paragraph in _iter_paragraphs(document):
        counts["body"] += _replace_in_paragraph(paragraph, pairs, args.ignore_case)
    for section in document.sections:
        for paragraph in _iter_paragraphs(section.header):
            counts["headers"] += _replace_in_paragraph(paragraph, pairs, args.ignore_case)
        for paragraph in _iter_paragraphs(section.footer):
            counts["footers"] += _replace_in_paragraph(paragraph, pairs, args.ignore_case)

    total = sum(counts.values())
    if total:
        output.parent.mkdir(parents=True, exist_ok=True)
        document.save(str(output))
    elif output != source:
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, output)
    write_json({
        "status": "ok",
        "path": str(output.resolve()),
        "changed": bool(total),
        "replacements": total,
        "details": counts,
        "rules": len(pairs),
    })
    return 0


if __name__ == "__main__":
    run_cli(main)
