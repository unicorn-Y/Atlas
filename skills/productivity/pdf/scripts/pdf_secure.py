"""Encrypt a PDF with AES-256 or remove its encryption."""

from __future__ import annotations

import argparse
import functools
import json
import operator
from typing import Any

from _common import ScriptError, open_pdf, require, run, write_pdf


def _permissions(value: str | None) -> Any:
    from pypdf.constants import UserAccessPermissions as UAP

    if value is None or value.strip().lower() in {"all", "*"}:
        return None
    if value.strip().lower() in {"none", "0"}:
        return UAP(0)
    mapping = {
        "print": UAP.PRINT,
        "modify": UAP.MODIFY,
        "copy": UAP.EXTRACT,
        "extract": UAP.EXTRACT,
        "annotate": UAP.ADD_OR_MODIFY,
        "fill": UAP.FILL_FORM_FIELDS,
        "forms": UAP.FILL_FORM_FIELDS,
        "extract-text": UAP.EXTRACT_TEXT_AND_GRAPHICS,
        "assemble": UAP.ASSEMBLE_DOC,
        "print-high": UAP.PRINT_TO_REPRESENTATION,
    }
    flags = []
    for token in value.split(","):
        token = token.strip().lower()
        if not token:
            continue
        if token not in mapping:
            raise ScriptError(
                f"unknown permission '{token}' "
                f"(use {', '.join(sorted(mapping))}, all or none)"
            )
        flags.append(mapping[token])
    if not flags:
        raise ScriptError("--permissions was empty")
    return functools.reduce(operator.or_, flags, UAP(0))


def main() -> int:
    parser = argparse.ArgumentParser(description="Encrypt (AES-256) or decrypt a PDF.")
    parser.add_argument("pdf", help="input PDF path")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--encrypt", action="store_true", help="encrypt the output")
    action.add_argument("--decrypt", action="store_true", help="remove encryption from the output")
    parser.add_argument("-o", "--output", required=True, help="output PDF path")
    parser.add_argument("--user-password", help="user password (required for --encrypt)")
    parser.add_argument("--owner-password", help="owner password (defaults to the user password)")
    parser.add_argument("--password", help="password for the input PDF (--decrypt)")
    parser.add_argument(
        "--permissions",
        help="comma-separated permissions for --encrypt: print,modify,copy,annotate,fill,"
        "extract-text,assemble,print-high; 'all' (default) or 'none'",
    )
    parser.add_argument("--compress", action="store_true", help="compress content streams")
    args = parser.parse_args()

    pypdf = require("pypdf", "pypdf", "PDF encryption")

    if args.encrypt:
        if args.user_password is None:
            raise ScriptError("--encrypt requires --user-password")
        reader = open_pdf(args.pdf, args.password)
        writer = pypdf.PdfWriter(clone_from=reader)
        if args.compress:
            for page in writer.pages:
                page.compress_content_streams()
        permissions = _permissions(args.permissions)
        kwargs: dict[str, Any] = {
            "user_password": args.user_password,
            "owner_password": args.owner_password if args.owner_password is not None else args.user_password,
            "algorithm": "AES-256",
        }
        if permissions is not None:
            kwargs["permissions_flag"] = permissions
        writer.encrypt(**kwargs)
        target = write_pdf(writer, args.output)
        check = pypdf.PdfReader(str(target))
        if not check.is_encrypted:
            raise ScriptError("encryption failed: output is not encrypted")
        print(
            json.dumps(
                {
                    "ok": True,
                    "output": str(target.resolve()),
                    "encrypted": True,
                    "algorithm": "AES-256",
                    "permissions": args.permissions or "all",
                },
                ensure_ascii=False,
            )
        )
        return 0

    if not args.password and args.user_password is None:
        raise ScriptError("--decrypt requires --password")
    reader = open_pdf(args.pdf, args.password or args.user_password)
    writer = pypdf.PdfWriter(clone_from=reader)
    if args.compress:
        for page in writer.pages:
            page.compress_content_streams()
    target = write_pdf(writer, args.output)
    check = pypdf.PdfReader(str(target))
    if check.is_encrypted:
        raise ScriptError("decryption failed: output is still encrypted")
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(target.resolve()),
                "encrypted": False,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
