"""List or add comments in a DOCX with Atlas' review markup engine."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from _common import SkillError, run_cli, write_json


def _review_module():
    try:
        from atlas.office import docx_review
        return docx_review
    except ImportError:
        core = Path(__file__).resolve().parents[4] / "core"
        if core.is_dir():
            sys.path.insert(0, str(core))
        try:
            from atlas.office import docx_review
            return docx_review
        except ImportError as exc:
            raise SkillError(
                "找不到 Atlas Office 模块。请在 Atlas core 虚拟环境运行，或先 pip install -e core"
            ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="读取或添加 DOCX 批注（原生 comments.xml）")
    parser.add_argument("input", help="输入 .docx 文件")
    parser.add_argument("--list", action="store_true", help="列出全部批注（默认动作）")
    parser.add_argument("--add", metavar="TEXT", help="添加批注正文")
    parser.add_argument("--paragraph", type=int, help="批注锚定的正文段落序号（1 起）")
    parser.add_argument("--quote", help="批注锚定到包含该文本的唯一段落")
    parser.add_argument("--author", default="Atlas", help="批注作者（默认 Atlas）")
    parser.add_argument("--initials", default="AT", help="作者缩写（默认 AT）")
    parser.add_argument("-o", "--output", help="输出路径；省略则原地修改")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if args.output and Path(args.output).exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{args.output}（加 --overwrite 覆盖）")
    module = _review_module()
    if args.add:
        result = module.review_docx(
            str(source), "add", paragraph=args.paragraph, quote=args.quote,
            text=args.add, author=args.author, initials=args.initials,
            out_path=args.output,
        )
    else:
        result = module.list_comments(str(source))
    if result.get("status") != "ok":
        raise SkillError(str(result.get("message") or "批注操作失败"))
    write_json(result)
    return 0


if __name__ == "__main__":
    run_cli(main)