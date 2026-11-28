"""Modify an existing PPTX: append slides, set title/bullets/notes, delete slides.

Slide numbers are 1-based and refer to the original deck order. Appending uses
the same slide spec format as ``pptx_create.py`` (``add_slides`` is shared).

Examples::

    python scripts/pptx_edit.py deck.pptx --append extra.json -o deck2.pptx
    python scripts/pptx_edit.py deck.pptx --set-title 1="新标题" --set-notes 1="讲稿"
    python scripts/pptx_edit.py deck.pptx --set-bullets 2="第一点|第二点" --delete 3
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from _common import SkillError, read_json, require, run_cli, write_json
from pptx_create import _fill_bullets, _set_title, add_slides


def _parse_slide_text(raw: str, flag: str) -> tuple[int, str]:
    number_text, separator, text = raw.partition("=")
    if not separator or not number_text.strip().isdigit():
        raise SkillError(f"{flag} 需要 SLIDE=TEXT 格式（slide 从 1 开始）：{raw!r}")
    return int(number_text.strip()), text


def _get_slide(presentation: Any, index: int) -> Any:
    slides = list(presentation.slides)
    if not 1 <= index <= len(slides):
        raise SkillError(f"slide 编号超出范围：{index}（共 {len(slides)} 张）")
    return slides[index - 1]


def _delete_slides(presentation: Any, indexes: list[int]) -> None:
    elements = list(presentation.slides._sldIdLst)
    for index in indexes:
        if not 1 <= index <= len(elements):
            raise SkillError(f"slide 编号超出范围：{index}（共 {len(elements)} 张）")
    for index in sorted(set(indexes), reverse=True):
        element = elements[index - 1]
        presentation.part.drop_rel(element.rId)
        presentation.slides._sldIdLst.remove(element)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="修改或追加 PPTX 幻灯片")
    parser.add_argument("input", help="输入 .pptx 文件")
    parser.add_argument("--append", metavar="SLIDES.json",
                        help="追加 slide 的 JSON 文件（对象含 slides 或 slide 数组）")
    parser.add_argument("--append-json", metavar="JSON",
                        help="追加 slide 的内联 JSON（与 --append 二选一）")
    parser.add_argument("--set-title", action="append", metavar="SLIDE=TEXT",
                        help="修改标题，可重复")
    parser.add_argument("--set-bullets", action="append", metavar="SLIDE=TEXT",
                        help="用 | 分隔的多条项目符号替换正文，可重复")
    parser.add_argument("--set-notes", action="append", metavar="SLIDE=TEXT",
                        help="修改演讲者备注，可重复")
    parser.add_argument("--delete", action="append", type=int, metavar="SLIDE",
                        help="删除指定 slide（1-based），可重复")
    parser.add_argument("-o", "--output", help="输出路径；省略则原地修改")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() != ".pptx":
        raise SkillError(f"只支持 .pptx 文件：{source}")
    operations = [
        args.append is not None or args.append_json is not None,
        bool(args.set_title), bool(args.set_bullets), bool(args.set_notes), bool(args.delete),
    ]
    if not any(operations):
        raise SkillError("没有修改内容：请使用 --append/--append-json/--set-title/--set-bullets/--set-notes/--delete")
    if args.append is not None and args.append_json is not None:
        raise SkillError("--append 与 --append-json 只能二选一")
    output = Path(args.output).expanduser() if args.output else source
    if output != source and output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")

    pptx = require("pptx", "python-pptx")
    try:
        presentation = pptx.Presentation(str(source))
    except Exception as exc:
        raise SkillError(f"无法打开 PPTX：{exc}") from exc

    appended: list[dict[str, Any]] = []
    if args.append is not None or args.append_json is not None:
        payload, base = read_json(args.append, args.append_json, "append", "--append-json")
        if isinstance(payload, list):
            slide_specs = payload
        elif isinstance(payload, dict):
            slide_specs = payload.get("slides", [])
        else:
            raise SkillError("append JSON 必须是对象（含 slides）或 slide 数组")
        appended = add_slides(presentation, slide_specs, base)

    changes: list[dict[str, Any]] = []
    for raw in args.set_title or []:
        index, text = _parse_slide_text(raw, "--set-title")
        _set_title(_get_slide(presentation, index), presentation, text)
        changes.append({"slide": index, "action": "set_title", "text": text})
    for raw in args.set_bullets or []:
        index, text = _parse_slide_text(raw, "--set-bullets")
        items = [part.strip() for part in text.split("|") if part.strip()]
        _fill_bullets(_get_slide(presentation, index), presentation, items)
        changes.append({"slide": index, "action": "set_bullets", "items": len(items)})
    for raw in args.set_notes or []:
        index, text = _parse_slide_text(raw, "--set-notes")
        slide = _get_slide(presentation, index)
        slide.notes_slide.notes_text_frame.text = text
        changes.append({"slide": index, "action": "set_notes"})

    deleted: list[int] = []
    if args.delete:
        _delete_slides(presentation, args.delete)
        deleted = sorted(set(args.delete))

    output.parent.mkdir(parents=True, exist_ok=True)
    presentation.save(str(output))
    write_json({
        "status": "ok",
        "path": str(output.resolve()),
        "slide_count": len(presentation.slides),
        "appended": appended,
        "changes": changes,
        "deleted": deleted,
    })
    return 0


if __name__ == "__main__":
    run_cli(main)
