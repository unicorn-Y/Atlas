"""Create a PPTX from a JSON spec.

The slide vocabulary matches Atlas's ``create_presentation`` tool (title /
bullets / image / notes) and adds layout selection, subtitles, bullet levels,
and absolute image placement. ``add_slides`` is reused by ``pptx_edit.py`` for
appending slides.

Example::

    python scripts/pptx_create.py spec.json -o deck.pptx

Spec::

    {
      "title": "2026 产品规划",
      "slides": [
        {"layout": "title", "title": "2026 产品规划", "subtitle": "产品部"},
        {"layout": "content", "title": "目标", "bullets": ["增长 20%", {"text": "重点客户", "level": 1}]},
        {"layout": "content", "title": "架构", "image": "arch.png", "notes": "讲图"}
      ]
    }
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from _common import SkillError, read_json, require, resolve_file, run_cli, write_json

_LAYOUT_ALIASES = {
    "title": 0,
    "title_slide": 0,
    "content": 1,
    "title_and_content": 1,
    "title_content": 1,
    "section": 2,
    "section_header": 2,
    "two_content": 3,
    "comparison": 4,
    "title_only": 5,
    "blank": 6,
}


def _layout_index(presentation: Any, raw: Any) -> int:
    layouts = list(presentation.slide_layouts)
    if isinstance(raw, int):
        if 0 <= raw < len(layouts):
            return raw
        raise SkillError(f"layout 索引超出范围：{raw}（共 {len(layouts)} 个）")
    key = str(raw or "content").casefold().replace("-", "_").replace(" ", "_")
    if key in _LAYOUT_ALIASES and _LAYOUT_ALIASES[key] < len(layouts):
        return _LAYOUT_ALIASES[key]
    wanted = key.replace("_", " ")
    for index, layout in enumerate(layouts):
        if str(layout.name).casefold() == wanted:
            return index
    names = ", ".join(f"{index}:{layout.name}" for index, layout in enumerate(layouts))
    raise SkillError(f"未知 layout：{raw!r}；可用：{names}")


def _title_shape(slide: Any) -> Any | None:
    try:
        return slide.shapes.title
    except (AttributeError, KeyError):
        return None


def _set_title(slide: Any, presentation: Any, text: str) -> None:
    from pptx.util import Inches

    title = _title_shape(slide)
    if title is None:
        title = next(
            (
                shape for shape in slide.shapes
                if shape.name == "Title" and getattr(shape, "has_text_frame", False)
            ),
            None,
        )
    if title is None:
        box = slide.shapes.add_textbox(
            Inches(0.5), Inches(0.3),
            presentation.slide_width - Inches(1), Inches(1),
        )
        box.name = "Title"
        box.text_frame.text = text
    else:
        title.text = text


def _placeholder(slide: Any, idx: int) -> Any | None:
    for shape in slide.placeholders:
        if shape.placeholder_format.idx == idx and getattr(shape, "has_text_frame", False):
            return shape
    return None


def _fill_bullets(slide: Any, presentation: Any, items: list[Any]) -> None:
    from pptx.util import Inches

    frame = _placeholder(slide, 1)
    if frame is not None:
        text_frame = frame.text_frame
    else:
        box = slide.shapes.add_textbox(
            Inches(0.7), Inches(1.6),
            presentation.slide_width - Inches(1.4), presentation.slide_height - Inches(2.2),
        )
        text_frame = box.text_frame
    text_frame.clear()
    for index, item in enumerate(items):
        if isinstance(item, dict):
            text = str(item.get("text", ""))
            level = int(item.get("level", 0))
        else:
            text, level = str(item), 0
        paragraph = text_frame.paragraphs[0] if index == 0 else text_frame.add_paragraph()
        paragraph.text = text
        paragraph.level = level


def _add_image(slide: Any, presentation: Any, image_spec: Any, base: Path) -> None:
    from pptx.util import Inches

    if isinstance(image_spec, dict):
        raw_path = image_spec.get("path")
        options = image_spec
    else:
        raw_path, options = image_spec, {}
    if not raw_path:
        raise SkillError("image 需要 path")
    image_path = resolve_file(base, str(raw_path), "图片")
    width_in = float(options.get("width", 4.0))
    slide_width_in = presentation.slide_width / 914400
    left_in = float(options.get("left", max(0.5, slide_width_in - width_in - 0.4)))
    top_in = float(options.get("top", 1.5))
    kwargs: dict[str, Any] = {"width": Inches(width_in)}
    if options.get("height") is not None:
        kwargs["height"] = Inches(float(options["height"]))
    slide.shapes.add_picture(str(image_path), Inches(left_in), Inches(top_in), **kwargs)


def add_slides(presentation: Any, slide_specs: list[Any], base: Path) -> list[dict[str, Any]]:
    """Append slides to ``presentation`` from spec objects; return per-slide summaries."""
    from pptx.util import Inches

    if not isinstance(slide_specs, list):
        raise SkillError("slides 必须是数组")
    summaries: list[dict[str, Any]] = []
    for index, spec in enumerate(slide_specs, 1):
        if not isinstance(spec, dict):
            raise SkillError(f"第 {index} 个 slide 必须是对象")
        layout_index = _layout_index(presentation, spec.get("layout"))
        slide = presentation.slides.add_slide(presentation.slide_layouts[layout_index])
        title = str(spec.get("title", ""))
        _set_title(slide, presentation, title)
        subtitle = spec.get("subtitle")
        if subtitle is not None:
            placeholder = _placeholder(slide, 1)
            if placeholder is not None:
                placeholder.text_frame.text = str(subtitle)
            else:
                box = slide.shapes.add_textbox(Inches(0.7), Inches(2.0), Inches(8.5), Inches(1.0))
                box.text_frame.text = str(subtitle)
        bullets = spec.get("bullets")
        if bullets is not None:
            if not isinstance(bullets, list):
                raise SkillError(f"第 {index} 个 slide 的 bullets 必须是数组")
            _fill_bullets(slide, presentation, bullets)
        image = spec.get("image")
        if image is not None:
            _add_image(slide, presentation, image, base)
        notes = spec.get("notes")
        if notes:
            slide.notes_slide.notes_text_frame.text = str(notes)
        summaries.append({
            "index": len(presentation.slides),
            "layout": presentation.slide_layouts[layout_index].name,
            "title": title,
            "bullets": len(bullets) if isinstance(bullets, list) else 0,
            "image": image is not None,
            "notes": bool(notes),
        })
    return summaries


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从 JSON 规范创建 PPTX 演示文稿")
    parser.add_argument("spec", nargs="?", help="JSON 规范文件路径")
    parser.add_argument("--json", help="内联 JSON 规范字符串（与 spec 二选一）")
    parser.add_argument("-o", "--output", required=True, help="输出 .pptx 路径")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    payload, base = read_json(args.spec, args.json, "spec")
    if isinstance(payload, list):
        payload = {"slides": payload}
    if not isinstance(payload, dict):
        raise SkillError("JSON 顶层必须是对象（mapping）或 slide 数组")
    output = Path(args.output).expanduser()
    if output.suffix.casefold() != ".pptx":
        raise SkillError(f"输出文件必须以 .pptx 结尾：{output}")
    if output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")

    pptx = require("pptx", "python-pptx")
    presentation = pptx.Presentation()
    if payload.get("title"):
        presentation.core_properties.title = str(payload["title"])
    slides = payload.get("slides", [])
    if not isinstance(slides, list) or not slides:
        raise SkillError("slides 必须是非空数组")
    summaries = add_slides(presentation, slides, base)

    output.parent.mkdir(parents=True, exist_ok=True)
    presentation.save(str(output))
    write_json({
        "status": "ok",
        "path": str(output.resolve()),
        "bytes": output.stat().st_size,
        "title": str(payload.get("title") or ""),
        "slide_count": len(summaries),
        "slides": summaries,
    })
    return 0


if __name__ == "__main__":
    run_cli(main)
